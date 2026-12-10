import { describe, expect, it } from 'vitest';
import { unknownUsageNote, withUnknownUsage } from './unknownUsage';

describe('unknownUsageNote', () => {
  it('is null when nothing is unknown or the server predates the field', () => {
    expect(unknownUsageNote(0)).toBeNull();
    expect(unknownUsageNote(undefined)).toBeNull();
  });

  it('counts singular and plural calls', () => {
    expect(unknownUsageNote(1)).toBe('understated: 1 call with unknown usage');
    expect(unknownUsageNote(3)).toBe('understated: 3 calls with unknown usage');
  });
});

describe('withUnknownUsage', () => {
  it('leaves the sublabel alone when nothing is unknown', () => {
    expect(withUnknownUsage('$1.20 equivalent', 0)).toBe('$1.20 equivalent');
  });

  it('appends the notice to the sublabel', () => {
    expect(withUnknownUsage('$1.20 equivalent', 2)).toBe(
      '$1.20 equivalent · understated: 2 calls with unknown usage'
    );
  });
});
