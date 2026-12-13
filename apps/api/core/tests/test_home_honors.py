from datetime import time, timedelta

import pytest
from django.test import Client

from core.models import (
    AdminAuditLog,
    CompetitionGroup,
    Division,
    DrawAssignment,
    Game,
    ParticipantSlot,
    Period,
    Season,
    Team,
)
from core.tests.factories import season

pytestmark = pytest.mark.django_db


def _game(teams, stage, home, away, *, group=None, forfeit=False):
    division = teams[0].division
    target = division.season
    period, _ = Period.objects.get_or_create(
        season=target, code="p1", defaults={"name": "下午", "start_time": time(14)}
    )
    return Game.objects.create(
        season=target,
        division=division,
        stage=stage,
        group=group,
        code=f"{division.code}-{stage}-{home}-{away}",
        date=target.starts_on,
        period=period,
        start_time=period.start_time,
        venue_name="球场",
        home_team=teams[home],
        away_team=teams[away],
        status=Game.Status.FORFEIT if forfeit else Game.Status.COMPLETED,
        home_score=0 if forfeit else 42,
        away_score=20 if forfeit else 36,
    )


def _division(target, code, label):
    division = Division.objects.create(
        season=target,
        code=code,
        name=label,
        sort_order=target.divisions.count(),
        gender=Division.Gender.WOMEN if code.startswith("women") else Division.Gender.MEN,
    )
    return [
        Team.objects.create(season=target, division=division, name=f"{label}{i}") for i in range(4)
    ]


def _playoffs(target, code="men", label="男篮"):
    teams = _division(target, code, label)
    _game(teams, Game.Stage.SEMIFINAL, 0, 1)
    _game(teams, Game.Stage.SEMIFINAL, 2, 3)
    return _game(teams, Game.Stage.FINAL, 0, 2, forfeit=True)


def _home():
    response = Client().get("/api/v1/public/home")
    assert response.status_code == 200
    return response.json()


def test_honors_require_all_finals_and_follow_result_corrections():
    target = season()
    _playoffs(target, "women", "女篮")
    final = _playoffs(target)
    payload = _home()
    assert payload["mode"] == "TODAY"
    assert [row["division_name"] for row in payload["honors"]] == ["男篮", "女篮"]
    assert payload["honors"][0] == {
        "division_name": "男篮",
        "gender": "MEN",
        "champion": "男篮2",
        "runner_up": "男篮0",
        "third_place": ["男篮1", "男篮3"],
    }

    game = Game.objects.filter(pk=final.pk)
    for status in (Game.Status.SCHEDULED, Game.Status.VOID):
        game.update(status=status, home_score=None, away_score=None)
        assert _home()["honors"] == []
    game.update(status=Game.Status.COMPLETED, home_score=50, away_score=48)
    assert _home()["honors"][0]["champion"] == "男篮0"
    Game.objects.filter(division=final.division, stage=Game.Stage.SEMIFINAL).update(
        home_score=30, away_score=40
    )
    assert _home()["honors"] == []


def test_unreviewed_source_conflict_blocks_even_if_both_finalists_won():
    target = season()
    final = _playoffs(target)
    slot = ParticipantSlot.objects.create(division=final.division, code="F1", label="决赛一")
    final.home_slot = slot
    final.save(update_fields=["home_slot"])
    other_semi = Game.objects.get(stage=Game.Stage.SEMIFINAL, home_team=final.away_team)
    DrawAssignment.objects.create(
        season=target,
        slot=slot,
        team=final.home_team,
        source_game=other_semi,
        validation_mode=DrawAssignment.ValidationMode.WINNER_CONFIRMED,
    )
    assert _home()["honors"] == []


def test_four_divisions_use_official_round_robin_third_and_ignore_relegation():
    target = season()
    for code, name in [("men-2", "男乙"), ("women-b", "女乙"), ("men-1", "男甲")]:
        _playoffs(target, code, name)
    teams = _division(target, "women-a", "女甲")
    division = teams[0].division
    group = CompetitionGroup.objects.create(division=division, code="C", name="C组")
    for index, team in enumerate(teams, 1):
        slot = ParticipantSlot.objects.create(
            division=division, group=group, code=f"C{index}", label=f"C{index}", seed=index
        )
        DrawAssignment.objects.create(season=target, team=team, slot=slot)
    _game(teams, Game.Stage.FINAL, 1, 0)
    _game(teams, Game.Stage.RELEGATION, 3, 2)
    assert _home()["honors"] == []
    for home in range(3):
        for away in range(home + 1, 4):
            _game(teams, Game.Stage.ROUND_ROBIN, home, away, group=group)
    rows = _home()["honors"]
    assert [row["division_name"] for row in rows] == ["男甲", "女甲", "男乙", "女乙"]
    assert rows[1]["champion"] == "女甲1"
    assert rows[1]["third_place"] == ["女甲2"]
    Game.objects.filter(group=group, home_team=teams[2], away_team=teams[3]).update(
        status=Game.Status.SCHEDULED, home_score=None, away_score=None
    )
    assert _home()["honors"] == []


def test_offseason_defaults_to_last_archive_and_next_publication_keeps_history():
    older = season(Season.Status.ARCHIVED, "往届")
    previous = season(Season.Status.ARCHIVED, "上届")
    for target in (older, previous):
        _playoffs(target)
        AdminAuditLog.objects.create(
            action="SEASON_LIFECYCLE_APPLIED",
            object_type="Season",
            object_id=target.id,
            after={"status": Season.Status.ARCHIVED},
        )
    Season.objects.filter(pk=older.pk).update(ends_on=older.ends_on + timedelta(days=90))
    upcoming = season(Season.Status.SETUP, "筹备中的比赛")
    payload = _home()
    assert payload["mode"] == "TODAY"
    assert payload["season"] == {
        "id": str(previous.id),
        "status": "ARCHIVED",
        "name": previous.name,
        "year": previous.year,
        "starts_on": previous.starts_on.isoformat(),
        "ends_on": previous.ends_on.isoformat(),
    }
    assert payload["honors"][0]["champion"] == "男篮2"
    assert len(payload["games"]) == payload["total_games"] == 3
    assert payload["daily_game_counts"][0]["game_count"] == 3
    assert payload["calendar_start_date"] == payload["calendar_end_date"]
    assert payload["calendar_start_date"] == previous.starts_on.isoformat()
    assert Client().get("/api/v1/public/season").status_code == 404
    for path in ("brackets", "standings"):
        assert Client().get(f"/api/v1/public/{path}").json()["season_id"] == str(previous.id)
    assert Client().get("/api/v1/public/games").json()["total"] == 3
    assert Client().get("/api/v1/public/schedule-days").json()["total_games"] == 3
    final = Game.objects.get(season=previous, stage=Game.Stage.FINAL)

    Season.objects.filter(pk=upcoming.pk).update(status=Season.Status.PUBLISHED)
    payload = _home()
    assert payload["season"]["name"] == upcoming.name
    assert payload["honors"] == []
    assert payload["mode"] == "EMPTY"
    assert Client().get("/api/v1/public/season").json()["id"] == str(upcoming.pk)
    history = Client().get("/api/v1/public/home", {"season_id": previous.id}).json()
    assert history["total_games"] == 3
    detail = Client().get(f"/api/v1/public/games/{final.id}/detail").json()
    assert detail["season"]["id"] == str(previous.id)
    assert detail["game"]["status"] == "FORFEIT"
    assert detail["stats"] is None
    assert not detail["game"]["leader_adjustable"]


def test_incomplete_last_season_does_not_fall_back_to_older_results():
    _playoffs(season(Season.Status.ARCHIVED, "往届"))
    previous = season(Season.Status.ARCHIVED, "上届")
    _playoffs(previous)
    Season.objects.filter(pk=previous.pk).update(ends_on=previous.ends_on + timedelta(days=15))
    assert _home()["season"]["name"] == previous.name
    Game.objects.filter(season=previous, stage=Game.Stage.FINAL).update(
        status=Game.Status.VOID, home_score=None, away_score=None
    )
    payload = _home()
    assert payload["season"]["id"] == str(previous.id)
    assert payload["honors"] == []
    assert payload["total_games"] == 2
