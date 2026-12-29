// Registry-driven limit-window labels (FR-LIMIT-012).
//
// The provider registry (GET /api/v2/providers) now declares each provider's
// window kinds and their display labels. windowLabelsFrom flattens those into a
// kind -> label map that windowLabel(kind, map) consumes, so the dashboard
// resolves window labels dynamically instead of hardcoding five_hour/seven_day.
// Anthropic's seeded labels equal the old hardcoded ones, so this is a
// zero-visual-change swap; a provider window with no descriptor falls back to
// the raw kind. Pure and unit-tested.

import type { ProviderV2 } from '@/api/types-v2';
import { windowLabel } from './format';
import { providerNamesFrom } from './providers';

/**
 * Build a ``window_kind -> label`` map from every provider's window
 * descriptors. Two providers can use the same kind with another label: with
 * ``providerId`` that provider's own labels win, otherwise the last one's.
 */
export function windowLabelsFrom(
  providers: ProviderV2[],
  providerId?: string
): Record<string, string> {
  const labels: Record<string, string> = {};
  const own = providers.filter((p) => p.id === providerId);
  for (const provider of [...providers, ...own]) {
    for (const window of provider.windows) {
      labels[window.kind] = window.label;
    }
  }
  return labels;
}

/** A lookup that names a limit in words: "OpenAI · Primary limit". */
export function limitNamesFrom(
  providers: ProviderV2[]
): (providerId: string, windowKind: string) => string {
  const name = providerNamesFrom(providers);
  return (providerId, kind) =>
    `${name(providerId)} · ${windowLabel(kind, windowLabelsFrom(providers, providerId))}`;
}
