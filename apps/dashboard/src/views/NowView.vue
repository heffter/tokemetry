<script setup lang="ts">
// Front page: live limit gauges, burn rate, prediction, today by model, and a
// live activity feed over the WebSocket stream.
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import GaugeCard from '@/components/GaugeCard.vue';
import StatTile from '@/components/StatTile.vue';
import LabeledValue from '@/components/LabeledValue.vue';
import EChart from '@/components/EChart.vue';
import ChartTable from '@/components/ChartTable.vue';
import AsyncState from '@/components/AsyncState.vue';
import { useClient, useToken } from '@/composables/useApi';
import { useAsync } from '@/composables/useAsync';
import {
  stackedTokenBarOption,
  tokenTableRows,
  TOKEN_TABLE_HEADERS_V2,
} from '@/lib/charts';
import {
  cacheReadShare,
  formatCost,
  formatDateTime,
  formatDuration,
  formatPct,
  formatTokens,
  modelLabel,
  timeUntil,
  utilizationStatus,
} from '@/lib/format';

// A limit snapshot older than this is treated as stale (collector not polling).
const STALE_SECONDS = 600;
// A limit that runs out within a day is urgent; later is a warning.
const URGENT_MS = 24 * 3600 * 1000;
const STATUS_WORD: Record<string, string> = {
  good: 'OK',
  warning: 'Warning',
  critical: 'Critical',
};
import { costIsTrustworthy, pricedCoverage } from '@/lib/coverage';
import { resolveMoneyState, resolveValueState } from '@/lib/valueState';
import { loadSelection, saveSelection } from '@/composables/useSettings';
import { throttle } from '@/lib/throttle';
import type { CostResponse, Limit, StreamMessage } from '@/api/types';
import type { SummaryNow } from '@/api/types';
import type { LiveOverviewResponse, ProviderLimitLive } from '@/api/client';
import type { ProviderV2 } from '@/api/types-v2';
import {
  feedText,
  limitLabel,
  summarizeLiveOverview,
} from '@/lib/liveOverview';
import { providerNamesFrom } from '@/lib/providers';
import { limitNamesFrom, windowLabelsFrom } from '@/lib/windows';
import { unknownUsageNote, withUnknownUsage } from '@/lib/unknownUsage';

interface FeedRow {
  id: number;
  text: string;
}

const { loading, error, run, retry } = useAsync();
const summary = ref<SummaryNow | null>(null);
const cost = ref<CostResponse | null>(null);
const liveOverview = ref<LiveOverviewResponse | null>(null);
const liveSummary = computed(() =>
  liveOverview.value ? summarizeLiveOverview(liveOverview.value) : null
);
const histories = ref<Record<string, number[]>>({});
const providers = ref<ProviderV2[]>([]);
const providerName = computed(() => providerNamesFrom(providers.value));
const limitName = computed(() => limitNamesFrom(providers.value));
const feed = ref<FeedRow[]>([]);

const providerLiveLimits = computed<ProviderLimitLive[]>(() => {
  const limits = liveOverview.value?.provider_limits ?? [];
  const grouped = new Map<string, ProviderLimitLive>();
  for (const limit of limits) {
    const key = `${limit.provider}-${limit.window_kind}`;
    const existing = grouped.get(key);
    if (!existing || limit.utilization_pct > existing.utilization_pct) {
      grouped.set(key, limit);
    }
  }
  return [...grouped.values()].sort((a, b) =>
    `${a.provider}-${a.window_kind}`.localeCompare(
      `${b.provider}-${b.window_kind}`
    )
  );
});

// Limit percentages describe the same provider quota, so repeated reports are
// not additive. Collapse them to one cautious provider/window reading: the
// highest current utilization is the actionable shared-quota state.
const providerLimits = computed<Limit[]>(() => {
  if (!summary.value) return [];
  const grouped = new Map<string, Limit>();
  for (const limit of summary.value.limits) {
    const key = `${limit.provider}-${limit.window_kind}`;
    const existing = grouped.get(key);
    if (
      !existing ||
      limit.utilization_pct > existing.utilization_pct ||
      (limit.utilization_pct === existing.utilization_pct &&
        limit.ts > existing.ts)
    ) {
      grouped.set(key, limit);
    }
  }
  return [...grouped.values()].sort((a, b) =>
    `${a.provider}-${a.window_kind}`.localeCompare(
      `${b.provider}-${b.window_kind}`
    )
  );
});

// The single most-at-risk window, promoted to a headline banner. Stale limit
// data is called out as stale rather than asserted as current risk.
const atRisk = computed(() => {
  const s = summary.value;
  if (!s || providerLimits.value.length === 0) return null;
  const top = [...providerLimits.value].sort(
    (a, b) => b.utilization_pct - a.utilization_pct
  )[0];
  const topIsStale = top.age_seconds >= STALE_SECONDS;
  const p = s.prediction;
  // A window that is as good as used up now matters more than a forecast.
  const usedUp =
    !topIsStale && utilizationStatus(top.utilization_pct) === 'critical';
  if (p && p.predicted_exhaustion_at && !usedUp) {
    const soon =
      new Date(p.predicted_exhaustion_at).getTime() - Date.now() < URGENT_MS;
    const level = soon ? 'critical' : 'warning';
    return {
      level,
      label: STATUS_WORD[level],
      text: `${limitName.value(p.provider, p.window_kind)} runs out ${timeUntil(p.predicted_exhaustion_at)} at this pace — ${p.utilization_pct.toFixed(0)}%, climbing ${(p.slope_pct_per_min * 60).toFixed(1)}%/h`,
    };
  }
  if (topIsStale) {
    return {
      level: 'warning',
      label: 'Stale',
      text: `Limit data of ${providerName.value(top.provider)} is ${formatDuration(top.age_seconds)} old — live utilization is unknown.`,
    };
  }
  const level = utilizationStatus(top.utilization_pct);
  return {
    level,
    label: STATUS_WORD[level],
    text: `${limitName.value(top.provider, top.window_kind)} at ${formatPct(top.utilization_pct)} — resets ${timeUntil(top.resets_at)}`,
  };
});

function projectedFor(limit: Limit): number | null {
  const p = summary.value?.prediction;
  return p &&
    p.provider === limit.provider &&
    p.window_kind === limit.window_kind &&
    p.predicted_exhaustion_at
    ? 100
    : null;
}
const updatedAt = ref<number>(0);
const tick = ref<number>(Date.now());
let feedSeq = 0;
let socket: WebSocket | null = null;
let pollTimer: ReturnType<typeof setInterval> | null = null;
let tickTimer: ReturnType<typeof setInterval> | null = null;

const updatedAgo = computed(() => {
  if (updatedAt.value === 0) return '';
  const secs = Math.max(0, Math.round((tick.value - updatedAt.value) / 1000));
  return `updated ${secs}s ago`;
});

// Composition (normalized) so cache-read dominance does not crush the other
// components; the ChartTable below carries the absolute magnitudes. Cache-read
// is deselected by default (it dominates and is misleading in a composition);
// hiding it re-normalizes the rest to 100%.
const selection = ref(loadSelection('now-model', { 'cache read': false }));
function onLegend(sel: Record<string, boolean>): void {
  selection.value = sel;
  saveSelection('now-model', sel);
}
// Absolute magnitudes vs normalized composition. Default to absolute so the
// models are directly comparable (normalized scales every model to 100%, which
// hides that one model did far more work than another).
const modelMode = ref<'absolute' | 'percent'>('absolute');
const modelChart = computed(() => {
  const models = summary.value?.today.by_model ?? [];
  return stackedTokenBarOption(
    models.map((m) => modelLabel(m.key)),
    models,
    { normalized: modelMode.value === 'percent', selected: selection.value }
  );
});

const cacheShare = computed(() =>
  cacheReadShare(summary.value?.today.by_model ?? [])
);

// Cache-read share as a labeled value: no usage today is "unavailable" (not a
// fake 0.0%), while genuine usage with no cache reads is a real zero -- the two
// read differently (FR-DIM-010).
const cacheState = computed(() => {
  const models = summary.value?.today.by_model ?? [];
  const total = models.reduce((sum, m) => sum + m.total_tokens, 0);
  const pct = total === 0 ? null : cacheShare.value * 100;
  return resolveValueState(pct, { format: (n) => formatPct(n) });
});
const cacheSub = computed(() => {
  const models = summary.value?.today.by_model ?? [];
  const total = models.reduce((sum, m) => sum + m.total_tokens, 0);
  return total === 0
    ? 'no usage yet today'
    : "of today's tokens served from cache";
});

// Coverage of today's cost: never present a bare dollar figure derived from
// a price table that does not price every model in use.
const todayCoverage = computed(() =>
  pricedCoverage(summary.value?.today.by_model ?? [])
);

// Gateway calls with unknown usage price to $0, so say the cost is understated.
// When they are today's only calls, "no usage yet" would be false: show just
// the notice.
const todayCostSub = computed(() => {
  const unknown = liveOverview.value?.unknown_usage_calls_today;
  if (todayCoverage.value.totalTokens === 0) {
    return unknownUsageNote(unknown) ?? todayCostBaseSub.value;
  }
  return withUnknownUsage(todayCostBaseSub.value, unknown);
});

const todayCostBaseSub = computed(() => {
  const cov = todayCoverage.value;
  if (cov.totalTokens === 0) return 'no usage yet today';
  if (costIsTrustworthy(cov)) {
    // Subscription value and actual spend are separate figures (D-007).
    const today = summary.value?.today;
    const value = today?.subscription_value_usd ?? null;
    const spend = today?.cost_usd ?? null;
    if (value !== null) {
      const spendNote =
        spend !== null && Number(spend) > 0
          ? ` · ${formatCost(spend)} API spend`
          : '';
      return `${formatCost(value)} subscription value${spendNote}`;
    }
    return `${formatCost(spend)} API spend`;
  }
  return `cost partial — ${cov.unpricedKeys.length} model(s) unpriced`;
});

// Subscription value: the subscription-equivalent dollar value is the headline
// metric (dual-metric model -- kept distinct from actual API spend), with the
// value-multiple vs the plan price demoted to the sublabel.
const subscriptionValueState = computed(() =>
  resolveMoneyState(
    cost.value?.subscription_value_usd ?? cost.value?.total_cost_usd ?? null,
    {
      format: (n) => formatCost(String(n)),
    }
  )
);
const subscriptionValueSub = computed(() => {
  const c = cost.value;
  if (!c) return '';
  // Older servers have no subscription value; fall back to the cost multiple.
  const multiple = c.subscription_value_multiple ?? c.value_multiple;
  if (multiple !== null) {
    return c.subscription_monthly_usd === null
      ? `${multiple.toFixed(1)}x what was paid · last 30d`
      : `${multiple.toFixed(1)}x vs $${c.subscription_monthly_usd}/mo · last 30d`;
  }
  return 'equivalent, last 30 days';
});

async function load(): Promise<void> {
  await run(async () => {
    const client = useClient();
    if (providers.value.length === 0) {
      providers.value = await client.v2Providers().catch(() => []);
    }
    summary.value = await client.summaryNow();
    cost.value = await client.cost();
    // Provider-neutral live overview (Task 73); best-effort so an older server
    // without the v2 endpoint still renders the rest of the page.
    try {
      liveOverview.value = await client.liveOverview();
    } catch {
      liveOverview.value = null;
    }
    const hist: Record<string, number[]> = {};
    await Promise.all(
      summary.value.limits.map(async (l) => {
        const rows = await client.limitsHistory(l.provider, l.window_kind);
        hist[`${l.provider}-${l.window_kind}`] = rows.map(
          (r) => r.utilization_pct
        );
      })
    );
    histories.value = hist;
    updatedAt.value = Date.now();
  });
}

// Coalesce a burst of ingest events into at most one summary refetch per 10s,
// so the live stream never triggers a per-event refetch storm.
const throttledLoad = throttle(() => void load(), 10000);

function connectStream(): void {
  const { token } = useToken();
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  // The token goes in the first message: an address ends up in server logs.
  const live = new WebSocket(`${proto}://${location.host}/api/v1/stream`);
  live.onopen = () => live.send(JSON.stringify({ token: token.value }));
  socket = live;
  socket.onmessage = (event) => {
    const message = JSON.parse(event.data) as StreamMessage;
    if (message.type === 'ready') return;
    feed.value.unshift({
      id: feedSeq++,
      text: feedText(message),
    });
    feed.value = feed.value.slice(0, 12);
    throttledLoad();
  };
}

onMounted(() => {
  void load();
  connectStream();
  // Fallback poll so numbers do not silently freeze on an idle or dropped
  // socket, plus a 1s tick to keep the "updated Xs ago" indicator moving.
  pollTimer = setInterval(() => void load(), 30000);
  tickTimer = setInterval(() => (tick.value = Date.now()), 1000);
});

onBeforeUnmount(() => {
  socket?.close();
  if (pollTimer) clearInterval(pollTimer);
  if (tickTimer) clearInterval(tickTimer);
});
</script>

<template>
  <AsyncState :loading="loading && !summary" :error="error" @retry="retry">
    <template v-if="summary">
      <div v-if="atRisk" class="banner" :class="atRisk.level">
        <span class="badge" :class="`badge-${atRisk.level}`">{{
          atRisk.label
        }}</span>
        {{ atRisk.text }}
      </div>

      <section class="grid gauges">
        <GaugeCard
          v-for="limit in providerLimits"
          :key="`${limit.provider}-${limit.window_kind}`"
          :limit="limit"
          :history="histories[`${limit.provider}-${limit.window_kind}`] ?? []"
          :projected="projectedFor(limit)"
          :provider-name="providerName(limit.provider)"
          :window-labels="windowLabelsFrom(providers, limit.provider)"
        />
        <div v-if="providerLimits.length === 0" class="card muted">
          No limit data yet — the collector reports these once it polls.
        </div>
      </section>

      <section class="grid tiles">
        <StatTile
          label="Burn rate"
          :value="formatTokens(Math.round(summary.token_burn_rate_per_min))"
          sub="tokens per minute, last 60 minutes"
        />
        <StatTile
          label="Today"
          :value="formatTokens(summary.today.total_tokens)"
          :sub="todayCostSub"
        />
        <LabeledValue
          label="Subscription value"
          :state="subscriptionValueState"
          :sub="subscriptionValueSub"
        />
        <LabeledValue label="Cache reads" :state="cacheState" :sub="cacheSub" />
        <StatTile
          v-if="summary.prediction"
          label="Predicted limit"
          :value="timeUntil(summary.prediction.predicted_exhaustion_at)"
          :sub="
            limitName(
              summary.prediction.provider,
              summary.prediction.window_kind
            )
          "
        />
      </section>

      <section class="card">
        <div class="head">
          <h3>Today by model</h3>
          <div v-if="summary.today.by_model.length" class="toggle">
            <button
              :class="{ active: modelMode === 'absolute' }"
              @click="modelMode = 'absolute'"
            >
              Absolute
            </button>
            <button
              :class="{ active: modelMode === 'percent' }"
              @click="modelMode = 'percent'"
            >
              Composition %
            </button>
          </div>
        </div>
        <template v-if="summary.today.by_model.length">
          <EChart
            :option="modelChart"
            height="320px"
            @legend-select="onLegend"
          />
          <p class="muted small">
            {{
              modelMode === 'percent'
                ? 'Each bar is normalized to 100% — compare composition, not size.'
                : 'Absolute token counts — compare how much each model was used.'
            }}
          </p>
          <ChartTable
            caption="Today's tokens by model and token type"
            :columns="['Model', ...TOKEN_TABLE_HEADERS_V2]"
            :rows="
              tokenTableRows(summary.today.by_model, (b) => modelLabel(b.key))
            "
          />
        </template>
        <p v-else class="muted">No usage yet today.</p>
      </section>

      <section class="card">
        <div class="head">
          <h3>Live activity</h3>
          <span class="muted small">{{ updatedAgo }}</span>
        </div>
        <ul class="feed">
          <li v-for="row in feed" :key="row.id" class="tabular">
            {{ row.text }}
          </li>
          <li v-if="feed.length === 0" class="muted">Waiting for events…</li>
        </ul>
      </section>

      <section v-if="liveOverview && liveSummary" class="card">
        <div class="head">
          <h3>Live limits (all providers)</h3>
          <span class="muted small">
            {{ liveSummary.burnRatePerMin.toFixed(0) }} tok/min
          </span>
        </div>
        <ul v-if="providerLiveLimits.length" class="feed">
          <li
            v-for="limit in providerLiveLimits"
            :key="`${limit.provider}-${limit.window_kind}`"
            class="tabular"
          >
            {{ limitLabel(limit, limitName) }}
            <span v-if="limit.predicted_exhaustion_at" class="muted small">
              — may exhaust
              {{ formatDateTime(limit.predicted_exhaustion_at) }}
            </span>
          </li>
        </ul>
        <p v-else class="muted">No provider limits reported.</p>
      </section>
    </template>
  </AsyncState>
</template>

<style scoped>
section {
  margin-bottom: 1.25rem;
}
.banner {
  padding: 0.7rem 1rem;
  border-radius: var(--radius);
  margin-bottom: 1.25rem;
  font-weight: 600;
  border: 1px solid var(--border);
}
.banner .badge {
  margin-right: 0.5rem;
  vertical-align: middle;
}
.banner.good {
  background: color-mix(in srgb, var(--status-good) 12%, transparent);
}
.banner.warning {
  background: color-mix(in srgb, var(--status-warning) 16%, transparent);
}
.banner.critical {
  background: color-mix(in srgb, var(--status-critical) 16%, transparent);
  color: var(--status-critical);
}
.gauges {
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
}
.tiles {
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
}
h3 {
  margin: 0 0 1rem;
}
.head {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
}
.head h3 {
  margin: 0 0 0.75rem;
}
.toggle {
  display: flex;
  gap: 0.25rem;
}
.toggle button {
  font: inherit;
  padding: 0.3rem 0.7rem;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--page);
  color: var(--text-secondary);
  cursor: pointer;
}
.toggle button.active {
  background: var(--gridline);
  color: var(--text-primary);
}
.small {
  font-size: 0.8rem;
}
.feed {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 0.35rem;
  font-size: 0.9rem;
}
</style>
