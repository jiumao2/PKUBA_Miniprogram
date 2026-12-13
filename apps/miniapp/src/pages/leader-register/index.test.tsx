// @vitest-environment jsdom
import React from "react";
import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ApiError } from "@pkuba/api-client";
import LeaderRegisterPage from "./index";

const mocks = vi.hoisted(() => ({
  show: () => {}, token: "session", modal: vi.fn(),
  api: {
    getCurrentSeason: vi.fn(), getMiniAppMe: vi.fn(),
    getClaimableTeams: vi.fn(), claimLeaderTeam: vi.fn(),
  },
}));
vi.mock("../../api", () => ({ api: mocks.api }));
vi.mock("../../auth", () => ({ getMiniAppSession: () => mocks.token }));
vi.mock("@tarojs/taro", () => ({
  default: { showModal: mocks.modal },
  useDidShow: (callback: () => void) => { mocks.show = callback; },
}));
vi.mock("@tarojs/components", () => ({
  Text: "span", View: "div", Button: "button",
  Picker: ({ children, onChange, range, disabled }: any) => (
    <div>{children}{range.map((label: string, i: number) => (
      <button key={label} disabled={disabled} onClick={() => onChange({ detail: { value: i } })}>
        选择{label}
      </button>
    ))}</div>
  ),
}));

const teams = [
  { id: "a", version: 7, name: "甲队", division_id: "m", division_name: "男篮", group_name: "A" },
  { id: "b", version: 3, name: "乙队", division_id: "w", division_name: "女篮", group_name: "B" },
];
beforeEach(async () => {
  vi.resetAllMocks();
  mocks.token = "session";
  mocks.api.getCurrentSeason.mockResolvedValue({ id: "season", name: "2026 新生杯" });
  mocks.api.getMiniAppMe.mockResolvedValue({ leader_binding: null });
  mocks.api.getClaimableTeams.mockResolvedValue(teams);
  mocks.api.claimLeaderTeam.mockResolvedValue({ leader_binding: { team_name: "甲队", division_name: "男篮" } });
  render(<LeaderRegisterPage />);
  await act(async () => mocks.show());
  await screen.findByText("选择球队");
});
afterEach(cleanup);
const claim = () => screen.getByRole("button", { name: "认领球队" });
const pick = () => fireEvent.click(screen.getByText("选择A · 甲队"));

it("requires a deliberate choice and clears it on division change", () => {
  expect(screen.getByText("请选择球队")).toBeVisible();
  expect(claim()).toBeDisabled();
  pick();
  expect(claim()).toBeEnabled();
  fireEvent.click(screen.getByText("选择女篮"));
  expect(claim()).toBeDisabled();
  expect(screen.getByText("请选择球队")).toBeVisible();
});
it("shows the exact binding and submits only once after final confirmation", async () => {
  mocks.modal.mockResolvedValueOnce({ confirm: false }).mockResolvedValueOnce({ confirm: true });
  pick();
  await act(async () => fireEvent.click(claim()));
  const modal = mocks.modal.mock.calls[0][0];
  expect(modal.content).toMatch(/2026 新生杯 · 男篮[\s\S]*甲队[\s\S]*无法自行换队/);
  expect(mocks.api.claimLeaderTeam).not.toHaveBeenCalled();
  const button = claim();
  fireEvent.click(button);
  fireEvent.click(button);
  await screen.findByText("领队身份已生效");
  expect(mocks.modal).toHaveBeenCalledTimes(2);
  expect(mocks.api.claimLeaderTeam).toHaveBeenCalledExactlyOnceWith({
    season_id: "season", team_id: "a", expected_team_version: 7,
  }, "session");
});
it("reloads instead of confirming a selection made under another session", async () => {
  pick();
  mocks.token = "another";
  await act(async () => fireEvent.click(claim()));
  expect(mocks.modal).not.toHaveBeenCalled();
  expect(claim()).toBeDisabled();
});
it("ignores confirmation after the session changes", async () => {
  mocks.modal.mockImplementation(async () => { mocks.token = "another"; return { confirm: true }; });
  pick();
  await act(async () => fireEvent.click(claim()));
  expect(mocks.api.claimLeaderTeam).not.toHaveBeenCalled();
});
it("refreshes after a concurrent claim without selecting a replacement", async () => {
  mocks.modal.mockResolvedValue({ confirm: true });
  mocks.api.claimLeaderTeam.mockRejectedValue(new ApiError("球队已被认领", 409));
  mocks.api.getClaimableTeams.mockResolvedValue([teams[1]]);
  pick();
  fireEvent.click(claim());
  await waitFor(() => expect(mocks.api.getClaimableTeams).toHaveBeenCalledTimes(2));
  expect(await screen.findByText("球队已被认领")).toBeVisible();
  expect(screen.queryByText("选择A · 甲队")).toBeNull();
  expect(claim()).toBeDisabled();
});
