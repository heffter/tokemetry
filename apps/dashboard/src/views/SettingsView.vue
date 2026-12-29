<script setup lang="ts">
// Settings: theme, API token management, and pricing management (the screen
// that fixes the app-wide "cost n/a" problem).
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import {
  applyTheme,
  storedTheme,
  useClient,
  useToken,
} from '@/composables/useApi';
import { useAsync } from '@/composables/useAsync';
import {
  availableTimezones,
  browserTimezone,
  useSettings,
} from '@/composables/useSettings';
import type {
  CreatedToken,
  PriceRowInput,
  RetentionStatusResponse,
  TokenInfo,
} from '@/api/client';
import type { PricingRow } from '@/api/types';
import { formatCost, formatDateTime, modelLabel } from '@/lib/format';
import type { ModelV2, ProviderV2 } from '@/api/types-v2';
import { pricedCoverage } from '@/lib/coverage';
import { tokensUnavailableNote } from '@/lib/errors';
import { DEFAULT_TOKEN_KIND, scopesFor, TOKEN_KINDS } from '@/lib/tokenKinds';
import { retentionPolicyLabel, summarizeRetention } from '@/lib/retention';

const theme = ref(storedTheme());
const themes = ['system', 'light', 'dark'];
const { timezonePref, setTimezone } = useSettings();
const timezones = availableTimezones();
// A live preview of "now" so the picker's effect is immediately visible.
const nowPreview = ref(new Date().toISOString());
const tokens = ref<TokenInfo[]>([]);
const tokensNote = ref('');
const pricing = ref<PricingRow[]>([]);
const retention = ref<RetentionStatusResponse | null>(null);
const retentionSummary = computed(() =>
  retention.value ? summarizeRetention(retention.value) : null
);
const unpricedModels = ref<string[]>([]);
// For the price form: which provider a model belongs to.
const models = ref<ModelV2[]>([]);
const providers = ref<ProviderV2[]>([]);
const newLabel = ref('');
const minted = ref<CreatedToken | null>(null);
const priceStatus = ref('');
const tokenStatus = ref('');
const newKind = ref(DEFAULT_TOKEN_KIND);
const { error, run } = useAsync();
const { clearToken } = useToken();

const today = new Date().toISOString().slice(0, 10);

interface ActivePrice extends PricingRow {
  historyCount: number;
}

// One row per model showing the price active today (latest effective date not
// in the future) plus how many historical rows exist, so the table answers
// "what am I paying now" instead of dumping every superseded price.
const activePricing = computed<ActivePrice[]>(() => {
  const byModel = new Map<string, PricingRow[]>();
  for (const row of pricing.value) {
    byModel.set(row.model, [...(byModel.get(row.model) ?? []), row]);
  }
  const rows: ActivePrice[] = [];
  for (const list of byModel.values()) {
    const byDateDesc = [...list].sort((a, b) =>
      a.effective_date < b.effective_date ? 1 : -1
    );
    const active =
      byDateDesc.find((r) => r.effective_date <= today) ?? byDateDesc[0];
    rows.push({ ...active, historyCount: list.length });
  }
  return rows.sort((a, b) => (a.model < b.model ? -1 : 1));
});

// Timezone options grouped by region (continent) so the ~400-entry list is a
// set of small groups rather than one flat wall.
const timezoneGroups = computed(() => {
  const groups = new Map<string, string[]>();
  for (const zone of timezones) {
    const region = zone.includes('/') ? zone.split('/')[0] : 'Other';
    groups.set(region, [...(groups.get(region) ?? []), zone]);
  }
  return [...groups.entries()].sort((a, b) => (a[0] < b[0] ? -1 : 1));
});
const priceForm = ref<PriceRowInput>(blankPrice());

function blankPrice(): PriceRowInput {
  return {
    provider: '',
    model: '',
    effective_date: today,
    input_per_mtok: '',
    output_per_mtok: '',
    cache_read_per_mtok: '',
    cache_write_short_per_mtok: '',
    cache_write_long_per_mtok: '',
    source: 'manual',
  };
}

function setTheme(value: string): void {
  theme.value = value;
  applyTheme(value);
}

async function load(): Promise<void> {
  await run(async () => {
    const client = useClient();
    pricing.value = await client.pricing();
    const byModel = (await client.usage({ groupBy: 'model' })).buckets;
    unpricedModels.value = pricedCoverage(byModel).unpricedKeys;
    models.value = await client.v2Models().catch(() => []);
    providers.value = await client.v2Providers().catch(() => []);
  });
  // Listing tokens needs admin:tokens; load it best-effort so a read-only
  // dashboard token still sees pricing and the rest of the page.
  try {
    tokens.value = await useClient().listTokens();
    tokensNote.value = '';
  } catch (e) {
    tokens.value = [];
    tokensNote.value = tokensUnavailableNote(e);
  }
  // Retention status is admin-scoped; load it best-effort so a token without
  // admin:retention still shows the rest of the page.
  try {
    retention.value = await useClient().retentionStatus();
  } catch {
    retention.value = null;
  }
}

function prefill(model: string): void {
  const provider =
    models.value.find((m) => m.native_model_id === model)?.provider ?? '';
  priceForm.value = { ...blankPrice(), provider, model };
  priceStatus.value = '';
}

async function addPrice(): Promise<void> {
  const f = priceForm.value;
  if (
    !f.provider.trim() ||
    !f.model.trim() ||
    !f.input_per_mtok ||
    !f.output_per_mtok
  ) {
    priceStatus.value = 'provider, model, input and output prices are required';
    return;
  }
  try {
    await useClient().createPrice(f);
    const result = await useClient().recomputeCosts();
    priceStatus.value = `added ${f.model}; repriced ${result.events_updated} events`;
    priceForm.value = blankPrice();
    await load();
  } catch (e) {
    priceStatus.value = String(e);
  }
}

async function syncLitellm(): Promise<void> {
  priceStatus.value = 'syncing from LiteLLM…';
  try {
    const synced = await useClient().syncLitellm();
    const result = await useClient().recomputeCosts();
    priceStatus.value = `synced ${synced.synced} prices; repriced ${result.events_updated} events`;
    await load();
  } catch (e) {
    priceStatus.value = String(e);
  }
}

async function rebuildGroups(): Promise<void> {
  priceStatus.value = 'rebuilding project groups…';
  try {
    const result = await useClient().rebuildRollups();
    priceStatus.value = `rebuilt ${result.rollups_rebuilt} rollup rows`;
    await load();
  } catch (e) {
    priceStatus.value = String(e);
  }
}

async function recompute(): Promise<void> {
  priceStatus.value = 'recomputing…';
  try {
    const result = await useClient().recomputeCosts();
    priceStatus.value = `repriced ${result.events_updated} events`;
    await load();
  } catch (e) {
    priceStatus.value = String(e);
  }
}

async function mint(): Promise<void> {
  tokenStatus.value = '';
  if (!newLabel.value.trim()) return;
  try {
    minted.value = await useClient().createToken(
      newLabel.value.trim(),
      scopesFor(newKind.value)
    );
    newLabel.value = '';
    await load();
  } catch (e) {
    tokenStatus.value = String(e);
  }
}

async function revoke(label: string): Promise<void> {
  if (
    !window.confirm(
      `Revoke token "${label}"? Any client using it will stop working.`
    )
  ) {
    return;
  }
  tokenStatus.value = '';
  try {
    await doRevoke(label);
  } catch (e) {
    tokenStatus.value = String(e);
  }
}

async function doRevoke(label: string): Promise<void> {
  await useClient().revokeToken(label);
  await load();
}

function disconnect(): void {
  if (window.confirm('Disconnect and forget the API token on this device?')) {
    clearToken();
  }
}

let previewTimer: ReturnType<typeof setInterval> | null = null;

onMounted(() => {
  void load();
  // Keep the "now" preview live so it is not frozen at page-load time.
  previewTimer = setInterval(() => {
    nowPreview.value = new Date().toISOString();
  }, 30000);
});

onBeforeUnmount(() => {
  if (previewTimer) clearInterval(previewTimer);
});
</script>

<template>
  <section class="card">
    <h3>Appearance</h3>
    <div class="toggle">
      <button
        v-for="t in themes"
        :key="t"
        :class="{ active: theme === t }"
        @click="setTheme(t)"
      >
        {{ t }}
      </button>
    </div>
    <div class="tzrow">
      <label for="tz">Timezone</label>
      <select
        id="tz"
        :value="timezonePref"
        @change="setTimezone(($event.target as HTMLSelectElement).value)"
      >
        <option value="">Auto — browser ({{ browserTimezone() }})</option>
        <optgroup
          v-for="[region, zones] in timezoneGroups"
          :key="region"
          :label="region"
        >
          <option v-for="tz in zones" :key="tz" :value="tz">{{ tz }}</option>
        </optgroup>
      </select>
      <span class="muted">now: {{ formatDateTime(nowPreview) }}</span>
    </div>
  </section>

  <section class="card">
    <div class="head">
      <h3>Pricing</h3>
      <div class="toggle">
        <button @click="syncLitellm">Sync from LiteLLM</button>
        <button @click="recompute">Recompute costs</button>
        <button @click="rebuildGroups">Rebuild project groups</button>
      </div>
    </div>

    <div v-if="unpricedModels.length" class="banner">
      <strong>{{ unpricedModels.length }}</strong> model(s) in use have no price
      (cost shows as unpriced) — click to prefill:
      <button
        v-for="m in unpricedModels"
        :key="m"
        type="button"
        class="chip"
        @click="prefill(m)"
      >
        {{ modelLabel(m) }}
      </button>
    </div>

    <div class="form">
      <input
        v-model="priceForm.provider"
        placeholder="provider id"
        list="price-providers"
      />
      <datalist id="price-providers">
        <option v-for="p in providers" :key="p.id" :value="p.id">
          {{ p.display_name }}
        </option>
      </datalist>
      <input v-model="priceForm.model" placeholder="model id" class="wide" />
      <input v-model="priceForm.input_per_mtok" placeholder="input /MTok" />
      <input v-model="priceForm.output_per_mtok" placeholder="output /MTok" />
      <input
        v-model="priceForm.cache_read_per_mtok"
        placeholder="cache read /MTok"
      />
      <input
        v-model="priceForm.cache_write_short_per_mtok"
        placeholder="cache write 5m"
      />
      <input
        v-model="priceForm.cache_write_long_per_mtok"
        placeholder="cache write 1h"
      />
      <button @click="addPrice">Add / override</button>
    </div>
    <div v-if="priceStatus" class="muted status">{{ priceStatus }}</div>

    <p class="muted status">
      Active price per model (latest effective date). All prices are per million
      tokens (/MTok).
    </p>
    <div class="scroll">
      <table>
        <thead>
          <tr>
            <th>Model</th>
            <th>Effective</th>
            <th class="num">Input</th>
            <th class="num">Output</th>
            <th class="num">Cache read</th>
            <th class="num">Write 5m</th>
            <th class="num">Write 1h</th>
            <th>Source</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in activePricing" :key="row.model">
            <td>
              <span :title="row.model">{{ modelLabel(row.model) }}</span>
              <span
                v-if="row.historyCount > 1"
                class="muted small"
                :title="`${row.historyCount} price rows on record`"
              >
                · {{ row.historyCount }} versions</span
              >
            </td>
            <td class="tabular">
              {{ row.effective_date }}
              <span class="badge badge-good current">current</span>
            </td>
            <td class="num tabular">{{ formatCost(row.input_per_mtok) }}</td>
            <td class="num tabular">{{ formatCost(row.output_per_mtok) }}</td>
            <td class="num tabular">
              {{ formatCost(row.cache_read_per_mtok) }}
            </td>
            <td class="num tabular">
              {{ formatCost(row.cache_write_short_per_mtok) }}
            </td>
            <td class="num tabular">
              {{ formatCost(row.cache_write_long_per_mtok) }}
            </td>
            <td>{{ row.source }}</td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>

  <section class="card">
    <h3>API tokens</h3>
    <p class="muted status desc">
      API tokens authenticate everything that talks to this server. Each
      machine's collector sends its token as a Bearer credential on every
      upload, and dashboard or read-only tools use one to query. Mint a separate
      labelled token per client, with no more rights than it needs, so you can
      revoke just that one if it leaks — the token string is shown once, at
      creation.
    </p>
    <div v-if="error" class="muted">{{ error }}</div>
    <div v-if="tokensNote" class="muted">{{ tokensNote }}</div>
    <div v-if="tokenStatus" class="token-error">{{ tokenStatus }}</div>
    <div v-if="!tokensNote" class="mint">
      <input v-model="newLabel" placeholder="label (e.g. laptop)" />
      <select v-model="newKind" aria-label="What the token may do">
        <option v-for="k in TOKEN_KINDS" :key="k.id" :value="k.id">
          {{ k.label }}
        </option>
      </select>
      <button @click="mint">Create</button>
    </div>
    <p v-if="minted" class="minted">
      New token for <strong>{{ minted.label }}</strong> (shown once):
      <code>{{ minted.token }}</code>
    </p>
    <ul class="tokens">
      <li v-for="tk in tokens" :key="tk.label">
        <span>{{ tk.label }}</span>
        <span class="muted">{{ tk.revoked ? 'revoked' : 'active' }}</span>
        <span
          v-if="!tk.revoked && tk.scopes?.includes('admin:tokens')"
          class="muted"
          >administrator</span
        >
        <button v-if="!tk.revoked" class="link" @click="revoke(tk.label)">
          revoke
        </button>
      </li>
    </ul>
  </section>

  <section v-if="retention && retentionSummary" class="card">
    <h3>Data retention</h3>
    <p class="muted status desc">
      The server decides how long each kind of record is kept and a background
      worker deletes anything past its window. This is a read-only view of that
      server-side policy and the worker's last run — it is not a per-device
      preference. Changing a retention window (or holding deletion) is an admin
      action that needs a token with the <code>admin:retention</code> scope.
    </p>
    <p v-if="retentionSummary.legalHold" class="warn">
      Legal hold active — all deletion is suspended.
    </p>
    <p>
      {{ retentionSummary.totalDeleted }} rows deleted total,
      {{ retentionSummary.totalBacklog }} pending.
      <span v-if="retentionSummary.neverRun.length">
        Never run: {{ retentionSummary.neverRun.join(', ') }} (worker may be
        disabled).
      </span>
    </p>
    <table>
      <thead>
        <tr>
          <th>Category</th>
          <th>Policy</th>
          <th>Last run</th>
          <th>Deleted</th>
          <th>Backlog</th>
          <th>Oldest retained</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="c in retention.categories" :key="c.category">
          <td>{{ c.category }}</td>
          <td>{{ retentionPolicyLabel(c) }}</td>
          <td>{{ c.last_run_at ? formatDateTime(c.last_run_at) : '—' }}</td>
          <td>{{ c.total_deleted }}</td>
          <td>{{ c.pending_backlog }}</td>
          <td>
            {{ c.oldest_retained ? formatDateTime(c.oldest_retained) : '—' }}
          </td>
        </tr>
      </tbody>
    </table>
  </section>

  <section class="card">
    <button class="danger" @click="disconnect">
      Disconnect (forget token)
    </button>
  </section>
</template>

<style scoped>
section {
  margin-bottom: 1.25rem;
}
h3 {
  margin: 0;
}
.head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 1rem;
}
.toggle,
.mint,
.form {
  display: flex;
  gap: 0.5rem;
  flex-wrap: wrap;
}
.tzrow {
  display: flex;
  align-items: center;
  gap: 0.6rem;
  margin-top: 0.9rem;
  flex-wrap: wrap;
}
.tzrow select {
  font: inherit;
  padding: 0.4rem 0.6rem;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--page);
  color: var(--text-primary);
  max-width: 260px;
}
.form {
  margin: 0.75rem 0;
}
button {
  font: inherit;
  padding: 0.4rem 0.8rem;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--page);
  color: var(--text-secondary);
  cursor: pointer;
}
button.active {
  background: var(--gridline);
  color: var(--text-primary);
}
input {
  font: inherit;
  padding: 0.4rem 0.6rem;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--page);
  color: var(--text-primary);
  width: 120px;
}
input.wide {
  width: 220px;
  flex: 1;
}
.banner {
  background: color-mix(in srgb, var(--status-warning) 12%, transparent);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 0.6rem 0.75rem;
  margin-bottom: 0.75rem;
  font-size: 0.9rem;
}
.chip {
  display: inline-block;
  margin: 0.15rem 0.25rem 0 0;
  padding: 0.1rem 0.5rem;
  border: 1px solid var(--border);
  border-radius: 999px;
  cursor: pointer;
  background: var(--surface);
  font: inherit;
  color: var(--text-primary);
}
.status {
  font-size: 0.85rem;
}
.desc {
  max-width: 72ch;
  line-height: 1.5;
  margin: 0 0 0.75rem;
}
.desc code {
  font-size: 0.8rem;
}
.small {
  font-size: 0.8rem;
}
.current {
  margin-left: 0.4rem;
}
.token-error {
  color: var(--status-critical);
  font-size: 0.85rem;
  margin-bottom: 0.5rem;
}
.minted code {
  word-break: break-all;
}
.scroll {
  overflow-x: auto;
}
.tokens {
  list-style: none;
  padding: 0;
  margin: 1rem 0 0;
}
.tokens li {
  display: flex;
  gap: 1rem;
  align-items: center;
  padding: 0.4rem 0;
  border-bottom: 1px solid var(--border);
}
.link {
  border: none;
  background: none;
  color: var(--status-critical);
  cursor: pointer;
  margin-left: auto;
}
.danger {
  color: var(--status-critical);
}
table {
  width: 100%;
  border-collapse: collapse;
  font-size: 0.85rem;
  white-space: nowrap;
}
th,
td {
  text-align: left;
  padding: 0.4rem 0.6rem;
  border-bottom: 1px solid var(--border);
}
.num {
  text-align: right;
}
</style>
