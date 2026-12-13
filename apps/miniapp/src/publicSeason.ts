import type { PublicSeason } from "@pkuba/api-client";

// Shared by the four public tabs for this launch only. Identity, registration
// and administrator requests must always use the active season instead.
let displayed: PublicSeason | undefined;
let pinnedId: string | undefined;

export function viewingSeason() {
  return displayed;
}

export function requestedSeasonId() {
  return pinnedId;
}

export function rememberSeason(season: PublicSeason | undefined, requested?: string) {
  displayed = season;
  pinnedId = season?.status === "ARCHIVED" && season.id === requested ? requested : undefined;
}
