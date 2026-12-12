from __future__ import annotations

import copy
import csv
import hashlib
import io
import secrets
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from openpyxl import Workbook

from core.models import (
    Account,
    AdminAuditLog,
    Division,
    Game,
    GameMediaAsset,
    GamePlayerStat,
    GameScoresheet,
    GameTeamStat,
    Period,
    RosterPlayer,
    ScoresheetChangeLog,
    ScoresheetEditLease,
    ScoresheetPublication,
    ScoresheetRecognitionRun,
    ScoresheetRevision,
    Season,
    Team,
)
from core.scoresheet_schema_v2 import (
    REGIONS,
    apply_changes,
    document_digest,
    game_prior_snapshot,
    has_recognition_result,
    merge_recognition_result,
    new_document,
    region_digest,
    roster_prior_snapshot,
)
from core.scoresheet_v2.fouls import PLAYER_FOULS, paper_foul_label
from core.scoresheet_v2.models import supported_document
from core.scoresheet_v2.recognition import PROMPT_VERSION
from core.services.archive_invalidation import invalidate_ready_season_archives
from core.services.game_results import append_game_result_revision
from core.services.inbox_tasks import (
    close_scoresheet_tasks,
    sync_scoresheet_recognition_tasks,
)
from core.services.scoresheet_game_context import (
    CONTEXT_MAX_AGE,
    CONTEXT_SALT,
    current_context_for_scoresheet,
    player_conflicts,
    resolve_player,
    review_binding,
    reviewed_document,
    validation_with_context,
)
from core.services.scoresheet_rules import scoresheet_rules_active

LEASE_SECONDS = 60


class ScoresheetError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _event_locked(
    scoresheet: GameScoresheet,
    event_type: str,
    *,
    actor: Account | None = None,
    client_id: str = "",
    surface: str = "",
    changed_fields: list[dict[str, Any]] | None = None,
    payload: dict[str, Any] | None = None,
) -> ScoresheetChangeLog:
    scoresheet.event_sequence += 1
    scoresheet.save(update_fields=["event_sequence", "updated_at"])
    return ScoresheetChangeLog.objects.create(
        scoresheet=scoresheet,
        event_sequence=scoresheet.event_sequence,
        draft_version=scoresheet.draft_version,
        event_type=event_type,
        actor=actor,
        client_id=client_id[:96],
        surface=surface[:16],
        changed_fields=changed_fields or [],
        payload=payload or {},
    )


def _revision_locked(
    scoresheet: GameScoresheet,
    reason: str,
    *,
    actor: Account | None = None,
    client_id: str = "",
    surface: str = "",
) -> ScoresheetRevision:
    return ScoresheetRevision.objects.create(
        scoresheet=scoresheet,
        draft_version=scoresheet.draft_version,
        event_sequence=scoresheet.event_sequence,
        reason=reason,
        snapshot={
            "source_version": scoresheet.source_version,
            "draft": copy.deepcopy(scoresheet.draft),
            "reviewed_regions": copy.deepcopy(scoresheet.reviewed_regions),
            "validation_report": copy.deepcopy(scoresheet.validation_report),
            "game_prior_snapshot": copy.deepcopy(scoresheet.game_prior_snapshot),
            "roster_snapshot": copy.deepcopy(scoresheet.roster_snapshot),
        },
        actor=actor,
        client_id=client_id[:96],
        surface=surface[:16],
    )


def _active_lease_locked(scoresheet: GameScoresheet) -> ScoresheetEditLease | None:
    try:
        lease = (
            ScoresheetEditLease.objects.select_for_update()
            .select_related("account")
            .get(scoresheet=scoresheet)
        )
    except ScoresheetEditLease.DoesNotExist:
        return None
    if lease.expires_at <= timezone.now():
        holder = {
            "account_id": str(lease.account_id),
            "username": lease.account.username,
            "client_id": lease.client_id,
            "surface": lease.surface,
        }
        lease.delete()
        _event_locked(scoresheet, "LEASE_EXPIRED", payload={"previous_holder": holder})
        return None
    return lease


def _assert_version(scoresheet: GameScoresheet, expected_version: int) -> None:
    if scoresheet.draft_version != expected_version:
        raise ScoresheetError(
            "VERSION_CONFLICT",
            f"草稿已从版本 {expected_version} 更新到 {scoresheet.draft_version}，请先同步。",
            status=409,
        )


def _assert_scoresheet_operable(
    scoresheet: GameScoresheet,
    *,
    actor: Account | None = None,
    surface: str = "",
    allow_archived_correction: bool = False,
) -> None:
    season_status = scoresheet.game.season.status
    if scoresheet.game.status in {Game.Status.FORFEIT, Game.Status.VOID}:
        raise ScoresheetError(
            "SCORESHEET_NOT_REQUIRED",
            "本场已弃权或作废，无需记录表核对或发布；原图和历史内容已保留。",
            status=409,
        )
    if season_status == scoresheet.game.season.Status.PUBLISHED:
        pass
    elif (
        season_status == scoresheet.game.season.Status.ARCHIVED
        and allow_archived_correction
        and actor is not None
        and actor.is_pkuba_superadmin
        and surface == ScoresheetEditLease.Surface.WEB
        and scoresheet.current_publication_id is not None
    ):
        pass
    else:
        message = (
            "已归档赛季整体只读；只有超级管理员通过网页端明确确认后，"
            "才能纠正已有正式发布版本的记录表。"
            if season_status == scoresheet.game.season.Status.ARCHIVED
            else "只有已公开赛季可以维护记录表或赛果。"
        )
        code = (
            "SEASON_ARCHIVED"
            if season_status == scoresheet.game.season.Status.ARCHIVED
            else "SEASON_NOT_PUBLISHED"
        )
        raise ScoresheetError(
            code,
            message,
            status=409,
        )
    if not scoresheet.game.home_team_id or not scoresheet.game.away_team_id:
        raise ScoresheetError(
            "GAME_PARTICIPANTS_UNRESOLVED",
            "比赛双方尚未完成签位映射，不能维护记录表或赛果。",
            status=409,
        )


def _assert_correction_permission(scoresheet: GameScoresheet, actor: Account) -> None:
    if scoresheet.current_publication_id and not actor.is_pkuba_superadmin:
        raise ScoresheetError(
            "SUPERADMIN_REQUIRED",
            "已发布记录表的纠错和重新发布仅限超级管理员。",
            status=403,
        )


def _record_archived_correction_opened(
    scoresheet: GameScoresheet,
    lease: ScoresheetEditLease,
    *,
    actor: Account,
    client_id: str,
    surface: str,
    event_type: str,
) -> None:
    _event_locked(
        scoresheet,
        event_type,
        actor=actor,
        client_id=client_id,
        surface=surface,
        payload={"lease_id": str(lease.id), "expires_at": lease.expires_at.isoformat()},
    )
    AdminAuditLog.objects.create(
        actor=actor,
        action="ARCHIVED_SCORESHEET_CORRECTION_OPENED",
        object_type="GameScoresheet",
        object_id=scoresheet.id,
        before={
            "season_status": scoresheet.game.season.status,
            "current_publication_id": str(scoresheet.current_publication_id),
            "draft_version": scoresheet.draft_version,
        },
        after={
            "lease_id": str(lease.id),
            "client_id": client_id[:96],
            "surface": surface,
        },
        metadata={"game_id": str(scoresheet.game_id)},
    )


ACTIVE_RECOGNITION_STATUSES = {
    ScoresheetRecognitionRun.Status.QUEUED,
    ScoresheetRecognitionRun.Status.RUNNING,
    ScoresheetRecognitionRun.Status.RETRY_WAIT,
}
SOURCE_PREREQUISITE_ERRORS = {"ROSTER_MISSING", "IMAGE_INVALID", "SOURCE_MISSING"}
HUMAN_CHANGE_TYPES = {
    "FIELD_EDIT",
    "UNDO",
    "REDO",
    "RECOGNITION_MERGE",
}


def _keyed(items: list[dict[str, Any]], *keys: str) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(items):
        identity = "-".join(str(item.get(key, "")) for key in keys) or str(index + 1)
        result[identity] = item
    return result


def _normalize_fouls(entries: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return _keyed(entries, "slot")


def _normalize_player(player: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(player)
    normalized["fouls"] = _normalize_fouls(list(player.get("fouls") or []))
    normalized["post_foul_markers"] = _normalize_fouls(
        list(player.get("post_foul_markers") or [])
    )
    return normalized


def _normalize_team(team: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(team)
    normalized.pop("side", None)
    normalized["players"] = {
        str(player.get("row", index + 1)): _normalize_player(player)
        for index, player in enumerate(team.get("players") or [])
    }
    normalized["timeouts"] = _keyed(list(team.get("timeouts") or []), "scope", "slot")
    normalized["team_fouls"] = _keyed(list(team.get("team_fouls") or []), "period")
    normalized["coach_fouls"] = _normalize_fouls(list(team.get("coach_fouls") or []))
    normalized["coach_post_foul_markers"] = _normalize_fouls(
        list(team.get("coach_post_foul_markers") or [])
    )
    normalized["assistant_coach_fouls"] = _normalize_fouls(
        list(team.get("assistant_coach_fouls") or [])
    )
    normalized["assistant_coach_post_foul_markers"] = _normalize_fouls(
        list(team.get("assistant_coach_post_foul_markers") or [])
    )
    return normalized


def _normalize_score_events(
    events: list[dict[str, Any]],
) -> dict[str, dict[str, dict[str, dict[str, Any]]]]:
    """Key score cells by their immutable paper coordinates.

    Sequence numbers are derived and can change when an administrator fills an
    earlier cumulative cell.  Team + printed cumulative score is the stable
    identity shared by the editor, recognition diagnostics and change log.
    """

    result: dict[str, dict[str, dict[str, dict[str, Any]]]] = {
        "A": {"cumulative": {}},
        "B": {"cumulative": {}},
    }
    counts: dict[tuple[str, int], int] = {}
    for event in events:
        side = str(event.get("team") or "")
        cumulative = event.get("cumulative_score")
        if side not in result or not isinstance(cumulative, int):
            continue
        key = (side, cumulative)
        counts[key] = counts.get(key, 0) + 1
        identity = str(cumulative) if counts[key] == 1 else f"{cumulative}#{counts[key]}"
        normalized = dict(event)
        normalized.pop("team", None)
        normalized.pop("cumulative_score", None)
        result[side]["cumulative"][identity] = normalized
    return result


def _semantic_document(document: dict[str, Any]) -> dict[str, Any]:
    """Return editable scoresheet content with ScoresheetReader's stable domain keys."""

    recognition = document.get("recognition") or {}
    return {
        "header": document.get("header") or {},
        "teams": {
            str(team.get("side")): _normalize_team(team)
            for team in document.get("teams") or []
            if isinstance(team, dict) and team.get("side") in {"A", "B"}
        },
        "score_events": _normalize_score_events(list(document.get("score_events") or [])),
        "stated_period_scores": _keyed(
            list(document.get("stated_period_scores") or []), "period"
        ),
        "final_score": document.get("final_score") or {},
        "officials": _keyed(list(document.get("officials") or []), "role"),
        "table_personnel": list(recognition.get("table_personnel") or []),
        "recognition_review": {
            "problem_paths": list(recognition.get("problem_paths") or []),
            "issues": list(recognition.get("issues") or []),
        },
    }


def _escape_path(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


def _semantic_diff(
    before: Any,
    after: Any,
    path: str,
    output: list[dict[str, Any]],
) -> None:
    if before == after:
        return
    if isinstance(before, Mapping) and isinstance(after, Mapping):
        for key in sorted(set(before) | set(after), key=str):
            _semantic_diff(
                before.get(key),
                after.get(key),
                f"{path}/{_escape_path(str(key))}",
                output,
            )
        return
    if isinstance(before, list) and isinstance(after, list):
        for index in range(max(len(before), len(after))):
            _semantic_diff(
                before[index] if index < len(before) else None,
                after[index] if index < len(after) else None,
                f"{path}/{index}",
                output,
            )
        return
    output.append({"path": path or "/", "before": before, "after": after})


def _document_changes(
    before: dict[str, Any], after: dict[str, Any]
) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    _semantic_diff(_semantic_document(before), _semantic_document(after), "", changes)
    return changes


def _latest_recognition(scoresheet: GameScoresheet) -> ScoresheetRecognitionRun | None:
    return (
        ScoresheetRecognitionRun.objects.filter(
            scoresheet=scoresheet,
            source_version=scoresheet.source_version,
        )
        .order_by("-cycle", "-created_at")
        .first()
    )


def recognition_retry_allowed(run: ScoresheetRecognitionRun) -> bool:
    """Read-only UI hint; the command rechecks all conditions under locks."""
    sheet = run.scoresheet
    latest = _latest_recognition(sheet)
    return bool(
        run.status == ScoresheetRecognitionRun.Status.FAILED
        and latest and latest.id == run.id
        and run.source_version == sheet.source_version
        and run.source_asset_id == sheet.source_asset_id
        and sheet.source_asset_id
        and not sheet.source_asset.deleted_at
        and sheet.source_asset.storage_status == GameMediaAsset.StorageStatus.ONLINE
        and sheet.game.season.status == Season.Status.PUBLISHED
        and sheet.game.status not in {Game.Status.FORFEIT, Game.Status.VOID}
        and sheet.game.home_team_id and sheet.game.away_team_id
        and not sheet.current_publication_id
        and not sheet.publications.exists()
        and run.last_error_code not in SOURCE_PREREQUISITE_ERRORS
        and not sheet.recognition_runs.filter(
            status=ScoresheetRecognitionRun.Status.RUNNING,
        ).exists()
    )


def _assert_recognition_inactive(
    scoresheet: GameScoresheet,
    *,
    actor: Account,
) -> None:
    del actor
    latest = _latest_recognition(scoresheet)
    if latest and latest.status in ACTIVE_RECOGNITION_STATUSES and not latest.result_only:
        raise ScoresheetError(
            "RECOGNITION_ACTIVE",
            "自动识别正在执行或等待重试，完成前记录表保持只读。",
            status=409,
        )


def _assert_no_running_recognition(scoresheet: GameScoresheet) -> None:
    # A result-only request still occupies a provider call, even when an older
    # source is no longer the latest run. Manual review does not start a call.
    if scoresheet.recognition_runs.filter(status=ScoresheetRecognitionRun.Status.RUNNING).exists():
        raise ScoresheetError(
            "RECOGNITION_ACTIVE", "上一轮识别仍在执行，结束前不能启动新的识别。", status=409,
        )


def needs_fiba_rules_client(draft: dict) -> bool:
    if draft.get("rules_profile", "fiba_2024") != "fiba_2024":
        return True
    problems = (draft.get("recognition") or {}).get("problem_paths", [])
    if any("/fouls/position/" in path for path in problems):
        return True

    def in_grid_marker(entries, limit):
        for index, entry in enumerate(entries or [], 1):
            slot = entry.get("slot", index) if isinstance(entry, dict) else index
            code = entry.get("code") if isinstance(entry, dict) else entry
            if slot <= limit and code in {"GD", "F"}:
                return True
        return False

    teams = draft.get("teams") or []
    for team in teams.values() if isinstance(teams, dict) else teams:
        if team.get("player_head_coach"):
            return True
        for role, key in (
            ("head_coach", "coach_fouls"), ("assistant_coach", "assistant_coach_fouls"),
        ):
            legacy = team.get(role)
            fouls = legacy.get("fouls", []) if isinstance(legacy, dict) else []
            if in_grid_marker(team.get(key, fouls), 3):
                return True
        # The previous application can only deserialize two unboxed coach markers.
        for key in ("coach_post_foul_markers", "assistant_coach_post_foul_markers"):
            if any(marker["slot"] > 2 for marker in team.get(key) or []):
                return True
        if any(in_grid_marker(player.get("fouls"), 5) for player in team.get("players", [])):
            return True
    return False


def _assert_rules_client(draft: dict, rules_capability: int) -> None:
    if not supported_document(draft):
        raise ScoresheetError(
            "SCORESHEET_RULES_UNSUPPORTED", "此版本记录表只能查看，请升级后编辑。", status=409
        )
    if not needs_fiba_rules_client(draft):
        return
    if not scoresheet_rules_active():
        raise ScoresheetError("SCORESHEET_RULES_NOT_ACTIVE", "新版记录表规则尚未启用。", status=409)
    if rules_capability != 2:
        raise ScoresheetError("SCORESHEET_CLIENT_UPGRADE_REQUIRED",
                              "当前客户端不能编辑本表的犯规记号，请升级后再操作。", status=409)


def _assert_lease_locked(
    scoresheet: GameScoresheet,
    *,
    actor: Account,
    lease_token: str,
    client_id: str,
    surface: str,
    rules_capability: int = 2,
) -> ScoresheetEditLease:
    if scoresheet.game.status in {Game.Status.FORFEIT, Game.Status.VOID}:
        raise ScoresheetError(
            "SCORESHEET_NOT_REQUIRED", "本场已弃权或作废，无需记录表核对或发布。", status=409,
        )
    _assert_rules_client(scoresheet.draft, rules_capability)
    _assert_correction_permission(scoresheet, actor)
    _assert_recognition_inactive(scoresheet, actor=actor)
    lease = _active_lease_locked(scoresheet)
    if lease is None:
        raise ScoresheetError("LEASE_REQUIRED", "编辑租约已失效，请重新取得编辑权。", status=409)
    valid = secrets.compare_digest(lease.token_hash, _token_digest(lease_token))
    if (
        not valid
        or lease.account_id != actor.id
        or lease.client_id != client_id
        or lease.surface != surface
    ):
        raise ScoresheetError(
            "LEASE_LOST",
            "当前客户端不再持有编辑权，后续保存和发布已被拒绝。",
            status=409,
        )
    return lease


def register_scoresheet_source(
    *, actor: Account, game: Game, asset: GameMediaAsset
) -> GameScoresheet:
    """Freeze priors, reset the sole draft and enqueue a new recognition source version."""

    if not actor.is_pkuba_admin:
        raise ScoresheetError(
            "ADMIN_REQUIRED",
            "记录表原图上传和首次发布前重传仅限管理员。",
            status=403,
        )
    if asset.kind != GameMediaAsset.Kind.SCORESHEET or asset.game_id != game.id:
        raise ScoresheetError("SOURCE_INVALID", "记录表原图与比赛不匹配。")
    with transaction.atomic():
        locked_game = (
            Game.objects.select_for_update(of=("self",))
            .select_related("season", "division", "home_team", "away_team")
            .get(id=game.id)
        )
        scoresheet = GameScoresheet.objects.select_for_update().filter(game=locked_game).first()
        archived_correction = locked_game.season.status == locked_game.season.Status.ARCHIVED
        if locked_game.season.status == locked_game.season.Status.PUBLISHED:
            pass
        elif (
            archived_correction
            and actor.is_pkuba_superadmin
            and scoresheet is not None
            and scoresheet.current_publication_id is not None
        ):
            pass
        else:
            raise ScoresheetError(
                "SEASON_ARCHIVED" if archived_correction else "SEASON_NOT_PUBLISHED",
                (
                    "归档赛季只允许超级管理员为已有当前 publication 的记录表上传纠错版本。"
                    if archived_correction
                    else "只有已公开赛季可以上传记录表。"
                ),
                status=409,
            )
        if not locked_game.home_team_id or not locked_game.away_team_id:
            raise ScoresheetError(
                "GAME_PARTICIPANTS_UNRESOLVED",
                "比赛双方尚未完成签位映射，不能上传记录表。",
                status=409,
            )
        prior = game_prior_snapshot(locked_game)
        roster = roster_prior_snapshot(locked_game)
        if scoresheet is None:
            scoresheet = GameScoresheet.objects.create(game=locked_game)
            recognition_trigger = ScoresheetRecognitionRun.Trigger.UPLOAD
        else:
            if not supported_document(scoresheet.draft):
                raise ScoresheetError(
                    "SCORESHEET_RULES_UNSUPPORTED", "请升级后再替换此记录表的来源。", status=409
                )
            recognition_trigger = ScoresheetRecognitionRun.Trigger.REUPLOAD
            _assert_correction_permission(scoresheet, actor)
            _assert_recognition_inactive(scoresheet, actor=actor)
            if locked_game.status != Game.Status.FORFEIT:
                _assert_no_running_recognition(scoresheet)
            if locked_game.status == Game.Status.FORFEIT:
                _event_locked(scoresheet, "FORFEIT_SOURCE_REPLACING", actor=actor)
                _revision_locked(scoresheet, ScoresheetRevision.Reason.SOURCE_REPLACED, actor=actor)
            close_scoresheet_tasks(scoresheet.id, reason="SOURCE_REPLACED")
            ScoresheetRecognitionRun.objects.filter(
                scoresheet=scoresheet,
                result_only=False,
                status__in=[
                    ScoresheetRecognitionRun.Status.QUEUED,
                    ScoresheetRecognitionRun.Status.RUNNING,
                    ScoresheetRecognitionRun.Status.RETRY_WAIT,
                ],
            ).update(
                status=ScoresheetRecognitionRun.Status.SUPERSEDED,
                finished_at=timezone.now(),
                worker_lease_token=None,
                worker_lease_owner="",
                worker_lease_expires_at=None,
            )
        scoresheet.source_asset = asset
        scoresheet.source_version += 1
        scoresheet.game_prior_snapshot = prior
        scoresheet.roster_snapshot = roster
        scoresheet.draft_version += 1
        scoresheet.draft = new_document(
            prior,
            roster,
            rules_profile=locked_game.season.scoresheet_rules,
            document_id=str(scoresheet.id),
            source={
                "original_filename": asset.original_filename,
                "version": scoresheet.source_version,
                "content_sha256": asset.file_sha256,
                "width": asset.width,
                "height": asset.height,
            },
        )
        scoresheet.draft["revision"] = scoresheet.draft_version
        scoresheet.reviewed_regions = {}
        scoresheet.validation_report = {}
        scoresheet.validation_draft_version = None
        scoresheet.acknowledged_warnings = []
        roster_ready = bool(roster.get("A")) and bool(roster.get("B"))
        qwen_ready = bool(settings.QWEN_API_KEY.strip()) and not archived_correction
        attachment_only = locked_game.status == Game.Status.FORFEIT
        recognition_ready = roster_ready and qwen_ready and not attachment_only
        if attachment_only:
            scoresheet.status = GameScoresheet.Status.DRAFT
        elif recognition_ready:
            scoresheet.status = GameScoresheet.Status.RECOGNITION_QUEUED
        else:
            scoresheet.status = GameScoresheet.Status.RECOGNITION_FAILED
        scoresheet.save(
            update_fields=[
                "source_asset",
                "source_version",
                "game_prior_snapshot",
                "roster_snapshot",
                "draft",
                "draft_version",
                "reviewed_regions",
                "validation_report",
                "validation_draft_version",
                "acknowledged_warnings",
                "status",
                "updated_at",
            ]
        )
        if attachment_only:
            ScoresheetEditLease.objects.filter(scoresheet=scoresheet).delete()
            close_scoresheet_tasks(scoresheet.id, reason="FORFEIT_ATTACHMENT")
            _event_locked(scoresheet, "FORFEIT_SOURCE_SAVED", actor=actor, payload={
                "asset_id": str(asset.id), "source_version": scoresheet.source_version,
            })
            _revision_locked(scoresheet, ScoresheetRevision.Reason.SOURCE_REPLACED, actor=actor)
            return scoresheet
        run = ScoresheetRecognitionRun.objects.create(
            scoresheet=scoresheet,
            source_asset=asset,
            source_version=scoresheet.source_version,
            base_draft_version=scoresheet.draft_version,
            cycle=1,
            trigger=recognition_trigger,
            model_name=settings.QWEN_MODEL,
            prompt_version=PROMPT_VERSION,
            status=(
                ScoresheetRecognitionRun.Status.QUEUED
                if recognition_ready
                else ScoresheetRecognitionRun.Status.FAILED
            ),
            last_error_code=(
                ""
                if recognition_ready
                else "ARCHIVED_MANUAL_REVIEW_REQUIRED"
                if archived_correction
                else "ROSTER_MISSING"
                if not roster_ready
                else "CREDENTIALS_MISSING"
            ),
            last_error=(
                ""
                if recognition_ready
                else "归档记录表纠错不启动新的 AI 识别；请在网页端人工复核并重新发布。"
                if archived_correction
                else "上传时双方球员名单不完整，未调用识别服务。"
                if not roster_ready
                else "服务端未配置 QWEN_API_KEY，未调用识别服务；可直接完整手工录入。"
            ),
            finished_at=None if recognition_ready else timezone.now(),
        )
        ScoresheetEditLease.objects.filter(scoresheet=scoresheet).delete()
        _event_locked(
            scoresheet,
            "SOURCE_REPLACED",
            actor=actor,
            payload={
                "asset_id": str(asset.id),
                "source_version": scoresheet.source_version,
                "recognition_run_id": str(run.id),
                "recognition_status": run.status,
            },
        )
        _revision_locked(scoresheet, ScoresheetRevision.Reason.SOURCE_REPLACED, actor=actor)
        AdminAuditLog.objects.create(
            actor=actor,
            action="SCORESHEET_SOURCE_REGISTERED",
            object_type="GameScoresheet",
            object_id=scoresheet.id,
            after={
                "game_id": str(locked_game.id),
                "source_asset_id": str(asset.id),
                "source_version": scoresheet.source_version,
                "draft_version": scoresheet.draft_version,
                "recognition_run_id": str(run.id),
            },
        )
        if run.status == ScoresheetRecognitionRun.Status.FAILED and not archived_correction:
            sync_scoresheet_recognition_tasks(scoresheet, run)
    return scoresheet


def mark_source_deleted(*, actor: Account, asset: GameMediaAsset) -> None:
    with transaction.atomic():
        scoresheet = GameScoresheet.objects.select_for_update().filter(source_asset=asset).first()
        if scoresheet is None:
            return
        ScoresheetRecognitionRun.objects.filter(
            scoresheet=scoresheet,
            source_version=scoresheet.source_version,
            status__in=[
                ScoresheetRecognitionRun.Status.QUEUED,
                ScoresheetRecognitionRun.Status.RUNNING,
                ScoresheetRecognitionRun.Status.RETRY_WAIT,
            ],
        ).update(status=ScoresheetRecognitionRun.Status.SUPERSEDED, finished_at=timezone.now())
        scoresheet.source_asset = None
        scoresheet.status = GameScoresheet.Status.NO_SOURCE
        scoresheet.reviewed_regions = {}
        scoresheet.validation_report = {}
        scoresheet.validation_draft_version = None
        scoresheet.save(
            update_fields=[
                "source_asset",
                "status",
                "reviewed_regions",
                "validation_report",
                "validation_draft_version",
                "updated_at",
            ]
        )
        _event_locked(
            scoresheet,
            "SOURCE_DELETED",
            actor=actor,
            payload={"asset_id": str(asset.id)},
        )
        close_scoresheet_tasks(scoresheet.id, reason="SOURCE_DELETED")


def acquire_edit_lease(
    *,
    scoresheet_id,
    actor: Account,
    client_id: str,
    surface: str,
    resume_token: str = "",
    archived_correction_confirmed: bool = False,
    rules_capability: int = 2,
) -> tuple[ScoresheetEditLease | None, str | None, bool, str]:
    if not actor.is_pkuba_admin:
        raise ScoresheetError("ADMIN_REQUIRED", "该操作仅限管理员。", status=403)
    if surface not in ScoresheetEditLease.Surface.values or not client_id.strip():
        raise ScoresheetError("CLIENT_INVALID", "缺少合法的客户端标识或编辑端类型。")
    with transaction.atomic():
        try:
            scoresheet = GameScoresheet.objects.select_for_update().get(id=scoresheet_id)
        except GameScoresheet.DoesNotExist as error:
            raise ScoresheetError("SCORESHEET_NOT_FOUND", "记录表不存在。", status=404) from error
        try:
            _assert_rules_client(scoresheet.draft, rules_capability)
            _assert_scoresheet_operable(
                scoresheet,
                actor=actor,
                surface=surface,
                allow_archived_correction=archived_correction_confirmed,
            )
        except ScoresheetError as error:
            return None, None, True, str(error)
        if scoresheet.current_publication_id and not actor.is_pkuba_superadmin:
            return None, None, True, "记录表已发布；普通管理员只能只读查看，纠错仅限超级管理员。"
        latest = _latest_recognition(scoresheet)
        if latest and latest.status in ACTIVE_RECOGNITION_STATUSES and not latest.result_only:
            return (
                None,
                None,
                True,
                "自动识别正在进行"
                f"（第 {max(1, latest.attempt_count)}/{latest.max_attempts} 次），"
                "完成前只读。",
            )
        if latest and latest.status == ScoresheetRecognitionRun.Status.FAILED:
            if latest.last_error_code in SOURCE_PREREQUISITE_ERRORS:
                return None, None, True, "当前原图或冻结名单不满足识别前置条件，请修复来源后重传。"
        lease = _active_lease_locked(scoresheet)
        if lease and (
            lease.account_id != actor.id or lease.client_id != client_id or lease.surface != surface
        ):
            return (
                lease,
                None,
                True,
                f"{lease.account.username} 正在通过"
                f"{'网页' if lease.surface == 'WEB' else '小程序'}编辑。",
            )
        now = timezone.now()
        archived_correction = (
            scoresheet.game.season.status == scoresheet.game.season.Status.ARCHIVED
        )
        if lease is not None:
            valid_resume = bool(resume_token) and secrets.compare_digest(
                lease.token_hash,
                _token_digest(resume_token),
            )
            if not valid_resume:
                return lease, None, True, "本标签页的编辑凭据已失效，请等待当前租约释放。"
            lease.last_heartbeat_at = now
            lease.expires_at = now + timedelta(seconds=LEASE_SECONDS)
            opened_archived_correction = archived_correction and not lease.archived_correction
            if opened_archived_correction:
                lease.archived_correction = True
            lease.save(
                update_fields=[
                    "archived_correction",
                    "last_heartbeat_at",
                    "expires_at",
                    "updated_at",
                ]
            )
            if opened_archived_correction:
                _record_archived_correction_opened(
                    scoresheet,
                    lease,
                    actor=actor,
                    client_id=client_id,
                    surface=surface,
                    event_type="ARCHIVED_CORRECTION_LEASE_RESUMED",
                )
            return lease, resume_token, False, ""
        token = secrets.token_urlsafe(36)
        lease = ScoresheetEditLease.objects.create(
            scoresheet=scoresheet,
            account=actor,
            token_hash=_token_digest(token),
            client_id=client_id[:96],
            surface=surface,
            archived_correction=archived_correction,
            last_heartbeat_at=now,
            expires_at=now + timedelta(seconds=LEASE_SECONDS),
        )
        if archived_correction:
            _record_archived_correction_opened(
                scoresheet,
                lease,
                actor=actor,
                client_id=client_id,
                surface=surface,
                event_type="ARCHIVED_CORRECTION_LEASE_ACQUIRED",
            )
        else:
            _event_locked(
                scoresheet,
                "LEASE_ACQUIRED",
                actor=actor,
                client_id=client_id,
                surface=surface,
                payload={"expires_at": lease.expires_at.isoformat()},
            )
        return lease, token, False, ""


def heartbeat_edit_lease(
    *,
    scoresheet_id,
    actor: Account,
    lease_token: str,
    client_id: str,
    surface: str,
    rules_capability: int = 2,
) -> ScoresheetEditLease:
    with transaction.atomic():
        scoresheet = GameScoresheet.objects.select_for_update().get(id=scoresheet_id)
        lease = _assert_lease_locked(
            scoresheet, rules_capability=rules_capability,
            actor=actor,
            lease_token=lease_token,
            client_id=client_id,
            surface=surface,
        )
        _assert_scoresheet_operable(
            scoresheet,
            actor=actor,
            surface=surface,
            allow_archived_correction=lease.archived_correction,
        )
        now = timezone.now()
        lease.last_heartbeat_at = now
        lease.expires_at = now + timedelta(seconds=LEASE_SECONDS)
        lease.save(update_fields=["last_heartbeat_at", "expires_at", "updated_at"])
        return lease


def release_edit_lease(
    *,
    scoresheet_id,
    actor: Account,
    lease_token: str,
    client_id: str,
    surface: str,
) -> None:
    with transaction.atomic():
        scoresheet = GameScoresheet.objects.select_for_update().get(id=scoresheet_id)
        lease = _active_lease_locked(scoresheet)
        if lease is None:
            return
        valid = secrets.compare_digest(lease.token_hash, _token_digest(lease_token))
        if (
            not valid
            or lease.account_id != actor.id
            or lease.client_id != client_id
            or lease.surface != surface
        ):
            return
        lease.delete()
        _event_locked(
            scoresheet,
            "LEASE_RELEASED",
            actor=actor,
            client_id=client_id,
            surface=surface,
        )


def force_takeover_edit_lease(
    *,
    scoresheet_id,
    actor: Account,
    client_id: str,
    surface: str,
    confirmed: bool,
    archived_correction_confirmed: bool = False,
    rules_capability: int = 2,
) -> tuple[ScoresheetEditLease, str]:
    if not actor.is_pkuba_superadmin:
        raise ScoresheetError("SUPERADMIN_REQUIRED", "强制接管仅限超级管理员。", status=403)
    if not confirmed:
        raise ScoresheetError("CONFIRMATION_REQUIRED", "强制接管前必须二次确认。")
    with transaction.atomic():
        scoresheet = GameScoresheet.objects.select_for_update().get(id=scoresheet_id)
        _assert_rules_client(scoresheet.draft, rules_capability)
        _assert_scoresheet_operable(
            scoresheet,
            actor=actor,
            surface=surface,
            allow_archived_correction=archived_correction_confirmed,
        )
        _assert_correction_permission(scoresheet, actor)
        _assert_recognition_inactive(scoresheet, actor=actor)
        previous = _active_lease_locked(scoresheet)
        before = {}
        if previous:
            before = {
                "account_id": str(previous.account_id),
                "username": previous.account.username,
                "client_id": previous.client_id,
                "surface": previous.surface,
                "expires_at": previous.expires_at.isoformat(),
            }
            previous.delete()
        token = secrets.token_urlsafe(36)
        now = timezone.now()
        lease = ScoresheetEditLease.objects.create(
            scoresheet=scoresheet,
            account=actor,
            token_hash=_token_digest(token),
            client_id=client_id[:96],
            surface=surface,
            archived_correction=(
                scoresheet.game.season.status == scoresheet.game.season.Status.ARCHIVED
            ),
            last_heartbeat_at=now,
            expires_at=now + timedelta(seconds=LEASE_SECONDS),
        )
        _event_locked(
            scoresheet,
            "LEASE_FORCE_TAKEN",
            actor=actor,
            client_id=client_id,
            surface=surface,
            payload={"previous_holder": before, "expires_at": lease.expires_at.isoformat()},
        )
        AdminAuditLog.objects.create(
            actor=actor,
            action="SCORESHEET_LEASE_FORCE_TAKEN",
            object_type="GameScoresheet",
            object_id=scoresheet.id,
            before=before,
            after={"client_id": client_id, "surface": surface},
        )
        if lease.archived_correction:
            _record_archived_correction_opened(
                scoresheet,
                lease,
                actor=actor,
                client_id=client_id,
                surface=surface,
                event_type="ARCHIVED_CORRECTION_LEASE_FORCE_TAKEN",
            )
        return lease, token


def save_draft_changes(
    *,
    scoresheet_id,
    actor: Account,
    expected_version: int,
    lease_token: str,
    client_id: str,
    surface: str,
    changes: list[dict[str, Any]],
    change_type: str = "FIELD_EDIT",
    explicit_save: bool = False,
    allow_recognition_replace: bool = False,
    rules_capability: int = 2,
) -> GameScoresheet:
    with transaction.atomic():
        scoresheet = GameScoresheet.objects.select_for_update().get(id=scoresheet_id)
        _assert_correction_permission(scoresheet, actor)
        lease = _assert_lease_locked(
            scoresheet, rules_capability=rules_capability,
            actor=actor,
            lease_token=lease_token,
            client_id=client_id,
            surface=surface,
        )
        _assert_scoresheet_operable(
            scoresheet,
            actor=actor,
            surface=surface,
            allow_archived_correction=lease.archived_correction,
        )
        _assert_version(scoresheet, expected_version)
        before_document = copy.deepcopy(scoresheet.draft)
        updated, changed_regions, normalized = apply_changes(
            scoresheet.draft,
            changes,
            allow_recognition_replace=allow_recognition_replace,
        )
        _assert_rules_client(updated, rules_capability)
        if not normalized:
            return scoresheet
        semantic_changes = _document_changes(before_document, updated)
        if not semantic_changes:
            return scoresheet
        scoresheet.draft_version += 1
        updated["revision"] = scoresheet.draft_version
        updated["updated_at"] = timezone.now().isoformat()
        updated["status"] = "needs_review" if has_recognition_result(updated) else "draft"
        updated["acknowledged_warnings"] = []
        scoresheet.draft = updated
        reviewed = dict(scoresheet.reviewed_regions or {})
        invalidated = set(REGIONS) if "ALL" in changed_regions else set(changed_regions)
        for region in REGIONS:
            if region in invalidated:
                reviewed.pop(region, None)
            elif region in reviewed:
                reviewed[region] = {
                    **reviewed[region],
                    "draft_version": scoresheet.draft_version,
                }
        scoresheet.reviewed_regions = reviewed
        scoresheet.validation_report = {}
        scoresheet.validation_draft_version = None
        scoresheet.acknowledged_warnings = []
        scoresheet.status = GameScoresheet.Status.DRAFT
        scoresheet.save(
            update_fields=[
                "draft",
                "draft_version",
                "reviewed_regions",
                "validation_report",
                "validation_draft_version",
                "acknowledged_warnings",
                "status",
                "updated_at",
            ]
        )
        _event_locked(
            scoresheet,
            change_type[:48],
            actor=actor,
            client_id=client_id,
            surface=surface,
            changed_fields=semantic_changes,
            payload={
                "invalidated_regions": (
                    list(REGIONS) if "ALL" in changed_regions else changed_regions
                )
            },
        )
        if explicit_save:
            _revision_locked(
                scoresheet,
                ScoresheetRevision.Reason.EXPLICIT_SAVE,
                actor=actor,
                client_id=client_id,
                surface=surface,
            )
        return scoresheet


def review_region(
    *,
    scoresheet_id,
    actor: Account,
    expected_version: int,
    lease_token: str,
    client_id: str,
    surface: str,
    region: str,
    reviewed: bool,
    rules_capability: int = 2,
) -> GameScoresheet:
    if region not in REGIONS:
        raise ScoresheetError("REGION_INVALID", "记录表区域不合法。")
    with transaction.atomic():
        scoresheet = GameScoresheet.objects.select_for_update().get(id=scoresheet_id)
        _assert_correction_permission(scoresheet, actor)
        lease = _assert_lease_locked(
            scoresheet, rules_capability=rules_capability,
            actor=actor,
            lease_token=lease_token,
            client_id=client_id,
            surface=surface,
        )
        _assert_scoresheet_operable(
            scoresheet,
            actor=actor,
            surface=surface,
            allow_archived_correction=lease.archived_correction,
        )
        _assert_version(scoresheet, expected_version)
        regions = dict(scoresheet.reviewed_regions or {})
        if reviewed:
            regions[region] = {
                "draft_version": scoresheet.draft_version,
                "reviewed_by": str(actor.id),
                "reviewed_by_name": actor.username,
                "reviewed_at": timezone.now().isoformat(),
                "digest": region_digest(scoresheet.draft, region),
            }
        else:
            regions.pop(region, None)
        scoresheet.reviewed_regions = regions
        scoresheet.status = GameScoresheet.Status.DRAFT
        scoresheet.save(update_fields=["reviewed_regions", "status", "updated_at"])
        _event_locked(
            scoresheet,
            "REGION_REVIEWED" if reviewed else "REGION_REOPENED",
            actor=actor,
            client_id=client_id,
            surface=surface,
            payload={"region": region, "reviewed": reviewed},
        )
        return scoresheet


def _lock_publication_context(scoresheet_id, actor):
    """Lock authoritative parents before the sheet (also used by source upload).

    Parent team locks cover roster inserts as well as existing player updates.
    No source, draft, review or validation is written by this helper.
    """
    locator = GameScoresheet.objects.values(
        "game_id", "game__season_id", "pending_correction_id"
    ).get(id=scoresheet_id)
    season = Season.objects.select_for_update().get(id=locator["game__season_id"])
    game = Game.objects.select_for_update().get(id=locator["game_id"])
    if game.season_id != season.id:
        raise ScoresheetError("GAME_CONTEXT_STALE", "比赛归属已变化，请重新校验。", status=409)
    game.season = season
    game.division = Division.objects.select_for_update().get(id=game.division_id)
    game.period = Period.objects.select_for_update().get(id=game.period_id)
    pending_correction = None
    proposed_team_ids: list[object] = []
    if locator["pending_correction_id"]:
        from core.models import CompetitionCorrection
        from core.services.competition_corrections import correction_change_for_game

        pending_correction = CompetitionCorrection.objects.select_for_update().get(
            id=locator["pending_correction_id"]
        )
        proposed = correction_change_for_game(pending_correction, game.id)
        if proposed:
            proposed_team_ids = [
                team_id
                for team_id in (
                    proposed.get("home_team_id"),
                    proposed.get("away_team_id"),
                )
                if team_id
            ]
    teams = {
        team.id: team
        for team in Team.objects.select_for_update()
        .filter(id__in=[game.home_team_id, game.away_team_id, *proposed_team_ids])
        .order_by("id")
    }
    game.home_team = teams.get(game.home_team_id)
    game.away_team = teams.get(game.away_team_id)
    list(RosterPlayer.objects.select_for_update().filter(team_id__in=teams).order_by("id"))
    sheet = GameScoresheet.objects.select_for_update().get(id=scoresheet_id)
    sheet.game = game
    sheet.pending_correction = pending_correction
    actor = Account.objects.select_for_update(no_key=True).get(id=actor.id)
    if not actor.is_pkuba_admin:
        raise ScoresheetError("ADMIN_REQUIRED", "该操作仅限当前有效管理员。", status=403)
    return sheet, actor


def review_scoresheet_game_context(
    *,
    scoresheet_id,
    actor: Account,
    expected_version: int,
    lease_token: str,
    client_id: str,
    surface: str,
    review_token: str,
    confirmed: bool,
    player_mappings: list[dict] | None = None,
    rules_capability: int = 2,
) -> GameScoresheet:
    with transaction.atomic():
        sheet, actor = _lock_publication_context(scoresheet_id, actor)
        _assert_correction_permission(sheet, actor)
        lease = _assert_lease_locked(
            sheet, rules_capability=rules_capability, actor=actor, lease_token=lease_token,
            client_id=client_id, surface=surface
        )
        _assert_scoresheet_operable(
            sheet, actor=actor, surface=surface, allow_archived_correction=lease.archived_correction
        )
        _assert_version(sheet, expected_version)
        context = current_context_for_scoresheet(sheet)
        try:
            binding = signing.loads(review_token, salt=CONTEXT_SALT, max_age=CONTEXT_MAX_AGE)
        except signing.BadSignature as error:
            raise ScoresheetError(
                "GAME_CONTEXT_STALE", "复核已失效，请重新校验并查看差异。", status=409
            ) from error
        if binding != review_binding(sheet, context):
            raise ScoresheetError(
                "GAME_CONTEXT_STALE", "原图、草稿或比赛信息再次变化，请重新核对。", status=409
            )
        if not confirmed:
            raise ScoresheetError("CONFIRMATION_REQUIRED", "请明确确认已核对原图与当前比赛信息。")
        conflicts = player_conflicts(sheet, context)
        allowed = {(row["side"], row["row"]): row for row in conflicts}
        seen = set()
        replacements = {}
        for mapping in player_mappings or []:
            key = (mapping["side"], mapping["row"])
            choice = next(
                (
                    row
                    for row in allowed.get(key, {}).get("choices", [])
                    if row["id"] == str(mapping["player_id"])
                ),
                None,
            )
            if choice is None or key in seen:
                raise ScoresheetError(
                    "PLAYER_MAPPING_INVALID", "球员复核选择已失效或不属于当前球队。"
                )
            seen.add(key)
            replacements[key] = choice
        before = {
            "game_prior_snapshot": copy.deepcopy(sheet.game_prior_snapshot),
            "roster_snapshot": copy.deepcopy(sheet.roster_snapshot),
            "draft_version": sheet.draft_version,
        }
        from core.services.competition_corrections import proposed_game_for_correction

        prior = game_prior_snapshot(
            proposed_game_for_correction(sheet.game, sheet.pending_correction)
        )
        prior["confirmed_player_bindings"] = copy.deepcopy(
            sheet.game_prior_snapshot.get("confirmed_player_bindings", [])
        )
        prior["unresolved_player_bindings"] = [
            {key: row[key] for key in ("side", "row", "name")}
            for row in conflicts
            if (row["side"], row["row"]) not in seen
        ]
        draft = reviewed_document(sheet, prior, context["roster"])
        for team in draft["teams"]:
            for player in team.get("players", []):
                key = (team["side"], player["row"])
                if key in replacements:
                    choice = replacements[key]
                    player["name"] = choice["name"]
                    prior["confirmed_player_bindings"] = [
                        row
                        for row in prior["confirmed_player_bindings"]
                        if (row["side"], row["row"]) != key
                    ] + [
                        {
                            "side": key[0],
                            "row": key[1],
                            "name": player["name"],
                            "jersey_number": str(player.get("jersey_number") or ""),
                            "player_id": choice["id"],
                        }
                    ]
        # Bind the document to the final trusted mapping, not the pre-selection prior.
        from core.scoresheet_schema_v2 import _source_prior

        draft["game_prior"] = _source_prior(prior, context["roster"])
        # Immutable pre-review evidence includes the original header/prior,
        # manual values and recognition provenance. The source itself is untouched.
        _event_locked(
            sheet, "GAME_CONTEXT_REVIEW_STARTED", actor=actor, client_id=client_id, surface=surface
        )
        _revision_locked(
            sheet,
            ScoresheetRevision.Reason.EXPLICIT_SAVE,
            actor=actor,
            client_id=client_id,
            surface=surface,
        )
        sheet.draft_version += 1
        draft["revision"] = sheet.draft_version
        draft["updated_at"] = timezone.now().isoformat()
        draft["acknowledged_warnings"] = []
        sheet.draft = draft
        sheet.game_prior_snapshot = prior
        sheet.roster_snapshot = context["roster"]
        sheet.reviewed_regions = {}
        sheet.validation_report = {}
        sheet.validation_draft_version = None
        sheet.acknowledged_warnings = []
        sheet.status = GameScoresheet.Status.DRAFT
        sheet.save(
            update_fields=[
                "draft",
                "draft_version",
                "game_prior_snapshot",
                "roster_snapshot",
                "reviewed_regions",
                "validation_report",
                "validation_draft_version",
                "acknowledged_warnings",
                "status",
                "updated_at",
            ]
        )
        after = {
            "game_prior_snapshot": copy.deepcopy(prior),
            "roster_snapshot": copy.deepcopy(sheet.roster_snapshot),
            "draft_version": sheet.draft_version,
        }
        _event_locked(
            sheet,
            "GAME_CONTEXT_REVIEWED",
            actor=actor,
            client_id=client_id,
            surface=surface,
            payload={"before": before, "after": after, "player_mappings": player_mappings or []},
        )
        _revision_locked(
            sheet,
            ScoresheetRevision.Reason.EXPLICIT_SAVE,
            actor=actor,
            client_id=client_id,
            surface=surface,
        )
        AdminAuditLog.objects.create(
            actor=actor,
            action="SCORESHEET_GAME_CONTEXT_REVIEWED",
            object_type="GameScoresheet",
            object_id=sheet.id,
            before=before,
            after=after,
            metadata={
                "source_asset_id": str(sheet.source_asset_id),
                "source_version": sheet.source_version,
                "surface": surface,
                "client_id": client_id,
                "player_mappings": player_mappings or [],
            },
        )
        return sheet


def validate_scoresheet(
    *,
    scoresheet_id,
    actor: Account,
    expected_version: int,
    lease_token: str,
    client_id: str,
    surface: str,
    rules_capability: int = 2,
) -> GameScoresheet:
    with transaction.atomic():
        scoresheet, actor = _lock_publication_context(scoresheet_id, actor)
        _assert_correction_permission(scoresheet, actor)
        lease = _assert_lease_locked(
            scoresheet, rules_capability=rules_capability,
            actor=actor,
            lease_token=lease_token,
            client_id=client_id,
            surface=surface,
        )
        _assert_scoresheet_operable(
            scoresheet,
            actor=actor,
            surface=surface,
            allow_archived_correction=lease.archived_correction,
        )
        _assert_version(scoresheet, expected_version)
        report = validation_with_context(scoresheet, current_context_for_scoresheet(scoresheet))
        report["draft_version"] = scoresheet.draft_version
        report["source_version"] = scoresheet.source_version
        report["source_asset_id"] = (
            str(scoresheet.source_asset_id) if scoresheet.source_asset_id else None
        )
        report["draft_digest"] = document_digest(scoresheet.draft)
        report["game_prior_digest"] = document_digest(scoresheet.game_prior_snapshot)
        report["roster_digest"] = document_digest(scoresheet.roster_snapshot)
        report["generated_at"] = timezone.now().isoformat()
        scoresheet.validation_report = report
        scoresheet.validation_draft_version = scoresheet.draft_version
        scoresheet.status = (
            GameScoresheet.Status.READY if not report["errors"] else GameScoresheet.Status.DRAFT
        )
        scoresheet.save(
            update_fields=[
                "validation_report",
                "validation_draft_version",
                "status",
                "updated_at",
            ]
        )
        _event_locked(
            scoresheet,
            "VALIDATED",
            actor=actor,
            client_id=client_id,
            surface=surface,
            payload={
                "error_count": len(report["errors"]),
                "warning_count": len(report["warnings"]),
                "all_regions_reviewed": None,
            },
        )
        if not report["errors"]:
            _revision_locked(
                scoresheet,
                ScoresheetRevision.Reason.VALIDATION_READY,
                actor=actor,
                client_id=client_id,
                surface=surface,
            )
        return scoresheet


def acknowledge_warnings(
    *,
    scoresheet_id,
    actor: Account,
    expected_version: int,
    lease_token: str,
    client_id: str,
    surface: str,
    warning_ids: list[str],
    rules_capability: int = 2,
) -> GameScoresheet:
    with transaction.atomic():
        scoresheet = GameScoresheet.objects.select_for_update().get(id=scoresheet_id)
        _assert_correction_permission(scoresheet, actor)
        lease = _assert_lease_locked(
            scoresheet, rules_capability=rules_capability,
            actor=actor,
            lease_token=lease_token,
            client_id=client_id,
            surface=surface,
        )
        _assert_scoresheet_operable(
            scoresheet,
            actor=actor,
            surface=surface,
            allow_archived_correction=lease.archived_correction,
        )
        _assert_version(scoresheet, expected_version)
        if scoresheet.validation_draft_version != scoresheet.draft_version:
            raise ScoresheetError("VALIDATION_STALE", "请先重新执行服务端校验。", status=409)
        valid_ids = {row["id"] for row in scoresheet.validation_report.get("warnings", [])}
        unknown = set(warning_ids) - valid_ids
        if unknown:
            raise ScoresheetError("WARNING_INVALID", "包含已失效或不存在的 warning。", status=409)
        acknowledged = set(scoresheet.acknowledged_warnings or [])
        acknowledged.update(warning_ids)
        scoresheet.acknowledged_warnings = sorted(acknowledged)
        scoresheet.save(update_fields=["acknowledged_warnings", "updated_at"])
        _event_locked(
            scoresheet,
            "WARNINGS_ACKNOWLEDGED",
            actor=actor,
            client_id=client_id,
            surface=surface,
            payload={"warning_ids": warning_ids},
        )
        return scoresheet


def _build_stats(
    publication: ScoresheetPublication,
    scoresheet: GameScoresheet,
) -> tuple[list[GameTeamStat], list[GamePlayerStat]]:
    document = publication.snapshot
    report = publication.validation_report
    teams = {
        row.get("side"): row
        for row in document.get("teams", [])
        if isinstance(row, dict) and row.get("side") in {"A", "B"}
    }
    computed_players = report.get("computed", {}).get("player_points", {})
    game = scoresheet.game
    team_rows: list[GameTeamStat] = []
    player_rows: list[GamePlayerStat] = []
    final = document["final_score"]
    written_periods = {
        int(row.get("period")): row
        for row in document.get("stated_period_scores", [])
        if isinstance(row, dict) and isinstance(row.get("period"), int)
    }
    for side, team_id in (("A", game.home_team_id), ("B", game.away_team_id)):
        team = teams[side]
        final_key = "team_a" if side == "A" else "team_b"
        other_key = "team_b" if side == "A" else "team_a"
        team_rows.append(
            GameTeamStat(
                publication=publication,
                team_id=team_id,
                side=side,
                period_scores=[
                    {
                        "period": str(period) if period <= 4 else "OT",
                        "score": written_periods.get(period, {}).get(final_key),
                    }
                    for period in (1, 2, 3, 4, 5)
                ],
                total_score=int(final[final_key]),
                won=int(final[final_key]) > int(final[other_key]),
                timeouts=team.get("timeouts", []),
                team_fouls=team.get("team_fouls", []),
            )
        )
        roster_rows = scoresheet.roster_snapshot.get(side, [])
        for player in team.get("players", []):
            if (
                not str(player.get("license_number") or "").strip()
                and not str(player.get("name") or "").strip()
                and not str(player.get("jersey_number") or "").strip()
                and str(player.get("participation") or "none") == "none"
                and not bool(player.get("captain"))
                and not (player.get("fouls") or [])
                and not (player.get("post_foul_markers") or [])
            ):
                continue
            roster = resolve_player(scoresheet.game_prior_snapshot, roster_rows, side, player)
            player_id = str(roster.get("player_id") or "") if roster else ""
            point_row = computed_players.get(
                player_id or f"{side}:{player.get('jersey_number') or ''}", {}
            )
            fouls = player.get("fouls") if isinstance(player.get("fouls"), list) else []
            fouls = [entry for entry in fouls if entry.get("code") in PLAYER_FOULS]
            participation = str(player.get("participation") or "none")
            player_rows.append(
                GamePlayerStat(
                    publication=publication,
                    team_id=team_id,
                    roster_player_id=player_id or None,
                    player_name=str(player.get("name") or "")[:80],
                    jersey_number=str(player.get("jersey_number") or "")[:2],
                    appeared=participation != "none",
                    starter=participation == "starter",
                    points=int(point_row.get("points", 0)),
                    one_point_events=int(point_row.get("one_point_events", 0)),
                    two_point_events=int(point_row.get("two_point_events", 0)),
                    three_point_events=int(point_row.get("three_point_events", 0)),
                    personal_fouls=len(fouls),
                    foul_types=fouls,
                )
            )
    return team_rows, player_rows


def publish_scoresheet(
    *,
    scoresheet_id,
    actor: Account,
    expected_version: int,
    lease_token: str,
    client_id: str,
    surface: str,
    rules_capability: int = 2,
) -> ScoresheetPublication:
    if not actor.is_pkuba_admin:
        raise ScoresheetError("ADMIN_REQUIRED", "发布仅限管理员。", status=403)
    with transaction.atomic():
        if GameScoresheet.objects.filter(
            id=scoresheet_id,
            pending_correction__isnull=False,
        ).exists():
            from core.services.superadmin_command_lock import lock_superadmin_commands

            lock_superadmin_commands()
        try:
            scoresheet, actor = _lock_publication_context(scoresheet_id, actor)
        except GameScoresheet.DoesNotExist as error:
            raise ScoresheetError("SCORESHEET_NOT_FOUND", "记录表不存在。", status=404) from error
        _assert_correction_permission(scoresheet, actor)
        lease = _assert_lease_locked(
            scoresheet, rules_capability=rules_capability,
            actor=actor,
            lease_token=lease_token,
            client_id=client_id,
            surface=surface,
        )
        _assert_scoresheet_operable(
            scoresheet,
            actor=actor,
            surface=surface,
            allow_archived_correction=lease.archived_correction,
        )
        _assert_version(scoresheet, expected_version)
        if scoresheet.source_asset_id is None or scoresheet.source_asset.deleted_at:
            raise ScoresheetError("SOURCE_MISSING", "当前记录表原图不存在。", status=409)
        if scoresheet.validation_draft_version != scoresheet.draft_version:
            raise ScoresheetError("VALIDATION_STALE", "草稿变化后必须重新校验。", status=409)
        report = scoresheet.validation_report or {}
        expected_integrity = {
            "draft_version": scoresheet.draft_version,
            "source_version": scoresheet.source_version,
            "source_asset_id": str(scoresheet.source_asset_id),
            "draft_digest": document_digest(scoresheet.draft),
            "game_prior_digest": document_digest(scoresheet.game_prior_snapshot),
            "roster_digest": document_digest(scoresheet.roster_snapshot),
        }
        if any(report.get(key) != value for key, value in expected_integrity.items()):
            raise ScoresheetError(
                "VALIDATION_STALE",
                "原图、先验或草稿已变化，必须重新执行服务端校验。",
                status=409,
            )
        context = current_context_for_scoresheet(scoresheet)
        fresh_report = validation_with_context(scoresheet, context)
        if fresh_report["game_context"]["required"]:
            raise ScoresheetError("GAME_CONTEXT_REVIEW_REQUIRED",
                                  "比赛信息或名单需要复核。原图和人工编辑已保留，请重新校验查看差异。",
                                  status=409)
        if report.get("current_context_digest") != fresh_report["current_context_digest"]:
            raise ScoresheetError("VALIDATION_STALE", "比赛信息已变化，请重新执行服务端校验。",
                                  status=409)
        for key in ("errors", "warnings", "computed"):
            if report.get(key) != fresh_report.get(key):
                raise ScoresheetError(
                    "VALIDATION_STALE",
                    "校验结果与当前草稿不一致，必须重新执行服务端校验。",
                    status=409,
                )
        if report.get("errors"):
            raise ScoresheetError("VALIDATION_ERRORS", "仍有校验错误，不能发布。", status=409)
        warning_ids = {row["id"] for row in report.get("warnings", [])}
        if warning_ids - set(scoresheet.acknowledged_warnings or []):
            raise ScoresheetError(
                "WARNINGS_UNACKNOWLEDGED",
                "当前校验仍有 warning 未在发布前一次确认。",
                status=409,
            )
        final = scoresheet.draft.get("final_score", {})
        home_score = final.get("team_a")
        away_score = final.get("team_b")
        if (
            not isinstance(home_score, int)
            or not isinstance(away_score, int)
            or home_score == away_score
        ):
            raise ScoresheetError("FINAL_SCORE_INVALID", "正式比分必须完整且不为平局。", status=409)

        game = scoresheet.game
        previous_game_score = [game.home_score, game.away_score]
        pending_correction = None
        if scoresheet.pending_correction_id:
            from core.services.competition_corrections import (
                CompetitionCorrectionError,
                apply_pending_correction_for_publication,
                correction_change_for_game,
            )

            change = correction_change_for_game(scoresheet.pending_correction, game.id)
            if change is None or (
                change.get("home_score"),
                change.get("away_score"),
            ) != (home_score, away_score):
                raise ScoresheetError(
                    "CORRECTION_SCORE_MISMATCH",
                    "记录表最终比分与纠错预览不一致；请按纠错目标复核，或取消后重新创建纠错。",
                    status=409,
                )
            try:
                pending_correction = apply_pending_correction_for_publication(
                    sheet=scoresheet,
                    actor=actor,
                )
            except CompetitionCorrectionError as error:
                raise ScoresheetError(error.code, str(error), status=error.status) from error
            game = Game.objects.select_for_update().get(id=game.id)
            scoresheet.game = game
        next_number = (
            ScoresheetPublication.objects.filter(scoresheet=scoresheet).aggregate(
                maximum=Max("publication_number")
            )["maximum"]
            or 0
        ) + 1
        publication = ScoresheetPublication.objects.create(
            scoresheet=scoresheet,
            publication_number=next_number,
            source_asset=scoresheet.source_asset,
            draft_version=scoresheet.draft_version,
            snapshot=copy.deepcopy(scoresheet.draft),
            validation_report=copy.deepcopy(report),
            supersedes=scoresheet.current_publication,
            published_by=actor,
        )
        team_rows, player_rows = _build_stats(publication, scoresheet)
        GameTeamStat.objects.bulk_create(team_rows)
        GamePlayerStat.objects.bulk_create(player_rows)

        game.home_score = home_score
        game.away_score = away_score
        game.status = Game.Status.COMPLETED
        game.version += 1
        game.save(update_fields=["home_score", "away_score", "status", "version", "updated_at"])
        append_game_result_revision(
            game=game,
            actor=actor,
            reason="SCORESHEET_PUBLICATION",
            publication=publication,
            correction=pending_correction,
        )
        archived_season_version = None
        invalidated_archives = 0
        # A pending CompetitionCorrection already advances and invalidates the
        # archived season atomically. A standalone archived re-publication must
        # do the same here so no pre-correction "final" package remains
        # downloadable after the public result authority changes.
        if pending_correction is None:
            season = Season.objects.select_for_update().get(id=game.season_id)
            if season.status == Season.Status.ARCHIVED:
                season.version += 1
                season.save(update_fields=["version", "updated_at"])
                archived_season_version = season.version
                invalidated_archives = invalidate_ready_season_archives(
                    season=season,
                    actor=actor,
                    reason="SCORESHEET_REPUBLISHED",
                )

        source = scoresheet.source_asset
        source.review_status = GameMediaAsset.ReviewStatus.APPROVED
        source.review_note = "记录表已完成人工检查和服务端校验并发布。"
        source.reviewed_by = actor
        source.reviewed_at = timezone.now()
        source.version += 1
        source.save(
            update_fields=[
                "review_status",
                "review_note",
                "reviewed_by",
                "reviewed_at",
                "version",
                "updated_at",
            ]
        )
        previous_publication_id = scoresheet.current_publication_id
        scoresheet.current_publication = publication
        scoresheet.status = GameScoresheet.Status.PUBLISHED
        # Publishing is the operation that advances the formal Game version.
        # Carry that new version into the frozen prior so a superadmin can
        # correct and republish the same source without the publication itself
        # making the prior appear stale. Semantic comparison and current roster
        # validation above protect independent edits, not this counter alone.
        scoresheet.game_prior_snapshot = {
            **scoresheet.game_prior_snapshot,
            "game_version": game.version,
        }
        scoresheet.save(
            update_fields=[
                "current_publication",
                "status",
                "game_prior_snapshot",
                "updated_at",
            ]
        )
        if pending_correction is not None:
            from core.services.competition_corrections import (
                finish_pending_correction_after_publication,
            )

            finish_pending_correction_after_publication(
                sheet=scoresheet,
                correction=pending_correction,
                actor=actor,
            )
        _event_locked(
            scoresheet,
            "PUBLISHED",
            actor=actor,
            client_id=client_id,
            surface=surface,
            payload={
                "publication_id": str(publication.id),
                "publication_number": next_number,
                "game_version": game.version,
            },
        )
        _revision_locked(
            scoresheet,
            ScoresheetRevision.Reason.PUBLISHED,
            actor=actor,
            client_id=client_id,
            surface=surface,
        )
        ScoresheetEditLease.objects.filter(scoresheet=scoresheet).delete()
        AdminAuditLog.objects.create(
            actor=actor,
            action="SCORESHEET_PUBLISHED",
            object_type="ScoresheetPublication",
            object_id=publication.id,
            before={
                "current_publication_id": (
                    str(previous_publication_id) if previous_publication_id else None
                ),
                "game_score": previous_game_score,
            },
            after={
                "publication_number": next_number,
                "draft_version": scoresheet.draft_version,
                "source_asset_id": str(source.id),
                "game_score": [home_score, away_score],
                "team_stat_count": len(team_rows),
                "player_stat_count": len(player_rows),
            },
            metadata={
                "game_id": str(game.id),
                "archived_correction": archived_season_version is not None,
                "season_version": archived_season_version,
                "invalidated_archive_count": invalidated_archives,
            },
        )
        close_scoresheet_tasks(scoresheet.id, reason="PUBLISHED")
        return publication


def retry_recognition(
    *,
    scoresheet_id,
    actor: Account,
    expected_version: int,
    lease_token: str,
    client_id: str,
    surface: str,
    confirmed_overwrite: bool = False,
    rules_capability: int = 2,
) -> ScoresheetRecognitionRun:
    if not actor.is_pkuba_admin:
        raise ScoresheetError("ADMIN_REQUIRED", "重新识别仅限管理员。", status=403)
    with transaction.atomic():
        scoresheet, actor = _lock_publication_context(scoresheet_id, actor)
        _assert_correction_permission(scoresheet, actor)
        if scoresheet.current_publication_id or scoresheet.publications.exists():
            raise ScoresheetError(
                "RECOGNITION_RETRY_PUBLISHED",
                "记录表已经发布，不能再次识别；已有原图和人工内容仍保留。",
                status=409,
            )
        lease = _assert_lease_locked(
            scoresheet, rules_capability=rules_capability,
            actor=actor,
            lease_token=lease_token,
            client_id=client_id,
            surface=surface,
        )
        _assert_scoresheet_operable(
            scoresheet,
            actor=actor,
            surface=surface,
            allow_archived_correction=lease.archived_correction,
        )
        _assert_version(scoresheet, expected_version)
        if not confirmed_overwrite:
            raise ScoresheetError(
                "RECOGNITION_OVERWRITE_CONFIRMATION_REQUIRED",
                "请先确认：识别成功将覆盖当前整张草稿（含人工修改），失败则保留。",
            )
        if scoresheet.source_asset_id is None:
            raise ScoresheetError("SOURCE_MISSING", "没有可供重试的当前记录表原图。", status=409)
        latest = _latest_recognition(scoresheet)
        if latest is None:
            raise ScoresheetError("RECOGNITION_NOT_FOUND", "识别任务不存在。", status=404)
        if latest.status in ACTIVE_RECOGNITION_STATUSES:
            raise ScoresheetError("RECOGNITION_ACTIVE", "当前识别任务仍在执行。", status=409)
        _assert_no_running_recognition(scoresheet)
        if latest.status != ScoresheetRecognitionRun.Status.FAILED:
            raise ScoresheetError(
                "RECOGNITION_RETRY_NOT_ALLOWED",
                "只有当前识别周期失败后才能重新识别。",
                status=409,
            )
        if (
            latest.source_asset_id != scoresheet.source_asset_id
            or scoresheet.source_asset.deleted_at
            or scoresheet.source_asset.storage_status != GameMediaAsset.StorageStatus.ONLINE
        ):
            raise ScoresheetError(
                "RECOGNITION_SUPERSEDED", "识别任务不再对应当前可用原图，请刷新。", status=409
            )
        if latest.last_error_code in SOURCE_PREREQUISITE_ERRORS:
            raise ScoresheetError(
                latest.last_error_code,
                "当前原图或冻结名单不满足识别前置条件，请修复来源后重传。",
                status=409,
            )
        if not settings.QWEN_API_KEY.strip():
            raise ScoresheetError(
                "CREDENTIALS_MISSING",
                "服务端尚未配置 QWEN_API_KEY；当前可继续完整手工录入。",
                status=409,
            )
        cycle = (
            scoresheet.recognition_runs.filter(source_version=scoresheet.source_version).aggregate(
                maximum=Max("cycle")
            )["maximum"]
            or 0
        ) + 1
        run = ScoresheetRecognitionRun.objects.create(
            scoresheet=scoresheet,
            source_asset=scoresheet.source_asset,
            source_version=scoresheet.source_version,
            base_draft_version=scoresheet.draft_version,
            cycle=cycle,
            trigger=ScoresheetRecognitionRun.Trigger.MANUAL_RETRY,
            model_name=settings.QWEN_MODEL,
            prompt_version=PROMPT_VERSION,
            auto_apply_allowed=True,
            status=ScoresheetRecognitionRun.Status.QUEUED,
        )
        scoresheet.status = GameScoresheet.Status.RECOGNITION_QUEUED
        scoresheet.save(update_fields=["status", "updated_at"])
        _event_locked(
            scoresheet,
            "RECOGNITION_MANUAL_RETRY_QUEUED",
            actor=actor,
            client_id=client_id,
            surface=surface,
            payload={
                "run_id": str(run.id), "cycle": cycle, "max_attempts": 4,
                "confirmed_overwrite": True,
                "source_asset_id": str(scoresheet.source_asset_id),
                "source_version": scoresheet.source_version,
                "base_draft_version": scoresheet.draft_version,
                "before_digest": document_digest(scoresheet.draft),
            },
        )
        # The explicit retry is also an explicit save of the before-image. A
        # successful replacement must never erase the administrator's evidence.
        _revision_locked(
            scoresheet, ScoresheetRevision.Reason.EXPLICIT_SAVE,
            actor=actor, client_id=client_id, surface=surface,
        )
        ScoresheetEditLease.objects.filter(scoresheet=scoresheet).delete()
        close_scoresheet_tasks(scoresheet.id, reason="RECOGNITION_RETRY_QUEUED")
        return run


def recognition_diff(
    scoresheet: GameScoresheet, run: ScoresheetRecognitionRun
) -> list[dict[str, Any]]:
    if run.scoresheet_id != scoresheet.id or run.source_version != scoresheet.source_version:
        raise ScoresheetError("RECOGNITION_SUPERSEDED", "识别结果不属于当前原图。", status=409)
    if run.status != ScoresheetRecognitionRun.Status.SUCCEEDED or not run.provider_result:
        raise ScoresheetError("RECOGNITION_NOT_READY", "识别结果尚未就绪。", status=409)
    if run.result_only:
        retained_prior = run.provider_result.get("game_prior") or {}
        current = current_context_for_scoresheet(scoresheet)
        if (
            not retained_prior.get("source_hash")
            or retained_prior["source_hash"] != (scoresheet.draft.get("game_prior") or {}).get(
                "source_hash"
            )
            or scoresheet.roster_snapshot != current["roster"]
            or any(
                (retained_prior.get(side) or {}).get("team_id")
                != current["game"][side]["team_id"]
                for side in ("team_a", "team_b")
            )
        ):
            raise ScoresheetError(
                "RECOGNITION_CONTEXT_CHANGED",
                "保留结果的参赛方或名单已变化，请人工复核，不可直接套用。", status=409,
            )
    candidate = merge_recognition_result(
        scoresheet.draft,
        run.provider_result,
        scoresheet.roster_snapshot,
        run_id=str(run.id),
    )
    regions = {
        "SOURCE_GAME": (scoresheet.draft.get("header"), candidate.get("header")),
        "TEAM_A": (scoresheet.draft.get("teams", [{}, {}])[0], candidate.get("teams", [{}, {}])[0]),
        "TEAM_B": (scoresheet.draft.get("teams", [{}, {}])[1], candidate.get("teams", [{}, {}])[1]),
        "RUNNING_SCORE": (scoresheet.draft.get("score_events"), candidate.get("score_events")),
        "SUMMARY": (
            {
                "stated_period_scores": scoresheet.draft.get("stated_period_scores"),
                "final_score": scoresheet.draft.get("final_score"),
            },
            {
                "stated_period_scores": candidate.get("stated_period_scores"),
                "final_score": candidate.get("final_score"),
            },
        ),
        "OFFICIALS": (
            {
                "officials": scoresheet.draft.get("officials"),
                "table_personnel": (scoresheet.draft.get("recognition") or {}).get(
                    "table_personnel"
                ),
            },
            {
                "officials": candidate.get("officials"),
                "table_personnel": (candidate.get("recognition") or {}).get("table_personnel"),
            },
        ),
    }
    return [
        {
            "region": region,
            "label": {
                "SOURCE_GAME": "表头与比赛信息",
                "TEAM_A": "A 队登记区",
                "TEAM_B": "B 队登记区",
                "RUNNING_SCORE": "逐次得分",
                "SUMMARY": "节比分与比赛结果",
                "OFFICIALS": "记录台与裁判",
            }[region],
            "changed": before != after,
            "current": before,
            "recognized": after,
        }
        for region, (before, after) in regions.items()
    ]


def apply_recognition_regions(
    *,
    scoresheet_id,
    run_id,
    actor: Account,
    expected_version: int,
    lease_token: str,
    client_id: str,
    surface: str,
    regions: list[str],
    rules_capability: int = 2,
) -> GameScoresheet:
    allowed = set(REGIONS)
    selected = set(regions)
    if not selected or not selected.issubset(allowed):
        raise ScoresheetError("RECOGNITION_REGIONS_INVALID", "请选择合法的识别区域。")
    with transaction.atomic():
        try:
            scoresheet = GameScoresheet.objects.select_for_update().get(id=scoresheet_id)
            run = ScoresheetRecognitionRun.objects.select_for_update().get(
                id=run_id,
                scoresheet_id=scoresheet_id,
            )
        except (ScoresheetRecognitionRun.DoesNotExist, GameScoresheet.DoesNotExist) as error:
            raise ScoresheetError(
                "RECOGNITION_NOT_FOUND", "识别结果不存在。", status=404
            ) from error
        recognition_diff(scoresheet, run)
        if run.source_asset_id != scoresheet.source_asset_id:
            raise ScoresheetError(
                "RECOGNITION_SUPERSEDED", "识别结果不属于当前原图。", status=409
            )
        if run.applied_draft_version is not None:
            raise ScoresheetError(
                "RECOGNITION_ALREADY_APPLIED", "该识别结果已经应用。", status=409
            )
        candidate = merge_recognition_result(
            scoresheet.draft,
            run.provider_result,
            scoresheet.roster_snapshot,
            run_id=str(run.id),
        )
        merged = copy.deepcopy(scoresheet.draft)
        if "SOURCE_GAME" in selected:
            merged["header"] = candidate["header"]
        if "TEAM_A" in selected:
            merged["teams"][0] = candidate["teams"][0]
        if "TEAM_B" in selected:
            merged["teams"][1] = candidate["teams"][1]
        if "RUNNING_SCORE" in selected:
            merged["score_events"] = candidate["score_events"]
        if "SUMMARY" in selected:
            merged["stated_period_scores"] = candidate["stated_period_scores"]
            merged["final_score"] = candidate["final_score"]
        if "OFFICIALS" in selected:
            merged["officials"] = candidate["officials"]
        merged["recognition"] = candidate["recognition"]
        saved = save_draft_changes(
            rules_capability=rules_capability,
            scoresheet_id=scoresheet_id,
            actor=actor,
            expected_version=expected_version,
            lease_token=lease_token,
            client_id=client_id,
            surface=surface,
            changes=[{"path": "/", "operation": "SET", "value": merged}],
            change_type="RECOGNITION_MERGE",
            explicit_save=True,
            allow_recognition_replace=True,
        )
        run.applied_draft_version = saved.draft_version
        run.save(update_fields=["applied_draft_version", "updated_at"])
        return saved


def sync_scoresheet(scoresheet: GameScoresheet, after_event: int) -> list[ScoresheetChangeLog]:
    if after_event < 0:
        after_event = 0
    return list(
        scoresheet.change_logs.filter(event_sequence__gt=after_event).order_by("event_sequence")[
            :500
        ]
    )


def _publication_labels(
    publication: ScoresheetPublication,
) -> tuple[str, dict[str, str]]:
    snapshot = publication.snapshot if isinstance(publication.snapshot, dict) else {}
    game = snapshot.get("header") if isinstance(snapshot.get("header"), dict) else {}
    teams = {
        row.get("side"): row
        for row in snapshot.get("teams", [])
        if isinstance(row, dict) and row.get("side") in {"A", "B"}
    }
    prior = snapshot.get("game_prior") if isinstance(snapshot.get("game_prior"), dict) else {}
    labels: dict[str, str] = {}
    for side in ("A", "B"):
        team = teams.get(side, {})
        prior_team = prior.get("team_a" if side == "A" else "team_b", {})
        team_id = str(prior_team.get("team_id") or "")
        name = str(team.get("name") or "")
        if team_id and name:
            labels[team_id] = name
    return str(game.get("game_number") or publication.scoresheet.game.code), labels


def publication_csv(publication: ScoresheetPublication) -> bytes:
    _, team_labels = _publication_labels(publication)
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["publication", publication.publication_number])
    writer.writerow(["team", "period", "score", "total", "won"])
    for row in publication.team_stats.select_related("team").order_by("side"):
        for period in row.period_scores:
            writer.writerow(
                [
                    team_labels.get(str(row.team_id), row.team.name),
                    period["period"],
                    period["score"],
                    row.total_score,
                    row.won,
                ]
            )
    writer.writerow([])
    writer.writerow(
        [
            "team",
            "player",
            "number",
            "appeared",
            "starter",
            "points",
            "1pt_events",
            "2pt_events",
            "3pt_events",
            "personal_fouls",
            "foul_types",
        ]
    )
    player_rows = publication.player_stats.select_related("team").order_by(
        "team__name", "jersey_number"
    )
    for row in player_rows:
        writer.writerow(
            [
                team_labels.get(str(row.team_id), row.team.name),
                row.player_name,
                row.jersey_number,
                row.appeared,
                row.starter,
                row.points,
                row.one_point_events,
                row.two_point_events,
                row.three_point_events,
                row.personal_fouls,
                " ".join(map(paper_foul_label, row.foul_types)),
            ]
        )
    return output.getvalue().encode("utf-8-sig")


def season_stats_xlsx(season_id) -> bytes:
    workbook = Workbook()
    teams_sheet = workbook.active
    teams_sheet.title = "球队单场统计"
    teams_sheet.append(["比赛", "发布版本", "球队", "节比分", "全场", "胜负", "暂停", "全队犯规"])
    publications = (
        ScoresheetPublication.objects.filter(
            scoresheet__game__season_id=season_id,
            current_for_scoresheets__isnull=False,
        )
        .select_related("scoresheet__game")
        .prefetch_related("team_stats__team", "player_stats__team")
        .order_by("scoresheet__game__date", "scoresheet__game__start_time")
    )
    for publication in publications:
        game_code, team_labels = _publication_labels(publication)
        for stat in publication.team_stats.all():
            teams_sheet.append(
                [
                    game_code,
                    publication.publication_number,
                    team_labels.get(str(stat.team_id), stat.team.name),
                    " / ".join(str(row.get("score", "")) for row in stat.period_scores),
                    stat.total_score,
                    "胜" if stat.won else "负",
                    str(stat.timeouts),
                    str(stat.team_fouls),
                ]
            )
    players_sheet = workbook.create_sheet("球员单场统计")
    players_sheet.append(
        [
            "比赛",
            "发布版本",
            "球队",
            "球员",
            "号码",
            "出场",
            "首发",
            "得分",
            "1分",
            "2分",
            "3分",
            "犯规",
            "犯规类型",
        ]
    )
    for publication in publications:
        game_code, team_labels = _publication_labels(publication)
        for stat in publication.player_stats.all():
            players_sheet.append(
                [
                    game_code,
                    publication.publication_number,
                    team_labels.get(str(stat.team_id), stat.team.name),
                    stat.player_name,
                    stat.jersey_number,
                    "是" if stat.appeared else "否",
                    "是" if stat.starter else "否",
                    stat.points,
                    stat.one_point_events,
                    stat.two_point_events,
                    stat.three_point_events,
                    stat.personal_fouls,
                    " ".join(map(paper_foul_label, stat.foul_types)),
                ]
            )
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()
