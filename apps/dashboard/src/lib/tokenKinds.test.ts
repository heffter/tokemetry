import { describe, expect, it } from 'vitest';
import { DEFAULT_TOKEN_KIND, scopesFor, TOKEN_KINDS } from '@/lib/tokenKinds';

describe('token kinds', () => {
  it('starts with a token that can neither read nor administer', () => {
    expect(TOKEN_KINDS[0].id).toBe(DEFAULT_TOKEN_KIND);
    expect(scopesFor(DEFAULT_TOKEN_KIND)).toEqual([
      'ingest:events',
      'ingest:limits',
    ]);
  });

  it('gives administration only to the administrator', () => {
    const admins = TOKEN_KINDS.filter((k) =>
      k.scopes.some((s) => s.startsWith('admin:'))
    );
    expect(admins.map((k) => k.id)).toEqual(['admin']);
  });

  it('falls back to the weakest kind', () => {
    expect(scopesFor('nonsense')).toEqual(scopesFor('collector'));
  });
});
