// @vitest-environment jsdom
import React from "react";
import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({
  consumeScheduleFocusIntent: vi.fn(),
  show: () => {},
  scrollerRender: vi.fn(),
  getBrackets: vi.fn(),
  getCurrentSeason: vi.fn(),
}));

vi.mock("@tarojs/taro", async () => {
  return {
    useDidShow: (callback: () => void) => { state.show = callback; },
  };
});
vi.mock("@tarojs/components", () => ({
  Button: "button",
  Text: ({ children, ...props }: any) => <span {...props}>{children}</span>,
  View: ({ children, ...props }: any) => <div {...props}>{children}</div>,
}));
vi.mock("../../api", () => ({ api: state }));
vi.mock("../../components/bracket-view", () => ({ BracketView: ({ data }: any) => <div>{data.season_id}</div> }));
vi.mock("../../components/schedule-day-scroller", () => ({
  ScheduleDayScroller: ({ focusIntent, refreshKey, seasonId }: any) => {
    state.scrollerRender(refreshKey);
    return <div data-testid="schedule-focus" data-season={seasonId}>{focusIntent?.date ?? "today"}</div>;
  },
}));
vi.mock("../../navigation", () => ({
  consumeScheduleFocusIntent: state.consumeScheduleFocusIntent,
  navigateToOnce: vi.fn(),
}));
vi.mock("../../sharing", () => ({ usePublicPageShare: vi.fn() }));
vi.mock("../../tabbar", () => ({ syncTabBar: vi.fn() }));

import SchedulePage from "./index";
import { rememberSeason } from "../../publicSeason";

afterEach(() => {
  cleanup();
  rememberSeason(undefined);
  vi.clearAllMocks();
});

describe("SchedulePage calendar handoff", () => {
  const live = { id: "live", year: 2026, name: "新生杯", status: "PUBLISHED" };
  const archived = { id: "past", year: 2026, name: "北大杯", status: "ARCHIVED" };

  it("resolves a direct entry before starting the scroller and uses the same season for brackets", async () => {
    state.consumeScheduleFocusIntent.mockReturnValue(null);
    state.getCurrentSeason.mockResolvedValueOnce(archived);
    state.getBrackets.mockResolvedValueOnce({ season_id: archived.id });
    render(<SchedulePage />);
    act(() => state.show());
    expect(state.scrollerRender).not.toHaveBeenCalled();
    expect(state.getCurrentSeason).toHaveBeenCalledWith({});
    expect(await screen.findByTestId("schedule-focus")).toHaveAttribute("data-season", archived.id);
    fireEvent.click(screen.getByText("淘汰赛"));
    expect(state.getBrackets).toHaveBeenCalledWith(archived.id);
    await screen.findByText(archived.id);
  });

  it("prefers an explicit choice made while resolving the default season", async () => {
    state.getCurrentSeason.mockResolvedValueOnce(live);
    render(<SchedulePage />);
    act(() => state.show());
    rememberSeason(archived, archived.id);
    expect(await screen.findByTestId("schedule-focus")).toHaveAttribute("data-season", archived.id);
  });

  it("allows a failed cold entry to retry without a seasonless schedule request", async () => {
    state.getCurrentSeason.mockRejectedValueOnce(new Error("读取失败")).mockResolvedValueOnce(live);
    render(<SchedulePage />);
    act(() => state.show());
    const retry = await screen.findByRole("button", { name: "重新加载" });
    expect(state.scrollerRender).not.toHaveBeenCalled();
    fireEvent.click(retry);
    expect(await screen.findByTestId("schedule-focus")).toHaveAttribute("data-season", live.id);
  });

  it("discards the previous focus and ignores late brackets when the season changes", async () => {
    let finish!: (response: object) => void;
    state.getBrackets.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }))
      .mockResolvedValueOnce({ season_id: "previous" });
    state.consumeScheduleFocusIntent.mockReturnValueOnce({ date: "2026-11-11", id: 1 }).mockReturnValue(null);
    rememberSeason({ id: "live", year: 2026, name: "新生杯", status: "PUBLISHED" });
    render(<SchedulePage />);
    act(() => state.show());
    fireEvent.click(screen.getByText("淘汰赛"));
    expect(state.getBrackets).toHaveBeenCalledWith("live");
    rememberSeason({ id: "previous", year: 2026, name: "北大杯", status: "ARCHIVED" }, "previous");
    act(() => state.show());
    await screen.findByText("previous");
    await act(async () => finish({ season_id: "live" }));
    expect(screen.queryByText("live")).toBeNull();
    fireEvent.click(screen.getByText("赛程赛果"));
    expect(screen.getByTestId("schedule-focus")).toHaveAttribute("data-season", "previous");
    expect(screen.queryByText("2026-11-11")).toBeNull();
  });

  it("consumes the home-calendar focus once when the tab becomes visible", async () => {
    rememberSeason(live);
    state.consumeScheduleFocusIntent.mockReturnValue({ date: "2026-04-18", id: 9 });

    render(<SchedulePage />);
    act(() => state.show());

    expect(await screen.findByTestId("schedule-focus")).toHaveTextContent("2026-04-18");
    expect(state.consumeScheduleFocusIntent).toHaveBeenCalledTimes(1);
  });

  it("mounts the scroller only after first show and refreshes on subsequent shows", () => {
    rememberSeason(live);
    state.consumeScheduleFocusIntent.mockReturnValue(null);
    render(<SchedulePage />);
    expect(state.scrollerRender).not.toHaveBeenCalled();
    act(() => state.show());
    expect(state.scrollerRender.mock.calls).toEqual([[1]]);
    act(() => state.show());
    expect(state.scrollerRender.mock.calls).toEqual([[1], [2]]);
  });
});
