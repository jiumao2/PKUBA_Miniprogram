"""Read-only competition browsing, separate from active-season permissions."""

from uuid import UUID

from django.db.models import Case, F, OuterRef, QuerySet, Subquery, When

from core.models import AdminAuditLog, Season

VISIBLE_STATUSES = (Season.Status.PUBLISHED, Season.Status.ARCHIVED)


def browse_seasons() -> QuerySet[Season]:
    # Corrections change updated_at. Prefer the lifecycle event, then fall back
    # to configured dates for old seasons with no archive event.
    archived_at = AdminAuditLog.objects.filter(
        object_type="Season",
        object_id=OuterRef("id"),
        action="SEASON_LIFECYCLE_APPLIED",
        after__status=Season.Status.ARCHIVED,
    ).order_by("-created_at", "-id")
    return Season.objects.filter(status__in=VISIBLE_STATUSES).order_by(
        Case(When(status=Season.Status.PUBLISHED, then=0), default=1),
        Subquery(archived_at.values("created_at")[:1]).desc(nulls_last=True),
        F("ends_on").desc(),
        "-created_at",
        "-id",
    )


def browse_season(season_id: UUID | None = None) -> Season | None:
    if season_id is not None:
        # An invalid or private selection must never silently return another season.
        return Season.objects.filter(id=season_id, status__in=VISIBLE_STATUSES).first()
    return browse_seasons().first()
