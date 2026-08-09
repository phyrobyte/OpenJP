import { attachHls, destroyHls } from './modules/hls-player.js';

const $ = (id) => document.getElementById(id);

// Clean inline speaker icons (currentColor) — no emoji.
const ICON_VOL = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 9v6h4l5 4V5L8 9H4z"/><path d="M16.5 8.5a5 5 0 0 1 0 7"/></svg>';
const ICON_MUTED = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 9v6h4l5 4V5L8 9H4z"/><path d="M22 9l-6 6M16 9l6 6"/></svg>';

const state = {
  manifest: null,
  appState: null,
  config: null,
  sources: [],
  torrents: [],
  candidates: [],
  candidateScan: null,
  sourceSearchResults: [],
  onDemandSearchResults: [],
  onDemandSelection: null,
  onDemandCandidates: [],
  onDemandPreviewId: '',
  health: null,
  system: null,
  auth: null,
  dictionaries: [],
  storagePlan: null,
  learningSummary: null,
  onboarding: null,
  onboardingStep: 'learning',
  srsSummary: null,
  srsQueue: null,
  srsDueByLemma: {},
  reviewSession: null,
  onboardingPlayback: null,
  series: [],
  episodes: [],
  selectedSeries: null,
  selectedEpisode: null,
  detailTab: 'overview',
  episodeView: localStorage.getItem('animepi_episode_view') || 'list',
  cues: [],
  cues2: [],
  tokens: [],
  tokens2: [],
  activeCue: -1,
  activeCue2: -1,
  primaryKey: '',
  secondaryKey: '',
  dictContext: null,
  runtimeOffsetMs: 0,
  secondaryOffsetMs: 0,
  subtitleSyncStatus: '',
  autoNext: false,
  captionsOn: true,
  wordEventBuffer: [],
  lastExposureKey: '',
  lastProgressAt: 0,
  learningMode: 'watch',
  studyPausedCue: -1,
  subtitleSync: null,
  subtitleSyncTimer: null,
  subtitleRevision: '',
  episodePlan: { primers: [], echoes: [] },
  echoIndex: 0,
  mediaPromises: new Map(),
  mediaCapabilityPromises: new Map(),
  warmedMedia: new Set(),
  conversionRequests: new Set(),
  transcriptUserScrollUntil: 0,
  watchRoom: null,
  watchPollTimer: null,
  watchBroadcastTimer: null,
  watchBroadcastMedia: false,
  watchApplying: false,
  watchMediaLoading: false,
  watchCorrectionTimer: null,
  watchAppliedRevision: 0,
  watchNeedsGesture: false,
  sourceProgressTimer: null,
  hls: null,
  jpLayerErrorShown: false,
};

const LIBRARY_SHELL_CACHE_KEY = 'animepi_library_shell_v1';
const RECENT_PROGRESS_CACHE_PREFIX = 'animepi_recent_progress_v1:';
const WATCH_ROOM_CACHE_KEY = 'animepi_watch_room_v1';
const ONBOARDING_STEPS = ['learning', 'playback', 'subtitles', 'dictionary', 'ready'];
const ONBOARDING_TITLES = {
  learning: 'Learning setup', playback: 'Playback check', subtitles: 'Subtitle setup',
  dictionary: 'Dictionary check', ready: 'Ready to watch',
};

function mediaUrl(path, version = '') {
  const url = '/media/' + path.split('/').map(encodeURIComponent).join('/');
  return version ? `${url}?v=${encodeURIComponent(version)}` : url;
}

function playbackUrl(path, version = '') {
  if (!path) return '';
  const url = path.startsWith('/') ? path : mediaUrl(path);
  return version ? `${url}${url.includes('?') ? '&' : '?'}v=${encodeURIComponent(version)}` : url;
}

function applyManifest(manifest) {
  state.manifest = manifest;
  const flat = flatten(manifest);
  state.series = flat.series;
  state.episodes = flat.episodes;
}

function restoreCachedLibraryShell() {
  try {
    const cached = JSON.parse(localStorage.getItem(LIBRARY_SHELL_CACHE_KEY) || 'null');
    if (!cached?.manifest?.series || !cached?.metadata) return false;
    applyManifest(cached.manifest);
    const profileId = String(state.auth?.user?.profile_id || '');
    const recent = profileId
      ? JSON.parse(localStorage.getItem(RECENT_PROGRESS_CACHE_PREFIX + profileId) || 'null')
      : null;
    const cachedProfile = profileId ? { id: profileId, progress: recent?.progress || {} } : null;
    state.appState = {
      settings: {}, profiles: cachedProfile ? { [profileId]: cachedProfile } : {}, metadata: cached.metadata,
    };
    return true;
  } catch (_) {
    return false;
  }
}

function cacheRecentProgress() {
  const profileId = String(state.auth?.user?.profile_id || '');
  if (!profileId) return;
  const progress = Object.fromEntries(
    Object.entries(profile().progress || {})
      .filter(([, item]) => item && typeof item === 'object')
      .sort((a, b) => Number(b[1].updated || 0) - Number(a[1].updated || 0))
      .slice(0, 10),
  );
  try {
    localStorage.setItem(RECENT_PROGRESS_CACHE_PREFIX + profileId, JSON.stringify({ progress }));
  } catch (_) {}
}

function cacheLibraryShell() {
  if (!state.manifest || !state.appState?.metadata) return;
  try {
    localStorage.setItem(LIBRARY_SHELL_CACHE_KEY, JSON.stringify({
      manifest: state.manifest, metadata: state.appState.metadata,
    }));
  } catch (_) {}
  cacheRecentProgress();
}

function supportsDeviceCandidate(playback) {
  if (playback?.video_codec !== 'hevc' || playback?.codec_tag !== 'hvc1') return false;
  const player = $('player');
  return Boolean(
    player?.canPlayType?.('video/mp4; codecs="hvc1"')
    || player?.canPlayType?.('video/mp4; codecs="hev1"')
  );
}

function hevcMime(playback = {}) {
  return `video/mp4; codecs="${playback.codec_string || 'hvc1'}"`;
}

async function probeHevcCapability(playback = {}) {
  const mime = hevcMime(playback);
  let promise = state.mediaCapabilityPromises.get(mime);
  if (promise) return promise;
  promise = (async () => {
    const native = $('player')?.canPlayType?.(mime) || '';
    const mse = Boolean(window.MediaSource?.isTypeSupported?.(mime));
    let mediaCapabilities = null;
    if (navigator.mediaCapabilities?.decodingInfo) {
      try {
        mediaCapabilities = await navigator.mediaCapabilities.decodingInfo({
          type: 'file',
          video: {
            contentType: mime,
            width: Number(playback.width || 1920), height: Number(playback.height || 1080),
            bitrate: Number(playback.bit_rate || 3_000_000), framerate: 24,
          },
        });
      } catch (_) {}
    }
    let webCodecs = false;
    if (window.VideoDecoder?.isConfigSupported) {
      try {
        const result = await VideoDecoder.isConfigSupported({
          codec: playback.codec_string || 'hvc1.1.6.L120.B0',
          codedWidth: Number(playback.width || 1920), codedHeight: Number(playback.height || 1080),
        });
        webCodecs = Boolean(result?.supported);
      } catch (_) {}
    }
    return {
      mime, native, mse, webCodecs,
      mediaCapabilities: mediaCapabilities ? {
        supported: Boolean(mediaCapabilities.supported),
        smooth: Boolean(mediaCapabilities.smooth),
        powerEfficient: Boolean(mediaCapabilities.powerEfficient),
      } : null,
      direct: Boolean(native) || Boolean(mediaCapabilities?.supported),
    };
  })();
  state.mediaCapabilityPromises.set(mime, promise);
  return promise;
}

async function runPlaybackLab() {
  const button = $('runPlaybackLabBtn');
  const results = $('playbackLabResults');
  button.disabled = true;
  results.innerHTML = '<div class="empty">Checking this device...</div>';
  const profiles = [
    { label: 'HEVC Main', profile: 'Main 8-bit · Level 4', codec_string: 'hvc1.1.6.L120.B0', pixel_format: 'yuv420p' },
    { label: 'HEVC Main10', profile: 'Main10 · Level 4', codec_string: 'hvc1.2.4.L120.B0', pixel_format: 'yuv420p10le' },
    { label: 'HEVC Main10 L5', profile: 'Main10 · Level 5', codec_string: 'hvc1.2.4.L150.B0', pixel_format: 'yuv420p10le' },
  ];
  try {
    const checks = await Promise.all(profiles.map(async item => ({
      ...item,
      check: await probeHevcCapability({ ...item, width: 1920, height: 1080, bit_rate: 3_000_000 }),
    })));
    results.innerHTML = checks.map(item => {
      const supported = item.check.direct;
      const detail = [
        `Video ${item.check.native || 'no'}`,
        `MSE ${item.check.mse ? 'yes' : 'no'}`,
        `WebCodecs ${item.check.webCodecs ? 'yes' : 'no'}`,
        item.check.mediaCapabilities ? `Smooth ${item.check.mediaCapabilities.smooth ? 'yes' : 'no'}` : '',
      ].filter(Boolean).join(' · ');
      return `<div class="stat"><strong>${supported ? 'Direct play' : 'Fallback needed'}</strong><span>${escapeHtml(item.label)}</span><small>${escapeHtml(item.profile)}<br>${escapeHtml(detail)}</small></div>`;
    }).join('');
  } catch (error) {
    results.innerHTML = `<div class="empty">${escapeHtml(error.message)}</div>`;
  } finally {
    button.disabled = false;
  }
}

function candidateFailureKey(path, version = '') {
  return `animepi_decode_failed:${path}:${version}`;
}

function candidateFailureRemembered(path, version = '') {
  try { return localStorage.getItem(candidateFailureKey(path, version)) === '1'; }
  catch (_) { return false; }
}

function rememberCandidateFailure(path, version = '') {
  try { localStorage.setItem(candidateFailureKey(path, version), '1'); }
  catch (_) {}
}

async function warmMediaBytes(path, version = '') {
  if (!path || navigator.connection?.saveData) return;
  const key = `${path}:${version}`;
  if (state.warmedMedia.has(key)) return;
  state.warmedMedia.add(key);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 8000);
  try {
    const response = await fetch(playbackUrl(path, version), {
      headers: { Range: 'bytes=0-524287' }, cache: 'force-cache',
      credentials: 'same-origin', signal: controller.signal,
    });
    if (response.ok) await response.arrayBuffer();
  } catch (_) {
    state.warmedMedia.delete(key);
  } finally {
    clearTimeout(timer);
  }
}

function resolveEpisodeMedia(ep, warm = false) {
  let promise = state.mediaPromises.get(ep.video);
  if (!promise) {
    promise = api(`/api/media/status?video=${encodeURIComponent(ep.video)}`).then(result => {
      ep.playback = result.playback || {};
      ep.browser_video = result.browser_video || '';
      ep.candidate_video = result.candidate_video || '';
      ep.candidate_playback = result.candidate_playback || {};
      ep.direct_play = result.direct_play || null;
      ep.device_playback = false;
      ep.media_version = result.media_version || '';
      return result;
    }).catch(error => {
      state.mediaPromises.delete(ep.video);
      throw error;
    });
    state.mediaPromises.set(ep.video, promise);
  }
  if (warm) promise.then(result => {
    const path = result.browser_video || result.candidate_video || result.direct_play?.url;
    if (path) warmMediaBytes(path, result.media_version);
  }).catch(() => {});
  return promise;
}

async function api(path, opts = {}) {
  const headers = Object.assign({}, opts.headers || {});
  const res = await fetch(path, { ...opts, headers });
  const text = await res.text();
  let data;
  try { data = JSON.parse(text); } catch { data = text; }
  if (res.status === 401 && path !== '/api/auth/login') showAuthGate(false);
  if (!res.ok) throw new Error(data.error || data || `HTTP ${res.status}`);
  return data;
}

function post(path, body = {}) {
  return api(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

function showToast(message) {
  const toast = $('toast');
  toast.textContent = message;
  toast.classList.add('active');
  setTimeout(() => toast.classList.remove('active'), 5200);
}

function seriesSlug(title) {
  const ascii = String(title || '').normalize('NFKD').toLowerCase()
    .replace(/[\u0300-\u036f]/g, '').replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
  return ascii || String(title || '').trim().toLowerCase().replace(/\s+/g, '-');
}

function routePath(name) {
  if (name === 'detail' && state.selectedSeries) return `/watch/${seriesSlug(seriesDisplayTitle(state.selectedSeries))}`;
  if (name === 'player' && state.selectedEpisode) {
    return `/watch/${seriesSlug(seriesDisplayTitle(state.selectedEpisode.title))}/${epLabel(state.selectedEpisode).toLowerCase()}`;
  }
  if (name === 'learning') return '/learn/report';
  if (name === 'onboarding') return '/onboarding';
  if (name === 'sources') {
    const section = document.querySelector('.source-tab.active')?.dataset.sourceTab || 'on-demand';
    return `/sources/${section}`;
  }
  if (name === 'settings') {
    const section = document.querySelector('.settings-tab.active')?.dataset.settingsTab || 'accounts';
    return `/settings/${section}`;
  }
  return '/library';
}

function updateRouteLocation(name, historyMode = 'push') {
  if (historyMode === 'none') return;
  const path = routePath(name);
  if (window.location.pathname === path) return;
  const method = historyMode === 'replace' ? 'replaceState' : 'pushState';
  window.history[method]({ animepi: true }, '', path);
}

function updateDocumentTitle(name) {
  if (name === 'player' && state.selectedEpisode) {
    document.title = `${epLabel(state.selectedEpisode)} - ${seriesDisplayTitle(state.selectedEpisode.title)} - AnimePi`;
  } else if (name === 'detail' && state.selectedSeries) {
    document.title = `${seriesDisplayTitle(state.selectedSeries)} - AnimePi`;
  } else if (name === 'learning') document.title = 'Learning report - AnimePi';
  else if (name === 'onboarding') document.title = 'Setup - AnimePi';
  else if (name === 'sources') document.title = 'Sources - AnimePi';
  else if (name === 'settings') document.title = 'Settings - AnimePi';
  else document.title = 'AnimePi';
}

function route(name, options = {}) {
  // Leaving the player: stop playback so audio doesn't keep going in the background.
  if (name !== 'player') {
    const p = $('player');
    if (p && !p.paused) p.pause();
    exitSidecarTheater();
  }
  document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));
  const view = $(`${name}View`);
  if (view) view.classList.add('active');
  document.body.classList.toggle('player-active', name === 'player');
  document.querySelectorAll('.nav-pill').forEach(btn => btn.classList.toggle('active', btn.dataset.route === name));
  if (name !== 'sources' && state.sourceProgressTimer) {
    clearInterval(state.sourceProgressTimer);
    state.sourceProgressTimer = null;
  }
  if (name !== 'player') window.scrollTo({ top: 0, behavior: 'auto' });
  updateRouteLocation(name, options.historyMode || 'push');
  updateDocumentTitle(name);
}

function colors(title) {
  let h = 0;
  for (const ch of title) h = (h * 31 + ch.charCodeAt(0)) % 360;
  return `linear-gradient(145deg, hsl(${h} 48% 28%), hsl(${(h + 55) % 360} 52% 18%) 55%, hsl(${(h + 170) % 360} 45% 24%))`;
}

function epLabel(ep) {
  return `S${String(ep.season || 1).padStart(2, '0')}E${String(ep.episode || '?').padStart(2, '0')}`;
}

function profile() {
  return Object.values(state.appState?.profiles || {})[0] || {};
}

function settings() {
  return Object.assign({}, state.appState?.settings || {}, profile().settings || {});
}

function metadata(title) {
  return state.appState?.metadata?.[title] || {};
}

function seriesDisplayTitle(seriesOrTitle) {
  const title = typeof seriesOrTitle === 'string' ? seriesOrTitle : seriesOrTitle?.title || '';
  const meta = metadata(title);
  return meta.title || meta.english || title;
}

function seriesSearchText(series) {
  const meta = metadata(series.title);
  return [series.title, meta.title, meta.english, meta.romaji, meta.native]
    .filter(Boolean).join(' ').toLowerCase();
}

function visibleLibrarySeries() {
  const hidden = new Set((settings().hidden_series || []).map(title => title.toLowerCase()));
  if (settings().show_library_extras) return state.series.filter(series => !hidden.has(series.title.toLowerCase()));
  const extra = /(?:\brecap\b|\bncop\b|\bnced\b|\bopening\b|\bending\b|\bova\b|\bspecials?\b)/i;
  const preferred = new Map();
  for (const series of state.series) {
    if (hidden.has(series.title.toLowerCase()) || extra.test(series.title)) continue;
    const identity = metadata(series.title).id;
    const key = identity ? `id:${identity}` : `title:${series.title.toLowerCase()}`;
    const current = preferred.get(key);
    if (!current || series.episodes.length > current.episodes.length) preferred.set(key, series);
  }
  return [...preferred.values()];
}

function flatten(manifest) {
  const series = (manifest.series || []).map(s => {
    const episodes = [];
    for (const season of s.seasons || []) {
      for (const ep of season.episodes || []) {
        episodes.push({ ...ep, title: s.title, season: season.season || ep.season || 1 });
      }
    }
    episodes.sort((a, b) => a.season - b.season || a.episode - b.episode);
    return { ...s, episodes };
  }).sort((a, b) => a.title.localeCompare(b.title));
  return { series, episodes: series.flatMap(s => s.episodes) };
}

function subKeys(ep) {
  return Object.keys(ep.subs || {}).filter(k => ep.subs[k]);
}

function trackFor(ep, key) {
  const path = ep?.subs?.[key];
  return (ep?.subtitle_tracks || []).find(t => t.key === key || t.path === path) || null;
}

// What the file actually contains, not what its name claims.
function trackLanguage(ep, key) {
  const track = trackFor(ep, key);
  return track?.detected_language || track?.language
    || (key.startsWith('ja') ? 'ja' : key.startsWith('en') ? 'en' : 'und');
}

function trackIsDialogue(ep, key) {
  return (trackFor(ep, key)?.role || 'dialogue') === 'dialogue';
}

const LANGUAGE_NAMES = { ja: 'JP', en: 'EN', es: 'ES', pt: 'PT', fr: 'FR', de: 'DE', und: '?' };

function subLabel(key, ep) {
  if (!ep) {
    const n = key.match(/\d+$/)?.[0] || '';
    if (key === 'ja') return 'JP ruby';
    if (/^ja\d+$/.test(key)) return n === '2' ? 'JP clean' : `JP alt ${n}`;
    if (key === 'en') return 'EN';
    if (/^en\d+$/.test(key)) return `EN alt ${n}`;
    return key.toUpperCase();
  }
  // Label by detected language and role so a Spanish or signs-only track is
  // never presented as if it were readable English dialogue.
  const language = LANGUAGE_NAMES[trackLanguage(ep, key)] || trackLanguage(ep, key).toUpperCase();
  const track = trackFor(ep, key);
  const role = track?.role || 'dialogue';
  const suffix = role === 'signs' ? ' signs' : role === 'songs' ? ' songs' : '';
  const alt = key.match(/\d+$/)?.[0];
  return `${language}${suffix}${alt && !suffix ? ` alt ${alt}` : ''}`;
}

function bestSubKey(ep) {
  const pref = settings().default_subtitle || 'ja';
  return pickTrack(ep, pref === 'any' ? 'ja' : pref) || subKeys(ep)[0];
}

// Rank candidate tracks for a language by what they actually contain.
// Dialogue always beats a signs/songs track, and a track whose text is in the
// requested language beats one merely labelled that way.
function pickTrack(ep, language, exclude = '') {
  const scored = subKeys(ep)
    .filter(key => key !== exclude)
    .map(key => {
      const detected = trackLanguage(ep, key);
      const dialogue = trackIsDialogue(ep, key);
      let score = 0;
      if (detected === language) score += 100;
      if (dialogue) score += 50;
      // Prefer the plain key over numbered alternates, all else equal.
      if (!/\d+$/.test(key)) score += 5;
      return { key, score, detected, dialogue };
    })
    .filter(item => item.score >= 100 || (language === 'ja' && item.detected === 'ja'))
    .sort((a, b) => b.score - a.score);
  return scored.length ? scored[0].key : '';
}

function posterMarkup(title) {
  const meta = metadata(title);
  const image = safeHttpsUrl(meta.coverImage);
  const img = image ? `<img src="${escapeHtml(image)}" alt="">` : '';
  return `<div class="poster" style="--poster-bg:${colors(title)}">${img}<div class="poster-title">${escapeHtml(seriesDisplayTitle(title))}</div></div>`;
}

function card(series, onClick) {
  const btn = document.createElement('button');
  btn.className = 'card';
  const displayTitle = seriesDisplayTitle(series);
  btn.innerHTML = `${posterMarkup(series.title)}
    <div class="card-meta"><div class="card-title"><span class="online"></span><span>${escapeHtml(displayTitle)}</span></div>
    <div class="chips"><span class="chip">${series.episodes.length} eps</span><span class="chip">${(series.seasons || []).length} season${(series.seasons || []).length === 1 ? '' : 's'}</span></div></div>`;
  btn.addEventListener('click', onClick || (() => openSeries(series.title)));
  return btn;
}

function renderAccount() {
  const user = state.auth?.user;
  if (!user) return;
  const name = user.display_name || user.username;
  $('accountName').textContent = name;
  $('accountInitial').textContent = name.slice(0, 1).toUpperCase();
  $('profileAvatarInitial').textContent = name.slice(0, 1).toUpperCase();
  renderAvatar($('accountAvatar'), $('accountInitial'), user.avatar_url);
  renderAvatar($('profileAvatarPreview'), $('profileAvatarInitial'), user.avatar_url);
  $('removeAvatarBtn').disabled = !user.avatar_url;
  $('signedInSummary').textContent = `Signed in as @${user.username}. Your learning data and preferences are private to this account.`;
  const sourcesButton = document.querySelector('.nav-pill[data-route="sources"]');
  if (sourcesButton) sourcesButton.hidden = user.role !== 'admin';
  $('accountAdminControls').hidden = user.role !== 'admin';
  const onboarding = state.onboarding || profile().onboarding || {};
  const onboardingButton = $('startOnboardingBtn');
  const onboardingStatus = $('accountOnboardingStatus');
  if (onboardingButton && onboardingStatus) {
    if (onboarding.status === 'completed') {
      const completed = onboarding.completed_at ? new Date(onboarding.completed_at * 1000).toLocaleDateString() : '';
      onboardingStatus.textContent = `Setup completed${completed ? ` on ${completed}` : ''}. Running it again keeps your existing data.`;
      onboardingButton.textContent = 'Run onboarding again';
    } else if (onboarding.status === 'in_progress') {
      const step = ONBOARDING_TITLES[onboarding.current_step] || 'Setup';
      onboardingStatus.textContent = `${step} is waiting. Your previous choices are saved.`;
      onboardingButton.textContent = 'Resume onboarding';
    } else {
      onboardingStatus.textContent = 'Configure playback, subtitles, and the dictionary.';
      onboardingButton.textContent = 'Start onboarding';
    }
  }
}

function setOnboardingRecord(record) {
  state.onboarding = record;
  const prof = profile();
  if (prof && Object.keys(prof).length) prof.onboarding = record;
  renderAccount();
}

async function loadOnboarding() {
  const result = await api('/api/onboarding');
  setOnboardingRecord(result.onboarding);
  return result.onboarding;
}

function setOnboardingSaveState(text, saving = false) {
  const element = $('onboardingSaveState');
  if (!element) return;
  element.textContent = text;
  element.classList.toggle('saving', saving);
}

async function persistOnboarding(path, body = {}) {
  setOnboardingSaveState('Saving...', true);
  try {
    const result = await post(`/api/onboarding/${path}`, body);
    setOnboardingRecord(result.onboarding);
    setOnboardingSaveState('Saved automatically');
    return result.onboarding;
  } catch (error) {
    setOnboardingSaveState('Save failed');
    throw error;
  }
}

function hydrateOnboarding() {
  const current = settings();
  $('onboardingGoal').value = Number(current.daily_goal_minutes || 60);
  $('onboardingDefaultSubtitle').value = current.default_subtitle || 'ja';
  const mode = current.learning_mode === 'study' || current.learning_mode === 'focus' ? 'study' : 'watch';
  const modeInput = document.querySelector(`input[name="onboardingMode"][value="${mode}"]`);
  if (modeInput) modeInput.checked = true;
  $('onboardingSubtitleMode').value = current.subtitle_mode || 'sidecar';
  $('onboardingSubtitleScale').value = Number(current.subtitle_scale || 1);
  $('onboardingFurigana').checked = current.furigana !== false;
  $('onboardingWordLookup').checked = current.word_lookup !== false;
  renderOnboardingDictionaryStatus();
  renderOnboardingSummary();
}

function renderOnboardingDictionaryStatus() {
  const target = $('onboardingDictionaryStatus');
  if (!target) return;
  const active = settings().dictionary_sources || ['local'];
  const names = state.dictionaries.filter(item => active.includes(item.id)).map(item => item.name);
  target.className = `onboarding-check ${names.length ? 'ok' : 'bad'}`;
  target.innerHTML = names.length
    ? `<strong>${names.length} ${names.length === 1 ? 'dictionary' : 'dictionaries'} enabled</strong><span>${escapeHtml(names.join(', '))}</span>`
    : '<strong>No dictionary enabled</strong><span>Enable a dictionary in Japanese settings or skip this check.</span>';
}

function renderOnboardingSummary() {
  const target = $('onboardingSummary');
  if (!target) return;
  const current = settings();
  const mode = current.learning_mode === 'study' || current.learning_mode === 'focus' ? 'Study' : 'Watch';
  const subtitle = { ja: 'Japanese first', en: 'English first', any: 'Any available' }[current.default_subtitle] || 'Japanese first';
  const location = { sidecar: 'Transcript', overlay: 'Video overlay', both: 'Overlay and transcript' }[current.subtitle_mode] || 'Transcript';
  const dictionaryCount = (current.dictionary_sources || ['local']).length;
  target.innerHTML = [
    ['Daily goal', `${Number(current.daily_goal_minutes || 60)} minutes`],
    ['Playback mode', mode],
    ['Subtitles', `${subtitle} · ${location}`],
    ['Dictionary', `${dictionaryCount} enabled`],
    ['Popup lookup', current.word_lookup === false ? 'Off' : 'On'],
  ].map(([label, value]) => `<div><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></div>`).join('');
}

function renderOnboarding() {
  if (!$('onboardingView')) return;
  const record = state.onboarding || profile().onboarding || { completed_steps: [], skipped_steps: [] };
  const step = ONBOARDING_STEPS.includes(state.onboardingStep) ? state.onboardingStep : record.current_step || 'learning';
  state.onboardingStep = step;
  const index = ONBOARDING_STEPS.indexOf(step);
  const completed = new Set(record.completed_steps || []);
  const skipped = new Set(record.skipped_steps || []);
  document.querySelectorAll('[data-onboarding-step]').forEach(button => {
    const name = button.dataset.onboardingStep;
    button.classList.toggle('active', name === step);
    button.classList.toggle('complete', completed.has(name));
    button.classList.toggle('skipped', skipped.has(name));
    button.setAttribute('aria-current', name === step ? 'step' : 'false');
  });
  document.querySelectorAll('[data-onboarding-page]').forEach(page => { page.hidden = page.dataset.onboardingPage !== step; });
  $('onboardingProgressLabel').textContent = `Step ${index + 1} of ${ONBOARDING_STEPS.length}`;
  $('onboardingTitle').textContent = ONBOARDING_TITLES[step];
  $('onboardingBackBtn').disabled = index === 0;
  $('onboardingSkipBtn').hidden = !['playback', 'dictionary'].includes(step);
  $('onboardingContinueBtn').textContent = step === 'ready' ? 'Finish setup' : 'Continue';
  if (step === 'dictionary') renderOnboardingDictionaryStatus();
  if (step === 'ready') renderOnboardingSummary();
}

function updateLocalSettings(payload) {
  const prof = profile();
  prof.settings = prof.settings || {};
  Object.entries(payload).forEach(([key, value]) => {
    if (key === 'learning_flags') {
      prof.learning_flags = Object.assign({}, prof.learning_flags || {}, value);
    } else if (value && typeof value === 'object' && !Array.isArray(value)) {
      prof.settings[key] = Object.assign({}, prof.settings[key] || {}, value);
    } else {
      prof.settings[key] = value;
    }
  });
}

async function saveOnboardingSettings(payload) {
  await post('/api/settings', payload);
  updateLocalSettings(payload);
}

async function startOnboarding() {
  const status = state.onboarding?.status || profile().onboarding?.status;
  const record = await persistOnboarding('start', { restart: status === 'completed' });
  state.onboardingStep = record.current_step || 'learning';
  if ($('onboardingPromptDialog').open) $('onboardingPromptDialog').close();
  hydrateOnboarding();
  renderOnboarding();
  route('onboarding');
}

async function dismissOnboarding() {
  await persistOnboarding('dismiss');
  if ($('onboardingPromptDialog').open) $('onboardingPromptDialog').close();
}

function maybePromptOnboarding() {
  const record = state.onboarding || profile().onboarding;
  const dialog = $('onboardingPromptDialog');
  if (record?.status === 'pending' && dialog && !dialog.open && !window.location.pathname.startsWith('/onboarding')) {
    dialog.showModal();
  }
}

async function goToOnboardingStep(step, persist = true) {
  if (!ONBOARDING_STEPS.includes(step)) return;
  state.onboardingStep = step;
  if (persist) await persistOnboarding('progress', { current_step: step });
  renderOnboarding();
}

async function runOnboardingPlaybackCheck() {
  const target = $('onboardingPlaybackStatus');
  const button = $('testOnboardingPlaybackBtn');
  const progress = profile().progress || {};
  const recentVideo = Object.entries(progress).sort((a, b) => Number(b[1].updated || 0) - Number(a[1].updated || 0))[0]?.[0];
  const episode = state.episodes.find(item => item.video === recentVideo) || state.episodes[0];
  if (!episode) {
    state.onboardingPlayback = { checked: true, ok: false, reason: 'empty-library' };
    target.className = 'onboarding-check warn';
    target.innerHTML = `<strong>No local episode available</strong><span>${state.auth?.user?.role === 'admin' ? 'Add an episode from Sources, then run this check again.' : 'An administrator needs to add an episode. You can continue for now.'}</span>`;
    return;
  }
  button.disabled = true;
  button.textContent = 'Checking...';
  target.className = 'onboarding-check';
  target.innerHTML = `<strong>Checking ${escapeHtml(seriesDisplayTitle(episode.title))} ${escapeHtml(epLabel(episode))}</strong><span>Inspecting the selected media and this browser.</span>`;
  try {
    const result = await api(`/api/media/status?video=${encodeURIComponent(episode.video)}`);
    const ready = Boolean(result.browser_video || result.candidate_video || result.direct_play?.ready);
    const codec = result.playback?.video_codec || result.candidate_playback?.video_codec || 'unknown codec';
    const mode = result.browser_video ? 'Direct browser playback' : result.direct_play?.ready ? 'Managed direct stream' : result.candidate_video ? 'Device-specific playback' : 'Rendition required';
    state.onboardingPlayback = { checked: true, ok: ready, video: episode.video, mode };
    target.className = `onboarding-check ${ready ? 'ok' : 'warn'}`;
    target.innerHTML = `<strong>${escapeHtml(mode)}</strong><span>${escapeHtml(epLabel(episode))} · ${escapeHtml(codec)}${ready ? ' · ready' : ' · AnimePi will prepare a rendition when opened'}</span>`;
  } catch (error) {
    state.onboardingPlayback = { checked: true, ok: false, reason: error.message };
    target.className = 'onboarding-check bad';
    target.innerHTML = `<strong>Playback check failed</strong><span>${escapeHtml(error.message)}</span>`;
  } finally {
    button.disabled = false;
    button.textContent = 'Run playback check';
  }
}

async function runOnboardingDictionaryCheck() {
  const query = $('onboardingDictionaryQuery').value.trim() || '見る';
  const resultTarget = $('onboardingDictionaryResult');
  const result = await api(`/api/jp/lookup?q=${encodeURIComponent(query)}`);
  const entry = result.entries?.[0];
  if (!entry) {
    resultTarget.dataset.ok = 'false';
    resultTarget.innerHTML = `<strong>No result for ${escapeHtml(query)}</strong><span>${escapeHtml((result.errors || []).join(' · ') || 'Try another Japanese word or continue for now.')}</span>`;
    return;
  }
  const expression = entry.kanji?.[0] || entry.kana?.[0] || query;
  const reading = entry.kana?.[0] || '';
  const gloss = entry.senses?.[0]?.gloss?.slice(0, 3).join('; ') || entry.glossary?.slice?.(0, 3).join('; ') || 'Dictionary result found';
  resultTarget.dataset.ok = 'true';
  resultTarget.innerHTML = `<strong>${escapeHtml(expression)} ${reading && reading !== expression ? `<span>${escapeHtml(reading)}</span>` : ''}</strong><span>${escapeHtml(gloss)}</span>`;
}



async function advanceOnboarding(forceSkip = false) {
  const step = state.onboardingStep;
  const index = ONBOARDING_STEPS.indexOf(step);
  if (step === 'ready') {
    await persistOnboarding('complete');
    showToast('AnimePi setup complete.');
    route('library');
    return;
  }
  let skipped = forceSkip;
  if (!forceSkip && step === 'learning') {
    const goal = Math.max(5, Math.min(480, Number($('onboardingGoal').value || 60)));
    const mode = document.querySelector('input[name="onboardingMode"]:checked')?.value || 'watch';
    await saveOnboardingSettings({ daily_goal_minutes: goal, default_subtitle: $('onboardingDefaultSubtitle').value, learning_mode: mode });
  } else if (!forceSkip && step === 'subtitles') {
    await saveOnboardingSettings({
      subtitle_mode: $('onboardingSubtitleMode').value,
      subtitle_scale: Math.max(.7, Math.min(1.8, Number($('onboardingSubtitleScale').value || 1))),
      furigana: $('onboardingFurigana').checked,
      word_lookup: $('onboardingWordLookup').checked,
    });
  } else if (!forceSkip && step === 'playback') {
    skipped = !state.onboardingPlayback?.ok;
  } else if (!forceSkip && step === 'dictionary') {
    skipped = $('onboardingDictionaryResult').dataset.ok !== 'true';
  }
  const next = ONBOARDING_STEPS[index + 1];
  const record = await persistOnboarding('progress', {
    step, completed: !skipped, skipped, current_step: next,
  });
  state.onboardingStep = record.current_step;
  renderOnboarding();
}

function renderAvatar(image, fallback, url) {
  image.onerror = null;
  if (!url) {
    image.hidden = true;
    fallback.hidden = false;
    image.removeAttribute('src');
    return;
  }
  image.hidden = false;
  fallback.hidden = true;
  image.onerror = () => {
    image.hidden = true;
    fallback.hidden = false;
  };
  image.src = url;
}

async function avatarDataUrl(file) {
  if (!['image/png', 'image/jpeg', 'image/webp'].includes(file?.type)) {
    throw new Error('Choose a PNG, JPEG, or WebP image.');
  }
  if (file.size > 10 * 1024 * 1024) throw new Error('Choose an image smaller than 10 MB.');
  let image;
  let objectUrl = '';
  if ('createImageBitmap' in window) {
    image = await createImageBitmap(file);
  } else {
    objectUrl = URL.createObjectURL(file);
    image = await new Promise((resolve, reject) => {
      const element = new Image();
      element.onload = () => resolve(element);
      element.onerror = () => reject(new Error('This image could not be opened.'));
      element.src = objectUrl;
    });
  }
  try {
    const width = image.naturalWidth || image.width;
    const height = image.naturalHeight || image.height;
    const side = Math.min(width, height);
    const sx = (width - side) / 2;
    const sy = (height - side) / 2;
    const canvas = document.createElement('canvas');
    canvas.width = 256;
    canvas.height = 256;
    canvas.getContext('2d').drawImage(image, sx, sy, side, side, 0, 0, 256, 256);
    const webp = canvas.toDataURL('image/webp', 0.86);
    return webp.startsWith('data:image/webp') ? webp : canvas.toDataURL('image/png');
  } finally {
    image.close?.();
    if (objectUrl) URL.revokeObjectURL(objectUrl);
  }
}

async function uploadAvatar() {
  const file = $('avatarFile').files[0];
  if (!file) throw new Error('Choose a profile picture first.');
  const result = await post('/api/profile/avatar', { data_url: await avatarDataUrl(file) });
  state.auth.user = result.user;
  $('avatarFile').value = '';
  renderAccount();
  renderWatchRoom();
  showToast('Profile picture updated.');
}

async function removeAvatar() {
  const result = await post('/api/profile/avatar', { data_url: '' });
  state.auth.user = result.user;
  $('avatarFile').value = '';
  renderAccount();
  renderWatchRoom();
  showToast('Profile picture removed.');
}

function renderHome() {
  const q = $('globalSearch').value.trim().toLowerCase();
  const progress = profile().progress || {};
  const seriesRecent = s => Math.max(0, ...s.episodes.map(e => progress[e.video]?.updated || 0));
  const sort = $('librarySort')?.value || 'recent';
  const librarySeries = visibleLibrarySeries();
  const matched = librarySeries.filter(s => !q || seriesSearchText(s).includes(q) || s.episodes.some(e => e.video.toLowerCase().includes(q)));
  matched.sort((a, b) => {
    if (sort === 'popular') return (metadata(b.title).popularity || 0) - (metadata(a.title).popularity || 0) || a.title.localeCompare(b.title);
    if (sort === 'episodes') return b.episodes.length - a.episodes.length || a.title.localeCompare(b.title);
    if (sort === 'title') return a.title.localeCompare(b.title);
    return seriesRecent(b) - seriesRecent(a) || (metadata(b.title).popularity || 0) - (metadata(a.title).popularity || 0) || a.title.localeCompare(b.title);
  });
  $('seriesShelf').innerHTML = '';
  matched.forEach(s => $('seriesShelf').appendChild(card(s)));
  if (!matched.length) $('seriesShelf').innerHTML = '<div class="empty">No matching series.</div>';
  $('librarySummary').textContent = `${librarySeries.length} series • ${librarySeries.reduce((n, s) => n + s.episodes.length, 0)} episodes available locally`;

  const recent = Object.entries(progress)
    .filter(([, item]) => Number(item.time || 0) > 0 && (!item.duration || item.time < item.duration - 30))
    .sort((a, b) => (b[1].updated || 0) - (a[1].updated || 0))
    .map(([video]) => state.episodes.find(e => e.video === video))
    .filter(Boolean)
    .slice(0, 1);
  const list = recent;
  $('continueNote').textContent = recent.length ? 'Most recently started episode' : 'Start an episode and it will appear here';
  $('continueShelf').innerHTML = '';
  list.forEach(e => {
    const btn = document.createElement('button');
    btn.className = 'card';
    btn.innerHTML = `${posterMarkup(e.title)}
      <div class="card-meta"><div class="card-title"><span class="online"></span><span>${escapeHtml(seriesDisplayTitle(e.title))}</span></div>
      <div class="chips"><span class="chip">Continue • ${escapeHtml(epLabel(e))}</span></div></div>`;
    btn.addEventListener('click', () => openPlayer(e));
    $('continueShelf').appendChild(btn);
  });
  if (!list.length) $('continueShelf').innerHTML = '<div class="empty">Your most recently started episode will appear here.</div>';
}

function openSeries(title, options = {}) {
  const series = state.series.find(s => s.title === title);
  if (!series) return;
  state.selectedSeries = series;
  const meta = metadata(series.title);
  const displayTitle = seriesDisplayTitle(series);
  $('hero').style.setProperty('--poster-bg', colors(series.title));
  const banner = safeHttpsUrl(meta.bannerImage);
  $('hero').style.setProperty('--banner', banner ? `url("${banner.replace(/["\\]/g, '')}")` : 'none');
  $('heroTitle').textContent = displayTitle;
  $('heroPosterTitle').textContent = displayTitle;
  $('heroDescription').textContent = meta.description || 'Local AnimePi copy served from the Raspberry Pi, with subtitles and learning tools layered on top.';
  const year = meta.seasonYear || meta.startDate?.year || 'Local';
  const score = meta.averageScore ? `Score ${meta.averageScore}` : 'Local';
  $('heroChips').innerHTML = `<span class="chip">${escapeHtml(score)}</span><span class="chip">${escapeHtml(year)}</span><span class="chip">▦ ${series.episodes.length} episodes</span><span class="chip">TV</span>`;
  $('episodeFilter').value = '';
  renderDetailPanel('overview');
  setEpisodeView(state.episodeView);
  renderEpisodes();
  route('detail', options);
  const progress = profile().progress || {};
  const likely = series.episodes.find(ep => {
    const item = progress[ep.video];
    return item?.time && (!item.duration || item.time < item.duration - 30);
  }) || series.episodes[0];
  if (likely) resolveEpisodeMedia(likely, true).catch(() => {});
}

function subStats(series) {
  const en = series.episodes.filter(e => e.subs && e.subs.en).length;
  const ja = series.episodes.filter(e => e.subs && e.subs.ja).length;
  return `${en} EN / ${ja} JP subs`;
}

function seriesProgress(series) {
  const progress = profile().progress || {};
  const rows = series.episodes.map(ep => progress[ep.video]).filter(Boolean);
  return {
    started: rows.length,
    completed: rows.filter(item => item.duration && item.time >= item.duration - 30).length,
  };
}

function renderDetailPanel(name) {
  const series = state.selectedSeries;
  if (!series) return;
  state.detailTab = name;
  document.querySelectorAll('[data-detail-tab]').forEach(button => {
    const active = button.dataset.detailTab === name;
    button.classList.toggle('active', active);
    button.setAttribute('aria-selected', String(active));
  });
  const meta = metadata(series.title);
  const progress = seriesProgress(series);
  if (name === 'episodes') {
    const seasons = (series.seasons || []).map(season => {
      const episodes = series.episodes.filter(ep => ep.season === season.season);
      const touched = episodes.filter(ep => profile().progress?.[ep.video]).length;
      return `<div class="detail-stat"><strong>Season ${escapeHtml(String(season.season).padStart(2, '0'))}</strong><span>${episodes.length} episodes</span><span>${touched} started</span></div>`;
    }).join('');
    $('overview').innerHTML = `<div class="detail-stat-grid">${seasons}</div>
      <p class="detail-copy">${progress.completed} completed and ${Math.max(0, progress.started - progress.completed)} currently in progress.</p>`;
    return;
  }
  if (name === 'study') {
    const jp = series.episodes.filter(ep => subKeys(ep).some(key => key.startsWith('ja'))).length;
    const en = series.episodes.filter(ep => subKeys(ep).some(key => key.startsWith('en'))).length;
    const cards = (profile().cards || []).filter(card => card.title === series.title).length;
    $('overview').innerHTML = `<div class="detail-stat-grid">
      <div class="detail-stat"><strong>${jp}/${series.episodes.length}</strong><span>Japanese subtitles</span></div>
      <div class="detail-stat"><strong>${en}/${series.episodes.length}</strong><span>English subtitles</span></div>
      <div class="detail-stat"><strong>${cards}</strong><span>Cards mined</span></div>
      <div class="detail-stat"><strong>${progress.started}</strong><span>Episodes studied</span></div>
    </div><div class="button-row detail-actions"><button class="text-btn primary" id="openLearningBtn">Open learning progress</button></div>`;
    $('openLearningBtn').onclick = () => route('learning');
    return;
  }
  $('overview').innerHTML = `<div class="chips"><span class="chip">Local Library</span><span class="chip">${series.episodes.length} episodes</span><span class="chip">${subStats(series)}</span></div>
    <p class="detail-copy">${escapeHtml(meta.description || 'Use the episode list for playback, subtitle review, and word mining.')}</p>`;
}

function setEpisodeView(mode) {
  state.episodeView = mode === 'cards' ? 'cards' : 'list';
  localStorage.setItem('animepi_episode_view', state.episodeView);
  $('episodeList').classList.toggle('cards', state.episodeView === 'cards');
  $('episodeList').classList.toggle('list', state.episodeView === 'list');
  for (const [id, value] of [['gridBtn', 'cards'], ['listBtn', 'list']]) {
    const active = state.episodeView === value;
    $(id).classList.toggle('active', active);
    $(id).setAttribute('aria-pressed', String(active));
  }
}

function renderEpisodes() {
  const series = state.selectedSeries;
  if (!series) return;
  setEpisodeView(state.episodeView);
  const q = $('episodeFilter').value.trim().toLowerCase();
  const eps = series.episodes.filter(e => !q || `${epLabel(e)} ${e.video}`.toLowerCase().includes(q));
  $('episodeList').innerHTML = '';
  eps.forEach(e => {
    const btn = document.createElement('button');
    btn.className = 'episode-row';
    const dots = subKeys(e).map(k => `<span class="sub-dot">${escapeHtml(k.toUpperCase())}</span>`).join('');
    const saved = profile().progress?.[e.video];
    const prog = saved?.duration ? ` • ${Math.round(saved.time / saved.duration * 100)}% watched` : '';
    btn.innerHTML = `<strong>${escapeHtml(epLabel(e))}${escapeHtml(prog)}</strong><span>${escapeHtml(e.video)}</span><div class="sub-dots">${dots || '<span class="sub-dot">NO SUBS</span>'}</div>`;
    btn.addEventListener('click', () => openPlayer(e));
    $('episodeList').appendChild(btn);
  });
  if (!eps.length) $('episodeList').innerHTML = '<div class="empty">No matching episodes.</div>';
}

async function openPlayer(ep) {
  const mediaReady = resolveEpisodeMedia(ep, true).catch(() => null);
  const planReady = post('/api/learning/episode-plan', {
    title: ep.title || '', video: ep.video || '',
  }).catch(() => ({ primers: [], echoes: [] }));
  state.episodePlan = { primers: [], echoes: [] };
  state.echoIndex = 0;
  const [, plan] = await Promise.all([
    Promise.race([mediaReady, new Promise(resolve => setTimeout(resolve, 250))]),
    planReady,
  ]);
  state.episodePlan = plan || { primers: [], echoes: [] };
  // Fire and forget: while this episode plays, align the next ones.
  prepareUpcomingSyncs(ep);
  if ((state.episodePlan.primers || []).length) showPrimers(ep, state.episodePlan.primers);
  else startPlayer(ep);
}

function primerMarkup(item) {
  const context = item.context || {};
  return `<article class="learning-card"><div class="learning-word"><strong>${escapeHtml(item.lemma || '')}</strong>${item.reading ? `<span>${escapeHtml(item.reading)}</span>` : ''}</div>
    <p lang="ja">${escapeHtml(context.sentence || '')}</p></article>`;
}

function showPrimers(ep, items) {
  const dialog = $('primerDialog');
  $('primerTitle').textContent = `${ep.title} - ${epLabel(ep)}`;
  $('primerItems').innerHTML = items.slice(0, 3).map(primerMarkup).join('');
  const begin = async () => {
    const events = items.slice(0, 3).map(item => ({
      kind: 'primer_complete', lemma: item.lemma, reading: item.reading || '', pos: item.pos || '',
      sentence: item.context?.sentence || '', video: ep.video, title: ep.title,
    }));
    await post('/api/learning/events', { events }).catch(() => {});
    dialog.close();
    startPlayer(ep);
  };
  const skip = () => { dialog.close(); startPlayer(ep); };
  $('usePrimerBtn').onclick = begin;
  $('skipPrimerBtn').onclick = skip;
  $('closePrimerBtn').onclick = skip;
  dialog.showModal();
}

function playbackReadyLabel(ep) {
  return ep.device_playback ? 'HEVC DIRECT PLAY' : 'VERIFIED H.264/AAC';
}

async function prepareDirectPlayback(ep, direct, onProgress = () => {}) {
  const capability = await probeHevcCapability(direct);
  if (!capability.direct) return { supported: false, capability };
  let status = direct.ready ? direct : await post('/api/media/direct', { video: ep.video });
  const deadline = Date.now() + 3 * 60 * 1000;
  while (!status.ready && ['idle', 'queued', 'running', 'preparing', 'interrupted'].includes(status.state) && Date.now() < deadline) {
    onProgress(status);
    await new Promise(resolve => setTimeout(resolve, 750));
    status = await api(`/api/media/direct?video=${encodeURIComponent(ep.video)}`);
  }
  if (!status.ready) {
    if (status.error) throw new Error(status.error);
    throw new Error('Direct stream preparation timed out.');
  }
  return { supported: true, capability, ...status };
}

function startPlayer(ep) {
  state.selectedEpisode = ep;
  state.selectedSeries = state.series.find(s => s.title === ep.title) || state.selectedSeries;
  state.lastProgressAt = Date.now();
  const player = $('player');
  state.hls = destroyHls(state.hls);
  player.innerHTML = '';
  player.removeAttribute('src');
  player.load();
  player.preload = 'auto';
  const notice = $('mediaNotice');
  const noticeTitle = notice.querySelector('strong');
  const noticeText = notice.querySelector('span');
  const convertButton = $('convertEpisodeBtn');
  let activePath = '';
  let playbackTrial = false;
  let decodeTimer = null;
  let suppressPlayerErrors = false;

  const showUnavailable = (message, title = 'Browser copy is not ready') => {
    noticeTitle.textContent = title;
    noticeText.textContent = message;
    notice.hidden = false;
    $('videoWrap').classList.add('media-unavailable');
    convertButton.hidden = false;
  };

  const queueConversion = async (automatic = false) => {
    if (state.conversionRequests.has(ep.video)) return;
    state.conversionRequests.add(ep.video);
    convertButton.disabled = true;
    convertButton.textContent = automatic ? 'Conversion prioritized' : 'Queued';
    try {
      await post('/api/tasks/web-copy', { video: ep.video });
      noticeText.textContent = automatic
        ? 'This browser could not decode the direct HEVC stream. A universal H.264 copy was prioritized.'
        : 'Queued safely. AnimePi will prepare this episode in the background.';
      showToast(automatic ? 'Universal conversion prioritized.' : 'Episode added to the verified conversion queue.');
    } catch (error) {
      state.conversionRequests.delete(ep.video);
      convertButton.disabled = false;
      convertButton.textContent = 'Prepare this episode';
      showToast(error.message);
    }
  };

  const failPlayback = (reason, candidate = playbackTrial) => {
    clearTimeout(decodeTimer);
    if (candidate && activePath) rememberCandidateFailure(activePath, ep.media_version);
    playbackTrial = false;
    ep.device_playback = false;
    player.pause();
    suppressPlayerErrors = true;
    player.removeAttribute('src');
    player.load();
    $('loadStatus').textContent = reason;
    $('nowPath').textContent = `${ep.video} (source preserved; universal browser conversion required)`;
    $('nowSubs').innerHTML = `<span class="chip warn-chip">NOT BROWSER READY</span> ${subKeys(ep).map(k => `<span class="chip">${escapeHtml(subLabel(k))}</span>`).join('') || '<span class="chip">No sidecar subtitles</span>'}`;
    showUnavailable(
      candidate
        ? 'This browser could not decode the direct HEVC stream. A universal H.264 copy is required.'
        : 'The prepared copy could not be played. AnimePi can rebuild it safely in the background.',
      'Video could not be decoded',
    );
    if (candidate) queueConversion(true);
  };

  const beginPlayback = (path, candidate = false) => {
    suppressPlayerErrors = false;
    activePath = path;
    playbackTrial = candidate;
    convertButton.hidden = candidate;
    if (candidate) {
      noticeTitle.textContent = 'Testing video compatibility';
      noticeText.textContent = 'Checking whether this browser can actually decode the HEVC copy...';
      notice.hidden = false;
      $('videoWrap').classList.add('media-unavailable');
      $('nowPath').textContent = `${path} (testing HEVC decoding)`;
      $('nowSubs').innerHTML = `<span class="chip warn-chip">TESTING HEVC</span> ${subKeys(ep).map(k => `<span class="chip">${escapeHtml(subLabel(k))}</span>`).join('') || '<span class="chip">No sidecar subtitles</span>'}`;
      decodeTimer = setTimeout(() => failPlayback('HEVC decode timed out', true), 20000);
    } else {
      notice.hidden = true;
      $('videoWrap').classList.remove('media-unavailable');
      $('nowPath').textContent = `${path} (verified browser media)`;
      $('nowSubs').innerHTML = `<span class="chip">${playbackReadyLabel(ep)}</span> ${subKeys(ep).map(k => `<span class="chip">${escapeHtml(subLabel(k))}</span>`).join('') || '<span class="chip">No sidecar subtitles</span>'}`;
    }
    const url = playbackUrl(path, ep.media_version);
    if (path.includes('.m3u8')) {
      state.hls = attachHls(player, url, message => failPlayback(message, candidate));
    } else {
      player.src = url;
      player.load();
    }
  };

  const browserReady = Boolean(ep.browser_video);
  if (browserReady) {
    notice.hidden = true;
    $('videoWrap').classList.remove('media-unavailable');
  } else showUnavailable('Checking this episode for browser-compatible video...');
  $('openVideo').href = mediaUrl(ep.video);
  $('nowTitle').textContent = `${ep.title} - ${epLabel(ep)}`;
  if (!browserReady) {
    $('nowPath').textContent = `${ep.video} (source preserved; browser conversion required)`;
    $('nowSubs').innerHTML = `<span class="chip warn-chip">NOT BROWSER READY</span> ${subKeys(ep).map(k => `<span class="chip">${escapeHtml(subLabel(k))}</span>`).join('') || '<span class="chip">No sidecar subtitles</span>'}`;
  }
  if (!browserReady) {
    resolveEpisodeMedia(ep, true).then(result => {
      if (state.selectedEpisode?.video !== ep.video) return;
      ep.playback = result.playback || {};
      if (result.browser_video) {
        ep.browser_video = result.browser_video;
        beginPlayback(result.browser_video);
      } else if (result.candidate_video
        && supportsDeviceCandidate(result.candidate_playback)
        && !candidateFailureRemembered(result.candidate_video, result.media_version)) {
        ep.candidate_video = result.candidate_video;
        beginPlayback(result.candidate_video, true);
      } else if (result.direct_play?.eligible) {
        noticeTitle.textContent = 'Preparing direct stream';
        noticeText.textContent = 'Repackaging HEVC without converting the video...';
        notice.hidden = false;
        $('videoWrap').classList.add('media-unavailable');
        convertButton.hidden = true;
        prepareDirectPlayback(ep, result.direct_play, () => {
          if (state.selectedEpisode?.video === ep.video) $('loadStatus').textContent = 'Preparing HEVC direct stream';
        }).then(direct => {
          if (state.selectedEpisode?.video !== ep.video) return;
          if (!direct.supported) {
            convertButton.hidden = false;
            showUnavailable(
              `This device does not advertise support for ${result.direct_play.profile || 'this HEVC profile'}. A universal copy is required.`,
              'HEVC profile unsupported',
            );
            return;
          }
          ep.media_version = direct.media_version || '';
          ep.candidate_playback = {
            ...result.playback, codec_tag: 'hvc1', codec_string: direct.codec_string,
          };
          ep.candidate_video = direct.url;
          beginPlayback(direct.url, true);
        }).catch(error => {
          if (state.selectedEpisode?.video !== ep.video) return;
          convertButton.hidden = false;
          showUnavailable(`Direct stream preparation failed: ${error.message}`, 'Direct stream unavailable');
        });
      } else {
        showUnavailable(result.candidate_video
          ? 'This HEVC copy is not usable in this browser. A universal H.264 copy is required.'
          : 'Browser copy is not ready. The original is preserved and can be prepared safely in the background.');
      }
    }).catch(error => {
      if (state.selectedEpisode?.video === ep.video) {
        showUnavailable(`Could not check this episode: ${error.message}`);
      }
    });
  }
  convertButton.disabled = state.conversionRequests.has(ep.video);
  convertButton.textContent = convertButton.disabled ? 'Queued' : 'Prepare this episode';
  convertButton.onclick = () => queueConversion(false);
  const keys = subKeys(ep);
  const key = bestSubKey(ep) || '';
  // Primary: the best-guess track. Secondary: a complementary track (if the
  // default is JP, offer EN alongside, and vice versa) or "None".
  state.primaryKey = key;
  state.secondaryKey = defaultSecondaryKey(ep, key);
  $('subSelect').innerHTML = keys.map(k => `<option value="${escapeHtml(k)}">${escapeHtml(subLabel(k, ep))}</option>`).join('');
  $('subSelect').value = state.primaryKey;
  $('subSelect2').innerHTML = `<option value="">None</option>` + keys.map(k => `<option value="${escapeHtml(k)}">${escapeHtml(subLabel(k, ep))}</option>`).join('');
  $('subSelect2').value = state.secondaryKey;
  state.runtimeOffsetMs = 0;
  state.secondaryOffsetMs = 0;
  state.studyPausedCue = -1;
  applySubtitleScale();
  loadPlayerSubs(ep);
  route('player');
  $('loadStatus').textContent = '';
  pollSubtitleSync(true).catch(() => {});
  updatePlayIcon();
  showControls();
  const started = performance.now();
  const saved = profile().progress?.[ep.video];
  player.onloadedmetadata = () => {
    $('loadStatus').textContent = `Loaded in ${((performance.now() - started) / 1000).toFixed(2)}s`;
    if (settings().remember_progress !== false && saved?.time && saved.time < player.duration - 30) player.currentTime = saved.time;
    const episodes = state.selectedSeries?.episodes || [];
    const index = episodes.findIndex(item => item.video === ep.video);
    const next = index >= 0 ? episodes[index + 1] : null;
    if (next) setTimeout(() => resolveEpisodeMedia(next, true).catch(() => {}), 2000);
    if (state.watchRoom) {
      if (isWatchHost()) queueWatchBroadcast(true);
      else {
        watchHeartbeat(true).catch(() => {});
        applyWatchPlayback(state.watchRoom);
      }
    }
  };
  player.onloadeddata = () => {
    if (!playbackTrial) return;
    clearTimeout(decodeTimer);
    playbackTrial = false;
    ep.device_playback = true;
    notice.hidden = true;
    $('videoWrap').classList.remove('media-unavailable');
    $('nowPath').textContent = `${activePath} (HEVC direct stream decoded by this device)`;
    $('nowSubs').innerHTML = `<span class="chip">${playbackReadyLabel(ep)}</span> ${subKeys(ep).map(k => `<span class="chip">${escapeHtml(subLabel(k))}</span>`).join('') || '<span class="chip">No sidecar subtitles</span>'}`;
  };
  player.onerror = () => {
    if (suppressPlayerErrors) return;
    if (state.hls) return;
    const code = player.error?.code || 0;
    failPlayback(`Playback unavailable (media error ${code})`);
  };
  if (browserReady) beginPlayback(ep.browser_video);
}

function applySubtitleScale() {
  document.documentElement.style.setProperty('--subtitle-scale', settings().subtitle_scale || 1);
}

// If the primary is a JP track, default the secondary to EN (and vice versa),
// so "JP over EN" dual subtitles work out of the box. Otherwise no secondary.
function defaultSecondaryKey(ep, primary) {
  if (!primary) return '';
  const primaryLanguage = trackLanguage(ep, primary);
  const wanted = primaryLanguage === 'ja' ? (settings().secondary_subtitle || 'en') : 'ja';
  // Only offer a real dialogue track; a signs-only "EN" track as your
  // second line of subtitles is worse than showing nothing.
  return pickTrack(ep, wanted, primary) || '';
}

async function cuesFor(ep, key) {
  const path = key && ep.subs && ep.subs[key];
  if (!path) return [];
  try {
    const track = (ep.subtitle_tracks || []).find(item => item.key === key || item.path === path);
    const params = new URLSearchParams({ path, video: ep.video, language: track?.language || key || 'und' });
    const text = await fetch(`/api/subtitle?${params}`).then(r => {
      if (!r.ok) throw new Error(`Subtitle HTTP ${r.status}`);
      return r.text();
    });
    const cues = parseVtt(text);
    return cuesAreJapanese(cues) ? normalizeJapaneseCues(cues) : cues;
  } catch {
    return [];
  }
}

// Load both the primary and secondary subtitle tracks. Display is done entirely
// through the caption overlay (which lives inside the fullscreenable wrapper),
// so subtitles survive fullscreen and two tracks can be stacked.
async function loadPlayerSubs(ep) {
  const body = $('transcriptBody');
  body.innerHTML = '<div class="empty">Loading transcript...</div>';
  state.cues = [];
  state.cues2 = [];
  state.activeCue = -1;
  state.activeCue2 = -1;
  state.lastExposureKey = '';
  $('captionOverlay').hidden = !state.captionsOn;
  const [primary, secondary] = await Promise.all([
    cuesFor(ep, state.primaryKey),
    cuesFor(ep, state.secondaryKey),
  ]);
  if (state.selectedEpisode !== ep) return;
  state.cues = primary;
  state.cues2 = secondary;
  state.tokens = [];
  state.tokens2 = [];
  renderTranscript();
  updateCue();
  // Tokenize every Japanese track, including JP as the secondary subtitle.
  // Sudachi is memory-heavy on the Pi. Serializing tracks also avoids one
  // tokenizer request starving the other when dual subtitles are selected.
  const toks = primary.length && cuesAreJapanese(primary) ? await tokenizeCues(primary) : [];
  const toks2 = secondary.length && cuesAreJapanese(secondary) ? await tokenizeCues(secondary) : [];
  if (state.selectedEpisode !== ep || state.cues !== primary || state.cues2 !== secondary) return;
  state.tokens = toks;
  state.tokens2 = toks2;
  renderTranscript();
  updateCue(true);
}

function parseTime(t) {
  const m = t.match(/(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})/);
  if (!m) return 0;
  return (Number(m[1] || 0) * 3600) + Number(m[2]) * 60 + Number(m[3]) + Number(m[4]) / 1000;
}

function parseVtt(text) {
  return text.replace(/\r/g, '').split(/\n\n+/).map(block => {
    const lines = block.split('\n').filter(Boolean);
    const timeLine = lines.find(l => l.includes('-->'));
    if (!timeLine) return null;
    const idx = lines.indexOf(timeLine);
    const [start, end] = timeLine.split('-->').map(s => s.trim().split(/\s+/)[0]);
    return { start: parseTime(start), end: parseTime(end), text: lines.slice(idx + 1).join('\n') };
  }).filter(Boolean);
}

function cleanCueMarkup(text) {
  return String(text || '')
    .replace(/<[^>]*>/g, '')
    .replace(/&nbsp;/gi, ' ')
    .replace(/&lrm;|&rlm;/gi, '')
    .replace(/\u3000/g, ' ')
    .replace(/[➡➜→]/g, '')
    .replace(/^[⚞⚟]+|[⚞⚟]+$/g, '')
    .replace(/^[≪⸨〈《]+|[≫⸩〉》]+$/g, '')
    .replace(/^[)）]+|[(（]+$/g, '')
    .replace(/[ \t]+/g, ' ')
    .trim();
}

function splitLongJapaneseText(text, maxChars = 22) {
  const output = [];
  for (const sentence of (text.match(/[^。！？!?]+[。！？!?]?/g) || [text])) {
    let rest = sentence.trim();
    while ([...rest].length > maxChars) {
      const chars = [...rest];
      const preferredStart = Math.floor(maxChars * .55);
      let cut = -1;
      for (let i = Math.min(maxChars, chars.length - 1); i >= preferredStart; i--) {
        if (/[ 、,，]/.test(chars[i])) { cut = i + 1; break; }
      }
      if (cut < 0) cut = maxChars;
      output.push(chars.slice(0, cut).join('').trim());
      rest = chars.slice(cut).join('').trim();
    }
    if (rest) output.push(rest);
  }
  return output.filter(Boolean);
}

function normalizeJapaneseCues(cues) {
  const normalized = [];
  // Speaker labels occur at the beginning of a caption or after whitespace.
  // Requiring that boundary preserves inline furigana such as 伏黒(ふしぐろ).
  const speakerLabel = /(^|[\s\u3000])(?:（[^）\n]{1,24}）|\([^\)\n]{1,24}\))/g;
  for (const cue of cues) {
    const marked = String(cue.text || '').replace(speakerLabel, (_, lead) => `${lead}\n`);
    const parts = marked
      .split(/\n+/)
      .flatMap(part => splitLongJapaneseText(cleanCueMarkup(part)))
      .filter(part => part
        && !/^[()（）]+$/.test(part)
        && !/^(?:（[^）]{1,24}）|\([^\)]{1,24}\))$/.test(part));
    if (!parts.length) continue;
    const duration = Math.max(.05, cue.end - cue.start);
    const totalWeight = parts.reduce((sum, part) => sum + Math.max(1, [...part].length), 0);
    let cursor = cue.start;
    parts.forEach((part, index) => {
      const end = index === parts.length - 1
        ? cue.end
        : cursor + duration * (Math.max(1, [...part].length) / totalWeight);
      normalized.push({ start: cursor, end, text: part });
      cursor = end;
    });
  }
  return normalized;
}

function renderTranscript() {
  const body = $('transcriptBody');
  if (!state.cues.length) {
    body.innerHTML = '<div class="empty">This subtitle track contains no readable cues.</div>';
    return;
  }
  body.innerHTML = '';
  state.cues.forEach((cue, i) => {
    const row = document.createElement('div');
    row.className = 'cue';
    row.dataset.index = i;
    const toks = state.tokens[i];
    const textHtml = toks ? renderTokens(toks) : escapeHtml(cue.text).replace(/\n/g, '<br>');
    row.innerHTML = `<span class="cue-time">${fmt(cue.start)} - ${fmt(cue.end)}</span><span class="cue-text">${textHtml}</span>`;
    row.addEventListener('click', (e) => {
      const w = e.target.closest('.jp-word.clickable');
      if (w) { e.stopPropagation(); openDict(w.dataset.lemma, cue.text, e, tokenFromElement(w)); return; }
      $('player').currentTime = Math.max(0, cue.start + state.runtimeOffsetMs / 1000 + .01);
      $('player').play();
    });
    body.appendChild(row);
  });
}

function fmt(s) {
  return `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`;
}

function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function safeHttpsUrl(value) {
  try {
    const url = new URL(String(value || ''));
    return url.protocol === 'https:' ? url.href : '';
  } catch (_) {
    return '';
  }
}

/* ----- Japanese: furigana, pitch accent, popup dictionary ----------------- */

function isJa(key) { return /^ja/.test(key || ''); }

// Detect Japanese by content, not by track label — some releases mislabel a
// Japanese track as "en", and we still want furigana / lookup on it.
function cuesAreJapanese(cues) {
  const sample = cues.slice(0, 25).map(c => c.text).join('');
  return /[぀-ヿ㐀-鿿]/.test(sample);
}

function moraCount(reading) {
  return [...(reading || '')].filter(c => !'ゃゅょャュョ'.includes(c)).length;
}

// AJT-style pitch classes: heiban / atamadaka / nakadaka / odaka.
function pitchClass(pitch, reading) {
  if (!settings().pitch_color) return '';
  if (!pitch || !pitch.length) return '';
  const a = pitch[0], n = moraCount(reading);
  if (a === 0) return 'pa-heiban';
  if (a === 1) return 'pa-atamadaka';
  if (a >= n) return 'pa-odaka';
  return 'pa-nakadaka';
}

function rubyHtml(furi, showFuri) {
  return (furi || []).map(([tx, rt]) => (showFuri && rt)
    ? `<ruby>${escapeHtml(tx)}<rt>${escapeHtml(rt)}</rt></ruby>`
    : escapeHtml(tx)).join('');
}

function renderTokens(tokens, track = 'primary') {
  const showFuri = settings().furigana !== false;
  const lookup = settings().word_lookup !== false;
  return tokens.map(tk => {
    const inner = rubyHtml(tk.furigana, showFuri);
    if (tk.content && tk.reading) {
      const cls = ['jp-word', pitchClass(tk.pitch, tk.reading), lookup ? 'clickable' : ''].filter(Boolean).join(' ');
      return `<span class="${cls}" data-track="${track}" data-lemma="${escapeHtml(tk.lemma)}" data-reading="${escapeHtml(tk.reading || '')}" data-pos="${escapeHtml(tk.pos || '')}">${inner}</span>`;
    }
    return `<span class="jp-plain">${inner}</span>`;
  }).join('');
}

async function tokenizeCues(cues) {
  if (!cues.length) return [];
  try {
    const data = await post('/api/jp/tokenize', { texts: cues.map(c => c.text) });
    state.jpLayerErrorShown = false;
    return data.results || [];
  } catch (error) {
    if (!state.jpLayerErrorShown) {
      state.jpLayerErrorShown = true;
      showToast(`Popup dictionary unavailable: ${error.message}`);
    }
    return [];
  }
}

function currentLearningMode() {
  const experience = state.learningMode || 'watch';
  if (!state.captionsOn) return 'audio_only';
  const primary = isJa(state.primaryKey) ? 'jp' : (state.primaryKey ? 'en' : 'none');
  const secondary = isJa(state.secondaryKey) ? 'jp' : (state.secondaryKey ? 'en' : 'none');
  return `${experience}_${primary}_primary_${secondary}_secondary`;
}

// Which sensory channels actually carried the word. The scheduler weights
// these differently -- hearing a word while reading it encodes better than
// either alone -- so this has to describe the channels, not the UI mode.
// `currentLearningMode()` above is a descriptive analytics label and is
// deliberately not reused here: it encodes which subtitle tracks were on,
// which is a different question.
function currentModality() {
  const player = $('player');
  const audible = Boolean(player) && !player.paused && !player.muted && player.volume > 0;
  if (!state.captionsOn) return audible ? 'audio_only' : 'text_only';
  return audible ? 'audio_text' : 'text_only';
}

function queueWordEvent(kind, token, count = 1) {
  if (!token?.lemma) return;
  state.wordEventBuffer.push({
    kind,
    lemma: token.lemma,
    reading: token.reading || '',
    pos: token.pos || '',
    count,
    mode: currentLearningMode(),
    modality: currentModality(),
    video: state.selectedEpisode?.video || '',
    title: state.selectedEpisode?.title || '',
    created: Math.floor(Date.now() / 1000),
    sentence: token.sentence || '',
    cue_start: token.cue_start || 0,
    cue_end: token.cue_end || 0,
  });
  if (state.wordEventBuffer.length >= 80) flushWordEvents();
}

async function flushWordEvents() {
  if (!state.wordEventBuffer.length) return;
  const events = state.wordEventBuffer.splice(0, 500);
  try {
    await post('/api/word-events', { events });
  } catch {
    state.wordEventBuffer.unshift(...events.slice(-500));
  }
}

function recordCueExposure(primaryIndex, secondaryIndex) {
  const player = $('player');
  if (player.paused || player.muted || player.volume === 0 || player.readyState < 3 || document.hidden) return;
  const key = `${state.selectedEpisode?.video || ''}|${primaryIndex}|${secondaryIndex}|${currentLearningMode()}`;
  if (key === state.lastExposureKey) return;
  state.lastExposureKey = key;
  const tokens = [
    ...(primaryIndex >= 0 ? (state.tokens[primaryIndex] || []).map(token => ({
      ...token, sentence: state.cues[primaryIndex]?.text || '',
      cue_start: state.cues[primaryIndex]?.start || 0, cue_end: state.cues[primaryIndex]?.end || 0,
    })) : []),
    ...(secondaryIndex >= 0 ? (state.tokens2[secondaryIndex] || []).map(token => ({
      ...token, sentence: state.cues2[secondaryIndex]?.text || '',
      cue_start: state.cues2[secondaryIndex]?.start || 0, cue_end: state.cues2[secondaryIndex]?.end || 0,
    })) : []),
  ];
  const unique = new Map();
  tokens.filter(t => t.content && t.lemma).forEach(t => unique.set(`${t.lemma}\u241f${t.reading || ''}\u241f${t.pos || ''}`, t));
  unique.forEach(token => queueWordEvent('possible_encounter', token));
}

function tokenFromElement(element) {
  return {
    lemma: element?.dataset.lemma || '',
    reading: element?.dataset.reading || '',
    pos: element?.dataset.pos || '',
  };
}

function pitchText(pitch) {
  return (pitch || []).map(p => `${p.reading}[${p.accents.join(',')}]`).join(' ');
}

async function openDict(word, sentence, evt, token = {}) {
  const pop = $('dictPopup');
  if (state.learningMode === 'study') $('player').pause();
  // In fullscreen only the fullscreen element's subtree renders, so move the
  // popup into it; otherwise keep it on <body>.
  const fsEl = document.fullscreenElement || document.webkitFullscreenElement;
  const host = fsEl || document.body;
  if (pop.parentElement !== host) host.appendChild(pop);
  state.dictContext = { word, sentence, token };
  const cue = state.cues[state.activeCue];
  queueWordEvent('notice', {
    lemma: word, reading: token.reading || '', pos: token.pos || '', sentence,
    cue_start: cue?.start || 0, cue_end: cue?.end || 0,
  });
  pop.innerHTML = '<div class="dict-loading">…</div>';
  pop.hidden = false;
  $('videoWrap').classList.add('dict-open');
  positionDict(pop, evt);
  try {
    const configuredSources = settings().dictionary_sources;
    const activeSources = Array.isArray(configuredSources) && configuredSources.length
      ? configuredSources : ['local'];
    const data = await api(`/api/jp/lookup?q=${encodeURIComponent(word)}&sources=${encodeURIComponent(activeSources.join(','))}`);
    renderDict(word, data.entries || []);
    positionDict(pop, evt);
  } catch (e) {
    pop.innerHTML = `<div class="dict-loading">${escapeHtml(e.message)}</div>`;
  }
}

function positionDict(pop, evt) {
  if (matchMedia('(max-width: 620px)').matches) {
    pop.style.left = '0';
    pop.style.top = 'auto';
    return;
  }
  const pad = 12;
  const w = pop.offsetWidth || 320, h = pop.offsetHeight || 200;
  let x = (evt?.clientX ?? window.innerWidth / 2) + 8;
  let y = (evt?.clientY ?? 100) + 14;
  if (x + w + pad > window.innerWidth) x = window.innerWidth - w - pad;
  if (y + h + pad > window.innerHeight) y = (evt?.clientY ?? 100) - h - 14;
  pop.style.left = Math.max(pad, x) + 'px';
  pop.style.top = Math.max(pad, y) + 'px';
}

function dictionaryLinkMarkup(word) {
  const providers = {
    jisho: ['Jisho', `https://jisho.org/search/${encodeURIComponent(word)}`],
    weblio: ['Weblio', `https://www.weblio.jp/content/${encodeURIComponent(word)}`],
    kotobank: ['Kotobank', `https://kotobank.jp/word/${encodeURIComponent(word)}`],
    jpdb: ['JPDB', `https://jpdb.io/search?q=${encodeURIComponent(word)}`],
  };
  const links = (settings().dictionary_links || ['jisho', 'weblio', 'kotobank', 'jpdb'])
    .filter(id => providers[id])
    .map(id => `<a href="${providers[id][1]}" target="_blank" rel="noreferrer">${providers[id][0]}</a>`).join('');
  return links ? `<div class="dict-links">${links}</div>` : '';
}

function renderDict(word, entries) {
  const pop = $('dictPopup');
  const head = `<div class="dict-head"><span class="dict-term">${escapeHtml(word)}</span><button class="dict-close" id="dictClose" aria-label="Close dictionary">Close</button></div>`;
  if (!entries.length) {
    pop.innerHTML = head + '<div class="dict-empty">No dictionary entry.</div>' + dictionaryLinkMarkup(word);
    $('dictClose').onclick = closeDict;
    return;
  }
  const body = entries.slice(0, 12).map((e, idx) => {
    const term = e.kanji?.[0] || e.kana?.[0] || word;
    const reading = e.kana?.[0] || '';
    const pitch = pitchText(e.pitch);
    const senses = e.senses.map(s => `<li><span class="dict-pos">${escapeHtml((s.pos || []).join(', '))}</span> ${escapeHtml(s.gloss.join('; '))}</li>`).join('');
    return `<div class="dict-entry">
      <div class="dict-entry-head">
        <span class="dict-term">${escapeHtml(term)}</span>
        <span class="dict-reading">${escapeHtml(reading)}</span>
        ${pitch ? `<span class="dict-pitch">${escapeHtml(pitch)}</span>` : ''}
        ${e.source ? `<span class="dict-source">${escapeHtml(e.source)}</span>` : ''}
        <button class="dict-mine" data-idx="${idx}">Add to SRS</button>
      </div>
      <ul class="dict-gloss">${senses}</ul>
    </div>`;
  }).join('');
  pop.innerHTML = head + body + dictionaryLinkMarkup(word);
  $('dictClose').onclick = closeDict;
  pop.querySelectorAll('.dict-mine').forEach(btn => btn.onclick = () => {
    addWordToSrs(entries[Number(btn.dataset.idx)])
      .then(() => { btn.textContent = 'Added'; btn.disabled = true; })
      .catch(e => showToast(e.message));
  });
}

function closeDict() {
  $('dictPopup').hidden = true;
  $('videoWrap').classList.remove('dict-open');
}

async function sceneMediaForCue(cue) {
  const ep = state.selectedEpisode;
  if (state.learningMode !== 'study' || !ep || !cue) return [];
  const request = kind => post('/api/learning/media', {
    kind, video: ep.video, start: Math.max(0, cue.start - .35), end: cue.end + .45,
  }).catch(() => null);
  return (await Promise.all([request('audio'), request('screenshot')])).filter(Boolean);
}

async function addWordToSrs(entry) {
  // The native scheduler stores the word and its context directly, so none of
  // the old deck/model/field-mapping translation layer is needed.
  const expr = entry.kanji?.[0] || entry.kana?.[0] || state.dictContext?.word || '';
  const cue = state.cues[state.activeCue];
  const media = await sceneMediaForCue(cue);
  await post('/api/srs/mine', {
    lemma: expr,
    reading: entry.kana?.[0] || '',
    pos: state.dictContext?.token?.pos || '',
    glossary: entry.senses.map(s => s.gloss.join('; ')).join(' / '),
    pitch: pitchText(entry.pitch),
    sentence: state.dictContext?.sentence || '',
    video: state.selectedEpisode?.video || '',
    title: state.selectedEpisode?.title || '',
    cue_start: cue?.start || 0,
    media,
  });
  queueWordEvent('card_approved', { lemma: expr, reading: entry.kana?.[0] || '', pos: state.dictContext?.token?.pos || '' });
  flushWordEvents();
  showToast('Added to your SRS.');
  loadState().then(renderLearning);
}

function applyDictCss() {
  $('dictCustomCss').textContent = settings().dict_css || '';
}

function updateCue(force = false) {
  const overlay = $('captionOverlay');
  const player = $('player');
  const primaryTime = player.currentTime;
  const secondaryTime = player.currentTime;
  let pIdx = state.cues.findIndex(c => primaryTime >= c.start && primaryTime <= c.end);
  const sIdx = state.cues2.findIndex(c => secondaryTime >= c.start && secondaryTime <= c.end);
  const previousCue = state.cues[state.activeCue];
  if ((state.learningMode === 'study' || settings().pause_on_cue) && previousCue && pIdx !== state.activeCue
      && player.currentTime >= previousCue.end && player.currentTime <= previousCue.end + 0.75
      && state.studyPausedCue !== state.activeCue && !player.paused) {
    state.studyPausedCue = state.activeCue;
    player.currentTime = previousCue.end;
    player.pause();
    pIdx = state.activeCue;
  }
  if (state.captionsOn && subtitleShowsOverlay()) {
    const primary = pIdx >= 0 ? state.cues[pIdx].text : '';
    const primaryToks = pIdx >= 0 ? state.tokens[pIdx] : null;
    const secondary = sIdx >= 0 ? state.cues2[sIdx].text : '';
    const secondaryToks = sIdx >= 0 ? state.tokens2[sIdx] : null;
    let html = '';
    if (primary) {
      const inner = primaryToks ? renderTokens(primaryToks, 'primary') : escapeHtml(primary).replace(/\n/g, '<br>');
      html += `<div class="cap cap-primary">${inner}</div>`;
    }
    if (secondary) {
      const inner = secondaryToks ? renderTokens(secondaryToks, 'secondary') : escapeHtml(secondary).replace(/\n/g, '<br>');
      html += `<div class="cap cap-secondary">${inner}</div>`;
    }
    overlay.innerHTML = html;
    overlay.hidden = !html;
  } else {
    overlay.hidden = true;
  }
  if (pIdx < 0 && sIdx < 0) state.lastExposureKey = '';
  if (!force && pIdx === state.activeCue && sIdx === state.activeCue2) return;
  state.activeCue = pIdx;
  state.activeCue2 = sIdx;
  $('cueActions').hidden = pIdx < 0;
  document.querySelectorAll('.cue').forEach(el => el.classList.toggle('active', Number(el.dataset.index) === pIdx));
  scrollActiveTranscriptCue(force);
  recordCueExposure(pIdx, sIdx);
}

function scrollActiveTranscriptCue(force = false) {
  if (!subtitleShowsSidecar() || state.activeCue < 0) return;
  if (!force && Date.now() < state.transcriptUserScrollUntil) return;
  const container = document.querySelector('.transcript');
  const cue = document.querySelector(`#transcriptBody .cue[data-index="${state.activeCue}"]`);
  if (!container || !cue || container.scrollHeight <= container.clientHeight) return;
  const cueRect = cue.getBoundingClientRect();
  const containerRect = container.getBoundingClientRect();
  const top = container.scrollTop + cueRect.top - containerRect.top
    - container.clientHeight / 2 + cueRect.height / 2;
  container.scrollTo({ top: Math.max(0, top), behavior: force ? 'auto' : 'smooth' });
}

async function queueSubtitleSync() {
  const ep = state.selectedEpisode;
  if (!ep || !state.primaryKey || !ep.subs?.[state.primaryKey]) {
    showToast('Select a subtitle track first.');
    return;
  }
  const keys = [state.primaryKey, state.secondaryKey].filter((key, index, all) => key && all.indexOf(key) === index);
  const tracks = keys.map(key => {
    const track = (ep.subtitle_tracks || []).find(item => item.key === key || item.path === ep.subs[key]);
    return { path: ep.subs[key], language: track?.language || key };
  });
  await post('/api/subtitle-sync/jobs', { video: ep.video, tracks });
  await pollSubtitleSync(true);
  showToast('Audio-grounded subtitle calibration queued. You can keep watching.');
}

function selectedSyncTrack() {
  const ep = state.selectedEpisode;
  const path = ep?.subs?.[state.primaryKey];
  return (state.subtitleSync?.tracks || []).find(track => track.relative_path === path) || null;
}

function subtitleStageLabel(track) {
  const stage = track?.sync_state || track?.stage || 'raw';
  return stage.replaceAll('_', ' ').replace(/^./, value => value.toUpperCase());
}

function trackFileName(track) {
  return (track.relative_path || '').split('/').pop();
}

// Human explanation of what is actually happening to this track's timing, and
// why. The engine only auto-applies when very confident, so "computed but not
// applied" is a normal and common state that needs to be legible.
function trackTimingState(track) {
  const accepted = Boolean(track.accepted_at);
  if (track.sync_status === 'ready') return { label: 'Engine timing applied', tone: 'ok' };
  if (track.sync_status === 'review' && accepted) return { label: 'Engine timing applied (you accepted it)', tone: 'ok' };
  if (track.sync_status === 'review') return { label: 'Alignment computed but not applied', tone: 'warn' };
  if (track.sync_status === 'rejected') return { label: track.mismatch_reason || 'Could not align this track', tone: 'bad' };
  if (track.sync_status === 'failed') return { label: track.error || 'Analysis failed', tone: 'bad' };
  if (['queued', 'preflight', 'vad', 'transcribing_ja', 'translating_en', 'aligning'].includes(track.sync_status)) {
    return { label: subtitleStageLabel(track), tone: 'busy' };
  }
  return { label: 'Raw timing (not analyzed)', tone: '' };
}

function trackQualityNote(track) {
  if (!track.sync_id) return `${track.dialogue_count || 0} dialogue cues`;
  const bits = [];
  if (track.confidence != null) bits.push(`${Math.round(track.confidence * 100)}% confidence`);
  if (track.coverage != null) bits.push(`${Math.round(track.coverage * 100)}% covered`);
  if (track.median_residual_ms != null) bits.push(`±${Math.round(track.median_residual_ms)} ms`);
  if (track.anchors) bits.push(`${track.anchors} anchors`);
  return bits.join(' · ');
}

// Tracks whose alignment is good enough to lend to another track.
function alignmentDonors(tracks, exclude) {
  return tracks.filter(t => t.id !== exclude
    && t.sync_id
    && (t.sync_status === 'ready' || (t.sync_status === 'review')));
}

function renderSubtitleStatus() {
  const status = state.subtitleSync;
  const tracks = status?.tracks || [];
  const selected = selectedSyncTrack();
  const active = tracks.some(track => ['queued', 'preflight', 'vad', 'transcribing_ja', 'translating_en', 'aligning'].includes(track.sync_status));
  $('subtitleStatusLabel').textContent = selected ? subtitleStageLabel(selected) : 'Subtitle timing';
  $('subtitleStatusBtn').classList.toggle('working', active);
  $('subtitleStatusBtn').classList.toggle('ready', selected?.sync_status === 'ready' || Boolean(selected?.accepted_at));
  $('subtitleSyncSummary').textContent = active
    ? `${Math.round(Number(status.progress || 0) * 100)}% complete${status.eta_seconds ? ` · about ${Math.ceil(status.eta_seconds / 60)} min remaining` : ''}`
    : 'Each track is timed independently. Adjust any of them below.';

  const inUse = new Set(Object.values(state.selectedEpisode?.subs || {}));
  const shown = tracks.filter(track => inUse.has(track.relative_path));
  const list = shown.length ? shown : tracks;

  $('subtitleTrackStatus').innerHTML = list.map(track => {
    const state_ = trackTimingState(track);
    const busy = state_.tone === 'busy';
    const progress = busy ? Math.round(Number(track.progress || 0) * 100) : 100;
    const delta = Number(track.adjustment?.delta_ms || 0);
    const anchorCount = (track.adjustment?.anchors || []).length;
    const donors = alignmentDonors(list, track.id);

    const actions = [];
    if (track.sync_status === 'review') {
      actions.push(`<button class="text-btn ${track.accepted_at ? '' : 'primary'}" data-act="accept" data-track="${track.id}" data-sync="${track.sync_id}" data-on="${track.accepted_at ? '' : '1'}">${track.accepted_at ? 'Revert to raw' : 'Use this timing'}</button>`);
    }
    if (!busy && donors.length && (track.sync_status === 'rejected' || track.sync_status === 'failed' || !track.sync_id)) {
      const donor = donors[0];
      actions.push(`<button class="text-btn primary" data-act="borrow" data-track="${track.id}" data-path="${escapeHtml(track.relative_path)}" data-lang="${escapeHtml(track.language || '')}" data-from="${donor.id}">Copy timing from ${escapeHtml((donor.language || 'other').toUpperCase())}</button>`);
    }
    if (!busy) {
      actions.push(`<button class="text-btn" data-act="analyze" data-track="${track.id}" data-path="${escapeHtml(track.relative_path)}" data-lang="${escapeHtml(track.language || '')}">${track.sync_id ? 'Re-analyze' : 'Analyze'}</button>`);
    }

    return `<div class="subtitle-track-card ${state_.tone}">
      <div class="track-head">
        <strong>${escapeHtml((track.language || 'und').toUpperCase())}</strong>
        <span class="fineprint">${escapeHtml(trackFileName(track))}</span>
      </div>
      <div class="track-state">${escapeHtml(state_.label)}</div>
      <div class="fineprint track-quality">${escapeHtml(trackQualityNote(track))}</div>
      ${busy ? `<div class="sync-progress"><span style="width:${progress}%"></span></div>` : ''}
      <div class="track-offset">
        <button class="text-btn" data-act="nudge" data-track="${track.id}" data-ms="-500">-0.5s</button>
        <button class="text-btn" data-act="nudge" data-track="${track.id}" data-ms="-100">-0.1s</button>
        <span class="offset-value">${delta >= 0 ? '+' : ''}${delta} ms${anchorCount ? ` · ${anchorCount} anchors` : ''}</span>
        <button class="text-btn" data-act="nudge" data-track="${track.id}" data-ms="100">+0.1s</button>
        <button class="text-btn" data-act="nudge" data-track="${track.id}" data-ms="500">+0.5s</button>
        <button class="text-btn" data-act="match" data-track="${track.id}">Match cue to now</button>
      </div>
      <div class="track-actions">${actions.join('')}
        <button class="text-btn" data-act="undo" data-track="${track.id}">Undo</button>
        <button class="text-btn danger" data-act="reset" data-track="${track.id}">Reset</button>
      </div>
    </div>`;
  }).join('') || '<div class="empty">No subtitle tracks are loaded for this episode.</div>';

  $('subtitleTrackStatus').querySelectorAll('[data-act]').forEach(btn => {
    btn.onclick = () => handleTrackAction(btn).catch(error => showToast(error.message));
  });
}

async function handleTrackAction(btn) {
  const ep = state.selectedEpisode;
  if (!ep) return;
  const trackId = btn.dataset.track;
  const act = btn.dataset.act;
  btn.disabled = true;
  try {
    if (act === 'nudge') {
      await post('/api/subtitle-sync/adjustment', { video: ep.video, track_id: trackId, nudge_ms: Number(btn.dataset.ms) });
    } else if (act === 'match') {
      const cue = state.cues[state.activeCue];
      if (!cue) return showToast('Play to a line first, then match it.');
      await post('/api/subtitle-sync/anchor', {
        video: ep.video, track_id: trackId,
        cue_id: `${trackId}:${state.activeCue}`,
        subtitle_ms: Math.round(cue.start * 1000),
        video_ms: Math.round($('player').currentTime * 1000),
      });
    } else if (act === 'undo') {
      await post('/api/subtitle-sync/undo', { video: ep.video, track_id: trackId });
    } else if (act === 'reset') {
      await post('/api/subtitle-sync/reset', { video: ep.video, track_id: trackId });
    } else if (act === 'accept') {
      await post('/api/subtitle-sync/accept', { sync_id: btn.dataset.sync, accepted: Boolean(btn.dataset.on) });
    } else if (act === 'borrow') {
      const result = await post('/api/subtitle-sync/borrow', {
        video: ep.video, path: btn.dataset.path, language: btn.dataset.lang, from_track_id: btn.dataset.from,
      });
      showToast(`Copied timing using ${result.anchors} matched lines.`);
    } else if (act === 'analyze') {
      await post('/api/subtitle-sync/jobs', {
        video: ep.video, tracks: [{ path: btn.dataset.path, language: btn.dataset.lang }],
      });
      showToast('Analysis queued. You can keep watching.');
    }
    await pollSubtitleSync(true);
    await loadPlayerSubs(ep);
  } finally {
    btn.disabled = false;
  }
}

async function pollSubtitleSync(force = false) {
  clearTimeout(state.subtitleSyncTimer);
  const ep = state.selectedEpisode;
  if (!ep) return;
  const status = await api(`/api/subtitle-sync/status?video=${encodeURIComponent(ep.video)}`);
  if (state.selectedEpisode !== ep) return;
  const previousRevision = state.subtitleRevision;
  state.subtitleSync = status;
  state.subtitleRevision = (status.tracks || []).map(track => `${track.id}:${track.revision || 0}`).join('|');
  renderSubtitleStatus();
  if (previousRevision && previousRevision !== state.subtitleRevision) await loadPlayerSubs(ep);
  const active = (status.tracks || []).some(track => ['queued', 'preflight', 'vad', 'transcribing_ja', 'translating_en', 'aligning'].includes(track.sync_status));
  if (active || force && !(status.tracks || []).length) {
    state.subtitleSyncTimer = setTimeout(() => pollSubtitleSync().catch(() => {}), active ? 2500 : 1000);
  }
}


/* ----- Custom video player ------------------------------------------------ */

function fmtClock(s) {
  s = Math.max(0, Math.floor(s || 0));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return (h ? `${h}:${String(m).padStart(2, '0')}` : `${m}`) + `:${String(sec).padStart(2, '0')}`;
}

function setCaptions(on) {
  state.captionsOn = on;
  $('vpCaptions').classList.toggle('active', on);
  updateCue();
}

function subtitlePresentation() {
  const mode = settings().subtitle_mode;
  return mode === 'overlay' || mode === 'both' ? mode : 'sidecar';
}

function subtitleShowsOverlay() {
  return ['overlay', 'both'].includes(subtitlePresentation());
}

function subtitleShowsSidecar() {
  return ['sidecar', 'both'].includes(subtitlePresentation());
}

function applySubtitlePlacement() {
  const mode = subtitlePresentation();
  $('playerView').dataset.subtitleMode = mode;
  // The normal player always keeps the transcript workspace visible so track
  // selection and cue navigation are never lost. This setting only determines
  // how subtitles are presented after entering fullscreen.
  document.querySelector('.transcript').hidden = false;
}

/* ----- Watch together ---------------------------------------------------- */

function watchMedia(ep = state.selectedEpisode) {
  if (!ep) return null;
  return {
    title: ep.title || '', season: Number(ep.season || 0), episode: Number(ep.episode || 0),
    video: ep.video || '',
    duration: Number($('player')?.duration || 0),
  };
}

function watchMediaKey(media) {
  return `${String(media?.title || '').trim().toLocaleLowerCase()}|${Number(media?.season || 0)}|${Number(media?.episode || 0)}`;
}

function findWatchEpisode(media) {
  if (media?.video) {
    const exact = state.episodes.find(episode => episode.video === media.video);
    if (exact) return exact;
  }
  const key = watchMediaKey(media);
  return state.episodes.find(episode => watchMediaKey(episode) === key) || null;
}

function isWatchHost() {
  return Boolean(state.watchRoom && state.watchRoom.host_id === state.auth?.user?.id);
}

function watchMember() {
  return state.watchRoom?.members?.find(member => member.id === state.auth?.user?.id) || null;
}

function roomAvatarUrl(member) {
  return member.avatar_version
    ? `/api/profile/avatar/${encodeURIComponent(member.profile_id)}?v=${encodeURIComponent(member.avatar_version)}`
    : '';
}

function rememberWatchRoom(room) {
  state.watchRoom = room || null;
  if (room?.code) localStorage.setItem(WATCH_ROOM_CACHE_KEY, room.code);
  else localStorage.removeItem(WATCH_ROOM_CACHE_KEY);
  $('watchTogetherBtn').classList.toggle('active', Boolean(room));
  if (!room) {
    state.watchAppliedRevision = 0;
    state.watchNeedsGesture = false;
  }
  renderWatchRoom();
}

function renderWatchMembers(container, room, compact = false) {
  container.innerHTML = '';
  room.members.forEach(member => {
    const row = document.createElement('div');
    row.className = compact ? 'watch-dock-member' : 'watch-member';
    const avatar = document.createElement('div');
    avatar.className = 'watch-member-avatar';
    const fallback = document.createElement('span');
    fallback.textContent = (member.display_name || 'U').slice(0, 1).toUpperCase();
    avatar.appendChild(fallback);
    const avatarUrl = roomAvatarUrl(member);
    if (avatarUrl) {
      const image = document.createElement('img');
      image.alt = '';
      image.src = avatarUrl;
      image.onerror = () => image.remove();
      avatar.appendChild(image);
    }
    const copy = document.createElement('div');
    copy.className = 'watch-member-copy';
    const name = document.createElement('strong');
    name.textContent = member.display_name;
    const status = document.createElement('small');
    status.textContent = member.is_host ? 'Host' : (!member.media_available ? 'Missing episode' : member.ready ? 'Ready' : 'Loading');
    copy.append(name, status);
    const presence = document.createElement('span');
    presence.className = `watch-presence${member.online ? ' online' : ''}`;
    presence.title = member.online ? 'Online' : 'Disconnected';
    row.append(avatar, copy, presence);
    container.appendChild(row);
  });
}

function renderWatchChat(room) {
  const chat = $('watchChatMessages');
  const nearBottom = chat.scrollHeight - chat.scrollTop - chat.clientHeight < 50;
  chat.innerHTML = '';
  for (const message of room.messages || []) {
    const row = document.createElement('div');
    row.className = `watch-chat-message${message.sender_id === state.auth?.user?.id ? ' own' : ''}`;
    const name = document.createElement('strong');
    name.textContent = message.display_name;
    const text = document.createElement('span');
    text.textContent = message.text;
    row.append(name, text);
    chat.appendChild(row);
  }
  if (!(room.messages || []).length) chat.innerHTML = '<div class="watch-chat-empty">No messages yet.</div>';
  if (nearBottom) chat.scrollTop = chat.scrollHeight;
}

function renderWatchRoom() {
  const room = state.watchRoom;
  const episode = state.selectedEpisode;
  $('watchEpisodeLabel').textContent = episode
    ? `${episode.title} - ${epLabel(episode)}`
    : 'Choose an episode before creating a room.';
  $('watchRoomSetup').hidden = Boolean(room);
  $('watchRoomActive').hidden = !room;
  $('watchRoomDock').hidden = !room;
  $('createWatchRoomBtn').disabled = !episode;
  if (!room) return;
  $('activeWatchCode').textContent = room.code;
  const localEpisode = findWatchEpisode(room.media);
  const ready = room.members.filter(member => member.ready && member.online).length;
  const online = room.members.filter(member => member.online).length;
  const role = isWatchHost() ? 'You are hosting.' : `Hosted by ${room.members.find(member => member.id === room.host_id)?.display_name || 'another viewer'}.`;
  $('watchRoomStatus').textContent = localEpisode
    ? `${role} ${ready} of ${online} online viewers ready.`
    : `${role} This episode is not available in your library.`;
  renderWatchMembers($('watchMemberList'), room);
  renderWatchMembers($('watchDockMembers'), room, true);
  $('watchDockCode').textContent = room.code;
  const transport = room.playback?.paused ? `Paused at ${fmtClock(room.playback.position)}` : `Playing from ${fmtClock(room.playback.position)}`;
  $('watchDockStatus').textContent = `${role} ${transport}${state.watchNeedsGesture ? ' · Tap the player to allow playback' : ''}`;
  renderWatchChat(room);
}

async function sendWatchChat() {
  const room = state.watchRoom;
  const input = $('watchChatInput');
  const message = input.value.trim();
  if (!room || !message) return;
  input.value = '';
  const result = await post(`/api/watch/rooms/${encodeURIComponent(room.code)}/chat`, { text: message });
  rememberWatchRoom(result.room);
}

function openWatchTogether() {
  renderWatchRoom();
  $('watchTogetherDialog').showModal();
}

async function createWatchRoom() {
  const media = watchMedia();
  if (!media) throw new Error('Choose an episode first.');
  const player = $('player');
  const result = await post('/api/watch/rooms', {
    media,
    playback: { position: player.currentTime || 0, paused: player.paused, rate: player.playbackRate || 1 },
  });
  rememberWatchRoom(result.room);
  showToast(`Watch room ${result.room.code} created.`);
}

async function joinWatchRoom() {
  const code = $('watchRoomCode').value.trim().toUpperCase();
  if (code.length !== 8) throw new Error('Enter the 8-character room code.');
  const result = await post('/api/watch/rooms/join', { code, ready: false, media_available: false });
  $('watchRoomCode').value = '';
  rememberWatchRoom(result.room);
  await applyWatchPlayback(result.room);
  showToast(`Joined watch room ${result.room.code}.`);
}

async function leaveWatchRoom() {
  const code = state.watchRoom?.code;
  if (code) await post(`/api/watch/rooms/${encodeURIComponent(code)}/leave`).catch(() => {});
  clearTimeout(state.watchCorrectionTimer);
  rememberWatchRoom(null);
  showToast('Left the watch room.');
}

async function watchHeartbeat(forceReady = null) {
  const room = state.watchRoom;
  if (!room) return;
  const episode = findWatchEpisode(room.media);
  const matching = episode && state.selectedEpisode?.video === episode.video;
  const ready = forceReady == null
    ? Boolean(matching && $('player').readyState >= 2)
    : Boolean(forceReady && matching);
  const result = await post(`/api/watch/rooms/${encodeURIComponent(room.code)}/heartbeat`, {
    ready, media_available: Boolean(episode),
  });
  rememberWatchRoom(result.room);
}

async function applyWatchPlayback(room) {
  if (!room || room.host_id === state.auth?.user?.id) return;
  const episode = findWatchEpisode(room.media);
  if (!episode) {
    if (watchMember()?.media_available) watchHeartbeat(false).catch(() => {});
    return;
  }
  if (state.selectedEpisode?.video !== episode.video) {
    if (state.watchMediaLoading) return;
    state.watchMediaLoading = true;
    startPlayer(episode);
    setTimeout(() => { state.watchMediaLoading = false; }, 500);
    return;
  }
  const player = $('player');
  if (player.readyState < 1) return;
  const playback = room.playback || {};
  const revision = Number(room.revision || 0);
  const transportChanged = revision > state.watchAppliedRevision;
  const elapsed = playback.paused ? 0 : Math.max(0, Number(room.server_ms || 0) - Number(playback.updated_ms || 0)) / 1000;
  const target = Math.max(0, Number(playback.position || 0) + elapsed * Number(playback.rate || 1));
  const drift = target - player.currentTime;
  state.watchApplying = true;
  clearTimeout(state.watchCorrectionTimer);
  if ((transportChanged || !playback.paused) && Math.abs(drift) > 0.8) player.currentTime = Math.min(player.duration || target, target);
  const baseRate = Number(playback.rate || 1);
  if (!playback.paused && Math.abs(drift) > 0.18 && Math.abs(drift) <= 0.8) {
    player.playbackRate = Math.max(0.25, Math.min(4, baseRate * (drift > 0 ? 1.05 : 0.95)));
    state.watchCorrectionTimer = setTimeout(() => {
      if (state.watchRoom && !isWatchHost()) player.playbackRate = baseRate;
    }, 1400);
  } else {
    player.playbackRate = baseRate;
  }
  if (transportChanged && playback.paused && !player.paused) player.pause();
  if (transportChanged && !playback.paused && player.paused) {
    player.play().then(() => {
      state.watchNeedsGesture = false;
      renderWatchRoom();
    }).catch(() => {
      state.watchNeedsGesture = true;
      renderWatchRoom();
    });
  }
  state.watchAppliedRevision = Math.max(state.watchAppliedRevision, revision);
  state.watchApplying = false;
  const member = watchMember();
  if (!member?.ready || !member?.media_available) watchHeartbeat(true).catch(() => {});
}

async function pollWatchRoom() {
  const code = state.watchRoom?.code;
  if (!code) return;
  try {
    const result = await api(`/api/watch/rooms/${encodeURIComponent(code)}`);
    rememberWatchRoom(result.room);
    await applyWatchPlayback(result.room);
  } catch (error) {
    if (/not found|expired/i.test(error.message)) rememberWatchRoom(null);
  }
}

async function restoreWatchRoom() {
  const code = localStorage.getItem(WATCH_ROOM_CACHE_KEY);
  if (!code) return;
  try {
    const result = await api(`/api/watch/rooms/${encodeURIComponent(code)}`);
    rememberWatchRoom(result.room);
    await applyWatchPlayback(result.room);
  } catch (_) {
    rememberWatchRoom(null);
  }
}

function queueWatchBroadcast(includeMedia = false) {
  if (!isWatchHost() || state.watchApplying) return;
  state.watchBroadcastMedia = state.watchBroadcastMedia || includeMedia;
  clearTimeout(state.watchBroadcastTimer);
  state.watchBroadcastTimer = setTimeout(broadcastWatchState, 120);
}

async function broadcastWatchState() {
  const room = state.watchRoom;
  if (!room || !isWatchHost() || !state.selectedEpisode) return;
  const player = $('player');
  const body = {
    playback: { position: player.currentTime || 0, paused: player.paused, rate: player.playbackRate || 1 },
  };
  if (state.watchBroadcastMedia) body.media = watchMedia();
  state.watchBroadcastMedia = false;
  try {
    const result = await post(`/api/watch/rooms/${encodeURIComponent(room.code)}/state`, body);
    rememberWatchRoom(result.room);
  } catch (error) {
    showToast(error.message);
  }
}

function playerFsEl() {
  return document.fullscreenElement || document.webkitFullscreenElement;
}

async function toggleFullscreen() {
  const wrap = $('videoWrap');
  if (subtitleShowsSidecar()) {
    if (playerFsEl()) {
      await (document.exitFullscreen || document.webkitExitFullscreen).call(document);
      return;
    }
    const view = $('playerView');
    view.classList.add('sidecar-theater');
    document.body.classList.add('theater-open');
    try {
      const request = view.requestFullscreen || view.webkitRequestFullscreen;
      if (!request) throw new Error('Fullscreen is unavailable in this browser.');
      await request.call(view);
      try { await screen.orientation?.lock?.('landscape'); } catch (_) {}
      scrollActiveTranscriptCue(true);
    } catch (error) {
      exitSidecarTheater();
      showToast(error?.message || 'Fullscreen could not be opened.');
    }
    showControls();
    return;
  }
  exitSidecarTheater();
  if (playerFsEl()) {
    await (document.exitFullscreen || document.webkitExitFullscreen).call(document);
  } else {
    await (wrap.requestFullscreen || wrap.webkitRequestFullscreen).call(wrap);
    try { await screen.orientation?.lock?.('landscape'); } catch (_) {}
  }
}

function exitSidecarTheater() {
  const view = $('playerView');
  if (!view) return;
  view.classList.remove('sidecar-theater');
  document.body.classList.remove('theater-open');
  if ($('vpFs')) $('vpFs').textContent = 'Full';
}

function updatePlayIcon() {
  const paused = $('player').paused;
  $('vpPlay').textContent = paused ? 'Play' : 'Pause';
  $('videoWrap').classList.toggle('vp-paused', paused);
}

let vpHideTimer = null;
function showControls() {
  $('videoWrap').classList.remove('vp-idle');
  clearTimeout(vpHideTimer);
  if (!$('player').paused) vpHideTimer = setTimeout(() => $('videoWrap').classList.add('vp-idle'), 2600);
}

function wirePlayer() {
  const player = $('player');
  const wrap = $('videoWrap');
  const seek = $('vpSeek');
  const togglePlay = () => {
    if (state.watchRoom && !isWatchHost()) {
      if (state.watchNeedsGesture && !state.watchRoom.playback?.paused) {
        player.play().then(() => { state.watchNeedsGesture = false; renderWatchRoom(); }).catch(() => {});
      } else {
        showToast('The room host controls playback.');
      }
      return;
    }
    if (player.paused) player.play().catch(error => showToast(error?.message || 'Playback needs a tap.'));
    else player.pause();
  };
  let surfaceClickTimer = null;

  function updateVolIcon() {
    $('vpMute').innerHTML = (player.muted || player.volume === 0) ? ICON_MUTED : ICON_VOL;
  }

  $('vpPlay').onclick = togglePlay;
  $('vpBigPlay').onclick = togglePlay;
  player.addEventListener('click', () => {
    clearTimeout(surfaceClickTimer);
    surfaceClickTimer = setTimeout(() => {
      if (wrap.classList.contains('vp-idle')) showControls();
      else togglePlay();
    }, 180);
  });
  player.addEventListener('dblclick', () => {
    clearTimeout(surfaceClickTimer);
    toggleFullscreen();
  });
  // Words in the on-video captions are clickable for the popup dictionary.
  $('captionOverlay').addEventListener('click', (e) => {
    const w = e.target.closest('.jp-word.clickable');
    if (!w) return;
    e.stopPropagation();
    const offset = w.dataset.track === 'secondary'
      ? state.runtimeOffsetMs + state.secondaryOffsetMs : state.runtimeOffsetMs;
    const t = player.currentTime - offset / 1000;
    const cues = w.dataset.track === 'secondary' ? state.cues2 : state.cues;
    const c = cues.find(cue => t >= cue.start && t <= cue.end);
    openDict(w.dataset.lemma, c ? c.text : '', e, tokenFromElement(w));
  });
  player.addEventListener('play', () => { updatePlayIcon(); showControls(); updateCue(true); queueWatchBroadcast(); });
  player.addEventListener('pause', () => { updatePlayIcon(); showControls(); queueWatchBroadcast(); });
  player.addEventListener('seeked', () => queueWatchBroadcast());
  player.addEventListener('ratechange', () => queueWatchBroadcast());

  $('vpBack').onclick = () => {
    if (state.watchRoom && !isWatchHost()) return showToast('The room host controls playback.');
    player.currentTime = Math.max(0, player.currentTime - 10);
  };
  $('vpFwd').onclick = () => {
    if (state.watchRoom && !isWatchHost()) return showToast('The room host controls playback.');
    player.currentTime = Math.min(player.duration || 1e9, player.currentTime + 10);
  };
  $('vpCaptions').onclick = () => setCaptions(!state.captionsOn);
  $('vpFs').onclick = toggleFullscreen;
  $('vpSpeed').onchange = () => { player.playbackRate = Number($('vpSpeed').value); };
  $('vpMute').onclick = () => { player.muted = !player.muted; updateVolIcon(); };

  const seekTo = (clientX) => {
    const d = player.duration;
    if (!d || !isFinite(d)) {
      showToast('This file can\'t be seeked (no browser copy yet).');
      return;
    }
    const r = seek.getBoundingClientRect();
    const frac = Math.min(1, Math.max(0, (clientX - r.left) / r.width));
    const target = frac * d;
    if (isFinite(target)) { player.currentTime = target; $('vpPlayed').style.width = `${frac * 100}%`; }
  };
  let scrubbing = false;
  seek.addEventListener('pointerdown', e => { scrubbing = true; seek.setPointerCapture(e.pointerId); seekTo(e.clientX); });
  seek.addEventListener('pointermove', e => {
    const r = seek.getBoundingClientRect();
    const frac = Math.min(1, Math.max(0, (e.clientX - r.left) / r.width));
    const st = $('vpScrubTime');
    st.style.left = `${frac * 100}%`;
    st.textContent = fmtClock(frac * (player.duration || 0));
    st.hidden = false;
    if (scrubbing) seekTo(e.clientX);
  });
  seek.addEventListener('pointerleave', () => { $('vpScrubTime').hidden = true; });
  window.addEventListener('pointerup', () => { scrubbing = false; });

  const updatePlayerTimeline = () => {
    const d = player.duration || 0;
    $('vpPlayed').style.width = `${(d ? player.currentTime / d : 0) * 100}%`;
    $('vpTime').textContent = `${fmtClock(player.currentTime)} / ${fmtClock(d)}`;
  };
  player.addEventListener('timeupdate', updatePlayerTimeline);
  player.addEventListener('progress', () => {
    const d = player.duration || 0;
    if (d && player.buffered.length) {
      $('vpBuffered').style.width = `${(player.buffered.end(player.buffered.length - 1) / d) * 100}%`;
    }
  });
  player.addEventListener('loadedmetadata', () => {
    $('vpSpeed').value = String(player.playbackRate || 1);
    updateVolIcon();
    updatePlayIcon();
    updatePlayerTimeline();
  });
  player.addEventListener('volumechange', updateVolIcon);

  wrap.addEventListener('mousemove', showControls);
  wrap.addEventListener('mouseleave', () => { if (!player.paused) $('videoWrap').classList.add('vp-idle'); });

  const onFsChange = () => {
    const fsElement = playerFsEl();
    const fullscreen = !!fsElement;
    if (!fullscreen && $('playerView').classList.contains('sidecar-theater')) {
      exitSidecarTheater();
    }
    wrap.classList.toggle('vp-fs', fullscreen);
    const pop = $('dictPopup');
    const host = fsElement || document.body;
    if (pop.parentElement !== host) host.appendChild(pop);
    showControls();
    $('vpFs').textContent = fullscreen ? 'Exit' : 'Full';
    if (!fullscreen) { try { screen.orientation?.unlock?.(); } catch (_) {} }
  };
  document.addEventListener('fullscreenchange', onFsChange);
  document.addEventListener('webkitfullscreenchange', onFsChange);

  document.addEventListener('keydown', e => {
    if (!$('playerView').classList.contains('active')) return;
    const tag = (e.target.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'select' || tag === 'textarea') return;
    switch (e.key) {
      case 'Escape':
        if ($('playerView').classList.contains('sidecar-theater')) exitSidecarTheater();
        else return;
        break;
      case ' ': case 'k': e.preventDefault(); togglePlay(); break;
      case 'ArrowLeft': player.currentTime = Math.max(0, player.currentTime - 5); break;
      case 'ArrowRight': player.currentTime = Math.min(player.duration || 1e9, player.currentTime + 5); break;
      case 'ArrowUp': e.preventDefault(); player.volume = Math.min(1, player.volume + 0.05); break;
      case 'ArrowDown': e.preventDefault(); player.volume = Math.max(0, player.volume - 0.05); break;
      case 'f': toggleFullscreen(); break;
      case 'c': setCaptions(!state.captionsOn); break;
      case 'm': player.muted = !player.muted; updateVolIcon(); break;
      default: return;
    }
    showControls();
  });

  updateVolIcon();
  updatePlayIcon();
  $('vpCaptions').classList.toggle('active', state.captionsOn);
  const transcript = document.querySelector('.transcript');
  const pauseTranscriptScroll = () => { state.transcriptUserScrollUntil = Date.now() + 6000; };
  transcript.addEventListener('wheel', pauseTranscriptScroll, { passive: true });
  transcript.addEventListener('touchstart', pauseTranscriptScroll, { passive: true });
}

async function saveProgress() {
  const ep = state.selectedEpisode;
  const player = $('player');
  const now = Date.now();
  const delta = state.lastProgressAt ? Math.max(0, Math.min(10, Math.round((now - state.lastProgressAt) / 1000))) : 0;
  state.lastProgressAt = now;
  if (!ep || !player.duration || player.paused || player.muted || player.volume === 0 || player.readyState < 3 || document.hidden || !delta) return;
  const update = {
    video: ep.video,
    title: ep.title,
    episode: ep.episode,
    season: ep.season,
    time: player.currentTime,
    duration: player.duration,
    seconds_delta: delta,
    mode: currentLearningMode(),
  };
  try {
    await post('/api/progress', update);
    profile().progress = profile().progress || {};
    profile().progress[ep.video] = {
      title: ep.title, season: ep.season, episode: ep.episode,
      time: player.currentTime, duration: player.duration, updated: Math.floor(now / 1000),
    };
    cacheRecentProgress();
  } catch (_) {}
}

async function mineCurrentCue() {
  const cue = state.cues[state.activeCue];
  const ep = state.selectedEpisode;
  if (!cue || !ep) return showToast('Pick a subtitle cue first.');
  const media = await sceneMediaForCue(cue);
  await post('/api/srs/mine', {
    lemma: cue.text, sentence: cue.text,
    video: ep.video, title: ep.title, cue_start: cue.start, cue_end: cue.end,
    media,
  });
  showToast('Added to your SRS.');
  await loadState();
  renderLearning();
}

function showNextEcho() {
  const echoes = (state.episodePlan?.echoes || []).slice(0, 3);
  if (state.echoIndex >= echoes.length) {
    $('echoDialog').close();
    finishEpisodeLearning(state.echoIndex);
    return;
  }
  const item = echoes[state.echoIndex];
  const context = item.context || {};
  $('echoItem').innerHTML = primerMarkup(item) + '<button class="text-btn" id="echoReplayBtn">Replay scene</button>';
  $('echoReplayBtn').onclick = () => {
    const dialog = $('echoDialog');
    const player = $('player');
    dialog.close();
    player.currentTime = Math.max(0, Number(context.cue_start || 0) + state.runtimeOffsetMs / 1000);
    player.play().catch(() => {});
    const duration = Math.max(1200, Math.min(8000, (Number(context.cue_end || 0) - Number(context.cue_start || 0) + .5) * 1000));
    setTimeout(() => { player.pause(); dialog.showModal(); }, duration);
  };
  if (!$('echoDialog').open) $('echoDialog').showModal();
}

async function answerEcho(answer) {
  const item = (state.episodePlan?.echoes || [])[state.echoIndex];
  if (!item) return;
  await post('/api/learning/events', { events: [{
    kind: 'echo', answer, lemma: item.lemma, reading: item.reading || '', pos: item.pos || '',
    sentence: item.context?.sentence || '', cue_start: item.context?.cue_start || 0,
    cue_end: item.context?.cue_end || 0, video: state.selectedEpisode?.video || '',
    title: state.selectedEpisode?.title || '',
  }] }).catch(() => {});
  state.echoIndex += 1;
  showNextEcho();
}

async function finishEpisodeLearning(echoes) {
  const ep = state.selectedEpisode;
  if (ep) {
    await post('/api/learning/episode-summary', {
      video: ep.video, title: ep.title, completed: true,
      watched_seconds: Math.round($('player').duration || 0), echoes,
    }).catch(() => {});
  }
  continueAfterEpisode();
}

function continueAfterEpisode() {
  if (!state.autoNext && !settings().auto_next) return;
  const eps = state.selectedSeries?.episodes || [];
  const idx = eps.findIndex(e => e.video === state.selectedEpisode?.video);
  const next = idx >= 0 ? eps[idx + 1] : null;
  if (next && next.video !== state.selectedEpisode?.video) {
    openPlayer(next);
    $('player').addEventListener('canplay', () => $('player').play().catch(() => {}), { once: true });
  }
}

function handleEpisodeEnded() {
  // Recall the words this episode just taught, while its context is still
  // available. Nothing used to start this loop, so the prompt was unreachable
  // and words could not advance without being mined by hand.
  const echoes = state.episodePlan?.echoes || [];
  if (!echoes.length) return finishEpisodeLearning(0);
  state.echoIndex = 0;
  showNextEcho();
}

function statusChip(s) {
  const st = (s.status || '').toUpperCase();
  if (st === 'FINISHED') return '<span class="hchip" title="Catalog status">finished airing</span>';
  if (st === 'RELEASING') return '<span class="hchip warn" title="Catalog status">currently airing</span>';
  if (st) return `<span class="hchip">${escapeHtml(st.toLowerCase())}</span>`;
  return '';
}

function hydrateDiscover() {
  const d = state.config?.discover || {};
  const a = state.config?.acquisition || {};
  $('discoverEnabled').checked = !!d.enabled;
  $('discoverSort').value = d.sort || 'SCORE_DESC';
  $('discoverCount').value = d.count ?? 8;
  $('discoverMinScore').value = d.min_score ?? 75;
  $('discoverFinished').checked = d.finished_only !== false;
  $('discoverExcludeNsfw').checked = d.exclude_nsfw !== false;
  $('discoverMinYear').value = d.min_year || 1990;
  $('discoverMaxYear').value = d.max_year || '';
  $('discoverMaxEpisodes').value = d.max_episodes || '';
  $('discoverPriorityMode').value = d.priority_mode || 'balanced';
  $('discoverPreferredGenres').value = (d.preferred_genres || []).join(', ');
  $('discoverExcludedGenres').value = (d.excluded_genres || []).join(', ');
  $('acquisitionAudio').value = a.audio_policy || 'japanese_only';
  $('acquisitionSubs').value = a.subtitle_policy || 'english_required';
  $('acquisitionGroups').value = (a.trusted_groups || ['SubsPlease', 'Erai-raws', 'HorribleSubs', 'Commie']).join(', ');
  $('acquisitionSeriesLimit').value = a.max_per_series ?? 2;
  $('acquisitionDailySeriesLimit').value = a.max_new_series_per_day ?? 2;
  $('acquisitionGlobalLimit').value = a.max_pending_global ?? 8;
  $('acquisitionMovies').checked = !!a.allow_movies;
  $('acquisitionOvas').checked = !!a.allow_ovas;
  $('acquisitionBatches').checked = !!a.allow_batches;
  $('acquisitionCompatibility').value = a.browser_native_only === false ? 'any' : 'browser';
}

function candidateStatus(status) {
  if (status === 'accepted') return '<span class="hchip ok">accepted</span>';
  if (status === 'rejected') return '<span class="hchip bad">rejected</span>';
  return '<span class="hchip warn">review</span>';
}

function renderCandidates() {
  const scan = state.candidateScan || {};
  const counts = scan.counts || {};
  $('candidateScan').textContent = scan.generated
    ? `${scan.dry_run ? 'preview' : 'live'} • ${counts.accepted || 0} accepted • ${counts.rejected || 0} rejected • ${counts.needs_review || 0} review`
    : 'No scan yet';
  const list = $('candidateList');
  list.innerHTML = '';
  state.candidates.forEach(c => {
    const row = document.createElement('div');
    row.className = 'stack-row';
    const action = c.action ? ` • ${escapeHtml(c.action)}` : '';
    const approve = c.status === 'needs_review'
      ? `<div class="stack-actions"><button class="text-btn" data-approve="${escapeHtml(c.id)}">Approve</button></div>` : '';
    row.innerHTML = `<strong>${escapeHtml(c.name || 'Unnamed candidate')}</strong>
      <span>${candidateStatus(c.status)} ${escapeHtml(c.reason || 'unclassified')}${action} • ${escapeHtml(c.series || '')}</span>${approve}`;
    row.querySelector('[data-approve]')?.addEventListener('click', async () => {
      await post('/api/candidates/approve', { id: c.id });
      showToast('Candidate queued.');
      await Promise.all([loadSources(), loadCandidates()]);
      renderSources();
      renderCandidates();
    });
    list.appendChild(row);
  });
  if (!state.candidates.length) list.innerHTML = '<div class="empty">Run a safe preview to classify candidates.</div>';
}

function renderSources() {
  hydrateDiscover();
  renderSourceMediaResults();
  renderOnDemandMediaResults();
  renderOnDemandCandidates();
  const list = $('sourceList');
  list.innerHTML = '';
  const torrentAssignments = assignTorrentsToSources();
  // Show tracked sources in the same priority order the daemon polls them.
  const ranked = state.sources
    .map((s, i) => ({ s, i }))
    .sort((a, b) => (b.s.priority || 0) - (a.s.priority || 0));
  ranked.forEach(({ s, i }, rank) => {
    const row = document.createElement('div');
    row.className = 'stack-row source-row';
    row.dataset.sourceIndex = String(i);
    const score = s.score != null ? `<span class="hchip ok">score ${s.score}</span>` : '';
    const pop = s.popularity != null ? `<span class="hchip">${(s.popularity / 1000).toFixed(0)}k fans</span>` : '';
    const prio = s.priority != null ? `<span class="hchip">prio ${s.priority}</span>` : '';
    row.innerHTML = `<strong>${rank + 1}. ${escapeHtml(s.title)}</strong>
      <span>${statusChip(s)} ${score} ${pop} ${prio} • ${escapeHtml(s.group || 'any group')} • ${escapeHtml(s.quality || 'any quality')}</span>
      ${sourceAcquisitionMarkup(s, torrentAssignments.get(i) || [])}
      <div class="stack-actions"><button class="text-btn" data-edit="${i}">Configure</button><button class="text-btn" data-up="${i}">Prioritize</button><button class="text-btn danger" data-remove="${i}">Remove</button></div>`;
    row.querySelector('[data-edit]')?.addEventListener('click', () => openSourceEditor(i));
    row.querySelector('[data-up]')?.addEventListener('click', () => moveSource(i, -1));
    row.querySelector('[data-remove]')?.addEventListener('click', () => removeSource(i));
    list.appendChild(row);
  });
  if (!state.sources.length) list.innerHTML = '<div class="empty">No tracked sources yet.</div>';
  renderTorrentList();
  if (document.querySelector('.idle-tab[data-idle-tab="guard"]')?.classList.contains('active')) renderCandidates();
}

function normalizedMatchText(value) {
  return String(value || '').normalize('NFKD').toLowerCase()
    .replace(/[\u0300-\u036f]/g, '').replace(/[^a-z0-9]+/g, ' ').trim();
}

function sourceMatchNames(source) {
  return [source.title, source.query, ...(source.aliases || [])]
    .map(normalizedMatchText)
    .filter((value, index, all) => value.length >= 5 && all.indexOf(value) === index);
}

function assignTorrentsToSources() {
  const assignments = new Map();
  state.torrents.forEach(torrent => {
    const name = normalizedMatchText(torrent.name);
    let bestIndex = -1;
    let bestScore = 0;
    state.sources.forEach((source, index) => {
      const score = Math.max(0, ...sourceMatchNames(source)
        .filter(alias => name.includes(alias)).map(alias => alias.length));
      if (score > bestScore) {
        bestScore = score;
        bestIndex = index;
      }
    });
    if (bestIndex >= 0) {
      if (!assignments.has(bestIndex)) assignments.set(bestIndex, []);
      assignments.get(bestIndex).push(torrent);
    }
  });
  return assignments;
}

function torrentPercent(torrent) {
  const value = Number.parseFloat(String(torrent.done || '').replace('%', ''));
  return Number.isFinite(value) ? Math.min(100, Math.max(0, value)) : 0;
}

function sourceAcquisitionMarkup(source, torrents) {
  if (torrents.length) {
    const rows = torrents.slice(0, 2).map(torrent => {
      const percent = torrentPercent(torrent);
      const completed = percent >= 100;
      const stateLabel = completed ? 'Downloaded' : (torrent.status || 'Downloading');
      const eta = !completed && torrent.eta && torrent.eta !== 'Unknown' ? ` · ETA ${torrent.eta}` : '';
      return `<div class="source-download"><div><strong>${escapeHtml(stateLabel)} · ${percent.toFixed(percent % 1 ? 1 : 0)}%</strong><span>${escapeHtml(torrent.have || '')}${escapeHtml(eta)}</span></div><progress max="100" value="${percent}"></progress><small>${escapeHtml(torrent.name)}</small></div>`;
    }).join('');
    const extra = torrents.length > 2 ? `<small>+${torrents.length - 2} more matching torrents</small>` : '';
    return `<div class="source-acquisition"><div class="source-acquisition-head"><span>Acquisition</span><span class="hchip ${torrents.every(t => torrentPercent(t) >= 100) ? 'ok' : 'warn'}">${torrents.every(t => torrentPercent(t) >= 100) ? 'downloaded' : 'in progress'}</span></div>${rows}${extra}</div>`;
  }

  const records = state.candidates.filter(candidate => candidate.series === source.title);
  const queued = records.filter(candidate => ['queued', 'magnet_saved'].includes(candidate.action)).length;
  const deferred = records.filter(candidate => candidate.action === 'deferred').length;
  const review = records.filter(candidate => candidate.status === 'needs_review').length;
  const libraryEpisodes = state.series.find(item => item.title === source.title)?.episodes?.length || 0;
  let label = 'not queued';
  let detail = 'Not polled yet.';
  let chip = '';
  if (queued) {
    label = 'queued';
    detail = `${queued} item${queued === 1 ? '' : 's'} sent to the download client; waiting for Transmission.`;
    chip = 'warn';
  } else if (deferred) {
    label = 'deferred';
    detail = `${deferred} candidate${deferred === 1 ? '' : 's'} deferred by queue or daily limits.`;
    chip = 'warn';
  } else if (review) {
    label = 'needs review';
    detail = `${review} candidate${review === 1 ? '' : 's'} require approval in Candidate guard.`;
    chip = 'warn';
  } else if (state.candidateScan?.generated) {
    detail = 'No matching release was queued in the latest poll.';
  }
  if (libraryEpisodes) detail += ` ${libraryEpisodes} episode${libraryEpisodes === 1 ? '' : 's'} currently in the library.`;
  return `<div class="source-acquisition source-acquisition-empty"><div class="source-acquisition-head"><span>Acquisition</span><span class="hchip ${chip}">${label}</span></div><small>${escapeHtml(detail)}</small></div>`;
}

function startSourceProgressRefresh() {
  if (state.sourceProgressTimer) clearInterval(state.sourceProgressTimer);
  state.sourceProgressTimer = setInterval(async () => {
    if (!$('sourcesView').classList.contains('active')) return;
    try {
      await Promise.all([loadTorrents(), loadCandidates()]);
      refreshSourceProgressDisplay();
    } catch (_) {}
  }, 5000);
}

function refreshSourceProgressDisplay() {
  const assignments = assignTorrentsToSources();
  document.querySelectorAll('#sourceList [data-source-index]').forEach(row => {
    const index = Number(row.dataset.sourceIndex);
    const source = state.sources[index];
    const current = row.querySelector('.source-acquisition');
    if (!source || !current) return;
    current.outerHTML = sourceAcquisitionMarkup(source, assignments.get(index) || []);
  });
  renderTorrentList();
}

function renderTorrentList() {
  const list = $('torrentList');
  list.innerHTML = '';
  const errors = state.torrents.filter(torrent => torrent.status === 'error');
  const healthy = state.torrents.filter(torrent => torrent.status !== 'error');
  const active = healthy.filter(torrent => torrentPercent(torrent) < 100);
  const completed = healthy.filter(torrent => torrentPercent(torrent) >= 100);
  const visible = [...errors, ...active, ...completed.slice(0, 5)];
  const average = active.length
    ? Math.round(active.reduce((total, torrent) => total + torrentPercent(torrent), 0) / active.length)
    : 0;
  $('torrentQueueStats').innerHTML = `<span><strong>${active.length}</strong> active</span><span><strong>${completed.length}</strong> completed</span><span><strong>${average}%</strong> active average</span>`;
  $('torrentQueueSummary').textContent = errors.length
    ? 'Transmission status is unavailable'
    : active.length
    ? `${active.length} download${active.length === 1 ? '' : 's'} currently using Transmission`
    : 'Transmission is idle';
  visible.forEach(torrent => {
    const row = document.createElement('div');
    const percent = torrentPercent(torrent);
    row.className = 'source-queue-row';
    if (torrent.status === 'error') {
      row.innerHTML = `<div><strong>Transmission unavailable</strong><span>${escapeHtml(torrent.name.replace(/^Transmission unavailable:\s*/, ''))}</span></div>`;
    } else {
      row.innerHTML = `<div><strong>${escapeHtml(torrent.name)}</strong><span>${escapeHtml(torrent.status || '')} • ${escapeHtml(torrent.have || '')}${percent < 100 ? ` • ETA ${escapeHtml(torrent.eta || 'unknown')}` : ''}</span></div><strong>${percent.toFixed(percent % 1 ? 1 : 0)}%</strong><progress max="100" value="${percent}"></progress>`;
    }
    list.appendChild(row);
  });
  if (completed.length > 5) {
    const note = document.createElement('div');
    note.className = 'fineprint';
    note.textContent = `${completed.length - 5} more completed items are hidden. Clear completed to remove their Transmission records.`;
    list.appendChild(note);
  }
  if (!state.torrents.length) list.innerHTML = '<div class="empty">Nothing queued. On-demand and Idle requests will appear here.</div>';
}

function mediaResultMarkup(media) {
  const details = [media.year, media.format?.replaceAll('_', ' '), media.episodes ? `${media.episodes} eps` : '', media.score ? `${media.score}%` : ''].filter(Boolean);
  const alternate = media.romaji !== media.title ? media.romaji : '';
  return `${media.cover ? `<img src="${escapeHtml(media.cover)}" alt="">` : '<span class="source-result-cover"></span>'}<span><strong>${escapeHtml(media.title || media.romaji || 'Untitled')}</strong><small>${escapeHtml([alternate, ...details].filter(Boolean).join(' • '))}</small></span>`;
}

function renderSourceMediaResults() {
  const list = $('sourceMediaResults');
  list.innerHTML = '';
  state.sourceSearchResults.forEach((media, index) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'source-result';
    button.innerHTML = mediaResultMarkup(media);
    button.onclick = () => selectSourceMedia(index);
    list.appendChild(button);
  });
}

function selectSourceMedia(index) {
  const media = state.sourceSearchResults[index];
  if (!media) return;
  const title = media.english || media.romaji || media.native || media.title || '';
  const query = media.romaji || media.english || title;
  const aliases = [media.english, media.romaji, media.native]
    .filter((value, i, all) => value && value !== title && all.indexOf(value) === i);
  $('sourceTitle').value = title;
  $('sourceQuery').value = query;
  $('sourceAliases').value = aliases.join(', ');
  $('sourceAnilist').value = media.id || '';
  $('sourceMediaSearchStatus').textContent = `${title} selected. Adjust any source rules, then add it to the queue.`;
  $('sourceTitle').focus();
}

async function searchSourceMedia() {
  const query = $('sourceMediaSearch').value.trim();
  if (query.length < 2) {
    state.sourceSearchResults = [];
    renderSourceMediaResults();
    $('sourceMediaSearchStatus').textContent = 'Enter at least 2 characters.';
    return;
  }
  $('sourceMediaSearchStatus').textContent = 'Searching AniList...';
  const data = await api(`/api/anilist/search?q=${encodeURIComponent(query)}`);
  state.sourceSearchResults = data.results || [];
  renderSourceMediaResults();
  $('sourceMediaSearchStatus').textContent = state.sourceSearchResults.length
    ? `${state.sourceSearchResults.length} matches. Select the right series.`
    : 'No matches. Try part of the English or romaji title.';
}

function inferredMediaSeason(media) {
  const text = [media.title, media.english, media.romaji].filter(Boolean).join(' ');
  const match = text.match(/(?:season\s*|\b)(\d+)(?:st|nd|rd|th)?\s*season|season\s*(\d+)/i);
  return Number(match?.[1] || match?.[2] || 1);
}

function renderOnDemandMediaResults() {
  const list = $('onDemandMediaResults');
  list.innerHTML = '';
  state.onDemandSearchResults.forEach((media, index) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'source-result';
    button.innerHTML = mediaResultMarkup(media);
    button.onclick = () => selectOnDemandMedia(index);
    list.appendChild(button);
  });
}

function selectOnDemandMedia(index) {
  const media = state.onDemandSearchResults[index];
  if (!media) return;
  state.onDemandSelection = media;
  state.onDemandCandidates = [];
  state.onDemandPreviewId = '';
  const title = media.english || media.romaji || media.native || media.title || '';
  const aliases = [media.english, media.romaji, media.native]
    .filter((value, i, all) => value && value !== title && all.indexOf(value) === i);
  $('onDemandQuery').value = media.romaji || media.english || title;
  $('onDemandAliases').value = aliases.join(', ');
  $('onDemandSeason').value = inferredMediaSeason(media);
  $('onDemandSearchStatus').textContent = `${title} selected. Confirm the season and matching rules.`;
  $('onDemandSelection').className = 'on-demand-selection';
  $('onDemandSelection').innerHTML = `${media.cover ? `<img src="${escapeHtml(media.cover)}" alt="">` : ''}<div><strong>${escapeHtml(title)}</strong><span>${escapeHtml([media.year, media.episodes ? `${media.episodes} episodes` : '', `season ${inferredMediaSeason(media)}`].filter(Boolean).join(' • '))}</span></div>`;
  renderOnDemandCandidates();
}

async function searchOnDemandMedia() {
  const query = $('onDemandSearch').value.trim();
  if (query.length < 2) {
    state.onDemandSearchResults = [];
    renderOnDemandMediaResults();
    $('onDemandSearchStatus').textContent = 'Enter at least 2 characters.';
    return;
  }
  $('onDemandSearchStatus').textContent = 'Searching AniList...';
  const data = await api(`/api/anilist/search?q=${encodeURIComponent(query)}`);
  state.onDemandSearchResults = data.results || [];
  renderOnDemandMediaResults();
  $('onDemandSearchStatus').textContent = state.onDemandSearchResults.length
    ? `${state.onDemandSearchResults.length} matches. Choose the exact adaptation or season.`
    : 'No matches. Try an English or romaji title.';
}

function onDemandPayload() {
  const media = state.onDemandSelection;
  if (!media) throw new Error('Select a series or season first.');
  return {
    title: media.english || media.romaji || media.native || media.title,
    query: $('onDemandQuery').value.trim(), anilist_id: media.id || null,
    expected_season: Number($('onDemandSeason').value || 0),
    quality: $('onDemandQuality').value.trim(), group: $('onDemandGroup').value.trim(),
    subcategory: $('onDemandSubcategory').value.trim() || 'eng',
    aliases: csvValues($('onDemandAliases').value),
    required_terms: csvValues($('onDemandRequired').value),
    exclude_terms: csvValues($('onDemandExcluded').value),
    allow_batches: $('onDemandBatches').checked,
    allow_ovas: $('onDemandOvas').checked, allow_movies: $('onDemandMovies').checked,
    browser_native_only: $('onDemandCompatibility').value === 'browser',
  };
}

async function previewOnDemand() {
  const button = $('onDemandPreviewBtn');
  button.disabled = true;
  button.textContent = 'Searching...';
  $('onDemandPreviewSummary').textContent = 'Searching and applying safety rules...';
  try {
    const result = await post('/api/on-demand/preview', onDemandPayload());
    state.onDemandPreviewId = result.preview_id;
    state.onDemandCandidates = result.candidates || [];
    const counts = result.counts || {};
    $('onDemandPreviewSummary').textContent = `${counts.accepted || 0} accepted • ${counts.needs_review || 0} confirmable • ${counts.rejected || 0} rejected`;
    renderOnDemandCandidates();
  } finally {
    button.disabled = false;
    button.textContent = 'Find releases';
  }
}

function candidateReason(reason) {
  return String(reason || 'unclassified').replaceAll('_', ' ');
}

function renderOnDemandCandidates() {
  const list = $('onDemandCandidateList');
  list.innerHTML = '';
  state.onDemandCandidates.forEach(candidate => {
    const row = document.createElement('article');
    row.className = `on-demand-candidate ${candidate.status}`;
    const canQueue = candidate.status !== 'rejected';
    row.innerHTML = `<div class="on-demand-candidate-main"><strong>${escapeHtml(candidate.name || 'Unnamed release')}</strong><span>${candidateStatus(candidate.status)} ${escapeHtml(candidateReason(candidate.reason))}</span><small>${escapeHtml([candidate.group, candidate.size, candidate.seeders != null ? `${candidate.seeders} seeders` : ''].filter(Boolean).join(' • '))}</small></div>${canQueue ? `<button class="text-btn primary" data-queue-candidate="${escapeHtml(candidate.id)}">Queue</button>` : ''}`;
    row.querySelector('[data-queue-candidate]')?.addEventListener('click', () => queueOnDemandCandidate(candidate));
    list.appendChild(row);
  });
  if (!state.onDemandCandidates.length) list.innerHTML = '<div class="empty">Matching releases will appear here.</div>';
}

async function queueOnDemandCandidate(candidate) {
  if (!window.confirm(`Queue this release now?\n\n${candidate.name}`)) return;
  await post('/api/on-demand/queue', {
    preview_id: state.onDemandPreviewId, candidate_id: candidate.id,
  });
  candidate.status = 'accepted';
  candidate.reason = 'queued on demand';
  renderOnDemandCandidates();
  await loadTorrents();
  renderTorrentList();
  showToast('Release sent to the global queue.');
}

function csvValues(value) {
  return String(value || '').split(',').map(item => item.trim()).filter(Boolean);
}

function openSourceEditor(index) {
  const source = state.sources[index];
  if (!source) return;
  $('editSourceIndex').value = index;
  $('editSourceTitle').value = source.title || '';
  $('editSourceQuery').value = source.query || source.title || '';
  $('editSourceAliases').value = (source.aliases || []).join(', ');
  $('editSourceGroup').value = source.group || '';
  $('editSourceQuality').value = source.quality || '';
  $('editSourceSeason').value = source.expected_season || '';
  $('editSourceRequired').value = (source.required_terms || []).join(', ');
  $('editSourceExcluded').value = (source.exclude_terms || []).join(', ');
  $('editSourceEnabled').checked = source.enabled !== false;
  $('sourceDialog').showModal();
}

async function saveSourceEditor() {
  await post('/api/sources/update', {
    index: Number($('editSourceIndex').value),
    title: $('editSourceTitle').value.trim(),
    query: $('editSourceQuery').value.trim(),
    aliases: csvValues($('editSourceAliases').value),
    group: $('editSourceGroup').value.trim(),
    quality: $('editSourceQuality').value.trim(),
    expected_season: Number($('editSourceSeason').value || 0),
    required_terms: csvValues($('editSourceRequired').value),
    exclude_terms: csvValues($('editSourceExcluded').value),
    enabled: $('editSourceEnabled').checked,
  });
  $('sourceDialog').close();
  await loadSources();
  renderSources();
  showToast('Source rules saved.');
}

async function moveSource(index, delta) {
  await post('/api/sources/reorder', { index, delta });
  await loadSources();
  renderSources();
}

/* ----- Library health / integrity ---------------------------------------- */

async function loadHealth() {
  state.health = await api('/api/library/health');
}

function healthMatches(row, filter) {
  switch (filter) {
    case 'need_web_copy': return row.need_web_copy;
    case 'no_subs': return row.subs.length === 0;
    case 'missing_ja': return !row.has_ja;
    case 'missing_en': return !row.has_en;
    case 'ok': return row.playable && row.has_ja && row.has_en;
    default: return true;
  }
}

function renderHealth() {
  const h = state.health;
  const summ = $('healthSummary');
  const list = $('healthList');
  if (!h) { summ.innerHTML = ''; list.innerHTML = '<div class="empty">Click Scan to check the library.</div>'; return; }
  const s = h.summary;
  summ.innerHTML = `
    <div class="stat"><strong>${s.playable}/${s.episodes}</strong><span>browser-playable</span></div>
    <div class="stat"><strong>${s.need_web_copy}</strong><span>need conversion</span></div>
    <div class="stat"><strong>${s.has_ja}/${s.episodes}</strong><span>JP subs</span></div>
    <div class="stat"><strong>${s.has_en}/${s.episodes}</strong><span>EN subs</span></div>
    <div class="stat"><strong>${s.no_subs}</strong><span>no subs</span></div>`;
  const filter = $('healthFilter').value;
  const q = $('healthSearch').value.trim().toLowerCase();
  const rows = h.episodes.filter(r => healthMatches(r, filter) && (!q || `${r.title} ${r.label}`.toLowerCase().includes(q)));
  list.innerHTML = '';
  rows.slice(0, 500).forEach(r => {
    const row = document.createElement('div');
    row.className = 'stack-row';
    const chips = [
      r.playable ? '<span class="hchip ok">playable</span>' : '<span class="hchip bad">needs conversion</span>',
      r.has_ja ? '<span class="hchip ok">JP</span>' : '<span class="hchip warn">no JP</span>',
      r.has_en ? '<span class="hchip ok">EN</span>' : '<span class="hchip warn">no EN</span>',
    ];
    const action = r.need_web_copy ? '<button class="text-btn" data-fix>Make playable</button>' : '';
    row.innerHTML = `<strong>${escapeHtml(r.title)} ${escapeHtml(r.label)}</strong><span>${escapeHtml((r.ext || '').toUpperCase())} • ${chips.join(' ')}</span><div class="stack-actions">${action}</div>`;
    const btn = row.querySelector('[data-fix]');
    if (btn) btn.onclick = async () => {
      btn.disabled = true; btn.textContent = 'Working…';
      try {
        await post('/api/tasks/web-copy', { video: r.video });
        showToast('Media conversion complete.');
        await Promise.all([loadHealth(), loadManifest()]);
        renderHealth();
      } catch (e) {
        showToast(e.message);
        btn.disabled = false; btn.textContent = 'Make playable';
      }
    };
    list.appendChild(row);
  });
  if (!rows.length) list.innerHTML = '<div class="empty">Nothing matches this filter. 🎉</div>';
}

async function scanHealth() {
  $('healthList').innerHTML = '<div class="empty">Scanning...</div>';
  await loadHealth();
  renderHealth();
}

function renderLearning() {
  const p = profile();
  const summary = state.learningSummary || {};
  const today = summary.today || {};
  const goalMinutes = Number(today.goal_minutes || settings().daily_goal_minutes || 60);
  const minutes = Math.round(Number(today.immersion_seconds || 0) / 60);
  const goalPercent = Math.min(100, minutes / Math.max(1, goalMinutes) * 100);
  $('todayLearningNote').textContent = `${minutes} of ${goalMinutes} active minutes`;
  $('learningToday').innerHTML = `<div class="today-goal"><strong>${minutes} min</strong><span>of ${goalMinutes} min</span><div class="goal-track"><i style="width:${goalPercent}%"></i></div></div>
    <div class="today-actions"><div><strong>${today.reviews_due || 0}</strong><span>reviews due</span></div>
    ${today.continue ? '<button class="text-btn primary" id="continueLearningBtn">Continue watching</button>' : ''}</div>`;
  if ($('continueLearningBtn')) $('continueLearningBtn').onclick = () => {
    const video = today.continue?.video;
    const episode = state.series.flatMap(series => series.episodes || []).find(item => item.video === video);
    if (episode) openPlayer(episode);
    else route('library');
  };

  renderVocabulary(summary.recent_vocabulary || []);

  const episodeList = $('episodeProgressList');
  episodeList.innerHTML = (summary.recent_episodes || []).slice(0, 10).map(item => {
    const percent = item.duration ? Math.min(100, Math.round(item.time / item.duration * 100)) : 0;
    const episodeCode = `${item.season ? `S${String(item.season).padStart(2, '0')}` : ''}${item.episode ? `E${String(item.episode).padStart(2, '0')}` : ''}`;
    return `<div class="stack-row"><strong>${escapeHtml(item.title || item.video)} ${escapeHtml(episodeCode)}</strong>
      <span>${percent}% • ${fmtClock(item.time || 0)} / ${fmtClock(item.duration || 0)}</span><div class="episode-meter"><span style="width:${percent}%"></span></div></div>`;
  }).join('') || '<div class="empty">Episode progress appears after playback.</div>';
  const weekly = summary.weekly_immersion || [];
  $('immersionTotal').textContent = `${Math.round(weekly.reduce((total, day) => total + day.seconds, 0) / 60)} active minutes`;
  $('learningWeek').innerHTML = `<div class="week-bars">${weekly.map(day => {
    const mins = Math.round(day.seconds / 60);
    return `<div class="day-bar"><span style="height:${Math.min(100, mins / Math.max(1, goalMinutes) * 100)}%"></span><small>${new Date(`${day.date}T12:00:00`).toLocaleDateString(undefined, { weekday: 'short' }).slice(0, 2)}</small></div>`;
  }).join('')}</div>`;

}

async function removeSource(index) {
  const source = state.sources[index];
  if (!source || !window.confirm(`Remove ${source.title} from tracked series?`)) return;
  await post('/api/sources/remove', { index, title: source.title });
  await Promise.all([loadSources(), loadCandidates()]);
  renderSources();
  showToast(`${source.title} removed.`);
}

async function updateWordStatus(word, status) {
  await flushWordEvents();
  await post('/api/word-status', { lemma: word.lemma, reading: word.reading || '', pos: word.pos || '', status });
  await loadState();
  renderLearning();
}



async function loadDictionaries() {
  const data = await api('/api/dictionaries');
  state.dictionaries = data.dictionaries || [];
  profile().settings = profile().settings || {};
  profile().settings.dictionary_sources = data.active || ['local'];
  renderDictionaries();
}

function renderDictionaries() {
  const list = $('dictionaryList');
  if (!list) return;
  const active = new Set(settings().dictionary_sources || ['local']);
  list.innerHTML = '';
  state.dictionaries.forEach(dict => {
    const row = document.createElement('div');
    row.className = 'stack-row dictionary-row';
    row.innerHTML = `<label class="checkline"><input type="checkbox" ${active.has(dict.id) ? 'checked' : ''}> <strong>${escapeHtml(dict.name)}</strong></label>
      <span>${dict.kind === 'built_in' ? 'Built-in Japanese-English dictionary' : `${dict.entries || 0} imported entries`}</span>
      ${dict.kind === 'custom' ? '<button class="text-btn danger" data-delete>Delete</button>' : ''}`;
    const toggle = row.querySelector('input');
    toggle.onchange = async () => {
      await post('/api/dictionaries/toggle', { id: dict.id, enabled: toggle.checked });
      await Promise.all([loadState(), loadDictionaries()]);
    };
    const del = row.querySelector('[data-delete]');
    if (del) del.onclick = async () => {
      if (!confirm(`Delete ${dict.name}?`)) return;
      await post('/api/dictionaries/delete', { id: dict.id });
      await Promise.all([loadState(), loadDictionaries()]);
    };
    list.appendChild(row);
  });
}

async function importDictionary() {
  const file = $('dictionaryFile').files[0];
  if (!file) throw new Error('Choose a JSON or CSV dictionary file.');
  const format = file.name.toLowerCase().endsWith('.csv') ? 'csv' : 'json';
  await post('/api/dictionaries/import', {
    name: $('dictionaryName').value.trim() || file.name.replace(/\.(json|csv)$/i, ''),
    format,
    content: await file.text(),
  });
  $('dictionaryName').value = '';
  $('dictionaryFile').value = '';
  await Promise.all([loadState(), loadDictionaries()]);
  showToast('Dictionary imported and enabled.');
}

async function loadStoragePlan() {
  state.storagePlan = await api('/api/storage/plan');
  renderStoragePlan();
}

function renderStoragePlan() {
  const plan = state.storagePlan;
  const list = $('storageCandidateList');
  if (!plan) { list.innerHTML = ''; return; }
  const pct = plan.disk.total ? Math.round(plan.disk.used / plan.disk.total * 100) : 0;
  $('storagePlanSummary').innerHTML = `<div class="storage-meter"><div><span>Active disk</span><strong>${pct}% used, ${bytes(plan.disk.free)} free</strong></div><progress max="100" value="${pct}"></progress></div>
    <p class="fineprint">${bytes(plan.reclaimable_bytes)} available across ${plan.candidates.length} reversible candidates. ${plan.cleanup_recommended ? `${bytes(plan.recommended_bytes)} is recommended to reach the configured target.` : 'Usage remains below the configured warning threshold.'} Generated compatibility copies can be rebuilt; fully watched series require an archive destination.</p>`;
  list.innerHTML = '';
  plan.candidates.forEach(item => {
    const row = document.createElement('label');
    row.className = 'stack-row storage-candidate';
    const blocked = item.kind === 'series' && !plan.archive_ready;
    row.innerHTML = `<input type="checkbox" data-storage-id="${escapeHtml(item.id)}" ${blocked ? 'disabled' : ''}><span><strong>${escapeHtml(item.title)}${item.recommended ? ' <span class="hchip warn">recommended</span>' : ''}</strong><small>${escapeHtml(item.label)} · ${bytes(item.bytes)}${blocked ? ' · configure archive destination first' : ''}</small></span>`;
    list.appendChild(row);
  });
  if (!plan.candidates.length) list.innerHTML = '<div class="empty">No cold or rebuildable media matches this policy.</div>';
  const update = () => { $('applyStorageBtn').disabled = !list.querySelector('[data-storage-id]:checked'); };
  list.querySelectorAll('[data-storage-id]').forEach(input => input.onchange = update);
  update();
}

async function applyStorageSelection() {
  const selected = [...document.querySelectorAll('[data-storage-id]:checked')].map(input => input.dataset.storageId);
  if (!selected.length) return;
  if (!confirm(`Apply ${selected.length} selected storage action(s)? Generated compatibility copies will be deleted; series will be moved to the configured archive.`)) return;
  await post('/api/storage/apply', { selected, confirmation: 'OFFLOAD' });
  showToast('Storage actions completed.');
  await Promise.all([loadStoragePlan(), loadManifest()]);
  renderHome();
}

function hydrateSettings() {
  const s = settings();
  $('openRegistration').checked = state.appState?.settings?.open_registration !== false;
  $('settingSubtitleMode').value = s.subtitle_mode || 'sidecar';
  applySubtitlePlacement();
  $('settingDefaultSub').value = s.default_subtitle || 'ja';
  $('settingSubtitleScale').value = s.subtitle_scale || 1;
  $('settingGlobalOffset').value = s.global_subtitle_offset_ms || 0;
  $('settingPauseOnCue').checked = !!s.pause_on_cue;
  $('settingAutoExtract').checked = s.automation?.auto_extract !== false;
  $('settingAutoJimaku').checked = !!s.automation?.auto_jimaku;
  $('settingAutoArtwork').checked = s.automation?.auto_artwork !== false;
  $('settingPollInterval').value = state.config?.poll_interval || 1800;
  $('settingWatchInterval').value = state.config?.watch_interval || 60;
  const flags = profile().learning_flags || {};
  state.learningMode = ['study', 'focus'].includes(s.learning_mode) ? 'study' : 'watch';
  $('watchModeBtn').classList.toggle('active', state.learningMode === 'watch');
  $('studyModeBtn').classList.toggle('active', state.learningMode === 'study');
  $('settingFurigana').checked = s.furigana !== false;
  $('settingPitchColor').checked = s.pitch_color !== false;
  $('settingWordLookup').checked = s.word_lookup !== false;
  $('settingDictCss').value = s.dict_css || '';
  const dictLinks = s.dictionary_links || ['jisho', 'weblio', 'kotobank', 'jpdb'];
  $('dictLinkJisho').checked = dictLinks.includes('jisho');
  $('dictLinkWeblio').checked = dictLinks.includes('weblio');
  $('dictLinkKotobank').checked = dictLinks.includes('kotobank');
  $('dictLinkJpdb').checked = dictLinks.includes('jpdb');
  $('settingAllowAniList').checked = s.allow_anilist !== false;
  applyDictCss();
  $('settingAutoNext').checked = !!s.auto_next;
  $('settingRememberProgress').checked = s.remember_progress !== false;
  $('settingDailyGoal').value = s.daily_goal_minutes || 60;
  $('settingShowExtras').checked = !!s.show_library_extras;
  $('settingHiddenSeries').value = (s.hidden_series || []).join(', ');
  const storage = state.appState?.settings?.storage || {};
  $('storageArchiveDir').value = storage.archive_dir || '';
  $('storageColdDays').value = storage.cold_after_days ?? 30;
  $('storageCompletePercent').value = storage.complete_percent ?? 90;
  $('storageHighWater').value = storage.high_water_percent ?? 80;
  $('storageTarget').value = storage.target_percent ?? 70;
}

function settingsPayload(section) {
  if (section === 'accounts') return { open_registration: $('openRegistration').checked };
  if (section === 'subtitles') return {
    subtitle_mode: $('settingSubtitleMode').value,
    default_subtitle: $('settingDefaultSub').value,
    subtitle_scale: Number($('settingSubtitleScale').value || 1),
    global_subtitle_offset_ms: Number($('settingGlobalOffset').value || 0),
    pause_on_cue: $('settingPauseOnCue').checked,
  };
  if (section === 'automation') return {
    automation: {
      auto_extract: $('settingAutoExtract').checked,
      auto_jimaku: $('settingAutoJimaku').checked,
      auto_artwork: $('settingAutoArtwork').checked,
    },
    poll_interval: Number($('settingPollInterval').value || 1800),
    watch_interval: Number($('settingWatchInterval').value || 60),
  };
  if (section === 'japanese') return {
    furigana: $('settingFurigana').checked,
    pitch_color: $('settingPitchColor').checked,
    word_lookup: $('settingWordLookup').checked,
    dict_css: $('settingDictCss').value,
    dictionary_links: [
      ['jisho', $('dictLinkJisho').checked], ['weblio', $('dictLinkWeblio').checked],
      ['kotobank', $('dictLinkKotobank').checked], ['jpdb', $('dictLinkJpdb').checked],
    ].filter(item => item[1]).map(item => item[0]),
  };
  if (section === 'apis') return {
    jimaku_token: $('settingJimakuToken').value.trim(),
    allow_anilist: $('settingAllowAniList').checked,
  };
  if (section === 'player') return {
    auto_next: $('settingAutoNext').checked,
    remember_progress: $('settingRememberProgress').checked,
    daily_goal_minutes: Number($('settingDailyGoal').value || 60),
  };
  if (section === 'library') return {
    show_library_extras: $('settingShowExtras').checked,
    hidden_series: csvValues($('settingHiddenSeries').value),
  };
  if (section === 'storage') return {
    storage: {
      archive_dir: $('storageArchiveDir').value.trim(),
      cold_after_days: Number($('storageColdDays').value || 30),
      complete_percent: Number($('storageCompletePercent').value || 90),
      high_water_percent: Number($('storageHighWater').value || 80),
      target_percent: Number($('storageTarget').value || 70),
    },
  };
  return {};
}

async function saveSettings(section) {
  await post('/api/settings', settingsPayload(section));
  $('settingJimakuToken').value = '';
  showToast('Settings saved.');
  await loadState();
  hydrateSettings();
  applyDictCss();
  if (section === 'subtitles' && state.selectedEpisode) {
    exitSidecarTheater();
    updateCue(true);
  }
  if (section === 'japanese' && state.cues.length) { renderTranscript(); updateCue(); }
}

async function loadManifest() {
  const manifest = await api('/api/manifest');
  applyManifest(manifest);
  if (state.appState?.metadata) {
    cacheLibraryShell();
    renderHome();
  }
}

async function loadState() {
  const appStateRequest = api('/api/state').then(appState => {
    state.appState = appState;
    state.onboarding = profile().onboarding || null;
    renderAccount();
    if (state.manifest) {
      cacheLibraryShell();
      renderHome();
    }
    return appState;
  });
  const [appState, config, learningSummary] = await Promise.all([
    appStateRequest, api('/api/config'), api('/api/learning/summary'),
  ]);
  state.appState = appState;
  state.config = config;
  state.learningSummary = learningSummary;
}

function showAuthGate(register = false) {
  const setup = !!state.auth?.setup_required;
  const mode = setup || register ? 'register' : 'login';
  $('authGate').hidden = false;
  document.body.classList.add('auth-locked');
  $('authForm').dataset.mode = mode;
  $('authTitle').textContent = setup ? 'Create the first account' : mode === 'register' ? 'Create an account' : 'Sign in';
  $('authNote').textContent = setup ? 'This first account inherits the existing Default profile and all of its learning history.' : 'No email or verification. Your progress and preferences stay private.';
  $('authDisplayLabel').hidden = mode !== 'register';
  $('authPassword').autocomplete = mode === 'register' ? 'new-password' : 'current-password';
  $('authSubmit').textContent = mode === 'register' ? 'Create account' : 'Sign in';
  $('authModeBtn').hidden = setup || (!state.auth?.registration_open && mode === 'login');
  $('authModeBtn').textContent = mode === 'register' ? 'I already have an account' : 'Create an account';
  $('authError').textContent = '';
}

function hideAuthGate() {
  $('authGate').hidden = true;
  document.body.classList.remove('auth-locked');
  $('authForm').reset();
}

async function submitAuth(event) {
  event.preventDefault();
  const mode = $('authForm').dataset.mode || 'login';
  const body = { username: $('authUsername').value.trim(), password: $('authPassword').value };
  if (mode === 'register') body.display_name = $('authDisplayName').value.trim();
  try {
    await post(`/api/auth/${mode}`, body);
    state.auth = await api('/api/auth/status');
    hideAuthGate();
    await bootAuthenticated();
  } catch (error) {
    $('authError').textContent = error.message;
  }
}

async function loadSources() {
  const data = await api('/api/sources');
  state.sources = data.series || [];
  state.candidateScan = data.candidate_scan || null;
}

async function loadTorrents() {
  const data = await api('/api/torrents');
  state.torrents = data.torrents || [];
}

async function loadCandidates() {
  const data = await api('/api/candidates');
  state.candidates = data.candidates || [];
  state.candidateScan = data.candidate_scan || null;
}

async function task(path, label) {
  showToast(`${label}. This can take a bit.`);
  const res = await post(path);
  showToast(res.message || 'Done.');
  await reloadAll();
}

async function reloadAll() {
  const loaders = [loadManifest(), loadState()];
  if (state.auth?.user?.role === 'admin') loaders.push(loadSources());
  await Promise.all(loaders);
  cacheLibraryShell();
  renderAll();
}

async function boot() {
  try {
    state.auth = await api('/api/auth/status');
    if (!state.auth.authenticated) {
      showAuthGate(state.auth.setup_required);
      return;
    }
    // Authentication is known, so reveal the cached shell while slower library
    // refreshes finish instead of presenting an unexplained black screen.
    document.body.classList.remove('auth-pending');
    await bootAuthenticated();
  } finally {
    document.body.classList.remove('auth-pending');
  }
}

async function bootAuthenticated() {
  if (restoreCachedLibraryShell()) {
    renderAccount();
    renderHome();
  }
  await Promise.all([loadManifest(), loadState()]);
  cacheLibraryShell();
  await loadDictionaries();
  renderAll();
  await applyLocationRoute({ replace: true });
  maybePromptOnboarding();
  await restoreWatchRoom();
}

function showSourceSection(name, updateUrl = true) {
  const legacyIdlePages = { discover: 'discovery', guard: 'guard', health: 'health' };
  if (name === 'queue') name = 'on-demand';
  if (legacyIdlePages[name]) {
    showIdleSection(legacyIdlePages[name]);
    name = 'idle';
  }
  const valid = new Set(['on-demand', 'idle']);
  if (!valid.has(name)) name = 'on-demand';
  document.querySelectorAll('.source-tab').forEach(btn => btn.classList.toggle('active', btn.dataset.sourceTab === name));
  document.querySelectorAll('.source-section').forEach(section => { section.hidden = section.dataset.sourceSection !== name; });
  if (updateUrl) updateRouteLocation('sources');
}

function showIdleSection(name) {
  const valid = new Set(['tracked', 'discovery', 'guard', 'health']);
  if (!valid.has(name)) name = 'tracked';
  document.querySelectorAll('.idle-tab').forEach(button => button.classList.toggle('active', button.dataset.idleTab === name));
  document.querySelectorAll('.idle-page').forEach(page => page.classList.toggle('active', page.dataset.idlePage === name));
  if (name === 'health' && !state.health) scanHealth().catch(() => {});
  if (name === 'guard') loadCandidates().then(renderCandidates).catch(error => showToast(error.message));
}

function showSettingsSection(name, updateUrl = true) {
  const button = document.querySelector(`.settings-tab[data-settings-tab="${name}"]`);
  const page = $(`settings-${name}`);
  if (!button || !page) return showSettingsSection('accounts', updateUrl);
  document.querySelectorAll('.settings-tab').forEach(item => item.classList.toggle('active', item === button));
  document.querySelectorAll('.settings-page').forEach(item => item.classList.toggle('active', item === page));
  if (name === 'system') loadSystem().catch(error => showToast(error.message));
  if (name === 'storage') loadStoragePlan().catch(error => showToast(error.message));
  if (name === 'japanese') loadDictionaries().catch(error => showToast(error.message));
  if (updateUrl) updateRouteLocation('settings');
}

function decodedPathParts() {
  return window.location.pathname.split('/').filter(Boolean).map(part => {
    try { return decodeURIComponent(part); } catch (_) { return part; }
  });
}

async function applyLocationRoute({ replace = false } = {}) {
  const parts = decodedPathParts();
  const mode = replace ? 'replace' : 'none';
  if (!parts.length || parts[0] === 'library') {
    route('library', { historyMode: parts.length ? mode : 'replace' });
    return;
  }
  if (parts[0] === 'learn') {
    route('learning', { historyMode: mode });
    return;
  }
  if (parts[0] === 'onboarding') {
    if (!state.onboarding) await loadOnboarding();
    state.onboardingStep = state.onboarding?.current_step || 'learning';
    hydrateOnboarding();
    renderOnboarding();
    route('onboarding', { historyMode: mode });
    return;
  }
  if (parts[0] === 'settings') {
    showSettingsSection(parts[1] || 'accounts', false);
    route('settings', { historyMode: mode });
    return;
  }
  if (parts[0] === 'sources') {
    if (state.auth?.user?.role !== 'admin') {
      route('library', { historyMode: 'replace' });
      return;
    }
    await Promise.all([loadSources(), loadTorrents(), loadCandidates()]);
    showSourceSection(parts[1] || 'queue', false);
    route('sources', { historyMode: mode });
    renderSources();
    startSourceProgressRefresh();
    return;
  }
  if (parts[0] === 'watch' && parts[1]) {
    const slug = parts[1].toLowerCase();
    const series = state.series.find(item =>
      seriesSlug(item.title) === slug || seriesSlug(seriesDisplayTitle(item)) === slug
    );
    if (!series) {
      route('library', { historyMode: 'replace' });
      showToast('That series is not in this library.');
      return;
    }
    openSeries(series.title, { historyMode: 'none' });
    if (!parts[2]) return;
    const match = parts[2].match(/^s(\d+)e(\d+)$/i);
    const episode = match && series.episodes.find(item =>
      Number(item.season) === Number(match[1]) && Number(item.episode) === Number(match[2]));
    if (!episode) {
      updateRouteLocation('detail', 'replace');
      showToast('That episode was not found.');
      return;
    }
    await openPlayer(episode);
    return;
  }
  route('library', { historyMode: 'replace' });
}

function renderAll() {
  renderAccount();
  renderHome();
  if (state.auth?.user?.role === 'admin' && $('sourcesView').classList.contains('active')) renderSources();
  renderLearning();
  loadSrs().catch(() => {});
  renderOnboarding();
  renderWatchRoom();
  hydrateSettings();
  if (state.selectedSeries) {
    const refreshed = state.series.find(s => s.title === state.selectedSeries.title);
    if (refreshed) state.selectedSeries = refreshed;
  }
}

function wireEvents() {
  $('homeBtn').onclick = () => route('library');
  $('backHomeBtn').onclick = () => route('library');
  document.querySelectorAll('.nav-pill[data-route]').forEach(btn => btn.onclick = () => {
    route(btn.dataset.route);
    if (btn.dataset.route === 'sources') {
      Promise.all([loadSources(), loadTorrents(), loadCandidates()])
        .then(() => { renderSources(); startSourceProgressRefresh(); })
        .catch(e => showToast(e.message));
    }
  });
  document.querySelectorAll('.source-tab').forEach(btn => btn.onclick = () => showSourceSection(btn.dataset.sourceTab));
  document.querySelectorAll('.idle-tab').forEach(btn => btn.onclick = () => showIdleSection(btn.dataset.idleTab));
  $('refreshSystemBtn').onclick = () => loadSystem().catch(err => showToast(err.message));
  $('backDetailBtn').onclick = () => state.selectedSeries ? openSeries(state.selectedSeries.title) : route('library');
  $('watchNowBtn').onclick = () => state.selectedSeries?.episodes?.[0] && openPlayer(state.selectedSeries.episodes[0]);
  $('episodeFilter').oninput = renderEpisodes;
  document.querySelectorAll('[data-detail-tab]').forEach(button => {
    button.onclick = () => renderDetailPanel(button.dataset.detailTab);
  });
  $('gridBtn').onclick = () => setEpisodeView('cards');
  $('listBtn').onclick = () => setEpisodeView('list');
  $('globalSearch').oninput = renderHome;
  $('searchBtn').onclick = renderHome;
  $('refreshBtn').onclick = () => Promise.all([loadManifest(), loadState()]).then(() => {
    cacheLibraryShell();
    renderAll();
    showToast('Refreshed.');
  });
  $('accountBtn').onclick = () => route('settings');
  $('startOnboardingBtn').onclick = () => startOnboarding().catch(error => showToast(error.message));
  $('beginOnboardingBtn').onclick = () => startOnboarding().catch(error => showToast(error.message));
  $('laterOnboardingBtn').onclick = () => dismissOnboarding().catch(error => showToast(error.message));
  $('exitOnboardingBtn').onclick = () => { showSettingsSection('accounts', false); route('settings'); };
  $('onboardingBackBtn').onclick = () => {
    const index = ONBOARDING_STEPS.indexOf(state.onboardingStep);
    if (index > 0) goToOnboardingStep(ONBOARDING_STEPS[index - 1]).catch(error => showToast(error.message));
  };
  $('onboardingSkipBtn').onclick = () => advanceOnboarding(true).catch(error => showToast(error.message));
  $('onboardingContinueBtn').onclick = () => advanceOnboarding(false).catch(error => showToast(error.message));
  document.querySelectorAll('[data-onboarding-step]').forEach(button => {
    button.onclick = () => goToOnboardingStep(button.dataset.onboardingStep).catch(error => showToast(error.message));
  });
  $('testOnboardingPlaybackBtn').onclick = () => runOnboardingPlaybackCheck().catch(error => showToast(error.message));
  $('testOnboardingDictionaryBtn').onclick = () => runOnboardingDictionaryCheck().catch(error => showToast(error.message));
  $('watchTogetherBtn').onclick = openWatchTogether;
  $('openWatchRoomBtn').onclick = openWatchTogether;
  $('closeWatchTogetherBtn').onclick = () => $('watchTogetherDialog').close();
  $('createWatchRoomBtn').onclick = () => createWatchRoom().catch(error => showToast(error.message));
  $('joinWatchRoomBtn').onclick = () => joinWatchRoom().catch(error => showToast(error.message));
  $('watchRoomCode').oninput = () => {
    $('watchRoomCode').value = $('watchRoomCode').value.toUpperCase().replace(/[^A-Z2-9]/g, '').slice(0, 8);
  };
  $('copyWatchCodeBtn').onclick = async () => {
    const code = state.watchRoom?.code || '';
    try { await navigator.clipboard.writeText(code); showToast('Room code copied.'); }
    catch (_) { showToast(`Room code: ${code}`); }
  };
  $('leaveWatchRoomBtn').onclick = () => leaveWatchRoom().catch(error => showToast(error.message));
  $('watchChatForm').onsubmit = event => {
    event.preventDefault();
    sendWatchChat().catch(error => showToast(error.message));
  };
  $('uploadAvatarBtn').onclick = () => uploadAvatar().catch(error => showToast(error.message));
  $('removeAvatarBtn').onclick = () => removeAvatar().catch(error => showToast(error.message));
  $('avatarFile').onchange = () => {
    const file = $('avatarFile').files[0];
    if (!file) return renderAccount();
    const preview = URL.createObjectURL(file);
    $('profileAvatarPreview').src = preview;
    $('profileAvatarPreview').hidden = false;
    $('profileAvatarInitial').hidden = true;
    $('profileAvatarPreview').onload = () => URL.revokeObjectURL(preview);
  };
  $('subSelect').onchange = () => {
    state.primaryKey = $('subSelect').value;
    if (state.selectedEpisode) loadPlayerSubs(state.selectedEpisode);
  };
  $('subSelect2').onchange = () => {
    state.secondaryKey = $('subSelect2').value;
    if (state.selectedEpisode) loadPlayerSubs(state.selectedEpisode);
  };
  const setLearningMode = async mode => {
    state.learningMode = mode;
    state.studyPausedCue = -1;
    $('watchModeBtn').classList.toggle('active', mode === 'watch');
    $('studyModeBtn').classList.toggle('active', mode === 'study');
    await post('/api/settings', { learning_mode: mode }).catch(() => {});
  };
  $('watchModeBtn').onclick = () => setLearningMode('watch');
  $('studyModeBtn').onclick = () => setLearningMode('study');
  document.querySelectorAll('[data-echo]').forEach(button => {
    button.onclick = () => answerEcho(button.dataset.echo);
  });
  $('closeEchoBtn').onclick = () => {
    state.echoIndex = (state.episodePlan?.echoes || []).length;
    $('echoDialog').close();
    finishEpisodeLearning(0);
  };
  wirePlayer();
  const seekCue = index => {
    const cue = state.cues[index];
    if (!cue) return;
    state.studyPausedCue = -1;
    $('player').currentTime = Math.max(0, cue.start + 0.01);
    $('player').play().catch(() => {});
  };
  $('previousCueBtn').onclick = () => seekCue(Math.max(0, state.activeCue - 1));
  $('repeatBtn').onclick = () => seekCue(state.activeCue);
  $('nextCueBtn').onclick = () => seekCue(Math.min(state.cues.length - 1, state.activeCue + 1));
  $('autoNextBtn').checked = state.autoNext || !!settings().auto_next;
  $('autoNextBtn').onchange = () => { state.autoNext = $('autoNextBtn').checked; };
  $('subtitleStatusBtn').onclick = () => {
    renderSubtitleStatus();
    $('subtitleSyncDialog').showModal();
  };
  $('closeSubtitleSyncBtn').onclick = () => $('subtitleSyncDialog').close();
  $('autoSyncBtn').onclick = () => queueSubtitleSync().catch(error => showToast(error.message));
  $('prepareSyncBtn').onclick = () => prepareUpcomingSyncs(state.selectedEpisode)
    .then(() => showToast('Queued alignment for the next episodes.'))
    .catch(error => showToast(error.message));
  $('mineCueBtn').onclick = () => mineCurrentCue().catch(e => showToast(e.message));
  $('player').addEventListener('timeupdate', updateCue);
  setInterval(saveProgress, 5000);
  state.watchPollTimer = setInterval(pollWatchRoom, 1200);
  $('player').addEventListener('ended', handleEpisodeEnded);

  $('pollNowBtn').onclick = () => task('/api/tasks/poll', 'Poll started');
  $('onDemandSearchForm').onsubmit = event => {
    event.preventDefault();
    searchOnDemandMedia().catch(error => {
      state.onDemandSearchResults = [];
      renderOnDemandMediaResults();
      $('onDemandSearchStatus').textContent = error.message;
    });
  };
  $('onDemandPreviewBtn').onclick = () => previewOnDemand().catch(error => {
    $('onDemandPreviewSummary').textContent = error.message;
    showToast(error.message);
  });
  $('sourceMediaSearchForm').onsubmit = event => {
    event.preventDefault();
    searchSourceMedia().catch(error => {
      state.sourceSearchResults = [];
      renderSourceMediaResults();
      $('sourceMediaSearchStatus').textContent = error.message;
    });
  };
  $('jimakuBtn').onclick = () => task('/api/tasks/jimaku', 'Jimaku fetch started');
  $('runFullAutomationBtn').onclick = () => task('/api/tasks/full-automation', 'Full automation started');
  $('addSourceBtn').onclick = async () => {
    await post('/api/sources', {
      title: $('sourceTitle').value.trim(),
      query: $('sourceQuery').value.trim(),
      group: $('sourceGroup').value.trim(),
      quality: $('sourceQuality').value.trim() || '1080p',
      subcategory: $('sourceSubcategory').value.trim() || 'eng',
      anilist_id: Number($('sourceAnilist').value || 0) || null,
      expected_season: Number($('sourceSeason').value || 0),
      aliases: csvValues($('sourceAliases').value),
      required_terms: csvValues($('sourceRequired').value),
      exclude_terms: csvValues($('sourceExcluded').value),
      enabled: true,
      first: $('sourceFirst').checked,
    });
    ['sourceTitle', 'sourceQuery', 'sourceGroup', 'sourceAnilist', 'sourceSeason', 'sourceAliases', 'sourceRequired', 'sourceExcluded'].forEach(id => $(id).value = '');
    await loadSources();
    renderSources();
    showToast('Tracked source added.');
  };
  $('saveDiscoverBtn').onclick = async () => {
    await post('/api/discover', {
      enabled: $('discoverEnabled').checked,
      sort: $('discoverSort').value,
      count: Number($('discoverCount').value || 8),
      min_score: Number($('discoverMinScore').value || 75),
      finished_only: $('discoverFinished').checked,
      exclude_nsfw: $('discoverExcludeNsfw').checked,
      min_year: Number($('discoverMinYear').value || 0),
      max_year: Number($('discoverMaxYear').value || 0),
      max_episodes: Number($('discoverMaxEpisodes').value || 0),
      priority_mode: $('discoverPriorityMode').value,
      preferred_genres: $('discoverPreferredGenres').value.split(',').map(s => s.trim()).filter(Boolean),
      excluded_genres: $('discoverExcludedGenres').value.split(',').map(s => s.trim()).filter(Boolean),
      audio_policy: $('acquisitionAudio').value,
      subtitle_policy: $('acquisitionSubs').value,
      trusted_groups: $('acquisitionGroups').value.split(',').map(s => s.trim()).filter(Boolean),
      max_per_series: Number($('acquisitionSeriesLimit').value || 2),
      max_new_series_per_day: Math.min(3, Math.max(1, Number($('acquisitionDailySeriesLimit').value || 2))),
      max_pending_global: Number($('acquisitionGlobalLimit').value || 8),
      allow_movies: $('acquisitionMovies').checked,
      allow_ovas: $('acquisitionOvas').checked,
      allow_batches: $('acquisitionBatches').checked,
      browser_native_only: $('acquisitionCompatibility').value === 'browser',
    });
    await loadState();
    hydrateDiscover();
    showToast('Discovery settings saved.');
  };
  $('discoverNowBtn').onclick = () => task('/api/tasks/poll', 'Poll started');
  $('previewPollBtn').onclick = () => task('/api/tasks/poll-preview', 'Safe preview started');
  $('sourceRefreshBtn').onclick = () => {
    Promise.all([loadSources(), loadTorrents(), loadCandidates()])
      .then(renderSources).catch(e => showToast(e.message));
  };
  $('librarySort').onchange = renderHome;
  $('removeDoneBtn').onclick = () => task('/api/tasks/remove-done', 'Removing completed torrents');
  $('healthRefreshBtn').onclick = () => scanHealth().catch(e => showToast(e.message));
  $('healthFilter').onchange = renderHealth;
  $('healthSearch').oninput = renderHealth;
  $('healthWebMediaBtn').onclick = async () => { await task('/api/tasks/web-media', 'Media conversion batch started'); scanHealth(); };
  $('healthExtractBtn').onclick = async () => { await task('/api/tasks/extract-subs', 'Extracting embedded subs'); scanHealth(); };
  $('healthJimakuBtn').onclick = async () => { await task('/api/tasks/jimaku', 'Fetching JP subs'); scanHealth(); };
  $('startReviewBtn').onclick = () => startReview();
  $('closeReviewBtn').onclick = () => endReview();
  $('revealAnswerBtn').onclick = () => revealAnswer();
  $('reviewGrades').querySelectorAll('[data-rating]').forEach(btn => {
    btn.onclick = () => gradeReview(btn.dataset.rating).catch(e => showToast(e.message));
  });
  $('vocabSearch').oninput = () => renderVocabulary(state.learningSummary?.recent_vocabulary || []);
  document.addEventListener('keydown', event => {
    if (!$('reviewDialog').open) return;
    if (event.key === 'Escape') return endReview();
    if (event.key === ' ' && !$('revealAnswerBtn').hidden) { event.preventDefault(); revealAnswer(); return; }
    if (!$('reviewGrades').hidden && ['1', '2', '3', '4'].includes(event.key)) {
      event.preventDefault();
      gradeReview(event.key).catch(e => showToast(e.message));
    }
  });
  $('markSessionBtn').onclick = async () => {
    await post('/api/immersion', { seconds_delta: 1500 });
    await loadState();
    renderLearning();
  };
  $('addWordBtn').onclick = async () => {
    const text = $('knownWordInput').value.trim();
    if (!text) return;
    await post('/api/known-words', { text });
    $('knownWordInput').value = '';
    await loadState();
    renderLearning();
  };
  $('authForm').onsubmit = submitAuth;
  $('authModeBtn').onclick = () => showAuthGate(($('authForm').dataset.mode || 'login') !== 'register');
  $('logoutBtn').onclick = async () => {
    if (state.watchRoom) await leaveWatchRoom().catch(() => {});
    await post('/api/auth/logout');
    state.auth = await api('/api/auth/status');
    showAuthGate(false);
  };
  $('createAccountForm').onsubmit = async event => {
    event.preventDefault();
    const form = $('createAccountForm');
    if (!form.reportValidity()) return;
    const button = $('createAccountBtn');
    $('createAccountError').textContent = '';
    button.disabled = true;
    button.textContent = 'Creating...';
    try {
      await post('/api/accounts', {
        username: $('newAccountUsername').value.trim(),
        display_name: $('newAccountDisplay').value.trim(),
        password: $('newAccountPassword').value,
      });
      form.reset();
      showToast('Account created. They can sign in now.');
    } catch (error) {
      $('createAccountError').textContent = error.message;
    } finally {
      button.disabled = false;
      button.textContent = 'Create account';
    }
  };
  document.querySelectorAll('.settings-tab').forEach(btn => btn.onclick = () => showSettingsSection(btn.dataset.settingsTab));
  $('saveSubtitleSettingsBtn').onclick = () => saveSettings('subtitles');
  $('saveAccountSettingsBtn').onclick = () => saveSettings('accounts').then(async () => { state.auth = await api('/api/auth/status'); });
  $('saveAutomationSettingsBtn').onclick = () => saveSettings('automation');
  $('saveJapaneseSettingsBtn').onclick = () => saveSettings('japanese');
  $('importDictionaryBtn').onclick = () => importDictionary().catch(e => showToast(e.message));
  $('saveApiSettingsBtn').onclick = () => saveSettings('apis');
  $('savePlayerSettingsBtn').onclick = () => saveSettings('player');
  $('runPlaybackLabBtn').onclick = () => runPlaybackLab().catch(e => showToast(e.message));
  $('saveLibrarySettingsBtn').onclick = () => saveSettings('library').then(renderHome);
  $('saveStorageSettingsBtn').onclick = () => saveSettings('storage').then(loadStoragePlan);
  $('previewStorageBtn').onclick = () => loadStoragePlan().catch(e => showToast(e.message));
  $('applyStorageBtn').onclick = () => applyStorageSelection().catch(e => showToast(e.message));
  $('saveSourceEditBtn').onclick = () => saveSourceEditor().catch(e => showToast(e.message));
  // Close the popup dictionary on outside click / Escape.
  document.addEventListener('click', (e) => {
    const pop = $('dictPopup');
    if (pop.hidden) return;
    if (!pop.contains(e.target) && !e.target.closest('.jp-word')) closeDict();
  });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeDict(); });
}

function bytes(value) {
  if (value == null) return 'Unavailable';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let n = Number(value), i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i < 2 ? 0 : 1)} ${units[i]}`;
}

function duration(seconds) {
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor((seconds % 86400) / 3600);
  return days ? `${days}d ${hours}h` : `${hours}h ${Math.floor((seconds % 3600) / 60)}m`;
}

async function loadSystem() {
  state.system = await api('/api/system');
  renderSystem();
}

function renderSystem() {
  const el = $('systemTelemetry');
  if (!el) return;
  const s = state.system;
  if (!s) { el.innerHTML = '<div class="empty">Loading Pi telemetry...</div>'; return; }
  const memUsed = s.memory.total && s.memory.available ? s.memory.total - s.memory.available : null;
  const diskPct = s.disk.total ? Math.round(s.disk.used / s.disk.total * 100) : 0;
  const services = Object.entries(s.services || {}).map(([name, status]) =>
    `<div class="service-row"><span>${escapeHtml(name)}</span><strong class="status-${status}">${escapeHtml(status)}</strong></div>`).join('');
  el.innerHTML = `<div class="telemetry-grid">
    <div class="telemetry-stat"><span>Temperature</span><strong>${s.temperature_c == null ? 'Unavailable' : `${s.temperature_c.toFixed(1)} C`}</strong></div>
    <div class="telemetry-stat"><span>Memory</span><strong>${bytes(memUsed)} / ${bytes(s.memory.total)}</strong></div>
    <div class="telemetry-stat"><span>Load</span><strong>${s.load.map(x => x.toFixed(2)).join(' / ')}</strong></div>
    <div class="telemetry-stat"><span>Uptime</span><strong>${duration(s.uptime_seconds)}</strong></div>
    <div class="telemetry-stat"><span>Anime library</span><strong>${bytes(s.library_bytes)}</strong></div>
    <div class="telemetry-stat"><span>Downloads</span><strong>${bytes(s.downloads_bytes)}</strong></div>
  </div>
  <div class="storage-meter"><div><span>Storage</span><strong>${diskPct}% used, ${bytes(s.disk.free)} free</strong></div><progress max="100" value="${diskPct}"></progress></div>
  <div class="service-list">${services}</div>`;
}

wireEvents();
setInterval(flushWordEvents, 10000);
document.addEventListener('visibilitychange', () => { if (document.hidden) flushWordEvents(); });
window.addEventListener('pagehide', flushWordEvents);
window.addEventListener('popstate', () => {
  if (state.auth?.authenticated) applyLocationRoute().catch(error => showToast(error.message));
});
boot().catch(e => showToast(e.message));


// --- learning page: acquisition funnel, coverage, and reviews -------------

const FUNNEL_STAGES = [
  ['encountered', 'met'],
  ['noticed', 'noticed'],
  ['grounded', 'grounded'],
  ['retrievable', 'retrievable'],
  ['maintained', 'maintained'],
];

function renderVocabulary(words) {
  const list = $('recentVocabulary');
  const needle = ($('vocabSearch')?.value || '').trim().toLowerCase();
  const rows = needle
    ? words.filter(w => `${w.lemma} ${w.reading || ''}`.toLowerCase().includes(needle))
    : words;
  list.innerHTML = '';
  rows.forEach(word => {
    const row = document.createElement('div');
    row.className = 'vocabulary-row';
    const due = state.srsDueByLemma?.[word.lemma];
    const dueLabel = due
      ? (due.due * 1000 <= Date.now() ? 'due now' : `due ${new Date(due.due * 1000).toLocaleDateString()}`)
      : 'not a card yet';
    row.innerHTML = `<div><strong>${escapeHtml(word.lemma)}${word.reading ? ` <span class="word-reading">${escapeHtml(word.reading)}</span>` : ''}</strong><span>${escapeHtml(word.title || word.video || 'Recent immersion')}</span></div>
      <span class="evidence-category">${escapeHtml(word.status || word.category || 'Seen')}</span>
      <span class="fineprint">${escapeHtml(dueLabel)}</span>
      <div class="stack-actions"><button class="text-btn" data-status="declared_known">Known</button><button class="text-btn" data-status="ignored">Ignore</button></div>`;
    row.querySelectorAll('[data-status]').forEach(btn => btn.onclick = () => updateWordStatus(word, btn.dataset.status));
    list.appendChild(row);
  });
  if (!rows.length) {
    list.innerHTML = needle
      ? '<div class="empty">No words match that search.</div>'
      : '<div class="empty">Words appear after Japanese cues are watched, looked up, or mined.</div>';
  }
}

function renderFunnel(funnel) {
  const total = FUNNEL_STAGES.reduce((sum, [key]) => sum + Number(funnel?.[key] || 0), 0);
  if (!total) {
    $('acquisitionFunnel').innerHTML = '<div class="empty">Watch something with Japanese subtitles to start collecting words.</div>';
    return;
  }
  $('acquisitionFunnel').innerHTML = FUNNEL_STAGES.map(([key, label]) =>
    `<div class="funnel-stage funnel-${key}"><strong>${Number(funnel[key] || 0)}</strong><span>${label}</span></div>`
  ).join('');
}

async function loadSrs() {
  const video = state.selectedEpisode?.video || '';
  const [summary, queue] = await Promise.all([
    api('/api/srs/summary'),
    api(`/api/srs/due${video ? `?video=${encodeURIComponent(video)}` : ''}`),
  ]);
  state.srsSummary = summary;
  state.srsQueue = queue;
  state.srsDueByLemma = {};
  [...(queue.due || []), ...(queue.deferred_to_immersion || [])].forEach(row => {
    state.srsDueByLemma[row.lemma] = row;
  });
  renderSrs();
}

function renderSrs() {
  const queue = state.srsQueue || {};
  const summary = state.srsSummary || {};
  const due = queue.due || [];
  const deferred = queue.deferred_to_immersion || [];

  $('reviewDueCount').textContent = due.length ? `${due.length} word${due.length === 1 ? '' : 's'}` : 'Nothing due';
  const notes = [];
  if (deferred.length) notes.push(`${deferred.length} deferred to your next episode`);
  if (queue.suppressed_recent) notes.push(`${queue.suppressed_recent} seen too recently to test`);
  $('reviewDeferredNote').textContent = notes.join(' · ');
  $('startReviewBtn').disabled = !due.length;

  renderFunnel(summary.funnel);

  const coverage = $('upcomingCoverage');
  if (!state.selectedEpisode) {
    $('upcomingNote').textContent = 'Pick an episode to see what it covers.';
    coverage.innerHTML = '<div class="empty">No episode selected.</div>';
  } else if (!deferred.length) {
    $('upcomingNote').textContent = escapeHtml(state.selectedEpisode.title || '');
    coverage.innerHTML = '<div class="empty">This episode does not cover any words that are due.</div>';
  } else {
    $('upcomingNote').textContent = `covers ${deferred.length} due word${deferred.length === 1 ? '' : 's'}`;
    coverage.innerHTML = `<div class="coverage-chips">${deferred.slice(0, 12).map(row =>
      `<span class="coverage-chip">${escapeHtml(row.lemma)}</span>`).join('')}${
      deferred.length > 12 ? `<span class="fineprint">+${deferred.length - 12}</span>` : ''}</div>
      <p class="fineprint">Skipped in review \u2014 watching covers them.</p>`;
  }
}

function startReview() {
  const due = (state.srsQueue?.due || []).slice();
  if (!due.length) return;
  state.reviewSession = { queue: due, index: 0, total: due.length, shownAt: 0 };
  const dialog = $('reviewDialog');
  if (!dialog.open) dialog.showModal();
  showReviewCard();
}

function showReviewCard() {
  const session = state.reviewSession;
  if (!session) return;
  const row = session.queue[session.index];
  if (!row) return endReview();
  $('reviewProgress').textContent = `${session.index + 1} of ${session.total}`;
  const context = row.context || {};
  $('reviewBody').innerHTML = `<div class="review-prompt"><strong>${escapeHtml(row.lemma)}</strong>${
    context.sentence ? `<p class="review-sentence">${escapeHtml(context.sentence)}</p>` : ''}${
    context.title ? `<p class="fineprint">${escapeHtml(context.title)}</p>` : ''}</div>
    <div class="review-answer" hidden>
      ${row.reading ? `<p class="word-reading">${escapeHtml(row.reading)}</p>` : ''}
      ${row.glossary ? `<p>${escapeHtml(row.glossary)}</p>` : '<p class="fineprint">No glossary stored for this word.</p>'}
      ${row.pitch ? `<p class="fineprint">${escapeHtml(row.pitch)}</p>` : ''}
      <p class="fineprint">seen ${row.passive_since_review} time${row.passive_since_review === 1 ? '' : 's'} since last review \u00b7 ${row.distinct_contexts} context${row.distinct_contexts === 1 ? '' : 's'}</p>
    </div>`;
  $('reviewGrades').hidden = true;
  $('revealAnswerBtn').hidden = false;
  session.shownAt = Date.now();
}

function revealAnswer() {
  const answer = document.querySelector('#reviewBody .review-answer');
  if (answer) answer.hidden = false;
  $('revealAnswerBtn').hidden = true;
  $('reviewGrades').hidden = false;
}

async function gradeReview(rating) {
  const session = state.reviewSession;
  if (!session) return;
  const row = session.queue[session.index];
  await post('/api/srs/review', {
    key: row.key, rating: Number(rating),
    duration_ms: Math.min(60000, Date.now() - (session.shownAt || Date.now())),
  });
  session.index += 1;
  if (session.index >= session.queue.length) endReview();
  else showReviewCard();
}

function endReview() {
  state.reviewSession = null;
  const dialog = $('reviewDialog');
  if (dialog.open) dialog.close();
  loadSrs().catch(() => {});
  loadState().then(renderLearning).catch(() => {});
}


async function acceptSubtitleSync(syncId, accepted) {
  await post('/api/subtitle-sync/accept', { sync_id: syncId, accepted });
  showToast(accepted ? 'Using the engine alignment.' : 'Reverted to raw timing.');
  await pollSubtitleSync(true);
  const ep = state.selectedEpisode;
  if (ep) await loadPlayerSubs(ep);
}

// Queue alignment for the episodes after this one, so the next episode is
// already synced by the time you reach it.
async function prepareUpcomingSyncs(ep) {
  if (!ep) return;
  const series = state.series.find(s => (s.episodes || []).some(item => item.video === ep.video));
  const episodes = series?.episodes || [];
  const index = episodes.findIndex(item => item.video === ep.video);
  if (index < 0) return;
  const upcoming = episodes.slice(index + 1, index + 3).map(item => item.video).filter(Boolean);
  if (!upcoming.length) return;
  try {
    await post('/api/subtitle-sync/prepare', { videos: upcoming, languages: ['ja'] });
  } catch {
    // Speculative work; never surface a failure to the viewer.
  }
}
