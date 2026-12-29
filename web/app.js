'use strict';
const $ = (id) => document.getElementById(id);
const storageKey = 'agentnote.phone';
const labels = { notice: '通知', pending: '待回复', answered: '已回复', expired: '已过期' };
let token = sessionStorage.getItem(storageKey) || localStorage.getItem(storageKey) || '';
let items = [],
  pendingOnly = false,
  vapid = null,
  focused = '',
  timer,
  sw,
  revision = 0;
const nodes = new Map();
function show(message) {
  $('message').textContent = message;
  $('message').hidden = false;
  clearTimeout(timer);
  timer = setTimeout(() => {
    $('message').hidden = true;
  }, 4300);
}
function element(tag, css, text) {
  const node = document.createElement(tag);
  node.className = css;
  node.textContent = text;
  return node;
}
async function api(path, data) {
  const headers = { Authorization: 'Bearer ' + token };
  if (data) headers['Content-Type'] = 'application/json';
  const response = await fetch('/api/' + path, {
    method: data ? 'POST' : 'GET',
    body: data ? JSON.stringify(data) : undefined,
    headers,
    cache: 'no-store',
    redirect: 'error',
    signal: AbortSignal.timeout(15000),
  });
  const result = await response.json().catch(() => null);
  if (response.ok && result === null) throw new Error('服务响应异常');
  if (response.ok) return result;
  const instructions = {
    401: '手机端令牌无效，请重新登录。',
    403: '服务拒绝了访问，请检查服务器与网络规则。',
    429: '请求过于频繁，请稍后重试。',
  };
  if (path === 'test-push' && response.status === 404)
    instructions[404] = '服务器找不到本机订阅。请先取消本机订阅，再重新订阅。';
  throw Object.assign(
    new Error(
      instructions[response.status] ||
        (typeof result?.detail === 'string' ? result.detail : '请求失败，请重试。'),
    ),
    { status: response.status },
  );
}
function stamp(seconds) {
  return new Date(seconds * 1000).toLocaleString('zh-CN', {
    month: 'numeric',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
}
function formFor(item) {
  const form = element('form', 'reply', '');
  const choices = element('div', 'buttons', '');
  const input = element('textarea', '', '');
  input.placeholder = item.options?.length ? '选择上方选项，或写下回复' : '写下你的回复';
  input.rows = 2;
  input.maxLength = 1000;
  input.setAttribute('aria-label', '回复内容');
  const send = element('button', 'solid send', '确认回复');
  send.disabled = true;
  function update() {
    send.disabled = !input.value.trim();
    for (const button of choices.children)
      button.setAttribute('aria-pressed', String(input.value === button.textContent));
  }
  for (const option of item.options || []) {
    const b = element('button', 'choice', option);
    b.type = 'button';
    b.setAttribute('aria-pressed', 'false');
    b.onclick = () => {
      input.value = option;
      update();
    };
    choices.append(b);
  }
  input.oninput = update;
  const actions = element('div', 'actions', '');
  actions.append(
    element('span', '', item.expires_at ? stamp(item.expires_at) + ' 前可回复' : '仅可回复一次'),
    send,
  );
  form.append(choices, input, actions);
  form.onsubmit = async (e) => {
    e.preventDefault();
    if (send.disabled || !input.value.trim()) return;
    const auth = token;
    send.disabled = input.disabled = true;
    for (const b of choices.children) b.disabled = true;
    try {
      await api('questions/' + encodeURIComponent(item.id) + '/reply', {
        answer: input.value.trim(),
      });
      if (token !== auth) return;
      send.textContent = '已提交';
      show('已提交回复');
    } catch (err) {
      if (token !== auth) return;
      show(err.status ? err.message : '未确认发送结果，请先刷新收件箱。');
      if (![409, 410].includes(err.status)) {
        input.disabled = false;
        for (const b of choices.children) b.disabled = false;
        update();
      }
    }
    await sync();
  };
  return form;
}
function card(item) {
  const root = element('article', 'sheet ' + item.status, '');
  root.dataset.id = item.id;
  const info = element('div', 'info', '');
  info.append(
    element('span', 'source', item.source),
    element('time', '', stamp(item.created_at)),
    element('span', 'pill', labels[item.status]),
  );
  const cat = types[item.category];
  if (cat)
    info.insertBefore(
      element('span', 'cat', cat[0] + (item.count > 1 ? ' ×' + item.count : '')),
      info.firstChild,
    );
  root.append(info, element('h2', '', item.title), element('p', 'body', item.body));
  if (item.status === 'pending') root.append(formFor(item));
  if (item.status === 'answered') {
    const answer = element('div', 'answer', item.answer);
    answer.prepend(element('b', '', '你的回复'));
    root.append(answer);
  }
  return root;
}
function render() {
  const count = items.filter((i) => i.status === 'pending').length;
  $('count').textContent = count;
  $('all').setAttribute('aria-pressed', String(!pendingOnly));
  $('pending').setAttribute('aria-pressed', String(pendingOnly));
  $('empty').hidden = !!(pendingOnly ? count : items.length);
  $('empty').querySelector('p').textContent = pendingOnly
    ? '所有问题都已处理'
    : '暂无消息，等待 Agent 发来第一条通知。';
  const alive = new Set(items.map((i) => i.id));
  for (const [id, n] of nodes)
    if (!alive.has(id)) {
      n.el.remove();
      nodes.delete(id);
    }
  const container = $('cards');
  items.forEach((item, index) => {
    let n = nodes.get(item.id);
    if (!n || n.status !== item.status || n.count !== item.count) {
      const el = card(item);
      if (n) n.el.replaceWith(el);
      n = { el, status: item.status, count: item.count };
      nodes.set(item.id, n);
    }
    const before = container.children[index];
    if (before !== n.el) container.insertBefore(n.el, before || null);
    n.el.hidden = pendingOnly && item.status !== 'pending';
    n.el.classList.toggle('focused', item.id === focused);
  });
  const id = location.hash.slice(1);
  if (id && focused !== id && nodes.has(id)) {
    focused = id;
    pendingOnly = false;
    render();
    if ($('panel').hidden) nodes.get(id).el.scrollIntoView({ block: 'start' });
  }
}
function clearLogin() {
  token = '';
  revision++;
  sessionStorage.removeItem(storageKey);
  localStorage.removeItem(storageKey);
  items = [];
  nodes.clear();
  $('cards').replaceChildren();
  $('login').reset();
  $('panel').hidden = $('inbox').hidden = true;
  base = draft = null;
  prefSeq++;
  loadingPrefs = false;
  $('quickState').hidden = true;
  $('intro').hidden = false;
  pendingOnly = false;
  focused = '';
}
async function sync() {
  if (!token) return;
  const key = ++revision;
  try {
    const result = await api('inbox');
    if (key !== revision) return;
    items = result.items;
    vapid = result.vapid_key;
    if (result.version) document.querySelector('footer').textContent = 'AgentNote · v' + result.version;
    $('intro').hidden = true;
    $('inbox').hidden = !$('panel').hidden;
    if (
      Number.isInteger(result.settings_revision) &&
      base &&
      base.revision < result.settings_revision
    ) {
      if (!$('panel').hidden && !saving && !loadingPrefs) {
        if (dirty()) prefError('其他设备已更新设置。重新加载将放弃本次修改。');
        else loadPreferences();
      } else if ($('panel').hidden) {
        base = null;
        $('quickState').hidden = true;
      }
    }
    $('offline').hidden = true;
    $('clock').textContent =
      new Date().toLocaleTimeString('zh-CN', {
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      }) + ' 更新';
    render();
    if (!base && $('panel').hidden && !loadingPrefs) loadPreferences(true);
    return true;
  } catch (err) {
    if (key !== revision) return;
    if (err.status === 401) {
      clearLogin();
      show(err.message);
    } else if (!$('intro').hidden) {
      token = '';
      show(err.status ? err.message : '连接失败，请确认服务地址与网络。');
    } else $('offline').hidden = false;
  }
}
$('login').onsubmit = async (e) => {
  e.preventDefault();
  token = $('token').value.trim();
  if (!token) return;
  $('loginSubmit').disabled = true;
  if (await sync()) {
    localStorage.removeItem(storageKey);
    sessionStorage.removeItem(storageKey);
    ($('remember').checked ? localStorage : sessionStorage).setItem(storageKey, token);
    $('token').value = '';
  }
  $('loginSubmit').disabled = false;
};
$('all').onclick = () => {
  pendingOnly = false;
  render();
};
$('pending').onclick = () => {
  pendingOnly = true;
  render();
};
$('refresh').onclick = async () => {
  if (await sync()) show('已更新');
};
window.addEventListener('hashchange', () => {
  focused = '';
  if (!token) return;
  if (!$('panel').hidden && !dirty() && !saving) closeSettings();
  render();
});
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) sync();
});
setInterval(() => {
  if (!document.hidden && !$('inbox').hidden) sync();
}, 18000);

let workerStatus = 'unsupported';
if (window.isSecureContext && 'serviceWorker' in navigator) {
  workerStatus = 'loading';
  navigator.serviceWorker
    .register('/sw.js')
    .then(() => navigator.serviceWorker.ready)
    .then((r) => {
      sw = r;
      workerStatus = 'ready';
    })
    .catch(() => {
      workerStatus = 'failed';
    })
    .finally(() => {
      if (!$('panel').hidden) pushState().catch(() => show('暂时无法获取本机订阅状态。'));
    });
  navigator.serviceWorker.addEventListener('message', (e) => {
    if (!e.data?.reload || !token) return;
    // A notification tap must never overwrite unsaved settings or a reply.
    if (!$('panel').hidden) {
      if (!canLeave()) return;
      closeSettings();
    }
    focused = '';
    if (typeof e.data.id === 'string')
      history.replaceState(null, '', '/' + (e.data.id ? '#' + encodeURIComponent(e.data.id) : ''));
    sync();
  });
}
async function subscription() {
  return sw?.pushManager?.getSubscription();
}
async function pushState() {
  let info = '此服务未启用 Web Push。打开收件箱可自动刷新。';
  const auth = token;
  $('enable').hidden = $('disable').hidden = $('testPush').hidden = true;
  if (vapid && sw?.pushManager && 'Notification' in window) {
    const active = await subscription();
    if (!token || token !== auth) return;
    $('enable').hidden = !!active;
    $('disable').hidden = $('testPush').hidden = !active;
    info = active
      ? '本机已订阅，锁屏仅显示简短提示。测试推送会忽略静音设置。'
      : '开启推送后，即使收件箱未打开也可收到提醒。';
    if (Notification.permission === 'denied') {
      $('enable').hidden = $('testPush').hidden = true;
      info = '请在系统或浏览器设置中允许通知，再打开此页面。';
    }
  } else if (vapid && workerStatus === 'loading') info = '正在准备系统推送…';
  else if (vapid && workerStatus === 'failed')
    info = '无法注册推送服务。请检查 HTTPS 证书和 /sw.js，再重新打开应用。';
  else if (vapid)
    info = '请使用支持推送的 HTTPS 浏览器。iPhone 需通过 Safari 添加到主屏幕后，从图标打开。';
  $('pushInfo').textContent = info;
}
async function unsubscribe() {
  const sub = await subscription();
  if (!sub) return;
  try {
    await api('unsubscribe', { endpoint: sub.endpoint });
  } finally {
    await sub.unsubscribe();
  }
}
function action(id, run) {
  $(id).onclick = async () => {
    if (id === 'logout' && !canLeave()) return;
    $('logout').disabled = true;
    for (const b of $('device').querySelectorAll('button')) b.disabled = true;
    try {
      await run();
    } catch (err) {
      show(err.status ? err.message : '操作失败，请检查推送权限或网络。');
    } finally {
      $('logout').disabled = false;
      for (const b of $('device').querySelectorAll('button')) b.disabled = false;
      if (token) await pushState().catch(() => {});
    }
  };
}
action('logout', async () => {
  try {
    if (vapid && !sw?.pushManager) show('已退出，请在系统设置确认推送已关闭。');
    else await unsubscribe();
  } catch {
    show('已退出，请在系统设置确认推送已关闭。');
  } finally {
    clearLogin();
  }
});
action('enable', async () => {
  if ((await Notification.requestPermission()) !== 'granted') {
    show('未获通知权限，仍可打开收件箱查看消息。');
    return;
  }
  const key = vapid.replace(/-/g, '+').replace(/_/g, '/');
  const bytes = Uint8Array.from(atob(key), (ch) => ch.charCodeAt(0));
  const sub = await sw.pushManager.subscribe({
    userVisibleOnly: true,
    applicationServerKey: bytes,
  });
  try {
    await api('subscribe', sub.toJSON());
  } catch (err) {
    await sub.unsubscribe();
    throw err;
  }
  show('推送已开启，请发送测试通知。');
});
action('disable', async () => {
  await unsubscribe();
  show('推送已关闭');
});
action('testPush', async () => {
  const sub = await subscription();
  if (!sub) {
    show('本机订阅已失效，请重新订阅。');
    return;
  }
  await api('test-push', { endpoint: sub.endpoint });
  show('测试请求已提交，请确认是否收到通知。');
});

// Phone-only preferences. Server time anchors pauses even if this phone travels.
const icons = {
  sliders:
    'M3 7h5m4 0h9M3 17h10m4 0h4M8 7a2 2 0 1 0 4 0 2 2 0 1 0-4 0m5 10a2 2 0 1 0 4 0 2 2 0 1 0-4 0',
  refresh: 'M21 4v6h-6M21 10a9 9 0 1 0-2 8',
  next: 'm9 6 6 6-6 6',
  prev: 'm15 6-6 6 6 6',
  inbox: 'M3 13 6 5h12l3 8v6H3z M3 13h5l1 2h6l1-2h5',
  bell: 'M4 17h16l-2-4V9A6 6 0 0 0 6 9v4z M10 20q2 2 4 0 M12 2v1',
  research: 'M9 3h6m-5 0v7L4 19q-1 2 2 2h12q3 0 2-2l-6-9V3M8 14q3-1 5 0t4 0',
  decision: 'M22 11a9 9 0 0 1-9 9H5l-3 2 1-7a9.5 9.5 0 1 1 19-4 M8 11l2.5 2.5L16 8',
  moon: 'M20.8 14A9 9 0 1 1 10 3a7.5 7.5 0 0 0 10.8 11Z',
  check: 'm5 12 5 5L20 7',
};
function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('aria-hidden', 'true');
  const path = document.createElementNS(svg.namespaceURI, 'path');
  path.setAttribute('d', icons[name]);
  svg.append(path);
  return svg;
}
for (const node of document.querySelectorAll('[data-icon]')) node.append(icon(node.dataset.icon));
const types = {
  stop: ['回合结束', 'Codex 完成一轮回复'],
  permission: ['权限申请', '仍需在 Codex 中审批'],
  ask: ['主动提问', '可在收件箱直接回复'],
  notify: ['普通通知', 'Agent 主动发送的消息'],
  progress: ['中间进度', '任务执行中的阶段更新'],
  error: ['异常与错误', '任务失败或遇到阻碍'],
};
const modes = { push: '推送', silent: '静默', off: '关闭' };
const names = Object.keys(types);
const defaults = [
  ['全部接收', '所有消息都提醒', 'bell', ['push', 'push', 'push', 'push', 'push', 'push']],
  ['科研模式', '审批、提问和异常', 'research', ['silent', 'push', 'push', 'silent', 'off', 'push']],
  [
    '仅需决策',
    '只提醒审批和提问',
    'decision',
    ['silent', 'push', 'push', 'silent', 'silent', 'silent'],
  ],
  ['免打扰', '全部静默入箱', 'moon', ['silent', 'silent', 'silent', 'silent', 'silent', 'silent']],
];
const $prefs = $('prefs');
let base = null,
  draft = null,
  offset = 0,
  prefSeq = 0,
  saving = false,
  loadingPrefs = false,
  oldY = 0;
const now = () => Math.floor(Date.now() / 1000 + offset);
const china = (t) => new Date((t + 8 * 3600) * 1000);
const minute = (t) => china(t).toISOString().slice(11, 16);
function until(t) {
  const d = china(t),
    day = Math.floor((t + 28800) / 86400) - Math.floor((now() + 28800) / 86400);
  return (
    (day === 0 ? '今天' : day === 1 ? '明天' : d.getUTCMonth() + 1 + '月' + d.getUTCDate() + '日') +
    ' ' +
    minute(t)
  );
}
function muted(p) {
  if (!p.enabled) return '全局推送已关闭';
  if (p.snooze_until > now()) return '暂停至' + until(p.snooze_until) + '（北京时间）';
  const a = p.quiet_start,
    b = p.quiet_end,
    m = minute(now());
  if (p.quiet_enabled && (a < b ? m >= a && m < b : a > b && (m >= a || m < b)))
    return '每日免打扰时段内';
  if (!names.some((k) => p.levels[k] === 'push')) return '当前分类均不推送';
  return '';
}
function modeName(p) {
  const match = defaults.find((row) => row[3].every((x, i) => p.levels[names[i]] === x));
  return match ? match[0] : '自定义';
}
function dirty() {
  return !!(draft && base && JSON.stringify(base) !== JSON.stringify(draft));
}
function prefError(text) {
  $('prefHint').textContent = text;
  $('prefError').hidden = !text;
}
function canLeave() {
  if (saving) {
    show('正在保存，请稍候。');
    return false;
  }
  return !dirty() || window.confirm('更改还未保存，确定放弃吗？');
}
function setDirty() {
  $('save').disabled = !dirty() || saving;
  $('save').textContent = saving ? '保存中' : dirty() ? '保存' : '已保存';
  $('panel').classList.toggle('changed', !!dirty());
}
function updateTimers() {
  $('quickState').hidden = !base;
  if (base) $('effective').textContent = muted(base) || modeName(base) + ' · 查看通知偏好';
  if (!draft || $('panel').hidden) return;
  const state = muted(draft);
  $('muted').textContent = state + '。静默期间保留新消息，已关闭的分类除外。';
  $('muted').hidden = !state;
  const t = draft.snooze_until;
  $('resume').hidden = t <= now();
  $('paused').textContent =
    t > now() ? '暂停至' + until(t) + '。到时恢复原设置。' : '暂停期间保留收件箱消息。';
  for (const btn of pauseButtons)
    btn.setAttribute('aria-pressed', String(t > now() && btn.dataset.pause === pendingPause));
}
let pendingPause = '';
const pauseButtons = [...document.querySelectorAll('[data-pause]')];
for (const btn of pauseButtons)
  btn.onclick = () => {
    pendingPause = btn.dataset.pause;
    const t = now();
    draft.snooze_until =
      pendingPause === 'morning'
        ? (Math.floor((t + 28800) / 86400) + 1) * 86400
        : t + Number(pendingPause) * 60;
    paint();
  };
$('resume').onclick = () => {
  pendingPause = '';
  draft.snooze_until = 0;
  paint();
};
const toggles = { master: 'enabled', quiet: 'quiet_enabled', dedup: 'dedup' };
for (const [id, field] of Object.entries(toggles))
  $(id).onclick = () => {
    draft[field] = !draft[field];
    paint();
  };
for (const id of ['start', 'end'])
  $(id).oninput = () => {
    draft['quiet_' + id] = $(id).value;
    updateTimers();
    setDirty();
  };
$('dedupInfo').textContent =
  '同一来源在 60 秒内的回合结束提醒会合并。普通通知、进度和异常仅合并相同内容。提问与审批请求不合并。';
for (const [label, description, glyph, levels] of defaults) {
  const b = element('button', 'preset', '');
  const words = element('span', 'words', '');
  words.append(element('strong', '', label), element('small', '', description));
  const tick = icon('check');
  tick.classList.add('tick');
  b.append(icon(glyph), words, tick);
  b.onclick = () => {
    names.forEach((k, i) => {
      draft.levels[k] = levels[i];
    });
    paint();
  };
  $('presets').append(b);
}
for (const key of names) {
  const [name, hint] = types[key];
  const row = element('section', 'category', ''),
    desc = element('div', 'desc', '');
  desc.append(element('h3', '', name), element('p', '', hint));
  const segment = element('div', 'segment', '');
  segment.setAttribute('role', 'group');
  segment.setAttribute('aria-label', name);
  for (const [mode, word] of Object.entries(modes)) {
    const button = element('button', '', word);
    button.dataset.key = key;
    button.dataset.mode = mode;
    button.setAttribute('aria-label', name + ' · ' + word);
    button.onclick = () => {
      draft.levels[key] = mode;
      paint();
    };
    segment.append(button);
  }
  row.append(desc, segment);
  $('categories').append(row);
}
function paint() {
  const name = modeName(draft);
  $('chosen').textContent = name;
  [...$('presets').children].forEach((b, i) =>
    b.setAttribute('aria-pressed', String(defaults[i][0] === name)),
  );
  for (const b of $('categories').querySelectorAll('button'))
    b.setAttribute('aria-pressed', String(draft.levels[b.dataset.key] === b.dataset.mode));
  for (const [id, k] of Object.entries(toggles))
    $(id).setAttribute('aria-checked', String(draft[k]));
  $('times').hidden = !draft.quiet_enabled;
  $('start').value = draft.quiet_start;
  $('end').value = draft.quiet_end;
  $('askWarning').hidden = draft.levels.ask !== 'off';
  setDirty();
  updateTimers();
}
function adopt(data) {
  if (
    !Number.isInteger(data.revision) ||
    !Number.isFinite(data.server_time) ||
    !names.every((k) => Object.hasOwn(modes, data.levels[k]))
  )
    throw new Error('响应格式异常');
  const { server_time, ...settings } = data;
  offset = server_time - Date.now() / 1000;
  base = settings;
  draft = structuredClone(base);
  pendingPause = '';
  prefError('');
  paint();
}
async function loadPreferences(background = false) {
  const seq = ++prefSeq;
  loadingPrefs = true;
  if (!background) {
    prefError('');
    $('loading').hidden = false;
    $prefs.hidden = true;
    draft = null;
    $('save').disabled = true;
    $('save').textContent = '保存';
  }
  try {
    const data = await api('preferences');
    if (!token || seq !== prefSeq) return;
    adopt(data);
    $prefs.hidden = false;
  } catch (err) {
    if (seq !== prefSeq || !token) return;
    if (err.status === 401) {
      clearLogin();
      show(err.message);
      return;
    }
    if (!background) prefError('暂时无法读取通知设置，请稍后重试。');
  } finally {
    if (seq === prefSeq) {
      $('loading').hidden = true;
      loadingPrefs = false;
    }
  }
}
$('retry').onclick = () => {
  if (canLeave()) loadPreferences();
};
$('settings').onclick = $('quickState').onclick = () => {
  oldY = window.scrollY;
  $('inbox').hidden = true;
  $('panel').hidden = false;
  window.scrollTo(0, 0);
  $('panelTitle').focus({ preventScroll: true });
  loadPreferences();
  pushState().catch(() => show('正在获取本机订阅状态，请稍后再试。'));
};
function closeSettings() {
  prefSeq++;
  loadingPrefs = false;
  draft = null;
  $('panel').hidden = true;
  $('inbox').hidden = false;
  $('settings').focus({ preventScroll: true });
  window.scrollTo(0, oldY);
  updateTimers();
}
$('back').onclick = () => {
  if (canLeave()) closeSettings();
};
$('save').onclick = async () => {
  if (!dirty() || saving) return;
  if (
    draft.quiet_enabled &&
    (!draft.quiet_start || !draft.quiet_end || draft.quiet_start === draft.quiet_end)
  ) {
    show('请选择两个不同的免打扰时间。');
    $('start').focus();
    return;
  }
  if (
    draft.levels.ask === 'off' &&
    base.levels.ask !== 'off' &&
    !confirm('关闭后，新问题不会存入收件箱，也无法回复。确定关闭？')
  )
    return;
  if (draft.snooze_until <= now()) draft.snooze_until = 0;
  if (!draft.quiet_start) draft.quiet_start = base.quiet_start;
  if (!draft.quiet_end) draft.quiet_end = base.quiet_end;
  const seq = ++prefSeq;
  saving = $prefs.disabled = true;
  setDirty();
  try {
    const data = await api('preferences', draft);
    if (seq !== prefSeq || !token) return;
    adopt(data);
    show('通知设置已保存，对新消息生效。');
  } catch (err) {
    if (seq !== prefSeq || !token) return;
    if (err.status === 401) {
      clearLogin();
      show(err.message);
      return;
    }
    const message =
      err.status === 409
        ? '其他设备已更新设置。请重新加载后再修改。'
        : err.status
          ? err.message
          : '未确认保存成功。请检查网络并重试。';
    prefError(message);
    show(message);
    if (err.status === 409) window.scrollTo(0, 0);
  } finally {
    saving = $prefs.disabled = false;
    setDirty();
  }
};
setInterval(updateTimers, 15000);
sync();
