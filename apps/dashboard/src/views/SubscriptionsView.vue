<script setup lang="ts">
// The plans that are paid, with their periods, and what their usage was worth.
// Collectors enter and switch plans by themselves; everything can be corrected.
import { computed, onMounted, ref } from 'vue';
import AsyncState from '@/components/AsyncState.vue';
import FilterBar from '@/components/FilterBar.vue';
import LabeledValue from '@/components/LabeledValue.vue';
import { useClient } from '@/composables/useApi';
import { useAsync } from '@/composables/useAsync';
import { formatCost } from '@/lib/format';
import { presetRange, type UsageFilter } from '@/lib/filters';
import { providerNamesFrom } from '@/lib/providers';
import {
  blankForm,
  formFrom,
  isCurrent,
  listedPrice,
  periodLabel,
  toInput,
} from '@/lib/subscriptions';
import type {
  KnownPlanV2,
  ProviderV2,
  SubscriptionV2,
  SubscriptionValueV2,
} from '@/api/types-v2';

const { loading, error, run, retry } = useAsync();
const entries = ref<SubscriptionV2[]>([]);
const plans = ref<KnownPlanV2[]>([]);
const values = ref<SubscriptionValueV2[]>([]);
const providers = ref<ProviderV2[]>([]);
const machines = ref<string[]>([]);
const range = ref(presetRange('30d'));

const today = new Date().toISOString().slice(0, 10);
const providerName = computed(() => providerNamesFrom(providers.value));
const planNames = computed(() =>
  plans.value.filter((p) => p.provider === form.value.provider)
);
const paidTotal = computed(() =>
  values.value.reduce((sum, row) => sum + Number(row.paid_usd), 0)
);
const valueTotal = computed(() =>
  values.value.reduce((sum, row) => sum + Number(row.value_usd), 0)
);
const outside = computed(() =>
  values.value.filter((row) => Number(row.value_outside_usd) > 0)
);
const unpriced = computed(() =>
  values.value.flatMap((row) => row.unpriced_plans)
);

// The form edits `editing`, or replaces the plan `follows`, or adds one.
const formOpen = ref(false);
const form = ref(blankForm(today));
const editing = ref<SubscriptionV2 | null>(null);
const follows = ref<SubscriptionV2 | null>(null);
const problem = ref('');
const saving = ref(false);

function open(
  next: ReturnType<typeof blankForm>,
  change: SubscriptionV2 | null,
  after: SubscriptionV2 | null
): void {
  form.value = next;
  editing.value = change;
  follows.value = after;
  problem.value = '';
  formOpen.value = true;
}

function startSwitch(entry: SubscriptionV2): void {
  open(
    { ...formFrom(entry), plan: '', price: '', startsOn: today, endsOn: '' },
    null,
    entry
  );
}

function suggestPrice(): void {
  const listed = listedPrice(plans.value, form.value.provider, form.value.plan);
  if (listed !== null) form.value.price = listed;
}

async function save(): Promise<void> {
  const result = toInput(form.value);
  if ('problem' in result) {
    problem.value = result.problem;
    return;
  }
  const before = follows.value;
  if (before && result.input.starts_on <= before.starts_on) {
    problem.value = `The new plan must start after ${before.starts_on}.`;
    return;
  }
  saving.value = true;
  try {
    const client = useClient();
    if (editing.value) {
      await client.updateSubscription(editing.value.id, result.input);
    } else {
      await client.createSubscription(result.input, before?.id);
    }
    formOpen.value = false;
    await load();
  } catch (e) {
    problem.value = e instanceof Error ? e.message : 'Not saved.';
  } finally {
    saving.value = false;
  }
}

async function remove(entry: SubscriptionV2): Promise<void> {
  const question =
    `Remove ${entry.plan} (${periodLabel(entry)})? If you only cancelled it, ` +
    'edit it and enter its last day instead.';
  if (!window.confirm(question)) return;
  try {
    await useClient().deleteSubscription(entry.id);
    await load();
  } catch (e) {
    problem.value = e instanceof Error ? e.message : 'Not removed.';
  }
}

async function load(): Promise<void> {
  await run(async () => {
    const client = useClient();
    const [list, worth] = await Promise.all([
      client.subscriptions(),
      client.subscriptionValue(range.value.from, range.value.to),
    ]);
    entries.value = list.subscriptions;
    plans.value = list.known_plans;
    values.value = worth.rows;
  });
}

function onFilter(next: UsageFilter): void {
  const fallback = presetRange('30d');
  range.value = {
    from: next.from ?? fallback.from,
    to: next.to ?? fallback.to,
  };
  void load();
}

onMounted(async () => {
  void load();
  try {
    const client = useClient();
    providers.value = await client.v2Providers();
    machines.value = (await client.machines()).map((m) => m.id);
  } catch {
    // The list works with plain ids.
  }
});
</script>

<template>
  <div>
    <FilterBar @change="onFilter" />
    <AsyncState
      :loading="loading && entries.length === 0 && values.length === 0"
      :error="error"
      @retry="retry"
    >
      <section class="grid tiles">
        <LabeledValue
          label="Paid"
          :state="{ kind: 'value', text: formatCost(String(paidTotal)) }"
          sub="share of the monthly prices in this range"
        />
        <LabeledValue
          label="Worth"
          :state="{ kind: 'value', text: formatCost(String(valueTotal)) }"
          sub="the usage on paid days, at API prices"
        />
      </section>
      <p v-if="unpriced.length" class="banner warn">
        No price entered for {{ unpriced.join(', ') }}: not part of "Paid".
      </p>

      <p v-for="row in outside" :key="row.provider" class="banner warn">
        {{ providerName(row.provider) }}: usage worth
        {{ formatCost(row.value_outside_usd) }} lies on days without a
        subscription here. If you had one then, enter it or correct its first
        day.
      </p>

      <section class="card">
        <div class="head">
          <h3>Subscriptions</h3>
          <button @click="open(blankForm(today), null, null)">
            Add a subscription
          </button>
        </div>
        <p class="muted small">
          A subscription covers the usage that collectors report for its
          provider, on all your computers unless you name some. Plans that a
          collector finds are entered by themselves, and so is a change of plan.
        </p>

        <form v-if="formOpen" class="editor" @submit.prevent="save">
          <strong v-if="follows"
            >Change of plan after {{ follows.plan }}</strong
          >
          <strong v-else>{{ editing ? 'Edit' : 'New subscription' }}</strong>
          <label>
            <span>Provider</span>
            <select v-model="form.provider" :disabled="follows !== null">
              <option value="" disabled>choose</option>
              <option v-for="p in providers" :key="p.id" :value="p.id">
                {{ p.display_name }}
              </option>
            </select>
          </label>
          <label>
            <span>Plan</span>
            <input
              v-model="form.plan"
              list="known-plans"
              placeholder="name of the plan"
              @change="suggestPrice"
            />
            <datalist id="known-plans">
              <option v-for="p in planNames" :key="p.name" :value="p.name" />
            </datalist>
          </label>
          <label>
            <span>USD per month</span>
            <input v-model="form.price" inputmode="decimal" placeholder="100" />
          </label>
          <label>
            <span>First day</span>
            <input v-model="form.startsOn" type="date" />
          </label>
          <label>
            <span>Last day</span>
            <input
              v-model="form.endsOn"
              type="date"
              title="empty: still paid"
            />
          </label>
          <fieldset v-if="machines.length > 1">
            <legend>Only these computers (none: all)</legend>
            <label v-for="m in machines" :key="m" class="tick">
              <input v-model="form.machines" type="checkbox" :value="m" />
              {{ m }}
            </label>
          </fieldset>
          <p v-if="problem" class="problem">{{ problem }}</p>
          <div class="buttons">
            <button type="submit" :disabled="saving">Save</button>
            <button type="button" class="ghost" @click="formOpen = false">
              Cancel
            </button>
          </div>
        </form>
        <p v-else-if="problem" class="problem">{{ problem }}</p>

        <ul class="entries">
          <li
            v-for="entry in entries"
            :key="entry.id"
            :class="{ past: !isCurrent(entry, today) }"
          >
            <div class="what">
              <strong>{{ entry.plan }}</strong>
              <span class="muted small">
                {{ providerName(entry.provider) }} · {{ periodLabel(entry) }}
                <template v-if="entry.machines.length">
                  · only {{ entry.machines.join(', ') }}
                </template>
              </span>
              <span
                v-if="entry.detected"
                class="badge badge-muted"
                title="A collector found this plan. Its first day may be a guess: the first usage there is."
                >found by a collector</span
              >
            </div>
            <span class="price tabular">
              {{
                entry.price_monthly_usd === null
                  ? 'price?'
                  : `${formatCost(entry.price_monthly_usd)}/month`
              }}
            </span>
            <span class="buttons">
              <button
                v-if="isCurrent(entry, today)"
                class="link"
                @click="startSwitch(entry)"
              >
                change plan
              </button>
              <button class="link" @click="open(formFrom(entry), entry, null)">
                edit
              </button>
              <button class="link muted" @click="remove(entry)">remove</button>
            </span>
          </li>
          <li v-if="entries.length === 0" class="muted">
            None yet. Without one, usage counts as money spent unless a
            collector reports the limits of a plan.
          </li>
        </ul>
      </section>

      <section class="card">
        <h3>Paid and worth, by provider</h3>
        <div class="table-scroll">
          <table class="data">
            <thead>
              <tr>
                <th>Provider</th>
                <th class="num">Paid</th>
                <th class="num">Worth</th>
                <th class="num">Multiple</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in values" :key="row.provider">
                <td>{{ providerName(row.provider) }}</td>
                <td class="num tabular">{{ formatCost(row.paid_usd) }}</td>
                <td class="num tabular">{{ formatCost(row.value_usd) }}</td>
                <td class="num tabular">
                  {{
                    row.multiple === null ? '—' : `${row.multiple.toFixed(1)}x`
                  }}
                </td>
              </tr>
              <tr v-if="values.length === 0">
                <td colspan="4" class="muted">Nothing in this range.</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </AsyncState>
  </div>
</template>

<style scoped>
section,
.banner {
  margin-bottom: 1.25rem;
}
.tiles {
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
}
h3 {
  margin: 0 0 1rem;
}
.head h3 {
  margin: 0;
}
button {
  padding: 0.4rem 0.8rem;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--page);
  color: var(--text-secondary);
  cursor: pointer;
}
button.link {
  padding: 0;
  border: 0;
  background: none;
  color: var(--accent);
}
button.link.muted {
  color: var(--text-muted);
}
.data {
  width: 100%;
  border-collapse: collapse;
  font-size: 0.9rem;
}
.data th,
.data td {
  text-align: left;
  padding: 0.4rem 0.6rem;
  border-bottom: 1px solid var(--border);
}
.data th.num,
.data td.num {
  text-align: right;
}
.banner {
  margin-top: 0;
  padding: 0.6rem 0.9rem;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: color-mix(in srgb, var(--status-warning) 14%, transparent);
  font-size: 0.9rem;
}
.head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 1rem;
}
.small {
  font-size: 0.8rem;
}
.editor {
  display: flex;
  flex-wrap: wrap;
  align-items: end;
  gap: 0.75rem 1rem;
  margin: 1rem 0;
  padding: 1rem;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--surface-muted);
}
.editor strong,
.editor fieldset,
.editor .problem,
.editor .buttons {
  flex-basis: 100%;
}
.editor label:not(.tick) {
  display: grid;
  gap: 0.25rem;
  font-size: 0.8rem;
}
.editor fieldset {
  border: 0;
  margin: 0;
  padding: 0;
  font-size: 0.8rem;
}
.tick {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  margin-right: 1rem;
}
.tick input {
  min-height: 0;
}
.problem {
  color: var(--status-critical);
  margin: 0;
}
.entries {
  list-style: none;
  margin: 1rem 0 0;
  padding: 0;
}
.entries li {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem 1rem;
  padding: 0.6rem 0;
  border-top: 1px solid var(--border);
}
.entries .past {
  opacity: 0.65;
}
.what {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 0.25rem 0.6rem;
  flex: 1 1 16rem;
}
.price {
  font-weight: 700;
}
.buttons {
  display: flex;
  gap: 0.75rem;
}
</style>
