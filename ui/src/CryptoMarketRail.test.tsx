import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { CryptoMarketRail } from "./PlatformApp";

let listeners: Record<string, (event: MessageEvent<string>) => void>;
const product = { productId: 1, symbol: "BTCUSD", contractType: "perpetual_futures", markPrice: "100", bestBid: "99", bestAsk: "101", quoteFresh: true, observedAt: "2026-12-01T12:00:00Z" };
beforeEach(() => {
  listeners = {};
  vi.stubGlobal("EventSource", class {
    addEventListener(name: string, receive: (event: MessageEvent<string>) => void) { listeners[name] = receive; }
    close() {}
  });
  vi.stubGlobal("fetch", vi.fn(async (path: string) => Response.json(
    path.endsWith("/products") ? { products: [product] } : { groups: [{ id: "group-1", name: "Watchlist 1", position: 0, items: [{ id: "item-1", productId: 1, symbol: "BTCUSD", position: 0 }] }] },
  )));
});
afterEach(() => vi.unstubAllGlobals());

function emit(value: object) {
  act(() => listeners.market(new MessageEvent("market", { data: JSON.stringify(value) })));
}

it("renders live last trade separately from mark and protects it from recovery snapshots", async () => {
  const onTrade = vi.fn();
  render(<CryptoMarketRail csrf="fake-csrf" onTrade={onTrade} open onClose={() => {}} />);
  expect((await screen.findAllByText("BTCUSD")).length).toBeGreaterThanOrEqual(2);
  expect(screen.getByRole("status")).toHaveTextContent("Disconnected");
  expect(screen.getByText("Last trade")).toBeInTheDocument();
  expect(screen.getByText("Mark 100")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Expand BTCUSD" })).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByText("Bid")).not.toBeInTheDocument();
  act(() => screen.getByRole("button", { name: "Expand BTCUSD" }).click());
  expect(screen.getByRole("button", { name: "Collapse BTCUSD" })).toHaveAttribute("aria-expanded", "true");
  expect(screen.getByText("Bid")).toBeInTheDocument();
  screen.getByRole("button", { name: "Buy BTCUSD" }).click();
  expect(onTrade).toHaveBeenCalledWith(expect.objectContaining({ productId: 1 }), "buy");
  emit({ quotes: [{ productId: 1, lastPrice: "103.123456789012345678", lastTradeAt: new Date().toISOString() }] });
  expect(screen.getByRole("status")).toHaveTextContent("Live");
  expect(screen.getAllByText("103.123456789012345678")).toHaveLength(2);
  expect(screen.getByText("Mark 100")).toBeInTheDocument();
  expect(screen.queryByText(/\d+s ago/)).not.toBeInTheDocument();
  emit({ products: [product] });
  expect(screen.getAllByText("103.123456789012345678")).toHaveLength(2);
  act(() => listeners.error(new MessageEvent("error")));
  expect(screen.getByRole("status")).toHaveTextContent("Disconnected");
  expect(screen.getByText(/Stale/)).toBeInTheDocument();
});

it("offers a desktop control to collapse the market rail", async () => {
  const onCollapseDesktop = vi.fn();
  render(
    <CryptoMarketRail
      csrf="fake-csrf"
      onCollapseDesktop={onCollapseDesktop}
      onClose={() => {}}
      onTrade={vi.fn()}
      open
    />,
  );

  act(() => screen.getByRole("button", { name: "Collapse market rail" }).click());
  expect(onCollapseDesktop).toHaveBeenCalledOnce();
});
