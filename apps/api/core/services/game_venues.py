from datetime import date
from uuid import UUID

from django.utils import timezone

from core.models import Game, SlotReservation, Venue


def resolve_venue_name(
    game: Game,
    *,
    current_id: UUID | None,
    venue_id: UUID | None,
    name: str,
    target_date: date,
    period_id: UUID | None,
) -> str:
    # A score edit must retain the stored name, even after a rename or deactivation.
    if (
        venue_id == current_id
        and name == game.venue_name
        and target_date == game.date
        and period_id == game.period_id
    ):
        return game.venue_name
    if venue_id is None:
        return name.strip()
    return Venue.objects.get(
        id=venue_id, season=game.season, active=True, is_standard=True,
    ).name


def sync_venue_reservation(game: Game, venue_id: UUID | None) -> None:
    """Apply the validated game snapshot in the caller's transaction."""
    allocations = list(
        SlotReservation.objects.select_for_update().filter(
            converted_game=game,
            status=SlotReservation.Status.CONVERTED,
        )
    )
    if venue_id and game.status != Game.Status.VOID:
        allocation = allocations.pop(0) if allocations else SlotReservation(
            season=game.season, converted_game=game,
        )
        if (
            allocation.venue_id != venue_id
            or allocation.venue_name != game.venue_name
            or allocation.date != game.date
            or allocation.period_id != game.period_id
        ):
            allocation.date = game.date
            allocation.period_id = game.period_id
            allocation.venue_id = venue_id
            allocation.venue_name = game.venue_name
            allocation.status = SlotReservation.Status.CONVERTED
            allocation.released_at = None
            allocation.save()
    for allocation in allocations:
        allocation.status = SlotReservation.Status.RELEASED
        allocation.released_at = timezone.now()
        allocation.save(update_fields=["status", "released_at", "updated_at"])
    # Subsequent audit snapshots must read the new association.
    getattr(game, "_prefetched_objects_cache", {}).pop("converted_reservations", None)
