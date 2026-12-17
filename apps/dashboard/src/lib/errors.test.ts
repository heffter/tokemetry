import { describe, expect, it } from 'vitest';
import { ApiError } from '@/api/client';
import { errorMessage, tokensUnavailableNote } from './errors';

describe('errorMessage', () => {
  it('maps auth failures to a token hint', () => {
    expect(errorMessage(new ApiError(401, 'x'))).toContain('token');
    expect(errorMessage(new ApiError(403, 'x'))).toContain('permission');
    expect(errorMessage(new ApiError(403, 'x'))).not.toContain(
      'check your API token'
    );
  });
  it('maps server errors', () => {
    expect(errorMessage(new ApiError(500, 'x'))).toContain(
      'server had an error'
    );
  });
  it('maps other statuses with the code', () => {
    expect(errorMessage(new ApiError(422, 'x'))).toContain('422');
  });
  it('maps network TypeErrors', () => {
    expect(errorMessage(new TypeError('failed to fetch'))).toContain(
      'Cannot reach'
    );
  });
  it('passes through generic error messages', () => {
    expect(errorMessage(new Error('boom'))).toBe('boom');
  });
  it('handles non-errors', () => {
    expect(errorMessage('nope')).toBe('Something went wrong.');
  });
});

describe('tokensUnavailableNote', () => {
  it('names the missing scope for a read-only token', () => {
    expect(tokensUnavailableNote(new ApiError(403, 'x'))).toContain(
      'admin:tokens'
    );
  });
  it('falls back to the general message otherwise', () => {
    expect(tokensUnavailableNote(new ApiError(500, 'x'))).toBe(
      errorMessage(new ApiError(500, 'x'))
    );
  });
});
