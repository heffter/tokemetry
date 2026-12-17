// Map an error into a human-readable message, so pages never render a raw
// stringified exception like "ApiError: request failed: 500".

import { ApiError } from '@/api/client';

export function errorMessage(e: unknown): string {
  if (e instanceof ApiError) {
    if (e.status === 401) {
      return 'Not authorized — check your API token in Settings.';
    }
    // 403: the token is valid but lacks the scope (e.g. a read-only dashboard
    // token on an admin screen); "check your token" would send the user hunting.
    if (e.status === 403) {
      return 'This API token does not have permission for this.';
    }
    if (e.status === 404) return 'Not found.';
    if (e.status >= 500) return 'The server had an error. Try again.';
    return `Request failed (${e.status}).`;
  }
  if (e instanceof TypeError) {
    return 'Cannot reach the server. Is it running?';
  }
  if (e instanceof Error) return e.message;
  return 'Something went wrong.';
}

/** Note for the API tokens panel when the token list cannot be read. */
export function tokensUnavailableNote(e: unknown): string {
  if (e instanceof ApiError && e.status === 403) {
    return 'Read-only token: listing and creating API tokens needs the admin:tokens scope.';
  }
  return errorMessage(e);
}
