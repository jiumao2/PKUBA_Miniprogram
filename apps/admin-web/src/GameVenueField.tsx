import { useId, useState } from "react";
import type { MobileAdminGame, MobileScheduleOptions } from "@pkuba/api-client";

import "./game-venue-field.css";

type VenueValue = Pick<MobileAdminGame, "standard_venue_id" | "venue_name">;

export function GameVenueField({ game, baseline, venues, onChange }: {
  game: VenueValue;
  baseline?: VenueValue;
  venues: MobileScheduleOptions["venues"];
  onChange: (value: VenueValue) => void;
}) {
  const fieldId = useId();
  const [manual, setManual] = useState<boolean | null>(null);
  const matches = venues.filter((venue) => venue.name === game.venue_name);
  // Imported games often have only a name. Matching it must not change the submitted ID.
  const standard = game.standard_venue_id
    ? matches.find((venue) => venue.id === game.standard_venue_id)
    : matches.length === 1 ? matches[0] : undefined;
  const custom = manual ?? (!game.standard_venue_id && !standard);

  return (
    <div className="game-venue-field">
      <div className="game-venue-heading">
        <label htmlFor={fieldId}>比赛场地</label>
        {custom && (
          <button type="button" className="text-action" onClick={() => setManual(false)}>
            改选标准场地
          </button>
        )}
      </div>
      {custom ? (
        <input id={fieldId} value={game.venue_name} maxLength={120} required
          placeholder="请输入场地名称"
          onChange={(event) => {
            setManual(true);
            onChange({ standard_venue_id: null, venue_name: event.target.value });
          }}
        />
      ) : (
        <select id={fieldId} value={standard?.id ?? "original"} onChange={(event) => {
          const selected = venues.find((venue) => venue.id === event.target.value);
          if (selected) {
            const nameOnly = baseline?.standard_venue_id === null && baseline.venue_name === selected.name;
            onChange({ standard_venue_id: nameOnly ? null : selected.id, venue_name: selected.name });
            setManual(false);
          } else if (event.target.value === "custom") {
            setManual(true);
            if (standard || game.standard_venue_id) {
              onChange({ standard_venue_id: null, venue_name: "" });
            }
          }
        }}>
          {!standard && (
            <option value="original" disabled>
              {game.venue_name ? game.venue_name + "（原场地）" : "请选择标准场地"}
            </option>
          )}
          {venues.map((venue) => <option key={venue.id} value={venue.id}>{venue.name}</option>)}
          <option value="custom">其他场地 · 手动填写</option>
        </select>
      )}
    </div>
  );
}
