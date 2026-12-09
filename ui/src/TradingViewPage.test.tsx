import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { TradingViewPage } from "./PlatformApp";
import { queryClient } from "./queryClient";

const user = { id: "user-test", email: "owner@example.test", fullName: "Owner", role: "admin" as const, passwordChangeRequired: false };
const accounts = [{ id: "account-test", profileName: "Test Delta", environment: "prod", mode: "LIVE", permission: "manage", identityVerified: false, credentialConfigured: false, credentialState: "unconfigured", reconciliationState: "unknown", entriesEnabled: false, exitsEnabled: false }];
let requests: { path: string; init?: RequestInit }[];
let expired: boolean;
beforeEach(() => {
  queryClient.clear();
  requests = [];
  expired = false;
  vi.stubGlobal("EventSource", class { addEventListener() {} close() {} });
  vi.stubGlobal("fetch", vi.fn(async (path: string, init?: RequestInit) => {
    requests.push({ path, init });
    if (path.endsWith("/webhook-key")) return new Response(JSON.stringify(expired ? { detail: "fresh_session_required" } : { webhookKey: "fake-test-key" }), { status: expired ? 403 : 200 });
    if (init?.method === "PATCH") return Response.json({ id: "config-test" });
    if (path === "/api/v1/accounts") return Response.json({ accounts });
    if (path === "/api/v1/market/products") return Response.json({ products: [] });
    if (path === "/api/v1/tradingview/configurations") return Response.json({ configurations: [{ id: "config-test", name: "Test webhook", enabled: true, accountIds: ["account-test"], webhookConfigured: true, webhookFingerprint: "fake-fingerprint" }] });
    if (path.includes("/strategies/signals")) return Response.json({ signals: [] });
    if (path.includes("/strategies?")) return Response.json({ strategies: [] });
    return Response.json({});
  }));
});
afterEach(() => { vi.unstubAllGlobals(); queryClient.clear(); });
it("edits existing account mappings without rotating the webhook key", async () => {
  const actor = userEvent.setup();
  render(<TradingViewPage user={user} csrf="fake-csrf" />);
  await actor.click(await screen.findByTitle("Edit webhook accounts"));
  const name = screen.getByLabelText("Name");
  await actor.clear(name);
  await actor.type(name, "Updated webhook");
  await actor.click(screen.getByRole("button", { name: "Update webhook" }));
  await screen.findByText(/existing key is unchanged/);
  const patch = requests.find((r) => r.init?.method === "PATCH");
  expect(patch?.path).toBe("/api/v1/tradingview/configurations/config-test");
  expect(JSON.parse(String(patch?.init?.body))).toEqual({ name: "Updated webhook", account_ids: ["account-test"] });
  expect(requests.some((r) => r.path.endsWith("/webhook-key"))).toBe(false);
});
it("explains expired rotation without claiming that a new key was created", async () => {
  expired = true;
  const actor = userEvent.setup();
  render(<TradingViewPage user={user} csrf="fake-csrf" />);
  await actor.click(await screen.findByTitle("Rotate webhook key"));
  expect(await screen.findByRole("status")).toHaveTextContent("Key rotation did not happen");
  expect(screen.queryByText("Copy this JSON now")).not.toBeInTheDocument();
});
it("offers account creation and verification on the webhook page", async () => {
  const actor = userEvent.setup();
  render(<TradingViewPage user={user} csrf="fake-csrf" />);
  expect(await screen.findByText(/Standard perpetual tickers route automatically/)).toBeInTheDocument();
  await actor.click(screen.getByRole("button", { name: "Add or manage Delta accounts" }));
  expect(await screen.findByRole("button", { name: "Add Live account" })).toBeInTheDocument();
  expect(screen.queryByText("TradingView signal log")).not.toBeInTheDocument();
});
it("loads signal history from Reports instead of the webhook settings page", async () => {
  render(<TradingViewPage user={user} csrf="fake-csrf" />);
  await screen.findByTitle("Edit webhook accounts");
  expect(requests.some((request) => request.path.includes("/strategies/signals"))).toBe(false);
  expect(screen.queryByText("TradingView signal log")).not.toBeInTheDocument();
});
