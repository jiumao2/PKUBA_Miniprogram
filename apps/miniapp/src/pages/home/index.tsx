import { Button, Image, Picker, ScrollView, Text, View } from "@tarojs/components";
import Taro, { useDidShow } from "@tarojs/taro";
import { useEffect, useMemo, useRef, useState } from "react";
import { ApiError, type HomeDashboard, type PublicSeason } from "@pkuba/api-client";

import brushNumerals from "../../assets/brush-numerals.png";
import brushRule from "../../assets/brush-rule.png";
import freshmanWordmark from "../../assets/cup-freshman.png";
import pkuWordmark from "../../assets/cup-pku.png";
import weimingLake from "../../assets/weiming-lake.png";
import { api } from "../../api";
import { GameTimeline } from "../../components/game-timeline";
import { navigateToOnce, switchToScheduleDate } from "../../navigation";
import { rememberSeason, requestedSeasonId } from "../../publicSeason";
import { gameDetailRoute } from "../../routes";
import { usePublicPageShare } from "../../sharing";
import { formatDate } from "../../format";
import { setTabBarHidden, syncTabBar } from "../../tabbar";
import { SeasonHonors } from "./season-honors";
import {
  buildSeasonCalendar,
  calendarRangeOptions,
  type CalendarRange,
  densityLevel,
  localDateKey,
  shortDate,
  WEEKDAYS,
} from "./calendar";
import "./index.css";

type HomeLoadNotice = {
  title: string;
  detail: string;
};

function describeHomeLoadFailure(reason: unknown): HomeLoadNotice {
  if (reason instanceof ApiError && reason.code === "NO_PUBLIC_SEASON") {
    return {
      title: "当前处于休赛期",
      detail: "暂无公开赛季。",
    };
  }
  const message = reason instanceof Error ? reason.message.trim() : "读取失败";
  return {
    title: "暂时无法加载",
    detail: /[。！？!?]$/.test(message)
      ? `${message}请稍后重试。`
      : `${message}，请稍后重试。`,
  };
}

function SeasonMasthead({ season, onOpen }: { season?: PublicSeason; onOpen: () => void }) {
  const year = String(season?.year ?? "");
  const name = season?.name ?? "";
  // The admin form can include the same year in the cup name. Set it only once.
  const match = name.match(/^(\d{4})\s*(年?)\s*(新生杯|北大杯)$/);
  const datedCup = match?.[1] === year ? match : null;
  const cup = datedCup?.[3] ?? name;
  const wordmark = cup === "新生杯" ? freshmanWordmark : cup === "北大杯" ? pkuWordmark : null;
  return (
    <View
      className="hero"
      aria-role={season?.id ? "button" : undefined}
      aria-label={season?.id ? `切换赛季，正在查看${datedCup ? name : year + name}` : undefined}
      onClick={season?.id ? onOpen : undefined}
    >
      <Image className="hero-landscape" src={weimingLake} mode="aspectFit" aria-label="北大篮协 PKUBA·1997" />
      <View className="hero-copy">
        <View className="hero-year" aria-hidden={!!datedCup}>
          {!datedCup && <Text className="hero-transcript">{year}</Text>}
          {/* The ten digits share one vertical strip so the year works without a device font. */}
          {Array.from(year, (digit, index) => (
            <View className="hero-digit" key={index} aria-hidden>
              <Image
                className="hero-numerals"
                src={brushNumerals}
                mode="scaleToFill"
                style={{ top: `${-100 * Number(digit)}%` }}
              />
            </View>
          ))}
          {datedCup?.[2] && <Text className="hero-year-suffix">{datedCup[2]}</Text>}
          {season?.id && <View className="season-toggle" aria-hidden />}
        </View>
        <Text className={`hero-title${wordmark ? " hero-transcript" : ""}`}>{name}</Text>
        {wordmark && <Image className="hero-wordmark" src={wordmark} mode="aspectFit" aria-hidden />}
        {name && <Image className="hero-rule" src={brushRule} mode="aspectFit" aria-hidden />}
      </View>
    </View>
  );
}

function SeasonPicker({ selected, onSelect, onClose }: {
  selected: string;
  onSelect: (season: PublicSeason) => void;
  onClose: () => void;
}) {
  const [choices, setChoices] = useState<PublicSeason[]>([]);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let active = true;
    setFailed(false);
    void api.getPublicSeasons().then((items) => {
      if (active) {
        setChoices(items);
        setFailed(!items.length);
      }
    }).catch(() => { if (active) setFailed(true); });
    return () => { active = false; };
  }, [attempt]);

  return (
    <View className="season-shade" onClick={onClose} catchMove>
      <View className="season-sheet" onClick={(event) => event.stopPropagation()}>
        <View className="season-sheet-header">
          <Text>选择赛季</Text>
          <Text className="season-sheet-cancel" aria-role="button" onClick={onClose}>取消</Text>
        </View>
        {failed ? (
          <View className="season-loading" onClick={() => setAttempt((n) => n + 1)}>
            赛季列表读取失败，点击重试
          </View>
        ) : !choices.length ? (
          <View className="season-loading">正在读取赛季…</View>
        ) : (
          <ScrollView className="season-choices" scrollY style={{ height: `${choices.length * 106}rpx` }}>
            {choices.map((choice) => (
              <View
                key={choice.id}
                className={`season-choice${choice.id === selected ? " selected" : ""}`}
                aria-role="button"
                aria-label={`${choice.name}${choice.id === selected ? "，已选中" : ""}`}
                onClick={() => onSelect(choice)}
              >
                <Text className="season-choice-year">{choice.year}</Text>
                <Text className="season-choice-name">
                  {choice.name.replace(new RegExp(`^${choice.year}\\s*年?\\s*`), "") || choice.name}
                </Text>
                {choice.status === "PUBLISHED" && <Text className="season-choice-status">当前赛季</Text>}
                <View className="season-choice-check" aria-hidden />
              </View>
            ))}
          </ScrollView>
        )}
      </View>
    </View>
  );
}

export default function HomePage() {
  const requestId = useRef(0);
  const [dashboard, setDashboard] = useState<HomeDashboard | null>(null);
  const [loading, setLoading] = useState(true);
  const [notice, setNotice] = useState<HomeLoadNotice | null>(null);
  const [choosing, setChoosing] = useState(false);
  const [season, setSeason] = useState<PublicSeason>();
  const honors = dashboard?.honors ?? [];

  usePublicPageShare({
    title: season?.name ? `${season.name} · PKUBA` : "PKUBA 北大篮球赛事",
    path: "/pages/home/index",
  });

  function closePicker() {
    setChoosing(false);
    setTabBarHidden(false);
  }

  function loadHome(selectedId?: string) {
    const id = ++requestId.current;
    setLoading(true);
    setNotice(null);
    api.getHomeDashboard(selectedId)
      .then(async (home) => {
        // Older servers return the season metadata separately.
        const season = home.season ?? await api.getCurrentSeason();
        if (id !== requestId.current) return;
        if (selectedId && selectedId !== season.id) throw new Error("该赛季暂不可查看");
        rememberSeason(season, selectedId);
        setSeason(season);
        setDashboard({ ...home, season });
      })
      .catch((reason: unknown) => {
        if (id !== requestId.current) return;
        if (reason instanceof ApiError && reason.code === "NO_PUBLIC_SEASON") {
          rememberSeason(undefined);
          setSeason(undefined);
          setDashboard(null);
          if (selectedId) return loadHome();
        }
        setNotice(describeHomeLoadFailure(reason));
      })
      .finally(() => {
        if (id === requestId.current) setLoading(false);
      });
  }

  useDidShow(() => {
    closePicker();
    syncTabBar(0);
    loadHome(requestedSeasonId());
  });

  return (
    <View className="page home-page">
      <SeasonMasthead season={season} onOpen={() => {
        setTabBarHidden(true);
        setChoosing(true);
      }} />

      {loading && <State title="正在加载" />}
      {notice && <State title={notice.title} detail={notice.detail} />}
      {!loading && !notice && !!honors.length && <SeasonHonors divisions={honors} />}
      {!loading && !notice && dashboard && dashboard.mode !== "HONORS" && (
        <>
          {dashboard.daily_game_counts.some((day) => day.game_count > 0) && (
            <GameDensity key={season?.id} dashboard={dashboard} />
          )}
          <Matchday
            dashboard={dashboard}
            onSchedule={() => Taro.switchTab({ url: "/pages/schedule/index" })}
          />
        </>
      )}
      {choosing && season && <SeasonPicker
        selected={season.id}
        onClose={closePicker}
        onSelect={(choice) => {
          closePicker();
          // Explicitly selecting even the default archive pins it for this launch.
          rememberSeason(choice, choice.id);
          if (choice.id !== season.id || choice.status !== season.status || notice || loading) {
            setSeason(choice);
            loadHome(choice.id);
          }
        }}
      />}
    </View>
  );
}

function GameDensity({ dashboard }: { dashboard: HomeDashboard }) {
  const season = dashboard.season;
  const [range, setRange] = useState<CalendarRange>("all");
  const days = dashboard.daily_game_counts;
  const today = localDateKey(new Date());
  const seasonStart = season?.starts_on ?? today;
  const seasonEnd = season?.ends_on ?? today;
  const rangeOptions = useMemo(
    () => calendarRangeOptions(seasonStart, seasonEnd),
    [seasonEnd, seasonStart],
  );
  const effectiveRange = rangeOptions.some((option) => option.value === range) ? range : "all";
  const rangeIndex = Math.max(0, rangeOptions.findIndex((option) => option.value === effectiveRange));
  const anchor = season?.status === "ARCHIVED" ? dashboard.calendar_end_date ?? today : today;
  const cells = buildSeasonCalendar(anchor, days, effectiveRange, seasonStart, seasonEnd);
  const activeCells = cells.filter((cell) => !cell.outside);
  const maxGames = Math.max(0, ...days.map((day) => day.game_count));
  const totalGames = activeCells.reduce((total, day) => total + day.gameCount, 0);
  const firstDate = activeCells[0]?.date ?? seasonStart;
  const lastDate = activeCells[activeCells.length - 1]?.date ?? seasonEnd;

  return (
    <View className="game-density">
      <View className="game-density-heading">
        <Picker
          mode="selector"
          range={rangeOptions.map((option) => option.label)}
          value={rangeIndex}
          onCancel={() => setTabBarHidden(false)}
          onChange={(event) => {
            setTabBarHidden(false);
            const next = rangeOptions[Number(event.detail.value)];
            if (next) setRange(next.value);
          }}
        >
          <View
            className="game-density-range-trigger"
            aria-label={`选择比赛日历范围，当前${rangeOptions[rangeIndex].label}`}
            onClick={() => setTabBarHidden(true)}
          >
            <Text className="game-density-title">比赛日历</Text>
            <Text className="game-density-range-label">{rangeOptions[rangeIndex].label}</Text>
            <Text className="game-density-range-chevron" aria-hidden>⌄</Text>
          </View>
        </Picker>
        <Text className="game-density-total">
          {shortDate(firstDate)}—{shortDate(lastDate)} · {totalGames} 场
        </Text>
      </View>
      <View className="game-density-weekdays" aria-hidden>
        {WEEKDAYS.map((weekday) => <Text key={weekday}>{weekday}</Text>)}
      </View>
      <View className="game-density-grid">
        {cells.map((cell) => cell.outside ? (
          <View
            aria-label={`${formatDate(cell.date)}，不可选择`}
            className="game-density-day is-outside"
            key={cell.key}
          >
            <Text className="game-density-date">{shortDate(cell.date)}</Text>
          </View>
        ) : (
          <View
            aria-label={`${formatDate(cell.date)}，${cell.gameCount} 场比赛${cell.date === today ? "，今天" : ""}`}
            className={`game-density-day level-${densityLevel(cell.gameCount, maxGames)} ${cell.date === today ? "is-today" : ""}`}
            key={cell.key}
            onClick={() => void switchToScheduleDate(cell.date)}
          >
            <View className="game-density-date-row">
              <Text className="game-density-date">{shortDate(cell.date)}</Text>
              {cell.date === today && <Text className="game-density-today">今</Text>}
            </View>
            <Text className="game-density-count">{cell.gameCount}</Text>
          </View>
        ))}
      </View>
    </View>
  );
}

function Matchday({ dashboard, onSchedule }: { dashboard: HomeDashboard; onSchedule: () => void }) {
  if (dashboard.mode === "EMPTY") {
    return (
      <View className="matchday empty-matchday">
        <Text className="matchday-title">暂无近期比赛</Text>
        <Button className="text-button" onClick={onSchedule}>查看完整赛程</Button>
      </View>
    );
  }
  const recentResults = dashboard.mode === "RECENT_RESULTS";
  const today = dashboard.mode === "TODAY";
  const title = recentResults
    ? "最近三个比赛日"
    : dashboard.display_date
      ? formatDate(dashboard.display_date)
      : "比赛日";
  return (
    <View className="matchday">
      <View className="matchday-heading">
        <View>
          <Text className="section-kicker">
            {recentResults ? "近期赛果" : today ? "今日比赛" : "下一比赛日"}
          </Text>
          <Text className="matchday-title">{title}</Text>
        </View>
        <Text className="game-count">{dashboard.total_games} 场</Text>
      </View>
      <GameTimeline
        games={dashboard.games}
        showDates={recentResults || dashboard.games.some((game) => game.date !== dashboard.display_date)}
        onGameClick={(game) => void navigateToOnce(gameDetailRoute(game.id))}
      />
      <Button className="text-button" onClick={onSchedule}>
        {recentResults ? "查看全部赛程与赛果" : "查看完整赛程"}
      </Button>
    </View>
  );
}

function State({ title, detail }: { title: string; detail?: string }) {
  return (
    <View className="state">
      <Text className="state-title">{title}</Text>
      {detail && <Text className="state-detail">{detail}</Text>}
    </View>
  );
}
