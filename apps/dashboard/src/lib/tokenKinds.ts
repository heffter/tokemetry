// What an API token is for, and the scopes that takes. A token that is stolen
// with a laptop should not open more than that.
export interface TokenKind {
  id: string;
  label: string;
  scopes: string[];
}

export const TOKEN_KINDS: TokenKind[] = [
  {
    id: 'collector',
    label: 'Collector: may only upload',
    scopes: ['ingest:events', 'ingest:limits'],
  },
  {
    id: 'gateway',
    label: 'Gateway: may upload and read prices',
    scopes: [
      'ingest:events',
      'ingest:limits',
      'ingest:aggregates',
      'pricing:read',
    ],
  },
  {
    id: 'read',
    label: 'Read only: may see everything',
    scopes: ['query:read'],
  },
  {
    id: 'admin',
    label: 'Administrator: may do everything',
    scopes: [
      'ingest:events',
      'ingest:limits',
      'ingest:aggregates',
      'query:read',
      'pricing:read',
      'admin:tokens',
      'admin:corrections',
      'admin:pricing',
      'admin:retention',
      'admin:alerts',
    ],
  },
];

export const DEFAULT_TOKEN_KIND = 'collector';

/** The scopes of a kind; an unknown one gets those that open the least. */
export function scopesFor(id: string): string[] {
  const kind =
    TOKEN_KINDS.find((k) => k.id === id) ??
    TOKEN_KINDS.find((k) => k.id === DEFAULT_TOKEN_KIND)!;
  return kind.scopes;
}
