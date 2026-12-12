import { apiFetch, httpErrorMessage } from './security.js';
/**
 * RitterRadar — Crawler status bar and jobs panel
 * SPDX-License-Identifier: GPL-3.0-or-later
 * Copyright (C) 2026 Marcel Petrick <mail@marcelpetrick.it>
 */
import { fetchAndRender } from './filters.js';
import { appLog } from './activity-log.js';

const STATUS_POLL_MS = 4_000;
const FINISHED = new Set(['completed', 'partial', 'failed', 'skipped']);
// Completion logging follows job ids, not status counts: the backend counts
// only the most recent jobs, so the counts stop growing once that window is full.
let _maxSeenJobId = null;          // highest job id seen in recent_jobs
let _prevJobStatus = new Map();     // id -> status from the previous poll

function setBadge(id, count, label) {
  const el = document.getElementById(id);
  if (el) el.textContent = `${count} ${label}`;
}

const STATUS_LABELS = {
  pending:   'wartend',
  running:   'läuft',
  completed: 'fertig',
  partial:   'Teilweise',
  failed:    'Fehler',
  skipped:   'übersprungen',
};
const STATUS_STYLES = {
  partial: 'color:#e0a030',
};

function renderJobsPanel(jobs) {
  const list = document.getElementById('jobs-list');
  if (!list) return;
  if (!jobs?.length) {
    list.innerHTML = '<div class="job-empty">Keine Crawler-Jobs vorhanden. Klicke ⟳ Neu laden.</div>';
    return;
  }
  const header = `<div class="job-row job-header">
    <span>Quelle</span><span>Status</span><span>Funde</span><span>Neu</span><span>Fehler</span>
  </div>`;
  const rows = jobs.map(j => {
    const ts = j.finished_at
      ? new Date(j.finished_at).toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' })
      : (j.started_at ? new Date(j.started_at).toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' }) + '…' : '');
    return `<div class="job-row">
      <span class="job-source" title="${escHtml(j.source_name)}">${escHtml(j.source_name)}</span>
      <span class="job-status ${escHtml(j.status)}" style="${STATUS_STYLES[j.status] ?? ''}" title="${ts}">${escHtml(STATUS_LABELS[j.status] ?? j.status)}</span>
      <span class="job-count">${j.events_discovered ?? 0}</span>
      <span class="job-count">${j.events_inserted ?? 0}</span>
      <span class="job-error" title="${j.error_message ? escHtml(j.error_message) : ''}">${j.error_message ? '⚠ ' + escHtml(j.error_message.substring(0, 60)) : '—'}</span>
    </div>`;
  }).join('');
  list.innerHTML = header + rows;
}

async function pollStatus() {
  try {
    const r = await apiFetch('/api/crawl/status');
    if (!r.ok) return;
    const data = await r.json();

    setBadge('status-pending',   data.pending   ?? 0, 'wartend');
    setBadge('status-running',   data.running   ?? 0, 'läuft');
    setBadge('status-completed', data.completed ?? 0, 'fertig');
    setBadge('status-partial',   data.partial   ?? 0, 'teilweise');
    setBadge('status-failed',    data.failed    ?? 0, 'Fehler');

    const jobs = Array.isArray(data.recent_jobs) ? data.recent_jobs : [];
    renderJobsPanel(jobs);
    logFinishedJobs(jobs);
  } catch (_) { /* ignore network errors */ }

  // Geocoding progress
  try {
    const gr = await apiFetch('/api/crawl/geo-progress');
    if (gr.ok) {
      const gd = await gr.json();
      const geoEl = document.getElementById('status-geo');
      if (geoEl) {
        if (gd.pending > 0) {
          geoEl.textContent = `${gd.geocoded}/${gd.total} geocodiert`;
        } else {
          geoEl.textContent = `${gd.total} geocodiert`;
        }
      }
    }
  } catch (_) { /* ignore */ }
}

function newlyFinishedJobs(jobs) {
  const firstPoll = _maxSeenJobId === null;
  const finished = [];
  for (const j of jobs) {
    if (typeof j?.id !== 'number' || !FINISHED.has(j.status)) continue;
    const previous = _prevJobStatus.get(j.id);
    // Unknown job above the high-water mark: it started and finished between
    // two polls. Known job: it was still pending/running in the last poll.
    const isNew = previous === undefined ? !firstPoll && j.id > _maxSeenJobId : !FINISHED.has(previous);
    if (isNew) finished.push(j);
  }
  for (const j of jobs) {
    if (typeof j?.id === 'number') _maxSeenJobId = Math.max(_maxSeenJobId ?? j.id, j.id);
  }
  _maxSeenJobId ??= 0;
  _prevJobStatus = new Map(jobs.filter(j => typeof j?.id === 'number').map(j => [j.id, j.status]));
  return finished.sort((a, b) => a.id - b.id);
}

function logFinishedJobs(jobs) {
  let marketsChanged = false;
  for (const j of newlyFinishedJobs(jobs)) {
    const counts = `${j.events_discovered ?? 0} Funde, ${j.events_inserted ?? 0} neu`;
    if (j.status === 'completed') {
      appLog('info', `Crawler fertig: ${j.source_name} — ${counts}`);
      marketsChanged = true;
    } else if (j.status === 'partial') {
      appLog('warn', `Crawler teilweise fertig: ${j.source_name} — ${counts}${j.error_message ? ' — ' + j.error_message : ''}`);
      marketsChanged = true;
    } else if (j.status === 'failed') {
      appLog('error', `Crawler-Fehler: ${j.source_name} — ${j.error_message || 'unbekannt'}`);
    }
  }
  if (marketsChanged) fetchAndRender();
}

document.addEventListener('DOMContentLoaded', () => {
  // Trigger crawl button
  document.getElementById('btn-trigger-crawl')?.addEventListener('click', async () => {
    try {
      const r = await apiFetch('/api/crawl/trigger', { method: 'POST' });
      if (!r.ok) {
        appLog('error', `Crawl konnte nicht gestartet werden: ${httpErrorMessage(r.status)}`);
        return;
      }
      const data = await r.json();
      appLog('info', `Crawl gestartet: ${data.enqueued ?? 0} Quellen eingereiht`);
    } catch (err) {
      appLog('error', `Crawl konnte nicht gestartet werden: ${err.message}`);
    }
  });

  // Toggle jobs panel (starts open)
  const jobsPanel = document.getElementById('jobs-panel');
  const toggleBtn = document.getElementById('btn-toggle-jobs');
  toggleBtn?.addEventListener('click', () => {
    const isOpen = !jobsPanel?.classList.contains('hidden');
    jobsPanel?.classList.toggle('hidden');
    if (toggleBtn) toggleBtn.textContent = isOpen ? 'Jobs ▾' : 'Jobs ▲';
  });

  // Listen for hide-market events to re-fetch markers
  window.addEventListener('markets-refresh', () => fetchAndRender());

  // Start polling
  pollStatus();
  setInterval(pollStatus, STATUS_POLL_MS);
});

function escHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}
