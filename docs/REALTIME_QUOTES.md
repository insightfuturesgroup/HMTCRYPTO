# Realtime display feed — 2026-12-01

The prior production worker subscribed only to Delta's five-second ticker. An
open browser SSE connection therefore did not imply frequent source updates.
The featured price was Mark, not last-traded price.

Live futures/perpetuals now also subscribe to `ob_l1`, `trades` and `mark_price`
on the existing public WebSocket connections. Strict catalogue binding and
subscription acknowledgements remain required. A display-only projection
coalesces each price family independently over 100ms and publishes via the
existing Redis/SSE path. Decimal strings remain exact. Older trade/book events
cannot rewind prices, and slow ticker or HTTP recovery snapshots cannot replace
newer dedicated-channel prices. Trade, book and mark timestamps are separate.

The UI labels Last trade and Mark separately. Last trade waits for an actual
trade after page load; it is never manufactured from a mark or bid. Its age is
the exchange trade timestamp, and disconnection makes the display stale.
An inactive market may legitimately have an unchanged last trade. Delta's Mark
channel itself updates every two seconds; an unchanged Mark is not a UI delay.
See [Delta WebSocket documentation](https://docs.delta.exchange/).

Only the original ticker continues to feed durable database checkpoints.
Order admission, qualification, gates, credentials, schemas and migrations are
unchanged. This work does not authorize trading activation.

## Evidence and deployment checks

A credential-free 15-second BTC/ETH public probe on 2026-12-01 received all four
subscription acknowledgements and counted 5 ticker, 292 bid/ask, 51 trade and
16 mark messages. A second field-name check confirmed existing strict parsers'
wire field sets. These are samples, not throughput or latency guarantees.

Focused tests cover independent coalescing, exact decimal transport, out-of-order
frames, slow snapshot protection, four-channel acknowledgement, Redis publication
without fast-path database writes, and rendered UI stale/recovery behavior.

After immutable deployment, verify exact SHA/digests, all six services, API/HTTPS
health and unchanged closed gates. Sample public Redis updates for BTC/ETH and
count trade/book/mark patches; measure receipt-to-publication separately from
exchange cadence. Confirm browser prices update without reload. Do not claim
browser latency from a Redis-only measurement. Roll back using the existing
reviewed deployment procedure if health or subscription checks fail.
