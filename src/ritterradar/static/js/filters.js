import { apiFetch, httpErrorMessage } from './security.js';
/**
 * RitterRadar — Filter controls and market data fetching
 * SPDX-License-Identifier: GPL-3.0-or-later
 * Copyright (C) 2026 Marcel Petrick <mail@marcelpetrick.it>
 */
import { renderMarkers, setHomePin, flyTo } from './map.js';
import { updateEventsPreview } from './events-preview.js';
import { appLog } from './activity-log.js';
import { dedupeMarkets } from './market-dedup.js';

function _log(level, msg) { appLog(level, msg); }

// ── Month selector initialisation ──────────────────────────
const MONTH_NAMES = [
  'Januar','Februar','März','April','Mai','Juni',
  'Juli','August','September','Oktober','November','Dezember'
];

function buildMonthOptions() {
  const now   = new Date();
  const fromEl = document.getElementById('month-from');
  const toEl   = document.getElementById('month-to');
  if (!fromEl || !toEl) return;

  for (let offset = 0; offset <= 12; offset++) {
    const d = new Date(now.getFullYear(), now.getMonth() + offset, 1);
    const value = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`;
    const label = `${MONTH_NAMES[d.getMonth()]} ${d.getFullYear()}`;
    fromEl.add(new Option(label, value));
    toEl.add(new Option(label, value));
  }

  fromEl.selectedIndex = 0;
  toEl.selectedIndex   = 12;
}

// ── Read filter state ───────────────────────────────────────
function getFilters() {
  const fromEl = document.getElementById('month-from');
  const toEl   = document.getElementById('month-to');
  const radiusEl = document.getElementById('radius-slider');

  const dateFrom = fromEl?.value ? fromEl.value + '-01' : null;
  // date_to: last day of the selected month
  let dateTo = null;
  if (toEl?.value) {
    const [y, m] = toEl.value.split('-').map(Number);
    const last = new Date(y, m, 0).getDate();
    dateTo = `${toEl.value}-${String(last).padStart(2, '0')}`;
  }

  const types = [...document.querySelectorAll('#type-filters input:checked')]
    .map(cb => cb.value);

  return { dateFrom, dateTo, radiusKm: Number(radiusEl?.value || 100), types };
}

// ── Fetch and render ────────────────────────────────────────
let homeCoords = { lat: null, lon: null };
let settingsReady = Promise.resolve();
let latestFetchId = 0;
const requestedEvent = new URLSearchParams(window.location.search).get('event')?.trim().toLowerCase();
let pendingEvent = requestedEvent || null;

async function loadSettings() {
  try {
    const r = await apiFetch('/api/settings');
    if (!r.ok) return;
    const s = await r.json();
    if (s.home_latitude != null) {
      homeCoords = { lat: s.home_latitude, lon: s.home_longitude };
      setHomePin(s.home_latitude, s.home_longitude, s.home_label);
      if (!pendingEvent) flyTo(s.home_latitude, s.home_longitude);
      document.getElementById('home-input').value = s.home_label || '';
    }
    const radiusEl = document.getElementById('radius-slider');
    const radiusValEl = document.getElementById('radius-value');
    if (radiusEl) { radiusEl.value = s.default_radius_km; }
    if (radiusValEl) { radiusValEl.textContent = s.default_radius_km; }
  } catch (_) { /* non-fatal */ }
}

export async function fetchAndRender(silent = false) {
  const fetchId = ++latestFetchId;
  await settingsReady;
  if (fetchId !== latestFetchId) return;

  const { dateFrom, dateTo, radiusKm, types } = getFilters();
  if (dateFrom && dateTo && dateFrom > dateTo) {
    renderMarkers([]);
    updateEventsPreview([]);
    if (!silent) _log('error', 'Der Beginn des Zeitraums muss vor seinem Ende liegen.');
    return;
  }
  if (!types.length) {
    renderMarkers([]);
    updateEventsPreview([]);
    return;
  }
  const params = new URLSearchParams();
  if (dateFrom)              params.set('date_from', dateFrom);
  if (dateTo)                params.set('date_to', dateTo);
  if (homeCoords.lat != null) {
    params.set('lat', homeCoords.lat);
    params.set('lon', homeCoords.lon);
    params.set('radius_km', radiusKm);
  }
  types.forEach(t => params.append('market_type', t));

  try {
    const markets = [];
    params.set('limit', '2000');
    for (let offset = 0; offset <= 20000; offset += 2000) {
      if (fetchId !== latestFetchId) return;
      params.set('offset', String(offset));
      const r = await apiFetch(`/api/markets?${params}`);
      if (!r.ok) { if (!silent) _log('error', `Marktdaten: Serverfehler ${r.status}`); return; }
      const page = await r.json();
      markets.push(...page);
      if (page.length < 2000) break;
    }
    if (fetchId !== latestFetchId) return;
    const dedupedMarkets = dedupeMarkets(markets);
    renderMarkers(dedupedMarkets);
    updateEventsPreview(dedupedMarkets);
    if (pendingEvent) {
      const selected = dedupedMarkets.find(market => [
        market.name, market.city, ...(market.source_links || []).map(source => source.url),
      ].some(value => String(value || '').toLowerCase().includes(pendingEvent)));
      if (selected) {
        pendingEvent = null;
        if (selected.latitude != null && selected.longitude != null) {
          flyTo(selected.latitude, selected.longitude, 11);
        }
        window.dispatchEvent(new CustomEvent('market-selected', { detail: selected }));
      }
    }
    if (!silent) {
      const hiddenDuplicates = markets.length - dedupedMarkets.length;
      const suffix = hiddenDuplicates ? `, ${hiddenDuplicates} Duplikate ausgeblendet` : '';
      _log('info', `${dedupedMarkets.length} Märkte geladen${suffix}`);
    }
  } catch (err) {
    if (!silent) _log('error', `Marktdaten konnten nicht geladen werden: ${err.message}`);
  }
}

// ── Home geocoding ──────────────────────────────────────────
async function geocodeHome(query) {
  const statusEl = document.getElementById('home-status');
  if (!query.trim()) return;

  statusEl?.classList.remove('hidden', 'ok', 'err');
  statusEl && (statusEl.textContent = 'Suche…');
  _log('info', `Ortssuche: „${query}"…`);

  try {
    const r = await apiFetch('/api/settings/geocode', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({q: query})});
    if (!r.ok) {
      showHomeError(statusEl, `Ortssuche fehlgeschlagen: ${httpErrorMessage(r.status)}`);
      return;
    }
    const data = await r.json();
    if (!data.found) {
      statusEl?.classList.add('err');
      statusEl && (statusEl.textContent = 'Ort nicht gefunden.');
      _log('warn', `Ort nicht gefunden: „${query}"`);
      return;
    }
    // Persist first: a location the server rejected must not filter the map,
    // because it would silently disappear on the next reload.
    const saved = await apiFetch('/api/settings', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        home_latitude: data.latitude,
        home_longitude: data.longitude,
        home_label: data.display_name,
      }),
    });
    if (!saved.ok) {
      showHomeError(statusEl, `Heimatort konnte nicht gespeichert werden: ${httpErrorMessage(saved.status)}`);
      return;
    }
    homeCoords = { lat: data.latitude, lon: data.longitude };
    setHomePin(data.latitude, data.longitude, data.display_name);
    flyTo(data.latitude, data.longitude);

    if (data.uncertain) {
      statusEl?.classList.add('ok');
      statusEl && (statusEl.textContent = '⚠ Ungefährer Ort: ' + data.display_name);
      _log('warn', `Ungefährer Ort gefunden: ${data.display_name}`);
    } else {
      statusEl?.classList.add('ok');
      statusEl && (statusEl.textContent = '✓ ' + data.display_name);
      _log('info', `Heimatort gesetzt: ${data.display_name}`);
    }
    await fetchAndRender();
  } catch (err) {
    statusEl?.classList.add('err');
    statusEl && (statusEl.textContent = 'Fehler bei der Suche.');
    _log('error', `Geocoding fehlgeschlagen: ${err.message}`);
  }
}

function showHomeError(statusEl, message) {
  statusEl?.classList.remove('hidden', 'ok');
  statusEl?.classList.add('err');
  if (statusEl) statusEl.textContent = message;
  _log('error', message);
}

// ── Wire up events ──────────────────────────────────────────
document.addEventListener('DOMContentLoaded', () => {
  buildMonthOptions();
  settingsReady = loadSettings();
  settingsReady.then(() => fetchAndRender());

  // Radius slider live label
  const radiusEl    = document.getElementById('radius-slider');
  const radiusValEl = document.getElementById('radius-value');
  radiusEl?.addEventListener('input', () => {
    if (radiusValEl) radiusValEl.textContent = radiusEl.value;
  });

  // Apply button
  document.getElementById('btn-apply')?.addEventListener('click', () => {
    _log('info', 'Filter angewendet, Karte wird aktualisiert…');
    fetchAndRender();
  });

  // Refresh button in header
  document.getElementById('btn-refresh')?.addEventListener('click', () => {
    _log('info', 'Manuelle Aktualisierung…');
    fetchAndRender();
  });

  // Geocode button
  document.getElementById('btn-geocode')?.addEventListener('click', () => {
    const q = document.getElementById('home-input')?.value || '';
    geocodeHome(q);
  });

  // Enter key in home input
  document.getElementById('home-input')?.addEventListener('keydown', e => {
    if (e.key === 'Enter') geocodeHome(e.target.value);
  });

  // Auto-refresh every 8 seconds (silent — no log spam)
  settingsReady.then(() => {
    setInterval(() => fetchAndRender(true), 8_000);
  });
});

document.getElementById('clear-home')?.addEventListener('click', async () => {
  const statusEl = document.getElementById('home-status');
  try {
    const response = await apiFetch('/api/settings/history', {method: 'DELETE'});
    if (response.ok) { window.location.reload(); return; }
    showHomeError(statusEl, `Löschen fehlgeschlagen: ${httpErrorMessage(response.status)}`);
  } catch (err) {
    showHomeError(statusEl, `Löschen fehlgeschlagen: ${err.message}`);
  }
});
