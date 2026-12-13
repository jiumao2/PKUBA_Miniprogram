// @vitest-environment jsdom
import React from "react";
import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({
  getCurrentSeason: vi.fn(),
  getPublicSeasons: vi.fn(),
  getHomeDashboard: vi.fn(),
  switchTab: vi.fn(),
  switchToScheduleDate: vi.fn(),
  setTabBarHidden: vi.fn(),
  show: () => {},
}));

vi.mock("@tarojs/taro", async () => {
  const ReactModule = await import("react");
  return {
    default: { switchTab: state.switchTab, showShareMenu: vi.fn().mockResolvedValue({}) },
    useDidShow: (callback: () => void) => {
      state.show = callback;
      ReactModule.useEffect(callback, []);
    },
    useShareAppMessage: vi.fn(),
    useShareTimeline: vi.fn(),
  };
});

vi.mock("@tarojs/components", () => ({
  ScrollView: ({ children }: any) => <div>{children}</div>,
  Button: ({ children, onClick, ...props }: any) => (
    <button onClick={onClick} {...props}>{children}</button>
  ),
  Image: ({ src, ...props }: any) => <img src={src} {...props} />,
  Picker: ({ children, onCancel, onChange }: any) => (
    <div data-testid="calendar-range-picker">
      {children}
      <button
        data-testid="calendar-range-select"
        onClick={() => onChange({ detail: { value: 1 } })}
      >
        选择三月
      </button>
      <button data-testid="calendar-range-cancel" onClick={() => onCancel({})}>
        取消选择
      </button>
    </div>
  ),
  Text: ({ children, "aria-role": role, ...props }: any) => <span role={role} {...props}>{children}</span>,
  View: ({ children, "aria-role": role, catchMove: _catchMove, ...props }: any) => <div role={role} {...props}>{children}</div>,
}));

vi.mock("../../api", () => ({
  api: {
    getCurrentSeason: state.getCurrentSeason,
    getPublicSeasons: state.getPublicSeasons,
    getHomeDashboard: state.getHomeDashboard,
  },
}));
vi.mock("../../components/game-timeline", () => ({ GameTimeline: () => null }));
vi.mock("../../navigation", () => ({
  navigateToOnce: vi.fn(),
  switchToScheduleDate: state.switchToScheduleDate,
}));
vi.mock("../../tabbar", () => ({
  setTabBarHidden: state.setTabBarHidden,
  syncTabBar: vi.fn(),
}));

import { ApiError } from "@pkuba/api-client";

import HomePage from "./index";
import { rememberSeason, requestedSeasonId, viewingSeason } from "../../publicSeason";

const season = {
  id: "season-published",
  name: "2026 北大杯",
  competition_type: "PKU_CUP",
  year: 2026,
  status: "PUBLISHED",
  starts_on: "2026-03-21",
  ends_on: "2026-05-31",
  version: 1,
  divisions: [],
};

const dashboard = {
  mode: "EMPTY",
  display_date: null,
  total_games: 0,
  games: [],
  calendar_start_date: null,
  calendar_end_date: null,
  daily_game_counts: [],
};

const honors = [
  { division_name: "男篮", gender: "MEN", champion: "甲队", runner_up: "乙队", third_place: ["丙队", "丁队"] },
  { division_name: "女篮", gender: "WOMEN", champion: "戊队", runner_up: "己队", third_place: ["庚队"] },
];

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-04-01T04:00:00Z"));
  vi.clearAllMocks();
  rememberSeason(undefined);
  state.getHomeDashboard.mockResolvedValue(dashboard);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("HomePage public-season states", () => {
  it("puts both podiums before the calendar using the same home response", async () => {
    state.getHomeDashboard.mockResolvedValue({
      ...dashboard, season, honors, mode: "RECENT_RESULTS",
      daily_game_counts: [{ date: "2026-03-28", game_count: 2 }],
    });
    const { container } = render(<HomePage />);
    const title = await screen.findByText("赛季名次");
    expect(title.compareDocumentPosition(screen.getByText("比赛日历")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getAllByText("冠军")).toHaveLength(2);
    expect(screen.getByText("丙队、丁队")).toBeVisible();
    expect(screen.getByText("庚队")).toBeVisible();
    expect(container.querySelectorAll(".honors-division")).toHaveLength(2);
    expect(container.querySelector(".honors-women .honors-winner")).toHaveTextContent("戊队");
    expect(state.getCurrentSeason).not.toHaveBeenCalled();
  });

  it("updates the brush lettering from the returned season, including the year", async () => {
    state.getHomeDashboard.mockResolvedValueOnce({
      ...dashboard, season: { ...season, name: "新生杯", competition_type: "FRESHMAN_CUP" },
    }).mockResolvedValueOnce({
      ...dashboard, season: { ...season, name: "北大杯", year: 2027 },
    });
    const { container } = render(<HomePage />);
    await screen.findByText("新生杯");
    const wordmark = () => container.querySelector(".hero-wordmark")?.getAttribute("src");
    const fresh = wordmark();
    expect(fresh).toBeTruthy();
    expect(screen.getByText("2026")).toBeInTheDocument();
    expect(container.querySelectorAll(".hero-digit")).toHaveLength(4);
    await act(async () => state.show());
    expect(screen.getByText("2027")).toBeInTheDocument();
    expect(screen.getByText("北大杯")).toBeInTheDocument();
    expect(wordmark()).toBeTruthy();
    expect(wordmark()).not.toEqual(fresh);
    expect(screen.queryByText(/新生杯|2026/)).toBeNull();
  });

  it.each([
    ["2026 年北大杯", true, "年"],
    ["2026 新生杯", true, ""],
    ["2025 北大杯", false, ""],
    ["北大杯纪念赛", false, ""],
  ] as const)("only sets matching cup names in brush lettering for %s", async (name, useWordmark, suffix) => {
    state.getHomeDashboard.mockResolvedValue({ ...dashboard, season: { ...season, name } });
    const { container } = render(<HomePage />);
    const title = await screen.findByText(name);
    expect(Boolean(container.querySelector(".hero-wordmark"))).toBe(useWordmark);
    expect(container.querySelector(".hero-year-suffix")?.textContent ?? "").toBe(suffix);
    if (!useWordmark) expect(title).not.toHaveClass("hero-transcript");
  });

  it("keeps the division order and full team names in the four-division layout", async () => {
    const names = ["男甲", "女甲", "男乙", "女乙"];
    const divisions = names.map((division_name, i) => ({
      ...honors[i % 2], division_name, champion: `计算机学院联合代表队${i + 1}`,
    }));
    state.getHomeDashboard.mockResolvedValue({
      ...dashboard, season, mode: "HONORS", honors: divisions,
    });
    const { container } = render(<HomePage />);
    await screen.findByText("赛季名次");
    expect(Array.from(container.querySelectorAll(".honors-group"), node => node.textContent)).toEqual(names);
    expect(Array.from(container.querySelectorAll(".honors-winner"), node => node.textContent))
      .toEqual(divisions.map(item => item.champion));
    expect(screen.getByText(season.name)).toBeVisible();
  });

  it("keeps compatibility with legacy HONORS snapshots until a new season is published", async () => {
    state.getHomeDashboard.mockResolvedValueOnce({
      ...dashboard, mode: "HONORS", honors, season: { name: "上届赛事", year: 2025 },
    }).mockResolvedValueOnce({ ...dashboard, season, honors: [] });
    render(<HomePage />);
    expect(await screen.findByText("上届赛事")).toBeVisible();
    expect(screen.getByText("赛季名次")).toBeVisible();
    expect(screen.queryByText(/比赛日历|暂无近期比赛|查看完整赛程/)).toBeNull();
    await act(async () => state.show());
    expect(screen.getByText(season.name)).toBeVisible();
    expect(screen.queryByText(/赛季名次|上届赛事/)).toBeNull();
    expect(screen.getByText("查看完整赛程")).toBeVisible();
  });

  it("browses an archived calendar without years of empty cells and keeps selection across shows", async () => {
    const old = { ...season, id: "archive", name: "2023 新生杯", year: 2023, status: "ARCHIVED" };
    const archived = {
      ...dashboard, season: old, honors, calendar_end_date: "2023-11-11",
      daily_game_counts: [{ date: "2023-11-11", game_count: 2 }],
    };
    state.getHomeDashboard.mockResolvedValueOnce({ ...dashboard, season }).mockResolvedValue(archived);
    state.getPublicSeasons.mockResolvedValue([season, old]);
    const { container } = render(<HomePage />);
    const button = await screen.findByLabelText(/切换赛季/);
    fireEvent.click(button);
    expect(await screen.findByText("当前赛季")).toBeVisible();
    expect(screen.queryByText("已归档")).toBeNull();
    expect(state.setTabBarHidden).toHaveBeenLastCalledWith(true);
    fireEvent.click(screen.getByText("取消"));
    expect(state.getHomeDashboard).toHaveBeenCalledTimes(1);
    expect(state.setTabBarHidden).toHaveBeenLastCalledWith(false);
    fireEvent.click(button);
    fireEvent.click(await screen.findByText("新生杯"));
    expect(await screen.findByText("赛季名次")).toBeVisible();
    expect(container.querySelectorAll(".game-density-day")).toHaveLength(7);
    expect(screen.getByText("11/6—11/12 · 2 场")).toBeVisible();
    expect(state.setTabBarHidden).toHaveBeenLastCalledWith(false);
    expect(viewingSeason()?.id).toBe("archive");
    await act(async () => state.show());
    expect(state.getHomeDashboard).toHaveBeenLastCalledWith("archive");
    fireEvent.click(screen.getByLabelText(/切换赛季/));
    state.getHomeDashboard.mockResolvedValue({ ...dashboard, season });
    fireEvent.click(await screen.findByText("当前赛季"));
    await screen.findByText("查看完整赛程");
    expect(requestedSeasonId()).toBeUndefined();
    expect(viewingSeason()?.id).toBe(season.id);
  });

  it("pins a manually selected archive even when it was the offseason default", async () => {
    const old = { ...season, id: "previous", status: "ARCHIVED", name: "上届比赛" };
    state.getHomeDashboard.mockResolvedValue({ ...dashboard, season: old });
    state.getPublicSeasons.mockResolvedValue([season, old]);
    const { container } = render(<HomePage />);
    fireEvent.click(await screen.findByLabelText(/切换赛季/));
    await screen.findByText("当前赛季");
    expect(requestedSeasonId()).toBeUndefined();
    fireEvent.click(container.querySelector(".season-choice.selected")!);
    expect(requestedSeasonId()).toBe(old.id);
    await act(async () => state.show());
    expect(state.getHomeDashboard).toHaveBeenLastCalledWith(old.id);
  });

  it("retries the picker and ignores a late response after selecting a different season", async () => {
    let finish!: (value: unknown) => void;
    const past = { ...season, id: "past", status: "ARCHIVED", name: "上届比赛" };
    state.getHomeDashboard.mockResolvedValueOnce({ ...dashboard, season })
      .mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }))
      .mockResolvedValueOnce({ ...dashboard, season });
    state.getPublicSeasons.mockRejectedValueOnce(new Error("offline")).mockResolvedValue([season, past]);
    render(<HomePage />);
    fireEvent.click(await screen.findByLabelText(/切换赛季/));
    fireEvent.click(await screen.findByText(/赛季列表读取失败/));
    fireEvent.click(await screen.findByText("上届比赛"));
    expect(viewingSeason()?.id).toBe(past.id);
    fireEvent.click(screen.getByLabelText(/切换赛季/));
    fireEvent.click(await screen.findByText("当前赛季"));
    await act(async () => finish({ ...dashboard, season: past, honors }));
    expect(viewingSeason()?.id).toBe(season.id);
    expect(screen.queryByText("赛季名次")).toBeNull();
  });

  it("discards a late response with last season's winners", async () => {
    let finish!: (value: unknown) => void;
    state.getHomeDashboard.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }))
      .mockResolvedValueOnce({ ...dashboard, season, honors: [] });
    render(<HomePage />);
    await act(async () => state.show());
    await act(async () => finish({ ...dashboard, mode: "HONORS", honors, season: { name: "上届" } }));
    expect(screen.getByText(season.name)).toBeVisible();
    expect(screen.queryByText("赛季名次")).toBeNull();
  });

  it("keeps the title empty while loading, then shows the actual season name", async () => {
    let resolveSeason!: (value: typeof season) => void;
    state.getCurrentSeason.mockReturnValue(new Promise<typeof season>((resolve) => {
      resolveSeason = resolve;
    }));

    const { container } = render(<HomePage />);

    expect(screen.getByText("正在加载")).toBeVisible();
    expect(container.querySelector(".hero-title")).toBeEmptyDOMElement();
    expect(screen.queryByText("北大杯")).not.toBeInTheDocument();

    resolveSeason({ ...season, name: "2026 新生杯", competition_type: "FRESHMAN_CUP" });

    expect(await screen.findByText("2026 新生杯")).toBeVisible();
    expect(screen.queryByText("北大杯")).not.toBeInTheDocument();
  });

  it("renders NO_PUBLIC_SEASON as a normal offseason state", async () => {
    state.getCurrentSeason.mockRejectedValue(
      new ApiError("当前处于休赛期，暂无公开赛季。", 404, "NO_PUBLIC_SEASON"),
    );

    render(<HomePage />);

    expect(await screen.findByText("当前处于休赛期")).toBeVisible();
    expect(screen.getByText("暂无公开赛季。")).toBeVisible();
    expect(screen.queryByText("暂时无法加载")).not.toBeInTheDocument();
    expect(screen.queryByText(/请稍后重试/)).not.toBeInTheDocument();
    expect(screen.queryByText("北大杯")).not.toBeInTheDocument();
  });

  it("keeps a punctuated operational error readable", async () => {
    state.getCurrentSeason.mockRejectedValue(
      new ApiError("网关暂时繁忙。", 503, "UPSTREAM_UNAVAILABLE"),
    );

    render(<HomePage />);

    expect(await screen.findByText("暂时无法加载")).toBeVisible();
    expect(screen.getByText("网关暂时繁忙。请稍后重试。")).toBeVisible();
    expect(screen.queryByText(/。，/)).not.toBeInTheDocument();
    expect(screen.queryByText("北大杯")).not.toBeInTheDocument();
  });

  it.each([
    { days: [] },
    { days: [{ date: "2026-03-28", game_count: 0 }] },
  ])("hides the calendar without positive counts ($days) but keeps the empty-state entry", async ({ days }) => {
    state.getCurrentSeason.mockResolvedValue(season);
    state.getHomeDashboard.mockResolvedValue({ ...dashboard, daily_game_counts: days });

    render(<HomePage />);

    expect(await screen.findByText("暂无近期比赛")).toBeVisible();
    expect(screen.queryByText("比赛日历")).not.toBeInTheDocument();
    expect(screen.queryByTestId("calendar-range-picker")).not.toBeInTheDocument();
    fireEvent.click(screen.getByText("查看完整赛程"));
    expect(state.switchTab).toHaveBeenCalledWith({ url: "/pages/schedule/index" });
    expect(screen.queryByText("当前处于休赛期")).not.toBeInTheDocument();
    expect(screen.queryByText("暂时无法加载")).not.toBeInTheDocument();
  });

  it.each([
    ["2026-03-15", "RECENT_RESULTS"],
    ["2026-06-01", "NEXT_DAY"],
  ])("shows the calendar with only games on %s, even outside season bounds", async (date, mode) => {
    state.getCurrentSeason.mockResolvedValue(season);
    state.getHomeDashboard.mockResolvedValue({
      ...dashboard,
      mode,
      display_date: date,
      total_games: 1,
      daily_game_counts: [{ date, game_count: 1 }],
    });

    render(<HomePage />);

    await screen.findByText("比赛日历");
    expect(screen.getByLabelText(/4月1日.*0 场比赛.*今天/)).toBeVisible();
    fireEvent.click(screen.getByLabelText(/，1 场比赛/));
    expect(state.switchToScheduleDate).toHaveBeenCalledExactlyOnceWith(date);
  });

  it("keeps the today badge inside the clickable date with double-digit game counts", async () => {
    vi.setSystemTime(new Date("2026-12-13T04:00:00Z"));
    state.getHomeDashboard.mockResolvedValue({
      ...dashboard, season, daily_game_counts: [{ date: "2026-12-13", game_count: 12 }],
    });
    render(<HomePage />);
    const today = await screen.findByLabelText(/12月13日.*12 场比赛.*今天/);
    expect(today).toHaveTextContent("12/13");
    expect(today.querySelector(".game-density-count")).toHaveTextContent("12");
    fireEvent.click(screen.getByText("今"));
    expect(state.switchToScheduleDate).toHaveBeenCalledExactlyOnceWith("2026-12-13");
  });

  it("defaults to game days plus today, then selects a month and sends a clicked day as a one-shot schedule focus", async () => {
    state.getCurrentSeason.mockResolvedValue(season);
    state.getHomeDashboard.mockResolvedValue({
      ...dashboard,
      mode: "NEXT_DAY",
      display_date: "2026-04-02",
      total_games: 1,
      daily_game_counts: [
        { date: "2026-03-28", game_count: 2 },
        { date: "2026-04-02", game_count: 1 },
      ],
    });

    render(<HomePage />);

    await screen.findByText("比赛日历");
    expect(screen.getByText("全部")).toBeVisible();
    expect(screen.getByText("3/23—4/5 · 3 场")).toBeVisible();
    expect(screen.getByLabelText(/4月1日.*今天/)).toBeVisible();
    fireEvent.click(screen.getByLabelText(/4月5日.*0 场比赛/));
    expect(state.switchToScheduleDate).toHaveBeenCalledExactlyOnceWith("2026-04-05");
    state.switchToScheduleDate.mockClear();

    state.setTabBarHidden.mockClear();
    fireEvent.click(screen.getByLabelText("选择比赛日历范围，当前全部"));
    expect(state.setTabBarHidden).toHaveBeenLastCalledWith(true);
    fireEvent.click(screen.getByTestId("calendar-range-cancel"));
    expect(state.setTabBarHidden).toHaveBeenLastCalledWith(false);
    expect(screen.getByText("全部")).toBeVisible();

    fireEvent.click(screen.getByLabelText("选择比赛日历范围，当前全部"));
    expect(state.setTabBarHidden).toHaveBeenLastCalledWith(true);
    fireEvent.click(screen.getByTestId("calendar-range-select"));
    expect(state.setTabBarHidden).toHaveBeenLastCalledWith(false);
    expect(screen.getByText("2026年3月")).toBeVisible();

    fireEvent.click(screen.getByLabelText(/3月21日 周六，0 场比赛/));
    expect(state.switchToScheduleDate).toHaveBeenCalledExactlyOnceWith("2026-03-21");
  });
});
