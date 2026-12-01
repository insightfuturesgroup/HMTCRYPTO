import { expect, it } from "vitest";
import { quoteAge, quoteIsFresh } from "./quoteFreshness";
const now = Date.parse("2026-12-01T12:00:00Z");
it("ages out quotes even if the last event said fresh", () => {
  const observed = "2026-12-01T12:00:00Z";
  expect(quoteIsFresh(observed, true, true, now)).toBe(true);
  expect(quoteIsFresh(observed, true, true, now + 30001)).toBe(false);
  expect(quoteAge(observed, now + 5000)).toBe("5s ago");
});
it("fails closed on disconnect, missing timestamps, future timestamps and invalid dates", () => {
  expect(quoteIsFresh("2026-12-01T12:00:00Z", true, false, now)).toBe(false);
  for (const stamp of [null, "bad", "2026-12-01T12:01:00Z"]) expect(quoteIsFresh(stamp, true, true, now)).toBe(false);
  expect(quoteAge(null, now)).toBe("Age unavailable");
});
