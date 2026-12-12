"""FIBA Appendix B.8: paper positions and counted offences are different quantities."""

from .models import FoulEntry, RuleProfileId, TeamEntry, ValidationIssue, ValidationSeverity

PLAYER_FOULS = frozenset({"P", "T", "U", "D", "DI", "FL"})


def paper_foul_label(entry: dict | str) -> str:
    if isinstance(entry, str):
        return entry
    code = entry.get("code", "")
    suffix = "c" if entry.get("cancelled") else str(entry.get("free_throws") or "")
    label = code + suffix
    return f"({label})" if entry.get("mark_style") == "circled" else label


def _positions(formal, post, limit: int) -> dict[int, FoulEntry]:
    return {
        **{entry.slot: entry for entry in formal},
        **{limit + entry.slot: entry for entry in post},
    }


def _qualifiers(row, profile, *, player):
    codes = {"T", "U"} if player else {"C", "B"}
    style = "plain"
    if profile == RuleProfileId.FIBA_2026:
        codes = {"T", "FL"} if player else {"C", "B", "BD"}
        style = "circled"
    return [
        (position, entry)
        for position, entry in sorted(row.items())
        if entry.code in codes and entry.mark_style == style
    ]


def _disqualified(players, coaches):
    personal = sum(entry.code == "C" for _, entry in coaches)
    return (
        len(players) >= 2
        or personal >= 2
        or len(coaches) >= 3
        or bool(players and (personal or len(coaches) >= 2))
    )


def disqualification_issues(team: TeamEntry, index: int, profile: RuleProfileId):
    base = f"/teams/{index}"
    issues = []

    def error(code, path, message):
        issues.append(
            ValidationIssue(
                code=code,
                severity=ValidationSeverity.ERROR,
                paths=[path],
                message=f"{team.side.value} 队{message}",
            )
        )

    def check(row, required, path, title, player_row=None):
        ordered = sorted(row.items())
        actual = [pos for pos, mark in ordered if mark.code == "GD"]
        cutoff, marker = required, "GD"
        for pos, entry in ordered:
            if player_row is not None and entry.code in {"D", "GD"} and (
                cutoff is None or pos <= cutoff
            ):
                cutoff, marker = pos, entry.code
            if cutoff is not None and pos > cutoff and entry.code not in {"D", "F", "GD"}:
                issue_path = (
                    f"{base}/players/row/{player_row}/fouls/position/{pos}"
                    if player_row is not None else path
                )
                error(
                    f"FOUL_AFTER_{marker}", issue_path,
                    f"{title}第 {pos} 格在 {marker} 取消资格后仍记录了犯规，请核对原图。",
                )
            if entry.code == "F" and (pos - 1 not in row or row[pos - 1].code not in {"D", "F"}):
                error("F_POSITION_INVALID", path, f"{title}第 {pos} 格的 F 应填写在 D 后的余格。")
        if actual != ([] if required is None else [required]):
            trigger = paper_foul_label(row[required - 1].model_dump()) if required else ""
            detail = (
                f"第 {required - 1} 格的 {trigger} 触发累计取消资格，"
                f"请在第 {required} 格填写唯一的 GD。"
                if required
                else "没有触发累计取消资格，请核对多余的 GD。"
            )
            error("GD_POSITION_INVALID", path, title + detail)

    def individual(row, qualifiers, path, title, player_row=None):
        for end in range(1, len(qualifiers) + 1):
            current = qualifiers[:end]
            players, coaches = (current, []) if player_row is not None else ([], current)
            if _disqualified(players, coaches):
                check(row, current[-1][0] + 1, path, title, player_row)
                return
        check(row, None, path, title, player_row)

    def supplementary(row, path, title):
        for pos, mark in row.items():
            displaced = pos > 5 or (
                pos > 3 and mark.mark_style == "circled" and mark.code in {"C", "B", "BD"}
            )
            if displaced and not any(
                i < pos and f.code == "BD" and f.mark_style == "plain" for i, f in row.items()
            ):
                error(
                    "COACH_OVERFLOW_WITHOUT_BD",
                    path,
                    f"{title}第 {pos} 格没有先前的附加 BD 占位。",
                )
            if mark.code == "BD" and mark.mark_style == "plain":
                previous = row.get(pos - 1)
                if not previous or (previous.code, previous.mark_style) not in {
                    ("B", "circled"),
                    ("BD", "plain"),
                }:
                    error(
                        "BD_POSITION_INVALID",
                        path,
                        f"{title}第 {pos} 格的附加 BD 应接在带圈的 B 或同次的附加 BD 后。",
                    )

    coach = _positions(team.coach_fouls, team.coach_post_foul_markers, 3)
    assistant = _positions(team.assistant_coach_fouls, team.assistant_coach_post_foul_markers, 3)
    coach_q = _qualifiers(coach, profile, player=False)
    coach_path = f"{base}/coach_fouls"
    individual(
        assistant,
        _qualifiers(assistant, profile, player=False),
        f"{base}/assistant_coach_fouls",
        "助理教练员",
    )
    supplementary(coach, coach_path, "主教练")
    supplementary(assistant, f"{base}/assistant_coach_fouls", "助理教练员")
    linked = None
    rows = []
    for i, p in enumerate(team.players):
        row = _positions(p.fouls, p.post_foul_markers, 5)
        q = _qualifiers(row, profile, player=True)
        rows.append((p, row, q, f"{base}/players/{i}/fouls"))
    candidates = [
        item
        for item in rows
        if item[2] and (any(e.code == "C" for _, e in coach_q) or len(coach_q) >= 2)
    ]
    if candidates:
        identity = team.player_head_coach
        if identity and identity.coach_name == team.head_coach:
            linked = next(
                (
                    item
                    for item in candidates
                    if item[0].row == identity.row
                    and (item[0].name, item[0].jersey_number)
                    == (identity.player_name, identity.jersey_number)
                ),
                None,
            )
        if not linked and not (
            identity and identity.row == 0 and identity.coach_name == team.head_coach
        ):
            error(
                "PLAYER_HEAD_COACH_CONFIRMATION_REQUIRED",
                f"{base}/player_head_coach",
                "请核对主教练与有相关犯规的队员是否为本场同一人。",
            )

    for item in rows:
        if item is not linked:
            player, row, qualifiers, path = item
            individual(row, qualifiers, path, f"第 {player.row} 行队员", player.row)
    if not linked:
        individual(coach, coach_q, coach_path, "主教练")
        return issues

    player, row, player_q, player_path = linked
    possible = []
    for role, own, other in (("player", player_q, coach_q), ("head_coach", coach_q, player_q)):
        if not own or not other:
            continue
        last_period, other_period = own[-1][1].period, other[-1][1].period
        if last_period and other_period and last_period < other_period:
            continue
        preceding = (own[:-1], other) if role == "player" else (other, own[:-1])
        if not _disqualified(*preceding):
            possible.append(role)
    last = possible[0] if len(possible) == 1 else team.player_head_coach.last_role
    if last not in possible:
        error(
            "PLAYER_HEAD_COACH_SEQUENCE_REQUIRED",
            f"{base}/player_head_coach",
            "请复核两栏的犯规顺序，并确认最后触发 GD 的身份。",
        )
        return issues
    check(
        row,
        player_q[-1][0] + 1 if last == "player" else None,
        player_path,
        f"第 {player.row} 行队员",
        player.row,
    )
    check(coach, coach_q[-1][0] + 1 if last == "head_coach" else None, coach_path, "主教练")
    return issues
