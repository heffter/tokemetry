// Calls whose usage the gateway could not observe (aiproviderproxy reports
// them as zero tokens with extra.gateway.usage_uncertain). They price to $0, so
// today's cost understates spend by an unknown amount; this says so.

/** The notice for the Today tile, or null when every call's usage is known. */
export function unknownUsageNote(count: number | undefined): string | null {
  if (count === undefined || count <= 0) return null;
  const calls = count === 1 ? '1 call' : `${count} calls`;
  return `understated: ${calls} with unknown usage`;
}

/** Append the notice to an existing sublabel, if there is one. */
export function withUnknownUsage(
  sub: string,
  count: number | undefined
): string {
  const note = unknownUsageNote(count);
  return note === null ? sub : `${sub} · ${note}`;
}
