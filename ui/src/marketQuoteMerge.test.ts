import { expect, it } from "vitest";
import { mergePriceFields } from "./marketQuoteMerge";
const current = { productId: 1, lastPrice: "100.125", lastTradeAt: "2026-12-01T12:00:03Z", markPrice: "100.01", markObservedAt: "2026-12-01T12:00:02Z", bestBid: "100", bestAsk: "101", bookObservedAt: "2026-12-01T12:00:03Z" };
it("does not let the recovery snapshot erase live prices", () => {
  expect(mergePriceFields(current, { markPrice: "99", bestBid: "98", bestAsk: "100" })).toEqual(current);
});
it("updates books without refreshing trade or mark age", () => {
  const merged = mergePriceFields(current, { bestBid: "101", bestAsk: "102", bookObservedAt: "2026-12-01T12:00:04Z" });
  expect(merged.bestBid).toBe("101");
  expect(merged.lastPrice).toBe(current.lastPrice);
  expect(merged.lastTradeAt).toBe(current.lastTradeAt);
  expect(merged.markObservedAt).toBe(current.markObservedAt);
});
it("rejects out-of-order trades and preserves exact price strings", () => {
  expect(mergePriceFields(current, { lastPrice: "99", lastTradeAt: "2026-12-01T12:00:01Z" }).lastPrice).toBe("100.125");
  expect(mergePriceFields(current, { lastPrice: "0.000000000000000123", lastTradeAt: "2026-12-01T12:00:04Z" }).lastPrice).toBe("0.000000000000000123");
});
