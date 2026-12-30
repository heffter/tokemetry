// Subscriptions as the page edits them. Pure and unit-tested.

import type {
  KnownPlanV2,
  SubscriptionInputV2,
  SubscriptionV2,
} from '@/api/types-v2';

/** What the form holds; inputs are text. */
export interface SubscriptionForm {
  provider: string;
  plan: string;
  price: string;
  startsOn: string;
  endsOn: string;
  machines: string[];
}

export function blankForm(today: string): SubscriptionForm {
  return {
    provider: '',
    plan: '',
    price: '',
    startsOn: today,
    endsOn: '',
    machines: [],
  };
}

export function formFrom(entry: SubscriptionV2): SubscriptionForm {
  return {
    provider: entry.provider,
    plan: entry.plan,
    price: entry.price_monthly_usd ?? '',
    startsOn: entry.starts_on,
    endsOn: entry.ends_on ?? '',
    machines: [...entry.machines],
  };
}

/** The request for a form, or what is wrong with it. */
export function toInput(
  form: SubscriptionForm
): { input: SubscriptionInputV2 } | { problem: string } {
  // A number field hands over a number once somebody types in it.
  const price = String(form.price).trim().replace(',', '.');
  if (!form.provider.trim() || !form.plan.trim()) {
    return { problem: 'Choose a provider and name the plan.' };
  }
  if (price && !(Number(price) >= 0)) {
    return { problem: 'The price must be a number, or empty.' };
  }
  if (!form.startsOn) return { problem: 'Enter the first day.' };
  if (form.endsOn && form.endsOn < form.startsOn) {
    return { problem: 'The last day is before the first.' };
  }
  return {
    input: {
      provider: form.provider.trim(),
      plan: form.plan.trim(),
      price_monthly_usd: price || null,
      starts_on: form.startsOn,
      ends_on: form.endsOn || null,
      machines: form.machines,
    },
  };
}

export function isCurrent(entry: SubscriptionV2, today: string): boolean {
  return (
    entry.starts_on <= today &&
    (entry.ends_on === null || entry.ends_on >= today)
  );
}

export function periodLabel(entry: SubscriptionV2): string {
  return entry.ends_on === null
    ? `since ${entry.starts_on}`
    : `${entry.starts_on} to ${entry.ends_on}`;
}

/** The listed price of a plan that is chosen by name. */
export function listedPrice(
  plans: KnownPlanV2[],
  provider: string,
  name: string
): string | null {
  return (
    plans.find((p) => p.provider === provider && p.name === name)
      ?.price_monthly_usd ?? null
  );
}
