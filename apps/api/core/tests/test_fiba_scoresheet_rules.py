import hashlib
from datetime import date
from math import hypot
from pathlib import Path

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client
from pydantic import ValidationError

from core.models import GameScoresheet, ScoresheetRecognitionRun, Season
from core.scoresheet_schema_v2 import (
    ScoresheetDocumentError,
    apply_changes,
    ensure_v2_document,
    validate_document,
)
from core.scoresheet_v2.fouls import disqualification_issues
from core.scoresheet_v2.models import (
    FoulEntry,
    GamePriorSnapshot,
    RuleProfileId,
    ScoresheetDocument,
    TeamEntry,
)
from core.scoresheet_v2.recognition import (
    build_context,
    map_payload_to_document,
    validate_provider_payload,
)
from core.scoresheet_v2.renderer import _foul_primitives, build_scene
from core.scoresheet_v2.template import load_template_definition
from core.services.scoresheet_recognition import _recognition_document
from core.services.scoresheets import ScoresheetError, _assert_rules_client
from core.services.season_management import (
    SeasonManagementError,
    _normalize_configuration,
    create_season,
    season_configuration,
)
from core.tests.test_scoresheets import create_scoresheet, valid_document
from core.tests.test_season_management import _superadmin, _update_payload


def entries(tokens, limit=5):
    formal, post = [], []
    for number, token in enumerate(tokens.split(), 1):
        suffix = token[-1] if token[-1] in "123c" else ""
        if suffix:
            token = token[:-1]
        item = {
            "free_throws": int(suffix) if suffix.isdigit() else None,
            "cancelled": suffix == "c",
            "slot": number if number <= limit else number - limit,
            "code": token.strip("()"),
            "mark_style": "circled" if "(" in token else "plain",
        }
        (formal if number <= limit else post).append(item)
    return formal, post


def team(player, coach="", identity=None):
    p, pp = entries(player)
    c, cp = entries(coach, 3)
    return TeamEntry.model_validate(
        {
            "side": "A",
            "head_coach": "甲",
            "player_head_coach": identity,
            "players": [
                {"row": 4, "name": "乙", "jersey_number": "5", "fouls": p, "post_foul_markers": pp}
            ],
            "coach_fouls": c,
            "coach_post_foul_markers": cp,
        }
    )


@pytest.mark.parametrize(
    ("year", "player", "coach", "valid"),
    [
        (2024, "T U GD", "", True),
        (2024, "P P P U T GD", "", True),
        (2024, "T U", "", False),
        (2024, "T U P GD", "", False),
        (2024, "T U GD GD", "", False),
        (2024, "P P P P P", "", True),
        (2024, "", "C C GD", True),
        (2024, "", "B C B GD", True),
        (2026, "(T) (T) GD", "", True),
        (2026, "(FL) (T) GD", "", True),
        (2026, "(FL) (FL) GD", "", True),
        (2026, "DI T (T)", "", True),
        (2026, "T T GD", "", False),
        (2026, "P P P (T) (FL) GD", "", True),
        (2026, "D F F F F", "", True),
        (2026, "D GD", "", False),
        (2026, "", "(C) (C) GD", True),
        (2026, "", "(BD) (B) (C) GD", True),
        (2026, "", "(B) BD (C)", True),
        (2026, "", "(B)2 BD2 BD2", True),
        (2026, "", "(B)2 BD2 BD2 (C) (B) GD", True),
        (2026, "", "BD2 BD2", False),
        (2026, "", "(BD) BD", False),
        (2026, "", "(B) BD (B) (BD) GD", True),
    ],
)
def test_official_disqualification_examples(year, player, coach, valid):
    issues = disqualification_issues(team(player, coach), 0, RuleProfileId(f"fiba_{year}"))
    assert (not issues) == valid


@pytest.mark.parametrize(
    "year, marks, marker, slot",
    [
        (2024, "P D2 Uc", "D", 3),
        (2024, "U T GD P", "GD", 4),
        (2026, "D P", "D", 2),
        (2026, "D F (FL)2", "D", 3),
        (2026, "(T) (FL) GD DIc", "GD", 4),
        (2026, "GD T", "GD", 2),
    ],
)
def test_player_cannot_add_an_ordinary_foul_after_disqualification(year, marks, marker, slot):
    side = team(marks)
    side.players[0].fouls.reverse()  # The paper slot determines order.
    issues = disqualification_issues(side, 0, RuleProfileId(f"fiba_{year}"))
    assert [issue.paths for issue in issues if issue.code == f"FOUL_AFTER_{marker}"] == [
        [f"/teams/0/players/row/4/fouls/position/{slot}"]
    ]


@pytest.mark.parametrize(
    "profile, player, coach",
    [
        (RuleProfileId.FIBA_2024, "U", "C"),
        (RuleProfileId.FIBA_2026, "(FL)", "(C)"),
        (RuleProfileId.FIBA_2026, "(T)", "(B) (BD)"),
    ],
)
def test_cross_role_requires_explicit_identity_and_one_marker(profile, player, coach):
    def codes(row):
        return {i.code for i in disqualification_issues(row, 0, profile)}

    assert "PLAYER_HEAD_COACH_CONFIRMATION_REQUIRED" in codes(team(player, coach))
    assert not codes(team(player, coach, {"row": 0, "coach_name": "甲"}))
    same = {"row": 4, "coach_name": "甲", "player_name": "乙", "jersey_number": "5"}
    assert "PLAYER_HEAD_COACH_SEQUENCE_REQUIRED" in codes(team(player, coach, same))
    same["last_role"] = "head_coach"
    assert not codes(team(player, coach + " GD", same))
    assert "GD_POSITION_INVALID" in codes(team(player + " GD", coach + " GD", same))
    assert "PLAYER_HEAD_COACH_CONFIRMATION_REQUIRED" in codes(
        team(player, coach, {**same, "player_name": "已更换"})
    )


@pytest.fixture(params=[RuleProfileId.FIBA_2024, RuleProfileId.FIBA_2026])
def foul_recognition(request, db, tmp_path, settings):
    rules = request.param
    settings.MEDIA_ROOT = tmp_path
    _, _, _, _, sheet = create_scoresheet(rules_profile=rules.value)
    rule_path = Path(settings.BASE_DIR, "core/assets/scoresheet/rule_profiles.json")
    run = sheet.recognition_runs.get()
    run.trigger = ScoresheetRecognitionRun.Trigger.MANUAL_RETRY
    assert _recognition_document(sheet, run)["rules_profile"] == rules.value
    prior = GamePriorSnapshot.model_validate(sheet.draft["game_prior"])
    context = build_context(
        prior,
        Path(settings.MEDIA_ROOT, sheet.source_asset.file_key),
        rule_path,
        0,
        rules,
    )
    paper = {
        "team_a": {
            "head_coach": {"name": None},
            "assistant_coach": {"name": None},
            "players": [
                {
                    "row": 1,
                    "name": None,
                    "participation": None,
                    "captain": None,
                    "fouls": [],
                }
            ],
        },
        "team_b": {"head_coach": {"name": None}, "assistant_coach": {"name": None}},
        "period_scores": [{"period": n} for n in range(1, 5)],
        "final_score": {},
        "recognition_notes": "",
    }

    def map_paper():
        parsed, issues = validate_provider_payload(context, paper, prior)
        return map_payload_to_document(
            ScoresheetDocument.model_validate(sheet.draft), parsed, str(run.pk), rule_path,
            normalization_issues=issues,
        )

    return rules, context, paper, map_paper


def test_provider_foul_marks_are_required_and_limited_by_profile(foul_recognition):
    rules, context, paper, map_paper = foul_recognition
    if rules == RuleProfileId.FIBA_2026:
        assert hashlib.sha256(context.system_prompt.encode()).hexdigest() == (
            "07794009529cf9a6d3efc63ae69ae3096ddefc5aac554e5617ec71a379b761f8"
        )
        assert context.user_prompt.startswith("请转录整张FIBA 2026篮球记录表。")
    assert "兼任" not in context.system_prompt + context.user_prompt
    for kind in ("RecognizedPlayerFoul", "RecognizedCoachFoul"):
        definition = context.schema["$defs"][kind]
        mark = definition["properties"]["mark"]
        assert "mark" in definition["required"] and mark["type"] == "string"
        assert None not in mark["enum"]
    player_marks = context.schema["$defs"]["RecognizedPlayerFoul"]["properties"]["mark"]["enum"]
    assert ("U2" in player_marks) == (rules == RuleProfileId.FIBA_2024)
    assert ("(T)c" in player_marks) == (rules == RuleProfileId.FIBA_2026)
    team_a = paper["team_a"]
    for row in (team_a["players"][0], team_a["head_coach"], team_a["assistant_coach"]):
        for cell in ({"mark": None}, {"mark": "不确定"}, {}):
            row["fouls"] = [{"position": 2, **cell}]
            with pytest.raises(ValidationError) as error:
                map_paper()
            assert error.value.errors()[0]["loc"][-1] == "mark"
        row["fouls"] = []


def test_omitted_foul_cell_preserves_numbering_and_ordinary_notes(foul_recognition):
    _, _, paper, map_paper = foul_recognition
    player = paper["team_a"]["players"][0]
    player["fouls"] = [{"position": 1, "mark": "P"}, {"position": 3, "mark": "T"}]
    sparse = map_paper()
    assert [f.slot for f in sparse.teams[0].players[0].fouls] == [1, 3]
    assert sparse.recognition.notes == ""
    assert not any("/fouls" in path for path in sparse.recognition.problem_paths)
    assert "FOUL_SLOT_GAP" in {
        e["code"] for e in validate_document(sparse.model_dump(mode="json"), {})["errors"]
    }

    player["fouls"] = []
    paper["recognition_notes"] = "A队队员第1行第2格：X。"
    ordinary_note = map_paper()
    assert ordinary_note.recognition.notes == paper["recognition_notes"]
    assert not ordinary_note.teams[0].players[0].fouls
    assert not any("/fouls" in path for path in ordinary_note.recognition.problem_paths)
    result = validate_document(ordinary_note.model_dump(mode="json"), {})
    assert "RECOGNITION_NOTES" in {w["code"] for w in result["warnings"]}
    assert "FOUL_MARK_UNREADABLE" not in {e["code"] for e in result["errors"]}


def test_legible_legacy_mark_keeps_its_profile_meaning_and_position(foul_recognition):
    rules, _, paper, map_paper = foul_recognition
    player = paper["team_a"]["players"][0]
    player["fouls"] = [{"position": 2, "mark": "U2"}]
    mapped = map_paper()
    assert player["fouls"] == [{"position": 2, "mark": "U2"}]
    if rules == RuleProfileId.FIBA_2024:
        foul, = mapped.teams[0].players[0].fouls
        assert (foul.slot, foul.code, foul.free_throws) == (2, "U", 2)
        assert mapped.recognition.notes == ""
    else:
        assert not mapped.teams[0].players[0].fouls
        assert "A队队员第1行第2格：U2" in mapped.recognition.notes
        assert not any("/fouls" in path for path in mapped.recognition.problem_paths)
        assert not any("/fouls" in issue.path for issue in mapped.recognition.issues)
        paper["team_b"]["assistant_coach"]["fouls"] = [
            {"position": 1, "mark": "C2"}, {"position": 2, "mark": "C1"},
        ]
        assert map_paper().recognition.notes.split() == [
            "A队队员第1行第2格：U2。", "B队助理教练第1格：C2。", "B队助理教练第2格：C1。",
        ]
        player["fouls"][0]["position"] = 0
        with pytest.raises(ValidationError) as error:
            map_paper()
        assert any(e["loc"][-1] == "position" for e in error.value.errors())


@pytest.mark.django_db
def test_existing_draft_keeps_its_unresolved_foul_until_reviewed(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    _, _, _, _, sheet = create_scoresheet(rules_profile="fiba_2026")
    run = sheet.recognition_runs.get()
    unresolved = ["/teams/0/players/row/1/fouls/position/1"]
    doc = valid_document(sheet)
    doc["recognition"] = {"run_id": str(run.pk), "problem_paths": unresolved}
    assert "FOUL_MARK_UNREADABLE" in {e["code"] for e in validate_document(doc, {})["errors"]}
    cleared, _, _ = apply_changes(doc, [{"path": "/recognition/problem_paths", "value": []}])
    assert "FOUL_MARK_UNREADABLE" not in {
        e["code"] for e in validate_document(cleared, {})["errors"]
    }
    doc["teams"][0]["players"][0]["fouls"] = [{"slot": 1, "code": "DI", "cancelled": True}]
    assert "FOUL_MARK_UNREADABLE" not in {e["code"] for e in validate_document(doc, {})["errors"]}


@pytest.mark.django_db
def test_legacy_clients_future_rules_and_immutable_draft(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    setup, _, _, _, sheet = create_scoresheet()
    client = Client()
    client.force_login(setup["admin"])
    base = f"/api/v1/scoresheets/{sheet.pk}"
    legacy = {"surface": "WEB", "client_id": "old"}
    _assert_rules_client(sheet.draft, 1)
    sheet.draft["teams"][0]["players"][0]["fouls"] = [{"slot": 1, "code": "GD"}]
    sheet.save(update_fields=["draft"])
    denied = client.post(base + "/lease", legacy, content_type="application/json")
    assert denied.status_code == 200 and denied.json()["read_only"]
    assert "升级" in denied.json()["read_only_reason"]
    assert client.get(base).json()["draft"]["teams"][0]["players"][0]["fouls"][0]["code"] == "GD"
    req = {**legacy, "lease_token": "old", "expected_version": sheet.draft_version}
    response = client.post(base + "/validate", req, content_type="application/json")
    assert (
        response.status_code == 409
        and response.json()["code"] == "SCORESHEET_CLIENT_UPGRADE_REQUIRED"
    )
    sheet.draft["rules_profile"] = "fiba_future"
    sheet.draft["future_evidence"] = {"literal": "?"}
    sheet.save(update_fields=["draft"])
    assert client.get(base).json()["draft"]["future_evidence"] == {"literal": "?"}
    assert client.get(base + "/exports/pdf").status_code == 409
    with pytest.raises(ScoresheetError, match="升级"):
        _assert_rules_client(sheet.draft, 2)
    assert client.post(
        base + "/lease", {**legacy, "rules_capability": 2}, content_type="application/json"
    ).json()["read_only"]
    assert GameScoresheet.objects.get(pk=sheet.pk).draft_version == sheet.draft_version


@pytest.mark.django_db
def test_existing_rules_lock_and_legacy_conversion(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    _, game, _, _, sheet = create_scoresheet()
    initial_version = sheet.draft_version
    cfg = season_configuration(game.season)
    assert cfg["scoresheet_rules_locked"]
    with pytest.raises(SeasonManagementError) as error:
        _normalize_configuration(
            {**_update_payload(cfg), "scoresheet_rules": "fiba_2026"}, season=game.season
        )
    assert error.value.code == "SCORESHEET_RULES_LOCKED"
    Season.objects.filter(pk=game.season_id).update(status=Season.Status.SETUP)
    game.season.refresh_from_db()
    assert season_configuration(game.season)["scoresheet_rules_locked"]
    old = {
        "teams": {
            "A": {
                "players": [{"name": "甲", "fouls": ["P1", "P2", "Pc", "U", "T1", "GD"]}],
                "head_coach": {"fouls": ["B2", "B", "C", "GD"]},
            }
        }
    }
    doc = ensure_v2_document(old, sheet.game_prior_snapshot, sheet.roster_snapshot)
    player = doc["teams"][0]["players"][0]
    assert doc["rules_profile"] == "fiba_2024"
    assert player["fouls"][0]["free_throws"] == 1 and player["fouls"][2]["cancelled"]
    assert [(m["slot"], m["code"]) for m in player["post_foul_markers"]] == [(1, "GD")]
    assert doc["teams"][0]["coach_post_foul_markers"][0]["code"] == "GD"
    assert GameScoresheet.objects.get(pk=sheet.pk).draft_version == initial_version


@pytest.mark.django_db
def test_profile_is_bound_to_season_and_not_editable_on_sheet(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    _, _, _, _, sheet = create_scoresheet(rules_profile="fiba_2026")
    for path in ("/rules_profile", "/schema_version"):
        with pytest.raises(ScoresheetDocumentError) as error:
            apply_changes(sheet.draft, [{"path": path, "value": "fiba_2024"}])
        assert error.value.code == "SCORESHEET_FIELD_LOCKED"
    changed, _, _ = apply_changes(
        sheet.draft,
        [
            {
                "path": "/",
                "value": {**sheet.draft, "rules_profile": "fiba_2024", "schema_version": "1.0.0"},
            }
        ],
    )
    assert changed["rules_profile"] == "fiba_2026"
    assert changed["schema_version"] == sheet.draft["schema_version"]


@pytest.mark.django_db
def test_created_and_copied_seasons_select_current_rules_independently():
    admin = _superadmin()

    def new(year, template=None, **kwargs):
        return create_season(
            actor=admin,
            name=f"测试赛季 {year}",
            competition_type="PKU_CUP",
            year=year,
            starts_on=date(year, 1, 1),
            ends_on=date(year, 12, 31),
            template_season_id=template,
            **kwargs,
        )

    current = new(2030)
    old = new(2031, scoresheet_rules="fiba_2024")
    copied = new(2032, old.pk)
    assert current.scoresheet_rules == copied.scoresheet_rules == "fiba_2026"
    assert old.scoresheet_rules == "fiba_2024"
    cfg = season_configuration(current)
    assert not cfg["scoresheet_rules_locked"]
    assert (
        _normalize_configuration(
            {**_update_payload(cfg), "scoresheet_rules": "fiba_2024"},
            season=current,
        )["scoresheet_rules"]
        == "fiba_2024"
    )
    current.status = Season.Status.ARCHIVED
    assert season_configuration(current)["scoresheet_rules_locked"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("restore_migration_leaf_nodes")
def test_two_migrations_preserve_old_seasons_and_legacy_inserts():
    from core.services.scoresheet_rules import scoresheet_rules_active

    def migrate(name):
        executor = MigrationExecutor(connection)
        target = ("core", name)
        executor.migrate([target])
        return executor.loader.project_state([target]).apps.get_model("core", "Season")

    def create(model, year):
        return model.objects.create(
            name=f"迁移赛季 {year}",
            competition_type="PKU_CUP",
            year=year,
            status="SETUP",
            starts_on=date(year, 3, 1),
            ends_on=date(year, 5, 1),
        )

    old_model = migrate("0050_activate_period_usage_policy")
    existing = create(old_model, 2033)
    bridge = migrate("0051_season_scoresheet_rules")
    assert not scoresheet_rules_active()
    old_writer = create(old_model, 2034)
    assert set(bridge.objects.values_list("scoresheet_rules", flat=True)) == {"fiba_2024"}
    active = migrate("0052_activate_scoresheet_rules")
    assert scoresheet_rules_active()
    assert create(active, 2035).scoresheet_rules == "fiba_2026"
    assert active.objects.get(pk=existing.pk).scoresheet_rules == "fiba_2024"
    assert active.objects.get(pk=old_writer.pk).scoresheet_rules == "fiba_2024"

@pytest.mark.parametrize("code", ["T", "FL", "C", "B", "BD"])
def test_free_throw_digit_fits_inside_the_foul_circle(code):
    entry = FoulEntry(slot=1, code=code, mark_style="circled", free_throws=2)
    shapes = _foul_primitives(entry, 0, 12, 10, "paper")
    circle = next(p for p in shapes if p["type"] == "circle")
    letter = next(p for p in shapes if p.get("value") == code)
    digit = next(p for p in shapes if p.get("value") == "2")
    assert digit["x"] > letter["x"] and digit["y"] > letter["y"]
    assert digit["anchor"] == "middle"
    # Both the rightmost and bottom edges of the printed digit clear the stroke.
    right = digit["x"] + digit["size"] * 0.30
    assert hypot(right - circle["cx"], digit["y"] - circle["cy"]) < (
        circle["radius"] - circle["width"] / 2
    )


@pytest.mark.parametrize(
    ("slots", "start_x"),
    [
        ([], 255.24), ([1], 270.6), ([1, 2], 285.96), ([1, 2, 3], 301.2),
        ([4, 1], 316.68), ([1, 2, 3, 4, 5], None),
    ],
)
def test_player_foul_closure_reaches_both_edges_in_one_stroke(slots, start_x):
    side = team("")
    player = side.players[0]
    player.fouls = [FoulEntry(slot=slot, code="P") for slot in slots]
    document = ScoresheetDocument(id="foul-closure", teams=[side, TeamEntry(side="B")])
    lines = [
        mark for mark in build_scene(document)
        if mark["type"] == "line" and mark["field_id"].startswith("team.A.player.04.foul.")
    ]
    if start_x is None:
        assert lines == []
        return

    assert len(lines) == 1
    stroke = lines[0]
    rows = load_template_definition()["team_layouts"]["A"]["player_rows"]
    center = (rows[player.row - 1] + rows[player.row]) / 2
    # Printed grid-line centers in the PKUBA PDF, independent of the editor hitboxes.
    assert (stroke["x1"], stroke["x2"]) == (start_x, 332.28)
    assert stroke["y1"] == stroke["y2"] == center
    assert stroke["svg_cap"] == "butt"
