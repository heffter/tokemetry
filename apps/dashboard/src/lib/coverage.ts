// Priced-coverage math: what fraction of token volume has a known cost.
//
// The default price table can lack the models a user actually runs, so a
// dollar total derived from it is a partial figure. This computes the
// coverage so the UI can gate or annotate cost instead of presenting a lie.

export interface Coverage {
  pricedTokens: number;
  totalTokens: number;
  /** priced / total in [0, 1]; 1 when there is no usage. */
  ratio: number;
  /** Models with priceable usage but no cost — adding a price would fix these. */
  unpricedKeys: string[];
}

interface CostBucket {
  key: string;
  total_tokens: number;
  cost_usd: string | null;
  /** Subscription-billed usage is priced here instead of in cost_usd (D-007). */
  subscription_value_usd?: string | null;
  // Optional component fields; when absent a bucket is assumed priceable.
  input_tokens?: number;
  output_tokens?: number;
  cache_read_tokens?: number;
  cache_write_short_tokens?: number;
  cache_write_long_tokens?: number;
}

/** True when a bucket has per-event token components a price could apply to.
 *
 * Bootstrap/historical aggregates carry only a total (no component breakdown),
 * so no price can ever resolve their cost — flagging them as "add a price" is
 * a dead end. Buckets without component fields are treated as priceable.
 */
function isPriceable(bucket: CostBucket): boolean {
  if (bucket.input_tokens === undefined) return true;
  return (
    (bucket.input_tokens ?? 0) +
      (bucket.output_tokens ?? 0) +
      (bucket.cache_read_tokens ?? 0) +
      (bucket.cache_write_short_tokens ?? 0) +
      (bucket.cache_write_long_tokens ?? 0) >
    0
  );
}

/** Compute priced coverage across a set of usage buckets. */
export function pricedCoverage(buckets: CostBucket[]): Coverage {
  let priced = 0;
  let total = 0;
  const unpriced: string[] = [];
  for (const bucket of buckets) {
    total += bucket.total_tokens;
    // Subscription usage has no cash cost but is priced: its value is known.
    if (
      bucket.cost_usd !== null ||
      (bucket.subscription_value_usd ?? null) !== null
    ) {
      priced += bucket.total_tokens;
    } else if (isPriceable(bucket)) {
      unpriced.push(bucket.key);
    }
  }
  return {
    pricedTokens: priced,
    totalTokens: total,
    ratio: total === 0 ? 1 : priced / total,
    unpricedKeys: unpriced,
  };
}

interface CacheBucket {
  key: string;
  cache_read_tokens: number;
}

interface PriceRate {
  model: string;
  input_per_mtok: string;
  cache_read_per_mtok: string;
}

/** Estimated USD saved by cache reads vs paying the input price for them.
 *
 * Per priced model: cache_read_tokens x (input_rate - cache_read_rate). Prices
 * must be ordered by effective_date ascending (as the API returns them) so the
 * latest rate per model wins. Unpriced models contribute nothing.
 */
export function cacheSavingsUsd(
  buckets: CacheBucket[],
  prices: PriceRate[]
): number {
  const rate = new Map<string, { input: number; cacheRead: number }>();
  for (const price of prices) {
    rate.set(price.model, {
      input: Number(price.input_per_mtok),
      cacheRead: Number(price.cache_read_per_mtok),
    });
  }
  let saved = 0;
  for (const bucket of buckets) {
    const r = rate.get(bucket.key);
    if (!r) continue;
    saved += (bucket.cache_read_tokens * (r.input - r.cacheRead)) / 1_000_000;
  }
  return saved;
}

/** Coverage below this ratio means a cost total should not be presented bare. */
export const COVERAGE_THRESHOLD = 0.9;

/** True when a cost figure is trustworthy enough to present as-is. */
export function costIsTrustworthy(coverage: Coverage): boolean {
  return coverage.ratio >= COVERAGE_THRESHOLD;
}
