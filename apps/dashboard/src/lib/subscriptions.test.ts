import { describe, expect, it } from 'vitest';
import type { SubscriptionV2 } from '@/api/types-v2';
import {
  blankForm,
  formFrom,
  isCurrent,
  listedPrice,
  periodLabel,
  toInput,
} from './subscriptions';

const entry: SubscriptionV2 = {
  id: 1,
  provider: 'anthropic',
  plan: 'Claude Max 5x',
  price_monthly_usd: '100.00',
  starts_on: '2026-06-01',
  ends_on: null,
  machines: [],
  detected: true,
};

describe('subscription form', () => {
  it('sends back what it was filled with', () => {
    expect(toInput(formFrom(entry))).toEqual({
      input: {
        provider: 'anthropic',
        plan: 'Claude Max 5x',
        price_monthly_usd: '100.00',
        starts_on: '2026-06-01',
        ends_on: null,
        machines: [],
      },
    });
  });

  it('takes a number, a decimal comma and no price at all', () => {
    const form = formFrom(entry);
    const price = (value: unknown) => {
      const result = toInput({ ...form, price: value as string });
      return 'input' in result ? result.input.price_monthly_usd : 'problem';
    };
    expect(price(127)).toBe('127');
    expect(price('118,50')).toBe('118.50');
    expect(price('')).toBeNull();
    expect(price('a lot')).toBe('problem');
    expect(price('-1')).toBe('problem');
  });

  it('says what is missing', () => {
    expect(toInput(blankForm('2026-12-30'))).toHaveProperty('problem');
    expect(
      toInput({ ...formFrom(entry), endsOn: '2026-05-31' })
    ).toHaveProperty('problem');
  });
});

describe('periods', () => {
  it('tells current from past and future entries', () => {
    const ended = { ...entry, ends_on: '2026-08-31' };
    expect(isCurrent(entry, '2026-12-30')).toBe(true);
    expect(isCurrent(ended, '2026-08-31')).toBe(true);
    expect(isCurrent(ended, '2026-09-01')).toBe(false);
    expect(isCurrent(entry, '2026-05-31')).toBe(false);
    expect(periodLabel(entry)).toBe('since 2026-06-01');
    expect(periodLabel(ended)).toBe('2026-06-01 to 2026-08-31');
  });

  it('offers the listed price of the same provider only', () => {
    const plans = [
      { provider: 'zai', name: 'Pro', price_monthly_usd: '80' },
      { provider: 'openai', name: 'Pro', price_monthly_usd: null },
    ];
    expect(listedPrice(plans, 'zai', 'Pro')).toBe('80');
    expect(listedPrice(plans, 'openai', 'Pro')).toBeNull();
  });
});
