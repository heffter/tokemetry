// Registry-aware model identity for display (FR-MODEL-010, NFR-MAIN-006).
//
// A readable name does not make a model known. Views consult the model registry (GET /api/v2/models): a native id
// present there (or under one of its aliases) is known and renders with a
// friendly display name; an absent id still renders (never dropped) but is
// flagged so the UI can show an "unknown" badge and surface it for registration.
//
// The display string comes from modelLabel, which knows the common model
// families of every provider and passes other ids through unchanged. Pure and
// unit-tested.

import { modelLabel } from './format';
import type { ModelV2 } from '@/api/types-v2';

/** A model id resolved for display against the registry. */
export interface ResolvedModel {
  /** The provider's native model id, always shown verbatim somewhere. */
  native: string;
  /** Humanized display name (an unknown family shows its id). */
  display: string;
  /** Whether the registry recognizes this id (else the UI flags it unknown). */
  known: boolean;
}

/** The set of native model ids plus alias spellings the registry recognizes. */
export function knownModelIds(models: ModelV2[]): Set<string> {
  const ids = new Set<string>();
  for (const model of models) {
    ids.add(model.native_model_id);
    for (const alias of model.aliases) ids.add(alias);
  }
  return ids;
}

/**
 * Resolve a native model id to its display label and registry known-ness.
 *
 * ``display`` is the humanized id; ``known`` is false when the id is absent from ``known`` so a
 * view can badge it and prompt registration rather than silently trusting it.
 */
export function resolveModel(
  nativeId: string,
  known: Set<string>
): ResolvedModel {
  return {
    native: nativeId,
    display: modelLabel(nativeId),
    known: known.has(nativeId),
  };
}
