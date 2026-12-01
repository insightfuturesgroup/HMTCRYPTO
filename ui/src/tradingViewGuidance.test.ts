import { describe, expect, it } from "vitest";

import {
  tradingViewAlertInstruction,
  tradingViewKeySafety,
  tradingViewPineInstruction,
} from "./tradingViewGuidance";

describe("TradingView setup guidance", () => {
  it("requires an exact alert message and key rotation after disclosure", () => {
    expect(tradingViewPineInstruction).toContain("provide the copied JSON");
    expect(tradingViewAlertInstruction).toContain("{{strategy.order.alert_message}}");
    expect(tradingViewAlertInstruction).toContain("with no prefix or suffix");
    expect(tradingViewKeySafety).toContain("rotate it before testing");
  });
});
