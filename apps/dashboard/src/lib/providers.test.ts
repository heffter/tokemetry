import { describe, expect, it } from 'vitest';
import { providerNamesFrom } from './providers';
import type { ProviderV2 } from '@/api/types-v2';

describe('providerNamesFrom', () => {
  it('gives the registry name, or the id of an unknown provider', () => {
    const name = providerNamesFrom([
      { id: 'xai', display_name: 'xAI' } as ProviderV2,
    ]);
    expect(name('xai')).toBe('xAI');
    expect(name('acme')).toBe('acme');
  });
});
