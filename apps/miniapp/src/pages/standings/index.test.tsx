// @vitest-environment jsdom
import React from "react";
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { rememberSeason } from "../../publicSeason";
import StandingsPage from "./index";

const state = vi.hoisted(() => ({ show: () => {}, standings: vi.fn() }));
vi.mock("@tarojs/taro", () => ({
  useDidShow(callback: () => void) { state.show = callback; },
}));
vi.mock("@tarojs/components", () => ({
  View: "div", Text: "span",
  ScrollView: ({ children }: React.PropsWithChildren) => <div>{children}</div>,
}));
vi.mock("../../api", () => ({ api: { getStandings: state.standings } }));
vi.mock("../../sharing", () => ({ usePublicPageShare: vi.fn() }));
vi.mock("../../tabbar", () => ({ syncTabBar: vi.fn() }));

afterEach(() => {
  cleanup();
  rememberSeason(undefined);
});

it("clears standings on a season change and ignores a delayed refresh from the old season", async () => {
  const current = { id: "new", name: "新生杯", year: 2026, status: "PUBLISHED" };
  const previous = { ...current, id: "old", name: "北大杯", status: "ARCHIVED" };
  const result = (id: string, name: string) => ({
    season_id: id, divisions: [{ id, name, gender: "MEN", groups: [] }],
  });
  let finish!: (value: object) => void;
  const late = new Promise((resolve) => { finish = resolve; });
  state.standings.mockResolvedValueOnce(result("new", "男篮"))
    .mockReturnValueOnce(late).mockResolvedValueOnce(result("old", "男甲"));
  rememberSeason(current);
  render(<StandingsPage />);
  act(() => state.show());
  await screen.findByText("男篮");
  act(() => state.show());
  rememberSeason(previous, previous.id);
  act(() => state.show());
  expect(screen.queryByText("男篮")).toBeNull();
  expect(state.standings).toHaveBeenLastCalledWith("old");
  await screen.findByText("男甲");
  await act(async () => finish(result("new", "男篮")));
  expect(screen.queryByText("男篮")).toBeNull();
  expect(screen.getByText("男甲")).toBeTruthy();
});
