"""Legacy editors must remain usable and readable until migration 0052."""

import pytest

from core.services.scoresheets import ScoresheetError, save_draft_changes, validate_scoresheet
from core.tests.test_scoresheets import create_scoresheet, obtain_lease, valid_document

pytestmark = pytest.mark.django_db


@pytest.fixture
def legacy_editor(settings, tmp_path):
    settings.QWEN_API_KEY = ""
    settings.MEDIA_ROOT = tmp_path
    setup, _, _, _, sheet = create_scoresheet(rules_profile="fiba_2024")
    actor = setup["admin"]
    return sheet, {
        "actor": actor,
        "scoresheet_id": sheet.id,
        "client_id": "web-1",
        "surface": "WEB",
        "lease_token": obtain_lease(sheet, actor),
        "expected_version": sheet.draft_version,
    }


@pytest.mark.parametrize(
    "codes,coach,expected",
    [
        (["T", "U"], False, "GD_POSITION_INVALID"),
        (["U"], True, "PLAYER_HEAD_COACH_CONFIRMATION_REQUIRED"),
        (["D", "P"], False, "FOUL_AFTER_D"),
    ],
)
def test_disqualification_checks_follow_activation(
    legacy_editor, monkeypatch, codes, coach, expected
):
    sheet, params = legacy_editor
    draft = valid_document(sheet)
    team = draft["teams"][0]
    team["players"][0]["fouls"] = [
        {"slot": slot, "code": code} for slot, code in enumerate(codes, 1)
    ]
    if coach:
        team["coach_fouls"] = [{"slot": 1, "code": "C"}]
    flag = "core.services.scoresheet_game_context.scoresheet_rules_active"
    monkeypatch.setattr(flag, lambda: False)
    saved = save_draft_changes(
        **params, changes=[{"path": "/", "value": draft}], rules_capability=1
    )
    params["expected_version"] = saved.draft_version
    report = validate_scoresheet(**params, rules_capability=1).validation_report
    assert not report["errors"]

    monkeypatch.setattr(flag, lambda: True)
    report = validate_scoresheet(**params, rules_capability=2).validation_report
    assert expected in {row["code"] for row in report["errors"]}


@pytest.mark.parametrize("key", ["coach_post_foul_markers", "assistant_coach_post_foul_markers"])
def test_third_coach_marker_cannot_break_rollback(legacy_editor, monkeypatch, key):
    sheet, params = legacy_editor
    draft = valid_document(sheet)
    draft["teams"][0][key] = [{"slot": 3, "code": "GD"}]
    changes = [{"path": "/", "value": draft}]
    flag = "core.services.scoresheets.scoresheet_rules_active"
    monkeypatch.setattr(flag, lambda: False)
    with pytest.raises(ScoresheetError) as blocked:
        save_draft_changes(**params, changes=changes, rules_capability=2)
    assert blocked.value.code == "SCORESHEET_RULES_NOT_ACTIVE"
    monkeypatch.setattr(flag, lambda: True)
    with pytest.raises(ScoresheetError) as outdated:
        save_draft_changes(**params, changes=changes, rules_capability=1)
    assert outdated.value.code == "SCORESHEET_CLIENT_UPGRADE_REQUIRED"
    sheet.refresh_from_db()
    assert sheet.draft_version == params["expected_version"]
    assert not sheet.draft["teams"][0][key]
    saved = save_draft_changes(**params, changes=changes, rules_capability=2)
    assert saved.draft["teams"][0][key][0]["slot"] == 3
