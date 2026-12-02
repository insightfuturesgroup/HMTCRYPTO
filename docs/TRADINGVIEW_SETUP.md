# TradingView account and webhook setup

On Trading → TradingView Integration, expand **Add or manage Delta accounts** to create an account, configure credentials privately and verify its connection. Create a webhook and select accounts, or use **Edit webhook accounts** to update its name and mapping without rotating its secret.

Rotation requires a login within the last 15 minutes. If rejected for session freshness, the existing key remains in use. Sign out and sign in before retrying. Never share keys or credential screenshots.

The example `examples/tradingview/BTC_Strategy_G_v2_HMT.pine` emits buy/sell/exit_long/exit_short actions. Enter the key in the private strategy input. Standard `BASEUSDT.P`, `BASEUSDC.P`, and `BASEUSD.P` perpetual tickers route automatically to the unique live Delta linear USD perpetual. Explicit Crypto Contract Settings overrides remain available for exceptional tickers. Dated futures and ambiguous matches are rejected rather than guessed. The contract multiplier is independent of backtest quantity.

Create one **Order fills only** alert per chart symbol with Message exactly `{{strategy.order.alert_message}}` and webhook URL `https://crypto.helpmetrade.club/api/v1/webhooks/tradingview`. The same Pine strategy and webhook key can be reused across those alerts. Recreate alerts after script/input changes. Historical backtest trades do not trigger new live alerts. A daily strategy can go a long time without a new fill.

Pine `timenow` is milliseconds; the API accepts integer Unix **seconds** or ISO timestamps. The example uses `int(timenow / 1000)`. Request-model validation alone does not check timestamp units; the webhook route does, and requires freshness within 60 seconds. Compile the example in TradingView; local validation is not a Pine compiler.

## No signals

- Check TradingView's alert log for a new trigger and webhook delivery status. Share only the time and status, not its body.
- Confirm rotation succeeded and the alert uses the current key.
- Select the intended account and refresh its signal log. A failed read is not an empty log.
- The backend production-write guard runs before recording webhooks. Invalid timestamps, invalid keys, missing mappings and failed qualification can also prevent a signal row. An empty log does not prove no HTTP request arrived.
- Diagnose rejection without opening gates or submitting a fabricated live order.

Account permissions, session freshness, qualification and trading gates remain enforced.

## TradingView-only activation

`HMT_TRADINGVIEW_ONLY=true` on the API blocks manual previews, admission, new GTTs and order modifications. Cancellation remains subject to the existing authentication, account permissions and write gates. The setting defaults to false for compatibility; it must be explicitly enabled and verified for this rollout before opening gates. Existing queued manual intents/GTTs must be reviewed and removed through supported controls before opening dispatch; this setting does not retroactively cancel them. Qualification remains mandatory and no evidence is fabricated.

## Market stream recovery

Redis subscriptions no longer use the two-second command read timeout. Ordinary commands keep their bounded timeout. On a subscription failure, the SSE response signals reconnecting and closes with a five-second browser retry interval rather than remaining permanently in database polling mode. The existing 30-second browser recovery refresh remains. The market rail shows connection state and quote age, and ages quotes stale after 30 seconds or immediately on disconnect.

Production latency must still be measured after deployment; passing local tests does not establish the two-second p95 target. The live read-only check found no qualified account record. A 15-second quote probe failed with TimeoutError, so no latency claim can be made from that probe.
