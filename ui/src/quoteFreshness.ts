export function quoteIsFresh(observedAt: string | null, declaredFresh: boolean, connected: boolean, now: number): boolean {
  if (!connected || !declaredFresh || !observedAt) return false;
  const age = now - Date.parse(observedAt);
  return Number.isFinite(age) && age >= 0 && age <= 30_000;
}
export function quoteAge(observedAt: string | null, now: number): string {
  const age = observedAt ? now - Date.parse(observedAt) : NaN;
  return Number.isFinite(age) && age >= 0 ? `${Math.floor(age / 1000)}s ago` : "Age unavailable";
}
