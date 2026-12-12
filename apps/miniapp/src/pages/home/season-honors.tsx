import { Image, Text, View } from "@tarojs/components";
import type { HomeDashboard } from "@pkuba/api-client";

import laurel from "../../assets/laurel.png";
import "./season-honors.css";

type Honors = HomeDashboard["honors"];

function winnerSize(length: number) {
  if (length > 7) return " full-width";
  if (length > 4) return " long";
  if (length > 3) return " medium";
  if (length === 3) return " three";
  return "";
}

function Place({ label, teams }: { label: string; teams: string[] }) {
  const names = teams.join("、");
  return (
    <View className="honors-place">
      <Text className="honors-label">{label}</Text>
      <Text className={`honors-names${names.length > 6 ? " compact" : ""}`}>
        {names.length > 9 ? teams.join("\n") : names}
      </Text>
    </View>
  );
}

export function SeasonHonors({ divisions }: { divisions: Honors }) {
  return (
    <View className={`season-honors${divisions.length > 2 ? " many-divisions" : ""}`}>
      <View className="honors-title">
        <Text>赛季名次</Text>
        <Text className="honors-subtitle" aria-hidden>SEASON HONORS</Text>
      </View>
      <View className="honors-grid">
        {divisions.map(({ division_name, gender, champion, runner_up, third_place }) => (
          <View
            className={`honors-division${gender === "WOMEN" ? " honors-women" : ""}`}
            key={division_name}
          >
            <View className={`honors-podium${winnerSize(champion.length)}`}>
              <Image className="honors-laurel" src={laurel} mode="aspectFit" aria-hidden />
              <View className="honors-award">
                <View className="honors-heading">
                  <Text className="honors-group">{division_name}</Text>
                  <View className="honors-dot" aria-hidden />
                  <Text>冠军</Text>
                </View>
                <Text className="honors-winner">{champion}</Text>
              </View>
              <Image className="honors-laurel right" src={laurel} mode="aspectFit" aria-hidden />
            </View>
            <View className="honors-places">
              <Place label="亚军" teams={[runner_up]} />
              <Place label="季军" teams={third_place} />
            </View>
          </View>
        ))}
      </View>
    </View>
  );
}
