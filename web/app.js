'use strict';
const $ = (id) => document.getElementById(id);
const storageKey = 'agentnote.phone';
const labels = { notice: '通知', pending: '待回复', answered: '已回复', expired: '已过期' };
let token = sessionStorage.getItem(storageKey) || localStorage.getItem(storageKey) || '';
let items = [],
  pendingOnly = false,
  archived = false,
  thread = null,
  mobileEnabled = false,
  autoExpand = false,
  exchangeBusy = false,
  vapid = null,
  focused = '',
  timer,
  sw,
  revision = 0;
const nodes = new Map();
const expanded = new Map();
const drafts = new Map();
const retryIds = new Map();
const sending = new Set();
const states = {
  queued: '等待发送端接收',
  received: '发送端已接收',
  running: 'Codex 处理中',
  completed: '已完成',
  failed: '处理失败',
  expired: '已过期',
};
const liveStates = new Set(['queued', 'received', 'running']);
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
function button(text, css, run) {
  const b = element('button', css, text);
  b.type = 'button';
  b.onclick = run;
  return b;
}
function copyControl(text, title = '复制') {
  return button(title, 'plain copy', async () => {
    try {
      await navigator.clipboard.writeText(text);
      show('已复制');
    } catch {
      show('无法自动复制，请长按文字选择并复制。');
    }
  });
}
// Render untrusted text as a small set of DOM elements, never as HTML or URLs.
// Keep the rest of very large replies readable as plain text once the DOM budget runs out.
function markdown(raw) {
  const out = element('div', 'markdown', '');
  const lines = raw.replace(/\r\n?/g, '\n').split('\n');
  const lists = [];
  let budget = 2500;
  function inline(node, text) {
    let pos = 0;
    for (const match of text.matchAll(/\x60([^\x60]+)\x60|\*\*([^*]+)\*\*/g)) {
      if (--budget < 0) break;
      node.append(text.slice(pos, match.index));
      if (match[1]) node.append(element('code', '', match[1]));
      else node.append(inline(element('strong', '', ''), match[2]));
      pos = match.index + match[0].length;
    }
    node.append(text.slice(pos));
    return node;
  }
  function cells(line) {
    // Escaped pipes and single-backtick code spans belong to the current cell.
    const text = line.trim();
    const values = [];
    let start = 0;
    for (const part of text.matchAll(/\\[\\|]|\x60[^\x60]*\x60|\|/g)) {
      if (part[0] !== '|') continue;
      if (part.index > 0) values.push(text.slice(start, part.index));
      if (values.length > 24) return [];
      start = part.index + 1;
    }
    if (start < text.length) values.push(text.slice(start));
    return values.map((value) => value.trim().replace(/\\\|/g, '|'));
  }
  function listItem(match) {
    const indent = match[1].length;
    const tag = match[2] ? 'ol' : 'ul';
    while (lists.length && lists.at(-1).indent > indent) lists.pop();
    if (lists.at(-1)?.indent === indent && lists.at(-1).tag !== tag) lists.pop();
    if (lists.at(-1)?.indent !== indent && lists.length < 4) {
      const list = element(tag, '', '');
      budget--;
      if (tag === 'ol') list.start = Number(match[2]);
      (lists.at(-1)?.list.lastElementChild || out).append(list);
      lists.push({ list, tag, indent });
    }
    lists.at(-1).list.append(inline(element('li', '', ''), match[3]));
  }
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (--budget < 0) {
      out.append(element('p', 'raw', lines.slice(i).join('\n')));
      break;
    }
    if (!line.trim()) continue;
    const divider = /^ {0,3}(?:(?:\* *){3,}|(?:- *){3,}|(?:_ *){3,})$/.test(line);
    const item = line.match(/^( *)(?:[-*+]|(\d{1,9})[.)])\s+(.+)$/);
    if (item && !divider) {
      listItem(item);
      continue;
    }
    lists.length = 0;
    if (divider) {
      out.append(element('hr', '', ''));
      continue;
    }
    const block = line.match(/^ {0,3}(\x60{3,}|~{3,})(.*)$/);
    if (block) {
      const start = ++i;
      while (i < lines.length) {
        const fence = lines[i].trim();
        if (fence.startsWith(block[1]) && /^(?:\x60+|~+)$/.test(fence)) break;
        i++;
      }
      const text = lines.slice(start, i).join('\n');
      const container = element('div', 'code-block', '');
      const bar = element('div', 'row', '');
      bar.append(element('span', '', block[2].trim() || '代码'));
      if (/[^\n]{24}/.test(text)) {
        const wrap = button('换行', 'plain code-wrap', () => {
          wrap.setAttribute('aria-pressed', String(container.classList.toggle('wrapped')));
        });
        wrap.setAttribute('aria-pressed', 'false');
        bar.append(wrap);
      }
      bar.append(copyControl(text, '复制代码'));
      const pre = element('pre', '', '');
      pre.append(element('code', '', text));
      container.append(bar, pre);
      out.append(container);
      budget -= 6;
      continue;
    }
    if (line.includes('|') && lines[i + 1]?.includes('|')) {
      const header = cells(line);
      const split = cells(lines[i + 1]);
      if (
        header.length > 1 &&
        header.length <= 24 &&
        header.length === split.length &&
        split.every((v) => /^:?-{1,}:?$/.test(v))
      ) {
        const wrap = element('div', 'table-wrap', '');
        const table = element('table', '', '');
        budget -= 4;
        const align = split.map((v) => {
          if (!v.endsWith(':')) return 'left';
          return v.startsWith(':') ? 'center' : 'right';
        });
        function addRow(group, values, tag) {
          const row = group.insertRow();
          budget -= values.length + 1;
          values.forEach((value, index) => {
            const cell = inline(element(tag, '', ''), value);
            if (tag === 'th') cell.scope = 'col';
            cell.dataset.align = align[index];
            row.append(cell);
          });
        }
        addRow(table.createTHead(), header, 'th');
        const body = table.createTBody();
        i++;
        while (budget > 0 && lines[i + 1]?.includes('|')) {
          const values = cells(lines[i + 1]);
          if (values.length !== header.length) break;
          i++;
          addRow(body, values, 'td');
        }
        wrap.append(table);
        out.append(wrap);
        continue;
      }
    }
    const heading = line.match(/^ {0,3}(#{1,6})\s+(.+)$/);
    if (heading) {
      const tag = 'h' + Math.min(6, 2 + heading[1].length);
      out.append(inline(element(tag, '', ''), heading[2]));
    } else {
      const quote = line.match(/^ {0,3}> ?(.*)$/);
      const tag = quote ? 'blockquote' : 'p';
      const previous = out.lastElementChild;
      const join = previous?.localName === tag && lines[i - 1]?.trim();
      const node = join ? previous : element(tag, '', '');
      if (join) node.append('\n');
      else out.append(node);
      inline(node, quote ? quote[1] : line);
    }
  }
  return out;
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
    401:
      data?.action === 'exchange'
        ? '邀请码或配对码无效、已使用或已过期。'
        : '手机端令牌无效，请重新登录。',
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
  input.value = drafts.get(item.id) || '';
  const send = element('button', 'solid send', '确认回复');
  send.disabled = true;
  function update() {
    if (input.value) drafts.set(item.id, input.value);
    else drafts.delete(item.id);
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
  update();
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
      drafts.delete(item.id);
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
function projectLabel(item) {
  return [item.source, item.project].filter(Boolean).join(' · ');
}
function sessionLabel(item) {
  return [projectLabel(item), item.session && '会话 ' + item.session.slice(-6)]
    .filter(Boolean)
    .join(' · ');
}
function permissionMode(item) {
  // Pre-v0.5 messages are read-only. Unknown modes must never enable sending.
  const mode = item.permission_mode;
  if (mode === undefined || mode === 'readonly') return 'readonly';
  return mode === 'inherit' && /^[0-9a-f]{24}$/.test(item.key_id) ? 'inherit' : null;
}
function permissionBadge(item) {
  const mode = permissionMode(item);
  const badge = element('span', 'permission-mode ' + (mode || 'unknown'), '');
  badge.append(
    icon(mode === 'inherit' ? 'desktop' : 'lock'),
    mode === 'inherit' ? '继承电脑权限' : mode === 'readonly' ? '只读' : '权限未知，暂停续聊',
  );
  return badge;
}
// Keep unsent text, retry IDs and expansion state with the exact original target.
function conversationKey(item, steering = false) {
  const target = [
    item.id,
    item.device,
    item.session,
    item.project,
    permissionMode(item),
    item.key_id,
  ];
  if (steering) target.push(item.followup?.id);
  return (steering ? 'steer:' : 'continue:') + JSON.stringify(target);
}

// Only a non-exportable signing key can outlive this page, and only for a remembered
// login. Serialize storage operations so logout clears even a pending write.
const projectKeys = new Map();
let keyOperations = Promise.resolve();
function keyTransaction(run) {
  keyOperations = keyOperations
    .then(
      () =>
        new Promise((resolve, reject) => {
          const opening = indexedDB.open('agentnote.project-keys', 1);
          opening.onupgradeneeded = () => opening.result.createObjectStore('keys');
          opening.onerror = opening.onblocked = reject;
          opening.onsuccess = () => {
            const db = opening.result;
            try {
              const tx = db.transaction('keys', 'readwrite');
              const request = run(tx.objectStore('keys'));
              tx.oncomplete = () => resolve(request.result);
              tx.onabort = tx.onerror = reject;
            } catch (err) {
              reject(err);
            } finally {
              db.close();
            }
          };
        }),
    )
    .catch(() => null); // Private browsing may allow in-memory use only.
  return keyOperations;
}
const utf8 = new TextEncoder();
function hex(buffer) {
  return Array.from(new Uint8Array(buffer), (b) => b.toString(16).padStart(2, '0')).join('');
}
async function fingerprint(bytes) {
  return hex(await crypto.subtle.digest('SHA-256', bytes));
}
function projectVerifier(item, form, update) {
  const auth = token;
  const cacheKey = JSON.stringify([auth, item.device, item.project, item.key_id]);
  const box = element('div', 'project-verify', '');
  box.hidden = true;
  const label = element('label', '', '验证此项目');
  const code = element('input', '', '');
  code.type = 'password';
  code.id = 'project-code-' + item.id;
  code.autocomplete = 'off';
  code.autocapitalize = 'off';
  code.spellcheck = false;
  code.placeholder = '粘贴 anp_ 开头的项目验证码';
  label.htmlFor = code.id;
  const hint = element('p', 'note', '请填写电脑上授权此项目时生成的验证码。仅在本机验证。');
  hint.id = 'code-hint-' + item.id;
  code.setAttribute('aria-describedby', hint.id);
  box.append(label, code, hint);
  form.append(box);
  const current = () => token === auth && form.isConnected;
  let loaded = false,
    persistentId;
  code.oninput = () => {
    code.removeAttribute('aria-invalid');
    update();
  };
  async function open() {
    if (!crypto.subtle) {
      box.hidden = false;
      code.disabled = true;
      hint.textContent = '需要支持安全验证的浏览器，请用 HTTPS 重新打开。';
      return;
    }
    if (!projectKeys.has(cacheKey) && localStorage.getItem(storageKey) === auth) {
      persistentId = await fingerprint(utf8.encode(cacheKey));
      if (!current()) return;
      const cached = await keyTransaction((store) => store.get(persistentId));
      if (!current()) return;
      if (cached instanceof CryptoKey && !cached.extractable && cached.algorithm.name === 'HMAC')
        projectKeys.set(cacheKey, cached);
    }
    box.hidden = projectKeys.has(cacheKey);
    loaded = true;
    update();
  }
  async function sign(request) {
    let key = projectKeys.get(cacheKey);
    if (!key) {
      const value = code.value.trim();
      const bytes = utf8.encode(value);
      if (
        !/^anp_[A-Za-z0-9_-]{24}$/.test(value) ||
        (await fingerprint(bytes)).slice(0, 24) !== item.key_id
      ) {
        code.setAttribute('aria-invalid', 'true');
        code.focus();
        show('验证码与此项目不匹配，未发送。请在电脑上核对。');
        return false;
      }
      key = await crypto.subtle.importKey('raw', bytes, { name: 'HMAC', hash: 'SHA-256' }, false, [
        'sign',
      ]);
      if (!current()) return false;
      code.value = '';
      box.hidden = true;
      projectKeys.set(cacheKey, key);
      if (persistentId) keyTransaction((store) => store.put(key, persistentId));
    }
    const payload = JSON.stringify([
      'agentnote.inherit.v1',
      request.action,
      request.id,
      item.id,
      item.session,
      request.running_id || '',
      request.text,
    ]);
    request.proof = hex(await crypto.subtle.sign('HMAC', key, utf8.encode(payload)));
    return current();
  }
  return {
    open,
    close: () => {
      code.value = '';
    },
    ready: () => loaded && (projectKeys.has(cacheKey) || !!code.value.trim()),
    sign,
  };
}
async function mark(item, changes, btn) {
  const auth = token;
  if (btn) btn.disabled = true;
  try {
    await api('preferences', { action: 'mark', id: item.id, ...changes });
    if (token !== auth) return;
    if ('archived' in changes) {
      show(changes.archived ? '已移至归档' : '已移回收件箱');
      await sync();
    } else {
      const current = items.find((x) => x.id === item.id);
      if (current) {
        current.read = changes.read;
        updateRead(nodes.get(item.id)?.el, current);
      }
    }
  } catch (err) {
    if (token === auth) show(err.status ? err.message : '未确认更改，请刷新后重试。');
  } finally {
    if (btn) btn.disabled = false;
  }
}
function updateRead(root, item) {
  const toggle = root?.querySelector('.mark-read');
  if (!toggle) return;
  root.classList.toggle('unread', !item.read);
  toggle.textContent = item.read ? '标为未读' : '标为已读';
  toggle.onclick = () => mark(item, { read: !item.read }, toggle);
}
const inView = new IntersectionObserver((entries) => {
  for (const entry of entries) {
    if (entry.isIntersecting) {
      inView.unobserve(entry.target);
      entry.target.dispatchEvent(new Event('loadfull'));
    }
  }
});
function fullControl(root, item, summary, tools) {
  const key = conversationKey(item);
  const full = element('section', 'full', '');
  full.id = 'full-' + item.id;
  full.hidden = true;
  const title = element('span', '', '展开全文');
  const toggle = button('', 'expand', () => setExpanded(full.hidden, true));
  toggle.append(title, icon('down'));
  toggle.setAttribute('aria-controls', full.id);
  toggle.setAttribute('aria-expanded', 'false');
  tools.append(toggle);
  root.append(full);
  let busy = false,
    loaded = false;
  async function loadFull() {
    if (busy || loaded || !root.isConnected || full.hidden) return;
    busy = true;
    full.replaceChildren(element('p', 'note', '正在读取全文…'));
    const auth = token;
    try {
      const data = await api('inbox?id=' + encodeURIComponent(item.id));
      if (token !== auth || !root.isConnected) return;
      if (conversationKey(data) !== key || !data.full_text) throw new Error('无法读取');
      full.replaceChildren(markdown(data.full_text));
      if (data.full_text.length > 1600) {
        const collapse = button('收起全文', 'plain', () => setExpanded(false, true));
        const top = element('div', 'row', '');
        top.append(collapse, copyControl(data.full_text, '复制正文'));
        full.prepend(top);
      }
      if (data.truncated)
        full.append(element('p', 'warn', '回复较长，仅同步了部分内容，请在原会话查看其余内容。'));
      full.append(copyControl(data.full_text, '复制正文'));
      loaded = true;
      summary.hidden = !full.hidden;
    } catch (err) {
      if (token !== auth || !root.isConnected) return;
      full.replaceChildren(
        element('p', 'warn', err.status ? err.message : '暂时无法获取全文。'),
        button('重试', 'plain', loadFull),
      );
    } finally {
      busy = false;
    }
  }
  function setExpanded(open, user) {
    title.textContent = open ? '收起全文' : item.truncated ? '查看已同步内容' : '展开全文';
    toggle.setAttribute('aria-expanded', String(open));
    full.hidden = !open;
    summary.hidden = open && loaded;
    inView.unobserve(root);
    if (user) expanded.set(key, open);
    if (!open) {
      if (user && root.getBoundingClientRect().bottom < 100) {
        root.scrollIntoView({ block: 'start' });
      }
      return;
    }
    if (user) {
      if (!item.read) mark(item, { read: true });
      loadFull();
    } else if (!loaded) inView.observe(root);
  }
  root.addEventListener('loadfull', loadFull);
  setExpanded(expanded.get(key) ?? autoExpand, false);
}
function conversationInput(item, tools, root, steering) {
  const label = steering ? '补充说明' : '回复';
  const key = conversationKey(item, steering);
  const inherit = permissionMode(item) === 'inherit';
  const form = element('form', 'reply continue', '');
  const docked = !tools;
  form.hidden = !docked && !drafts.has(key);
  form.id = 'continue-' + item.id;
  const input = element('textarea', '', '');
  input.rows = 2;
  input.maxLength = 4000;
  input.required = true;
  input.id = 'draft-' + item.id;
  input.placeholder = steering ? '补充本轮要求…' : '继续这个会话…';
  input.value = drafts.get(key) || '';
  const info = element(
    'label',
    '',
    (steering ? '补充到这一轮' : '回复原会话') + ' · ' + sessionLabel(item),
  );
  info.htmlFor = input.id;
  const toggle = button('', 'solid respond', () => {
    form.hidden = !form.hidden;
    toggle.setAttribute('aria-expanded', String(!form.hidden));
    title.textContent = form.hidden ? label : '收起输入框';
    if (form.hidden) verifier?.close();
    else {
      input.focus();
      verifier?.open();
    }
  });
  toggle.setAttribute('aria-expanded', String(!form.hidden));
  toggle.setAttribute('aria-controls', form.id);
  const title = element('span', '', form.hidden ? label : '收起输入框');
  toggle.append(icon('reply'), title);
  tools?.append(toggle);
  const row = element('div', 'actions', '');
  const caution = element('span', '', steering ? '补充到当前轮次' : '发起新一轮');
  if (!inherit && !steering) caution.textContent = '将发起新一轮，可能触发工具调用。';
  const sendLabel = inherit ? (steering ? '按电脑权限补充' : '按电脑权限发送') : '发送';
  const send = element('button', 'solid', sendLabel);
  row.append(caution, send);
  form.append(info, input);
  const verifier = inherit ? projectVerifier(item, form, update) : null;
  if (inherit) {
    const note = element(
      'p',
      'permission-note',
      'Codex 可在电脑原会话允许的范围内改文件、执行命令或联网。审批沿用原会话设置。',
    );
    note.id = 'permission-' + item.id;
    input.setAttribute('aria-describedby', note.id);
    send.setAttribute('aria-describedby', note.id);
    form.append(note);
  }
  if (docked) {
    input.rows = 1;
    input.addEventListener('input', () => {
      input.style.height = 'auto';
      input.style.height = Math.min(input.scrollHeight + 2, 132) + 'px';
    });
    caution.textContent = steering ? '补充本轮' : inherit ? '沿用原会话审批' : '只读追问';
    if (inherit) {
      const note = form.querySelector('.permission-note');
      note.textContent = '可按电脑权限写入或联网，审批沿用原会话设置。';
    }
  }
  form.append(row);
  root.append(form);
  function update() {
    input.disabled = sending.has(key);
    send.disabled = input.disabled || !input.value.trim() || (inherit && !verifier.ready());
    if (!input.disabled && input.value) send.textContent = sendLabel;
  }
  input.oninput = () => {
    if (input.value) drafts.set(key, input.value);
    else drafts.delete(key);
    update();
  };
  update();
  if (!form.hidden) queueMicrotask(() => verifier?.open());
  form.onsubmit = async (e) => {
    e.preventDefault();
    const text = input.value.trim();
    if (!form.isConnected || !text || send.disabled || sending.has(key)) return;
    if (/anp_[A-Za-z0-9_-]{24}/.test(text)) {
      show('回复中包含项目验证码，未发送。请只在「验证此项目」中填写。');
      input.focus();
      return;
    }
    const auth = token;
    const previous = retryIds.get(key);
    const request =
      previous?.text === text
        ? previous
        : {
            action: steering ? 'steer' : 'continue',
            id: crypto.randomUUID(),
            text,
            ...(inherit ? { permission_mode: 'inherit' } : {}),
            ...(steering ? { running_id: item.followup.id } : {}),
          };
    sending.add(key);
    update();
    try {
      if (inherit && !(await verifier.sign(request))) return;
      if (!form.isConnected || auth !== token) return;
      retryIds.set(key, request);
      await api('questions/' + encodeURIComponent(item.id) + '/reply', request);
      if (auth !== token) return;
      drafts.delete(key);
      retryIds.delete(key);
      send.textContent = '已提交';
      input.value = '';
      form.hidden = !docked || !steering;
      if (docked && steering) input.style.height = 'auto';
      title.textContent = label;
      toggle.setAttribute('aria-expanded', 'false');
      if (!steering) toggle.disabled = true;
      show('已提交，等待发送端接收。');
    } catch (err) {
      if (auth !== token) return;
      const hint = err.status
        ? err.message
        : '未确认发送结果。请先刷新，重试相同内容会沿用原编号。';
      caution.textContent = hint;
      show(hint);
    } finally {
      sending.delete(key);
      update();
    }
    await sync();
  };
}
function receipt(entry, steering) {
  const container = element('div', 'answer response', '');
  container.append(
    element('b', '', steering ? '你的补充' : '你的追问'),
    document.createTextNode(entry.text),
  );
  const status = element('div', 'receipt ' + entry.status, states[entry.status] || entry.status);
  status.setAttribute('role', 'status');
  if (entry.error) status.append(document.createTextNode(' · ' + entry.error));
  container.append(status);
  return container;
}
function openMessage(id) {
  focused = '';
  history.replaceState(null, '', '/#' + encodeURIComponent(id));
  if (nodes.has(id)) render();
  else switchFolder(false);
}
function reconcileDrafts(item) {
  const step = item.followup;
  for (const entry of [step, ...(step?.steers || [])]) {
    if (!entry) continue;
    const key = conversationKey(item, entry !== step);
    const pending = retryIds.get(key);
    if (pending?.id === entry.id) {
      if (drafts.get(key)?.trim() === entry.text) drafts.delete(key);
      retryIds.delete(key);
    }
  }
}
function staleDraft(item, root) {
  const step = item.followup;
  // A new desktop turn or disabled project can arrive while this phone is typing.
  // Keep the local draft accessible; never retarget it to a different turn.
  const staleKey = [conversationKey(item), conversationKey(item, true)].find(
    (key) =>
      drafts.has(key) &&
      !sending.has(key) &&
      (key.startsWith('steer:') ? !step?.steerable : !item.can_reply),
  );
  if (staleKey) {
    const note = element('div', 'answer', drafts.get(staleKey));
    note.prepend(element('b', '', '本轮已无法提交，请核对后再发送'));
    const controls = element('div', 'row', '');
    controls.append(
      copyControl(drafts.get(staleKey), '复制草稿'),
      button('清除', 'plain', () => {
        drafts.delete(staleKey);
        note.remove();
      }),
    );
    note.append(controls);
    root.append(note);
  }
}
function threadCard(root, item, summary) {
  const tools = element('div', 'thread-actions', '');
  const step = item.followup;
  reconcileDrafts(item);
  if (item.has_full) fullControl(root, item, summary, tools);
  if (step) {
    root.append(receipt(step, false));
    for (const s of step.steers || []) root.append(receipt(s, true));
    if (step.result_id)
      root.append(button('查看下一轮回复', 'plain next-turn', () => openMessage(step.result_id)));
  }
  root.append(tools);
  if (permissionMode(item)) {
    if (step?.status === 'running' && step.steerable) conversationInput(item, tools, root, true);
    else if (!step && item.can_reply) conversationInput(item, tools, root, false);
  }
  staleDraft(item, root);
  if (!tools.children.length) tools.remove();
  const buttons = element('div', 'card-tools', '');
  if (item.session && !thread) {
    const historyButton = button('', 'plain history', () => openThread(item));
    historyButton.append(icon('history'), document.createTextNode('会话历史'));
    buttons.append(historyButton);
  }
  buttons.append(button('', 'plain mark-read'));
  if (item.status !== 'pending' && !liveStates.has(step?.status)) {
    const archive = button(item.archived ? '移回收件箱' : '归档', 'plain archive', () => {
      mark(item, { archived: !item.archived }, archive);
    });
    buttons.append(archive);
  }
  root.append(buttons);
  updateRead(root, item);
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
  root.append(info);
  if (item.project || item.session) {
    const project = element('div', 'project-name', '');
    const text = [item.project, item.session && '会话 ' + item.session.slice(-6)];
    project.append(element('span', '', text.filter(Boolean).join(' · ')));
    if (item.session && item.category === 'stop') project.append(permissionBadge(item));
    root.append(project);
  }
  const summary = element('p', 'body', item.body);
  root.append(element('h2', '', item.title), summary);
  if (item.status === 'pending') root.append(formFor(item));
  if (item.status === 'answered') {
    const answer = element('div', 'answer', item.answer);
    answer.prepend(element('b', '', '你的回复'));
    if (mobileEnabled)
      answer.append(
        element(
          'div',
          'receipt',
          item.received_at ? '发送端已接收 · ' + stamp(item.received_at) : '已提交，等待发送端读取',
        ),
      );
    root.append(answer);
  }
  if (mobileEnabled) threadCard(root, item, summary);
  return root;
}
function filterProjects() {
  const data = [...new Set(items.map((i) => i.project).filter(Boolean))];
  const select = $('project');
  $('projectBar').hidden = !!thread || !data.length;
  if (thread) return;
  const before = select.value;
  if (JSON.stringify(data) !== select.dataset.items || !select.options.length) {
    select.dataset.items = JSON.stringify(data);
    select.replaceChildren(new Option('全部项目', ''));
    $('projects').replaceChildren();
    for (const key of data) {
      select.add(new Option(key, key));
      $('projects').append(new Option(key, key));
    }
  }
  select.value = data.includes(before) ? before : '';
}
// The authenticated device and opaque session identify a conversation. Owner
// installations may share one legacy credential, so group those by source.
let catalog = null,
  directory = true,
  deviceKey = null,
  projectKey = null;
let directorySignature = '',
  composerSignature = '';
const deviceAliases = new Map();
function deviceId(row) {
  return JSON.stringify([row.device, row.device === 'owner' ? row.source : '']);
}
function deviceTitle(row) {
  return deviceAliases.get(deviceId(row)) || row.device_name || row.source || '原发送端';
}
function snippet(value) {
  return (value || '')
    .replace(/^```[^\n]*\n?/, '')
    .replace(/^[#>\s*-]+/, '')
    .replace(/\*\*|`/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}
function topic(row) {
  return row.custom_title || snippet(row.title) || '会话 ' + row.session.slice(-6);
}
function groupBy(rows, id) {
  const grouped = new Map();
  for (const row of rows) {
    const key = id(row);
    if (!grouped.has(key)) grouped.set(key, []);
    grouped.get(key).push(row);
  }
  return grouped;
}
function listEntry(kind, name, detail, onClick) {
  const btn = button('', 'dir-entry ' + kind + '-row', onClick);
  const glyph = element('span', 'dir-icon', '');
  glyph.append(icon(kind === 'device' ? 'desktop' : 'project'));
  const content = element('span', 'dir-content', '');
  content.append(element('b', '', name), element('span', 'dir-summary', detail));
  btn.append(glyph, content, icon('next'));
  return btn;
}
function shortTime(seconds) {
  const date = new Date(seconds * 1000);
  return date.toDateString() === new Date().toDateString()
    ? date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
    : date.getMonth() + 1 + '/' + date.getDate();
}
const taskLabels = {
  queued: '排队中',
  received: '已接收',
  running: '运行中',
  approval: '等待审批',
  completed: '已完成',
  failed: '失败',
  expired: '已过期',
  unknown: '状态未知',
};
function taskState(row) {
  const state = row?.task || row?.state;
  return Object.hasOwn(taskLabels, state) ? state : 'unknown';
}
function taskBadge(row) {
  const state = taskState(row);
  const badge = element('span', 'task-status', taskLabels[state]);
  badge.dataset.state = state;
  badge.title = 'Codex 当前回合状态';
  badge.setAttribute('aria-label', '回合状态 · ' + taskLabels[state]);
  return badge;
}
function withActions(node, row, project = false) {
  if (!Object.hasOwn(row, 'pinned')) return node;
  const pinned = project ? row.project_pinned : row.pinned;
  const container = element('div', 'dir-item' + (pinned ? ' pinned' : ''), '');
  const more = button('', 'more plain', () => manage(row, project));
  const label = project ? '管理项目 ' + (row.project || '未分项目') : '管理对话 ' + topic(row);
  more.setAttribute('aria-label', label);
  more.setAttribute('aria-haspopup', 'dialog');
  more.append(icon('more'));
  if (pinned) {
    const marker = element('span', 'pin-mark', '');
    marker.setAttribute('aria-label', '已置顶');
    marker.append(icon('pin'));
    node.querySelector(project ? '.dir-content b' : '.session-title b').prepend(marker);
  }
  container.append(node, more);
  return container;
}
function projectEntry(group, home = false) {
  const row = group[0];
  const unread = group.reduce((n, r) => n + r.unread, 0);
  const detail = [
    home && deviceTitle(row),
    group.length + ' 个对话',
    unread && unread + ' 条未读',
  ].filter(Boolean);
  const control = listEntry('project', row.project || '未分项目', detail.join(' · '), () =>
    navigate(deviceId(row), row.project),
  );
  control.lastElementChild.remove();
  return withActions(control, row, true);
}
const manager = $('manageDialog');
let managing = null;
function manage(row, project) {
  if (!row?.id || manager.open) return;
  managing = { row, project };
  const pinned = project ? row.project_pinned : row.pinned;
  const path = [deviceTitle(row), row.project || '未分项目'];
  $('manageHeading').textContent = project ? '项目管理' : '对话管理';
  $('manageScope').textContent = [...path, !project && '会话 ' + row.session.slice(-6)]
    .filter(Boolean)
    .join(' / ');
  $('pinToggle').replaceChildren(
    icon('pin'),
    document.createTextNode(pinned ? '取消置顶' : project ? '置顶项目' : '置顶对话'),
  );
  $('pinToggle').setAttribute('aria-pressed', String(!!pinned));
  $('renameForm').hidden = project;
  $('renameTitle').value = project ? '' : topic(row);
  $('resetTitle').hidden = !row.custom_title;
  $('promptOptions').hidden = !project;
  if (project) {
    const local = row.prompt_allowed === true;
    const on = local && row.prompt_sync === true;
    $('promptToggle').setAttribute('aria-checked', String(on));
    $('promptToggle').disabled = !local;
    $('promptSetup').hidden = local;
    $('promptInfo').textContent = !local
      ? '电脑尚未授权此项目。'
      : on
        ? '已开启。电脑上的输入会和对应的 Codex 回答一起出现在聊天中。'
        : '已暂停。开启后只同步新回合，不补传之前的输入。';
  }
  $('manageActions').disabled = false;
  $('organizeError').hidden = true;
  manager.showModal();
}
function dismissManager() {
  managing = null;
  manager.close();
  $('renameTitle').value = '';
  $('manageScope').textContent = '';
}
function organizeError(text) {
  $('organizeError').hidden = false;
  $('organizeError').textContent = text;
}
async function organize(change, feedback) {
  if (!managing || $('manageActions').disabled) return;
  const target = managing,
    auth = token;
  $('organizeError').hidden = true;
  $('manageActions').disabled = true;
  try {
    const response = await api('preferences', { action: 'organize', id: target.row.id, ...change });
    if (response.ok !== true) throw new Error();
    if (auth !== token) return;
    if (target === managing) dismissManager();
    const fresh = await sync();
    if (auth === token) show(fresh ? feedback : '已保存，请刷新查看。');
  } catch (err) {
    if (auth !== token) return;
    if (err.status === 401) {
      clearLogin();
      show(err.message);
      return;
    }
    if (managing !== target) return;
    organizeError(
      err.status === 404
        ? '这条记录已失效，请返回后刷新。'
        : err.status
          ? err.message
          : '未确认保存结果，请检查网络后重试。',
    );
  } finally {
    if (managing === target) $('manageActions').disabled = false;
  }
}
$('pinToggle').onclick = () => {
  if (!managing) return;
  const field = managing.project ? 'project_pinned' : 'pinned';
  const pinned = !managing.row[field];
  organize({ [field]: pinned }, pinned ? '已置顶到首页' : '已取消置顶');
};
$('renameForm').onsubmit = (event) => {
  event.preventDefault();
  const title = $('renameTitle').value.trim();
  if (!title || [...title].length > 48) {
    organizeError('请输入 1 到 48 个字符的对话名称。');
    $('renameTitle').focus();
    return;
  }
  organize({ title }, '已保存对话名称');
};
$('resetTitle').onclick = () => organize({ title: '' }, '已恢复默认名称');
$('promptToggle').onclick = () => {
  if (!managing?.project || !managing.row.prompt_allowed) return;
  const prompt_sync = !managing.row.prompt_sync;
  organize({ prompt_sync }, prompt_sync ? '已恢复同步新输入' : '已暂停电脑端输入同步');
};
$('closeManage').onclick = dismissManager;
manager.oncancel = (event) => {
  event.preventDefault();
  dismissManager();
};
manager.onclick = (event) => {
  if (event.target !== manager) return;
  const rect = manager.getBoundingClientRect();
  if (
    event.clientY < rect.top ||
    event.clientY > rect.bottom ||
    event.clientX < rect.left ||
    event.clientX > rect.right
  )
    dismissManager();
};
$('threadMore').onclick = () => manage(thread?.info, false);

function sessionEntry(row, showPath) {
  const node = button('', 'dir-entry session-row', () => openThread(row, true));
  const head = element('span', 'session-title', '');
  head.append(element('b', '', topic(row)), element('time', '', shortTime(row.created_at)));
  const preview = snippet(row.body);
  node.append(head);
  if (preview && !topic(row).startsWith(preview.slice(0, 18)))
    node.append(element('span', 'dir-summary', preview));
  const bottom = element('span', 'session-foot', '');
  if (showPath)
    bottom.append(
      element('span', 'session-location', deviceTitle(row) + ' / ' + (row.project || '未分项目')),
    );
  else
    bottom.append(
      element(
        'span',
        'session-location',
        '会话 ' + row.session.slice(-6) + ' · ' + row.count + ' 轮',
      ),
    );
  bottom.append(taskBadge(row));
  if (row.unread) {
    const badge = element('span', 'dir-count', String(row.unread));
    badge.setAttribute('aria-label', row.unread + ' 条未读');
    bottom.append(badge);
  }
  node.append(bottom);
  return withActions(node, row);
}
function drawDirectory() {
  const query = $('search').value.trim().toLocaleLowerCase();
  const signature = JSON.stringify([catalog, deviceKey, projectKey, query]);
  if (signature === directorySignature) return;
  directorySignature = signature;
  const devices = groupBy(catalog, deviceId);
  deviceAliases.clear();
  const names = groupBy([...devices.values()], (group) => deviceTitle(group[0]));
  for (const [name, matches] of names) {
    if (matches.length > 1)
      for (const [row] of matches)
        deviceAliases.set(deviceId(row), name + ' · ' + row.device.slice(-5));
  }
  const deviceRows = devices.get(deviceKey) || [];
  const device = deviceRows.length ? deviceTitle(deviceRows[0]) : '设备';
  const home = deviceKey === null,
    projects = projectKey === null;
  for (const id of ['deviceRows', 'projectRows', 'sessionRows', 'pinnedRows', 'recentRows'])
    $(id).replaceChildren();
  $('dirPath').hidden = home;
  $('dirParent').textContent = projects ? '全部设备' : device;
  $('dirTitle').textContent = query
    ? '搜索结果'
    : home
      ? '设备'
      : projects
        ? device
        : projectKey || '未分项目';
  $('recent').hidden = !!query || !home || !catalog.length;
  $('pinned').hidden = true;
  $('dirEmpty').hidden = true;
  let rows = home ? catalog : deviceRows;
  if (!projects) rows = rows.filter((row) => row.project === projectKey);
  if (query)
    rows = rows.filter((row) =>
      [topic(row), row.body, deviceTitle(row), row.project, row.session.slice(-6)].some((value) =>
        value?.toLocaleLowerCase().includes(query),
      ),
    );
  if (!rows.length) {
    $('dirEmpty').hidden = false;
    $('dirEmpty').textContent = query
      ? '没有匹配的对话。'
      : '这里还没有对话。在电脑上启用项目同步后，新回复会出现在这里。普通通知和提问可在收件箱查看。';
  } else if (query || !projects) {
    for (const row of [...rows].sort((a, b) => Number(!!b.pinned) - Number(!!a.pinned)))
      $('sessionRows').append(sessionEntry(row, !!query));
  } else if (home) {
    for (const [id, group] of devices) {
      const name = deviceTitle(group[0]);
      const detail =
        new Set(group.map((r) => r.project)).size + ' 个项目 · ' + group.length + ' 个对话';
      $('deviceRows').append(listEntry('device', name, detail, () => navigate(id, null)));
    }
    const groups = groupBy(rows, (r) => JSON.stringify([deviceId(r), r.project]));
    for (const group of groups.values())
      if (group[0].project_pinned) $('pinnedRows').append(projectEntry(group, true));
    for (const row of rows.filter((r) => r.pinned)) $('pinnedRows').append(sessionEntry(row, true));
    $('pinned').hidden = !$('pinnedRows').childElementCount;
    if (!$('pinned').hidden) $('dirTitle').textContent = '已置顶';
    for (const row of rows.filter((r) => !r.pinned).slice(0, 6))
      $('recentRows').append(sessionEntry(row, true));
    $('recent').hidden = !$('recentRows').childElementCount;
  } else {
    const projects = [...groupBy(rows, (r) => r.project).values()];
    projects.sort((a, b) => Number(!!b[0].project_pinned) - Number(!!a[0].project_pinned));
    for (const group of projects) $('projectRows').append(projectEntry(group));
  }
}
function hideSearch() {
  $('search').value = '';
  $('searchBar').hidden = true;
  $('searchToggle').setAttribute('aria-expanded', 'false');
}
function navigate(device, project) {
  deviceKey = device;
  projectKey = project;
  hideSearch();
  drawDirectory();
  window.scrollTo(0, 0);
}
$('dirBack').onclick = () => navigate(projectKey === null ? null : deviceKey, null);
$('searchToggle').onclick = () => {
  if (!$('searchBar').hidden) return $('searchClose').click();
  $('searchBar').hidden = false;
  $('searchToggle').setAttribute('aria-expanded', 'true');
  $('search').focus();
};
$('searchClose').onclick = () => {
  hideSearch();
  drawDirectory();
};
$('search').oninput = drawDirectory;
$('openDirectory').onclick = () => {
  if (directory) return navigate(null, null);
  forgetFocus();
  directory = true;
  archived = pendingOnly = false;
  window.scrollTo(0, 0);
  changeScope();
};
$('openInbox').onclick = () => {
  directory = false;
  openFolder(false);
  window.scrollTo(0, 0);
};
function layout() {
  const chat = !!thread?.chat;
  const browsing = !thread && catalog !== null && directory;
  const list = !thread && !browsing;
  $('inbox').classList.toggle('browsing', browsing);
  $('inbox').classList.toggle('chatting', chat);
  $('appTop').hidden = chat;
  const quick = $('quickState');
  if (browsing && quick.parentNode !== $('appTop')) {
    quick.setAttribute('aria-label', '通知偏好');
    $('settings').before(quick);
  } else if (!browsing && quick.parentNode === $('appTop')) {
    quick.removeAttribute('aria-label');
    $('inboxHeading').after(quick);
  }
  $('inboxHeading').hidden = chat || browsing;
  $('areas').hidden = !!thread || !catalog;
  $('openDirectory').setAttribute('aria-pressed', String(browsing));
  $('openInbox').setAttribute('aria-pressed', String(!browsing));
  $('directory').hidden = !browsing;
  $('cards').hidden = browsing;
  $('threadBar').hidden = !thread;
  $('tabs').hidden = !list;
  if (!list) $('projectBar').hidden = true;
  $('composer').hidden = !chat;
  $('older').hidden = !chat || !thread.hasMore;
  if (!chat) $('jumpLatest').hidden = true;
  $('threadMeta').hidden = !chat;
  $('threadMore').hidden = !chat || !thread.info?.id || !Object.hasOwn(thread.info, 'pinned');
  $('chatRefresh').hidden = !chat;

  document.title = 'AgentNote · ' + (thread ? '对话' : browsing ? '对话目录' : '收件箱');
}

// The history contains synced final answers and follow-ups from AgentNote.
// Never infer a missing desktop prompt from model output.
function chatTurn(item) {
  const block = element('article', 'turn', '');
  block.dataset.id = item.id;
  const time = stamp(item.created_at);
  if (item.category === 'stop') {
    if (item.desktop_prompt) {
      const prompt = element('div', 'user-message desktop-prompt', '');
      const label = element('b', '', '电脑端输入');
      label.prepend(icon('desktop'));
      prompt.append(label, element('div', '', item.desktop_prompt));
      if (item.prompt_truncated)
        prompt.append(element('small', '', '已截断，完整输入请在电脑查看。'));
      block.append(prompt);
    }
    const header = element('div', 'author', '');
    const mark = element('img', '', '');
    mark.alt = '';
    mark.src = '/icon.svg';
    header.append(mark, element('b', '', 'Codex'), element('time', '', time));
    if (item.archived) header.append(element('span', '', '已归档'));
    const content = item.full_text || item.body;
    const text = element('div', 'agent-text', '');
    text.append(markdown(content));
    if (item.truncated) text.append(element('p', 'warn', '内容已截断，完整回答请在原会话中查看。'));
    block.append(header, text);
    const copy = copyControl(content, '复制回答');
    copy.prepend(icon('copy'));
    block.append(copy);
  } else {
    const notice = element('aside', 'chat-notice', '');
    notice.append(icon('bell'), element('span', '', item.title + ' · ' + time));
    if (item.body !== item.title) notice.append(element('p', '', item.body));
    block.append(notice);
    if (item.status === 'pending') block.append(formFor(item));
    if (item.answer) block.append(element('div', 'user-message', item.answer));
  }
  reconcileDrafts(item);
  const step = item.followup;
  for (const entry of [step, ...(step?.steers || [])]) {
    if (!entry) continue;
    const user = element('div', 'user-message', '');
    if (entry !== step) user.append(element('b', '', '补充说明'));
    user.append(element('div', '', entry.text));
    const line = element('div', 'user-status ' + entry.status, stamp(entry.created_at));
    if (entry.status === 'completed') line.append(icon('check'));
    else line.append(document.createTextNode(' · ' + (states[entry.status] || '未知状态')));
    if (entry.error) line.append(document.createTextNode(' · ' + entry.error));
    block.append(user, line);
  }
  staleDraft(item, block);
  return block;
}
const seenInChat = new IntersectionObserver(
  (entries) => {
    for (const entry of entries) {
      if (!thread?.chat || !entry.isIntersecting || !entry.target.isConnected) continue;
      const item = items.find((i) => i.id === entry.target.dataset.id);
      seenInChat.unobserve(entry.target);
      if (item && !item.read) mark(item, { read: true });
    }
  },
  { rootMargin: '-70px 0px -100px 0px' },
);
function chatComposer(latest) {
  const root = $('composer');
  const step = latest?.followup;
  const steering = step?.status === 'running' && step.steerable;
  const task = taskState(thread.info);
  const busy = task === 'approval' || liveStates.has(task);
  const allowed =
    latest && permissionMode(latest) && (steering || (!busy && !step && latest.can_reply));
  const next = JSON.stringify([
    task,
    latest && conversationKey(latest, steering),
    step?.status,
    !!allowed,
  ]);
  if (composerSignature === next) return;
  composerSignature = next;
  root.replaceChildren();
  $('threadPermission').replaceChildren();
  if (latest) $('threadPermission').append(permissionBadge(latest));
  if (allowed) {
    conversationInput(latest, null, root, steering);
  } else {
    const message =
      task === 'approval'
        ? '等待电脑端审批，请在原会话中确认。'
        : busy && !step
          ? 'Codex 正在处理本轮输入。'
          : liveStates.has(step?.status)
            ? states[step.status]
            : step?.status === 'completed'
              ? '等待同步新回答'
              : step
                ? '本轮未完成，请在原会话核对。'
                : '当前仅可查看，需从最新可回复的会话继续。';
    root.append(element('p', 'chat-state', message));
  }
}
function jumpToEnd() {
  window.scrollTo(0, document.documentElement.scrollHeight);
}
function chatScroll() {
  if (!thread?.chat) return;
  const distance = document.documentElement.scrollHeight - window.innerHeight - window.scrollY;
  $('jumpLatest').hidden = distance < 240;
}
new ResizeObserver(() => {
  const height = $('composer').offsetHeight;
  if (height) $('jumpLatest').style.setProperty('--compose-height', height + 10 + 'px');
}).observe($('composer'));
window.addEventListener('scroll', chatScroll, { passive: true });
$('jumpLatest').onclick = jumpToEnd;
function drawChat(prepend = false) {
  const container = $('cards');
  const current = thread;
  if (current.info) {
    $('threadName').textContent = topic(current.info);
    $('threadInfo').textContent = [deviceTitle(current.info), current.project]
      .filter(Boolean)
      .join(' / ');
  }
  const task = taskState(current.info);
  if ($('threadTask').firstChild?.dataset.state !== task)
    $('threadTask').replaceChildren(taskBadge(current.info));
  const nearEnd = document.documentElement.scrollHeight - window.innerHeight - window.scrollY < 145;
  const latest = items.find((i) => i.category === 'stop');
  const moved = items[0]?.id !== current.newest || current.lastMessage !== items[0]?.followup?.id;
  current.newest = items[0]?.id;
  current.lastMessage = items[0]?.followup?.id;
  const visible = new Set(items.map((i) => i.id));
  for (const [id, n] of nodes)
    if (!visible.has(id)) {
      unmount(n);
      nodes.delete(id);
    }
  [...items].reverse().forEach((item, i) => {
    let n = nodes.get(item.id);
    const signature = JSON.stringify([
      item.followup,
      item.desktop_prompt,
      item.prompt_truncated,
      item.can_reply,
      item.archived,
      item.status,
      item.answer,
      item.permission_mode,
      item.has_full,
      item.truncated,
      item.key_id,
    ]);
    if (!n || n.signature !== signature) {
      const el = chatTurn(item);
      if (n) {
        seenInChat.unobserve(n.el);
        n.el.replaceWith(el);
      }
      n = { el, signature };
      nodes.set(item.id, n);
      if (!item.read) seenInChat.observe(el);
    }
    if (container.children[i] !== n.el) container.insertBefore(n.el, container.children[i] || null);
  });
  $('empty').hidden = !!items.length;
  $('empty').querySelector('p').textContent = '该对话的记录已清理或已过期。';
  $('older').hidden = !current.hasMore;
  chatComposer(latest);
  if (prepend) return;
  // Do not move a reader who is scrolling through previous turns. Long new
  // answers start at their own heading, never at the last line of a code block.
  const first = !current.opened;
  current.opened = true;
  requestAnimationFrame(() => {
    if (thread !== current || !$('panel').hidden) return;
    if (first || (nearEnd && moved)) {
      const last = container.lastElementChild;
      const height = window.innerHeight - $('threadBar').offsetHeight - $('composer').offsetHeight;
      if (last && last.offsetHeight > height && !items[0].followup)
        last.scrollIntoView({ block: 'start' });
      else jumpToEnd();
    }
    chatScroll();
  });
}
function chatQuery(current, before) {
  return (
    '?' +
    new URLSearchParams({
      chat: 1,
      session: current.session,
      device: current.device,
      project: current.project,
      ...(current.device === 'owner' && current.origin ? { source: current.origin } : {}),
      ...(before ? { before } : {}),
    })
  );
}
$('older').onclick = async () => {
  if (!thread?.chat || !items.length) return;
  const scope = thread;
  const cursor = items.at(-1).id;
  const older = $('older');
  older.disabled = true;
  try {
    const result = await api('inbox' + chatQuery(scope, cursor));
    if (thread !== scope || items.at(-1)?.id !== cursor) return;
    const anchor = nodes.get(cursor).el;
    const y = anchor.getBoundingClientRect().top;
    thread.hasMore = result.has_more;
    items.push(...result.items);
    drawChat(true);
    window.scrollBy(0, anchor.getBoundingClientRect().top - y);
  } catch (err) {
    if (thread !== scope) return;
    if (err.status === 401) clearLogin();
    show(err.status ? err.message : '加载失败，请重试。');
  } finally {
    older.disabled = false;
  }
};

function unmount(n) {
  seenInChat.unobserve(n.el);
  inView.unobserve(n.el);
  n.el.remove();
}
function render() {
  layout();
  if (thread?.chat) return drawChat();
  if (!thread && catalog && directory) {
    $('empty').hidden = true;
    return drawDirectory();
  }
  filterProjects();
  $('tabs').hidden = !!thread;
  $('threadBar').hidden = !thread;
  $('count').hidden = archived;
  const project = thread ? '' : $('project').value;
  const matches = (item) => !project || project === item.project;
  const filtered = items.filter(matches);
  const count = filtered.filter((i) => i.status === 'pending').length;
  $('count').textContent = count;
  $('all').setAttribute('aria-pressed', String(!pendingOnly && !archived));
  $('pending').setAttribute('aria-pressed', String(pendingOnly));
  $('archived').setAttribute('aria-pressed', String(archived));
  $('empty').hidden = !!(pendingOnly ? count : filtered.length);
  $('empty').querySelector('p').textContent = pendingOnly
    ? '所有问题都已处理'
    : archived
      ? '还没有归档消息。'
      : thread
        ? '暂时没有这段会话的记录。'
        : '暂无消息，等待 Agent 发来第一条通知。';
  const alive = new Set(items.map((i) => i.id));
  for (const [id, n] of nodes)
    if (!alive.has(id)) {
      unmount(n);
      nodes.delete(id);
    }
  const container = $('cards');
  items.forEach((item, index) => {
    let n = nodes.get(item.id);
    const signature = JSON.stringify([
      item.status,
      item.count,
      item.archived,
      item.received_at,
      item.followup,
      item.can_reply,
      item.has_full,
      item.truncated,
      item.category,
      item.device,
      item.session,
      permissionMode(item),
      item.key_id,
      item.project,
      item.source,
      item.body,
      autoExpand,
      mobileEnabled,
    ]);
    if (!n || n.signature !== signature) {
      const editing =
        n && n.el.contains(document.activeElement) && document.activeElement.tagName === 'TEXTAREA'
          ? document.activeElement
          : null;
      const el = card(item);
      if (n) {
        inView.unobserve(n.el);
        n.el.replaceWith(el);
      }
      n = { el, signature };
      nodes.set(item.id, n);
      if (editing && $('panel').hidden) {
        const next = el.querySelector('textarea');
        if (next && !next.disabled && !next.closest('[hidden]')) {
          next.focus({ preventScroll: true });
          next.setSelectionRange(editing.selectionStart, editing.selectionEnd);
        }
      }
    }
    if (mobileEnabled) updateRead(n.el, item);
    const before = container.children[index];
    if (before !== n.el) container.insertBefore(n.el, before || null);
    n.el.hidden = !matches(item) || (pendingOnly && item.status !== 'pending');
    n.el.classList.toggle('focused', item.id === focused);
  });
  const id = location.hash.slice(1);
  if (id && focused !== id && nodes.has(id)) {
    focused = id;
    pendingOnly = false;
    $('project').value = '';
    render();
    if ($('panel').hidden) nodes.get(id).el.scrollIntoView({ block: 'start' });
  }
}
function clearLogin() {
  dismissManager();
  closeExtras();
  projectKeys.clear();
  keyTransaction((store) => store.clear());
  token = '';
  revision++;
  sessionStorage.removeItem(storageKey);
  localStorage.removeItem(storageKey);
  items = [];
  nodes.clear();
  expanded.clear();
  drafts.clear();
  retryIds.clear();
  sending.clear();
  inView.disconnect();
  seenInChat.disconnect();
  hideSearch();
  deviceKey = projectKey = catalog = null;
  deviceAliases.clear();
  directory = true;
  composerSignature = directorySignature = '';
  for (const id of [
    'composer',
    'deviceRows',
    'projectRows',
    'sessionRows',
    'recentRows',
    'threadPermission',
    'threadTask',
    'pinnedRows',
  ])
    $(id).replaceChildren();
  $('dirTitle').textContent = $('dirParent').textContent = '';
  $('cards').replaceChildren();
  $('project').replaceChildren();
  delete $('project').dataset.items;
  $('projects').replaceChildren();
  $('threadNumber').textContent = $('threadName').textContent = $('threadInfo').textContent = '';
  $('issuedKey').replaceChildren();
  $('issued').hidden = true;
  $('login').hidden = false;
  $('login').reset();
  $('panel').hidden = $('inbox').hidden = true;
  base = draft = null;
  prefSeq++;
  loadingPrefs = false;
  $('quickState').hidden = true;
  $('intro').hidden = false;
  pendingOnly = false;
  mobileEnabled = autoExpand = archived = false;
  thread = null;
  focused = '';
  history.replaceState(null, '', '/');
}
async function sync() {
  if (!token || exchangeBusy || !$('issued').hidden) return;
  const key = ++revision;
  try {
    const query = thread?.chat
      ? chatQuery(thread)
      : thread
        ? '?' + new URLSearchParams({ session: thread.session, device: thread.device })
        : archived
          ? '?archived=1'
          : '?catalog=1';
    const result = await api('inbox' + query);
    if (key !== revision) return;
    if (thread?.chat) {
      if (Object.hasOwn(result, 'conversation')) thread.info = result.conversation;
      const previous = items.findIndex((i) => i.id === result.items.at(-1)?.id);
      // Keep older pages only if the freshly fetched page overlaps our cache.
      if (result.has_more && previous >= 0 && previous < items.length - 1) {
        const older = items.slice(previous + 1).filter((i) => i.created_at > (result.cutoff || 0));
        result.items.push(...older);
        if (!older.length) thread.hasMore = result.has_more;
      } else thread.hasMore = result.has_more;
    } else if (!thread && !archived) {
      catalog = Array.isArray(result.catalog) ? result.catalog : null;
      if (location.hash) directory = false;
      const count = result.items.filter((i) => i.status === 'pending').length;
      $('inboxCount').textContent = count;
      $('inboxCount').hidden = !count;
    }
    items = result.items;
    mobileEnabled = !!result.mobile || /^0\.([4-9]|\d{2,})\./.test(result.version || '');
    autoExpand = !!result.mobile?.expanded;
    for (const id of ['account', 'mobile', 'archived', 'notifyTitle'])
      $(id).hidden = !mobileEnabled;
    vapid = result.vapid_key;
    document.querySelector('footer').textContent =
      'AgentNote' + (result.version ? ' · v' + result.version : '');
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
function displaySecret(parent, value, copyLabel) {
  const raw = element('pre', 'secret', value);
  const reveal = button('显示', 'plain', () => {
    raw.hidden = !raw.hidden;
    reveal.textContent = raw.hidden ? '显示' : '隐藏';
    reveal.setAttribute('aria-expanded', String(!raw.hidden));
  });
  raw.hidden = true;
  reveal.setAttribute('aria-expanded', 'false');
  const row = element('div', 'secret-row', '');
  row.append(reveal, copyControl(value, copyLabel));
  parent.append(row, raw);
}
async function login() {
  $('loginSubmit').disabled = true;
  if (await sync()) {
    localStorage.removeItem(storageKey);
    sessionStorage.removeItem(storageKey);
    ($('remember').checked ? localStorage : sessionStorage).setItem(storageKey, token);
    $('token').value = '';
  }
  $('loginSubmit').disabled = false;
}
$('login').onsubmit = async (e) => {
  e.preventDefault();
  const input = $('token').value.trim();
  if (!input || exchangeBusy) return;
  token = input;
  if (!/^an_(invite|pair)_/.test(input)) return login();
  exchangeBusy = $('loginSubmit').disabled = true;
  try {
    const result = await api('preferences', { action: 'exchange' });
    if (!/^an_phone_[\w-]{43}$/.test(result.token)) throw new Error('无效令牌');
    token = result.token;
    $('token').value = '';
    $('login').hidden = true;
    $('issued').hidden = false;
    displaySecret($('issuedKey'), token, '复制令牌');
  } catch (err) {
    token = '';
    show(err.status ? err.message : '无法确认兑换结果，请联系邀请人核对。');
  } finally {
    exchangeBusy = $('loginSubmit').disabled = false;
  }
};
$('continueLogin').onclick = () => {
  $('issued').hidden = true;
  $('issuedKey').replaceChildren();
  $('login').hidden = false;
  login();
};
function changeScope() {
  composerSignature = '';
  $('composer').replaceChildren();
  $('threadPermission').replaceChildren();
  $('threadTask').replaceChildren();
  layout();
  for (const n of nodes.values()) unmount(n);
  nodes.clear();
  items = [];
  $('empty').hidden = true;
  $('projectBar').hidden = true;
  $('clock').textContent = '同步中…';
  $('project').value = '';
  return sync();
}
function forgetFocus() {
  focused = '';
  history.replaceState(null, '', '/');
}
function switchFolder(next, waiting = false) {
  directory = false;
  const reload = !!thread || archived !== next;
  thread = null;
  pendingOnly = waiting;
  archived = next;
  if (reload) return changeScope();
  if (!items.length) sync();
  render();
}
function openThread(item, fromDirectory = false) {
  const info = catalog?.find(
    (r) =>
      deviceId(r) === deviceId(item) && r.session === item.session && r.project === item.project,
  );
  forgetFocus();
  thread = {
    session: item.session,
    device: item.device,
    project: item.project || '',
    archived,
    waiting: pendingOnly,
    source: item.id,
    origin: item.source,
    info,
    fromDirectory,
    scrollY: window.scrollY,
    filter: $('project').value,
    chat: catalog !== null,
  };
  $('threadTitle').setAttribute('aria-expanded', 'false');
  $('threadNumber').textContent = ' · ' + item.session.slice(-6);
  $('threadName').textContent = info ? topic(info) : item.project || '会话历史';
  $('threadInfo').textContent = [deviceTitle(info || item), item.project]
    .filter(Boolean)
    .join(' / ');
  archived = pendingOnly = false;
  window.scrollTo(0, 0);
  changeScope();
}
$('threadTitle').onclick = () => {
  const title = $('threadTitle');
  title.setAttribute('aria-expanded', String(title.getAttribute('aria-expanded') !== 'true'));
};
$('exitThread').onclick = async () => {
  if (!thread) return;
  const old = thread;
  thread = null;
  archived = old.archived;
  pendingOnly = old.waiting;
  directory = old.fromDirectory;
  if (!directory) history.replaceState(null, '', '/#' + encodeURIComponent(old.source));
  await changeScope();
  if (thread || !token) return;
  if (directory) window.scrollTo(0, old.scrollY);
  else if (old.filter) {
    $('project').value = old.filter;
    render();
  }
};
function openFolder(next, waiting = false) {
  forgetFocus();
  switchFolder(next, waiting);
}
$('all').onclick = () => openFolder(false);
$('pending').onclick = () => openFolder(false, true);
$('archived').onclick = () => openFolder(true);
$('project').onchange = () => {
  forgetFocus();
  render();
};
$('chatRefresh').onclick = $('refresh').onclick = async () => {
  if (await sync()) show('已更新');
};
window.addEventListener('hashchange', () => {
  focused = '';
  if (!token) return;
  if (!$('panel').hidden && !dirty() && !saving && !mobileDirty() && !accountBusy && !mobileBusy)
    closeSettings();
  if (thread || archived || directory) switchFolder(false);
  else render();
});
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) sync();
});
let ticks = 0;
setInterval(() => {
  const active =
    items.some((i) => liveStates.has(i.followup?.status)) ||
    (thread
      ? liveStates.has(taskState(thread.info))
      : catalog?.some((row) => liveStates.has(taskState(row))));
  if (!document.hidden && !$('inbox').hidden && (active || ++ticks >= 4)) {
    ticks = 0;
    sync();
  }
}, 4500);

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
    directory = false;
    if (thread || archived) switchFolder(false);
    else sync();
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
      ? '本机已订阅。测试推送会忽略静音设置。'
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
  more: 'M5 12h.01M12 12h.01M19 12h.01',
  close: 'M6 6l12 12M6 18 18 6',
  pin: 'M14 3l7 7-2.5.5-4.2 4.2-.8 4.8-9-9 4.8-.8 4.2-4.2zM9 15l-6 6',
  search: 'M19 11a8 8 0 1 1-16 0 8 8 0 0 1 16 0m-2 6 5 5',
  copy: 'M9 9h12v12H9zM5 15H3V3h12v2',
  desktop: 'M2 4h20v13H2zM12 17v4m-5 0h10',
  lock: 'M5 10h14v11H5zM8 10V7a4 4 0 1 1 8 0v3m-4 4v3',
  devices: 'M3 16V4h13v3M3 16h6M1 19h8m3-9h9v11h-9zM16 18h1',
  project: 'M3 5h7l2 2h9v13H3zM3 10h18',
  chat: 'M20 15a4 4 0 0 1-4 4h-6l-6 3V7a4 4 0 0 1 4-4h8a4 4 0 0 1 4 4zM8 9h8M8 13h5',
  reply: 'M10 5 3 12l7 7M4 12h10q7 0 7 7',
  down: 'm6 9 6 6 6-6',
  archive: 'M3 4h18v5H3zM5 9v11h14V9M10 13h4',
  history: 'M4 11a8 8 0 1 1 2 7M2 7v5h5m5-5v6l3 2',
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
// Phone-only device controls. Never put a code in a URL or persist it as a token.
let accountSeq = 0,
  mobileSeq = 0,
  accountBusy = false,
  mobileBusy = false,
  mobileDraft = null,
  mobileBase = null;
function clearCode() {
  $('codeResult').hidden = true;
  $('codeResult').replaceChildren();
}
function closeExtras() {
  accountSeq++;
  mobileSeq++;
  mobileBase = mobileDraft = null;
  $('mobile').open = $('account').open = false;
  $('accountData').replaceChildren();
  $('rules').replaceChildren();
  $('mobilePrefs').hidden = true;
  clearCode();
}
function deviceRow(title, description) {
  const row = element('div', 'device-row', '');
  const text = element('div', '', '');
  text.append(element('h3', '', title), element('p', 'note', description));
  row.append(text);
  return row;
}
function accountForm(invite) {
  const form = element('form', 'account-form', '');
  form.append(element('h3', '', invite ? '邀请新用户' : '配对我的设备'));
  const name = element('input', '', '');
  name.type = 'text';
  name.required = true;
  name.maxLength = 40;
  name.autocomplete = 'off';
  name.placeholder = invite ? '新用户名称' : '设备名称';
  name.setAttribute('aria-label', name.placeholder);
  const role = element('select', '', '');
  if (!invite) {
    role.add(new Option('发送端（Codex）', 'agent'));
    role.add(new Option('另一部手机', 'phone'));
    role.setAttribute('aria-label', '新设备类型');
    form.append(role);
  }
  const row = element('div', 'row', '');
  row.append(name, element('button', 'solid', invite ? '生成邀请码' : '生成配对码'));
  form.append(
    row,
    element(
      'p',
      'note',
      invite ? '新用户有独立的收件箱与设置。' : '绑定到当前账户，共用收件箱。配对码只供本人使用。',
    ),
  );
  form.onsubmit = (e) => {
    e.preventDefault();
    if (!name.value.trim()) return name.focus();
    changeAccount(
      invite
        ? { action: 'invite', name: name.value.trim() }
        : { action: 'pair', name: name.value.trim(), role: role.value },
    );
  };
  return form;
}
function renderAccount(data) {
  const parent = $('accountData');
  parent.replaceChildren(
    element('div', 'account-name', data.name + (data.admin ? ' · 管理员' : '')),
  );
  for (const device of data.devices) {
    const here = data.current_device === device.id;
    const row = deviceRow(
      device.name,
      (device.role === 'phone' ? '手机' : '发送端') + (here ? ' · 当前设备' : ''),
    );
    if (data.can_manage && !device.id.startsWith('owner-')) {
      const rename = button('改名', 'plain', () => {
        const name = prompt('设备名称（最多 40 字）', device.name)?.trim();
        if (name && name !== device.name) changeAccount({ action: 'rename', id: device.id, name });
      });
      row.append(rename);
      if (device.revocable && !here) {
        row.append(
          button('解绑', 'plain danger', () => {
            if (confirm('解绑「' + device.name + '」后，该设备令牌将立即失效。确认解绑？'))
              changeAccount({ action: 'revoke', id: device.id });
          }),
        );
      }
    }
    parent.append(row);
  }
  if (data.can_manage) parent.append(accountForm(false));
  else parent.append(element('p', 'note', '请在主手机上配对或管理设备。'));
  if (data.admin) {
    parent.append(accountForm(true));
    for (const u of data.users || []) {
      const row = deviceRow(u.name, (u.enabled ? '已启用' : '已停用') + ' · ' + u.id.slice(-6));
      const action = u.enabled ? '停用' : '启用';
      row.append(
        button(action, u.enabled ? 'plain danger' : 'plain', () => {
          if (confirm('确定' + action + '用户「' + u.name + '」的所有设备？'))
            changeAccount({ action: 'user', id: u.id, enabled: !u.enabled });
        }),
      );
      parent.append(row);
    }
  }
}
async function loadAccount() {
  const seq = ++accountSeq;
  const parent = $('accountData');
  parent.replaceChildren(element('p', 'note', '正在读取设备…'));
  try {
    const data = await api('preferences?account=1');
    if (seq === accountSeq && token) renderAccount(data);
  } catch (err) {
    if (seq !== accountSeq || !token) return;
    if (err.status === 401) return clearLogin();
    parent.replaceChildren(
      element('p', 'warn', err.status ? err.message : '无法读取设备。'),
      button('重试', 'plain', loadAccount),
    );
  }
}
async function changeAccount(payload) {
  if (accountBusy) return;
  accountBusy = true;
  clearCode();
  const seq = accountSeq;
  $('accountData').inert = true;
  try {
    const result = await api('preferences', payload);
    if (seq !== accountSeq || !token) return;
    if (result.code) {
      const box = $('codeResult');
      box.hidden = false;
      const kind = payload.action === 'invite' ? '邀请码' : '配对码';
      box.append(
        element('h3', '', payload.name + ' · ' + kind),
        element(
          'p',
          'note',
          '仅可使用一次，' +
            stamp(result.expires_at) +
            ' 前有效。' +
            (payload.role === 'agent' ? '请在对应的发送端配对。' : '请在目标手机的登录框粘贴。'),
        ),
      );
      displaySecret(box, result.code, '复制' + kind);
      box.append(button('已保存，关闭', 'plain', clearCode));
      box.scrollIntoView({ block: 'nearest' });
    } else {
      show('已更新');
      await loadAccount();
    }
  } catch (err) {
    if (seq !== accountSeq || !token) return;
    if (err.status === 401) return clearLogin();
    show(err.status ? err.message : '操作结果未知，请重新打开设备列表核对。');
  } finally {
    accountBusy = false;
    $('accountData').inert = false;
  }
}
$('account').ontoggle = () => {
  if ($('account').open && token) loadAccount();
  else if (!accountBusy) {
    accountSeq++;
    clearCode();
    $('accountData').replaceChildren();
  }
};

function mobileDirty() {
  return !!mobileBase && JSON.stringify(mobileDraft) !== JSON.stringify(mobileBase);
}
function paintMobile() {
  $('saveMobile').disabled = mobileBusy || !mobileDirty();
  $('saveMobile').textContent = mobileBusy
    ? '保存中…'
    : mobileDirty()
      ? '保存会话设置'
      : '会话设置已保存';
  $('previewHint').hidden = mobileDraft.preview === 'generic';
  setDirty();
}
function checkbox(title, rule, field) {
  const label = element('label', 'check', '');
  const input = element('input', '', '');
  input.type = 'checkbox';
  input.checked = rule[field];
  input.onchange = () => {
    rule[field] = input.checked;
    paintMobile();
  };
  label.append(input, title);
  return label;
}
function ruleCard(rule) {
  const box = element('div', 'rule', '');
  const row = element('div', 'row', '');
  const project = element('input', '', '');
  project.setAttribute('list', 'projects');
  project.type = 'text';
  project.maxLength = 60;
  project.placeholder = '输入项目名称';
  project.setAttribute('aria-label', '项目名称');
  project.value = rule.project;
  project.oninput = () => {
    rule.project = project.value.trim();
    paintMobile();
  };
  row.append(
    project,
    button('移除', 'plain danger', () => {
      mobileDraft.rules = mobileDraft.rules.filter((v) => v !== rule);
      box.remove();
      paintMobile();
    }),
  );
  box.append(row, checkbox('同步本轮全文', rule, 'sync'), checkbox('允许手机续聊', rule, 'reply'));
  for (const category of names) {
    const label = element('label', 'field', types[category][0]);
    const select = element('select', '', '');
    select.add(new Option('沿用全局', ''));
    for (const [value, text] of Object.entries(modes)) select.add(new Option(text, value));
    select.value = rule.levels[category] || '';
    select.onchange = () => {
      if (select.value) rule.levels[category] = select.value;
      else delete rule.levels[category];
      paintMobile();
    };
    label.append(select);
    box.append(label);
  }
  return box;
}
const mobileFields = {
  syncFull: 'sync',
  allowReply: 'reply',
  expandDefault: 'expanded',
  retention: 'retention',
  preview: 'preview',
};
for (const [id, name] of Object.entries(mobileFields)) {
  const field = $(id);
  field.onchange = () => {
    mobileDraft[name] =
      field.type === 'checkbox'
        ? field.checked
        : name === 'retention'
          ? Number(field.value)
          : field.value;
    paintMobile();
  };
}
function adoptMobile(data) {
  mobileBase = data;
  mobileDraft = structuredClone(data);
  for (const [id, name] of Object.entries(mobileFields)) {
    const field = $(id);
    if (field.type === 'checkbox') field.checked = data[name];
    else field.value = data[name];
  }
  $('rules').replaceChildren(...mobileDraft.rules.map(ruleCard));
  $('mobilePrefs').hidden = $('reloadMobile').hidden = false;
  $('mobileStatus').textContent = '';
  paintMobile();
}
$('addRule').onclick = () => {
  const rule = { project: '', sync: mobileDraft.sync, reply: mobileDraft.reply, levels: {} };
  mobileDraft.rules.push(rule);
  const el = ruleCard(rule);
  $('rules').append(el);
  el.querySelector('input').focus();
  paintMobile();
};
async function mobileSettings(save) {
  if (mobileBusy) return;
  if (save) {
    const keys = new Set(mobileDraft.rules.map((v) => v.project));
    if (keys.has('') || keys.size !== mobileDraft.rules.length)
      return show('请填写项目名称，且不要重复。');
    if (
      mobileDraft.retention < mobileBase.retention &&
      !confirm('缩短保留时间后，较早的消息将被清除。确定保存？')
    )
      return;
  } else if (mobileDirty() && !confirm('重新加载会放弃未保存的会话设置，继续吗？')) return;
  const seq = ++mobileSeq;
  mobileBusy = $('mobilePrefs').disabled = true;
  setDirty();
  $('mobileStatus').textContent = save ? '正在保存…' : '正在读取…';
  $('reloadMobile').hidden = true;
  try {
    const data = save
      ? await api('preferences', { action: 'mobile', ...mobileDraft })
      : await api('preferences?mobile=1');
    if (seq !== mobileSeq || !token) return;
    if (save && data.expanded !== mobileBase.expanded) expanded.clear();
    adoptMobile(data);
    if (save) {
      show('已保存会话设置');
      sync();
    }
  } catch (err) {
    if (seq !== mobileSeq || !token) return;
    if (err.status === 401) return clearLogin();
    const message =
      err.status === 409
        ? '其他设备已修改设置，请重新加载。'
        : err.status
          ? err.message
          : '连接失败，请重新加载核对。';
    $('mobileStatus').textContent = message;
    $('reloadMobile').hidden = false;
    if (save) show(message);
  } finally {
    mobileBusy = $('mobilePrefs').disabled = false;
    if (mobileDraft) paintMobile();
    else setDirty();
  }
}
$('reloadMobile').onclick = () => mobileSettings(false);
$('saveMobile').onclick = () => mobileSettings(true);
$('mobile').ontoggle = () => {
  if ($('mobile').open && !mobileBase && token) mobileSettings(false);
};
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
  if (saving || accountBusy || (mobileBusy && mobileDraft)) {
    show('正在保存，请稍候。');
    return false;
  }
  return (!dirty() && !mobileDirty()) || window.confirm('更改还未保存，确定放弃吗？');
}
function setDirty() {
  const changed = dirty() || mobileDirty();
  const busy = saving || (mobileBusy && mobileDirty());
  $('save').disabled = !changed || busy;
  $('save').textContent = busy ? '保存中' : changed ? '保存' : '已保存';
  $('panel').classList.toggle('changed', changed);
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
  '同一来源 60 秒内的重复通知可合并。不同会话的完整回复、提问和审批请求分别显示。';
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
  closeExtras();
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
  if (mobileDirty()) {
    await mobileSettings(true);
    if (mobileDirty() || !token) return;
  }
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
