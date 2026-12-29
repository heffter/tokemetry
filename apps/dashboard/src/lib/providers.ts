// Display names of providers, from the provider registry
// (GET /api/v2/providers). No provider is named in this code: one that the
// registry does not know shows its id. Pure and unit-tested.

import type { ProviderV2 } from '@/api/types-v2';

/** A lookup from provider id to display name, falling back to the id. */
export function providerNamesFrom(
  providers: ProviderV2[]
): (id: string) => string {
  const names = new Map(providers.map((p) => [p.id, p.display_name]));
  return (id) => names.get(id) ?? id;
}
