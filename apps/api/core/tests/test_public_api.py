from datetime import timedelta

import pytest
from django.test import Client
from django.utils import timezone

from core.models import Account, Division, Game, Season, Team
from core.services.season_lifecycle import apply_season_lifecycle, preview_season_lifecycle
from core.tests.factories import placeholder_game, season

pytestmark = pytest.mark.django_db


def test_offseason_returns_explicit_404():
    response = Client().get("/api/v1/public/season")
    assert response.status_code == 404
    assert response.json()["code"] == "NO_PUBLIC_SEASON"


def test_published_schedule_exposes_placeholders():
    target_season = season(status=Season.Status.PUBLISHED)
    game = placeholder_game(target_season)

    response = Client().get("/api/v1/public/games")

    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 1
    assert payload["items"][0]["id"] == str(game.id)
    assert payload["items"][0]["home_name"] == "A 组 1 号签"
    assert payload["items"][0]["away_name"] == "A 组 2 号签"
    assert payload["items"][0]["participants_resolved"] is False
    assert payload["items"][0]["division_gender"] == Division.Gender.MEN
    assert payload["items"][0]["home_score"] is None
    assert payload["items"][0]["away_score"] is None

    dashboard = Client().get("/api/v1/public/home")
    assert dashboard.status_code == 200
    assert dashboard.json()["mode"] == "TODAY"
    assert dashboard.json()["total_games"] == 1
    assert dashboard.json()["calendar_start_date"] == game.date.isoformat()
    assert dashboard.json()["calendar_end_date"] == game.date.isoformat()
    assert dashboard.json()["daily_game_counts"] == [
        {"date": game.date.isoformat(), "game_count": 1}
    ]


def test_home_dashboard_aggregates_public_games_by_date():
    target_season = season()
    game = placeholder_game(target_season)
    shared = {
        "season": target_season,
        "division": game.division,
        "period": game.period,
        "start_time": game.start_time,
        "home_slot": game.home_slot,
        "away_slot": game.away_slot,
    }
    Game.objects.create(
        **shared,
        code="TEST-G002",
        date=game.date,
        venue_name="五四东二",
    )
    Game.objects.create(
        **shared,
        code="TEST-G003",
        date=game.date + timedelta(days=2),
        venue_name="五四东一",
    )
    Game.objects.create(
        **shared,
        code="TEST-G004",
        date=game.date + timedelta(days=3),
        venue_name="五四东一",
        status=Game.Status.VOID,
    )

    payload = Client().get("/api/v1/public/home").json()

    assert payload["daily_game_counts"] == [
        {"date": game.date.isoformat(), "game_count": 2},
        {"date": (game.date + timedelta(days=1)).isoformat(), "game_count": 0},
        {"date": (game.date + timedelta(days=2)).isoformat(), "game_count": 1},
    ]
    assert payload["calendar_start_date"] == game.date.isoformat()
    assert payload["calendar_end_date"] == (game.date + timedelta(days=2)).isoformat()


def test_archived_schedule_without_honors_is_browsable_not_claimable():
    archived = season()
    game = placeholder_game(archived)
    game.date -= timedelta(days=380)
    game.save(update_fields=["date"])
    actor = Account.objects.create_user(username="archiver", role=Account.Role.SUPERADMIN)
    options = {
        "expected_season_version": archived.version,
        "target_status": Season.Status.ARCHIVED,
    }
    preview = preview_season_lifecycle(season=archived, **options)
    assert preview["can_apply"]
    assert Client().get("/api/v1/public/season").json()["id"] == str(archived.pk)
    apply_season_lifecycle(
        actor=actor, season_id=archived.id, impact_hash=preview["impact_hash"], **options
    )
    response = Client().get("/api/v1/public/games")
    assert response.status_code == 200
    assert response.json()["items"][0]["id"] == str(game.pk)
    assert Client().get("/api/v1/public/season").status_code == 404
    assert Client().get("/api/v1/public/season?browse=true").json()["id"] == str(archived.pk)
    schedule = Client().get("/api/v1/public/schedule-days").json()
    assert schedule["archived"] is True
    assert schedule["focus_date"] == game.date.isoformat()
    assert [day["date"] for day in schedule["days"]] == [game.date.isoformat()]


def test_season_browsing_is_paginated_and_rejects_private_seasons_and_void_games():
    public = season()
    archived = season(Season.Status.ARCHIVED)
    private = season(Season.Status.SETUP, "筹备")
    public_game = placeholder_game(public)
    old_game = placeholder_game(archived)
    private_game = placeholder_game(private)
    client = Client()
    url = "/api/v1/public/"
    for page, expected in [(1, [public]), (2, [archived]), (3, [])]:
        result = client.get(url + "seasons", {"page": page, "page_size": 1}).json()
        assert result["total"] == 2
        assert [item["id"] for item in result["items"]] == [str(s.id) for s in expected]
        assert all(set(item) == {"id", "name", "year", "status"} for item in result["items"])
    for endpoint in (
        "home", "season", "games", "schedule-days", "standings", "brackets",
        "leaderboards/teams", "leaderboards/players", "scoresheet-games", "scoresheet-stats",
    ):
        denied = client.get(url + endpoint, {"season_id": private.id})
        assert denied.status_code == 404
        assert denied.json()["code"] == "NO_PUBLIC_SEASON"
    assert client.get(url + "games").json()["items"][0]["id"] == str(public_game.id)
    selected = {"season_id": archived.id}
    for endpoint in ("games", "schedule-days"):
        result = client.get(url + endpoint, selected).json()
        rows = result["items"] if endpoint == "games" else result["days"][0]["games"]
        assert [game["id"] for game in rows] == [str(old_game.id)]
    for endpoint in (
        "standings", "brackets", "leaderboards/teams", "leaderboards/players", "scoresheet-games"
    ):
        assert client.get(url + endpoint, selected).json()["season_id"] == str(archived.id)
    wrong_division = {**selected, "division_id": public_game.division_id}
    assert client.get(url + "leaderboards/teams", wrong_division).status_code == 404
    assert client.get(url + "schedule-days", wrong_division).json()["days"] == []
    Game.objects.filter(pk=old_game.pk).update(status=Game.Status.VOID)
    assert client.get(url + "games", selected).json()["total"] == 0
    for game in (private_game, old_game):
        for suffix in ("", "/detail"):
            assert client.get(url + f"games/{game.id}{suffix}").status_code == 404


def test_public_schedule_is_paginated_without_losing_filters():
    target_season = season()
    game = placeholder_game(target_season)
    for index in range(2, 5):
        Game.objects.create(
            season=target_season,
            division=game.division,
            code=f"TEST-G{index:03}",
            date=game.date + timedelta(days=index),
            period=game.period,
            start_time=game.start_time,
            venue_name=f"五四东{index}",
            home_slot=game.home_slot,
            away_slot=game.away_slot,
        )

    payload = Client().get(
        "/api/v1/public/games",
        {"division_id": game.division_id, "page": 2, "page_size": 2},
    ).json()

    assert payload["total"] == 4
    assert payload["page"] == 2
    assert payload["page_size"] == 2
    assert [row["code"] for row in payload["items"]] == ["TEST-G003", "TEST-G004"]


def test_home_dashboard_reports_finished_when_no_current_or_future_games():
    target_season = season()
    game = placeholder_game(target_season)
    teams = [
        Team.objects.create(
            season=target_season,
            division=game.division,
            name=f"完赛球队 {index}",
        )
        for index in range(1, 3)
    ]
    Game.objects.filter(id=game.id).update(
        date=timezone.localdate() - timedelta(days=1),
        home_team_id=teams[0].id,
        away_team_id=teams[1].id,
        status=Game.Status.COMPLETED,
        home_score=72,
        away_score=68,
    )
    response = Client().get("/api/v1/public/home")
    assert response.status_code == 200
    payload = response.json()
    assert payload["mode"] == "RECENT_RESULTS"
    assert payload["total_games"] == 1
    assert payload["games"][0]["home_score"] == 72
    assert payload["games"][0]["away_score"] == 68
    assert payload["daily_game_counts"] == [
        {"date": (timezone.localdate() - timedelta(days=1)).isoformat(), "game_count": 1}
    ]


def test_home_calendar_ignores_void_boundaries_and_returns_null_for_no_games():
    target_season = season()
    game = placeholder_game(target_season)
    Game.objects.filter(id=game.id).update(status=Game.Status.VOID)

    payload = Client().get("/api/v1/public/home").json()

    assert payload["mode"] == "EMPTY"
    assert payload["calendar_start_date"] is None
    assert payload["calendar_end_date"] is None
    assert payload["daily_game_counts"] == []


def _create_game_on(game: Game, *, code: str, match_date):
    return Game.objects.create(
        season=game.season,
        division=game.division,
        code=code,
        date=match_date,
        period=game.period,
        start_time=game.start_time,
        venue_name=f"测试场地 {code}",
        home_slot=game.home_slot,
        away_slot=game.away_slot,
    )


def test_home_summary_accumulates_complete_dates_without_splitting_a_day():
    target_season = season()
    game = placeholder_game(target_season)
    today = timezone.localdate()
    Game.objects.filter(id=game.id).update(date=today)
    game.refresh_from_db()
    for index in range(1, 4):
        _create_game_on(game, code=f"TODAY-{index}", match_date=today)
    for index in range(3):
        _create_game_on(
            game,
            code=f"TOMORROW-{index}",
            match_date=today + timedelta(days=1),
        )

    payload = Client().get("/api/v1/public/home").json()

    assert payload["mode"] == "TODAY"
    assert payload["display_date"] == today.isoformat()
    assert payload["total_games"] == 7
    assert [row["date"] for row in payload["games"]] == [
        *([today.isoformat()] * 4),
        *([(today + timedelta(days=1)).isoformat()] * 3),
    ]


def test_home_summary_starts_at_next_matchday_when_today_has_no_game():
    target_season = season()
    game = placeholder_game(target_season)
    today = timezone.localdate()
    first_date = today + timedelta(days=1)
    second_date = today + timedelta(days=3)
    Game.objects.filter(id=game.id).update(date=first_date)
    game.refresh_from_db()
    _create_game_on(game, code="NEXT-1", match_date=first_date)
    for index in range(5):
        _create_game_on(game, code=f"NEXT-LATER-{index}", match_date=second_date)

    payload = Client().get("/api/v1/public/home").json()

    assert payload["mode"] == "NEXT_DAY"
    assert payload["display_date"] == first_date.isoformat()
    assert payload["total_games"] == 7
    assert {row["date"] for row in payload["games"]} == {
        first_date.isoformat(),
        second_date.isoformat(),
    }


def test_schedule_days_centres_today_and_loads_both_directions_without_overlap():
    target_season = season()
    game = placeholder_game(target_season)
    today = timezone.localdate()
    Game.objects.filter(id=game.id).update(date=today)
    for offset in [value for value in range(-10, 11) if value != 0]:
        _create_game_on(
            game,
            code=f"WINDOW-{offset + 10:02}",
            match_date=today + timedelta(days=offset),
        )

    client = Client()
    initial = client.get("/api/v1/public/schedule-days").json()
    before = client.get(
        "/api/v1/public/schedule-days",
        {"direction": "before", "cursor": initial["previous_cursor"]},
    ).json()
    after = client.get(
        "/api/v1/public/schedule-days",
        {"direction": "after", "cursor": initial["next_cursor"]},
    ).json()

    assert initial["today"] == today.isoformat()
    assert initial["focus_date"] == today.isoformat()
    assert [row["date"] for row in initial["days"]] == [
        (today + timedelta(days=offset)).isoformat() for offset in [-2, -1, 0, 1, 2]
    ]
    date_sets = [
        {row["date"] for row in payload["days"]}
        for payload in (before, initial, after)
    ]
    assert not (date_sets[0] & date_sets[1])
    assert not (date_sets[1] & date_sets[2])
    assert before["has_previous"] is True
    assert after["has_next"] is True
    assert initial["total_games"] == 21


def test_schedule_days_keeps_today_as_an_empty_focus_between_matchdays():
    target_season = season()
    game = placeholder_game(target_season)
    today = timezone.localdate()
    Game.objects.filter(id=game.id).update(date=today - timedelta(days=2))
    _create_game_on(
        game,
        code="NEXT-GAME",
        match_date=today + timedelta(days=2),
    )

    payload = Client().get("/api/v1/public/schedule-days").json()

    assert payload["focus_date"] == today.isoformat()
    assert [row["date"] for row in payload["days"]] == [
        (today - timedelta(days=2)).isoformat(),
        today.isoformat(),
        (today + timedelta(days=2)).isoformat(),
    ]
    assert payload["days"][1]["games"] == []


def test_schedule_days_keeps_today_before_future_games_and_handles_empty_schedule():
    target_season = season()
    game = placeholder_game(target_season)
    today = timezone.localdate()
    Game.objects.filter(id=game.id).update(date=today + timedelta(days=3))
    _create_game_on(
        game,
        code="LATER-GAME",
        match_date=today + timedelta(days=6),
    )

    payload = Client().get("/api/v1/public/schedule-days").json()
    assert payload["focus_date"] == today.isoformat()
    assert payload["days"][0] == {"date": today.isoformat(), "games": []}

    Game.objects.all().update(status=Game.Status.VOID)
    empty = Client().get("/api/v1/public/schedule-days").json()
    assert empty["focus_date"] is None
    assert empty["days"] == []
    assert empty["total_games"] == 0


def test_schedule_days_resolves_explicit_anchor_to_nearest_public_matchday():
    target_season = season()
    game = placeholder_game(target_season)
    today = timezone.localdate()
    first_date = today + timedelta(days=3)
    middle_date = today + timedelta(days=7)
    last_date = today + timedelta(days=12)
    Game.objects.filter(id=game.id).update(date=first_date)
    _create_game_on(game, code="ANCHOR-MIDDLE", match_date=middle_date)
    _create_game_on(game, code="ANCHOR-LAST", match_date=last_date)
    void_game = _create_game_on(
        game,
        code="ANCHOR-VOID",
        match_date=today + timedelta(days=5),
    )
    Game.objects.filter(id=void_game.id).update(status=Game.Status.VOID)

    client = Client()

    exact = client.get(
        "/api/v1/public/schedule-days",
        {"anchor_date": first_date.isoformat()},
    ).json()
    tied = client.get(
        "/api/v1/public/schedule-days",
        {"anchor_date": (today + timedelta(days=5)).isoformat()},
    ).json()
    before = client.get(
        "/api/v1/public/schedule-days",
        {"anchor_date": (today - timedelta(days=30)).isoformat()},
    ).json()
    after = client.get(
        "/api/v1/public/schedule-days",
        {"anchor_date": (today + timedelta(days=30)).isoformat()},
    ).json()

    assert exact["focus_date"] == first_date.isoformat()
    assert tied["focus_date"] == middle_date.isoformat()
    assert before["focus_date"] == first_date.isoformat()
    assert after["focus_date"] == last_date.isoformat()
    assert all(
        row["date"] != (today + timedelta(days=5)).isoformat()
        for row in tied["days"]
    )

    Game.objects.all().update(status=Game.Status.VOID)
    empty = client.get(
        "/api/v1/public/schedule-days",
        {"anchor_date": middle_date.isoformat()},
    ).json()
    assert empty["focus_date"] is None
    assert empty["days"] == []


def test_schedule_days_range_revalidates_only_loaded_dates():
    target_season = season()
    game = placeholder_game(target_season)
    today = timezone.localdate()
    for offset in [2, 4, 8]:
        _create_game_on(
            game,
            code=f"RANGE-{offset}",
            match_date=today + timedelta(days=offset),
        )

    payload = Client().get(
        "/api/v1/public/schedule-days",
        {
            "direction": "range",
            "date_from": today.isoformat(),
            "date_to": (today + timedelta(days=4)).isoformat(),
        },
    ).json()

    assert [row["date"] for row in payload["days"]] == [
        today.isoformat(),
        (today + timedelta(days=2)).isoformat(),
        (today + timedelta(days=4)).isoformat(),
    ]
