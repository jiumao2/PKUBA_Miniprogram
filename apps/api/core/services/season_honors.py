"""Home-page results are derived from official games, never a second leaderboard."""

from core.models import AdminAuditLog, Game, Season
from core.services.brackets import build_brackets
from core.services.standings import build_standings

DISPLAY_ORDER = {"男甲": 0, "女甲": 1, "男乙": 2, "女乙": 3, "男篮": 0, "女篮": 1}
OFFICIAL_RESULTS = (Game.Status.COMPLETED, Game.Status.FORFEIT)


def last_archived_season() -> Season | None:
    # Corrections can change updated_at, and the configured dates need not match publication.
    archived = Season.objects.filter(status=Season.Status.ARCHIVED)
    last_id = (
        AdminAuditLog.objects.filter(
            action="SEASON_LIFECYCLE_APPLIED",
            object_type="Season",
            after__status=Season.Status.ARCHIVED,
        )
        .order_by("-created_at", "-id")
        .values_list("object_id", flat=True)
        .first()
    )
    if last_id:
        return archived.filter(pk=last_id).first()
    return archived.order_by("-ends_on", "-created_at", "-id").first()


def _loser(game):
    if game["winner_team_id"] == game["home_team_id"]:
        return game["away_name"]
    return game["home_name"]


def _round_robin_third(groups, finalists):
    if len(groups) != 1:
        return []
    group = groups[0]
    entries = group["entries"]
    matches = group["matches"]
    # Every pair must have an official result before standings are definitive.
    teams = {row["team_id"] for row in entries}
    if len(matches) != len(teams) * (len(teams) - 1) // 2:
        return []
    played = {
        frozenset((game["home_team_id"], game["away_team_id"]))
        for game in matches
        if game["status"] in OFFICIAL_RESULTS
        and game["home_team_id"] in teams
        and game["away_team_id"] in teams
    }
    if len(played) != len(matches):
        return []
    if {row["team_id"] for row in entries if row["rank"] <= 2} != finalists:
        return []
    return [row["team_name"] for row in entries if row["rank"] == 3]


def build_season_honors(season: Season) -> list[dict]:
    # During the season avoid building brackets and standings on every home visit.
    finished = Game.objects.filter(
        season=season, stage=Game.Stage.FINAL, status__in=OFFICIAL_RESULTS
    ).values_list("division_id", flat=True)
    divisions = {division.id for division in season.divisions.all()}
    if not divisions or set(finished) != divisions:
        return []

    honors = []
    standings = None
    brackets = build_brackets(season)["divisions"]
    for division in sorted(brackets, key=lambda d: DISPLAY_ORDER.get(d["name"], 4)):
        games = [game for phase in division["rounds"] for game in phase["games"]]
        if any(
            game["review_required"]
            or game["status"] not in OFFICIAL_RESULTS
            or not game["winner_team_id"]
            for game in games
        ):
            return []
        finals = [game for game in games if game["stage"] == Game.Stage.FINAL]
        if len(finals) != 1:
            return []
        final = finals[0]
        finalists = {final["home_team_id"], final["away_team_id"]}
        semis = [game for game in games if game["stage"] == Game.Stage.SEMIFINAL]
        if semis:
            participants = {
                team_id
                for game in semis
                for team_id in (game["home_team_id"], game["away_team_id"])
            }
            if (
                len(semis) != 2
                or len(participants) != 4
                or {game["winner_team_id"] for game in semis} != finalists
            ):
                return []
            third = [_loser(game) for game in semis]
        else:
            if len(games) != 1:
                return []
            if standings is None:
                standings = {
                    item["id"]: item["groups"] for item in build_standings(season)["divisions"]
                }
            third = _round_robin_third(standings.get(division["id"], []), finalists)
            if not third:
                return []
        honors.append(
            {
                "division_name": division["name"],
                "gender": division["gender"],
                "champion": final["winner_name"],
                "runner_up": _loser(final),
                "third_place": third,
            }
        )
    return honors
