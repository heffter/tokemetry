// Presentation formatters. Pure functions, unit-tested.

import { activeTimezone } from '@/composables/useSettings';

const TOKEN_UNITS = ['', 'K', 'M', 'B', 'T'];

/** Format a token count compactly (1234 -> "1.2K", 5_000_000 -> "5.0M"). */
export function formatTokens(value: number): string {
  if (value < 1000) return String(value);
  let scaled = value;
  let unit = 0;
  while (scaled >= 1000 && unit < TOKEN_UNITS.length - 1) {
    scaled /= 1000;
    unit += 1;
  }
  return `${scaled.toFixed(1)}${TOKEN_UNITS[unit]}`;
}

/** Format a nullable USD string as "$1,234.56" (or "—" when unknown).
 *
 * Uses thousands separators; sub-cent amounts get 4 decimals so tiny per-event
 * costs stay legible.
 */
export function formatCost(value: string | null): string {
  if (value === null) return '—';
  const amount = Number(value);
  if (Number.isNaN(amount)) return '—';
  const digits = amount !== 0 && Math.abs(amount) < 0.01 ? 4 : 2;
  return `$${amount.toLocaleString('en-US', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })}`;
}

/** Format a percentage to one decimal (42.5 -> "42.5%"). */
export function formatPct(value: number): string {
  return `${value.toFixed(1)}%`;
}

/** Human-readable time to/from an ISO timestamp ("in 43m", "in 5d 22h", "now", "15h ago").
 *
 * A moment in the past returns an explicit "… ago" form rather than "now", so a
 * stale reset (e.g. a block that ended hours back) is never mistaken for a
 * reset that is imminent.
 */
export function timeUntil(iso: string | null, now: Date = new Date()): string {
  if (iso === null) return '—';
  const diffMin = Math.round((new Date(iso).getTime() - now.getTime()) / 60000);
  if (diffMin >= -1 && diffMin <= 0) return 'now';
  if (diffMin < 0) return `${formatDuration(Math.abs(diffMin) * 60)} ago`;
  if (diffMin < 60) return `in ${diffMin}m`;
  // A day or more out (a weekly window) reads as days and hours: "142h 40m"
  // is hard to read, and minutes add nothing at that distance.
  if (diffMin >= 24 * 60) {
    const days = Math.floor(diffMin / (24 * 60));
    const dayHours = Math.floor((diffMin % (24 * 60)) / 60);
    return dayHours === 0 ? `in ${days}d` : `in ${days}d ${dayHours}h`;
  }
  const hours = Math.floor(diffMin / 60);
  const minutes = diffMin % 60;
  return `in ${hours}h ${minutes}m`;
}

/** Absolute date and time for an ISO timestamp ("Jul 12, 2:30 PM").
 *
 * Rendered in the user's selected timezone (see useSettings); reading the
 * reactive preference here means every call site re-renders when it changes.
 */
export function formatDateTime(iso: string | null): string {
  if (iso === null) return '—';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '—';
  return new Intl.DateTimeFormat(undefined, {
    timeZone: activeTimezone(),
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  }).format(date);
}

/** Compact humanized duration from seconds ("45s", "12m", "3h", "2d"). */
export function formatDuration(seconds: number): string {
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`;
  return `${Math.floor(seconds / 86400)}d`;
}

/** Map a utilization percentage to a status ramp key. */
export function utilizationStatus(
  pct: number
): 'good' | 'warning' | 'critical' {
  if (pct >= 95) return 'critical';
  if (pct >= 80) return 'warning';
  return 'good';
}

// Fallback labels for the time before the provider window registry has loaded.
// The labels of every provider come from the registry; pass its map
// (FR-UI-010/014).
const WINDOW_LABELS: Record<string, string> = {
  five_hour: '5-hour block',
  seven_day: 'Weekly',
  seven_day_opus: 'Weekly (Opus)',
  seven_day_sonnet: 'Weekly (Sonnet)',
};

/** Friendly label for a limit window kind.
 *
 * Resolution order: a registry-supplied ``labels`` map, then the Anthropic
 * seed, then the raw kind (so an unknown window shows its id, not a blank).
 */
export function windowLabel(
  kind: string,
  labels?: Record<string, string>
): string {
  return labels?.[kind] ?? WINDOW_LABELS[kind] ?? kind;
}

// A reset farther out than this reads better as an absolute date than a long
// countdown. Used instead of a provider-specific window-name check so any
// provider's long window (not just Anthropic's "seven_day*") gets a date.
const LONG_RESET_HORIZON_MS = 36 * 3600 * 1000;

/** True when a reset is far enough out to prefer an absolute date over a countdown. */
export function isLongHorizonReset(
  resetsAt: string | null,
  now: Date = new Date()
): boolean {
  if (resetsAt === null) return false;
  const target = new Date(resetsAt).getTime();
  if (Number.isNaN(target)) return false;
  return target - now.getTime() > LONG_RESET_HORIZON_MS;
}

/** Compact relative-past time ("3m ago", "2h ago", "5d ago"). */
export function timeAgo(iso: string, now: Date = new Date()): string {
  const mins = Math.max(0, (now.getTime() - new Date(iso).getTime()) / 60000);
  if (mins < 1) return 'just now';
  if (mins < 60) return `${Math.round(mins)}m ago`;
  if (mins < 1440) return `${Math.floor(mins / 60)}h ago`;
  return `${Math.floor(mins / 1440)}d ago`;
}

// Model families whose ids are a brand followed by version and variant words.
// The value is the brand's own spelling; 'GPT' and 'GLM' join the next word
// with a dash ("GPT-5"), the others with a space ("Gemini 2.5").
const MODEL_BRANDS: Record<string, string> = {
  deepseek: 'DeepSeek',
  gemini: 'Gemini',
  glm: 'GLM',
  gpt: 'GPT',
  grok: 'Grok',
  kimi: 'Kimi',
  llama: 'Llama',
  mistral: 'Mistral',
  sonar: 'Sonar',
};
const DASHED_BRANDS = new Set(['GPT', 'GLM']);

/** One word of a model id: "flash" -> "Flash", "v4" -> "V4", "120b" -> "120B". */
function modelWord(word: string): string {
  if (/^\d+b$/.test(word) || word === 'oss') return word.toUpperCase();
  return word[0].toUpperCase() + word.slice(1);
}

/** "opus-4-8" -> "Opus 4.8" and the older "3-7-sonnet" -> "Sonnet 3.7". */
function claudeLabel(rest: string): string | null {
  const match =
    rest.match(/^(?<family>[a-z]+)-(?<version>\d+(?:-\d+)*)$/) ??
    rest.match(/^(?<version>\d+(?:-\d+)*)-(?<family>[a-z]+)$/);
  if (!match?.groups) return null;
  const { family, version } = match.groups;
  return `${modelWord(family)} ${version.replace(/-/g, '.')}`;
}

/**
 * Humanize a model id of any provider ("gemini-2.5-flash" -> "Gemini 2.5
 * Flash", "claude-opus-4-8-20260101" -> "Opus 4.8").
 *
 * An id of an unknown family, or one with a vendor path ("openai/gpt-5" on a
 * platform that resells models), is shown as it is rather than guessed.
 */
export function modelLabel(id: string): string {
  // Drop the region and vendor of a Bedrock id, its version suffix (-v1:0),
  // and then the release date (-YYYYMMDD).
  const bare = id
    .replace(/^.*anthropic\./, '')
    .replace(/-v\d+:\d+$/, '')
    .replace(/-\d{8}$/, '');
  if (bare.startsWith('claude-')) {
    return claudeLabel(bare.slice('claude-'.length)) ?? id;
  }
  // A dated snapshot (-YYYY-MM-DD) can have its own price: keep the date.
  const dated = bare.match(/^(.+)-(\d{4}-\d{2}-\d{2})$/);
  const [head, ...rest] = (dated ? dated[1] : bare).split('-');
  const brand = MODEL_BRANDS[head];
  if (!brand || rest.length === 0 || rest.includes('')) return id;
  const words = rest.map(modelWord).join(' ');
  const label = `${brand}${DASHED_BRANDS.has(brand) ? '-' : ' '}${words}`;
  return dated ? `${label} (${dated[2]})` : label;
}

interface TokenBucket {
  cache_read_tokens: number;
  total_tokens: number;
}

/** Fraction of total tokens (0-1) that were served from cache reads. */
export function cacheReadShare(buckets: TokenBucket[]): number {
  let read = 0;
  let total = 0;
  for (const bucket of buckets) {
    read += bucket.cache_read_tokens;
    total += bucket.total_tokens;
  }
  return total === 0 ? 0 : read / total;
}
