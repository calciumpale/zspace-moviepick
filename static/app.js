const byId = (id) => document.getElementById(id);

const browseHead = byId('browse-head');
const pageTitle = byId('page-title');
const searchForm = byId('search-form');
const queryInput = byId('query');
const resultsList = byId('results-list');
const resultCount = byId('result-count');
const catalogState = byId('catalog-state');
const catalog = byId('catalog');
const catalogTail = byId('catalog-tail');
const catalogLoadStatus = byId('catalog-load-status');
const catalogLoadButton = byId('catalog-load-button');
const kindControls = byId('kind-controls');
const boardButtons = [...byId('board-controls').querySelectorAll('[data-board]')];
const genreSelect = byId('catalog-genre');
const sortSelect = byId('catalog-sort');
const onlyDirect = byId('only-direct');
const searchView = byId('search-view');
const backDownloads = byId('back-downloads');
const searchKindControls = byId('search-kind-controls');
const matchingWorks = byId('matching-works');
const matchingWorksStatus = byId('matching-works-status');
const matchingWorksMore = byId('matching-works-more');
const inlineSources = {
  extra: { list: byId('search-extra-list'), status: byId('search-extra-status'), retry: byId('search-extra-retry') },
  http: { list: byId('search-http-list'), status: byId('search-http-status'), retry: byId('search-http-retry') },
};
const sourceDialog = byId('source-dialog');
const sourceBackLabel = byId('back-sources-label');
const sourceResults = byId('source-results');
const extraResults = byId('extra-results');
const quarkLinkToggle = byId('quark-link-toggle');
const quarkLinkForm = byId('quark-link-form');
const quarkLinkUrl = byId('quark-link-url');
const quarkLinkTitle = byId('quark-link-title');
const quarkLinkStatus = byId('quark-link-status');
const quarkLinkSubmit = byId('quark-link-submit');
const destinationDialog = byId('destination-dialog');
const destinationBack = byId('back-destination');
const destinationForm = byId('destination-form');
const quarkFiles = byId('quark-files');
const quarkFilesStatus = byId('quark-files-status');
const quarkFilesRetry = byId('quark-files-retry');
const quarkFileOptions = byId('quark-file-options');
const quarkFilesToggle = byId('quark-files-toggle');
const startDownload = byId('start-download');
const dialogMessage = byId('dialog-message');
const jobList = byId('job-list');
const queueState = byId('queue-state');
const toast = byId('toast');

const destinations = { movie: '电影', tv: '电视剧' };
const downloadModes = {
  magnet: { label: '磁力下载', action: '磁力下载' },
  quark: { label: '夸克网盘', action: '转存并下载' },
};
const quarkFileLimit = 24;
const quarkPhases = { running: '正在转存', saved_to_quark: '已转存', downloading: '下载中' };
const boardNames = Object.fromEntries(boardButtons.map((button) => [button.dataset.board, button.textContent]));
const defaultBoard = 'new-releases';
const officialHosts = ['netflix.com', 'iqiyi.com', 'iq.com', 'imdb.com', 'movie.douban.com', 'tvmaze.com', 'itunes.apple.com', 'tv.apple.com'];
const imageHosts = ['archive.org', 'wikimedia.org', 'blender.org', 'nflxso.net', 'nflximg.net', 'nflximg.com',
  'nflxext.com', 'iqiyipic.com', 'loc.gov', 'netflix.com', 'nasa.gov', 'cinemata.org', 'images.metahub.space',
  'static.tvmaze.com', 'mzstatic.com', 'cms-bucket.ws.126.net', 'cms-bucket.nosdn.127.net', 'dingyue.nosdn.127.net',
  'img.cctvpic.com'];
const statuses = {
  queued: '排队中',
  resolving: '准备中',
  downloading: '下载中',
  completed: '已入库',
  failed: '下载失败',
};
const activeStatuses = new Set(['queued', 'resolving', 'downloading']);
const recentReads = new Map();
const integerFormat = new Intl.NumberFormat('zh-CN');
const decimalFormat = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 });
const catalogCacheMs = 150000;
const sourceCacheMs = 45000;

let catalogRequest;
let activeSearch;
let visibleView;
let catalogScroll = 0;
let sourceRequest;
let sourceWork;
let sourceEntry;
let destinationEntry;
let quarkFileRequest;
let quarkLinkRequest;
let selection;
let submittingDownload = false;
let toastTimer;
let queueTimer;
let queuePending = false;
let queueRefreshRequested = false;
let queueLastRead = 0;
let queueSyncing = true;
let queueUnavailable = false;
let queueStale = '';
let queueJobs = [];
const jobRows = new Map();
const trackerRequests = new Map();
const trackerErrors = new Map();
let currentKind = '';
let currentBoard = defaultBoard;
let currentPage = 0;
let boardPage;
const shownCards = new Set();
const shownPicks = new Set();
let catalogLoading = true;
let catalogError = '';
const retrying = new Set();
const catalogObserver = typeof IntersectionObserver === 'function'
  ? new IntersectionObserver((entries) => {
      if (!catalog.hidden && !catalogError && hasMoreCards() && entries.some((entry) => entry.isIntersecting)) {
        loadCatalogBatch();
      }
    }, { rootMargin: '0px 0px 320px 0px' })
  : null;

function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text) element.textContent = text;
  return element;
}

function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
  svg.setAttribute('class', 'icon');
  svg.setAttribute('aria-hidden', 'true');
  use.setAttribute('href', '#i-' + name);
  svg.append(use);
  return svg;
}

async function request(path, options = {}) {
  let response;
  try {
    response = await fetch(path, {
      cache: 'no-store',
      ...options,
      headers: { Accept: 'application/json', ...options.headers },
    });
  } catch (error) {
    if (!(error instanceof TypeError)) throw error;
    throw Object.assign(new Error('暂时无法连接极空间，请重试。'), { retryable: true });
  }
  const data = await response.json().catch(() => null);
  if (options.signal?.aborted) throw options.signal.reason;
  if (!response.ok || !data) {
    const detail = data?.error || data?.message;
    const message = typeof detail === 'string' ? detail : '连接失败，请稍后再试。';
    const id = response.headers.get('X-Request-ID');
    const error = new Error(response.status >= 500 && id ? message + ' 请求编号 ' + id : message);
    error.retryable = [429, 502, 503, 504].includes(response.status) || (response.ok && !data);
    throw error;
  }
  return data;
}

function post(path, body = {}, signal) {
  const headers = { 'Content-Type': 'application/json' };
  const proof = document.querySelector('meta[name="direct-pick-page"]')?.content;
  if (proof) headers['X-Direct-Pick-Page'] = proof;
  return request(path, {
    method: 'POST',
    headers,
    redirect: 'error',
    body: JSON.stringify(body),
    signal,
  });
}

function readRecent(path, signal, ttl, load) {
  if (signal.aborted) throw signal.reason;
  const cached = recentReads.get(path);
  recentReads.delete(path);
  if (cached && cached.expires > Date.now()) {
    recentReads.set(path, cached);
    return cached.data;
  }
  return load().then((data) => {
    if (!signal.aborted && data.status !== 'unreachable' && !data.warnings?.length) {
      recentReads.set(path, { data, expires: Date.now() + ttl });
      if (recentReads.size > 36) recentReads.delete(recentReads.keys().next().value);
    }
    return data;
  });
}

function waitForRead(signal, delay = 1000) {
  return new Promise((resolve, reject) => {
    if (signal.aborted) return reject(signal.reason);
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', cancel);
      resolve();
    }, delay);
    function cancel() {
      clearTimeout(timer);
      reject(signal.reason);
    }
    signal.addEventListener('abort', cancel, { once: true });
  });
}

async function readSearch(path, signal) {
  for (let attempt = 0; ; attempt += 1) {
    const controller = new AbortController();
    const cancel = () => controller.abort();
    if (signal.aborted) throw signal.reason;
    signal.addEventListener('abort', cancel, { once: true });
    const timeout = setTimeout(cancel, 9000);
    try {
      return await request(path, { signal: controller.signal });
    } catch (error) {
      if (signal.aborted) throw signal.reason;
      const timedOut = controller.signal.aborted;
      if (attempt >= 1 || (!timedOut && !error.retryable)) {
        if (timedOut) throw new Error('极空间响应超时，请重试。');
        throw error;
      }
    } finally {
      clearTimeout(timeout);
      signal.removeEventListener('abort', cancel);
    }
    await waitForRead(signal);
  }
}

async function readExtra(path, signal, onPending) {
  const controller = new AbortController();
  const cancel = () => controller.abort();
  if (signal.aborted) cancel();
  signal.addEventListener('abort', cancel, { once: true });
  const timeout = setTimeout(cancel, 42000);
  try {
    for (let attempt = 0; ; attempt += 1) {
      const data = await readSearch(path, controller.signal);
      if (!data.pending) return data;
      onPending?.(data);
      // Catch a fast first provider without polling a slow source every few hundred milliseconds.
      await waitForRead(controller.signal, attempt === 0 ? 300 : attempt === 1 ? 650 : 1000);
    }
  } catch (error) {
    if (controller.signal.aborted && !signal.aborted) throw new Error('片源响应较慢，请稍后重试。');
    throw error;
  } finally {
    clearTimeout(timeout);
    signal.removeEventListener('abort', cancel);
  }
}

function announce(text, showDownloads = false) {
  clearTimeout(toastTimer);
  toast.textContent = text;
  if (showDownloads) {
    const link = node('a', 'toast-link', '查看任务');
    link.href = '#downloads';
    link.addEventListener('click', openDownloads);
    toast.append(link);
  }
  toast.hidden = false;
  toastTimer = setTimeout(() => { toast.hidden = true; }, 4600);
}

function thumbFor({ board, id, poster, thumb }) {
  const subject = /^douban:([1-9][0-9]{0,17})$/.exec(id)?.[1];
  if (subject || board === 'douban') return subject && poster === '/api/catalog/douban-poster/' + subject ? poster : '';
  return trustedLink(poster || thumb, imageHosts);
}

function trustedLink(value, hosts) {
  try {
    const image = new URL(value);
    const host = image.hostname;
    if (image.protocol === 'https:' && !image.username && !image.password &&
        hosts.some((domain) => host === domain || host.endsWith('.' + domain))) {
      return image.href;
    }
  } catch {
    return '';
  }
  return '';
}

function showDestination(result, trigger) {
  quarkFileRequest?.abort();
  const sourceScroll = sourceDialog.open ? sourceDialog.scrollTop : null;
  destinationEntry = { trigger, sourceScroll };
  if (sourceScroll !== null) sourceDialog.close();
  selection = result;
  destinationForm.reset();
  dialogMessage.hidden = true;
  const quark = result.mode === 'quark';
  quarkFiles.hidden = !quark;
  quarkFileOptions.replaceChildren();
  quarkFilesToggle.hidden = true;
  quarkFilesRetry.hidden = true;
  quarkFilesStatus.textContent = '';
  byId('picked-title').textContent = result.title;
  const size = result.size > 0 && !/\b(?:GB|GiB|MB|MiB)\b/.test(result.quality || '') ? bytes(result.size) : '';
  const details = [result.source, downloadModes[result.mode]?.label, result.quality, size].filter(Boolean);
  const pickedMeta = byId('picked-meta');
  pickedMeta.textContent = details.join(' · ');
  pickedMeta.hidden = !details.length;
  const description = byId('picked-description');
  description.textContent = result.description || '';
  description.hidden = !description.textContent;
  const defaultDestination = destinationForm.elements.kind;
  defaultDestination.value = Object.hasOwn(destinations, result.kind) ? result.kind : 'movie';
  updateDownloadAction();
  destinationDialog.returnValue = '';
  destinationDialog.showModal();
  destinationDialog.scrollTop = 0;
  if (quark) loadQuarkFiles();
}

function updateDownloadAction() {
  const options = [...quarkFileOptions.querySelectorAll('input')];
  const selected = options.filter((input) => input.checked).length;
  const available = options.length;
  const quark = selection?.mode === 'quark';
  startDownload.disabled = submittingDownload || (quark && !selected);
  startDownload.textContent = submittingDownload ? '正在添加…' : downloadModes[selection?.mode]?.action || '开始下载';
  quarkFilesToggle.textContent = selected === available ? '取消全选' : '全选';
  if (quark && available) {
    for (const input of options) input.disabled = !input.checked && selected >= quarkFileLimit;
    const note = available > quarkFileLimit ? '每次最多选 ' + quarkFileLimit + ' 个。' : '';
    quarkFilesStatus.textContent = (selected ? '已选 ' + selected + ' 个文件。' : '请勾选要保存的文件。') + note;
  }
}

async function loadQuarkFiles() {
  if (selection?.mode !== 'quark' || !destinationDialog.open) return;
  quarkFileRequest?.abort();
  const controller = new AbortController();
  quarkFileRequest = controller;
  const id = selection.id;
  quarkFileOptions.replaceChildren();
  quarkFilesToggle.hidden = true;
  quarkFilesRetry.hidden = true;
  quarkFilesStatus.textContent = '正在读取夸克分享的文件…';
  dialogMessage.hidden = true;
  updateDownloadAction();
  try {
    const path = '/api/extra-sources/' + encodeURIComponent(id);
    const { files } = await readRecent(path, controller.signal, sourceCacheMs, () => readExtra(path, controller.signal));
    if (controller.signal.aborted || !destinationDialog.open) return;
    const options = document.createDocumentFragment();
    for (const file of files) {
      const label = node('label', 'download-file');
      const input = node('input');
      input.type = 'checkbox';
      input.name = 'file';
      input.value = file.id;
      input.checked = files.length === 1;
      const details = node('span', '', file.name);
      const fileDetails = [file.path && file.path !== file.name ? file.path : '', bytes(file.size)].filter(Boolean);
      if (fileDetails.length) details.append(node('small', '', fileDetails.join(' · ')));
      label.append(input, details);
      options.append(label);
    }
    quarkFileOptions.append(options);
    quarkFilesToggle.hidden = files.length < 2 || files.length > quarkFileLimit;
    if (!files.length) quarkFilesStatus.textContent = '这个分享里没有可下载的视频文件。';
    updateDownloadAction();
  } catch (error) {
    if (!controller.signal.aborted && destinationDialog.open) {
      quarkFilesStatus.textContent = error.message;
      quarkFilesRetry.hidden = false;
    }
  }
}

function metadata(result) {
  const seconds = Number(result.duration);
  const duration = seconds > 0
    ? (seconds < 60 ? Math.round(seconds) + ' 秒' : Math.round(seconds / 60) + ' 分钟') : '';
  const genres = Array.isArray(result.genres) ? result.genres.slice(0, 2) : [];
  return [destinations[result.kind], result.release_date || result.year, duration, ...genres].filter(Boolean).join(' · ');
}

function resultCard(result, index) {
  const row = node('li');
  const onBoard = Boolean(result.board);
  const card = node('article', onBoard ? 'film-card board-card' : 'film-card');
  if (result.board === 'imdb') card.classList.add('imdb-card');
  const cover = node('div', 'cover');
  cover.setAttribute('aria-hidden', 'true');
  cover.append(icon(result.kind === 'tv' ? 'play' : 'film'));
  const imageURL = thumbFor(result);
  if (imageURL) {
    const image = node('img');
    if (index === 0) image.fetchPriority = 'high';
    if (index > 4) image.loading = 'lazy';
    image.decoding = 'async';
    image.referrerPolicy = 'no-referrer';
    image.alt = '';
    image.addEventListener('error', () => image.remove(), { once: true });
    image.src = imageURL;
    cover.append(image);
  }

  const text = node('div', 'card-text');
  text.append(node('h3', 'result-title', result.title));
  const details = metadata(result);
  if (details) text.append(node('p', 'film-meta', details));
  const ratingSource = result.rating_source || (result.board === 'douban' ? '豆瓣' : 'IMDb');
  if (Number.isFinite(result.rating)) text.append(node('p', 'film-rating', ratingSource + ' ' + result.rating.toFixed(1)));
  const ready = !onBoard || result.availability === 'found';
  const status = ready ? (result.source === 'Netflix Open Content' ? 'Netflix 开放作品 · 有直链' : '有直链')
    : result.availability === 'missing' ? '暂无直链' : '查片源';
  text.append(node('p', ready ? 'card-status card-ready' : 'card-status', status));

  const button = node('button', 'card-action');
  button.type = 'button';
  button.setAttribute('aria-label', (onBoard ? '查片源 ' : '下载 ') + result.title);
  const download = node('span', 'card-download');
  download.append(icon(onBoard ? 'search' : 'download'));
  button.append(download);
  button.addEventListener('click', () => onBoard ? showSources(result, card, button) : showDestination(result, button));
  card.append(cover, text, button);
  row.append(card);
  return row;
}

function showSources(work, card, trigger, pastedLink = null) {
  sourceRequest?.abort();
  const controller = new AbortController();
  sourceRequest = controller;
  sourceWork = work;
  const pasteOpen = pastedLink !== null;
  sourceEntry = { trigger, directPaste: pasteOpen };
  setQuarkLinkForm(false);
  byId('source-title').textContent = work.title || '夸克分享';
  const sourceMeta = byId('source-meta');
  sourceMeta.textContent = metadata(work);
  sourceMeta.hidden = !sourceMeta.textContent;
  const officialPage = byId('official-page');
  const href = trustedLink(work.page_url, officialHosts);
  officialPage.hidden = !href;
  if (href) officialPage.href = href;
  byId('http-sources').hidden = !card;
  sourceResults.replaceChildren();
  extraResults.replaceChildren();
  byId('match-state').textContent = card ? '正在核对同名、年份和直链…' : '';
  const extraState = byId('extra-state');
  extraState.textContent = pasteOpen ? '' : '正在查找磁力与夸克分享…';
  extraState.hidden = pasteOpen;
  if (!sourceDialog.open) {
    sourceDialog.showModal();
    sourceDialog.scrollTop = 0;
  }
  if (card) findHttpSources(work, card, controller);
  if (pasteOpen) setQuarkLinkForm(true, pastedLink);
  else findExtraSources(work, controller);
}

function setQuarkLinkForm(open, pastedLink = '') {
  quarkLinkForm.hidden = !open;
  quarkLinkToggle.setAttribute('aria-expanded', String(open));
  quarkLinkToggle.textContent = open ? '收起分享输入' : '粘贴夸克分享';
  sourceBackLabel.textContent = open && !sourceEntry?.directPaste ? '返回片源' : '返回结果';
  if (open) {
    quarkLinkUrl.value = pastedLink;
    quarkLinkTitle.placeholder = sourceWork?.title ? '留空沿用当前片名' : '';
    quarkLinkUrl.focus();
  } else {
    quarkLinkRequest?.abort();
    quarkLinkForm.reset();
    quarkLinkUrl.removeAttribute('aria-invalid');
    quarkLinkStatus.hidden = true;
    quarkLinkStatus.textContent = '';
    quarkLinkSubmit.disabled = false;
    quarkLinkSubmit.textContent = '查看文件';
  }
}

function findPastedShare(text) {
  return text?.match(/https?:\/\/pan\.quark\.cn\/[^\s<>"'，。；、）】》]+/i)?.[0] || '';
}

function openPastedShare(url, trigger = queryInput) {
  const search = visibleView === 'search' ? activeSearch : null;
  const title = search?.term || '';
  queryInput.value = title;
  showSources({ title, kind: search ? search.kind : currentKind }, null, trigger, url);
}

function validQuarkLink(value) {
  try {
    const url = new URL(value);
    return url.protocol === 'https:' && url.host === 'pan.quark.cn' && !url.username && !url.password;
  } catch {
    return false;
  }
}

async function registerQuarkShare(event) {
  event.preventDefault();
  if (!sourceDialog.open || quarkLinkSubmit.disabled) return;
  const url = quarkLinkUrl.value.trim();
  if (!validQuarkLink(url)) {
    quarkLinkStatus.textContent = '请输入以 https://pan.quark.cn/ 开头的分享链接。';
    quarkLinkStatus.hidden = false;
    quarkLinkUrl.setAttribute('aria-invalid', 'true');
    quarkLinkUrl.focus();
    return;
  }
  const title = quarkLinkTitle.value.trim() || sourceWork?.title || '';
  const kind = sourceWork?.kind;
  const controller = new AbortController();
  quarkLinkRequest = controller;
  quarkLinkSubmit.disabled = true;
  quarkLinkSubmit.textContent = '正在读取…';
  quarkLinkStatus.hidden = true;
  try {
    const { result } = await post('/api/extra-links', { url, title }, controller.signal);
    if (controller.signal.aborted || !sourceDialog.open) return;
    if (result?.mode !== 'quark' || !/^[A-Za-z0-9:_-]{1,160}$/.test(result.id || '')) {
      throw new Error('未能读取这个夸克分享，请重试。');
    }
    showDestination({ ...result, kind: result.kind || kind }, quarkLinkSubmit);
  } catch (error) {
    if (!controller.signal.aborted && sourceDialog.open) {
      quarkLinkStatus.textContent = error.message;
      quarkLinkStatus.hidden = false;
    }
  } finally {
    if (!controller.signal.aborted) {
      quarkLinkSubmit.disabled = false;
      quarkLinkSubmit.textContent = '查看文件';
    }
  }
}

function sourceRow(result, work) {
  const row = node('li', 'source-row');
  const summary = node('div');
  const mode = downloadModes[result.mode];
  const kind = result.kind || work.kind;
  const quickMagnet = result.mode === 'magnet' && Object.hasOwn(destinations, kind);
  const detail = [mode?.label, result.source, result.quality, bytes(result.size)].filter(Boolean);
  summary.append(node('strong', '', result.title));
  if (detail.length) summary.append(node('p', 'film-meta', detail.join(' · ')));
  const action = quickMagnet ? '下载到' + destinations[kind]
    : result.mode === 'magnet' ? '选择目录' : result.mode === 'quark' ? '选文件' : '下载';
  const download = node('button', 'secondary', action);
  download.type = 'button';
  download.setAttribute('aria-label', action + ' ' + result.title);
  if (quickMagnet) {
    const status = node('p', 'source-download-status');
    status.setAttribute('role', 'status');
    summary.append(status);
    download.addEventListener('click', async () => {
      if (download.getAttribute('aria-disabled') === 'true') return;
      download.setAttribute('aria-disabled', 'true');
      download.textContent = '正在入队…';
      download.setAttribute('aria-label', '正在入队 ' + result.title);
      status.textContent = '';
      try {
        const { job } = await post('/api/extra-jobs', { id: result.id, kind });
        const message = (job?.status === 'completed' ? '影片已入库' : '任务已添加') + ' · 影视库/' + destinations[kind];
        status.textContent = message;
        download.textContent = '已入队';
        download.setAttribute('aria-label', '已入队 ' + result.title);
        if (!sourceDialog.open) announce(message, true);
        refreshQueue(true);
      } catch (error) {
        status.textContent = error.message;
        download.textContent = action;
        download.setAttribute('aria-label', action + ' ' + result.title);
        download.removeAttribute('aria-disabled');
        if (!sourceDialog.open) announce(error.message);
      }
    });
  } else {
    download.addEventListener('click', () => showDestination({ ...result, kind }, download));
  }
  row.append(summary, download);
  return row;
}

async function findHttpSources(work, card, controller) {
  const state = byId('match-state');
  const path = '/api/matches?id=' + encodeURIComponent(work.id);
  const { signal } = controller;
  try {
    const data = await readRecent(path, signal, sourceCacheMs, () => request(path, { signal }));
    if (!canUpdateSources(controller)) return;
    const badge = card.querySelector('.card-status');
    badge.textContent = data.status === 'found' ? '有直链' : data.status === 'missing' ? '暂无直链' : '查片源';
    badge.classList.toggle('card-ready', data.status === 'found');
    state.textContent = data.results.length
      ? '极空间已验证以下文件可直接读取。'
      : data.status === 'unreachable' ? '直链来源暂时无法连接，可以稍后再查。'
        : '暂时没有核验到这部影片的直链。';
    sourceResults.append(...data.results.map((result) => sourceRow(result, work)));
  } catch (error) {
    if (canUpdateSources(controller)) state.textContent = error.message;
  }
}

async function findExtraSources(work, controller) {
  const state = byId('extra-state');
  const params = new URLSearchParams({ q: work.title, progressive: '1' });
  if (work.board && work.id) params.set('work_id', work.id);
  if (Object.hasOwn(destinations, work.kind)) params.set('kind', work.kind);
  if (/^\d{4}$/.test(work.year || '')) params.set('year', work.year);
  const path = '/api/extra-sources?' + params;
  const { signal } = controller;
  function update(data) {
    if (!canUpdateSources(controller)) return;
    appendExtraResults(extraResults, data.results, work);
    const message = extraSearchMessage(data, extraResults.childElementCount);
    if (state.textContent !== message) state.textContent = message;
    state.hidden = !message;
  }
  try {
    update(await readRecent(path, signal, sourceCacheMs, () => readExtra(path, signal, update)));
  } catch (error) {
    if (canUpdateSources(controller)) {
      state.textContent = error.message;
      state.hidden = false;
    }
  }
}

function appendExtraResults(list, results, work) {
  const shown = new Set(Array.from(list.children, (row) => row.dataset.sourceId));
  const fragment = document.createDocumentFragment();
  for (const result of results) {
    if (!Object.hasOwn(downloadModes, result.mode) || shown.has(result.id)) continue;
    const row = sourceRow(result, work);
    row.dataset.sourceId = result.id;
    fragment.append(row);
    shown.add(result.id);
  }
  if (fragment.childElementCount) list.append(fragment);
}

function canUpdateSources(controller) {
  return !controller.signal.aborted && (sourceDialog.open || destinationEntry?.sourceScroll != null);
}

function closeSourceFlow() {
  sourceRequest?.abort();
  setQuarkLinkForm(false);
  sourceWork = null;
  const trigger = sourceEntry?.trigger;
  sourceEntry = null;
  trigger?.focus({ preventScroll: true });
}

function extraSearchMessage(data, count) {
  if (data.pending) return count ? '继续查找其他片源…' : '正在查找磁力与夸克分享…';
  const warnings = data.warnings?.filter((message) => typeof message === 'string').join(' · ');
  if (warnings) return warnings;
  if (count) return '';
  return data.available?.magnet === false && data.available?.quark === false
    ? '磁力与夸克片源暂未连接。' : '暂未查到可用的磁力或夸克分享。';
}

function renderCatalogHeading() {
  for (const button of boardButtons) {
    button.setAttribute('aria-pressed', String(button.dataset.board === currentBoard));
  }
  for (const button of kindControls.querySelectorAll('button')) {
    button.setAttribute('aria-pressed', String(button.dataset.kind === currentKind));
  }
  byId('results-title').textContent = boardNames[currentBoard];
  const description = byId('board-description');
  const info = boardPage?.info;
  const inRange = info?.date_start && info?.date_end ? info.date_start + ' 至 ' + info.date_end : '';
  const amount = boardPage
    ? (onlyDirect.checked ? '已核验 ' : genreSelect.value || currentKind ? '筛选结果 ' : '共 ') +
      integerFormat.format(boardPage.total) + ' 部' : '';
  const extra = shownPicks.size
    ? '已显示 ' + shownPicks.size + (info?.id === 'imdb' ? ' 部榜外可下载作品' : ' 部开放作品') : '';
  description.textContent = [info?.source, inRange || info?.as_of, amount, extra].filter(Boolean).join(' · ');
  description.hidden = !description.textContent;
  const attribution = byId('board-attribution');
  attribution.textContent = info?.attribution
    ? info.attribution + (info.poster_source ? ' 海报来自 ' + info.poster_source + '。' : '') : '';
  if (info?.id === 'tvmaze') {
    for (const [label, url, hosts] of [
      ['TVmaze', info.source_url, ['www.tvmaze.com']],
      ['许可', info.license_url, ['creativecommons.org']],
    ]) {
      const href = trustedLink(url, hosts);
      if (!href) continue;
      const link = node('a', '', label);
      link.href = href;
      link.target = '_blank';
      link.rel = 'noreferrer';
      attribution.append(' ', link);
    }
  }
  attribution.hidden = !attribution.textContent;
  resultsList.dataset.board = currentBoard;
}

function renderGenreOptions(genres) {
  if (!Array.isArray(genres)) return;
  const selected = genreSelect.value;
  const labels = new Set(genres);
  if (selected) labels.add(selected);
  const choices = ['', ...labels];
  const unchanged = choices.length === genreSelect.options.length &&
    choices.every((choice, index) => choice === genreSelect.options[index].value);
  if (!unchanged) {
    genreSelect.replaceChildren(...choices.map((choice) => new Option(choice || '全部题材', choice)));
    genreSelect.value = selected;
  }
  genreSelect.disabled = labels.size === 0;
}

function hasMoreCards() {
  return Boolean(boardPage && currentPage < boardPage.pages);
}

function renderCatalogStatus() {
  const more = hasMoreCards();
  const count = shownCards.size;
  const countText = count ? '当前显示 ' + count + ' 部／集' : '';
  if (resultCount.textContent !== countText) resultCount.textContent = countText;
  resultsList.setAttribute('aria-busy', String(catalogLoading));

  let message = '';
  if (!count) {
    if (catalogError) message = catalogError;
    else if (catalogLoading) message = '正在加载片单…';
    else if (boardPage?.info?.awaiting_snapshot) message = '片单暂未同步。首次启动后可稍后刷新。';
    else if (!more) {
      message = onlyDirect.checked
        ? '这里还没有已核验的直链。关闭筛选后可浏览片单并逐部查找。'
        : genreSelect.value ? '当前片单没有符合这个题材的作品。' : '这个分类暂时没有影片。';
    }
  }
  catalogState.hidden = !message;
  if (catalogState.textContent !== message) catalogState.textContent = message;

  let tailMessage = '';
  if (count) {
    if (catalogLoading) tailMessage = '正在加载更多…';
    else if (catalogError) tailMessage = catalogError;
    else if (!more && currentPage > 1) tailMessage = '已显示全部';
  }
  catalogLoadStatus.hidden = !tailMessage;
  if (catalogLoadStatus.textContent !== tailMessage) catalogLoadStatus.textContent = tailMessage;
  const keepingFocus = catalogLoading && document.activeElement === catalogLoadButton;
  catalogLoadButton.hidden = !catalogError && Boolean(catalogObserver || !more) && !keepingFocus;
  catalogLoadButton.setAttribute('aria-disabled', String(catalogLoading));
  catalogLoadButton.textContent = catalogLoading ? '正在加载…' : catalogError ? '重试' : '加载更多';

  catalogObserver?.disconnect();
  if (!catalog.hidden && !catalogLoading && !catalogError && more) catalogObserver?.observe(catalogTail);
}

function addCatalogCards(cards) {
  const list = document.createDocumentFragment();
  for (const card of cards) {
    if (shownCards.has(card.id) || (currentKind && card.kind !== currentKind)) continue;
    list.append(resultCard(card, shownCards.size));
    shownCards.add(card.id);
  }
  const firstCard = list.firstElementChild;
  resultsList.append(list);
  return firstCard;
}

async function loadCatalogBatch() {
  if (catalogLoading || !catalogRequest || (currentPage > 0 && !hasMoreCards())) return;
  const controller = catalogRequest;
  const page = currentPage + 1;
  catalogLoading = true;
  catalogError = '';
  renderCatalogStatus();
  try {
    const board = currentBoard;
    const params = new URLSearchParams({ board, kind: currentKind, page: String(page),
      direct: onlyDirect.checked ? '1' : '0' });
    if (!onlyDirect.checked) params.set('catalog_only', '1');
    if (genreSelect.value) params.set('genre', genreSelect.value);
    if (sortSelect.value !== 'default') params.set('sort', sortSelect.value);
    const path = '/api/catalog?' + params;
    const { signal } = controller;
    const data = await readRecent(path, signal, onlyDirect.checked ? sourceCacheMs : catalogCacheMs,
      () => request(path, { signal }));
    if (controller.signal.aborted) return;
    boardPage = data;
    currentPage = page;
    renderGenreOptions(data.genres);
    for (const card of data.picks) shownPicks.add(card.id);
    const firstCard = addCatalogCards([...data.picks, ...data.items]);
    if (firstCard && document.activeElement === catalogLoadButton) {
      firstCard.querySelector('button').focus({ preventScroll: true });
    }
  } catch (error) {
    if (!controller.signal.aborted) catalogError = error.message;
  } finally {
    if (!controller.signal.aborted) {
      catalogLoading = false;
      renderCatalogHeading();
      renderCatalogStatus();
    }
  }
}

function reloadCatalog() {
  catalogRequest?.abort();
  const controller = new AbortController();
  catalogRequest = controller;
  currentPage = 0;
  boardPage = null;
  catalogLoading = false;
  shownCards.clear();
  shownPicks.clear();
  resultsList.replaceChildren();
  renderCatalogHeading();
  loadCatalogBatch();
}

async function loadMatchingWorks() {
  const search = activeSearch;
  if (!search || search.worksBusy) return;
  const { signal } = search.controller;
  search.worksBusy = true;
  matchingWorks.setAttribute('aria-busy', 'true');
  matchingWorksMore.setAttribute('aria-disabled', 'true');
  matchingWorksStatus.textContent = '正在搜索影片…';
  let failed = false;
  try {
    if (!search.buffer.length && search.page < search.pages) {
      const params = new URLSearchParams({ board: 'all', catalog_only: '1', q: search.term,
        kind: search.kind, page: String(search.page + 1) });
      const path = '/api/catalog?' + params;
      const data = await readRecent(path, signal, catalogCacheMs, () => readSearch(path, signal));
      if (signal.aborted) return;
      search.page = data.page;
      search.pages = data.pages;
      search.total = data.total;
      search.buffer = data.items.slice();
    }
    const offset = matchingWorks.childElementCount;
    const rows = search.buffer.splice(0, 4).map((item, index) => resultCard(item, offset + index));
    matchingWorks.append(...rows);
    if (rows.length && document.activeElement === matchingWorksMore) {
      rows[0].querySelector('button').focus({ preventScroll: true });
    }
    matchingWorksStatus.textContent = search.total
      ? '找到 ' + integerFormat.format(search.total) + ' 部'
      : '未找到匹配影片，可查看下方片源，或试试其他片名。';
  } catch (error) {
    if (!signal.aborted) {
      matchingWorksStatus.textContent = error.message;
      failed = true;
    }
  } finally {
    if (!signal.aborted) {
      search.worksBusy = false;
      matchingWorks.setAttribute('aria-busy', 'false');
      matchingWorksMore.setAttribute('aria-disabled', 'false');
      matchingWorksMore.textContent = failed ? '重试搜索影片' : '显示更多影片';
      matchingWorksMore.hidden = !failed && !search.buffer.length && search.page >= search.pages;
    }
  }
}

async function loadInlineSources(group, retryRequest = false) {
  const search = activeSearch;
  if (!search || search.pendingSources.has(group)) return;
  const { list, status, retry } = inlineSources[group];
  const { signal } = search.controller;
  const isExtra = group === 'extra';
  const params = new URLSearchParams({ q: search.term });
  if (retryRequest) params.set('attempt', String(Date.now()));
  if (isExtra) {
    params.set('progressive', '1');
    if (search.kind) params.set('kind', search.kind);
  } else {
    params.set('verified', '1');
    params.set('async', '1');
  }
  search.pendingSources.add(group);
  list.setAttribute('aria-busy', 'true');
  retry.setAttribute('aria-disabled', 'true');
  status.textContent = isExtra ? '正在查找磁力与夸克分享…' : '正在核验直链…';
  const path = (isExtra ? '/api/extra-sources?' : '/api/search?') + params;
  if (isExtra && retryRequest) list.replaceChildren();
  function updateExtra(data) {
    if (signal.aborted) return;
    appendExtraResults(list, data.results, search);
    if (list.childElementCount) list.setAttribute('aria-busy', 'false');
    const message = extraSearchMessage(data, list.childElementCount);
    if (status.textContent !== message) status.textContent = message;
  }
  try {
    const load = () => readExtra(path, signal, isExtra ? updateExtra : undefined);
    const data = await (retryRequest ? load() : readRecent(path, signal, sourceCacheMs, load));
    if (signal.aborted) return;
    if (isExtra) updateExtra(data);
    else {
      const cards = data.results.filter((item) => !search.kind || item.kind === search.kind);
      list.replaceChildren(...cards.map((item) => sourceRow(item, search)));
      status.textContent = cards.length ? '' : '暂未核验到可下载的直链。';
    }
    retry.hidden = !data.warnings?.length;
  } catch (error) {
    if (!signal.aborted) {
      status.textContent = error.message;
      retry.hidden = false;
    }
  } finally {
    if (!signal.aborted) {
      search.pendingSources.delete(group);
      list.setAttribute('aria-busy', 'false');
      retry.setAttribute('aria-disabled', 'false');
    }
  }
}

function startSearch(term, kind = '') {
  activeSearch?.controller.abort();
  activeSearch = { term, kind, controller: new AbortController(), page: 0, pages: 1, buffer: [],
    pendingSources: new Set(), scrollTop: 0 };
  for (const button of searchKindControls.querySelectorAll('button')) {
    button.setAttribute('aria-pressed', String(button.dataset.kind === kind));
  }
  matchingWorks.replaceChildren();
  matchingWorksMore.hidden = true;
  for (const { list, retry } of Object.values(inlineSources)) {
    list.replaceChildren();
    retry.hidden = true;
  }
  loadMatchingWorks();
  loadInlineSources('extra');
  loadInlineSources('http');
}

function bytes(value) {
  if (!Number.isFinite(value) || value <= 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  const unit = Math.min(units.length - 1, Math.floor(Math.log(value) / Math.log(1024)));
  return (unit > 1 ? decimalFormat : integerFormat).format(value / (1024 ** unit)) + ' ' + units[unit];
}

function downloadEta(seconds) {
  if (seconds < 60) return Math.max(1, Math.ceil(seconds)) + ' 秒';
  if (seconds < 3600) return Math.ceil(seconds / 60) + ' 分钟';
  if (seconds < 86400) return decimalFormat.format(seconds / 3600) + ' 小时';
  return decimalFormat.format(seconds / 86400) + ' 天';
}

async function updateTracker(jobId, enabled) {
  if (trackerRequests.has(jobId)) return;
  const saving = typeof enabled === 'boolean';
  trackerRequests.set(jobId, saving ? '正在保存' : '正在核对');
  trackerErrors.delete(jobId);
  renderQueue();
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 40000);
  const path = '/api/jobs/' + encodeURIComponent(jobId) + '/tracker';
  try {
    let data;
    do {
      data = saving ? await post(path, { enabled }, controller.signal) : await readSearch(path, controller.signal);
      if (data.pending) await waitForRead(controller.signal, 1000);
    } while (data.pending);
    if (data.job?.job_id !== jobId || typeof data.job.tracker_enabled !== 'boolean') {
      throw new Error('极空间暂时无法确认 Tracker 状态。');
    }
    queueJobs = queueJobs.map((job) => job.job_id === jobId
      ? { ...job, tracker_enabled: data.job.tracker_enabled } : job);
    if (saving) announce(data.job.tracker_enabled ? '此任务已开启 OpenTrackr' : '此任务已关闭 OpenTrackr');
  } catch (error) {
    const message = controller.signal.aborted ? 'Tracker 响应超时，可以重新核对。' : error.message;
    trackerErrors.set(jobId, message);
    if (saving) announce(message);
  } finally {
    clearTimeout(timeout);
    trackerRequests.delete(jobId);
    renderQueue();
  }
}

function trackerControl(job) {
  const control = node('div', 'job-tracker');
  const label = node('label', 'tracker-label');
  const detail = node('small', 'tracker-note', '开启后，OpenTrackr 可见你的公网 IP 和本任务的种子指纹。');
  detail.id = 'tracker-note-' + job.job_id;
  const pending = trackerRequests.get(job.job_id);
  const error = trackerErrors.get(job.job_id);
  const known = typeof job.tracker_enabled === 'boolean' && !error;
  const input = node('input', 'tracker-switch');
  input.type = 'checkbox';
  input.setAttribute('switch', '');
  if (!('switch' in input)) input.setAttribute('role', 'switch');
  input.setAttribute('aria-label', '公开 Tracker · ' + job.title);
  input.setAttribute('aria-describedby', detail.id);
  input.dataset.trackerJob = job.job_id;
  input.checked = job.tracker_enabled === true;
  input.disabled = Boolean(pending) || !known;
  input.addEventListener('change', () => updateTracker(job.job_id, input.checked));
  label.append(node('span', '', '公开 Tracker'), input);
  control.append(label, detail);
  if (pending) control.append(node('p', 'tracker-note', pending + '…'));
  else if (!known) {
    if (error) control.append(node('p', 'job-error', error));
    const check = node('button', 'secondary', error ? '重新核对 Tracker' : '核对 Tracker 状态');
    check.type = 'button';
    check.addEventListener('click', () => updateTracker(job.job_id));
    control.append(check);
  }
  return control;
}

function jobRow(job) {
  const row = node('li', 'job');
  const top = node('div', 'job-head');
  const active = activeStatuses.has(job.status);
  const phase = job.mode === 'quark' && active ? quarkPhases[job.phase] : '';
  const status = node('span', 'job-status', phase || statuses[job.status] || '等待更新');
  status.dataset.status = job.status;
  top.append(node('h3', 'job-title', job.title), status);
  const details = [downloadModes[job.mode]?.label, job.source, '影视库/' + (destinations[job.kind] || '')].filter(Boolean);
  row.append(top, node('p', 'job-meta', details.join(' · ')));

  if (job.status === 'downloading') {
    const progress = node('progress');
    const done = Math.max(0, Number(job.downloaded_bytes) || 0);
    const total = Number(job.total_bytes);
    const detail = node('div', 'job-progress-text');
    progress.setAttribute('aria-label', job.title + '的下载进度');
    const connections = job.mode === 'magnet' ? 0 : Number(job.connections);
    const label = connections > 0 ? '当前 ' + connections + ' 路 · ' : '';
    detail.append(node('span', '', label + bytes(done) + (total ? ' / ' + bytes(total) : '')));
    if (total > 0) {
      progress.max = total;
      progress.value = Math.min(total, done);
      detail.append(node('span', '', Math.min(100, Math.floor(100 * done / total)) + '%'));
    }
    row.append(progress, detail);
  }
  if (active) {
    const activity = [];
    if (Number.isFinite(job.bytes_per_second) && job.bytes_per_second >= 0) {
      activity.push(bytes(job.bytes_per_second) + '/s');
    }
    if (Number.isFinite(job.eta_seconds) && job.eta_seconds >= 0) {
      activity.push('剩余约 ' + downloadEta(job.eta_seconds));
    }
    if (Number.isFinite(job.peer_count) && job.peer_count >= 0) {
      activity.push(integerFormat.format(job.peer_count) + ' 个节点');
    }
    if (activity.length) row.append(node('p', 'job-meta job-activity', activity.join(' · ')));
  }
  if (job.status === 'completed' && job.downloaded_bytes > 0) {
    const peak = Number(job.peak_connections);
    const summary = [bytes(job.downloaded_bytes), job.mode !== 'magnet' && peak > 1 ? '峰值 ' + peak + ' 路' : ''].filter(Boolean);
    row.append(node('p', 'job-meta', summary.join(' · ')));
  }

  if (job.mode === 'magnet' && job.tracker_supported) row.append(trackerControl(job));

  if (job.status === 'failed') {
    if (job.message) row.append(node('p', 'job-error', job.message));
    const button = node('button', 'secondary', job.downloaded_bytes > 0 ? '继续下载' : '重试');
    button.type = 'button';
    button.dataset.retry = job.job_id;
    button.disabled = retrying.has(job.job_id);
    button.setAttribute('aria-label', button.textContent + ' ' + job.title);
    button.addEventListener('click', async () => {
      retrying.add(job.job_id);
      button.disabled = true;
      try {
        await post('/api/jobs/' + encodeURIComponent(job.job_id) + '/retry');
        announce('任务已重新排队');
        await refreshQueue(true);
      } catch (error) {
        announce(error.message);
      } finally {
        retrying.delete(job.job_id);
        button.disabled = false;
        jobList.querySelectorAll('button[data-retry]').forEach((target) => {
          if (target.dataset.retry === String(job.job_id)) target.disabled = false;
        });
      }
    });
    row.append(button);
  }
  return row;
}

function renderQueue() {
  if (visibleView !== 'downloads') return;
  const currentIds = new Set();
  const focusedRetry = document.activeElement?.dataset.retry;
  const focusedTracker = document.activeElement?.dataset.trackerJob;
  let cursor = jobList.firstChild;
  for (const job of queueJobs) {
    const key = String(job.job_id);
    if (currentIds.has(key)) continue;
    currentIds.add(key);
    const state = JSON.stringify([job, trackerRequests.get(key), trackerErrors.get(key)]);
    let entry = jobRows.get(key);
    if (!entry || entry.state !== state) {
      const row = jobRow(job);
      if (entry?.row === cursor) cursor = cursor.nextSibling;
      entry?.row.remove();
      entry = { row, state };
      jobRows.set(key, entry);
    }
    if (entry.row !== cursor) jobList.insertBefore(entry.row, cursor);
    cursor = entry.row.nextSibling;
  }
  for (const [key, entry] of jobRows) {
    if (currentIds.has(key)) continue;
    entry.row.remove();
    jobRows.delete(key);
  }
  if (focusedRetry && !document.activeElement?.dataset.retry) {
    jobRows.get(focusedRetry)?.row.querySelector('[data-retry]')?.focus({ preventScroll: true });
  }
  if (focusedTracker && !document.activeElement?.dataset.trackerJob) {
    jobRows.get(focusedTracker)?.row.querySelector('[data-tracker-job]')?.focus({ preventScroll: true });
  }
  const message = queueUnavailable ? '暂时无法更新任务列表'
    : queueStale || (queueSyncing ? '正在同步下载任务…' : '暂无下载任务');
  if (queueState.textContent !== message) queueState.textContent = message;
  queueState.hidden = !queueUnavailable && !queueStale && queueJobs.length > 0;
  if (!trackerRequests.size) {
    const next = queueJobs.find((job) => job.tracker_supported && job.tracker_enabled == null &&
      activeStatuses.has(job.status) && !trackerErrors.has(job.job_id));
    if (next) void updateTracker(next.job_id);
  }
}

function scheduleQueue(delay) {
  clearTimeout(queueTimer);
  if (!document.hidden) queueTimer = setTimeout(refreshQueue, delay);
}

function queueInterval() {
  const active = queueJobs.some((job) => activeStatuses.has(job.status));
  if (visibleView !== 'downloads') return active ? 12000 : 25000;
  return queueSyncing && !queueUnavailable ? 700 : active ? 2400 : 10000;
}

async function refreshQueue(force = false) {
  if (document.hidden) return;
  if (queuePending) {
    queueRefreshRequested ||= force;
    return;
  }
  queuePending = true;
  clearTimeout(queueTimer);
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 9000);
  try {
    const options = { signal: controller.signal };
    if (!force && visibleView !== 'downloads') options.priority = 'low';
    const data = await request('/api/jobs', options);
    queueLastRead = performance.now();
    queueUnavailable = false;
    queueSyncing = Boolean(data.jobs_pending);
    const stale = (data.jobs_stale || []).map((mode) => downloadModes[mode]?.label).filter(Boolean);
    queueStale = stale.length ? stale.join('、') + '暂时无法同步，显示上次记录。' : '';
    queueJobs = data.jobs;
    const active = queueJobs.filter((job) => activeStatuses.has(job.status)).length;
    const navCount = byId('nav-count');
    const queueIndicator = byId('queue-indicator');
    navCount.textContent = active;
    navCount.hidden = !active;
    queueIndicator.textContent = active + ' 项进行中';
    queueIndicator.hidden = !active;
  } catch {
    queueUnavailable = true;
  } finally {
    clearTimeout(timeout);
    queuePending = false;
    renderQueue();
    const followUp = queueRefreshRequested;
    queueRefreshRequested = false;
    if (followUp) refreshQueue(true);
    else scheduleQueue(queueInterval());
  }
}

searchForm.addEventListener('submit', (event) => {
  event.preventDefault();
  const share = findPastedShare(queryInput.value);
  if (share) {
    openPastedShare(share);
    return;
  }
  const term = queryInput.value.trim();
  if (!term) {
    if (visibleView === 'search') window.location.hash = 'catalog';
    return;
  }
  const hash = '#search?' + new URLSearchParams({ q: term });
  if (window.location.hash === hash) startSearch(term);
  else window.location.hash = hash;
});
queryInput.addEventListener('paste', (event) => {
  const share = findPastedShare(event.clipboardData?.getData('text/plain'));
  if (!share) return;
  event.preventDefault();
  openPastedShare(share);
});

for (const button of kindControls.querySelectorAll('button')) {
  button.addEventListener('click', () => {
    if (currentKind === button.dataset.kind && !catalogError) return;
    currentKind = button.dataset.kind;
    reloadCatalog();
  });
}
for (const button of searchKindControls.querySelectorAll('button')) {
  button.addEventListener('click', () => {
    if (activeSearch && activeSearch.kind !== button.dataset.kind) startSearch(activeSearch.term, button.dataset.kind);
  });
}
for (const button of boardButtons) {
  button.addEventListener('click', () => {
    if (currentBoard === button.dataset.board && !currentKind && !catalogError) return;
    currentBoard = button.dataset.board;
    currentKind = '';
    genreSelect.value = '';
    renderGenreOptions([]);
    queryInput.value = '';
    reloadCatalog();
  });
}
onlyDirect.addEventListener('change', reloadCatalog);
genreSelect.addEventListener('change', reloadCatalog);
sortSelect.addEventListener('change', reloadCatalog);
catalogLoadButton.addEventListener('click', loadCatalogBatch);
matchingWorksMore.addEventListener('click', loadMatchingWorks);
for (const [group, { retry }] of Object.entries(inlineSources)) {
  retry.addEventListener('click', () => loadInlineSources(group, true));
}
byId('search-paste-share').addEventListener('click', (event) => openPastedShare('', event.currentTarget));
quarkLinkToggle.addEventListener('click', () => {
  setQuarkLinkForm(quarkLinkForm.hidden);
});
quarkLinkUrl.addEventListener('input', () => {
  quarkLinkUrl.removeAttribute('aria-invalid');
  quarkLinkStatus.hidden = true;
});
quarkLinkForm.addEventListener('submit', registerQuarkShare);
byId('back-sources').addEventListener('click', () => {
  if (!quarkLinkForm.hidden && !sourceEntry?.directPaste) {
    setQuarkLinkForm(false);
    quarkLinkToggle.focus({ preventScroll: true });
  } else {
    sourceDialog.close();
  }
});
byId('close-sources').addEventListener('click', () => sourceDialog.close());
sourceDialog.addEventListener('close', () => {
  if (!sourceDialog.open && destinationEntry?.sourceScroll == null) closeSourceFlow();
});
function normalLinkClick(event) {
  return !event.defaultPrevented && event.button === 0 && !event.altKey && !event.ctrlKey &&
    !event.metaKey && !event.shiftKey;
}

function openDownloads(event) {
  if (!normalLinkClick(event)) return;
  event.preventDefault();
  if (visibleView === 'downloads') return;
  const returnHash = visibleView === 'search' ? window.location.hash : '#catalog';
  window.history.pushState({ directPickReturn: returnHash }, '', '#downloads');
  changeView();
}

byId('downloads-nav').addEventListener('click', openDownloads);
backDownloads.addEventListener('click', (event) => {
  if (!normalLinkClick(event)) return;
  event.preventDefault();
  if (window.history.state?.directPickReturn === backDownloads.hash) window.history.back();
  else window.location.replace('#catalog');
});

function changeView() {
  const hash = window.location.hash;
  const term = hash.startsWith('#search?') ? new URLSearchParams(hash.slice(8)).get('q')?.trim() : '';
  const searching = Boolean(term && term.length <= 100 && !/[\u0000-\u001f]/.test(term));
  const downloading = hash === '#downloads';
  const nextView = searching ? 'search' : downloading ? 'downloads' : 'catalog';
  const previousView = visibleView;
  if (previousView === 'catalog' && nextView !== 'catalog') catalogScroll = window.scrollY;
  if (previousView === 'search' && nextView !== 'search' && activeSearch) activeSearch.scrollTop = window.scrollY;
  visibleView = nextView;
  browseHead.hidden = downloading;
  catalog.hidden = nextView !== 'catalog';
  searchView.hidden = !searching;
  byId('downloads').hidden = !downloading;
  byId('catalog-nav').setAttribute('aria-current', nextView === 'catalog' ? 'page' : 'false');
  byId('downloads-nav').setAttribute('aria-current', downloading ? 'page' : 'false');
  pageTitle.textContent = searching ? '搜索结果' : '选片';
  document.title = searching ? '搜索结果 · 直达影视' : downloading ? '下载任务 · 直达影视' : '直达影视';
  if (searching) {
    queryInput.value = term;
    if (activeSearch?.term !== term) startSearch(term);
    window.scrollTo(0, activeSearch.scrollTop);
    if (previousView) pageTitle.focus({ preventScroll: true });
  } else if (downloading) {
    const returnHash = window.history.state?.directPickReturn;
    const returnsToSearch = typeof returnHash === 'string' && returnHash.startsWith('#search?');
    backDownloads.href = returnsToSearch ? returnHash : '#catalog';
    backDownloads.querySelector('span').textContent = returnsToSearch ? '返回搜索结果' : '返回榜单';
    renderQueue();
    if (!queueLastRead || queueSyncing || performance.now() - queueLastRead > 2000) refreshQueue();
    else scheduleQueue(queueInterval());
    window.scrollTo(0, 0);
    if (previousView) byId('downloads-title').focus({ preventScroll: true });
  } else {
    queryInput.value = '';
    if (!catalogRequest) reloadCatalog();
    window.scrollTo(0, catalogScroll);
    if (previousView) pageTitle.focus({ preventScroll: true });
  }
  if (previousView === 'downloads' && !downloading) scheduleQueue(queueInterval());
  renderCatalogStatus();
}
window.addEventListener('hashchange', changeView);
if ('scrollRestoration' in window.history) window.history.scrollRestoration = 'manual';

quarkFilesRetry.addEventListener('click', loadQuarkFiles);
quarkFileOptions.addEventListener('change', updateDownloadAction);
quarkFilesToggle.addEventListener('click', () => {
  const inputs = [...quarkFileOptions.querySelectorAll('input')];
  const check = inputs.some((input) => !input.checked);
  for (const input of inputs) input.checked = check;
  updateDownloadAction();
});
const closeDestination = byId('close-dialog');
const destinationFolders = byId('destination-folders');
destinationBack.addEventListener('click', () => {
  if (!submittingDownload) destinationDialog.close('back');
});
closeDestination.addEventListener('click', () => {
  if (!submittingDownload) destinationDialog.close();
});
destinationForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  if (!selection || startDownload.disabled) return;
  const { id, mode } = selection;
  const values = new FormData(destinationForm);
  const kind = values.get('kind');
  const payload = { id, kind };
  if (mode === 'quark') payload.files = values.getAll('file');
  dialogMessage.hidden = true;
  submittingDownload = true;
  destinationBack.disabled = true;
  closeDestination.disabled = true;
  destinationFolders.disabled = true;
  quarkFiles.disabled = true;
  updateDownloadAction();
  try {
    const { job, jobs } = await post(Object.hasOwn(downloadModes, mode) ? '/api/extra-jobs' : '/api/jobs', payload);
    destinationDialog.close();
    const message = jobs?.length > 1 ? '已添加 ' + jobs.length + ' 项任务'
      : job?.status === 'completed' ? '影片已入库' : '任务已添加';
    announce(message + ' · 影视库/' + destinations[kind], true);
    refreshQueue(true);
  } catch (error) {
    dialogMessage.textContent = error.message;
    dialogMessage.hidden = false;
  } finally {
    submittingDownload = false;
    destinationBack.disabled = false;
    closeDestination.disabled = false;
    destinationFolders.disabled = false;
    quarkFiles.disabled = false;
    updateDownloadAction();
  }
});
destinationDialog.addEventListener('cancel', (event) => {
  if (submittingDownload) event.preventDefault();
});
destinationDialog.addEventListener('close', () => {
  if (destinationDialog.open) return;
  const goingBack = destinationDialog.returnValue === 'back';
  destinationDialog.returnValue = '';
  const entry = destinationEntry;
  destinationEntry = null;
  quarkFileRequest?.abort();
  selection = null;
  if (!entry) return;
  if (entry.sourceScroll === null) {
    entry.trigger?.focus({ preventScroll: true });
  } else if (goingBack) {
    sourceDialog.showModal();
    sourceDialog.scrollTop = entry.sourceScroll;
    entry.trigger?.focus({ preventScroll: true });
  } else {
    closeSourceFlow();
  }
});
document.addEventListener('visibilitychange', () => {
  if (document.hidden) clearTimeout(queueTimer);
  else if (visibleView === 'downloads') refreshQueue();
  else scheduleQueue(800);
});

changeView();
if (visibleView !== 'downloads') scheduleQueue(800);
