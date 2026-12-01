export interface PriceFields {
  lastPrice?: string | null;
  lastTradeAt?: string | null;
  markPrice?: string | null;
  markObservedAt?: string | null;
  bestBid?: string | null;
  bestAsk?: string | null;
  bookObservedAt?: string | null;
}
function preserve(current: string | null | undefined, incoming: string | null | undefined): boolean {
  return !!current && (!incoming || !Number.isFinite(Date.parse(incoming)) || Date.parse(incoming) < Date.parse(current));
}
export function mergePriceFields<T extends PriceFields>(current: T, patch: Partial<T>): T {
  const merged = { ...current, ...patch };
  if (preserve(current.lastTradeAt, patch.lastTradeAt)) {
    merged.lastPrice = current.lastPrice;
    merged.lastTradeAt = current.lastTradeAt;
  }
  if (preserve(current.markObservedAt, patch.markObservedAt)) {
    merged.markPrice = current.markPrice;
    merged.markObservedAt = current.markObservedAt;
  }
  if (preserve(current.bookObservedAt, patch.bookObservedAt)) {
    merged.bestBid = current.bestBid;
    merged.bestAsk = current.bestAsk;
    merged.bookObservedAt = current.bookObservedAt;
  }
  return merged;
}
