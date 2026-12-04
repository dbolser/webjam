// The import sheet (docs/phase1b-shell.md §4.4): a YouTube playlist link, a YouTube channel
// link (lists public playlists to pick from), or a few video links → POST /api/playlists/import/inspect
// → (optional channel playlist picker →) a checklist (unavailable items start unchecked, with the
// reason) → into the crate (default) or a new playlist → POST /api/playlists/import/commit.
//
//   openImport({ source, target: 'crate' | 'new', autoInspect })
//
// Opened from the home empty state, the crate actions, the dock, the omnibox, the 'import.open'
// slot, and pasted YouTube playlist / channel links (paste-to-crate.js). When the account has connected
// YouTube access (bootstrap youtube_connected), a "Your YouTube playlists" picker fills the link
// field from GET /api/youtube/my-playlists (ported from the classic UI at cutover).

import { html, nothing } from '../lit.js';
import { state, update, loadPlaylist } from '../store.js';
import * as api from '../api.js';
import * as slots from '../slots.js';
import { registerActions } from '../actions.js';
import { navigate, refresh } from '../router.js';
import { reloadDock } from '../session.js';
import { toast } from '../ui/toast.js';
import { openSheet, closeSheet, rerenderSheet } from '../ui/sheet.js';
import { playlistUrl, plural, thumbSrc, clipLabel } from '../format.js';
import { here, refreshUndo, whenSheetClosed } from '../share/util.js';

const MAX_TRACKS = 50;
let st = null; // { step, source, channel, report, reportCache:Map, picked:Set, dest, title, error, busy }

function reasonOf(t) {
  if (t.embeddable) return '';
  if (t.reason) return String(t.reason);
  return t.status && t.status !== 'UNKNOWN' ? String(t.status).toLowerCase().replace(/_/g, ' ') : 'not playable outside YouTube';
}

function sourceTpl() {
  return html`<form id="sh-import-src" class="sh-form" data-action="import-inspect" novalidate>
    <label class="sh-field">
      <span class="label">Link</span>
      <textarea id="sh-import-input" class="input sh-textarea" name="source" rows="4" maxlength="100000"
        spellcheck="false" autocomplete="off" data-action="import-source"
        placeholder="https://www.youtube.com/playlist?list=…  or  https://www.youtube.com/@channel"
        .value=${st.source}></textarea>
    </label>
    <p class="quiet-line">A YouTube playlist, a YouTube channel link (lists its public playlists), or video links one per line. Up to ${MAX_TRACKS} tracks per playlist.</p>
    ${myYouTubeTpl()}
    ${st.error ? html`<p class="sh-err" role="alert">${st.error}</p>` : nothing}
  </form>`;
}

function myYouTubeTpl() {
  const yt = st.yt;
  if (!yt) return nothing;
  if (yt.status === 'loading') return html`<p class="quiet-line">Loading your YouTube playlists…</p>`;
  if (yt.status === 'error') return html`<p class="quiet-line">${yt.error}</p>`;
  if (!yt.items.length) return nothing;
  return html`<label class="sh-field">
    <span class="label">Or one of yours</span>
    <select class="input" name="my-youtube" data-action="import-my-youtube" ?disabled=${st.busy}>
      <option value="">Your YouTube playlists…</option>
      ${yt.items.map((p) => html`<option value=${p.id}>${p.title} (${plural(Number(p.item_count) || 0, 'video')}${p.privacy ? `, ${p.privacy}` : ''})</option>`)}
    </select>
  </label>`;
}

async function loadMyYouTube() {
  const cur = st;
  if (!cur || !cur.yt) return;
  try {
    const res = await api.get('/api/youtube/my-playlists', undefined, { quiet: true });
    if (st !== cur) return;
    cur.yt = { status: 'ready', items: res.playlists || [], error: '' };
  } catch (err) {
    if (st !== cur) return;
    cur.yt = { status: 'error', items: [], error: err.detail || 'YouTube did not return your playlists.' };
  }
  rerenderSheet();
}

async function useMyYouTube(id) {
  const cur = st;
  if (!cur || !id || cur.busy) return;
  const pick = (cur.yt && cur.yt.items.find((p) => p.id === id)) || null;
  cur.busy = true;
  cur.error = '';
  rerenderSheet();
  try {
    const res = await api.get(`/api/youtube/my-playlists/${encodeURIComponent(id)}/videos`, { limit: MAX_TRACKS });
    if (st !== cur) return;
    const ids = res.video_ids || [];
    if (!ids.length) {
      cur.error = 'That playlist has no videos.';
      return;
    }
    cur.source = ids.map((v) => `https://www.youtube.com/watch?v=${v}`).join('\n');
    cur.pendingTitle = pick ? pick.title : '';
  } catch (err) {
    if (st === cur) cur.error = err.detail || 'YouTube did not return that playlist.';
  } finally {
    if (st === cur) {
      cur.busy = false;
      rerenderSheet();
    }
  }
}

function channelItemTpl(p) {
  const loading = st.channel && st.channel.loadingId === p.id;
  const meta = loading
    ? 'Checking tracks…'
    : (p.item_count != null ? plural(Number(p.item_count) || 0, 'video') : 'Public playlist');
  return html`<li class="sh-import-item">
    <button type="button" class="sh-channel-btn" data-action="import-channel-pick" data-yt-playlist-id=${p.id} ?disabled=${st.busy}>
      ${thumbSrc(p.thumbnail_url, '')
        ? html`<img class="thumb sh-thumb" src=${thumbSrc(p.thumbnail_url, '')} alt="" loading="lazy" decoding="async" />`
        : html`<span class="sh-thumb sh-thumb-empty" aria-hidden="true"></span>`}
      <span class="sh-import-text">
        <span class="sh-import-title">${p.title || p.id}</span>
        <span class="sh-import-meta">${meta}</span>
      </span>
      <span class="sh-channel-go">${loading ? '…' : 'Open'}</span>
    </button>
  </li>`;
}

function channelTpl() {
  const ch = st.channel || { playlists: [], filter: '' };
  const all = ch.playlists || [];
  const q = (ch.filter || '').trim().toLowerCase();
  const visible = q ? all.filter((p) => (p.title || '').toLowerCase().includes(q)) : all;
  return html`<div class="sh-form">
    <p class="sh-import-sum">
      <span class="sh-import-src-title">${ch.channel_title || 'YouTube channel'}</span>
      <span class="muted mono">${plural(all.length, 'public playlist')}</span>
    </p>
    <p class="quiet-line">Pick a playlist to check its tracks and import.</p>
    ${all.length > 8
      ? html`<input type="search" class="input sh-channel-filter" name="channel-filter" autocomplete="off"
          placeholder="Filter playlists…" aria-label="Filter public playlists"
          data-action="import-channel-filter" .value=${ch.filter || ''} ?disabled=${st.busy} />`
      : nothing}
    ${visible.length
      ? html`<ul class="sh-import-list">${visible.map(channelItemTpl)}</ul>`
      : html`<p class="quiet-line">No playlists match “${ch.filter}”.</p>`}
    ${st.error ? html`<p class="sh-err" role="alert">${st.error}</p>` : nothing}
  </div>`;
}

function itemTpl(t, i) {
  const off = !t.embeddable;
  const why = reasonOf(t);
  const clip = clipLabel(t.start_seconds, t.end_seconds);
  return html`<li class="sh-import-item ${off ? 'is-off' : ''}">
    <label>
      <input type="checkbox" data-action="import-pick" data-index=${i} .checked=${st.picked.has(i)} />
      <img class="thumb sh-thumb" src=${thumbSrc(t.thumbnail_url, t.video_id)} alt="" loading="lazy" decoding="async" />
      <span class="sh-import-text">
        <span class="sh-import-title">${t.title || t.video_id}</span>
        <span class="sh-import-meta">${t.channel_title || ''}${clip ? html` · <span class="mono">${clip}</span>` : nothing}${why
          ? html` · <span class="sh-why">${why}</span>` : nothing}</span>
      </span>
    </label>
  </li>`;
}

function reviewTpl() {
  const r = st.report || {};
  const tracks = r.tracks || [];
  const off = tracks.filter((t) => !t.embeddable).length;
  return html`<form id="sh-import-commit" class="sh-form" data-action="import-commit" novalidate>
    <p class="sh-import-sum">
      <span class="sh-import-src-title">${r.title || 'Links'}</span>
      <span class="muted mono">${plural(tracks.length, 'track')}${off ? ` · ${off} unavailable` : ''}</span>
    </p>
    <p class="sh-import-tools">
      <button type="button" class="link-btn" data-action="import-pick-all">Select all playable</button>
      <button type="button" class="link-btn" data-action="import-pick-none">None</button>
    </p>
    <ol class="sh-import-list">${tracks.map(itemTpl)}</ol>
    <fieldset class="sh-radios sh-dest">
      <legend class="label">Into</legend>
      <label class="sh-radio"><input type="radio" name="dest" value="crate" data-action="import-dest" .checked=${st.dest === 'crate'} />
        <span>Your crate</span><span class="sh-hint">sort them later</span></label>
      <label class="sh-radio"><input type="radio" name="dest" value="new" data-action="import-dest" .checked=${st.dest === 'new'} />
        <span>A new playlist</span><span class="sh-hint">public; change it with Edit details</span></label>
    </fieldset>
    ${st.dest === 'new'
      ? html`<label class="sh-field"><span class="label">Title</span>
          <input class="input" name="title" maxlength="200" autocomplete="off" data-action="import-title" .value=${st.title} /></label>`
      : nothing}
    ${st.error ? html`<p class="sh-err" role="alert">${st.error}</p>` : nothing}
  </form>`;
}

function body() {
  if (!st) return nothing;
  if (st.step === 'review') return reviewTpl();
  if (st.step === 'channel') return channelTpl();
  return sourceTpl();
}

function foot() {
  if (!st) return nothing;
  if (st.step === 'review') {
    const n = st.picked.size;
    return html`
      <button type="button" class="btn btn-quiet" data-action="import-back" ?disabled=${st.busy}>Back</button>
      <button type="submit" class="btn btn-primary" form="sh-import-commit" ?disabled=${st.busy || !n}>
        ${st.busy ? 'Importing…' : `Import ${n}`}</button>`;
  }
  if (st.step === 'channel') {
    return html`
      <button type="button" class="btn btn-quiet" data-action="import-back" ?disabled=${st.busy}>Back</button>`;
  }
  return html`
    <button type="button" class="btn btn-quiet" data-action="sheet-close">Cancel</button>
    <button type="submit" class="btn btn-primary" form="sh-import-src" ?disabled=${st.busy}>
      ${st.busy ? 'Checking…' : 'Look it up'}</button>`;
}

export function openImport({ source = '', target = 'crate', autoInspect = false } = {}) {
  if (!state.auth.signedIn) {
    slots.call('auth.required', { action: 'import', path: here() });
    return;
  }
  whenSheetClosed(() => start({ source, target, autoInspect }));
}

function start({ source, target, autoInspect }) {
  st = {
    step: 'source',
    source: String(source || ''),
    channel: null,
    report: null,
    reportCache: new Map(),
    picked: new Set(),
    dest: target === 'new' ? 'new' : 'crate',
    title: '',
    error: '',
    busy: false,
    pendingTitle: '',
    yt: state.auth.youtubeConnected ? { status: 'loading', items: [], error: '' } : null,
  };
  openSheet({ title: 'Import from YouTube', body, foot, onClose: () => { st = null; } });
  if (st.yt) loadMyYouTube();
  if (autoInspect && st.source.trim()) inspect();
}

function applyPlaylistReport(cur, report, fallbackTitle = '') {
  const tracks = report.tracks || [];
  if (fallbackTitle && !report.title) report.title = fallbackTitle;
  cur.report = report;
  cur.picked = new Set(tracks.map((t, i) => (t.embeddable ? i : -1)).filter((i) => i >= 0));
  cur.title = report.source_type === 'youtube_playlist' && report.title ? report.title : (fallbackTitle || '');
  cur.step = 'review';
}

async function inspect() {
  const cur = st; // a reply for a closed sheet must not fill a newer one
  if (!cur || cur.busy) return;
  const source = cur.source.trim();
  if (!source) {
    cur.error = 'Paste a YouTube link first.';
    rerenderSheet();
    return;
  }
  cur.busy = true;
  cur.error = '';
  rerenderSheet();
  try {
    const report = await api.post('/api/playlists/import/inspect', { source_input: source, max_tracks: MAX_TRACKS });
    if (st !== cur) return;
    if (report.source_type === 'youtube_channel') {
      cur.channel = {
        channel_id: report.channel_id || '',
        channel_title: report.channel_title || report.title || '',
        channel_url: report.channel_url || '',
        playlists: report.playlists || [],
        filter: '',
        loadingId: '',
      };
      cur.report = null;
      cur.reportCache.clear();
      cur.step = 'channel';
    } else {
      cur.channel = null;
      applyPlaylistReport(cur, report, cur.pendingTitle || '');
    }
  } catch (err) {
    if (st === cur) cur.error = err.detail || 'Could not read that link.';
  } finally {
    if (st === cur) {
      cur.busy = false;
      rerenderSheet();
    }
  }
}

async function pickChannelPlaylist(id) {
  const cur = st;
  if (!cur || cur.busy || !cur.channel || !id) return;
  const pick = (cur.channel.playlists || []).find((p) => p.id === id);
  if (!pick) return;

  const cached = cur.reportCache.get(pick.id);
  if (cached) {
    cur.error = '';
    applyPlaylistReport(cur, cached, pick.title || '');
    rerenderSheet();
    return;
  }

  cur.busy = true;
  cur.error = '';
  cur.channel.loadingId = pick.id;
  rerenderSheet();
  try {
    const sourceUrl = pick.url || `https://www.youtube.com/playlist?list=${pick.id}`;
    const report = await api.post('/api/playlists/import/inspect', { source_input: sourceUrl, max_tracks: MAX_TRACKS });
    if (st !== cur) return;
    cur.reportCache.set(pick.id, report);
    applyPlaylistReport(cur, report, pick.title || '');
  } catch (err) {
    if (st === cur) cur.error = err.detail || 'Could not read that playlist.';
  } finally {
    if (st === cur) {
      cur.busy = false;
      if (cur.channel) cur.channel.loadingId = '';
      rerenderSheet();
    }
  }
}

async function commit() {
  if (!st || st.busy || st.step !== 'review') return;
  const tracks = (st.report.tracks || []).filter((t, i) => st.picked.has(i));
  if (!tracks.length) {
    st.error = 'Pick at least one track.';
    rerenderSheet();
    return;
  }
  const toCrate = st.dest === 'crate';
  const title = toCrate ? 'Crate' : (st.title.trim() || st.report.title || 'Imported from YouTube').slice(0, 200);
  const cid = state.auth.crateId;
  st.busy = true;
  st.error = '';
  rerenderSheet();
  try {
    const res = await api.queued(() => api.post('/api/playlists/import/commit', {
      title,
      description: toCrate ? '' : (st.report.description || '').slice(0, 5000),
      target_playlist_id: toCrate ? cid : null,
      tracks: tracks.map((t) => ({
        video_id: t.video_id,
        start_seconds: t.start_seconds ?? null,
        end_seconds: t.end_seconds ?? null,
      })),
    }));
    const added = (res.added_tracks || []).length;
    const skipped = (res.skipped || []).length;
    const tail = skipped ? ` · ${skipped} skipped` : '';
    closeSheet('done');
    refreshUndo();
    reloadDock().catch(() => {});
    if (toCrate) {
      if (state.playlists.has(Number(cid))) await loadPlaylist(cid, { force: true }).catch(() => {});
      if (state.route.name === 'home') refresh();
      toast.show(`Imported ${plural(added, 'track')} into your crate${tail}`, {
        action: { label: 'Open', run: () => update((s) => { s.ui.cratePanel = true; }, 'crate-panel') },
      });
    } else {
      await navigate(playlistUrl(res.playlist_id, res.title || title));
      toast.show(`Imported ${plural(added, 'track')}${tail}`);
    }
  } catch (err) {
    if (st) {
      st.busy = false;
      st.error = err.detail || 'The import did not go through.';
      rerenderSheet();
    }
  }
}

registerActions({
  'import-open': (el) => {
    const target = el.dataset.target || (state.route.name === 'home' && !(state.home && (state.home.playlists || []).length) ? 'new' : 'crate');
    openImport({ target });
  },
  'import-source': (el, e) => {
    if (st && e.type === 'input') {
      st.source = el.value;
      st.pendingTitle = '';
    }
  },
  'import-my-youtube': (el, e) => {
    if (e.type === 'change') useMyYouTube(el.value);
  },
  'import-inspect': (form) => {
    if (!st) return;
    const ta = form.querySelector('textarea[name="source"]');
    if (ta) st.source = ta.value;
    inspect();
  },
  'import-channel-filter': (el, e) => {
    if (!st || !st.channel || e.type !== 'input') return;
    st.channel.filter = el.value;
    rerenderSheet();
  },
  'import-channel-pick': (el) => {
    pickChannelPlaylist(el.dataset.ytPlaylistId);
  },
  'import-pick': (el, e) => {
    if (!st || e.type !== 'change') return;
    const i = Number(el.dataset.index);
    if (el.checked) st.picked.add(i);
    else st.picked.delete(i);
    rerenderSheet();
  },
  'import-pick-all': () => {
    if (!st || !st.report) return;
    st.picked = new Set((st.report.tracks || []).map((t, i) => (t.embeddable ? i : -1)).filter((i) => i >= 0));
    rerenderSheet();
  },
  'import-pick-none': () => {
    if (!st) return;
    st.picked = new Set();
    rerenderSheet();
  },
  'import-dest': (el, e) => {
    if (!st || e.type !== 'change' || !el.checked) return;
    st.dest = el.value === 'new' ? 'new' : 'crate';
    if (st.dest === 'new' && !st.title && st.report) st.title = st.report.title || '';
    rerenderSheet();
  },
  'import-title': (el, e) => {
    if (st && e.type === 'input') st.title = el.value;
  },
  'import-back': () => {
    if (!st || st.busy) return;
    st.error = '';
    if (st.step === 'review' && st.channel) {
      st.step = 'channel';
    } else {
      st.step = 'source';
      st.channel = null;
    }
    rerenderSheet();
  },
  'import-commit': () => commit(),
});

slots.register('import.open', (opts = {}) => {
  openImport(opts);
  return true;
});
