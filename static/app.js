/* ─────────────────────────────────────────────────────────────────────────────
   app.js — YouTube Playlist Downloader frontend logic
   ───────────────────────────────────────────────────────────────────────────── */

let _playlistInfo = null;
let _currentJobId = null;
let _eventSource = null;
let _sseRetryCount = 0;
let _sseRetryTimer = null;
const SSE_MAX_RETRIES = 10;
const SSE_RETRY_BASE_MS = 1500;

// ─── LocalStorage job persistence ─────────────────────────────────────────────
// Key used to persist the active job so a page reload can reconnect.
const LS_JOB_KEY = 'yt_active_job';
const JOB_TTL_MS = 6 * 60 * 60 * 1000;  // Don't restore jobs older than 6 h

function _saveActiveJob(jobId, videos, savePath) {
    try {
        localStorage.setItem(LS_JOB_KEY, JSON.stringify({
            jobId,
            // Only save what we need to rebuild the progress list on reload
            videos: (videos || []).map(v => ({
                id: v.id || '',
                title: v.title || '',
                thumbnail: v.thumbnail || '',
            })),
            savePath,
            ts: Date.now(),
        }));
    } catch (_) { /* quota exceeded or private browsing — ignore */ }
}

function _clearActiveJob() {
    try { localStorage.removeItem(LS_JOB_KEY); } catch (_) { }
}

// Called on DOMContentLoaded — tries to reconnect a job that was running
// before the page was reloaded / navigated away.
async function _restoreActiveJobIfRunning() {
    let stored;
    try {
        const raw = localStorage.getItem(LS_JOB_KEY);
        if (!raw) return;
        stored = JSON.parse(raw);
    } catch (_) { return; }

    if (!stored?.jobId) return;

    // Don't try to restore very old sessions
    if (Date.now() - (stored.ts || 0) > JOB_TTL_MS) {
        _clearActiveJob();
        return;
    }

    try {
        const resp = await fetch(`/api/job/${stored.jobId}`);
        if (!resp.ok) { _clearActiveJob(); return; }
        const snap = await resp.json();
        if (snap.error) { _clearActiveJob(); return; }

        // Job still alive on the server — restore the progress UI
        _currentJobId = stored.jobId;
        _sseRetryCount = 0;

        show('progress-section');
        hide('done-banner');
        hide('sse-reconnect-notice');

        // Build progress rows from stored video list (titles etc.)
        initProgressList(stored.videos || [], []);

        // Apply the current server state immediately
        applySnapshot(snap);

        if (snap.status === 'running' || snap.status === 'queued') {
            show('cancel-btn');
            // Show a subtle notice so the user knows we reconnected
            setReconnectNotice('↩ Reconnected to your ongoing download.');
            setTimeout(() => hide('sse-reconnect-notice'), 3000);
            startProgressStream(stored.jobId);
        } else {
            // Job already finished while we were away — show banner, clean up
            hide('cancel-btn');
            document.getElementById('download-btn').disabled = false;
            if (snap.status === 'done' || snap.status === 'cancelled') {
                showDoneBanner(snap);
            }
            _clearActiveJob();
        }
    } catch (e) {
        console.warn('[yt] Could not restore active job:', e);
        _clearActiveJob();
    }
}

// ─── Utility helpers ──────────────────────────────────────────────────────────

function show(id) { document.getElementById(id)?.classList.remove('hidden'); }
function hide(id) { document.getElementById(id)?.classList.add('hidden'); }
function setError(id, msg) {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = msg;
    el.classList.remove('hidden');
}
function clearError(id) {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = '';
    el.classList.add('hidden');
}
function setLoading(btnId, spinnerId, textId, loading, text = '') {
    const btn = document.getElementById(btnId);
    const spinner = document.getElementById(spinnerId);
    const textEl = document.getElementById(textId);
    if (btn) btn.disabled = loading;
    if (spinner) spinner.classList.toggle('hidden', !loading);
    if (textEl && text) textEl.textContent = text;
}

// ─── YouTube URL validation (client-side pre-check) ───────────────────────────

function isValidYouTubeUrl(url) {
    return /^https:\/\/(www\.)?(youtube\.com|youtu\.be)\//i.test(url.trim());
}

// ─── Step 1: Fetch Playlist Info ──────────────────────────────────────────────

async function fetchPlaylistInfo() {
    const urlInput = document.getElementById('playlist-url');
    const urlWrap = document.getElementById('url-input-wrap');
    const url = urlInput.value.trim();

    clearError('url-error');
    urlWrap.classList.remove('error');
    hide('playlist-section');
    hide('save-section');
    hide('controls-section');

    if (!url) {
        setError('url-error', 'Please paste a YouTube playlist URL.');
        urlWrap.classList.add('error');
        return;
    }
    if (!isValidYouTubeUrl(url)) {
        setError('url-error', 'Invalid URL. Only YouTube URLs (youtube.com or youtu.be) are accepted.');
        urlWrap.classList.add('error');
        return;
    }

    setLoading('fetch-btn', 'fetch-spinner', 'fetch-btn-text', true, 'Fetching...');

    try {
        const resp = await fetch('/api/fetch-info', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url }),
        });
        const data = await resp.json();

        if (!resp.ok || data.error) {
            setError('url-error', data.error || 'Failed to fetch playlist. Check the URL and try again.');
            urlWrap.classList.add('error');
            return;
        }

        _playlistInfo = data;
        renderPlaylistPreview(data);
        show('playlist-section');
        show('save-section');
        show('controls-section');

    } catch (err) {
        setError('url-error', 'Network error. Is the server running?');
        urlWrap.classList.add('error');
    } finally {
        setLoading('fetch-btn', 'fetch-spinner', 'fetch-btn-text', false, 'Fetch Playlist');
    }
}

// ─── Render Playlist Preview ──────────────────────────────────────────────────

function renderPlaylistPreview(data) {
    document.getElementById('playlist-meta').innerHTML = `
    <span class="playlist-title">${escHtml(data.title || 'Playlist')}</span>
    <span class="playlist-count">${data.count} video${data.count !== 1 ? 's' : ''}</span>
    ${data.uploader ? `<span class="playlist-uploader">by ${escHtml(data.uploader)}</span>` : ''}
  `;

    const grid = document.getElementById('video-grid');
    grid.innerHTML = '';
    (data.videos || []).forEach((v, i) => {
        const thumb = document.createElement('div');
        thumb.className = 'video-thumb';
        thumb.title = v.title || '';
        thumb.innerHTML = `
      <img
        src="${escHtml(v.thumbnail || '')}"
        alt="${escHtml(v.title || 'Video ' + (i + 1))}"
        loading="lazy"
        onerror="this.style.display='none'"
      />
      <div class="video-thumb-title">${escHtml(v.title || 'Video ' + (i + 1))}</div>
    `;
        grid.appendChild(thumb);
    });
}

// ─── Step 2: Browse for Save Folder ──────────────────────────────────────────

async function browseFolder() {
    const btn = document.getElementById('browse-btn');
    btn.disabled = true;
    btn.textContent = 'Opening...';

    try {
        const resp = await fetch('/api/browse', { method: 'POST' });
        const data = await resp.json();
        if (data.error) {
            setError('path-error', data.error);
            return;
        }
        if (data.path) {
            document.getElementById('save-path').value = data.path;
            clearError('path-error');
            await checkArchive(data.path);
        }
    } catch (err) {
        setError('path-error', 'Could not open folder dialog.');
    } finally {
        btn.disabled = false;
        btn.innerHTML = `
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="16" height="16">
        <rect x="2" y="7" width="20" height="14" rx="2"/>
        <path d="M16 7V5a2 2 0 0 0-2-2h-4a2 2 0 0 0-2 2v2"/>
      </svg>
      Browse`;
    }
}

// ─── Check archive / resume detection ────────────────────────────────────────

let _archiveCount = 0;

async function checkArchive(savePath) {
    if (!savePath) {
        hide('resume-notice');
        _archiveCount = 0;
        return;
    }
    try {
        const resp = await fetch('/api/check-archive', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ save_path: savePath }),
        });
        const data = await resp.json();
        _archiveCount = data.count || 0;
        if (data.exists && _archiveCount > 0) {
            document.getElementById('resume-count').textContent = _archiveCount;
            show('resume-notice');
            document.getElementById('download-btn').innerHTML = `
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" width="18" height="18">
                  <polygon points="5 3 19 12 5 21 5 3"/>
                </svg>
                Resume Download`;
        } else {
            hide('resume-notice');
            _archiveCount = 0;
            document.getElementById('download-btn').innerHTML = `
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" width="18" height="18">
                  <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>
                  <polyline points="7 10 12 15 17 10"/>
                  <line x1="12" y1="15" x2="12" y2="3"/>
                </svg>
                Start Download`;
        }
    } catch (_) {
        hide('resume-notice');
        _archiveCount = 0;
    }
}

// ─── Step 3: Start Download ───────────────────────────────────────────────────

async function startDownload() {
    clearError('path-error');
    const pathWrap = document.getElementById('path-input-wrap');
    pathWrap.classList.remove('error');

    const url = document.getElementById('playlist-url').value.trim();
    const savePath = document.getElementById('save-path').value.trim();

    if (!savePath) {
        setError('path-error', 'Please choose a save folder.');
        pathWrap.classList.add('error');
        return;
    }
    if (!_playlistInfo || !_playlistInfo.videos?.length) {
        setError('url-error', 'No playlist loaded. Fetch a playlist first.');
        return;
    }

    const btn = document.getElementById('download-btn');
    btn.disabled = true;

    try {
        const resp = await fetch('/api/download', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                url,
                save_path: savePath,
                videos: _playlistInfo.videos,
            }),
        });
        const data = await resp.json();

        if (!resp.ok || data.error) {
            setError('path-error', data.error || 'Failed to start download.');
            pathWrap.classList.add('error');
            btn.disabled = false;
            return;
        }

        _currentJobId = data.job_id;
        _sseRetryCount = 0;

        // Persist job so a page reload can reconnect
        _saveActiveJob(data.job_id, _playlistInfo.videos, savePath);

        show('progress-section');
        show('cancel-btn');
        hide('filter-bar');   // Hide filters while running
        hide('done-banner');
        hide('sse-reconnect-notice');
        setFilter('all');     // Reset filter to all
        const preSkippedIds = (_archiveCount > 0 && _playlistInfo)
            ? _playlistInfo.videos.slice(0, _archiveCount).map(v => v.id)
            : [];
        initProgressList(_playlistInfo.videos, preSkippedIds);
        startProgressStream(_currentJobId);

    } catch (err) {
        setError('path-error', 'Network error. Is the server running?');
        btn.disabled = false;
    }
}

// ─── Cancel Download ──────────────────────────────────────────────────────────

async function cancelDownload() {
    if (!_currentJobId) return;
    try {
        await fetch(`/api/cancel/${_currentJobId}`, { method: 'POST' });
    } catch (_) { }
    hide('cancel-btn');
    _clearActiveJob();
}

// ─── Retry a failed video ─────────────────────────────────────────────────────

async function retryVideo(videoIndex) {
    if (!_currentJobId) return;

    const btn = document.getElementById(`vpretry-${videoIndex}`);
    if (btn) {
        btn.disabled = true;
        btn.textContent = '↻ Retrying…';
    }

    try {
        const resp = await fetch(`/api/retry/${_currentJobId}/${videoIndex}`, { method: 'POST' });
        const data = await resp.json();
        if (!resp.ok || data.error) {
            console.error('Retry error:', data.error);
            if (btn) { btn.disabled = false; btn.textContent = '↻ Retry'; }
            return;
        }
        hide('done-banner');
        show('cancel-btn');
        hide('sse-reconnect-notice');
        if (!_eventSource || _eventSource.readyState === EventSource.CLOSED) {
            _sseRetryCount = 0;
            startProgressStream(_currentJobId);
        }
    } catch (err) {
        console.error('Retry network error:', err);
        if (btn) { btn.disabled = false; btn.textContent = '↻ Retry'; }
    }
}

// ─── Progress Panel ───────────────────────────────────────────────────────────

function initProgressList(videos, preSkippedIds) {
    const skipped = new Set(preSkippedIds || []);
    const list = document.getElementById('video-progress-list');
    list.innerHTML = '';
    videos.forEach((v, i) => {
        const isSkipped = skipped.has(v.id);
        const row = document.createElement('div');
        row.className = isSkipped ? 'vprow status-done' : 'vprow status-queued';
        row.id = `vprow-${i}`;
        row.innerHTML = `
      <div class="vprow-header">
        <span class="vprow-title">${escHtml(v.title || 'Video ' + (i + 1))}</span>
        <span class="vprow-status-icon" id="vpicon-${i}">${isSkipped ? '✅' : '⏳'}</span>
      </div>
      <div class="vprow-meta" id="vpmeta-${i}">${isSkipped ? 'Already downloaded (skipped)' : 'Queued'}</div>
      <div class="vprow-track"><div class="vprow-fill" id="vpbar-${i}" style="width:${isSkipped ? 100 : 0}%"></div></div>
    `;
        list.appendChild(row);
    });
}

function updateProgressRow(video) {
    const i = video.index;
    const row = document.getElementById(`vprow-${i}`);
    const icon = document.getElementById(`vpicon-${i}`);
    const meta = document.getElementById(`vpmeta-${i}`);
    const bar = document.getElementById(`vpbar-${i}`);
    if (!row) return;

    // Remove stale retry button when status leaves error
    if (video.status !== 'error') {
        const oldBtn = document.getElementById(`vpretry-${i}`);
        if (oldBtn) oldBtn.remove();
    }

    const statusMap = {
        queued: { cls: 'status-queued', icon: '⏳', metaFn: () => 'Queued' },
        downloading: { cls: 'status-downloading', icon: '⬇️', metaFn: () => `${video.percent}%${video.speed ? ' · ' + video.speed : ''}${video.eta ? ' · ETA ' + video.eta : ''}` },
        merging: { cls: 'status-merging', icon: '🔄', metaFn: () => 'Merging audio + video…' },
        done: { cls: 'status-done', icon: '✅', metaFn: () => 'Done' },
        error: { cls: 'status-error', icon: '❌', metaFn: () => video.error ? `Error: ${video.error}` : 'Download failed' },
        skipped: { cls: 'status-done', icon: '⏭️', metaFn: () => 'Already downloaded (skipped)' },
    };

    const s = statusMap[video.status] || statusMap.queued;
    row.className = `vprow ${s.cls}`;
    icon.textContent = s.icon;
    meta.textContent = s.metaFn();
    bar.style.width = `${video.percent || 0}%`;

    // Inject Retry button for error rows
    if (video.status === 'error' && !document.getElementById(`vpretry-${i}`)) {
        const retryBtn = document.createElement('button');
        retryBtn.id = `vpretry-${i}`;
        retryBtn.className = 'btn-retry';
        retryBtn.textContent = '↻ Retry';
        retryBtn.onclick = () => retryVideo(i);
        row.appendChild(retryBtn);
    }

    // Apply current filter visibility
    applyFilterToRow(row, video.status);
}

// ─── Filter Logic ─────────────────────────────────────────────────────────────

let _currentFilter = 'all';

function setFilter(filterType) {
    _currentFilter = filterType;
    document.querySelectorAll('.filter-btn').forEach(b => {
        b.classList.toggle('active', b.dataset.filter === filterType);
    });

    const list = document.getElementById('video-progress-list');
    if (!list) return;

    Array.from(list.children).forEach(row => {
        // We can determine the status from the classList
        let status = 'queued';
        if (row.classList.contains('status-done')) status = 'done'; // handles 'skipped' too
        else if (row.classList.contains('status-error')) status = 'error';
        else if (row.classList.contains('status-downloading')) status = 'downloading';
        else if (row.classList.contains('status-merging')) status = 'merging';

        applyFilterToRow(row, status);
    });
}

function applyFilterToRow(row, status) {
    if (_currentFilter === 'all') {
        row.style.display = 'block';
    } else if (_currentFilter === 'done') {
        row.style.display = (status === 'done' || status === 'skipped') ? 'block' : 'none';
    } else if (_currentFilter === 'error') {
        row.style.display = (status === 'error') ? 'block' : 'none';
    } else if (_currentFilter === 'pending') {
        row.style.display = (status === 'queued' || status === 'downloading' || status === 'merging') ? 'block' : 'none';
    }
}

function sortFailedVideosToTop() {
    const list = document.getElementById('video-progress-list');
    if (!list) return;

    const rows = Array.from(list.children);
    rows.sort((a, b) => {
        const aFailed = a.classList.contains('status-error');
        const bFailed = b.classList.contains('status-error');
        if (aFailed && !bFailed) return -1;
        if (!aFailed && bFailed) return 1;

        // Secondary sort by ID to keep original order
        const aId = parseInt(a.id.split('-')[1]);
        const bId = parseInt(b.id.split('-')[1]);
        return aId - bId;
    });

    // Re-append in sorted order
    rows.forEach(row => list.appendChild(row));
}

// ─── Apply a job snapshot to the progress UI ──────────────────────────────────

function applySnapshot(data) {
    if (!data || !data.videos) return;

    const pct = data.overall_percent || 0;
    const bar = document.getElementById('overall-bar');
    if (bar) bar.style.width = `${pct}%`;

    const label = document.getElementById('overall-label');
    if (label) {
        if (data.status === 'running') label.textContent = `Downloading… ${pct}%`;
        else if (data.status === 'done') label.textContent = 'Complete!';
        else if (data.status === 'cancelled') label.textContent = 'Cancelled.';
        else label.textContent = `${pct}%`;
    }

    const count = document.getElementById('overall-count');
    if (count) count.textContent = `${data.completed_count} / ${data.total_count}`;

    (data.videos || []).forEach(updateProgressRow);

    if (data.status === 'done' || data.status === 'cancelled') {
        _closeSse();
        hide('cancel-btn');
        document.getElementById('download-btn').disabled = false;

        // Show filter bar and sort failed to top
        show('filter-bar');
        sortFailedVideosToTop();

        showDoneBanner(data);
        _clearActiveJob();   // Job is terminal — wipe persisted state
    }
}

// ─── SSE Stream with auto-reconnect ──────────────────────────────────────────

function _closeSse() {
    if (_eventSource) {
        _eventSource.close();
        _eventSource = null;
    }
    clearTimeout(_sseRetryTimer);
    _sseRetryTimer = null;
}

function startProgressStream(jobId) {
    _closeSse();

    _eventSource = new EventSource(`/api/progress/${jobId}`);

    _eventSource.onopen = () => {
        _sseRetryCount = 0;
        hide('sse-reconnect-notice');
    };

    _eventSource.onmessage = (e) => {
        let data;
        try { data = JSON.parse(e.data); } catch (_) { return; }
        if (data.error) { console.error('SSE error payload:', data.error); return; }

        _sseRetryCount = 0;
        hide('sse-reconnect-notice');
        applySnapshot(data);

        if (data.status === 'done' || data.status === 'cancelled') {
            _closeSse();
        }
    };

    _eventSource.onerror = () => {
        if (_eventSource) { _eventSource.close(); _eventSource = null; }

        if (_sseRetryCount >= SSE_MAX_RETRIES) {
            setReconnectNotice('Lost connection. Refresh the page — your download is still running in the background.');
            document.getElementById('download-btn').disabled = false;
            hide('cancel-btn');
            return;
        }

        const delay = Math.min(SSE_RETRY_BASE_MS * Math.pow(1.5, _sseRetryCount), 20000);
        _sseRetryCount++;
        setReconnectNotice(`Connection lost. Reconnecting… (attempt ${_sseRetryCount}/${SSE_MAX_RETRIES})`);

        _sseRetryTimer = setTimeout(async () => {
            try {
                const resp = await fetch(`/api/job/${jobId}`);
                if (resp.ok) {
                    const snap = await resp.json();
                    if (!snap.error) applySnapshot(snap);
                    if (snap.status === 'running' || snap.status === 'queued') {
                        startProgressStream(jobId);
                        return;
                    }
                    hide('sse-reconnect-notice');
                    hide('cancel-btn');
                    document.getElementById('download-btn').disabled = false;
                    return;
                }
            } catch (_) { }
            startProgressStream(jobId);
        }, delay);
    };
}

function setReconnectNotice(msg) {
    const text = document.getElementById('sse-reconnect-text');
    if (text) text.textContent = msg;
    show('sse-reconnect-notice');
}

function showDoneBanner(data) {
    const errors = (data.videos || []).filter(v => v.status === 'error').length;
    const done = (data.videos || []).filter(v => v.status === 'done').length;
    const skipped = (data.videos || []).filter(v => v.status === 'skipped').length;
    const total = data.total_count || 0;

    const title = data.status === 'cancelled' ? 'Download Cancelled' : '🎉 All Done!';
    let subtitle = '';
    if (data.status === 'cancelled') {
        subtitle = `Downloaded ${done} of ${total} video(s) before cancellation.`;
    } else if (errors > 0) {
        subtitle = `${done} downloaded, ${skipped} skipped, ${errors} failed — use the ↻ Retry button on failed rows.`;
    } else if (skipped > 0) {
        subtitle = `${done} new video(s) downloaded. ${skipped} already had — skipped. 🚀`;
    } else {
        subtitle = `All ${total} video(s) downloaded successfully at highest HD quality.`;
    }

    document.getElementById('done-title').textContent = title;
    document.getElementById('done-subtitle').textContent = subtitle;
    show('done-banner');
}

// ─── HTML escape ──────────────────────────────────────────────────────────────

function escHtml(str) {
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

// ─── Cookie / Age-restriction status badge ────────────────────────────────────

async function loadCookieStatus() {
    try {
        const resp = await fetch('/api/cookie-status');
        if (!resp.ok) return;
        const data = await resp.json();
        const el = document.getElementById('cookie-status');
        if (!el) return;
        if (data.browser) {
            const name = data.browser.charAt(0).toUpperCase() + data.browser.slice(1);
            el.innerHTML = `<span class="cookie-ok">🍪 Using <strong>${name}</strong> cookies — age-restricted videos supported</span>`;
        } else {
            el.innerHTML = `<span class="cookie-warn">⚠️ No browser found — age-restricted videos may fail. Log in to YouTube in Chrome or Edge first.</span>`;
        }
        el.style.display = 'block';
    } catch (_) { /* server not ready yet — ignore */ }
}

// ─── DOMContentLoaded ─────────────────────────────────────────────────────────

document.addEventListener('DOMContentLoaded', () => {
    // Keyboard shortcuts
    document.getElementById('playlist-url')?.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') fetchPlaylistInfo();
    });
    document.getElementById('save-path')?.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') startDownload();
    });

    // Archive check debounce for manual path typing
    let _archiveDebounce = null;
    document.getElementById('save-path')?.addEventListener('input', (e) => {
        clearTimeout(_archiveDebounce);
        _archiveDebounce = setTimeout(() => checkArchive(e.target.value.trim()), 600);
    });

    // Show cookie/age-restriction status badge
    loadCookieStatus();

    // ── Try to restore an active job from a previous page load ──
    _restoreActiveJobIfRunning();
});

