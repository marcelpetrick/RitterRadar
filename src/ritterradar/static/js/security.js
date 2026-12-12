// SPDX-License-Identifier: GPL-3.0-or-later
export function safeWebUrl(value) {
  if (typeof value !== 'string' || value.length > 2048 || /[\s\x00-\x1f\x7f\\]/.test(value)) return null;
  try {
    const url = new URL(value);
    return ['http:', 'https:'].includes(url.protocol) && !url.username && !url.password ? url.href : null;
  } catch (_) { return null; }
}
const HTTP_ERROR_HINTS = {
  401: 'Anmeldung erforderlich',
  403: 'Zugriff verweigert',
  413: 'Anfrage zu groß',
  422: 'Ungültige Eingabe',
  429: 'Zu viele Anfragen, bitte später erneut versuchen',
};
/** German description of a failed API response for status lines and the activity log. */
export function httpErrorMessage(status) {
  const hint = HTTP_ERROR_HINTS[status] ?? (status >= 500 ? 'Serverfehler' : 'Anfrage abgelehnt');
  return `${hint} (HTTP ${status})`;
}
export function apiFetch(url, options = {}) {
  return fetch(url, { ...options, headers: { ...options.headers, 'X-RitterRadar-Request': '1' } });
}
