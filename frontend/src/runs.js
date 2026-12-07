// Background runs as the interface follows them (backend/app.py /api/activity): a run started
// elsewhere, such as a full backup or an export, read until it ends or what follows it goes.
import { get, post } from './api.js';

const POLL_MS = 700;

// The run's row in the background-run list once it has ended; onProgress(row) is called with each
// row read while it runs. A failed read is tried again at the next turn. A run the list no longer has
// (its project deleted since, which deletes its runs) has ended: it reads as stopped because its
// project changed. alive() is required, true while what follows the run is drawn: once it is false,
// nothing more is asked and a read under way is dropped: null.
export const GONE = { status: 'cancelled', cancel_reason: 'revoked', result: null };

export async function followRun(runId, onProgress = () => {}, wait = (ms) => new Promise((r) => setTimeout(r, ms)),
  alive) {
  if (typeof alive !== 'function') throw new TypeError('followRun needs alive(): true while what follows the run is drawn');
  while (alive()) {
    let read = null;
    try {
      read = (await get(`/api/activity?run_id=${encodeURIComponent(runId)}`)).runs;
    } catch {
      read = null;
    }
    if (!alive()) break; // gone while it was read: its answer goes nowhere
    const row = read?.[0];
    if (read && !row) return { ...GONE, run_id: runId };
    if (row && row.status !== 'running') return row;
    if (row) onProgress(row);
    await wait(POLL_MS);
  }
  return null;
}

export const cancelRun = (runId) => post(`/api/runs/${encodeURIComponent(runId)}/cancel`);
export const retryRun = (runId) => post(`/api/runs/${encodeURIComponent(runId)}/retry`);

// What a finished run's row says as catalog keys: done, or why not (its reason's errors.* entry, a
// stop, or an interruption). A run stopped for a reason it recorded (a lookup the researcher chose
// not to make, a reading past its time limit) says that reason; one stopped with none, a stop.
export function runOutcome(row) {
  if (row.status === 'succeeded') return { ok: true };
  if (row.status === 'cancelled') {
    if (row.cancel_reason === 'revoked') return { ok: false, key: 'runs.revoked' };
    return row.result?.reason ? { ok: false, code: row.result.reason } : { ok: false, key: 'runs.stopped' };
  }
  if (row.status === 'interrupted') return { ok: false, key: 'runs.interrupted' };
  return { ok: false, code: row.result?.reason ?? 'internal' };
}

// Progress as a fraction from 0 to 1, or null when the run reports none.
export function fraction(progress) {
  if (!progress || !(progress.total > 0)) return null;
  return Math.min(1, Math.max(0, progress.done / progress.total));
}
