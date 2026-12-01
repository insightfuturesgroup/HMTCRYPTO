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
    path.endsWith("/products") ? { products: [product] } : { groups: [] },
  )));
});
afterEach(() => vi.unstubAllGlobals());

function emit(value: object) {
  act(() => listeners.market(new MessageEvent("market", { data: JSON.stringify(value) })));
}

it("renders live last trade separately from mark and protects it from recovery snapshots", async () => {
  render(<CryptoMarketRail csrf="fake-csrf" open onClose={() => {}} />);
  await screen.findByText("BTCUSD");
  expect(screen.getByRole("status")).toHaveTextContent("Disconnected");
  expect(screen.getByText("Last trade")).toBeInTheDocument();
  expect(screen.getByText("Mark 100")).toBeInTheDocument();
  emit({ quotes: [{ productId: 1, lastPrice: "103.123456789012345678", lastTradeAt: new Date().toISOString() }] });
  expect(screen.getByRole("status")).toHaveTextContent("Live");
  expect(screen.getByText("103.123456789012345678")).toBeInTheDocument();
  expect(screen.getByText("Mark 100")).toBeInTheDocument();
  expect(screen.queryByText(/\d+s ago/)).not.toBeInTheDocument();
  emit({ products: [product] });
  expect(screen.getByText("103.123456789012345678")).toBeInTheDocument();
  act(() => listeners.error(new MessageEvent("error")));
  expect(screen.getByRole("status")).toHaveTextContent("Disconnected");
  expect(screen.getByText(/Stale/)).toBeInTheDocument();
});
