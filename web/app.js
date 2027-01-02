'use strict';
// Public startup fragment served separately by /api/version. Start a single
// authenticated catalog read while the rest of the client is in flight. Only
// the same saved login may consume it. No credentials in URLs or CacheStorage.
(() => {
  if (!document.currentScript?.hasAttribute('data-early') || window.agentNoteReady) return;
  try {
    const auth = sessionStorage.getItem('agentnote.phone') || localStorage.getItem('agentnote.phone');
    if (!auth) return;
    const response = fetch('/api/inbox?catalog=1', {
      headers: { Authorization:'Bearer ' + auth,'X-AgentNote-View':'v1;;' },
      cache:'no-store',redirect:'error',signal:AbortSignal.timeout(45000),
    }).catch(() => null);
    window.agentNoteFirstRead = value => value === auth ? response : null;
  } catch {} // Storage denied or unavailable. Normal login still works.
})();
// End of AgentNote startup fragment.
window.agentNoteReady = true;
const $ = (id) => document.getElementById(id);
// Reading preferences are local to this browser. No account data is retained.
function initReadingPreferences() {
  const key = 'agentnote.display.v1';
  const system = matchMedia('(prefers-color-scheme: dark)');
  const html = document.documentElement;
  const fields = [$('displayTheme'), $('displaySize'), $('displayWidth')];
  const [theme, size, width] = fields;
  const hint = $('displayHint');
  function apply() {
    const dark = theme.value === 'dark' || (theme.value === 'system' && system.matches);
    html.dataset.theme = dark ? 'dark' : 'light';
    html.dataset.readingSize = size.value;
    html.dataset.readingWidth = width.value;
    for (const meta of document.querySelectorAll('meta[name="theme-color"]'))
      meta.content = dark ? '#151817' : '#f6f7f6';
  }
  function read() {
    let settings;
    try { settings = JSON.parse(localStorage.getItem(key)); } catch { /* use defaults */ }
    for (const field of fields) {
      field.value = settings?.[field.id] || '';
      if (field.selectedIndex < 0) field.selectedIndex = 0;
    }
    apply();
  }
  function save() {
    apply();
    try {
      localStorage.setItem(key, JSON.stringify(Object.fromEntries(fields.map((f) => [f.id, f.value]))));
      hint.textContent = '已保存到本机，所有打开的页面都会更新。';
    } catch {
      hint.textContent = '浏览器未允许保存，当前页面仍可预览。';
    }
  }
  read();
  for (const field of fields) field.onchange = save;
  $('displayReset').onclick = () => {
    for (const field of fields) field.selectedIndex = 0;
    save();
  };
  system.addEventListener('change', apply);
  window.addEventListener('storage', (e) => {
    if (e.key === key || !e.key) read();
  });
}
initReadingPreferences();

const storageKey = 'agentnote.phone';
const labels = { notice: '通知', pending: '待回复', answered: '已回复', expired: '已过期' };
// Safari can throw on the storage getter itself, before getItem is called.
function savedLogin(store) {
  try {
    return window[store].getItem(storageKey);
  } catch {
    return null;
  }
}
function writeLogin(store, value) {
  try {
    const storage = window[store];
    if (value) storage.setItem(storageKey, value);
    else storage.removeItem(storageKey);
    return storage.getItem(storageKey) === value;
  } catch {
    return false;
  }
}
function forgetLogin() {
  const session = writeLogin('sessionStorage', null);
  const local = writeLogin('localStorage', null);
  return session && local;
}
function saveLogin(remember) {
  forgetLogin();
  if (remember && writeLogin('localStorage', token)) return;
  if (!writeLogin('sessionStorage', token)) {
    show('已连接，浏览器无法保存登录信息。刷新或关闭页面后需要重新登录。');
  } else if (remember) {
    show('已连接，浏览器无法保持登录。本次仅在当前窗口登录。');
  }
}
function storedToken() {
  return savedLogin('sessionStorage') || savedLogin('localStorage') || '';
}
let token = storedToken();
let items = [],
  pendingOnly = false,
  noticesOnly = false,
  pushTarget = location.hash.startsWith('#chat/') ? '' : location.hash.slice(1),
  archived = false,
  thread = null,
  mobileEnabled = false,
  inboxActions = false,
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
const modelChoices = new Map();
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
// Keep TeX as a single token before interpreting emphasis or Markdown table pipes.
// Only display delimiters may cross a line. Stop at code fences or a new block.
const mathClosers = new Map([
  ['\\(', '\\)'],
  ['\\[', '\\]'],
  ['$', '$'],
  ['$$', '$$'],
]);
const mathLimit = 4096;
function mathEnd(text, start, open) {
  const close = mathClosers.get(open);
  const from = start + open.length;
  if (open === '$' && /\s/.test(text[from])) return -1;
  for (let i = from; i < text.length && i - from <= mathLimit; i++) {
    if (text.startsWith(close, i)) {
      if (i === from || (open === '$' && (/\s/.test(text[i - 1]) || /[$0-9]/.test(text[i + 1]))))
        return -1;
      return i + close.length;
    }
    if (text[i] === '\\') {
      if (text.startsWith(open, i)) return -1;
      i++;
    } else if (text[i] === '\x60') return -1;
  }
  return -1;
}

function displayAt(lines, index) {
  const first = lines[index].trimStart();
  const open = first.slice(0, 2);
  if (open !== '\\[' && open !== '$$') return null;
  let text = first;
  for (let i = index; i < lines.length && text.length <= mathLimit + 4; i++) {
    if (i > index) {
      if (/^\s*(?:\x60{3,}|~{3,}|\\\[)/.test(lines[i])) break;
      text += '\n' + lines[i];
    }
    if (!lines[i].includes(mathClosers.get(open))) continue;
    const end = mathEnd(text, 0, open);
    if (end > 0) return text.slice(end).trim() ? null : { raw: text.slice(0, end), last: i };
    if (open === '$$' && text.indexOf('$$', 2) !== -1) break;
  }
  return null;
}

function* markdownSpans(text, table = false) {
  const next = /\x60+|\*\*([^*]+)\*\*|\\[\\$|]|\\[([]|\$\$?|\|/g;
  for (let match; (match = next.exec(text));) {
    const start = match.index;
    const token = match[0];
    if (token[0] === '\x60') {
      const end = text.indexOf(token, next.lastIndex);
      if (end < 0) continue;
      const value = text.slice(next.lastIndex, end);
      next.lastIndex = end + token.length;
      if (!table) yield { start, end: next.lastIndex, kind: 'code', value };
    } else if (match[1]) {
      if (!table) yield { start, end: next.lastIndex, kind: 'bold', value: match[1] };
    } else if (mathClosers.has(token)) {
      const end = mathEnd(text, start, token);
      if (end < 0) continue;
      next.lastIndex = end;
      if (!table) yield { start, end, kind: 'math', value: text.slice(start, end) };
    } else if (token === '|' && table) {
      yield { start };
    } else if (token === '\\|' && !table) {
      yield { start, end: next.lastIndex, kind: 'pipe', value: '|' };
    }
  }
}

// The updater accepts a fixed file list. KaTeX is bundled below, with no CDN,
// font downloads, HTML parsing or dynamically generated CSS.
const mathTags = new Set(
  (
    'math semantics mrow mi mn mo mtext mspace mfrac msub msup msubsup ' +
    'msqrt mroot munder mover munderover mtable mtr mtd mlabeledtr mstyle menclose mpadded mphantom'
  ).split(' '),
);
const mathAttrs = new Set(
  (
    'display mathvariant mathsize displaystyle scriptlevel accent accentunder ' +
    'width height depth lspace rspace stretchy symmetric fence separator form largeop movablelimits ' +
    'minsize maxsize linethickness notation rowspacing columnspacing columnalign rowalign ' +
    'columnlines rowlines align voffset'
  ).split(' '),
);
const clientScript = document.currentScript?.src;
let mathLoader;
function loadMath() {
  if (!mathLoader) mathLoader = new Promise((resolve, reject) => {
    const url = new URL(clientScript);
    url.searchParams.set('web', 'katex.js');
    const script = document.createElement('script');
    script.onload = resolve;
    script.onerror = () => { mathLoader = null; reject(new Error('math')); };
    script.src = url.href;
    document.head.append(script);
  });
  return mathLoader;
}
function nativeMath(tex, display) {
  if (
    !tex ||
    tex.length > mathLimit ||
    /\\(?:href|url|html\w*|includegraphics|(?:g|e|x)?def|(?:re)?newcommand|providecommand|let|futurelet|expandafter|csname)\b/.test(
      tex,
    )
  )
    return null;
  try {
    const host = document.createElement('span');
    katex.render(tex, host, {
      displayMode: display,
      output: 'mathml',
      trust: false,
      throwOnError: true,
      strict: 'ignore',
      maxExpand: 200,
      maxSize: 8,
      macros: Object.create(null),
    });
    const math = host.querySelector('math');
    if (!math) return null;
    math.querySelector('annotation')?.remove();
    const parts = math.querySelectorAll('*');
    if (parts.length > 1200) return null;
    for (const part of [math, ...parts]) {
      if (
        part.namespaceURI !== 'http://www.w3.org/1998/Math/MathML' ||
        !mathTags.has(part.localName)
      )
        return null;
      for (const attr of part.getAttributeNames())
        if (!mathAttrs.has(attr)) part.removeAttribute(attr);
    }
    return { math, cost: parts.length + 2 };
  } catch {
    // Incomplete streamed replies, unsupported commands and parse errors stay readable.
    return null;
  }
}

// Render untrusted text as a small set of DOM elements, never as HTML or URLs.
// Keep the rest of very large replies readable as plain text once the DOM budget runs out.
// A bounded Mermaid flowchart subset. Build static SVG from measured text and
// coordinates and allowlisted paint values. No HTML, raw CSS, URLs or callbacks.
// Return null for unsupported syntax so the original fence stays readable.
window.agentDiagram = (() => {
  const namespace = 'http://www.w3.org/2000/svg';
  const font = 'Arial, "PingFang SC", "Noto Sans CJK SC", sans-serif';
  const shapes = [
    ['([', '])', 'stadium'],
    ['((', '))', 'circle'],
    ['[[', ']]', 'subroutine'],
    ['[(', ')]', 'cylinder'],
    ['{{', '}}', 'hexagon'],
    ['[/', '/]', 'slanted'],
    ['[', ']', 'box'],
    ['(', ')', 'rounded'],
    ['{', '}', 'diamond'],
  ];
  function check(value) {
    if (!value) throw new Error('Unsupported flowchart');
  }
  // Keep earlier connections in the main flow. A new edge is feedback only
  // when it closes a path; starting DFS at another input can invert a cycle.
  function reaches(node, target, seen = new Set()) {
    if (node === target) return true;
    if (seen.has(node)) return false;
    seen.add(node);
    return node.outgoing.some((e) => !e.back && reaches(e.b, target, seen));
  }
  function parse(source) {
    check(typeof source === 'string' && source.length <= 12000);
    let rest = source.replace(/\r\n?/g, '\n').trim();
    const nodes = new Map();
    const paints = new Map();
    const identifier = /^[\p{L}\p{N}_]+(?:[-.][\p{L}\p{N}_]+)*/u;
    let remainingNodes = 200;
    const edges = [];
    function eat(pattern) {
      const match = rest.match(pattern);
      if (match) rest = rest.slice(match[0].length).replace(/^[ \t]+/, '');
      return match;
    }
    function separator() {
      let found = false;
      while (eat(/^[;\n]+/) || eat(/^%%(?!\{)[^\n]*/)) found = true;
      return found || !rest;
    }
    separator();
    const header = eat(/^(?:flowchart|graph)\b(?:[ \t]+(TD|TB|BT|LR|RL)\b)?/i);
    check(header);
    separator();
    const dir = (header[1] || 'TD').toUpperCase();
    const horizontal = dir === 'LR' || dir === 'RL';
    function nodePaint() {
      const name = eat(identifier)?.[0];
      check(name && name.length <= 80 && (paints.has(name) || paints.size < 48));
      const paint = paints.get(name) || {};
      do {
        const key = eat(/^(fill|stroke|color|stroke-width)[ \t]*:/)?.[1];
        check(key);
        if (key === 'stroke-width') {
          const value = eat(/^\d(?:\.\d{1,2})?(?:px)?/)?.[0];
          const width = parseFloat(value);
          check(width >= 0.5 && width <= 4);
          paint.width = width;
        } else {
          const hex = eat(/^#(?:[a-f\d]{6}|[a-f\d]{3})/i)?.[0];
          check(hex);
          paint[key] = hex;
        }
      } while (eat(/^,/));
      check(separator());
      paints.set(name, paint);
    }
    function node() {
      const name = eat(identifier)?.[0];
      check(name && name.length <= 80 && --remainingNodes >= 0);
      check(!/^(?:subgraph|end|click|style|classDef|class|linkStyle|direction)$/.test(name));
      if (!nodes.has(name)) {
        check(nodes.size < 48);
        nodes.set(name, { label: name, shape: 'box', incoming: [], outgoing: [], rank: 0 });
      }
      const item = nodes.get(name);
      const shape = shapes.find(([open]) => rest.startsWith(open));
      if (shape) {
        const [open, close, kind] = shape;
        rest = rest.slice(open.length).trimStart();
        const quoted = eat(/^"([^"]*)"(?=[ \t]*[\])}])/);
        const end = rest.indexOf(close);
        check(end >= 0 && end <= 240 && (!quoted || end === 0));
        const label = (quoted ? quoted[1] : rest.slice(0, end)).trim();
        check(label.length > 0 && label.length <= 240 && (quoted || !/[\n"\[\]{}]/.test(label)));
        item.label = label;
        item.shape = kind;
        rest = rest.slice(end + close.length).replace(/^[ \t]+/, '');
      }
      return item;
    }
    function group() {
      const items = [node()];
      while (eat(/^&/)) items.push(node());
      return items;
    }
    while (rest) {
      if (eat(/^style[ \t]+/)) {
        nodePaint();
        continue;
      }
      let from = group();
      while (!separator()) {
        const labeled = eat(/^(--|==|-\.)[ \t]+([^\n;]{1,100}?)[ \t]+(-->|==>|\.->|---|===|\.-)(?![-=>])/);
        const symbol = labeled?.[3] || eat(/^<?(?:--+>|==+>|-\.+->)|^(?:---+|===+|-\.+-)/)?.[0];
        check(symbol);
        const pipe = !labeled && eat(/^\|([^|\n]{1,100})\|/);
        const label = (labeled?.[2] || pipe?.[1] || '').trim().replace(/^"(.*)"$/, '$1');
        const to = group();
        check(edges.length + from.length * to.length <= 72);
        for (const a of from) {
          for (const b of to) {
            const edge = { a, b, symbol, label, back: reaches(b, a) };
            edges.push(edge);
            a.outgoing.push(edge);
            b.incoming.push(edge);
          }
        }
        from = to;
      }
    }
    check(nodes.size);
    for (const [name, paint] of paints) {
      if (nodes.has(name)) nodes.get(name).paint = paint;
    }
    return { nodes: [...nodes.values()], edges, horizontal, reverse: dir === 'RL' || dir === 'BT' };
  }

  function measure(ctx, raw, size, limit) {
    const label = raw.replace(/<br\s*\/?>|\\n/gi, '\n').replace(/^\x60([^]*)\x60$/, '$1');
    check(!/<\/?[a-z][^>]*>/i.test(label) && !/[\x00-\x08\x0b-\x1f\x7f]/.test(label));
    ctx.font = size + 'px ' + font;
    const width = (s) => Math.ceil(ctx.measureText(s).width);
    const lines = [];
    for (const row of label.split('\n')) {
      let line = '';
      for (const word of row.match(/[a-zA-Z0-9_]+|./gu) || []) {
        if (line && width(line + word) > limit) {
          lines.push(line.trimEnd());
          line = '';
        }
        if (width(word) > limit) {
          for (const ch of word) {
            if (width(line + ch) > limit) {
              lines.push(line);
              line = '';
            }
            line += ch;
          }
        } else if (line || word.trim()) line += word;
      }
      lines.push(line);
    }
    check(lines.length <= 7);
    return { lines, size, width: Math.max(...lines.map(width)), height: lines.length * (size + 2) };
  }

  function pack(row, gap) {
    row.sort((a, b) => a.preferred - b.preferred);
    // Merge overlapping groups at their average target position. This keeps
    // siblings centred on their shared parent and avoids pushing a chain aside.
    const groups = [];
    let cursor = 0;
    for (const [index, n] of row.entries()) {
      n.x = cursor + n.across / 2;
      cursor += n.across + gap;
      groups.push({ start: index, offset: n.preferred - n.x, count: 1 });
      while (groups.length > 1 && groups.at(-2).offset > groups.at(-1).offset) {
        const b = groups.pop(), a = groups.at(-1);
        a.offset = (a.offset * a.count + b.offset * b.count) / (a.count + b.count);
        a.count += b.count;
      }
    }
    for (const g of groups)
      for (let i = g.start; i < g.start + g.count; i++) row[i].x += g.offset;
  }

  // Work in a common coordinate system: x runs across a layer, y along the
  // direction of arrows. Reverse or transpose coordinates only when drawing.
  function layout({ nodes, edges, horizontal }) {
    const ctx = document.createElement('canvas').getContext('2d');
    let textBudget = 5000;
    for (const n of nodes) {
      textBudget -= n.label.length;
      check(textBudget >= 0);
      n.text = measure(ctx, n.label, 13, 180);
      let w = Math.max(42, n.text.width + 22);
      let h = n.text.height + 12;
      if (n.shape === 'diamond') {
        w = Math.ceil(w * 1.65);
        h = Math.ceil(h * 1.8);
      } else if (n.shape === 'circle') w = h = Math.ceil(Math.hypot(w, h));
      else if (n.shape === 'cylinder') h += 12;
      else if (['hexagon', 'slanted', 'stadium', 'subroutine'].includes(n.shape)) w += 14;
      n.width = w;
      n.height = h;
      n.across = horizontal ? h : w;
      n.depth = horizontal ? w : h;
    }
    // Topologically rank the forward edges only. Feedback gets an outer lane.
    for (const n of nodes) n.pending = n.incoming.filter((e) => !e.back).length;
    const order = nodes.filter((n) => !n.pending);
    for (const n of order) {
      for (const e of n.outgoing) {
        if (e.back) continue;
        e.b.rank = Math.max(e.b.rank, n.rank + 1);
        if (--e.b.pending === 0) order.push(e.b);
      }
    }
    const layers = Array.from({ length: 1 + Math.max(...nodes.map((n) => n.rank)) }, () => []);
    for (const n of nodes) layers[n.rank].push(n);
    // Place feedback inputs on the outside so branches entering the same
    // merge can flank the main chain instead of crossing on one side.
    layers[0].sort((a, b) => Number(!!b.incoming.length) - Number(!!a.incoming.length));
    for (const e of edges) {
      if (e.label) {
        textBudget -= e.label.length;
        check(textBudget >= 0);
        e.text = measure(ctx, e.label, 11, 105);
      }
    }
    let y = 0;
    for (const row of layers) {
      const depth = Math.max(...row.map((n) => n.depth));
      const gap = horizontal ? 15 : 14;
      const total = row.reduce((sum, n) => sum + n.across + gap, -gap);
      let cursor = -total / 2;
      let distance = horizontal ? 34 : 24;
      for (const n of row) {
        n.y = y + depth / 2;
        n.preferred = cursor + n.across / 2;
        cursor += n.across + gap;
        const parents = n.incoming.filter((e) => !e.back && e.a.rank === n.rank - 1);
        n.weight = parents.reduce((sum, e) => sum + e.a.weight, 0) || 1;
        if (parents.length)
          n.preferred = parents.reduce((sum, e) => sum + e.a.x * e.a.weight, 0) / n.weight;
        n.weight = Math.min(10, n.weight);
        for (const e of n.outgoing)
          if (e.text && e.b.rank === n.rank + 1)
            distance = Math.max(distance, (horizontal ? e.text.width : e.text.height) + 30);
      }
      y += depth + distance;
      pack(row, gap);
    }
    // Distribute labels along each gap. Use the midpoint of the actual
    // inter-layer gap, so labels cannot run into a taller sibling node.
    for (const row of layers) {
      const next = layers[row[0].rank + 1];
      if (!next) break;
      const y1 = Math.max(...row.map((n) => n.y + n.depth / 2));
      const y2 = Math.min(...next.map((n) => n.y - n.depth / 2));
      const links = row.flatMap((n) => n.outgoing.filter((e) => e.b.rank === n.rank + 1));
      for (const e of links) {
        e.y = (y1 + y2) / 2;
        e.preferred = (e.a.x + e.b.x) / 2;
        e.across = e.text ? (horizontal ? e.text.height + 4 : e.text.width + 8) : 0;
      }
      if (links.some((e) => e.text)) pack(links, 6);
    }
    // Bypass edges stay outside intermediate layers. The two sides are
    // independent, so a pair of skip connections can bracket the same chain.
    const lanes = [];
    for (const e of edges) {
      if (e.b.rank === e.a.rank + 1) continue;
      const lo = Math.min(e.a.rank, e.b.rank), hi = Math.max(e.a.rank, e.b.rank);
      const mid = e.back ? layers.slice(lo, hi + 1).flat() : layers.slice(lo + 1, hi).flat();
      let side = e.a.x < e.b.x ? -1 : 1;
      if (e.back) {
        const min = Math.min(...mid.map((n) => n.x - n.across / 2));
        const max = Math.max(...mid.map((n) => n.x + n.across / 2));
        side = e.a.x + e.b.x < min + max ? -1 : 1;
      }
      let reach = Math.max(side * e.a.x, side * e.b.x, ...mid.map((n) => side * n.x + n.across / 2));
      const pad = e.text ? (horizontal ? e.text.height : e.text.width) / 2 + 7 : 0;
      for (const lane of lanes)
        if (lane.side === side && lane.lo <= hi && lo <= lane.hi) reach = Math.max(reach, lane.reach);
      e.lane = side * (reach + 15 + pad);
      lanes.push({ lo, hi, side, reach: reach + 15 + pad * 2 });
    }
    for (const n of nodes) {
      n.outgoing.sort((a, b) => (a.lane ?? a.b.x) - (b.lane ?? b.b.x));
      n.incoming.sort((a, b) => (a.lane ?? a.a.x) - (b.lane ?? b.a.x));
    }
  }

  function svg(tag, attributes) {
    const el = document.createElementNS(namespace, tag);
    for (const [key, value] of Object.entries(attributes)) el.setAttribute(key, value);
    return el;
  }

  function contrastInk(hex) {
    const rgb = hex.length === 4 ? hex.slice(1).replace(/./g, '$&$&') : hex.slice(1);
    const [r, g, b] = rgb.match(/../g).map((pair) => {
      const c = parseInt(pair, 16) / 255;
      return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.23 ? '#19302c' : '#fff';
  }

  function draw({ nodes, edges, horizontal, reverse }) {
    const layer = svg('g', { 'font-family': font, 'text-anchor': 'middle', stroke: 'none', fill: 'none' });
    const labels = [];
    const ink = '#64857b';
    let left = Infinity, top = Infinity, right = -Infinity, bottom = -Infinity;
    function include(x, y, w = 0, h = 0) {
      left = Math.min(left, x - w / 2);
      right = Math.max(right, x + w / 2);
      top = Math.min(top, y - h / 2);
      bottom = Math.max(bottom, y + h / 2);
    }
    function xy(x, y) {
      if (reverse) y = -y;
      return horizontal ? [y, x] : [x, y];
    }
    function point(x, y) {
      const pair = xy(x, y);
      include(...pair);
      return pair.map((v) => +v.toFixed(2)).join(',');
    }
    function textAt(text, x, y, fill) {
      const item = svg('text', { 'font-size': text.size, fill });
      text.lines.forEach((line, i) => {
        const dy = (i - (text.lines.length - 1) / 2) * (text.size + 2);
        const part = svg('tspan', { x, y: y + dy + text.size * 0.35 });
        part.textContent = line;
        item.append(part);
      });
      layer.append(item);
    }
    function port(e, start) {
      const n = start ? e.a : e.b;
      const list = start ? n.outgoing : n.incoming;
      const delta = (list.indexOf(e) + 0.5) / list.length - 0.5;
      const across = n.across * 0.78 * delta;
      let depth = n.depth / 2;
      if (n.shape === 'diamond') depth *= 1 - Math.abs(across) * 2 / n.across;
      if (n.shape === 'circle') depth = Math.sqrt(depth * depth - across * across);
      return [n.x + across, n.y + (start ? depth : -depth)];
    }
    function arrow(x, y, sign) {
      const tail = y - sign * 7.5;
      const points = [point(x, y), point(x - 3.6, tail), point(x + 3.6, tail)].join(' ');
      layer.append(svg('polygon', { points, fill: ink }));
    }
    for (const e of edges) {
      const [x, y] = port(e, true), [u, v] = port(e, false);
      let d = 'M' + point(x, y);
      let labelX = (x + u) / 2, labelY = (y + v) / 2;
      if (e.lane != null) {
        labelX = e.lane;
        const a = y + 16, b = v - 16;
        const inset = e.back ? 16 : 4;
        d += ' C' + point(x, a) + ' ' + point(labelX, y + inset) + ' ' + point(labelX, e.back ? y : a);
        d += ' L' + point(labelX, e.back ? v : b);
        d += ' C' + point(labelX, v - inset) + ' ' + point(u, b) + ' ' + point(u, v);
      } else if (e.x != null) {
        labelX = e.x;
        labelY = e.y;
        const a = (y + labelY) / 2, b = (v + labelY) / 2;
        d += ' C' + point(x, a) + ' ' + point(labelX, a) + ' ' + point(labelX, labelY);
        d += ' C' + point(labelX, b) + ' ' + point(u, b) + ' ' + point(u, v);
      } else {
        d += ' C' + point(x, labelY) + ' ' + point(u, labelY) + ' ' + point(u, v);
      }
      const attrs = { d, stroke: ink, 'stroke-width': e.symbol.includes('=') ? 2.2 : 1.05 };
      if (e.symbol.includes('.')) attrs['stroke-dasharray'] = '2 2.5';
      layer.append(svg('path', attrs));
      if (e.symbol.startsWith('<')) arrow(x, y, -1);
      if (e.symbol.endsWith('>')) arrow(u, v, 1);
      if (e.text) labels.push({ text: e.text, pos: xy(labelX, labelY) });
    }
    for (const { text, pos: [x, y] } of labels) {
      const width = text.width + 8, height = text.height + 4;
      include(x, y, width, height);
      layer.append(svg('rect', { x: x - width / 2, y: y - height / 2, width, height, rx: 4, fill: '#fff' }));
      textAt(text, x, y, '#345449');
    }
    for (const n of nodes) {
      const [x, y] = xy(n.x, n.y), w = n.width, h = n.height;
      include(x, y, w, h);
      const [defaultFill, defaultStroke, defaultInk] =
        n.incoming.length === 0 ? ['#f4f7fb', '#aabed9', '#345472'] :
        n.outgoing.length === 0 ? ['#106659', '#106659', '#fff'] :
        n.shape === 'diamond' ? ['#fff6e5', '#d1a05d', '#764411'] :
        n.text.lines.length > 1 || n.incoming.length > 1 || n.outgoing.length > 1
          ? ['#e7f5ee', '#499c83', '#0c594d'] : ['#f9fbfa', '#b2c8c0', '#19302c'];
      const custom = n.paint || {};
      const fill = custom.fill ?? defaultFill, stroke = custom.stroke ?? defaultStroke;
      const color = custom.color ?? (custom.fill ? contrastInk(fill) : defaultInk);
      const paint = { fill, stroke, 'stroke-width': custom.width ?? 1.1 };
      const a = x - w / 2, b = y - h / 2, c = x + w / 2, d = y + h / 2;
      if (n.shape === 'diamond' || n.shape === 'hexagon' || n.shape === 'slanted') {
        const points = n.shape === 'diamond' ? [[a, y], [x, b], [c, y], [x, d]] :
          n.shape === 'hexagon' ? [[a, y], [a + 9, b], [c - 9, b], [c, y], [c - 9, d], [a + 9, d]] :
            [[a + 9, b], [c, b], [c - 9, d], [a, d]];
        layer.append(svg('polygon', { ...paint, points: points.map((p) => p.join(',')).join(' ') }));
      } else if (n.shape === 'circle') {
        layer.append(svg('circle', { ...paint, cx: x, cy: y, r: w / 2 }));
      } else if (n.shape === 'cylinder') {
        const path = 'M' + a + ',' + (b + 5) + ' a' + w / 2 + ',5 0 0 1 ' + w + ',0 v' + (h - 10) +
          ' a' + w / 2 + ',5 0 0 1 -' + w + ',0Z M' + a + ',' + (b + 5) + ' a' + w / 2 + ',5 0 0 0 ' + w + ',0';
        layer.append(svg('path', { ...paint, d: path }));
      } else {
        const rx = n.shape === 'stadium' ? h / 2 : n.shape === 'rounded' ? 10 : 6;
        layer.append(svg('rect', { ...paint, x: a, y: b, width: w, height: h, rx }));
        if (n.shape === 'subroutine') {
          layer.append(svg('path', { d: 'M' + (a + 6) + ',' + b + 'v' + h + ' M' + (c - 6) + ',' + b + 'v' + h, stroke, 'stroke-width': 1 }));
        }
      }
      textAt(n.text, x, y, color);
    }
    const width = Math.ceil(right - left) + 10, height = Math.ceil(bottom - top) + 10;
    check(width <= 4096 && height <= 4096 && width * height <= 3500000);
    const out = svg('svg', {
      class: 'agent-diagram', width, height, viewBox: '0 0 ' + width + ' ' + height,
      role: 'img', 'aria-label': 'Mermaid 流程图',
    });
    layer.setAttribute('transform', 'translate(' + (5 - left) + ' ' + (5 - top) + ')');
    out.append(layer);
    return out;
  }
  return (source) => {
    try {
      const graph = parse(source);
      layout(graph);
      return draw(graph);
    } catch {
      return null;
    }
  };
})();

// The preview stays in memory. Only an explicit user choice saves a local encrypted copy.
// Keep at most one open inline document to bound decoded image and PDF memory.
let reading = null, fullscreen = null, mediaActions = false;
function mediaButton(symbol, label, run) {
  const control = button(label, 'plain media-action', run);
  control.prepend(icon(symbol));
  return control;
}
function mediaLabel(symbol, label) {
  const name = element('span', 'media-name', '');
  name.append(icon(symbol), element('span', '', label));
  return name;
}
function releaseMedia() {
  fullscreen?.close();
  reading?.close();
}
function discardStaleMedia() {
  if (fullscreen && !fullscreen.owner.isConnected) fullscreen.close();
  if (reading && !reading.owner.isConnected) reading.close();
}
function loadImage(src) {
  const img = new Image();
  img.src = src;
  return img.decode().then(() => img);
}
function readPicture(file) {
  // The original gateway allows data: for images only. No blob: CSP exception.
  const reader = new FileReader();
  return new Promise((resolve, reject) => {
    reader.onerror = reject;
    reader.onload = () => resolve(loadImage(reader.result));
    reader.readAsDataURL(file);
  });
}
async function diagramFile(svg) {
  const source = new XMLSerializer().serializeToString(svg);
  const img = await loadImage('data:image/svg+xml;charset=utf-8,' + encodeURIComponent(source));
  const canvas = document.createElement('canvas');
  const scale = Math.min(3, 3600 / Math.max(img.width, img.height));
  canvas.width = Math.ceil(img.width * scale);
  canvas.height = Math.ceil(img.height * scale);
  const ctx = canvas.getContext('2d');
  ctx.fillStyle = '#fff';
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
  const blob = await new Promise((done) => canvas.toBlob(done, 'image/png'));
  if (!blob) throw new Error('PNG');
  return new File([blob], 'Mermaid.png', { type: 'image/png' });
}
function canShare(file) {
  return navigator.share && navigator.canShare?.({ files: [file] });
}
async function saveFile(file, share, status) {
  // iOS standalone PWAs can save to Photos or Files via the native share sheet.
  if (canShare(file) && (share || /iP(ad|hone|od)/.test(navigator.userAgent) ||
      (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1))) {
    try {
      await navigator.share({ files: [file] });
      return;
    } catch (err) {
      if (err.name === 'AbortError') return;
      status.textContent = '无法打开分享菜单，尝试下载文件。';
    }
  }
  const a = document.createElement('a');
  a.href = URL.createObjectURL(file);
  a.download = file.name;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 30000);
}

function diagramBlock(source, codeBlock) {
  let svg;
  try {
    svg = window.agentDiagram(source);
  } catch {
    // Unsupported constructs or a failed layout must preserve the original source.
  }
  if (!svg) {
    codeBlock.append(element('div', 'media-note', '未能绘制此图，已保留 Mermaid 源码。'));
    return codeBlock;
  }
  const panel = element('div', 'media-panel mermaid', '');
  const bar = element('div', 'media-bar', '');
  const toggle = mediaButton('code', '源码', () => {
    preview.hidden = !preview.hidden;
    codeBlock.hidden = !preview.hidden;
    toggle.replaceChildren(icon(preview.hidden ? 'flow' : 'code'), preview.hidden ? '图表' : '源码');
    toggle.setAttribute('aria-pressed', String(preview.hidden));
  });
  toggle.setAttribute('aria-pressed', 'false');
  const copy = copyControl(source);
  copy.prepend(icon('copy'));
  copy.classList.add('media-action');
  const open = () => {
    const before = panel.previousElementSibling;
    const title = before?.matches('h3,h4,h5,h6') ? before.textContent : 'Mermaid 流程图';
    openViewer({ title, owner: panel, graphic: svg });
  };
  bar.append(mediaLabel('flow', 'Mermaid'), toggle, copy, mediaButton('expand', '全屏', open));
  const preview = button('', 'media-preview diagram-preview', open);
  preview.setAttribute('aria-label', '全屏查看 Mermaid 流程图');
  preview.append(svg);
  codeBlock.hidden = true;
  panel.append(bar, preview, codeBlock);
  return panel;
}

const mediaTypes = {
  png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', webp: 'image/webp', pdf: 'application/pdf',
};
function localReference(ref) {
  if (!ref || ref.startsWith('//') || /[:?#\\\x00-\x1f]/.test(ref)) return null;
  let name;
  try {
    name = decodeURIComponent(ref).split('/').pop();
  } catch {
    return null;
  }
  const ext = name.match(/\.(png|jpe?g|webp|pdf)$/i)?.[1].toLowerCase();
  if (!ext || /[\\\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]/.test(name)) return null;
  return { name, type: mediaTypes[ext] };
}
class AttachmentIssue extends Error {}
const attachmentLimit = 8 * 1024 * 1024;
function attachmentProgress(status, label, size) {
  const row = element('span', 'media-tally', '');
  const count = element('span', '', '');
  const meter = element('progress', '', '');
  meter.setAttribute('aria-label', label);
  if (size) meter.max = size;
  const speed = element('span', '', '');
  row.append(element('span', '', label), speed);
  status.replaceChildren(row, meter, count);
  const start = performance.now();
  let last = 0, first;
  return (received) => {
    const now = performance.now();
    if (first !== undefined && now - last < 250 && received !== size) return;
    first ??= received;
    last = now;
    if (size) meter.value = received;
    count.textContent = byteSize(received) + (size ? ' / ' + byteSize(size) : '');
    if (now - start >= 1000)
      speed.textContent = byteSize(Math.round((received - first) * 1000 / (now - start))) + '/s';
  };
}

async function downloadAttachment(response, file, expected, status, heartbeat) {
  const header = response.headers.get('content-length');
  const size = header === null ? expected : Number(header);
  if (response.headers.get('content-type') !== file.type)
    throw new AttachmentIssue('下载的文件类型不符，请检查云端服务和网络。');
  if (header !== null && (!Number.isSafeInteger(size) || size <= 0 || (expected && expected !== size)))
    throw new AttachmentIssue('文件大小与电脑上报的不一致，请重新下载。');
  if (size > attachmentLimit) throw new AttachmentIssue('文件超过 8 MiB，请导出较小的版本。');
  if (!response.body?.getReader) throw new AttachmentIssue('无法读取下载数据，请检查浏览器和网络。');
  // A proxy can omit Content-Length. Bound the actual stream even then.
  const bytes = new Uint8Array(size || attachmentLimit);
  const update = attachmentProgress(status, '正在下载到手机', size);
  const reader = response.body.getReader();
  let received = 0;
  update(0);
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (!value.byteLength) continue;
      if (received + value.byteLength > bytes.length)
        throw new AttachmentIssue('下载数据超出文件大小限制，已停止接收。');
      bytes.set(value, received);
      received += value.byteLength;
      heartbeat();
      update(received);
    }
  } finally {
    reader.releaseLock();
  }
  if (!received || (size && size !== received))
    throw new AttachmentIssue('文件下载不完整，请重新下载。');
  return new File([bytes.subarray(0, received)], file.name, { type: file.type });
}

async function fetchAttachment(mid, ref, file, state, status) {
  const start = performance.now();
  // Choose one protocol for the entire transfer, including cancellation.
  // A blocked or interrupted POST must never create a second ticket.
  const result = state.actions
    ? await api('preferences', { action: 'media_request', mid, ref })
    : await api('media', { mid, ref });
  if (!/^[a-f0-9-]{36}$/.test(result.id)) throw new AttachmentIssue('附件服务响应异常，请刷新后重试。');
  const path = state.actions ? 'preferences' : 'media/' + result.id;
  const auth = state.auth;
  const controller = new AbortController();
  let finished = false, idle, stalled = false;
  function heartbeat() {
    clearTimeout(idle);
    idle = setTimeout(() => {
      stalled = true;
      controller.abort();
    }, 30000);
  }
  state.cancel = () => {
    controller.abort();
    if (!finished && auth === token)
      api(path, state.actions ? { action: 'media_cancel', id: result.id } : {}).catch(() => {});
    finished = true;
  };
  if (reading !== state) {
    state.cancel();
    return;
  }
  let uploaded, expected = 0;
  // The ticket deadline only applies until the server starts its one-shot
  // response. A slow phone can keep reading while bytes are arriving.
  while (performance.now() - start < 110000) {
    await new Promise((done) => setTimeout(done, 2000));
    if (reading !== state || auth !== token) return;
    const headers = { Authorization: 'Bearer ' + auth };
    if (state.actions) headers['Content-Type'] = 'application/json';
    heartbeat();
    try {
      const response = await fetch('/api/' + path, {
        method: state.actions ? 'POST' : 'GET',
        body: state.actions ? JSON.stringify({ action: 'media_fetch', id: result.id }) : undefined,
        headers,
        cache: 'no-store',
        redirect: 'error',
        signal: controller.signal,
      });
      if (reading !== state) return;
      if (response.status === 200) {
        finished = true;
        state.downloading = true;
        heartbeat();
        return await downloadAttachment(response, file, expected, status, heartbeat);
      }
      const data = await response.json().catch((err) => {
        if (stalled) throw err;
        return null;
      });
      if (reading !== state) return;
      if (response.status !== 202) {
        finished = [404, 409, 410].includes(response.status);
        const hint = attachmentError(response.status, data) || '附件服务异常（' + response.status + '），请稍后重试。';
        throw Object.assign(new Error(hint), { status: response.status });
      }
      if (data?.size) {
        if (!Number.isSafeInteger(data.size) || data.size <= 0 || data.size > attachmentLimit ||
            (expected && expected !== data.size) || !Number.isSafeInteger(data.received) ||
            data.received < 0 || data.received > data.size)
          throw new AttachmentIssue('电脑上报的文件进度异常，请重新读取。');
        expected = data.size;
        uploaded ??= attachmentProgress(status, '电脑正在上传到云端', expected);
        uploaded(data.received);
      }
    } catch (err) {
      if (stalled) throw new AttachmentIssue(state.downloading ?
        '下载已停滞 30 秒，请检查手机网络后重试。' : '云端响应超时，请检查网络后重试。');
      throw err;
    } finally {
      clearTimeout(idle);
    }
  }
  throw new AttachmentIssue('等待电脑上传超时，请检查电脑和桥接状态后重试。');
}

function attachmentError(status, data) {
  if (typeof data?.detail === 'string' && data.detail.trim()) return data.detail;
  if (status === 403) return '附件请求被拒绝（403），请检查云端网关规则和两端版本。';
  if (status === 404) return '未找到附件服务，请检查两端版本后刷新。';
  return '';
}

async function loadPDF(file, state) {
  const base = state.actions ? '/api/version?pdfjs=5.6.205&asset=' : '/api/pdfjs/5.6.205/';
  const pdfjs = await import(base + 'pdf.min.mjs');
  pdfjs.GlobalWorkerOptions.workerSrc = base + 'pdf.worker.min.mjs';
  const data = new Uint8Array(await file.arrayBuffer());
  if (state.fileCurrent ? !state.fileCurrent() : reading !== state) return;
  const task = pdfjs.getDocument({
    data, isEvalSupported: false, useWasm: false, useWorkerFetch: false,
    disableFontFace: true, maxImageSize: 16000000, canvasMaxAreaInBytes: 24000000,
    enableXfa: false,
  });
  state.dispose = () => task.destroy().catch(() => {});
  task.onPassword = () => {
    state.locked = true;
    state.dispose();
  };
  state.pdf = await task.promise;
  if (state.fileCurrent ? !state.fileCurrent() : reading !== state) return;
  const page = await state.pdf.getPage(1);
  if (state.fileCurrent ? !state.fileCurrent() : reading !== state) return;
  return pdfCanvas(page, 1100, 1500000);
}
async function pdfCanvas(page, width, maxPixels) {
  const box = page.getViewport({ scale: 1 });
  const scale = Math.min(width / box.width, 4096 / Math.max(box.width, box.height),
    Math.sqrt(maxPixels / (box.width * box.height)));
  if (!Number.isFinite(scale) || scale <= 0) throw new Error('size');
  const viewport = page.getViewport({ scale });
  const canvas = document.createElement('canvas');
  canvas.width = Math.ceil(viewport.width);
  canvas.height = Math.ceil(viewport.height);
  await page.render({ canvas, viewport, annotationMode: 0 }).promise;
  return canvas;
}

function attachmentCard(mid, ref, label, file) {
  const panel = element('span', 'media-panel attachment', '');
  const bar = element('span', 'media-bar', '');
  panel.dataset.original = ref;
  const pdf = file.type === 'application/pdf';
  const name = mediaLabel(pdf ? 'file' : 'image', file.name);
  const status = element('span', 'media-note', '');
  status.setAttribute('role', 'status');
  function reset() {
    bar.replaceChildren(name, mediaButton('cloud', pdf ? '查看 PDF' : '查看图片', request));
    panel.replaceChildren(bar);
  }
  async function request() {
    releaseMedia();
    const state = {
      auth: token, owner: panel, title: file.name, actions: mediaActions,
      close() {
        if (reading !== state) return;
        reading = null;
        state.cancel?.();
        state.dispose?.();
        reset();
      },
    };
    reading = state;
    bar.replaceChildren(name, button('取消', 'plain', state.close));
    status.textContent = '等待电脑读取项目文件…';
    panel.replaceChildren(bar, status);
    let received = false;
    try {
      const original = await fetchAttachment(mid, ref, file, state, status);
      if (reading !== state) return;
      received = true;
      state.file = original;
      status.textContent = pdf ? '正在排版 PDF…' : '正在打开图片…';
      const visual = pdf ? await loadPDF(original, state) : await readPicture(original);
      if (reading !== state) return;
      state.graphic = visual;
      const info = pdf ? 'PDF · ' + state.pdf.numPages + ' 页' :
        file.type.split('/')[1].toUpperCase() + ' · ' + visual.naturalWidth + ' × ' + visual.naturalHeight;
      state.info = info + ' · ' + byteSize(original.size);
      const open = () => openViewer(state);
      bar.replaceChildren(name, button('收起', 'plain', state.close), mediaButton('expand', '全屏', open));
      const preview = button('', 'media-preview', open);
      preview.setAttribute('aria-label', '全屏查看' + (label || file.name));
      preview.append(visual);
      const footer = element('span', 'media-bottom', '');
      footer.append(element('span', '', state.info), mediaButton('expand', pdf ? '阅读全文' : '查看原图', open));
      const source = thread?.info || items.find(i => i.id === mid);
      if (source) footer.append(mediaButton('storage','离线保存',() => saveOffline({
        kind:pdf ? 'PDF' : '图片',id:[mid,ref],title:original.name,type:original.type,
        group:projectPath(source),
      },original)));
      panel.replaceChildren(bar, preview, footer);
    } catch (err) {
      if (reading !== state) return;
      state.close();
      if (err.status === 401) {
        clearLogin();
        return show('请重新登录。');
      }
      status.textContent = state.locked ? '暂不支持加密 PDF，请在电脑查看。' :
        received ? '预览失败，请检查文件是否完整或更换浏览器。' :
        err.status || err instanceof AttachmentIssue ? err.message :
        state.downloading ? '下载中断，请检查手机网络后重试。' : '附件请求中断，请检查网络后重试。';
      panel.append(status);
      if (!received && !err.status)
        bar.replaceChildren(name, mediaButton('refresh', '重试', request), button('收起', 'plain', reset));
      if (received && pdf)
        bar.replaceChildren(name, mediaButton('save', '保存 PDF', () => saveFile(state.file, false, status)),
          button('收起', 'plain', reset));
    }
  }
  reset();
  return panel;
}

// One modal surface for vector diagrams, saved plots and the current PDF page.
// Pan in screen coordinates. Scaling about the gesture midpoint keeps the same
// data point underneath the user's fingertips, even after a previous pan.
function openViewer(state) {
  fullscreen?.close();
  const dialog = element('dialog', 'media-viewer', '');
  dialog.setAttribute('aria-label', state.title);
  const header = element('div', 'viewer-head', '');
  const title = element('div', '', '');
  const subtitle = element('small', '', state.info || 'Mermaid');
  title.append(element('strong', '', state.title), subtitle);
  const status = element('div', 'viewer-status', '');
  status.setAttribute('role', 'status');
  const space = element('div', 'viewer-space', '');
  const surface = element('div', 'viewer-surface', '');
  const overview = element('div', 'viewer-map', '');
  const marker = element('div', '', '');
  overview.setAttribute('aria-hidden', 'true');
  overview.hidden = true;
  space.append(surface, overview, status);
  const controls = element('div', 'viewer-controls', '');
  const zoom = element('div', 'viewer-zoom', '');
  const level = element('b', '', '100%');
  const points = new Map();
  let ratio = 1, width = 0, height = 0, x = 0, y = 0, scale = 1;
  let page = 1, rendering = false, file = state.file;
  const clamp = (n, max) => Math.min(max, Math.max(-max, n));
  const active = { owner: state.owner, close: () => dialog.close() };
  fullscreen = active;
  function draw() {
    x = clamp(x, Math.max(0, (width * scale - space.clientWidth) / 2));
    y = clamp(y, Math.max(0, (height * scale - space.clientHeight) / 2));
    surface.style.transform = 'translate(' + x + 'px,' + y + 'px) scale(' + scale + ')';
    level.textContent = Math.round(100 * scale) + '%';
    minus.disabled = scale <= 1;
    plus.disabled = !surface.firstChild || scale >= 6;
    space.classList.toggle('magnified', scale > 1);
    overview.hidden = scale <= 1 || !width || !height;
    if (!overview.hidden) {
      const w = Math.min(1, space.clientWidth / (width * scale));
      const h = Math.min(1, space.clientHeight / (height * scale));
      marker.style.width = (100 * w) + '%';
      marker.style.height = (100 * h) + '%';
      marker.style.left = (100 * ((1 - w) / 2 - x / (width * scale))) + '%';
      marker.style.top = (100 * ((1 - h) / 2 - y / (height * scale))) + '%';
    }
  }
  function fit() {
    width = Math.min(space.clientWidth, space.clientHeight * ratio);
    height = width / ratio;
    surface.style.width = width + 'px';
    surface.style.height = height + 'px';
    points.clear();
    x = y = 0;
    scale = 1;
    draw();
  }
  function magnify(value, px = 0, py = 0, dx = 0, dy = 0) {
    if (!surface.firstChild) return;
    const next = Math.max(1, Math.min(6, value));
    x = px + dx + (x - px) * next / scale;
    y = py + dy + (y - py) * next / scale;
    scale = next;
    draw();
  }
  function cursor() {
    const [a, b = a] = points.values();
    const rect = space.getBoundingClientRect();
    return {
      x: (a.clientX + b.clientX - rect.left - rect.right) / 2,
      y: (a.clientY + b.clientY - rect.top - rect.bottom) / 2,
      distance: Math.max(1, Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY)),
    };
  }
  space.onpointerdown = (e) => {
    if (points.size >= 2 || e.button !== 0) return;
    points.set(e.pointerId, e);
    space.setPointerCapture(e.pointerId);
  };
  space.onpointermove = (e) => {
    if (!points.has(e.pointerId)) return;
    const start = cursor();
    points.set(e.pointerId, e);
    const end = cursor();
    magnify(scale * end.distance / start.distance, start.x, start.y, end.x - start.x, end.y - start.y);
  };
  space.onpointerup = space.onpointercancel = space.onlostpointercapture =
    (e) => points.delete(e.pointerId);
  space.ondblclick = () => scale > 1 ? fit() : magnify(2);
  const dismiss = mediaButton('close', '', () => active.close());
  dismiss.setAttribute('aria-label', '关闭全屏');
  const share = mediaButton('share', '', () => saveFile(file, true, status));
  share.setAttribute('aria-label', '分享文件');
  const save = mediaButton('save', '保存', () => saveFile(file, false, status));
  save.disabled = !file;
  share.hidden = !file || !canShare(file);
  header.append(dismiss, title, share);
  const minus = mediaButton('minus', '', () => magnify(scale / 1.5));
  const plus = mediaButton('plus', '', () => magnify(scale * 1.5));
  minus.setAttribute('aria-label', '缩小');
  plus.setAttribute('aria-label', '放大');
  zoom.append(minus, level, plus);
  controls.append(mediaButton('fit', '适应屏幕', fit), zoom, save);
  dialog.append(header, space);
  function showGraphic(graphic, aspect) {
    ratio = aspect;
    surface.replaceChildren(graphic);
    const small = document.createElement('canvas');
    small.width = Math.max(1, Math.round(Math.min(180, 180 * aspect)));
    small.height = Math.max(1, Math.round(Math.min(180, 180 / aspect)));
    // The on-screen overview is intentionally tiny, even for very large originals.
    if (graphic instanceof SVGElement) {
      overview.replaceChildren(graphic.cloneNode(true), marker);
    } else {
      small.getContext('2d').drawImage(state.pdf ? graphic : state.graphic, 0, 0, small.width, small.height);
      overview.replaceChildren(small, marker);
    }
    overview.style.width = (small.width / 2) + 'px';
    overview.style.height = (small.height / 2) + 'px';
    fit();
  }
  async function turnPage(number) {
    if (rendering || number < 1 || number > state.pdf.numPages) return;
    rendering = true;
    prev.disabled = next.disabled = true;
    status.textContent = '正在绘制第 ' + number + ' 页…';
    try {
      const pdfPage = await state.pdf.getPage(number);
      if (fullscreen !== active) return;
      const canvas = await pdfCanvas(pdfPage, Math.max(1800, space.clientWidth * 4), 6000000);
      if (fullscreen !== active) return;
      showGraphic(canvas, canvas.width / canvas.height);
      status.textContent = '';
    } catch {
      if (fullscreen !== active) return;
      // A broken page must not strand the reader or leave another page under its number.
      surface.replaceChildren();
      overview.replaceChildren();
      fit();
      status.textContent = '第 ' + number + ' 页无法显示，可翻页或保存 PDF。';
    } finally {
      rendering = false;
      page = number;
      current.textContent = page + ' / ' + state.pdf.numPages;
      prev.disabled = page <= 1;
      next.disabled = page >= state.pdf.numPages;
    }
  }
  const prev = mediaButton('prev', '上一页', () => turnPage(page - 1));
  const next = mediaButton('next', '下一页', () => turnPage(page + 1));
  const current = element('span', '', '');
  if (state.pdf) {
    const pager = element('div', 'viewer-pages', '');
    pager.append(prev, current, next);
    dialog.append(pager);
  }
  dialog.append(controls);
  const resize = new ResizeObserver(fit);
  function dispose() {
    if (fullscreen === active) fullscreen = null;
    resize.disconnect();
    dialog.remove();
    if (!fullscreen) document.documentElement.classList.remove('reading-media');
  }
  dialog.onclose = dispose;
  active.close = () => {
    dialog.close();
    dispose();
  };
  document.body.append(dialog);
  document.documentElement.classList.add('reading-media');
  dialog.showModal();
  resize.observe(space);
  const graphic = state.graphic;
  if (state.pdf) {
    const clone = document.createElement('canvas');
    clone.width = graphic.width;
    clone.height = graphic.height;
    clone.getContext('2d').drawImage(graphic, 0, 0);
    showGraphic(clone, clone.width / clone.height);
    turnPage(1);
  } else if (file) {
    showGraphic(graphic.cloneNode(), graphic.naturalWidth / graphic.naturalHeight);
  } else {
    const box = graphic.viewBox.baseVal;
    showGraphic(graphic.cloneNode(true), box.width / box.height);
    diagramFile(graphic).then((png) => {
      file = png;
      save.disabled = false;
      share.hidden = !canShare(file);
    }).catch(() => {
      status.textContent = '当前浏览器无法导出流程图，可复制源码。';
    });
  }
}

// Events are plain user-facing summaries. Do not pass them to Markdown or
// create file requests from progress text. Preserve disclosure state on refresh.
function progressPanel(events, live, open = live) {
  const details = element('details', 'run-progress', '');
  details.open = open;
  const head = element('summary', '', '');
  head.append(icon('list'), element('strong', '', '运行过程'),
    element('small', '', events.length + ' 条记录'), icon('down'));
  details.append(head);
  const list = element('ol', '', '');
  for (const event of events) {
    const tool = event.kind === 'tool';
    const step = element('li', tool ? 'tool-step' : '', '');
    const date = new Date(event.created_at * 1000);
    const time = date.toLocaleTimeString('zh-CN', {
      hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
    });
    const mark = element('span', 'step-icon', '');
    mark.append(icon(tool ? 'shell' : 'chat'));
    const at = element('time', '', time);
    if (Number.isFinite(date.getTime())) at.dateTime = date.toISOString();
    step.append(mark, at, element('div', '', event.text));
    list.append(step);
  }
  details.append(list);
  if (live) details.classList.add('active');
  return details;
}
function currentProgress(container, active) {
  const previous = container.querySelector('.live-progress');
  const entries = active.progress;
  if (!entries?.length) {
    previous?.remove();
    return false;
  }
  const key = JSON.stringify(entries);
  const identity = [active.info?.started_at, active.info?.desktop_live?.id,
    active.pending?.id, items[0]?.followup?.id].join('.');
  if (previous && previous.identity === identity && previous.events === key) return false;
  const block = element('section', 'turn live-progress', '');
  const label = element('div', 'author', '');
  const mark = new Image();
  mark.src = '/icon.svg';
  mark.alt = '';
  label.append(mark, element('b', '', 'Codex'));
  const expanded = previous?.identity === identity ? previous.querySelector('details').open : true;
  block.append(label, progressPanel(entries, true, expanded));
  block.events = key;
  block.identity = identity;
  if (previous) previous.remove();
  container.append(block);
  return expanded;
}

function markdown(raw, message) {
  const out = element('div', 'markdown', '');
  const lines = raw.replace(/\r\n?/g, '\n').split('\n');
  const lists = [];
  let budget = 2500;
  let formulas = 100;
  let diagrams = 8;
  let references = 64;
  const files = message?.category === 'stop' && !message.history && message.project && message.session;
  function plain(node, text) {
    if (!files || references <= 0 || !text.includes('](')) return node.append(text);
    const local = /(?<![\\\x60])!?\[([^\[\]\x60]{0,256})\]\( *(?:<([^<>\x60]{1,1024})>|([^()<>\s\x60]{1,1024}))(?: +"[^"\x60]{0,256}")? *\)/g;
    let start = 0;
    for (const match of text.matchAll(local)) {
      const ref = match[2] || match[3];
      const file = localReference(ref);
      if (!file) continue;
      node.append(text.slice(start, match.index), attachmentCard(message.id, ref, match[1], file));
      start = match.index + match[0].length;
      if (--references <= 0) break;
    }
    node.append(text.slice(start));
  }
  function equation(raw, standalone = false) {
    const open = raw.startsWith('$') && !raw.startsWith('$$') ? '$' : raw.slice(0, 2);
    const display = open === '$$' || open === '\\[';
    const fallback = () => element(standalone ? 'p' : 'span', 'math-source', raw);
    if (--formulas < 0 || budget <= 0) return fallback();
    const tex = raw.slice(open.length, -open.length).trim();
    if (!window.katex && clientScript) {
      const source = fallback();
      loadMath().then(() => {
        if (!source.isConnected || budget <= 0) return;
        const result = nativeMath(tex, display);
        if (!result) return;
        budget -= result.cost;
        const box = element(standalone ? 'div' : 'span', display ? 'math-display' : 'math-inline', '');
        box.append(result.math);
        source.replaceWith(box);
      }).catch(() => {}); // Plain source remains readable offline.
      return source;
    }
    const result = nativeMath(tex, display);
    if (!result) return fallback();
    budget -= result.cost;
    const box = element(standalone ? 'div' : 'span', display ? 'math-display' : 'math-inline', '');
    box.append(result.math);
    return box;
  }
  function inline(node, text) {
    let pos = 0;
    for (const { start, end, kind, value } of markdownSpans(text)) {
      if (--budget < 0) break;
      plain(node, text.slice(pos, start));
      if (kind === 'code') node.append(element('code', '', value));
      else if (kind === 'bold') node.append(inline(element('strong', '', ''), value));
      else if (kind === 'math') node.append(equation(value));
      else node.append(value);
      pos = end;
    }
    plain(node, text.slice(pos));
    return node;
  }
  function cells(line) {
    const text = line.trim();
    const values = [];
    let start = 0;
    for (const { start: pipe } of markdownSpans(text, true)) {
      if (pipe > 0) values.push(text.slice(start, pipe).trim());
      if (values.length > 24) return [];
      start = pipe + 1;
    }
    if (start < text.length) values.push(text.slice(start).trim());
    return values;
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
    const display = displayAt(lines, i);
    if (display) {
      out.append(equation(display.raw, true));
      i = display.last;
      continue;
    }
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
      const flow = /^mermaid$/i.test(block[2].trim()) && i < lines.length && diagrams-- > 0;
      out.append(flow ? diagramBlock(text, container) : container);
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
async function api(path, data, view) {
  if (data && navigator.onLine === false)
    throw Object.assign(new Error('当前离线，未提交。请联网核对后再操作。'),{status:503});
  const headers = { Authorization: 'Bearer ' + token };
  if (view) headers['X-AgentNote-View'] = 'v1;' + view.tag + ';' + [...view.texts.keys()].join(',');
  if (data) headers['Content-Type'] = 'application/json';
  const inboxRead = !data && (path === 'inbox' || path.startsWith('inbox?'));
  const signal = AbortSignal.timeout(inboxRead ? 45000 : 15000);
  const first = view?.onReady && path === 'inbox?catalog=1' && window.agentNoteFirstRead?.(token);
  if (view?.onReady) delete window.agentNoteFirstRead;
  const response = (first && await first) || await fetch('/api/' + path, {
    method: data ? 'POST' : 'GET',
    body: data ? JSON.stringify(data) : undefined,
    headers,
    cache: 'no-store',
    redirect: 'error',
    signal,
  });
  if (view?.onReady && response.status === 200) view.onReady();
  const result = await response.json().catch(() => {
    // The request can time out after headers have arrived.
    if (signal.aborted) throw signal.reason;
    return null;
  });
  if (response.ok && result === null) throw new Error('服务响应异常');
  if (response.ok && view) {
    if (result.unchanged && (!view.tag || result.view_tag !== view.tag))
      throw new Error('同步状态已变化，请刷新。');
    for (const row of result.items || []) {
      if (!row.text_tag || Object.hasOwn(row, 'full_text')) continue;
      const known = view.texts.get(row.text_tag);
      if (!known || known.id !== row.id) throw new Error('请刷新对话。');
      row.full_text = known.full_text;
    }
  }
  if (response.ok) {
    if (['erase','delete_project','remove_favorite'].includes(data?.action)) hotPages.clear();
    return result;
  }
  const instructions = {
    401:
      data?.action === 'exchange'
        ? '邀请码或配对码无效、已使用或已过期。'
        : '手机端令牌无效，请重新登录。',
    403: '服务拒绝了访问，请检查服务器与网络规则。',
    429: '请求过于频繁，请稍后重试。',
  };
  if (path === 'test-push' && response.status === 404)
    instructions[404] = pushInventory ? '订阅已失效，请修复本机订阅。' : '服务器找不到本机订阅。请先取消本机订阅，再重新订阅。';
  if (path === 'media' || data?.action === 'media_request') {
    const hint = attachmentError(response.status, result);
    if (hint && response.status !== 401) instructions[response.status] = hint;
  }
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
      show(err.status ? err.message : '未确认发送结果，请先刷新通知中心。');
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
function conversationKey(item, steering = false, targetId = steering ? item.followup?.id : null) {
  const target = [
    item.id,
    item.device,
    item.session,
    item.project,
    permissionMode(item),
    item.key_id,
  ];
  // An activity ID identifies a desktop turn, not a mobile follow-up.
  if (item.desktopRun) return 'desktop:' + JSON.stringify([...target, deviceId(item)]);
  if (targetId) target.push(targetId);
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

// Encrypted project-file transport. The one-time code is entered out of band.
// After pairing, only a non-exportable per-browser key lives in IndexedDB,
// and only with a remembered phone login. No secrets in URLs, CacheStorage
// or the server's project catalog. The web origin must serve trusted JS.
let fileActions = false;
const fileKeys = new Map(), fileKeyReads = new Map(), fileCalls = new Set();
const fileWaiters = [];
let fileSlots = 0;
const FILE_BLOCK_BYTES = 22 * 1024, FILE_WIRE_LIMIT = 12 * 1024 * 1024 + 28;

function fileTransportError(message = '文件授权已失效，请在电脑端核对目录并重新配对。', status = 403) {
  return Object.assign(new Error(message), {status});
}

async function fileClient(project) {
  const auth = token;
  if (!auth || !crypto.subtle || !window.isSecureContext)
    throw fileTransportError('请登录并通过可信的 HTTPS 地址打开项目。');
  const device = project.device || 'owner', source = project.source || '', name = project.project;
  if (!name || !source) throw fileTransportError('请先选择设备和项目。');
  const credential = await fingerprint(utf8.encode('agentnote:file:' + auth));
  const keyId = 'files:' + await fingerprint(utf8.encode(JSON.stringify(
    [credential, device, device === 'owner' ? source : '', name]
  )));
  if (token !== auth) throw fileTransportError();
  return {auth, credential, keyId, device, source, project:name};
}

async function fileConnection(client) {
  const {auth,keyId} = client;
  if (auth !== token) return;
  if (fileKeys.has(keyId)) return fileKeys.get(keyId);
  if (savedLogin('localStorage') !== auth) return;
  // A new window resolves its file route and turn cards together. IndexedDB
  // clones each read, so share one record to preserve in-flight slot identity.
  if (fileKeyReads.has(keyId)) return fileKeyReads.get(keyId);
  const pending = keyTransaction(store => store.get(keyId)).then(record => {
    if (fileKeyReads.get(keyId) !== pending || token !== auth || savedLogin('localStorage') !== auth)
      return;
    if (record?.key?.type === 'secret' && record.key.extractable === false &&
        record.key.algorithm.name === 'HKDF' && /^[0-9a-f]{32}$/.test(record.peer)) {
      fileKeys.set(keyId, record);
      return record;
    }
  });
  fileKeyReads.set(keyId, pending);
  try { return await pending; }
  finally { if (fileKeyReads.get(keyId) === pending) fileKeyReads.delete(keyId); }
}

async function filesPaired(project) {
  try { return !!await fileConnection(await fileClient(project)); }
  catch { return false; }
}

async function fileNamespace(project) {
  const client = await fileClient(project);
  const record = await fileConnection(client);
  return record ? await fingerprint(utf8.encode(client.keyId + record.peer)) : '';
}

function stopFileCalls(keyId) {
  for (const call of fileCalls)
    if (!keyId || call.keyId === keyId) call.control.abort();
  if (keyId) {
    fileKeyReads.delete(keyId);
    fileKeys.delete(keyId);
  } else {
    fileKeyReads.clear();
    fileActions = false;
    fileKeys.clear();
  }
}

async function forgetFiles(project) {
  const {keyId} = await fileClient(project);
  stopFileCalls(keyId);
  refreshTurnFiles();
  await keyTransaction(store => store.delete(keyId));
}

function fileImport(bytes) {
  return crypto.subtle.importKey('raw', bytes, 'HKDF', false, ['deriveKey']);
}

function fileHexBytes(value) {
  return Uint8Array.from(value.match(/../g), part => parseInt(part, 16));
}

async function fileCipher(client, slot, id, direction) {
  const aad = utf8.encode(JSON.stringify(['agentnote.files.v1',direction,id,
    client.credential,client.device,client.project]));
  const key = await crypto.subtle.deriveKey({
    name:'HKDF', hash:'SHA-256', salt:fileHexBytes(slot.peer), info:aad,
  }, slot.key, {name:'AES-GCM',length:256}, false, [direction==='request'?'encrypt':'decrypt']);
  return {key, aad};
}

async function pairFiles(project, code, options = {}) {
  const client = await fileClient(project);
  code = code.trim();
  if (!/^anf_[0-9a-f]{96}$/.test(code))
    throw fileTransportError('请使用电脑端生成的 anf_ 文件配对码。', 422);
  const peer = code.slice(4,36);
  const bootstrap = {peer,key:await fileImport(fileHexBytes(code.slice(36)))};
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  const session = {peer,key:await fileImport(bytes)};
  const result = await runFileCall(client,bootstrap,{op:'status'},options,session,hex(bytes));
  if (client.auth !== token || options.signal?.aborted) throw fileTransportError();
  fileKeyReads.delete(client.keyId);
  fileKeys.set(client.keyId, session);
  if (savedLogin('localStorage') === client.auth) {
    const saved = await keyTransaction(store => store.put(session,client.keyId));
    if (saved !== client.keyId) return {...result,temporaryPair:true};
  }
  return result;
}

async function fileRPC(project, payload, options = {}) {
  const client = await fileClient(project);
  const session = await fileConnection(client);
  if (!session) throw fileTransportError();
  return runFileCall(client,session,payload,options);
}

async function fileLanes(total, action) {
  let index = 0;
  const count = Math.ceil(total / FILE_BLOCK_BYTES);
  async function lane() {
    while (index < count) {
      const i = index++, start = i * FILE_BLOCK_BYTES;
      await action(i,start,Math.min(total,start+FILE_BLOCK_BYTES));
    }
  }
  await Promise.all(Array.from({length:Math.min(count,3)},lane));
}

async function runFileCall(client, slot, payload, options, destination=slot, enroll) {
  const {signal,onProgress} = options;
  const id = crypto.randomUUID(), control = new AbortController();
  const call = {control,keyId:client.keyId};
  const cancel = () => control.abort();
  const check = () => {
    if (control.signal.aborted || token !== client.auth || signal?.aborted ||
        (!enroll && fileKeys.get(client.keyId) !== slot))
      throw new DOMException('文件请求已取消。','AbortError');
  };
  const send = async (action, extra={}) => {
    check();
    const deadline = setTimeout(() => control.abort(fileTransportError(
      '分片传输超时，请检查网络并核对原目录。',408)), 20000);
    try {
      const response = await fetch('/api/preferences', {
        method:'POST', cache:'no-store',redirect:'error',
        signal:control.signal,
        headers:{Authorization:'Bearer '+client.auth,'Content-Type':'application/json'},
        body:JSON.stringify({action,id,...extra}),
      });
      const result = await response.json().catch(() => null);
      if (control.signal.aborted) throw control.signal.reason;
      check();
      if (!response.ok || !result) {
        if (response.status===403) throw fileTransportError();
        throw fileTransportError(({401:'手机登录已失效，请重新登录。',404:'文件请求已过期，请重新发起。',
          409:'文件传输已中断，请核对结果。',410:'电脑未响应，请核对桥接、配对码和项目授权。',
          422:'请确认云端和电脑已升级并开启文件访问。',429:'传输较多，请稍后再试。'
        })[response.status] || '文件请求失败，请检查网络。', response.status);
      }
      return result;
    } finally { clearTimeout(deadline); }
  };
  const progress = (n,total) => {
    if (total > FILE_BLOCK_BYTES) onProgress?.(n,total);
  };
  let opened = false, admitted = false;
  fileCalls.add(call);
  signal?.addEventListener('abort', cancel, {once:true});
  try {
    check();
    if (fileSlots >= 2) {
      await new Promise((resolve,reject) => {
        const abort = () => {
          const i = fileWaiters.indexOf(next);
          if (i >= 0) fileWaiters.splice(i,1);
          reject(control.signal.reason);
        };
        const next = () => {
          control.signal.removeEventListener('abort',abort);
          resolve();
        };
        control.signal.addEventListener('abort',abort,{once:true});
        fileWaiters.push(next);
      });
    } else fileSlots++;
    admitted = true;
    check();
    const plain = utf8.encode(JSON.stringify({time:Math.floor(Date.now()/1000),payload,enroll}));
    if (plain.length+28 > FILE_WIRE_LIMIT) throw fileTransportError('传输内容超出上限。',413);
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const request = await fileCipher(client,slot,id,'request');
    const body = await crypto.subtle.encrypt({name:'AES-GCM',iv,additionalData:request.aad},
      request.key,plain);
    const bytes = new Uint8Array(12 + body.byteLength);
    bytes.set(iv); bytes.set(new Uint8Array(body),12);
    opened = true;
    await send('file_open',{device:client.device,source:client.source,project:client.project,
      peer:slot.peer,size:bytes.length});
    let done = 0;
    await fileLanes(bytes.length,async (index,start,end) => {
      const data = btoa(String.fromCharCode(...bytes.subarray(start,end)));
      await send('file_put',{index,size:bytes.length,data});
      progress(done += end-start,bytes.length);
    });
    let size, wait = 160;
    while (true) {
      await new Promise(resolve => setTimeout(resolve,wait));
      const state = await send('file_status');
      if (state.state==='ready') { size = state.size; break; }
      if (state.state==='outgoing')
        progress(state.parts*FILE_BLOCK_BYTES,2*state.size);
      wait = Math.min(wait+125,850);
    }
    if (!Number.isInteger(size) || size<29 || size>FILE_WIRE_LIMIT)
      throw fileTransportError('文件响应长度异常。',422);
    const wire = new Uint8Array(size);
    done = 0;
    await fileLanes(size, async(index,start,end) => {
      const part = await send('file_get',{index});
      const data = Uint8Array.from(atob(part.data),c => c.charCodeAt(0));
      if (data.length!==end-start) throw fileTransportError('传输不完整，请重试。',422);
      wire.set(data,start);
      progress(size+(done+=data.length),2*size);
    });
    opened = false;
    const response = await fileCipher(client,destination,id,'response');
    let result;
    try {
      const data = await crypto.subtle.decrypt({
        name:'AES-GCM',iv:wire.subarray(0,12),additionalData:response.aad,
      },response.key,wire.subarray(12));
      result = JSON.parse(new TextDecoder('utf-8',{fatal:true}).decode(data));
    } catch { throw fileTransportError('文件响应未通过完整性验证，已丢弃。',422); }
    check();
    if (result.error) throw fileTransportError(result.error,409);
    return result.value;
  } finally {
    cancel();
    signal?.removeEventListener('abort', cancel);
    fileCalls.delete(call);
    // The transaction may have already committed. A cancellation discards
    // pending bytes, it does not promise to roll back completed writes.
    if (opened && token === client.auth) {
      try { await api('preferences',{action:'file_cancel',id}); } catch {}
    }
    if (admitted) {
      if (fileWaiters.length) fileWaiters.shift()();
      else fileSlots--;
    }
  }
}

function projectVerifier(item, form, update, feedback = show, separate = false) {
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
  const current = () => token === auth && form.isConnected;
  // Verifying a compose form only unlocks its send action. Existing single
  // decision sheets (approval, stop, retry) continue to verify in context.
  let action, dialog, generation = 0;
  if (separate) {
    dialog = controlSheet('验证项目', 'verify-sheet');
    const heading = element('div', 'control-title', '');
    const error = element('p', 'control-warning', '');
    error.setAttribute('role', 'alert');
    const cancel = button('取消', 'plain', () => dialog.close());
    const confirm = button('验证', 'plain verify-apply', async () => {
      if (confirm.disabled) return;
      const attempt = ++generation;
      confirm.disabled = true;
      error.textContent = '';
      try {
        if (!(await verify(attempt))) return;
        if (!current() || !dialog.open || attempt !== generation) return;
        dialog.close();
        action.hidden = true;
        update();
        form.querySelector('textarea')?.focus({ preventScroll: true });
      } catch {
        if (current()) error.textContent = '无法验证。请检查浏览器是否支持安全验证。';
      } finally {
        confirm.disabled = false;
      }
    });
    feedback = (message) => { error.textContent = message; };
    action = button('验证项目并继续', 'verify-open', () => {
      if (!current()) return;
      error.textContent = '';
      code.removeAttribute('aria-invalid');
      openControlSheet(dialog, action);
      code.focus({ preventScroll: true });
    });
    action.hidden = true;
    action.setAttribute('aria-haspopup', 'dialog');
    heading.append(cancel, element('b', '', '验证项目'), confirm);
    dialog.append(heading, element('b', '', projectPath(item)),
      element('p', 'control-info', item.id === 'new' && item.access === 'readonly'
        ? '只读访问。验证后回到草稿，仍需确认发送。'
        : '继承电脑权限，可按授权写入或联网。验证后回到草稿，仍需确认发送。'),
      box, error);
    dialog.onclose = () => { generation++; code.value = ''; };
    code.onkeydown = (e) => {
      if (e.key === 'Enter' && !e.isComposing) {
        e.preventDefault();
        confirm.click();
      }
    };
    form.append(dialog);
  } else form.append(box);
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
      if (separate) {
        action.hidden = false;
        dialog.querySelector('.verify-apply').disabled = true;
        update();
      }
      hint.textContent = '需要支持安全验证的浏览器，请用 HTTPS 重新打开。';
      return;
    }
    if (!projectKeys.has(cacheKey) && savedLogin('localStorage') === auth) {
      persistentId = await fingerprint(utf8.encode(cacheKey));
      if (!current()) return;
      const cached = await keyTransaction((store) => store.get(persistentId));
      if (!current()) return;
      if (cached instanceof CryptoKey && !cached.extractable && cached.algorithm.name === 'HMAC')
        projectKeys.set(cacheKey, cached);
    }
    box.hidden = projectKeys.has(cacheKey);
    if (separate) action.hidden = box.hidden;
    loaded = true;
    update();
  }
  async function verify(attempt) {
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
        feedback('验证码与此项目不匹配，未发送。请在电脑上核对。');
        return false;
      }
      key = await crypto.subtle.importKey('raw', bytes, { name: 'HMAC', hash: 'SHA-256' }, false, [
        'sign',
      ]);
      if (!current() || (separate && (!dialog.open || generation !== attempt))) return false;
      code.value = '';
      box.hidden = true;
      projectKeys.set(cacheKey, key);
      if (persistentId) keyTransaction((store) => store.put(key, persistentId));
    }
    return key;
  }
  async function sign(request) {
    const key = separate ? projectKeys.get(cacheKey) : await verify();
    if (!key || !current()) return false;
    const fields = request.action === 'interrupt'
      ? ['agentnote.interrupt.v1', request.id, request.ticket, item.interrupt.kind,
          item.interrupt.target, item.session, item.project]
      : request.action === 'approval_decide'
      ? approvalFields(item, request.decision)
      : request.action === 'create'
        ? [
            'agentnote.create.v1',
            request.id,
            request.project,
            request.epoch,
            request.access,
            request.model || '',
            request.effort || '',
            request.text,
          ]
        : [
            request.model ? 'agentnote.inherit.v2' : 'agentnote.inherit.v1',
            request.action,
            request.id,
            item.id,
            item.session,
            request.running_id || '',
            request.text,
            ...(request.model
              ? [request.continue_after || '', request.model, request.effort || '']
              : request.continue_after ? [request.continue_after] : []),
          ];
    const payload = JSON.stringify(fields);
    request.proof = hex(await crypto.subtle.sign('HMAC', key, utf8.encode(payload)));
    return current();
  }
  return {
    open, action,
    close: () => {
      if (dialog?.open) dialog.close();
      code.value = '';
    },
    ready: () => loaded && (projectKeys.has(cacheKey) || (!separate && !!code.value.trim())),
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
      show(changes.archived ? '已移至归档' : '已移回通知中心');
      await sync();
    } else {
      updateCatalogRead(item, changes.read);
      const current = items.find((x) => x.id === item.id);
      viewTag = sidebarTag = '';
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
      full.replaceChildren(markdown(data.full_text, data));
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
// A response can reach a different instance of the same form after navigation.
// Match both the conversation and the exact target turn, including a failed one.
function updateReply(item, key, accepted = null, hint = '') {
  if (accepted) {
    if (fileText(key,drafts.get(key)?.trim()) === accepted.text) {
      drafts.delete(key);
      if (filesFor(key).length) setFileDraft(key,[]);
    }
    retryIds.delete(key);
    modelChoices.delete(key);
    persistDraft(key);
  }
  $('continue-' + item.id)?.dispatchEvent(
    new CustomEvent('submission', { detail: { key, accepted, hint } }),
  );
}
const effortLabels = {
  none: '无', minimal: '最低', low: '低', medium: '中', high: '高', xhigh: '极高', max: '最高', ultra: '超高',
};
function modelLabel(model, effort) {
  return model + (effort ? ' · 推理强度 ' + effortLabels[effort] : '');
}
// A dialog keeps the unconfirmed choice local. The form only sees "完成".
function controlSheet(label, css) {
  const sheet = element('dialog', 'control-sheet ' + css, '');
  sheet.setAttribute('aria-label', label);
  sheet.onclick = (e) => {
    if (e.target !== sheet) return;
    const box = sheet.getBoundingClientRect();
    if (e.clientX < box.left || e.clientX > box.right || e.clientY < box.top || e.clientY > box.bottom)
      sheet.close();
  };
  return sheet;
}
function openControlSheet(sheet, trigger) {
  if (sheet.open) return;
  sheet.showModal();
  sheet.scrollTop = 0;
  // Use a bottom sheet for narrow or short windows, including iPad split view.
  function place() {
    const anchor = trigger.getBoundingClientRect();
    const w = sheet.offsetWidth, h = sheet.offsetHeight;
    const above = anchor.top - h - 6;
    sheet.style.setProperty('--panel-x', Math.max(12, Math.min(anchor.left, innerWidth - w - 12)) + 'px');
    sheet.style.setProperty('--panel-y', Math.max(12, Math.min(above > 12 ? above : anchor.bottom + 6,
      innerHeight - h - 12)) + 'px');
  }
  place();
  // Live sync may detach a whole composer without firing dialog.close.
  const resize = new ResizeObserver(() => {
    if (!sheet.isConnected || !sheet.open) resize.disconnect();
    else place();
  });
  resize.observe(sheet);
  resize.observe(document.documentElement);
  sheet.addEventListener('close', () => resize.disconnect(), { once: true });
}
function modelControls(prefix, models, commit) {
  const controls = element('fieldset', 'model-controls', '');
  const start = prefix === 'start';
  const defaultName = start ? '电脑默认' : '沿用原会话';
  function field(name) {
    const input = element('input', '', '');
    input.type = 'hidden';
    input.id = prefix + name;
    controls.append(input);
    return input;
  }
  const model = field('Model'), effort = field('Effort');
  const trigger = button('', 'model-trigger', open);
  trigger.id = prefix + 'ModelButton';
  trigger.setAttribute('aria-haspopup', 'dialog');
  const name = element('span', 'model-name', '');
  const chip = element('span', 'model-chip', '');
  chip.append(name, icon('down'));
  trigger.append(chip);
  controls.append(trigger);
  const dialog = controlSheet('选择模型和推理强度', 'model-menu');
  controls.append(dialog);
  const levels = (value) => models.find((m) => m.model === value)?.efforts || [];
  function restore(saved) {
    model.value = saved?.model || '';
    effort.value = saved?.effort || '';
    const invalid = (model.value && !models.some((m) => m.model === model.value)) ||
      (effort.value && !levels(model.value).includes(effort.value));
    model.disabled = !models.length;
    effort.disabled = !levels(model.value).length;
    name.textContent = invalid ? '暂不可用，请重新选择' :
      (model.value || defaultName) + (effort.value ? ' / ' + (effortLabels[effort.value] || effort.value) : '');
    trigger.title = invalid ? modelLabel(model.value, effort.value) + ' 暂不可用，请重新选择' : name.textContent;
    trigger.setAttribute('aria-label', '模型，' + trigger.title);
    trigger.classList.toggle('invalid-model', !!invalid);
    trigger.disabled = !models.length && !invalid;
    controls.hidden = !start && !models.length && !invalid;
    return !!invalid;
  }
  function open() {
    const unknown = !!model.value && !models.some((m) => m.model === model.value);
    let choice = unknown ? null : model.value;
    let strength = effort.value;
    const cancel = button('取消', 'plain', () => dialog.close());
    const apply = button('完成', 'plain model-apply', () => {
      if (choice === null || !controls.isConnected || controls.disabled) return;
      dialog.close();
      commit({ model: choice, effort: strength });
      controls.closest('form')?.querySelector('textarea')?.focus({ preventScroll: true });
    });
    const header = element('div', 'control-title', '');
    header.append(cancel, element('b', '', '模型与推理强度'));
    const list = element('div', 'model-list', '');
    list.setAttribute('role', 'group');
    list.setAttribute('aria-label', '可用模型');
    const group = element('div', 'effort-list', '');
    group.setAttribute('role', 'group');
    group.setAttribute('aria-label', '推理强度');
    const warning = element('p', 'control-warning', '');
    warning.setAttribute('role', 'status');
    const hint = element('p', 'control-info', start
      ? '只应用到这次新建的对话。'
      : '下次发送时应用到电脑上的原会话，电脑继续对话时也可能沿用此选择。');
    function paint() {
      apply.disabled = choice === null;
      for (const btn of list.children)
        btn.setAttribute('aria-pressed', String(btn.dataset.value === choice));
      for (const btn of group.querySelectorAll('button'))
        btn.setAttribute('aria-pressed', String(btn.dataset.value === strength));
    }
    function drawEfforts() {
      const supported = levels(choice);
      const reset = strength && !supported.includes(strength);
      if (reset) strength = '';
      group.hidden = !supported.length;
      group.replaceChildren(element('b', '', '推理强度'));
      for (const level of ['', ...supported]) {
        const option = button(level ? effortLabels[level] || level : '默认', 'effort-option', () => {
          strength = level;
          warning.hidden = true;
          paint();
        });
        option.dataset.value = level;
        group.append(option);
      }
      warning.textContent = choice === null ? model.value + ' 暂不可用，请重新选择。' :
        reset
          ? '原推理强度不适用，已改为默认。点「完成」确认或取消更改。'
          : !supported.length ? choice ? '此模型未提供可调整的推理强度。' : '推理强度沿用电脑设置，选择具体模型后可调整。' : '';
      warning.hidden = !warning.textContent;
      paint();
    }
    for (const id of ['', ...models.map((m) => m.model)]) {
      const option = button('', 'model-option', () => {
        choice = id;
        drawEfforts();
      });
      option.dataset.value = id;
      option.append(element('span', '', id || defaultName), icon('check'));
      list.append(option);
    }
    drawEfforts();
    dialog.replaceChildren(header, list, group, warning, hint, apply);
    list.tabIndex = -1;
    dialog.onkeydown = (e) => {
      if (!e.target.matches('.model-option,.effort-option')) return;
      const step = { ArrowUp: -1, ArrowLeft: -1, ArrowRight: 1, ArrowDown: 1 }[e.key];
      if (!step) return;
      e.preventDefault();
      const options = Array.from(e.target.parentElement.querySelectorAll('button'));
      options[(options.indexOf(e.target) + step + options.length) % options.length].focus();
    };
    openControlSheet(dialog, trigger);
    const selected = list.querySelector('[aria-pressed="true"]');
    if (selected) list.scrollTop = Math.max(0,selected.offsetTop-list.offsetTop-list.clientHeight/2);
    (list.querySelector('[aria-pressed="true"]') || list.firstChild).focus();
  }
  return { controls, model, effort, restore };
}
function followupModels(item) {
  const rows = thread?.bridges?.get(deviceId(item)) || [];
  const available = rows.filter((r) => bridgeOnline(r) && r.models?.length);
  const node = available.find((r) => r.sessions[item.session] === 'loaded') ||
    available.find((r) => r.sessions[item.session] === 'saved');
  return node?.models || [];
}
function sameChoice(a, b) {
  return (a?.model || '') === (b?.model || '') && (a?.effort || '') === (b?.effort || '');
}
function followupPicker(item, key, row, update) {
  const models = followupModels(item);
  const { controls, restore } = modelControls('reply', models, (selection) => {
    set(selection);
    persistDraft(key);
    update();
  });
  row.prepend(controls);
  let reselect;
  function set(value) {
    const choice = value?.model
      ? { model: value.model, ...(value.effort ? { effort: value.effort } : {}) }
      : null;
    if (choice) modelChoices.set(key, choice);
    else modelChoices.delete(key);
    reselect = restore(choice);
  }
  set(modelChoices.get(key));
  return { set, controls, invalid: () => reselect };
}
// Conversation file cards are local, encrypted lookups, never links made
// from model text. Visible turns share one round trip to the original node.
const fileCards = new WeakMap(), fileTurns = new Map();
let fileCardTimer, fileCardGeneration = 0;
function turnCard(row) {
  const el = element('div','turn-files','');
  el.hidden = true;
  fileCards.set(el, row);
  queueMicrotask(() => {
    if (!el.isConnected || !fileActions) return;
    // Virtualized cards have no layout when empty. Observe their containing turn.
    const observer = new IntersectionObserver(([state]) => {
      if (!state.isIntersecting && el.isConnected) return;
      observer.disconnect();
      if (el.isConnected) scheduleFiles(el);
    }, {rootMargin:'280px'});
    observer.observe(el.parentNode);
    if (el.parentNode.getBoundingClientRect().top < innerHeight) scheduleFiles(el);
  });
  return el;
}
function scheduleFiles(el) {
  if (!el.isConnected || !token || !fileActions || el.dataset.loading) return;
  el.dataset.loading = 'queued';
  clearTimeout(fileCardTimer);
  fileCardTimer = setTimeout(fetchTurnFiles,65);
}
function refreshTurnFiles() {
  fileCardGeneration++;
  fileTurns.clear();
  for (const el of document.querySelectorAll('.turn-files')) {
    el.replaceChildren();
    el.hidden = true;
    delete el.dataset.loading;
    if (el.isConnected) scheduleFiles(el);
  }
}
async function fetchTurnFiles() {
  const auth = token, generation = fileCardGeneration;
  if (!auth || !fileActions) return;
  const same = () => auth === token && generation === fileCardGeneration;
  const nodes = Array.from(document.querySelectorAll('.turn-files[data-loading="queued"]'));
  if (!nodes.length) return;
  const row = fileCards.get(nodes[0]);
  if (!row) return;
  const batch = nodes.filter(el => sameProject(fileCards.get(el),row)).slice(-16);
  for (const el of batch) el.dataset.loading='busy';
  try {
    if (!await filesPaired(row) || !same()) return;
    const mids = batch.map(el => fileCards.get(el).id);
    const key = id => JSON.stringify([deviceId(row), row.project,id]);
    const missing = mids.filter(id => !(fileTurns.get(key(id))?.until > Date.now()));
    if (missing.length) {
      const {turns} = await fileRPC(row,{op:'turns',mids:missing});
      if (!same()) return;
      for (const id of missing) {
        if (fileTurns.size >= 64) fileTurns.delete(fileTurns.keys().next().value);
        const data = turns[id];
        fileTurns.set(key(id),{data,until: Date.now() + (data && !data.pending ? 30000 : 0)});
      }
    }
    for (const el of batch) {
      const item = fileCards.get(el);
      if (!el.isConnected || !same()) continue;
      const data = fileTurns.get(key(item.id))?.data;
      const tries = Number(el.dataset.tries || 0);
      if (data?.pending || !data && Date.now()/1000-item.created_at < 45 && tries<2) {
        el.replaceChildren(element('small','','正在核对本轮文件…'));
        el.hidden=false;
        el.dataset.tries=String(tries+1);
        if (tries < 5) {
          setTimeout(() => { if (same()) scheduleFiles(el); }, 1800 + tries*650);
          continue;
        }
      }
      if (data) drawTurnFiles(el,item,data);
      else el.hidden=true;
    }
  } catch (err) {
    if (!same()) return;
    const el = batch.filter(el=>el.isConnected).at(-1);
    if (el) {
      el.hidden=false;
      el.replaceChildren(button(err.status===403?'文件权限需要重新核对':'无法核对文件 · 重试','plain',
        () => err.status===403 ? fileDesk.open(row) : scheduleFiles(el)));
    }
  } finally {
    if (same()) {
      batch.forEach(el => { delete el.dataset.loading; });
      if (nodes.length > batch.length) setTimeout(fetchTurnFiles,0);
    }
  }
}
// The shortcuts and the picker must refer to this conversation's newest
// rendered turn, never a different turn from the same project.
function currentTurnFiles(row) {
  const card = [...$('cards').querySelectorAll('.turn-files')].reverse()
    .find(el => fileCards.has(el) && sameChat(row, fileCards.get(el)));
  if (!card || card.hidden) return [];
  const key = JSON.stringify([deviceId(row), row.project, fileCards.get(card).id]);
  return fileTurns.get(key)?.data?.items || [];
}
const fileRelations = new Map([['new','新增'], ['modified','已修改'], ['reference','仅引用']]);
function drawTurnFiles(el,row,data) {
  const entries = data.items || [];
  el.replaceChildren();
  el.hidden=false;
  const block = el.closest('.turn,article') || el.parentNode;
  for (const old of block.querySelectorAll('.agent-text .attachment')) {
    if (!old.dataset.original) continue;
    const name = old.dataset.original;
    const current = entries.find(f=>f.path===name||name.endsWith('/'+f.path));
    const inline = current ? button(current.name,'plain turn-ref',()=>fileDesk.open(row,{item:current,items:entries}))
      : element('span','', name.split('/').pop());
    old.replaceChildren(inline);
    old.classList.add('encrypted-link');
  }
  for (const [kind, label] of [['new','本轮生成的文件'],['modified','已修改'],['reference','回答中引用']]) {
    const subset = entries.filter(f=>f.relation===kind);
    if (!subset.length) continue;
    const group=element('details','turn-group','');
    group.open=true;
    const title=element('summary','',label);
    title.append(element('span','',String(subset.length)));
    group.append(title);
    function append(f) {
      const open=button('','turn-asset',()=>fileDesk.open(row,{item:f,items:entries}));
      const pic=element('span','turn-picture '+f.kind,'');
      pic.append(icon(f.kind==='image'?'image':f.kind==='table'?'table':'file'));
      const caption=element('span','turn-label','');
      caption.append(element('b','',f.name),element('small','',
        (f.size<1024 ? f.size+' B' : f.size<1048576 ? Math.ceil(f.size/1024)+' KB' : (f.size/1048576).toFixed(1)+' MB') +
        (entries.some(x=>x.name===f.name && x.id!==f.id) ? ' · '+f.path : '')));
      open.append(pic,caption,element('span','turn-read',f.kind==='image'?'查看原图':'打开'));
      group.append(open);
      if (f.kind==='image') {
        const img=element('img','','');
        img.hidden=true;
        img.alt='';
        pic.append(img);
        fileDesk.thumb(row,f,img).then(ok=>{ if(ok) pic.firstElementChild?.remove(); });
      }
    }
    subset.slice(0,3).forEach(append);
    if (subset.length>3) {
      const more=button('展开其余 '+(subset.length-3)+' 项','plain',()=>{
        more.remove();
        subset.slice(3).forEach(append);
      });
      group.append(more);
    }
    el.append(group);
  }
  if (data.changed) el.append(element('small','','部分文件已变化或不可访问，请重新选择。'));
  else if (!entries.length || !data.complete)
    el.append(element('small','',data.complete ? '未检测到新增或修改。' :
      entries.length?'仅列出能核实的文件。':'本轮文件记录不完整。'));
  const shortcuts = element('div','turn-shortcuts','');
  if (entries.length) shortcuts.append(button('本轮文件 · ' + entries.length,'plain turn-more',
    () => fileDesk.open(row,{items:entries})));
  shortcuts.append(button('查看项目最近修改  ›','plain turn-more',()=>fileDesk.open(row,{recent:true})));
  el.append(shortcuts);
}

// Keep file labels only in this logged-in window. Persist only opaque handles
// in session storage for reload recovery; every send is verified on the node.
const draftFiles=new Map();
const newFileKey=row=>'new:'+draftKey(row);
const fileDraftStore=()=>workStore && 'agentnote.fileRefs.'+workStore+'.'+workTab;
const compactRefs=items=>items.map(({id,version})=>({id,version}));
const fileMarker='\n\n[AgentNote 文件引用 · ';
function filesFor(key) {
  if (!draftFiles.has(key) && fileDraftStore()) {
    try {
      const data=JSON.parse(sessionStorage.getItem(fileDraftStore()) || '[]');
      const old=data.find(d=>d.key===key && Date.now()-d.at<draftTTL);
      if (old && old.refs.length<=8 && old.refs.every(x=>typeof x.id==='string' && typeof x.version==='string'))
        draftFiles.set(key,compactRefs(old.refs));
    } catch {}
  }
  return draftFiles.get(key) || [];
}
function setFileDraft(key,list) {
  if (list.length) draftFiles.set(key,list);
  else draftFiles.delete(key);
  try {
    const store=fileDraftStore();
    if (store) {
      const saved=JSON.parse(sessionStorage.getItem(store)||'[]').filter(d=>d.key!==key && Date.now()-d.at<draftTTL).slice(-31);
      if (list.length) saved.push({key,refs:compactRefs(list),at:Date.now()});
      sessionStorage.setItem(store,JSON.stringify(saved));
    }
  } catch {}
  document.querySelectorAll('.file-chips').forEach(el=>{ if(el.draftKey===key) el.draw(); });
}
function clearFileDrafts() {
  fileCardGeneration++;
  fileTurns.clear();
  draftFiles.clear();
  clearTimeout(fileCardTimer);
  try {
    for (const k of Object.keys(sessionStorage)) if (k.startsWith('agentnote.fileRefs.')) sessionStorage.removeItem(k);
  } catch {}
  document.querySelectorAll('dialog.file-review').forEach(el=>el.close());
}
function attachFiles(key,items) {
  const byId=new Map(filesFor(key).map(f=>[f.id,f]));
  for (const f of items) byId.set(f.id,f);
  if (byId.size>8) { show('每份草稿最多引用 8 个文件。'); return false; }
  setFileDraft(key,[...byId.values()]);
  return true;
}
function reviewFiles(title,render) {
  const dlg=controlSheet(title,'file-review');
  document.body.append(dlg);
  const header=element('div','control-title','');
  const close=()=>dlg.close();
  header.append(element('b','',title),button('取消','plain',close));
  dlg.append(header);
  render(dlg,close);
  dlg.onclose=()=>dlg.remove();
  openControlSheet(dlg,document.querySelector('.file-plus') || document.body);
}
async function addProjectFiles(row,files) {
  const active=$('composer').querySelector('.file-chips');
  if (active && thread?.info && sameChat(thread.info,row) && !active.locked()) {
    const ok=attachFiles(active.draftKey,files);
    if(ok) $('composer').querySelector('textarea')?.focus({preventScroll:true});
    return ok;
  }
  const auth=token;
  const available=(catalog||[]).filter(x=>sameProject(x,row) && x.session && !x.stub);
  reviewFiles('引用到对话',(dlg,close)=>{
    dlg.append(element('p','control-info',projectPath(row)+' · 仅加入草稿，不会自动发送'));
    if (createGrant(row)) dlg.append(button('新建对话','plain file-target',()=>{
      if (auth!==token || newDrafts.get(draftKey(row))?.id) return show('请先核对待创建的对话。');
      if (attachFiles(newFileKey(row),files)) { close(); composeNew(row); }
    }));
    for (const target of available) dlg.append(button(topic(target),'plain file-target',()=>{
      if (auth!==token) return;
      close();
      openThread(target,true);
      const until=Date.now()+12000;
      const check=()=>{
        if (auth!==token || !thread?.info || !sameChat(thread.info,target)) return;
        const el=$('composer').querySelector('.file-chips');
        if (el && sameChat(el.row,target) && !el.locked()) {
          if (attachFiles(el.draftKey,files)) show('已加入草稿，请核对后发送。');
          return;
        }
        if (Date.now()<until && !el && !$('composer').querySelector('.chat-state')) setTimeout(check,250);
        else show('当前对话暂不可引用文件，请等待任务结束并核对追问权限。');
      };
      setTimeout(check,100);
    }));
    if (!available.length && !createGrant(row)) dlg.append(element('p','control-info','没有已授权的对话，请在电脑端核对。'));
  });
  return false;
}
function fileComposer(row,key,form,input,toolbar) {
  const chips=element('div','file-chips','');
  chips.row=row;
  chips.draftKey=key;
  chips.locked=()=>input.disabled || sending.has(key);
  const auth=token;
  const plus=button('＋','plain file-plus',()=>{
    if (chips.locked()) return;
    fileDesk.open(row,{items:currentTurnFiles(row),select: async list=>{
      if (auth!==token || chips.locked()) return false;
      return attachFiles(key,list);
    }});
  });
  plus.title='引用项目文件';
  plus.setAttribute('aria-label',plus.title);
  chips.draw=()=>{
    chips.replaceChildren();
    const list=filesFor(key);
    chips.hidden=!list.length;
    for (const f of list) {
      const remove=button((f.name||'待复核文件')+'  ×','file-chip',()=>{
        if (!chips.locked()) setFileDraft(key,filesFor(key).filter(x=>x.id!==f.id));
      });
      remove.title='移除 '+(f.name||'引用');
      chips.append(remove);
    }
    if(list.length) chips.append(element('small','','引用路径，Codex 按原权限读取'));
  };
  input.before(chips);
  if(toolbar) toolbar.prepend(plus);
  else input.after(plus);
  chips.draw();
  // Session storage only retains opaque references. Recover labels over
  // the encrypted channel before allowing the restored draft to be sent.
  const saved=filesFor(key);
  if (saved.some(f=>!f.name)) {
    (async()=>{
      const refreshed=[];
      for(const f of saved) {
        if (auth!==token || filesFor(key)!==saved) return;
        try {
          const {item}=await fileRPC(row,{op:'stat',id:f.id});
          refreshed.push(item?.version===f.version ? item : f);
        } catch { refreshed.push(f); }
      }
      if(auth===token && filesFor(key)===saved) setFileDraft(key,refreshed);
    })();
  }
  return plus;
}
function fileText(key,text) {
  const selected=filesFor(key);
  return selected.length ? text+fileMarker+selected.length+' 项]' : text;
}
function reviewChange(key,index,old,current) {
  reviewFiles('复核引用文件',(dlg,close)=>{
    const size = x=>x && Number.isFinite(x.size)?Math.ceil(x.size/1024)+' KB · '+new Date(x.mtime*1000).toLocaleString():'需重新确认';
    dlg.append(element('b','',old.name||'已选文件'),element('p','control-warning',current?'引用后文件发生变化，发送已暂停。':'文件不存在、已移动或无权读取。'),
      element('p','control-info','加入草稿时　'+size(old)));
    function change(use) {
      const list=filesFor(key).slice();
      if(list[index]===old) {
        list.splice(index,1,...(use?[current]:[]));
        setFileDraft(key,list);
      }
      close();
    }
    if (current) dlg.append(element('p','control-info','当前版本　'+size(current)),
      button('使用当前版本','solid file-target',()=>change(true)));
    dlg.append(button('移除此文件','plain file-target',()=>change(false)));
  });
}
async function prepareFiles(row,key,request,parent) {
  const list=filesFor(key);
  if (!list.length) return true;
  if(request.text.length>4000) {show('请缩短消息，为文件引用预留 32 个字符。');return false;}
  const body=await fingerprint(utf8.encode(request.text));
  const auth=token;
  try {
    const reply=await fileRPC(row,{op:'prepare',body,id:request.id,parent,refs:compactRefs(list)});
    if(auth!==token || list!==filesFor(key)) return false;
    if(Number.isInteger(reply.changed)) {
      reviewChange(key,reply.changed,list[reply.changed],reply.current);
      return false;
    }
    if(reply.ready) {
      if (list.some(f=>!f.name)) {
        show('请先核对恢复的引用。若文件名未显示，请移除后重新选择。');
        return false;
      }
      return true;
    }
  } catch (err) {
    if(auth===token) show(err.message || '无法核对文件，请在原电脑重新授权。');
    return false;
  }
  show('文件未确认，请稍后重试。');
  return false;
}

function conversationInput(item, tools, root, steering) {
  const label = steering ? '补充说明' : '回复';
  const after = !steering && canContinue(item) ? item.followup : null;
  const key = conversationKey(item, steering, after?.id);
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
  input.placeholder = steering ? '追加一条说明…' : '继续对话…';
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
  let edit;
  if (after) {
    const notice = element('div', 'continue-hint', '');
    const detail = after.not_submitted
      ? '上条消息未提交，可发送新消息。'
      : '上轮可能已部分执行，重发前请核对。';
    edit = button('编辑重发', 'plain', () => {
      if (input.disabled || input.value) return;
      picker?.set(after);
      input.value = after.text;
      input.dispatchEvent(new Event('input'));
      input.focus();
    });
    notice.append(element('span', '', detail), edit);
    form.append(notice);
  }
  form.append(info, input);
  const picker = !steering && (docked || modelChoices.has(key) || after?.model)
    ? followupPicker(item, key, row, update) : null;
  const verifier = inherit ? projectVerifier(item, form, update, show, true) : null;
  if (verifier) send.before(verifier.action);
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
    send.classList.add('compose-send');
    compactAction(send, 'sendArrow');
    input.rows = 1;
    const fitDraft = () => {
      input.style.height = 'auto';
      input.style.height = Math.min(input.scrollHeight + 2, 132) + 'px';
    };
    input.addEventListener('input', fitDraft);
    if (input.value) queueMicrotask(fitDraft);
    caution.textContent = steering ? '补充本轮' : inherit ? '原会话审批' : '只读';
    caution.className = 'compose-scope';
    if (inherit) {
      const note = form.querySelector('.permission-note');
      note.classList.add('sr');
      note.textContent = '可按电脑权限写入或联网，审批沿用原会话设置。';
    }
  }
  form.append(row);
  root.append(form);
  const error = element('p', 'compose-error', '');
  error.hidden = true;
  error.setAttribute('role', 'alert');
  form.insertBefore(error, row);
  const fileAdd = !steering && docked && fileActions ? fileComposer(item,key,form,input,row) : null;
  let submitted = false;
  function update() {
    input.disabled = submitted || sending.has(key);
    const uncertain = item.desktopRun && retryIds.has(key) && !input.disabled;
    input.readOnly = !!uncertain;
    if (uncertain) {
      error.textContent = desktopUnconfirmed;
      error.hidden = false;
    }
    if (fileAdd) fileAdd.disabled = input.disabled;
    if (edit) edit.disabled = input.disabled || !!input.value;
    if (picker) picker.controls.disabled = input.disabled;
    if (inherit) {
      send.hidden = !verifier.action.hidden;
      verifier.action.disabled = input.disabled;
    }
    send.disabled = input.disabled || uncertain || picker?.invalid() || !input.value.trim() ||
      (inherit && !verifier.ready());
  }
  form.addEventListener('submission', ({ detail }) => {
    if (detail.key !== key) return;
    if (detail.hint) {
      error.textContent = detail.hint;
      error.hidden = false;
    }
    if (detail.accepted) {
      if (!error.hidden && $('message').textContent === error.textContent)
        $('message').hidden = true;
      error.textContent = '';
      error.hidden = true;
      if (input.value.trim() === detail.accepted.text.split(fileMarker)[0]) {
        input.value = '';
        if (docked) input.style.height = 'auto';
      }
      if (!steering) {
        submitted = toggle.disabled = form.hidden = true;
        title.textContent = label;
        toggle.setAttribute('aria-expanded', 'false');
      }
    }
    update();
  });
  input.oninput = () => {
    if (input.value) drafts.set(key, input.value);
    else drafts.delete(key);
    persistDraft(key);
    update();
  };
  update();
  if (!form.hidden) queueMicrotask(() => verifier?.open());
  form.onsubmit = async (e) => {
    e.preventDefault();
    const text = input.value.trim();
    if (!form.isConnected || !text || send.disabled || sending.has(key)) return;
    if (containsSecret(text) || text.includes(fileMarker)) {
      show('回复中包含项目验证码，未发送。请只在「验证此项目」中填写。');
      input.focus();
      return;
    }
    const auth = token;
    const previous = retryIds.get(key);
    const choice = picker && modelChoices.get(key);
    if (choice && !followupModels(item).some((m) => m.model === choice.model &&
      (!choice.effort || m.efforts?.includes(choice.effort)))) {
      show('电脑模型列表已变化，草稿已保留。请刷新核对后再发送。');
      await sync();
      return;
    }
    if(!fileAdd && filesFor(key).length) return show('当前无法验证草稿文件，请恢复文件连接后再发送。');
    const outgoing = fileText(key,text);
    const retry = previous?.text === outgoing && !previous.retry_of && sameChoice(previous, choice);
    const request = {
      action: steering ? 'steer' : 'continue',
      id: retry ? previous.id : crypto.randomUUID(),
      text:outgoing,
      ...choice,
      ...(inherit ? { permission_mode: 'inherit' } : {}),
      ...(steering ? { running_id: item.desktopRun ? item.id : item.followup.id } : {}),
      ...(after ? { continue_after: after.id } : {}),
    };
    sending.add(key);
    update();
    let posted = false;
    try {
      if (fileAdd && !(await prepareFiles(item,key,request,item.id))) return;
      if (inherit && !(await verifier.sign(request))) return;
      if (!form.isConnected || auth !== token) return;
      const active = item.desktopRun && desktopActivity();
      if (item.desktopRun && (navigator.onLine === false || failedReads ||
          !desktopCanSteer(active) || conversationKey(active) !== key)) {
        show('无法确认电脑上的回合或权限，未提交。请刷新后核对。');
        return;
      }
      retryIds.set(key, request);
      persistDraft(key);
      posted = true;
      const reply = await api('questions/' + encodeURIComponent(item.id) + '/reply', request);
      if (item.desktopRun && reply.ok !== true) throw new Error('未确认补充');
      if (auth !== token) return;
      updateReply(item, key, request);
      show('已提交，等待发送端接收。');
    } catch (err) {
      if (auth !== token || (posted && !retryIds.has(key))) return;
      // A lost desktop steer may already be running. Preserve the signed
      // request ID until its receipt arrives instead of offering another send.
      const unknown = item.desktopRun && posted && (!err.status || err.status >= 500 || err.status === 408);
      if (item.desktopRun && !unknown) {
        retryIds.delete(key);
        persistDraft(key);
      }
      const hint = unknown ? desktopUnconfirmed : err.status
        ? err.message
        : '未确认发送结果。请先刷新，重试相同内容会沿用原编号。';
      updateReply(item, key, null, hint);
      if (!unknown || !form.isConnected) show(hint);
    } finally {
      if (auth === token) {
        sending.delete(key);
        updateReply(item, key);
      }
    }
    await sync();
  };
}
function receiptLabel(entry) {
  if (entry.stopped) return '已停止';
  if (entry.history_result_id) return '已从历史找回回答 · 只读';
  if (entry.not_submitted === true) return '未提交给 Codex';
  const task = entry.task || entry.status;
  const label = states[task] || taskLabels[task] || '未知状态';
  const duration = finishedTime(task, entry.duration_seconds);
  return duration ? label + ' · ' + duration : label;
}
// A heartbeat alone changes neither the answer nor the available controls.
// Preserve selection, expanded code and any text currently being composed.
function visibleFollowup(step) {
  if (!step) return null;
  const { last_heartbeat, ...visible } = step;
  return visible;
}
function receipt(entry, steering) {
  const container = element('div', 'answer response', '');
  container.append(
    element('b', '', steering ? '你的补充' : '你的追问'),
    document.createTextNode(entry.text),
  );
  const state = entry.history_result_id ? 'stored' : entry.status;
  const status = element('div', 'receipt ' + state, receiptLabel(entry));
  status.setAttribute('role', 'status');
  if (entry.error && !entry.history_result_id)
    status.append(document.createTextNode(' · ' + entry.error));
  container.append(status);
  return container;
}
function openMessage(id) {
  focused = '';
  history.replaceState(null, '', '/#' + encodeURIComponent(id));
  if (nodes.has(id)) render();
  else switchFolder(false);
}
function* followupEntries(step) {
  if (!step) return;
  let after;
  for (const turn of [...(step.previous || []), step]) {
    yield { entry: turn, steering: false, target: after };
    for (const entry of turn.steers || []) yield { entry, steering: true, target: turn.id };
    after = turn.id;
  }
}
function reconcileDrafts(item) {
  for (const { entry, steering, target } of followupEntries(item.followup)) {
    const key = conversationKey(item, steering, target);
    const request = retryIds.get(key);
    if (request?.id === entry.id) updateReply(item, key, request);
  }
}
const desktopUnconfirmed = '未确认这条补充是否送达，请刷新或到电脑核对，不要重复发送。';
function desktopActivity() {
  const row = thread?.info, live = row?.desktop_live;
  if (!thread?.desktopLive || thread.fromCache || !live || !activeChat(row) ||
      !row.device || !row.project || !row.session ||
      !/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(live.id) ||
      !['running', 'approval', 'disconnected', 'unknown'].includes(row.task)) return null;
  // Only the chat detail can supply this capability. Do not inherit a previous
  // answer's permission, key, attachment references, model or mobile job.
  return {
    ...scopeOf(row), desktopRun: true, id: live.id, permission_mode: live.permission_mode,
    key_id: live.key_id, steerable: live.steerable, steers: Array.isArray(live.steers) ? live.steers : [],
  };
}
function desktopCanSteer(active) {
  return active?.steerable === true && permissionMode(active) === 'inherit' &&
    thread.info.task === 'running' && !items.some(actionable);
}
function* desktopDrafts(row) {
  if (!row) return;
  for (const key of drafts.keys()) {
    if (!key.startsWith('desktop:')) continue;
    try {
      const [id, device, session, project, , , scope] = JSON.parse(key.slice(8));
      if (device === row.device && session === row.session && project === row.project && scope === deviceId(row))
        yield { key, id };
    } catch { /* Ignore malformed local storage. */ }
  }
}
function reconcileDesktop(row) {
  const active = desktopActivity();
  for (const { key, id } of desktopDrafts(row)) {
    const pending = retryIds.get(key);
    if (!pending) continue;
    const steers = active?.id === id ? active.steers :
      items.find(i => !i.history && i.category === 'stop' && i.id === id && sameChat(i,row))?.desktop_steers;
    if (steers?.some(entry => entry.id === pending.id)) updateReply({id}, key, pending);
  }
}
function staleDraft(item, root) {
  const step = item.followup;
  // A new desktop turn or disabled project can arrive while this phone is typing.
  // Keep the local draft accessible; never retarget it to a different turn.
  const keys = [];
  if (step || !item.can_reply) keys.push(conversationKey(item));
  for (const turn of [...(step?.previous || []), step]) {
    if (!turn) continue;
    if (turn !== step || !turn.steerable) keys.push(conversationKey(item, true, turn.id));
    if (turn !== step || !canContinue(item)) keys.push(conversationKey(item, false, turn.id));
  }
  const staleKey = keys.find((key) => drafts.has(key) && !sending.has(key));
  if (staleKey) showStaleDraft(staleKey, root);
}
function showStaleDraft(staleKey, root) {
  const note = element('div', 'answer', drafts.get(staleKey));
  const desktop = staleKey.startsWith('desktop:');
  note.prepend(element('b', '', desktop
    ? retryIds.has(staleKey) ? desktopUnconfirmed : '电脑回合或权限已变化，保留了原草稿。'
    : '本轮已无法提交，请核对后再发送'));
  const controls = element('div', 'row', '');
  controls.append(
    copyControl(drafts.get(staleKey), '复制草稿'),
    button('清除', 'plain', () => {
      drafts.delete(staleKey);
      if (desktop) retryIds.delete(staleKey);
      modelChoices.delete(staleKey);
      persistDraft(staleKey);
      note.remove();
    }),
  );
  note.append(controls);
  root.append(note);
}
$('readAll').onclick = async () => {
  const auth = token, folder = archived;
  const control = $('readAll');
  if (control.disabled || !inboxActions || thread) return;
  control.disabled = true;
  try {
    const result = await api('preferences', { action: 'read_all', archived: folder });
    if (token !== auth) return;
    if (!result.ok) throw new Error();
    const fresh = await sync();
    if (token === auth) show(fresh
      ? result.count ? '已将 ' + result.count + ' 条消息标为已读' : '没有未读消息'
      : '已标为已读，请刷新查看。');
  } catch (e) {
    if (auth !== token) return;
    if (e.status === 401) clearLogin();
    show(e.status ? e.message : '未确认已读状态，请刷新查看。');
  } finally {
    control.disabled = false;
  }
};

async function confirmRemoval(row, kind, back = closeHistory) {
  const auth = token;
  const project = kind === 'project';
  const title = project ? '删除项目' : '删除通知';
  const id = sheet(title + '？', projectPath(row), back);
  let payload = { action: 'dismiss', id: row.id };
  const current = () => id === sheetID && token === auth;
  let description = '仅从通知中心移除这条消息。关联的对话和回复会保留。';
  if (project) {
    const { device, source, project } = row;
    content.append(note('正在核对项目中的对话和归档记录…', 'history'));
    try {
      const review = await api('preferences', { action: 'review_project', device, source, project });
      if (!current()) return;
      if (!review.revision) throw new Error();
      payload = { action: 'delete_project', device, source, project, revision: review.revision };
      const records = [
        review.count && review.count + ' 个云端对话（含归档）',
        review.notices && review.notices + ' 条独立通知',
      ].filter(Boolean);
      description = '将删除这台设备下的项目入口' +
        (records.length ? '及其 ' + records.join('和 ') : '') +
        '。电脑发来新对话时，项目会重新出现。';
      if (newDrafts.has(draftKey(row))) description += ' 本机新建草稿也会清除。';
    } catch (e) {
      if (current()) content.replaceChildren();
      report(id, e);
      return;
    }
  }
  const alert = element('div', 'erase-review', '');
  alert.append(icon('trash'), element('b', '', project ? row.project : row.title),
    element('p', '', description));
  content.replaceChildren(alert, note('同一账户的其他手机也会生效。电脑上的文件和原会话不受影响。', 'desktop'));
  const copies = project && searchEnabled ? await favoriteChoice(row, true, id) : null;
  if (!current()) return;
  const cancel = button('取消', '', back);
  bottom.append(cancel);
  const confirm = primary('确认删除', async () => {
    if (!current() || confirm.disabled) return;
    cancel.disabled = confirm.disabled = $('historyClose').disabled = $('historyBack').disabled = true;
    try {
      const result = await api('preferences', {
        ...payload, ...(copies?.checked ? { favorite_revision: copies.value } : {}),
      });
      if (!current()) return;
      if (!result.ok) throw new Error();
      if (project) {
        newDrafts.delete(draftKey(row));
        saveNewDrafts();
      } else if (focused === row.id) forgetFocus();
      closeHistory();
      const fresh = project && thread && sameProject(row, { ...thread, source: thread.origin })
        ? await $('exitThread').onclick() : await sync();
      if (auth === token) show(fresh ? (project ? '项目已删除，电脑原件保留。' : '已从通知中心删除。') : '已删除，请刷新查看。');
    } catch (e) {
      report(id, e);
    } finally {
      cancel.disabled = confirm.disabled = $('historyClose').disabled = $('historyBack').disabled = false;
    }
  }, true);
}

function threadCard(root, item, summary) {
  const tools = element('div', 'thread-actions', '');
  const step = item.followup;
  if (item.has_full) fullControl(root, item, summary, tools);
  if (step) {
    for (const { entry, steering } of followupEntries(step)) root.append(receipt(entry, steering));
    if (!canContinue(item) && canRetry(item)) tools.append(retryButton(item));
    else if (canRecover(item)) tools.append(recoveryButton(item));
    if (step.result_id)
      root.append(button('查看下一轮回复', 'plain next-turn', () => openMessage(step.result_id)));
  }
  root.append(tools);
  if (item.stop_disabled) root.append(element('p', 'chat-state', stopDisabledHint));
  else if (permissionMode(item)) {
    if (step?.status === 'running' && step.steerable) conversationInput(item, tools, root, true);
    else if (step ? canContinue(item) : item.can_reply) conversationInput(item, tools, root, false);
  }
  staleDraft(item, root);
  if (!tools.children.length) tools.remove();
  const buttons = element('div', 'card-tools', '');
  if (item.session && !thread) {
    const historyButton = chatLink(item, '', 'plain history', () => openThread(item));
    historyButton.append(icon('history'), document.createTextNode('会话历史'));
    buttons.append(historyButton);
  }
  buttons.append(button('', 'plain mark-read'));
  if (item.status !== 'pending' && !liveStates.has(step?.status)) {
    const archive = button(item.archived ? '移回通知中心' : '归档', 'plain archive', () => {
      mark(item, { archived: !item.archived }, archive);
    });
    const actions = element('div', 'notice-options', '');
    const more = button('', 'plain notice-more', () => noticeTools(root, actions.hidden));
    more.append(icon('more'));
    more.setAttribute('aria-label', '更多通知操作');
    more.setAttribute('aria-expanded', 'false');
    actions.hidden = true;
    actions.append(archive);
    buttons.append(more, actions);
    if (inboxActions && !thread) {
      const remove = button('', 'plain dismiss-notice', () => confirmRemoval(item, 'notice'));
      remove.setAttribute('aria-label', '删除通知');
      remove.append(icon('trash'));
      actions.append(remove);
    }
  }
  root.append(buttons);
  updateRead(root, item);
}
function card(item) {
  const root = element('article', 'sheet ' + item.status, '');
  root.dataset.id = item.id;
  const info = element('div', 'info', '');
  const turnTitle = item.category === 'stop' && item.session && item.notice_title;
  if (turnTitle) info.append(permissionBadge(item));
  else info.append(element('span', 'source', item.source));
  info.append(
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
  if (!turnTitle && (item.project || item.session)) {
    const project = element('div', 'project-name', '');
    const text = [item.project, item.session && '会话 ' + item.session.slice(-6)];
    project.append(element('span', '', text.filter(Boolean).join(' · ')));
    if (item.session && item.category === 'stop') project.append(permissionBadge(item));
    root.append(project);
  }
  const summary = element('p', 'body', item.body);
  root.append(element('h2', turnTitle ? 'turn-title' : '', turnTitle || item.title));
  if (item.body) root.append(summary);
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
  const sources = catalog && !archived ? [...items, ...catalog] : items;
  const data = [...new Set(sources.map((i) => i.project).filter(Boolean))];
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
let bridges = new Map();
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
// Presence is a short-lived observation, never a permission or a guarantee of
// idleness. Use the same opaque device identity as the conversation directory.
function bridgeOnline(node) {
  return node.online === true && taskClock !== null &&
    taskClock + performance.now() / 1000 - node.stamp < 45;
}
function nodeLabel(node) {
  const id = '节点 ' + node.node;
  if (!$('offline').hidden) return id + ' · 连接状态未知';
  return bridgeOnline(node)
    ? id + ' · 桥接在线 · ' + (node.daemon ? 'Codex 运行中' : 'Codex 按需启动')
    : id + ' · 桥接离线 · 上次在线 ' + shortTime(node.stamp);
}
function bridgeText(el, text, state = '') {
  if (el.textContent !== text) el.textContent = text;
  if (el.hidden !== !text) el.hidden = !text;
  if (el.dataset.state !== state) el.dataset.state = state;
}
// Do not infer the status of a computer or a Codex thread from a cloud read.
let cloudStatus = '', cloudUpdated = '', cloudDelay;
function controlCloud(status) {
  clearTimeout(cloudDelay);
  if (status === 'syncing') {
    cloudDelay = setTimeout(() => {
      cloudStatus = '同步中';
      tickBridges();
    }, 650);
    return;
  }
  if (status === 'ok') {
    cloudStatus = '已同步';
    cloudUpdated = shortTime(Date.now() / 1000);
  } else if (status === 'error') cloudStatus = '重连中';
  else cloudStatus = cloudUpdated = '';
}
function cloudDetails() {
  const state = navigator.onLine === false ? '离线' : cloudStatus || '状态待确认';
  const polling = liveWatch?.fallback && state === '已同步' ? ' · 轮询更新' : '';
  return '云端 · ' + state + polling + (cloudUpdated ? ' · 上次同步 ' + cloudUpdated : '');
}
function sessionDetails(row, node) {
  if (!node || !bridgeOnline(node) || !$('offline').hidden || navigator.onLine === false)
    return '状态待确认';
  const task = taskState(row);
  if (task === 'approval') {
    if (row.approval_status === 'handled') return '已处理';
    if (row.approval_status === 'decided') return '已提交决定，等待电脑确认';
    if (items.some(actionable)) return '需要确认 · 可在手机核对';
    if (row.approval_status === 'desktop') return '需要确认 · 仅电脑可操作';
    return '需要确认 · 请核对审批状态';
  }
  if (task === 'running') return '运行中';
  if (task === 'disconnected' || row.stub) return '状态待确认';
  const session = node.sessions[row.session];
  if (session === 'loaded') return '已连接';
  if (session === 'saved' || session === 'manual') return '未加载';
  return '状态待确认';
}
function tickBridges() {
  if (!thread || splitView()) {
    if (!catalog || (!directory && !splitView())) return;
    for (const label of $('deviceRows').querySelectorAll('.bridge-status')) {
      const rows = bridges.get(label.dataset.device);
      const live = rows?.some(bridgeOnline);
      const state = !$('offline').hidden ? 'unknown' : live ? 'online' : 'offline';
      bridgeText(label, !rows ? '' : state === 'unknown' ? '状态未知' : live ? '在线' : '离线', state);
    }
    const rows = bridges.get(deviceKey);
    bridgeText($('bridgeNodes'), rows ? rows.map(nodeLabel).join('\n') : '');
    if (!thread) return;
  }
  const row = thread.info;
  const rows = row && thread.bridges?.get(deviceId(row));
  if (!thread.chat || !rows) {
    bridgeText($('threadBridge'), '');
    bridgeText($('bridgeDetails'), thread.chat ? cloudDetails() + '\n电脑 · 暂无心跳，请检查桥接服务。\nCodex · 状态待确认' : '');
    return;
  }
  // A shared home directory may have multiple nodes. Prefer a fresh report
  // that actually contains this binding, even if another node is more recent.
  const active = rows.filter(bridgeOnline);
  const node = active.find((r) => Object.hasOwn(r.sessions, row.session)) || active[0] || rows[0];
  let label = '状态未知', hint = '请刷新后核对电脑状态。', state = '';
  if ($('offline').hidden && navigator.onLine !== false) {
    const status = node.sessions[row.session];
    if (!active.length) {
      label = '桥接离线';
      hint = '可在原节点运行 ~/.local/bin/agentnote-client bridge --start。';
      state = 'offline';
    } else if (desktopActivity()) {
      label = '已连接';
      hint = '正在跟踪电脑上的原回合，操作前会再次核对。';
      state = 'online';
    } else if (row.stub) {
      const connect = historyConnect && row.history_count > 0;
      label = connect ? '尚未连接' : '仅供查看';
      hint = connect
        ? thread.desktopLive ? '连接后可查看运行进展，已导入的历史仍为只读。'
          : '连接原会话后可从最新一轮继续，已导入的记录仍为只读。'
        : '同步的历史记录为只读。';
    } else if (status === 'loaded') {
      label = '已加载';
      hint = '原会话已加载，发送时会核对是否空闲。';
      state = 'online';
    } else if (status === 'saved') {
      label = '发送时恢复';
      hint = '发送追问时，电脑会按项目的恢复权限尝试打开原会话。';
      state = 'online';
    } else if (status === 'manual') {
      label = '需手动恢复';
      hint = '请在电脑上打开原会话，或在项目目录运行 anc manage，按 0 选择恢复权限并按 S 保存。';
      state = 'offline';
    } else {
      label = node.daemon ? '桥接在线' : '按需启动';
      hint = '原会话状态尚未确认。';
    }
  }
  bridgeText($('threadBridge'), label, state);
  const version = node.version ? 'v' + node.version : '版本未上报';
  const contact = '上次心跳 ' + shortTime(node.stamp) + ' · ' + version;
  const status = navigator.onLine === false || !$('offline').hidden
    ? '状态待确认' : active.length ? '桥接在线' : '桥接离线，请检查桥接服务';
  bridgeText($('bridgeDetails'), [
    cloudDetails(),
    '电脑 · ' + deviceTitle(row) + ' · ' + status,
    '节点 ' + node.node + ' · ' + contact,
    'Codex · ' + sessionDetails(row, node) + '。' + hint,
  ].join('\n'));
}
const taskLabels = {
  queued: '排队中',
  received: '已接收',
  running: '运行中',
  approval: '等待审批',
  disconnected: '已失联',
  completed: '已完成',
  failed: '失败',
  expired: '已过期',
  unknown: '状态未知',
  stored: '历史记录',
  empty: '云端已清空',
};
function taskState(row) {
  if (row?.stub && !['running','approval','disconnected'].includes(row.task)) return row.count ? 'stored' : 'empty';
  const state = row?.task || row?.state;
  return Object.hasOwn(taskLabels, state) ? state : 'unknown';
}
// Use the same server clock as the activity records, even when the phone's
// clock is wrong. Never derive elapsed time from message order or polling count.
let taskClock = null;
function elapsed(seconds) {
  if (seconds < 60) return seconds + ' 秒';
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return minutes + ' 分 ' + (seconds % 60) + ' 秒';
  return Math.floor(minutes / 60) + ' 小时 ' + (minutes % 60) + ' 分';
}
function finishedTime(state, seconds) {
  if (state !== 'completed' && state !== 'failed') return '';
  return Number.isSafeInteger(seconds) && seconds >= 0 ? '用时 ' + elapsed(seconds) : '';
}
function tickTask(badge) {
  const { task, since } = badge.dataset;
  // A lost connection to the server says nothing about the computer.
  const state = !$('offline').hidden && task !== 'disconnected' ? 'unknown' : task;
  if (badge.dataset.state !== state) {
    badge.dataset.state = state;
    badge.firstElementChild.textContent = taskLabels[state];
  }
  const age =
    taskClock === null ? -1 : Math.round(taskClock + performance.now() / 1000) - Number(since);
  const value =
    state === 'unknown' || age < 0 ? '' : elapsed(age) + (state === 'disconnected' ? '前更新' : '');
  const time = badge.lastElementChild;
  if (time.textContent !== value) time.textContent = value;
}
function tickTasks() {
  if (document.hidden || $('inbox').hidden) return;
  tickBridges();
  tickApprovals();
  for (const id of ['taskBoard', 'taskIssues'])
    if (!$(id).hidden) $(id).querySelectorAll('.task-status[data-task]').forEach(tickTask);
  if (thread?.chat) $('threadTask').querySelectorAll('.task-status[data-task]').forEach(tickTask);
  if (!$('directory').hidden) $('directory').querySelectorAll('.task-status[data-task]').forEach(tickTask);
}
// One local ticker for the visible view. Never re-render messages, the
// directory or the composer on a tick, and leave network polling unchanged.
setInterval(tickTasks, 1000);
function taskBadge(row) {
  const state = taskState(row);
  const badge = element('span', 'task-status', '');
  badge.dataset.state = state;
  badge.title = 'Codex 当前回合状态';
  if (row?.interrupt?.state === 'interrupted') {
    badge.dataset.state = 'completed';
    badge.textContent = '已停止';
    return badge;
  }
  if (state === 'approval' && ['handled', 'decided'].includes(row.approval_status)) {
    const settled = row.approval_status === 'handled';
    badge.dataset.state = settled ? 'completed' : 'received';
    badge.textContent = settled ? '审批已结束' : '等待电脑核验';
    return badge;
  }
  const label = element(
    'span', '', state === 'failed' && row.not_submitted ? '未提交' : taskLabels[state],
  );
  badge.append(label);
  const since =
    state === 'approval'
      ? row.approval_at
      : state === 'disconnected'
        ? row.last_heartbeat
        : state === 'running'
          ? row.started_at
          : null;
  if (Number.isSafeInteger(since) && since > 0) {
    badge.dataset.task = state;
    badge.dataset.since = since;
    const time = element('span', 'task-time', '');
    time.setAttribute('role', 'timer');
    time.setAttribute('aria-live', 'off');
    badge.append(time);
    tickTask(badge);
  } else {
    const duration = finishedTime(state, row?.duration_seconds);
    if (duration) badge.append(element('span', 'task-time', duration));
  }
  return badge;
}
// A permission notification is not proof of an outstanding request. Use the
// current task for the conversation. Only a fresh chat can offer a decision.
let tasksOnly = false, taskGate = 'all', boardSignature = '';
function taskGroup(row) {
  if (row.interrupt?.state === 'interrupted') return 'done';
  const state = taskState(row);
  if (state === 'approval') return row.approval_status === 'handled' ? null : 'approval';
  if (liveStates.has(state)) return 'live';
  if (['disconnected', 'failed', 'expired'].includes(state)) return 'issues';
  if (state === 'unknown' && row.started_at) return 'issues';
  return state === 'completed' ? 'done' : null;
}
function taskEntry(row) {
  const group = taskGroup(row);
  const entry = chatLink(row, '', 'task-entry', () => openThread(row));
  entry.dataset.group = group;
  const heading = element('span', 'task-line', '');
  const scope = [deviceTitle(row), row.project || '未分项目'].join(' / ');
  heading.append(taskBadge(row), element('span', '', scope));
  entry.append(heading, element('b', '', topic(row)));
  const footer = element('span', 'task-line', '');
  let action = group === 'issues' ? '核对任务' : group === 'done' ? '查看结果' : '查看进展';
  if (group === 'approval') {
    if (row.approval_status === 'waiting') action = '核对申请';
    else if (row.approval_status === 'desktop') action = '需电脑处理';
    else action = '查看审批状态';
  }
  const times = [
    row.started_at && '开始 ' + stamp(row.started_at),
    group !== 'done' && row.last_heartbeat && '上次联系 ' + stamp(row.last_heartbeat),
  ].filter(Boolean);
  const go = element('span', 'task-go', action);
  go.append(icon('next'));
  footer.append(element('span', '', times.join(' · ') || stamp(row.created_at)), go);
  entry.append(footer);
  const stop = interruptControl(row);
  if (!stop) return entry;
  const wrap = element('div', 'interrupt-task', '');
  wrap.append(entry, stop);
  return wrap;
}
function interruptControl(row) {
  const state = row?.interrupt?.state;
  if (!state || state === 'interrupted') return null;
  if (state === 'ready' && taskState(row) !== 'disconnected')
    return button('停止运行', 'interrupt-stop', () => confirmInterrupt(row));
  const label = {
    queued: '等待电脑确认停止',
    checking: '电脑正在核对',
    stopping: '正在停止…',
    failed: '未能停止，请核对',
    unknown: '停止结果待核对',
  }[state] || '电脑离线，无法停止';
  return element('span', 'interrupt-status', label);
}
function confirmInterrupt(row) {
  const auth = token, { ticket, key_id } = row.interrupt;
  const view = sheet('停止本轮运行？', deviceTitle(row) + ' / ' + row.project);
  const current = () => sheetID === view && token === auth;
  const form = element('div', '', '');
  content.append(
    element('b', '', topic(row)),
    note('仅中断当前 Codex 回合。已写入的文件不会回退，独立启动的后台进程可能继续运行。', 'desktop'),
    form,
  );
  let busy = false;
  const fail = (message) => report(view, { status: 409, message });
  const verifier = projectVerifier({ ...row, key_id, id: ticket }, form, update, fail);
  primary('取消', closeHistory);
  const send = primary('确认停止', submit, true);
  function update() {
    send.disabled = busy || !verifier.ready();
  }
  async function submit() {
    if (send.disabled || !current()) return;
    busy = true;
    update();
    $('historyError').hidden = true;
    let sent = false;
    try {
      const request = { action: 'interrupt', id: crypto.randomUUID(), ticket };
      if (!(await verifier.sign(request)) || !current()) return;
      const online = await sync();
      if (!current()) return;
      const latest = thread?.chat ? thread.info : catalog?.find((r) => sameChat(r, row));
      if (!online || latest?.interrupt?.ticket !== ticket || taskState(latest) === 'disconnected') {
        send.hidden = true;
        fail('连接中断或回合已变化，未提交停止请求。请返回核对。');
        return;
      }
      // Never retry when the response was lost or a different turn appears.
      sent = true;
      send.hidden = true;
      const reply = await api('preferences', request);
      if (!reply.ok || reply.state !== 'queued') throw new Error('ack');
      if (current()) {
        closeHistory();
        show('已请求停止，等待电脑确认。');
      }
    } catch (e) {
      if (current()) {
        if (e.status) report(view, e);
        else fail(sent ? '停止结果待确认，请刷新核对。' : '项目验证失败，请核对。');
      }
    } finally {
      busy = false;
      update();
      if (sent && token === auth) await sync();
    }
  }
  update();
  verifier.open();
}
function taskOptions(id, label, choices) {
  const select = $(id);
  const signature = JSON.stringify([...choices]);
  if (select.dataset.options === signature) return;
  const before = select.value;
  select.replaceChildren(new Option(label, ''));
  for (const [key, text] of choices) select.add(new Option(text, key));
  select.value = choices.has(before) ? before : '';
  select.dataset.options = signature;
}
function reviewTasks(project) {
  const scope = (catalog || []).filter((r) => r.session && (!project || r.project === project));
  const approvals = [], issues = [];
  for (const row of scope) {
    const group = taskGroup(row);
    if (group === 'approval' && !row.approval_hidden && !['hidden', 'decided'].includes(row.approval_status))
      approvals.push(row);
    if (group === 'issues') issues.push(row);
  }
  return { approvals, issues };
}
function renderBoard(rows, issues = []) {
  const signature = JSON.stringify([rows, issues, [...deviceAliases]]);
  if (boardSignature !== signature) {
    boardSignature = signature;
    $('taskBoard').replaceChildren(...rows.map(taskEntry));
    $('taskIssues').replaceChildren(...issues.map(taskEntry));
  }
  $('taskBoard').hidden = !rows.length;
  $('taskIssues').hidden = !issues.length;
}
function renderTasks() {
  const rows = (catalog || []).filter((row) => row.session && taskGroup(row));
  taskOptions('taskDevice', '全部设备', new Map(rows.map((r) => [deviceId(r), deviceTitle(r)])));
  const device = $('taskDevice').value;
  const local = rows.filter((r) => !device || device === deviceId(r));
  taskOptions('taskProject', '全部项目', new Map(local.filter((r) => r.project).map((r) => [r.project, r.project])));
  const project = $('taskProject').value;
  const groups = { approval: [], live: [], issues: [], done: [] };
  for (const row of local)
    if (!project || row.project === project) groups[taskGroup(row)].push(row);
  for (const b of $('taskFilters').querySelectorAll('[data-gate]'))
    b.setAttribute('aria-pressed', String(taskGate === b.dataset.gate));
  const visible = taskGate === 'all' ? Object.values(groups).flat() : groups[taskGate];
  renderBoard(visible);
  $('empty').hidden = !!visible.length;
  $('empty').querySelector('p').textContent = rows.length ? '当前筛选条件下没有任务。' : '暂无任务。';
}
$('taskDevice').onchange = $('taskProject').onchange = renderTasks;
for (const b of $('taskFilters').querySelectorAll('[data-gate]'))
  b.onclick = () => {
    taskGate = b.dataset.gate;
    renderTasks();
  };
$('openTasks').onclick = () => {
  taskGate = 'all';
  $('taskDevice').value = $('taskProject').value = '';
  forgetFocus();
  switchFolder(false, false, false, true);
  window.scrollTo(0, 0);
};

function withActions(node, row, project = false) {
  if (!Object.hasOwn(row, project ? 'project_pinned' : 'pinned')) return node;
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
  const unread = group.reduce((n, r) => n + (r.unread || 0), 0);
  const detail = [
    home && deviceTitle(row),
    group.filter((r) => r.session).length + ' 个对话',
    unread && unread + ' 条未读',
  ].filter(Boolean);
  const control = listEntry('project', row.project || '未分项目', detail.join(' · '), () =>
    navigate(deviceId(row), row.project),
  );
  control.lastElementChild.remove();
  return withActions(control, row, true);
}
// --- On-demand history ---
let searchEnabled = false;
let historyEnabled = false,
  historyTitles = false,
  historyConnect = false,
  historyProjects = [],
  sheetID = 0;
const historySheet = $('historyDialog'),
  content = $('historyContent'),
  bottom = $('historyBottom');
const pendingHistory = new Map();
const sameProject = (a, b) => deviceId(a) === deviceId(b) && a.project === b.project;
const sameChat = (a, b) => sameProject(a, b) && a.session === b.session;
const scopeOf = ({ device, source, project, session }) => ({ device, source, project, session });
const projectPath = (row) => [deviceTitle(row), row.project].filter(Boolean).join(' / ');
function byteSize(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return n + ' B';
  const exp = Math.min(3, Math.floor(Math.log(n) / Math.log(1024)));
  return Number((n / 1024 ** exp).toFixed(1)) + ' ' + ['B', 'KB', 'MB', 'GB'][exp];
}
function note(message, symbol = 'lock') {
  const el = element('div', 'context-note', '');
  el.append(icon(symbol), element('p', '', message));
  return el;
}
function toolRow(label, symbol, run, detail = '', tone = '') {
  const el = button('', 'tool-row ' + tone, run);
  const text = element('span', 'tool-label', '');
  text.append(element('b', '', label));
  if (detail) text.append(element('small', '', detail));
  el.append(icon(symbol), text, icon('next'));
  return el;
}
function primary(label, run, destructive = false) {
  const b = button(label, destructive ? 'erase-confirm' : 'solid', run);
  bottom.append(b);
  return b;
}
function closeHistory() {
  approvalReview = null;
  sheetID++;
  historySheet.close();
  if (catalog && !$('directory').hidden) drawDirectory();
  content.replaceChildren();
  discardStaleMedia();
  bottom.replaceChildren();
  $('historyBack').onclick = null;
  $('historyTitle').textContent =
    $('historyScope').textContent =
    $('historyError').textContent =
      '';
}
function sheet(title, sub, back) {
  approvalReview = null;
  if (manager.open) dismissManager();
  const id = ++sheetID;
  $('historyTitle').textContent = title;
  $('historyScope').textContent = sub;
  $('historyBack').hidden = !back;
  $('historyBack').onclick = back || null;
  $('historyError').hidden = true;
  content.replaceChildren();
  bottom.replaceChildren();
  discardStaleMedia();
  if (!historySheet.open) historySheet.showModal();
  $('historyClose').focus({ preventScroll: true });
  historySheet.scrollTop = 0;
  return id;
}
function report(id, e) {
  if (id !== sheetID) return;
  if (e.status === 401) {
    clearLogin();
    show(e.message);
    return;
  }
  $('historyError').textContent = e.status ? e.message : '连接中断，请刷新后再试。';
  $('historyError').hidden = false;
}

// Only the structured, time-limited request in a live chat is actionable.
// Never infer a tool or an approval from notification text or imported history.
let approvalReview = null;
const submittedApprovals = new Map();
function approvalFields(item, decision) {
  const a = item.approval;
  const prefix = a.live ? ['agentnote.approval.v2', a.reject] : ['agentnote.approval.v1'];
  if (a.live && a.prefix) prefix.push(a.prefix);
  return [...prefix, item.id, item.session, item.project,
    a.tool, a.command, a.reason, decision];
}
function approvalSeconds(item) {
  const a = item?.approval;
  if (!a || taskClock === null || !Number.isSafeInteger(a.expires_at)) return 0;
  return Math.max(0, Math.ceil(a.expires_at - taskClock - performance.now() / 1000));
}
function actionable(item) {
  const a = item?.approval;
  return item?.category === 'permission' && !item.history && item.device && item.project &&
    item.session && a?.state === 'waiting' && !item.approval_handled &&
    (a.tool === 'Bash' || a.tool === 'apply_patch') &&
    (!a.live || a.reject === 'cancel' || a.reject === 'decline') &&
    typeof a.command === 'string' && a.command.trim() && typeof a.reason === 'string' &&
    !/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f\u202a-\u202e\u2066-\u2069]/.test(a.command + a.reason) &&
    /^[a-f0-9]{24}$/.test(a.key_id) && approvalSeconds(item) > 0 &&
    !submittedApprovals.has(item.id);
}
function approvalTime(item) {
  const elapsed = Math.max(0, Math.floor(taskClock + performance.now() / 1000 - item.created_at));
  return '已等待 ' + (elapsed >= 60 ? Math.floor(elapsed / 60) + ' 分 ' : '') + elapsed % 60 + ' 秒';
}
function approvalStatus(item) {
  if (item?.approval_kind === 'closed') return '本次申请已结束或已失效。';
  if (item?.approval?.live && !approvalSeconds(item)) return '暂时无法确认原申请，请刷新后重试。';
  if (item?.approval_handled === 'prefix') return '电脑已核验 · 允许并提交前缀规则';
  if (item?.approval_handled === 'allow') return '电脑已核验 · 仅允许本次';
  if (item?.approval_handled === 'deny') return '电脑已核验 · 已拒绝';
  if (item?.approval && !approvalSeconds(item)) return '申请已过期，请在电脑核对。';
  if (item?.approval?.state === 'decided') return '已提交，等待电脑核验';
  const state = submittedApprovals.get(item?.id);
  if (state) return state.text;
  if (!item?.approval) return '申请已失效，请在电脑核对。';
  return '请在电脑核对权限申请。';
}
function tickApprovals() {
  for (const [id, record] of submittedApprovals)
    if (performance.now() >= record.until) submittedApprovals.delete(id);
  if (thread?.chat) {
    for (const control of $('cards').querySelectorAll('[data-approval]')) {
      const item = items.find((i) => i.id === control.dataset.approval);
      const active = actionable(item);
      const text = active ? '核对申请 · ' + approvalTime(item) : approvalStatus(item);
      control.disabled = !active;
      if (control.textContent !== text) control.textContent = text;
    }
  }
  approvalReview?.();
}
function approvalCard(item) {
  const box = element('aside', 'chat-notice approval-card', '');
  box.append(icon('lock'), element('b', '', '权限申请'));
  if (actionable(item)) {
    const a = item.approval;
    const open = button('核对申请', '', () => reviewApproval(items.find((i) => i.id === item.id)));
    open.dataset.approval = item.id;
    box.append(element('b', '', a.tool), element('p', '', a.reason), open);
  } else box.append(element('span', '', approvalStatus(item)));
  return box;
}
function reviewApproval(item) {
  if (!actionable(item)) return show(approvalStatus(item));
  const auth = token, chat = thread, a = item.approval;
  const patch = a.tool === 'apply_patch';
  const view = sheet(patch ? '允许应用此补丁吗？' : '允许执行这条命令吗？', '会话 ' + item.session.slice(-6));
  const current = () => view === sheetID && auth === token && chat === thread;
  const deadline = element('span', 'approval-clock', '');
  const header = element('div', 'row', '');
  const scope = element('div', 'approval-scope', '');
  scope.append(icon('desktop'), element('b', '', deviceTitle(item)), icon('project'), element('span', '', item.project));
  header.append(element('b', '', a.tool), deadline);
  const form = element('div', 'approval-review', '');
  const operation = element('section', 'approval-operation', '');
  const description = element('div', 'row', '');
  const copy = copyControl(a.command, patch ? '复制补丁' : '复制命令');
  compactAction(copy, 'copy');
  description.append(icon(patch ? 'file' : 'shell'), element('b', '', patch ? '完整补丁' : '完整命令'), copy);
  operation.append(description, element('pre', 'history-command', a.command));
  const risk = note(patch
    ? '允许后，电脑可能放宽沙箱限制并按补丁修改文件。请核对路径和所有改动。'
    : '允许执行可能放宽沙箱限制，命令可联网或修改文件。请核对命令、路径和参数。');
  form.append(scope, header, element('p', '', a.reason || '电脑未提供操作说明。'), operation, risk);
  content.append(form);
  let busy = false, decision = null;
  const fail = (message) => report(view, { status: 409, message });
  const verifier = projectVerifier({ ...item, key_id: a.key_id }, form, update, fail);
  const canSave = a.live && !patch && Array.isArray(a.prefix) && a.prefix.length &&
    a.prefix.every((arg) => typeof arg === 'string' && arg.trim());
  const save = button('始终允许此命令前缀…', 'prefix-choice', () => confirm('prefix'));
  const rule = element('section', 'prefix-rule', '');
  const ack = element('label', 'prefix-ack', '');
  const understood = document.createElement('input');
  understood.type = 'checkbox';
  understood.onchange = update;
  if (canSave) {
    rule.append(element('b', '', '将保存到电脑的 Codex 用户规则'),
      element('pre', 'history-command', JSON.stringify(a.prefix)),
      element('p', '', '以这些参数开头的命令，后续参数可以不同。其他项目也可能生效。关闭手机审批不会删除已保存的规则。'));
    ack.append(understood, document.createTextNode('我已核对前缀，允许其在其他项目生效'));
    rule.append(ack);
    form.append(save, rule);
  }
  const cancelTurn = a.live && a.reject === 'cancel';
  if (cancelTurn) form.append(note('此操作没有单独跳过选项，拒绝会取消本轮执行。'));
  const choose = button(cancelTurn ? '拒绝并取消本轮' : '拒绝', '', () => confirm('deny'));
  const allow = button('仅允许这一次', 'solid', () => confirm('allow'));
  const cancel = button('返回核对', 'plain', () => confirm(null));
  const send = button('', 'solid', submit);
  const question = element('p', 'approval-confirm', '');
  form.append(question);
  function unchanged() {
    const now = items.find((i) => i.id === item.id);
    return current() && actionable(now) && sameChat(now, item) && now.approval.key_id === a.key_id &&
      now.approval.live === a.live && now.approval.reject === a.reject &&
      JSON.stringify(now.approval.prefix) === JSON.stringify(a.prefix) &&
      (a.live || now.approval.expires_at === a.expires_at) && now.approval.tool === a.tool &&
      now.approval.command === a.command && now.approval.reason === a.reason;
  }
  function end(text, status) {
    if (!current()) return;
    approvalReview = null;
    verifier.close();
    content.replaceChildren(note(text, status));
    bottom.replaceChildren();
    primary('返回对话', closeHistory);
  }
  function update() {
    if (!current() || !form.isConnected) return;
    if (!busy && !unchanged()) {
      const now = items.find((i) => i.id === item.id);
      end(!now || actionable(now) ? '申请已变化，请返回对话重新核对。' : approvalStatus(now), 'desktop');
      return;
    }
    deadline.textContent = approvalTime(items.find((i) => i.id === item.id) || item);
    choose.disabled = allow.disabled = cancel.disabled = save.disabled = understood.disabled = busy;
    send.disabled = busy || !verifier.ready() || (decision === 'prefix' && (!canSave || !understood.checked));
  }
  function confirm(value) {
    if (busy || !current()) return;
    decision = value;
    save.hidden = !!value;
    rule.hidden = value !== 'prefix';
    understood.checked = false;
    question.hidden = !decision;
    $('historyError').hidden = true;
    if (value) {
      const yes = value === 'allow';
      send.textContent = yes ? '确认允许一次' : cancelTurn ? '确认拒绝并取消' : '确认拒绝';
      question.textContent = yes ? '仅允许上面这一次操作？' : cancelTurn ? '拒绝本次操作并取消当前回合？' : '拒绝上面这一次操作？';
      if (value === 'prefix') {
        send.textContent = '确认永久允许';
        question.textContent = '允许本次执行，并保存以上命令前缀？';
      }
      // Switch sides so a second tap on the same spot never confirms.
      bottom.replaceChildren(...(yes ? [send, cancel] : [cancel, send]));
      question.scrollIntoView({ block: 'center' });
    } else bottom.replaceChildren(choose, allow);
    update();
  }
  async function submit() {
    if (busy || !decision || send.disabled || !unchanged()) return update();
    busy = true;
    update();
    $('historyError').hidden = true;
    const request = { action: 'approval_decide', id: item.id, decision };
    try {
      if (!(await verifier.sign(request)) || !current()) return;
      if (!(await sync()) || !unchanged()) {
        if (current()) end('未提交决定，请刷新并核对电脑上的申请。', 'desktop');
        return;
      }
      // A lost response is not permission to replay this decision.
      const record = { until: performance.now() + approvalSeconds(items.find((i) => i.id === item.id)) * 1000, text: '正在提交…' };
      submittedApprovals.set(item.id, record);
      const result = await api('preferences', request);
      if (result.ok !== true || result.state !== 'decided') throw new Error('ack');
      record.text = '已提交，等待电脑核验';
      end(record.text, 'check');
    } catch (e) {
      const record = submittedApprovals.get(item.id);
      if (record) record.text = '未确认提交结果，请在电脑核对。';
      if (current()) {
        if (e.status === 401) return report(view, e);
        end(e.status ? e.message : record?.text || '项目验证失败，请在电脑核对。', 'desktop');
      }
    } finally {
      busy = false;
      update();
    }
    if (token === auth) await sync();
  }
  approvalReview = update;
  confirm(null);
  verifier.open();
}
$('historyClose').onclick = closeHistory;
historySheet.oncancel = (e) => {
  e.preventDefault();
  if (!$('historyClose').disabled) closeHistory();
};
function historyMenu(row, project) {
  const menu = $('historyActions');
  menu.hidden = !historyEnabled || !row.project || !!row.temporary;
  menu.replaceChildren();
  if (menu.hidden) return;
  const back = () => {
    closeHistory();
    manage(row, project);
  };
  if (project) {
    menu.append(toolRow('查找电脑端对话', 'desktop', () => discover(row, back)));
  } else {
    menu.append(
      toolRow('同步历史记录', 'history', () => syncOptions(row, back)),
      toolRow(
        '管理云端记录',
        'storage',
        () => detailsFor(row, back),
        '查看占用、选择消息或清空对话',
      ),
    );
  }
}
$('importOlder').onclick = () => syncOptions(thread.info);
$('storageSettings').onclick = () => storage();
function permissionHelp(row) {
  if (historyProjects.some((r) => sameProject(r, row))) return false;
  content.append(
    note(
      '请在电脑的项目目录执行以下命令，确认授权后保持 Bridge 运行。授权独立于手机续聊。',
      'desktop',
    ),
    element('code', 'history-command', '"$PY" -IB "$MANAGE" mobile history on'),
    note('完成后回到对话目录刷新，再打开此页面。', 'refresh'),
  );
  primary('返回', closeHistory);
  return true;
}
function discover(row, back) {
  if (!row) return;
  if (pendingHistory.has(historyKey(row, true)))
    return requestHistory(row, { kind: 'discover' }, () => discover(row, back));
  sheet('查找电脑端对话', projectPath(row), back);
  if (permissionHelp(row)) return;
  const opts = { kind: 'discover' };
  if (historyTitles) {
    opts.titles = true;
    const label = element('label', 'include-input', '');
    const preview = element('input', '', '');
    preview.type = 'checkbox';
    preview.disabled = !historyProjects.find((r) => sameProject(r, row))?.prompts;
    preview.onchange = () => (opts.prompts = preview.checked);
    label.append(preview, document.createTextNode('无标题时显示首条提问开头'));
    content.append(
      note(
        '本次查找会将 Codex 标题和更新时间发送到云端。选中对话并确认同步后，才会导入问答。',
        'desktop',
      ),
      label,
      element(
        'p',
        'option-hint',
        preview.disabled
          ? '需在电脑授权输入同步，并在手机开启项目开关。'
          : '仅本次查找，未命名对话会上传最多 48 个字符。',
      ),
    );
  } else {
    content.append(
      note('先获取此项目的对话列表。选中具体对话并确认同步后，才会读取其内容。', 'desktop'),
    );
  }
  primary('查找对话', () => requestHistory(row, opts, () => discover(row, back)));
}
function discoverResults(row, list, back, query = '') {
  sheet('电脑端对话', projectPath(row), back);
  if (!list.length) {
    content.append(note('没有找到可读取的对话。请核对项目目录和电脑上的 Codex 账户。', 'desktop'));
    primary('返回', back);
    return;
  }
  const field = element('label', 'discovery-search', '');
  const search = element('input', '', '');
  search.type = 'search';
  search.autocomplete = 'off';
  search.placeholder = '搜索标题或对话编号';
  search.setAttribute('aria-label', search.placeholder);
  search.value = query;
  field.append(icon('search'), search);
  const tally = element('p', 'section-label', '');
  tally.setAttribute('aria-live', 'polite');
  const choices = element('div', 'device-choices discovery-choices', '');
  content.append(field, tally, choices);
  const rows = [];
  for (const entry of [...list].sort((a, b) => b.updated - a.updated)) {
    const target = { ...row, ...entry };
    const known = catalog.find((r) => sameChat(r, target));
    const suffix = entry.session.slice(-6);
    const fallback = '对话 ' + suffix;
    const title = entry.title && entry.title !== fallback ? entry.title : '';
    const alias = known?.custom_title || '';
    const label = title || alias || entry.preview || fallback;
    const detail = [
      new Date(entry.updated * 1000).getFullYear() + '/' + stamp(entry.updated),
      known?.count ? '已有 ' + known.count + ' 轮' : '可同步',
    ];
    if (title && alias && alias !== title) detail.push('手机名 ' + alias);
    if (!title && !alias && entry.preview) detail.push('提问开头');
    const option = toolRow(
      label,
      'chat',
      () =>
        syncOptions({ ...(known || target), discoveryTitle: label }, () =>
          discoverResults(row, list, back, search.value),
        ),
      detail.join(' · '),
    );
    rows.push({ option, text: [label, alias, suffix].join(' ').toLowerCase() });
    choices.append(option);
  }
  const filter = () => {
    const value = search.value.trim().toLowerCase();
    let count = 0;
    for (const { option, text } of rows) {
      option.hidden = !text.includes(value);
      if (!option.hidden) count++;
    }
    tally.textContent = count ? '找到 ' + count + ' 个对话 · 选择一个同步' : '没有匹配的对话';
  };
  search.oninput = filter;
  filter();
}
function dateInput(label, value) {
  const holder = element('label', '', label);
  const d = element('input', '', '');
  d.type = 'date';
  d.value = value;
  holder.append(d);
  return holder;
}
function historyKey(row, discovery, target) {
  // Connection and recovery must never reuse an ordinary sync or each other.
  return JSON.stringify([deviceId(row), row.project, discovery ? null : row.session, target]);
}
const stopDisabledHint = '请在通知设置或项目规则中将「回合结束」改为静默或推送，再继续对话。';
// Only the server can confirm whether this failed turn may be followed by a
// new one. Never infer it from an error string, a timeout or a missing answer.
function canContinue(item) {
  const step = item?.followup;
  return !!(
    step?.can_continue === true && step.id && step.text &&
    (step.status === 'failed' || step.status === 'expired') &&
    !step.result_id && !step.history_result_id &&
    item.category === 'stop' && !item.history && !item.stop_disabled && permissionMode(item)
  );
}
function canRetry(item) {
  const step = item?.followup;
  return !!(
    step?.not_submitted === true && step.retryable === true && step.status === 'failed' &&
    step.id && step.text && !step.result_id && !step.history_result_id &&
    item.category === 'stop' && !item.history && !item.mobile_start && !item.stop_disabled && permissionMode(item)
  );
}
function retryButton(item) {
  const action = button('重试这条消息', 'retry-turn', () => confirmRetry(item));
  action.prepend(icon('refresh'));
  return action;
}
function confirmRetry(item) {
  const auth = token;
  const step = item.followup;
  const key = conversationKey(item, false, step.id);
  if (sending.has(key)) return show('正在提交，请稍候。');
  const view = sheet('重试这条消息', projectPath(item) + ' · 会话 ' + item.session.slice(-6));
  const current = () => view === sheetID && auth === token;
  const fail = (message) => report(view, { status: 400, message });
  const inherit = permissionMode(item) === 'inherit';
  content.append(
    permissionBadge(item),
    element('div', 'user-message', step.text),
    ...(step.model ? [note('沿用上次选择 ' + modelLabel(step.model, step.effort))] : []),
    note(inherit
      ? '将原消息发到同一对话。Codex 可按电脑授权修改文件或执行命令。'
      : '将原消息发到同一对话，按只读权限执行。', 'desktop'),
  );
  const form = element('div', '', '');
  content.append(form);
  const verifier = inherit ? projectVerifier(item, form, update, fail) : null;
  const send = primary(inherit ? '按电脑权限重试' : '确认只读重试', submit);
  function update() {
    send.disabled = sending.has(key) || (inherit && !verifier.ready());
  }
  function unchanged() {
    const latest = items.find((i) => i.id === item.id);
    return canRetry(latest) && conversationKey(latest, false, step.id) === key &&
      latest.followup.id === step.id && latest.followup.text === step.text;
  }
  update();
  verifier?.open();
  async function submit() {
    if (send.disabled || sending.has(key) || !current()) return;
    if (containsSecret(step.text)) return fail('原消息中可能包含验证码或令牌，未重试。');
    if (!unchanged()) return fail('会话状态已变化，请返回查看最新消息。');
    if (!crypto.randomUUID) return fail('请使用 HTTPS 安全连接后重试。');
    const previous = retryIds.get(key);
    // A dropped reply to this retry must reuse its own ID, not the failed one.
    const request = previous?.retry_of === step.id && previous.text === step.text
      ? previous
      : {
          action: 'continue',
          id: crypto.randomUUID(),
          retry_of: step.id,
          text: step.text,
          ...(step.model ? { model: step.model, effort: step.effort } : {}),
          ...(inherit ? { permission_mode: 'inherit' } : {}),
        };
    sending.add(key);
    update();
    $('historyError').hidden = true;
    try {
      if (inherit && !(await verifier.sign(request))) return;
      if (!current()) return;
      if (!unchanged()) return fail('会话状态已变化，请返回查看最新消息。');
      retryIds.set(key, request);
      await api('questions/' + encodeURIComponent(item.id) + '/reply', request);
      if (auth !== token) return;
      retryIds.delete(key);
      if (current()) closeHistory();
      show('已提交，等待发送端接收。');
    } catch (err) {
      if (auth !== token) return;
      if (err.status) report(view, err);
      else fail('未确认发送结果。请先核对进度，再次重试会沿用同一编号。');
    } finally {
      sending.delete(key);
      update();
    }
    if ((await sync()) && current() && !unchanged()) closeHistory();
  }
}
function canRecover(item) {
  const step = item?.followup;
  return !!(
    historyEnabled &&
    item?.session &&
    !item.stop_disabled &&
    item.project &&
    step?.recoverable === true &&
    step.not_submitted !== true &&
    step.id &&
    !step.result_id &&
    (step.status === 'failed' || step.status === 'expired')
  );
}
function recoveryTitle(item) {
  return item.followup.history_result_id ? '恢复本轮续聊' : '从电脑找回回答';
}
function recoveryButton(item) {
  const action = button(recoveryTitle(item), 'recover-turn', () => recoverOptions(item));
  action.prepend(icon('history'));
  return action;
}
function recoverOptions(item) {
  const step = item.followup;
  const opts = { kind: 'recover', recover_id: step.id };
  const run = () => requestHistory(item, opts, () => recoverOptions(item));
  if (pendingHistory.has(historyKey(item, false, step.id))) return run();
  sheet(recoveryTitle(item), projectPath(item));
  if (permissionHelp(item)) return;
  const badge = element('div', 'source-label', '');
  badge.append(icon('chat'), element('b', '', stamp(step.created_at) + ' · ' + step.text));
  content.append(
    badge,
    note(
      step.history_result_id
        ? '将核对原电脑上这次追问的最终回答，确认后以正常回复保存在云端，恢复续聊。不会重发问题。'
        : '只查找原电脑上这次追问的最终回答。找到后会作为正常回复保存在云端，不会重发问题或启动新任务。',
      'desktop',
    ),
  );
  primary(step.history_result_id ? '确认恢复' : '确认找回', run);
}
function offerRecovery(row) {
  const item = items.find((i) => canRecover(i) && sameChat(i, row));
  if (item)
    content.append(
      toolRow(
        recoveryTitle(item),
        'history',
        () => recoverOptions(item),
        item.followup.history_result_id
          ? '历史回答只供阅读，可核对原回合并恢复续聊'
          : '还未核实到本轮回答，可单独核对原回合',
      ),
    );
}
function syncOptions(row, back) {
  if (pendingHistory.has(historyKey(row, false)))
    return requestHistory(row, { kind: 'sync' }, () => syncOptions(row, back));
  sheet('同步历史记录', projectPath(row), back);
  if (permissionHelp(row)) return;
  const badge = element('div', 'source-label', '');
  badge.append(icon('chat'), element('b', '', row.discoveryTitle || topic(row)));
  content.append(badge, element('p', 'section-label', '同步范围'));
  let limit = 10;
  const limits = element('div', 'history-limits', '');
  const dates = element('div', 'history-dates', '');
  const iso = (d) =>
    new Date(d.valueOf() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  const today = new Date(),
    start = new Date();
  start.setDate(start.getDate() - 6);
  const lo = dateInput('开始日期', iso(start)),
    hi = dateInput('结束日期', iso(today));
  dates.append(lo, hi);
  dates.hidden = true;
  const select = (n) => {
    limit = n;
    dates.hidden = n !== -1;
    for (const el of limits.children)
      el.setAttribute('aria-pressed', String(el.value === String(n)));
    $('historyError').hidden = true;
  };
  for (const [n, title] of [
    [10, '最近 10 轮'],
    [30, '最近 30 轮'],
    [100, '最近 100 轮'],
    [0, '全部历史'],
    [-1, '指定日期'],
  ]) {
    const el = button(title, 'range-choice', () => select(n));
    el.value = n;
    if (n === -1) el.prepend(icon('calendar'));
    limits.append(el);
  }
  select(10);
  const include = element('label', 'include-input', '');
  const toggle = element('input', '', '');
  toggle.type = 'checkbox';
  toggle.disabled =
    !historyProjects.find((r) => sameProject(r, row))?.prompts || row.prompt_sync === false;
  include.append(toggle, document.createTextNode('同时同步历史输入'));
  const hint = element(
    'p',
    'option-hint',
    toggle.disabled
      ? '需在电脑授权输入同步，并在手机开启项目开关。'
      : '可能包含过去未上传的提问，请先确认可共享。',
  );
  content.append(
    limits,
    dates,
    include,
    hint,
    note(
      '历史仅供阅读，按时间合并去重，在云端保留 24 小时。同步不会重发问题或改变追问状态。',
      'history',
    ),
  );
  const id = sheetID;
  primary('开始同步', () => {
    const opts = { kind: 'sync', limit: Math.max(0, limit), prompts: toggle.checked };
    if (limit === -1) {
      const a = new Date(lo.lastChild.value + 'T00:00:00'),
        b = new Date(hi.lastChild.value + 'T00:00:00');
      if (!(a <= b && a.getTime() >= 0))
        return report(id, { status: 422, message: '请按先后顺序选择开始和结束日期。' });
      b.setDate(b.getDate() + 1);
      opts.from_ts = Math.floor(a.getTime() / 1000);
      opts.to_ts = Math.floor(b.getTime() / 1000);
    }
    requestHistory(row, opts, () => syncOptions(row, back));
  });
}
// Track accepted requests in memory. Reopening resumes status checks without
// uploading the same data twice or creating another job in the background.
async function requestHistory(row, opts, back) {
  const scope = scopeOf(row);
  const isDiscovery = opts.kind === 'discover';
  if (isDiscovery) delete scope.session;
  const recovering = opts.kind === 'recover';
  const linking = opts.kind === 'connect';
  if (linking && thread?.desktopLive) opts = { ...opts, live: true };
  const key = historyKey(row, isDiscovery, linking ? 'connect:' + opts.latest_id : opts.recover_id);
  const missing = new Set();
  if (opts.kind === 'sync')
    for (const item of items) {
      const step = item.followup;
      if (
        step && !step.history_result_id && !step.result_id &&
        (step.status === 'failed' || step.status === 'expired') && sameChat(item, row)
      ) missing.add(step.id);
    }
  const title = linking ? '连接原会话' :
    isDiscovery ? '查找电脑端对话' : recovering ? recoveryTitle(row) : '同步历史记录';
  const id = sheet(title, projectPath(row));
  const progress = element('div', 'history-progress', '');
  progress.setAttribute('role', 'status');
  const text = element('p', '', '正在连接电脑…');
  progress.append(icon('refresh'), text);
  content.append(
    progress,
    note(linking
      ? opts.live ? '电脑将核对授权和最新回合。若正在运行，将连接到这一轮查看进展，不会发送消息。'
        : '电脑会核对项目权限和最新一轮，不会发送消息。关闭此窗口后仍会继续核对。'
      : '请保持电脑端 Bridge 在线。关闭此窗口不会取消已提交的请求。', 'desktop'),
  );
  const auth = token;
  try {
    let job = pendingHistory.get(key);
    if (!job) {
      job = api('preferences', { action: 'history_request', ...scope, ...opts });
      pendingHistory.set(key, job);
    }
    let jobID;
    try {
      jobID = (await job).id;
    } catch (e) {
      pendingHistory.delete(key);
      throw e;
    }
    while (id === sheetID && auth === token) {
      const s = await api('preferences', { action: 'history_status', id: jobID });
      if (id !== sheetID || auth !== token) return;
      if (linking && (s.kind !== 'connect' || s.id !== jobID)) {
        pendingHistory.delete(key);
        throw { status: 409, message: '无法确认原会话的连接状态，请刷新后核对。' };
      }
      if (s.status === 'running' || s.status === 'queued') {
        text.textContent =
          s.status === 'queued'
            ? '等待电脑接收…'
            : linking || recovering
              ? '正在核对电脑上的原回合…'
              : (isDiscovery ? '已找到 ' : '正在同步，已处理 ') +
                s.count +
                (isDiscovery ? ' 个对话' : ' 轮');
        await new Promise((done) => setTimeout(done, 1800));
        continue;
      }
      pendingHistory.delete(key);
      if (linking) {
        const watching = opts.live && s.watching === true;
        if (s.status !== 'completed' || (!watching && s.count !== 1))
          throw { status: 409, message: s.error || '未能连接原会话，请刷新后核对。' };
        const current = thread;
        const synced = await sync();
        if (id !== sheetID || auth !== token || current !== thread) return;
        // A receipt alone never unlocks the composer. It needs the current
        // authorized server row, just like a live desktop answer.
        if (!synced || !activeChat(row) || (watching
          ? !desktopActivity()
          : !items.some((item) => item.id === jobID && item.connected && sameChat(item, row))))
          throw { status: 409, message: '电脑已确认连接，请刷新对话以查看最新状态。' };
        closeHistory();
        if (watching) show('已连接电脑上的当前回合。');
        requestAnimationFrame(() => {
          if (thread === current) jumpToEnd();
        });
        return;
      }
      if (s.status === 'failed') {
        if (recovering && s.kind === 'recover' && s.id === jobID && s.can_continue === true) {
          await sync();
          if (id !== sheetID || auth !== token) return;
          const latest = items.find((item) => item.id === row.id);
          const ready = latest?.followup?.id === opts.recover_id && canContinue(latest);
          const detail = ready
            ? '上轮已中断，没有完整回答。原消息没有重发。可返回对话发送新消息，重发前请核对已完成的操作。'
            : '原消息没有重发。请返回对话，刷新后核对最新状态。';
          content.replaceChildren(note(detail, 'history'));
          primary('返回对话', () => {
            closeHistory();
            if (thread?.chat && sameChat(row, thread.info || { ...thread, source: thread.origin })) {
              const current = thread;
              requestAnimationFrame(() => {
                if (thread === current) jumpToEnd();
              });
            } else openThread(row);
          });
          return;
        }
        report(id, { status: 409, message: s.error || '本次历史请求未完成。' });
        const detail = recovering
          ? '问题没有重发。请先在原会话核对，若任务还在运行，可在完成后再找回。'
          : !isDiscovery && s.count
            ? '已处理 ' + s.count + ' 轮。重新同步时会自动去重。'
            : '本次操作不会删除电脑或云端的记录。';
        content.replaceChildren(note(detail, 'history'));
        if (recovering && !row.followup.history_result_id)
          content.append(toolRow('同步历史记录', 'history', () => syncOptions(row, back), '从电脑读取已完成的回答，仅供查看'));
        if (opts.kind === 'sync') offerRecovery(row);
        if (!isDiscovery && s.reselect) {
          content.append(toolRow('查找电脑端对话', 'desktop', () => discover(row, back)));
        }
        primary('返回', back);
        return;
      }
      if (s.status !== 'completed')
        throw { status: 409, message: s.error || '请求已过期，请确认电脑在线后重试。' };
      if (isDiscovery) return discoverResults(row, s.entries || [], back);
      if (recovering && (s.kind !== 'recover' || s.id !== jobID || s.count !== 1 || !s.recovered_id))
        throw { status: 409, message: '未能确认本轮回答。请刷新对话并在电脑上核对。' };
      // Only the server can verify the link between a historical answer and
      // a phone request. A positive import count alone says nothing about it.
      await sync();
      if (id !== sheetID || auth !== token) return;
      const linked = items.find((i) => missing.has(i.followup?.id) && i.followup.history_result_id);
      const answerId = recovering ? s.recovered_id : linked?.followup.history_result_id;
      let message;
      if (recovering) message = '已找回这轮回答，原问题没有重发。';
      else if (linked) message = '已从历史找回回答。它会显示在原追问下方，仅供阅读。';
      else if (!s.count) message = '所选范围内没有可同步的已完成回答。请核对同步范围和电脑端原会话。';
      else if (items.some((i) => missing.has(i.followup?.id) && !i.followup.result_id))
        message = '已处理 ' + s.count + ' 轮历史，暂未匹配到缺失的回答。请核对原会话和同步范围。';
      else message = '历史同步完成，已处理 ' + s.count + ' 轮。相同记录只显示一次。';
      content.replaceChildren(note(message, s.count ? 'check' : 'history'));
      if (!recovering) offerRecovery(row);
      primary(recovering ? '查看回答' : '查看对话', async () => {
        closeHistory();
        if (thread?.chat && sameChat(row, thread.info || { ...thread, source: thread.origin })) {
          const current = thread;
          await sync();
          if (thread !== current) return;
          const answer = materialize(answerId);
          if (answer) answer.scrollIntoView({ block: 'start' });
          else if (recovering) jumpToEnd();
          else window.scrollTo(0, 0);
        } else openThread(row, !recovering);
      });
      return;
    }
  } catch (e) {
    if (id !== sheetID) return;
    if (e.status === 404 || e.status === 403) pendingHistory.delete(key);
    report(id, e);
    if (id !== sheetID) return;
    if (linking) {
      content.replaceChildren(
        note('请检查 Bridge 是否在线、项目是否开启历史读取和手机追问。连接运行中的回合需要电脑和云端都支持此功能。', 'desktop'),
        toolRow('同步历史记录', 'history', () => syncOptions(row, back), '先查看电脑上的最新回答'),
      );
      primary('返回对话', back);
      return;
    }
    content.replaceChildren(
      note(
        recovering
          ? '请确认电脑端已升级至 v0.7.3 或更高版本，已授权历史读取且 Bridge 正在运行。原问题不会重发。'
          : '请检查电脑端项目授权、Bridge 和网络。',
        'desktop',
      ),
    );
    if (opts.kind === 'sync') offerRecovery(row);
    primary('返回', back);
  }
}

function sumBytes(rows, field = 'bytes') {
  return rows.reduce((n, r) => n + (r[field] || 0), 0);
}
// A deliberate, read-only local snapshot. Keep separate from the shell cache,
// login and drafts. Only a remembered credential can open its encrypted rows.
// Do not store raw API responses, verification codes or executable actions.
let localShelf;
function shelfDatabase() {
  if (!localShelf) localShelf = new Promise((resolve, reject) => {
    const request = indexedDB.open('agentnote.offline', 1);
    request.onupgradeneeded = () => {
      const store = request.result.createObjectStore('copies', {keyPath:'key'});
      store.createIndex('owner','owner');
    };
    request.onerror = request.onblocked = () => reject(new Error('未能打开本机存储'));
    request.onsuccess = () => {
      const db = request.result;
      db.onversionchange = () => { db.close(); localShelf = null; };
      resolve(db);
    };
  });
  return localShelf;
}
async function shelfTransaction(mode, run) {
  const database = await shelfDatabase();
  return new Promise((resolve,reject) => {
    const tx = database.transaction('copies',mode);
    const request = run(tx.objectStore('copies'));
    tx.oncomplete = () => resolve(request?.result);
    tx.onabort = () => reject(tx.error);
  });
}
async function shelfIdentity(auth) {
  if (!auth || auth !== savedLogin('localStorage') || auth !== storedToken() || (token && auth !== token))
    throw new Error('离线保存仅适用于选择了「保持登录」的私人设备。');
  const owner = await fingerprint(utf8.encode(auth));
  const material = await crypto.subtle.importKey('raw',utf8.encode(auth),'HKDF',false,['deriveKey']);
  const key = await crypto.subtle.deriveKey({
    name:'HKDF',hash:'SHA-256',salt:utf8.encode('agentnote.offline.v1'),info:utf8.encode(location.origin),
  },material,{name:'AES-GCM',length:256},false,['encrypt','decrypt']);
  return {auth,owner,key};
}
function shelfActive(identity) {
  return identity.auth === savedLogin('localStorage') && identity.auth === storedToken() &&
    (!token || identity.auth === token);
}
async function clearShelf(owner, keys) {
  if (!owner || !window.indexedDB) return;
  await shelfTransaction('readwrite',store => {
    const cursor = store.index('owner').openKeyCursor(owner);
    cursor.onsuccess = () => {
      const row = cursor.result;
      if (!row) return;
      if (!keys || keys.has(row.primaryKey)) store.delete(row.primaryKey);
      row.continue();
    };
  });
}
function shelfProblem() { show('无法访问离线副本，请检查本机存储空间和浏览器权限。'); }
async function saveOffline(record, data) {
  if (!token || token !== savedLogin('localStorage') || storedToken() !== token)
    return show('请在私人设备上勾选「保持登录」后再保存。');
  const auth = token;
  if (!confirm('将这份内容保存到当前浏览器？能够打开此登录的人也能查看。离线副本不会随云端自动更新，退出登录时清除。')) return;
  try {
    const identity = await shelfIdentity(auth);
    const key = await fingerprint(utf8.encode(JSON.stringify([identity.owner,record.kind,record.id])));
    const encrypt = async (part, bytes) => {
      const iv = crypto.getRandomValues(new Uint8Array(12));
      const buffer = await crypto.subtle.encrypt({name:'AES-GCM',iv,additionalData:utf8.encode(key+part)},identity.key,bytes);
      return {iv,buffer};
    };
    const details = await encrypt('meta',utf8.encode(JSON.stringify({...record,at:Date.now()})));
    const bytes = data instanceof File ? await data.arrayBuffer() : utf8.encode(JSON.stringify(data));
    const encrypted = await encrypt('body',bytes);
    if (!shelfActive(identity) || token !== auth) return;
    await shelfTransaction('readwrite',store => store.put({
      key,owner:identity.owner,size:bytes.byteLength,details,file:new Blob([encrypted.buffer]),iv:encrypted.iv,
    }));
    if (auth === token) show('已保存到「设置 → 离线阅读」。');
  } catch { shelfProblem(); }
}
function offlineChat(row) {
  if (!activeChat(row) || thread.fromCache) return show('请先打开对话并完成同步。');
  const turns = items.filter(i => i.category === 'stop' && (i.full_text || i.body)).map(i => ({
    time:i.created_at, prompt:i.desktop_prompt || '', text:i.full_text || i.body,
    follow:i.followup?.text || '',
  })).reverse();
  if (!turns.length) return show('这段对话暂无可保存的回答。');
  const scope = thread.hasMore ? '仅已加载的 ' + turns.length + ' 条回答，未含更早记录' :
    '已加载的 ' + turns.length + ' 条回答';
  closeHistory();
  dismissManager();
  saveOffline({kind:'对话',id:routeOf(row),title:topic(row),group:projectPath(row),
    range:scope + ' · 附件需另存'}, turns);
}
async function readShelf() {
  const view = sheet('离线阅读','正在读取本机副本…');
  const back = () => readShelf();
  if (!storedToken() || storedToken() !== savedLogin('localStorage')) {
    $('historyScope').textContent = '仅限私人设备';
    content.append(note('勾选「保持登录」后，可在对话管理或收藏详情里选择离线保存。'));
    return;
  }
  try {
    const identity = await shelfIdentity(storedToken());
    const copies = await shelfTransaction('readonly',store => store.index('owner').getAll(identity.owner));
    const valid = () => sheetID === view && shelfActive(identity);
    if (!valid()) return;
    async function decrypt(row, part, encrypted) {
      const bytes = await crypto.subtle.decrypt({
        name:'AES-GCM',iv:encrypted.iv,additionalData:utf8.encode(row.key+part),
      },identity.key,encrypted.buffer);
      if (!shelfActive(identity)) throw new Error();
      return bytes;
    }
    const rows = [];
    for (const row of copies) {
      try {
        const details = await decrypt(row,'meta',row.details);
        rows.push({...JSON.parse(new TextDecoder().decode(details)), row});
      } catch { /* damaged records can still be removed with clear all */ }
    }
    if (!valid()) return;
    $('historyScope').textContent = copies.length + ' 份 · ' + byteSize(copies.reduce((sum,r) => sum+r.size,0));
    content.append(note('仅限本机阅读。清理不影响草稿、云端内容和电脑原件。设备离线时无法接收撤权或删除通知。'));
    if (!copies.length) content.append(note('暂无副本。请在对话管理、收藏详情或已打开的附件中选择离线保存。','bookmark'));
    async function remove(list) {
      if (!shelfActive(identity) || !confirm('清理选中的 ' + list.length + ' 份离线副本？草稿、云端和电脑记录会保留。')) return;
      try {
        await clearShelf(identity.owner, new Set(list.map(r => r.key)));
        if (shelfActive(identity)) back();
      } catch { shelfProblem(); }
    }
    async function open(entry) {
      const {row,title,kind,range,at} = entry;
      const id = sheet(title,kind + ' · ' + stamp(at / 1000),back);
      try {
        const bytes = await decrypt(row,'body',{iv:row.iv,buffer:await row.file.arrayBuffer()});
        if (id !== sheetID) return;
        const label = note(range || '本机副本 · 只读','bookmark');
        content.append(label);
        if (entry.type) {
          const file = new File([bytes], title, {type:entry.type});
          if (entry.type.startsWith('image/')) {
            const img = await readPicture(file);
            if (id !== sheetID) return;
            img.alt = title;
            img.className = 'offline-picture';
            content.append(img);
          }
          content.append(button('保存到设备查看','solid',() => saveFile(file,false,label)));
        } else {
          const turns = JSON.parse(new TextDecoder().decode(bytes));
          for (const turn of turns) {
            const card = element('article','agent-text saved-answer','');
            if (turn.prompt) card.append(element('p','user-message',turn.prompt));
            card.append(markdown(turn.text));
            if (turn.follow) card.append(element('p','user-message',turn.follow));
            content.append(card);
          }
        }
        bottom.append(button('移除此副本','plain warn-row',() => remove([row])));
      } catch { if (id === sheetID) content.append(note('此副本无法打开，请联网后重新保存。')); }
    }
    rows.sort((a,b) => b.at - a.at);
    for (const [group,entries] of groupBy(rows, item => item.group)) {
      const heading = element('div','row offline-project','');
      heading.append(element('b','',group),button('清理本组','plain',() => remove(entries.map(e => e.row))));
      content.append(heading);
      for (const e of entries)
        content.append(toolRow(e.title,e.type ? 'file' : 'bookmark',() => open(e),
          [e.kind,stamp(e.at/1000),byteSize(e.row.size),e.range].filter(Boolean).join(' · ')));
    }
    if (copies.length) bottom.append(button('清理全部副本','plain warn-row',() => remove(copies)));
    if (!token) bottom.append(button('退出登录','plain',async () => {
      if (!confirm('退出并清除这台设备的离线副本和草稿？')) return;
      await clearShelf(identity.owner);
      if (shelfActive(identity)) { workStore = identity.owner; clearLogin(); }
    }));
  } catch {
    if (sheetID === view) $('historyScope').textContent = '本机存储不可用，请检查浏览器权限。';
  }
}
$('offlineShelf').onclick = $('offlineStartup').onclick = readShelf;

function storageSummary(total, historyBytes) {
  const box = element('div', 'storage-summary', '');
  box.append(element('span', '', '云端消息占用'), element('strong', '', byteSize(total)));
  const meter = element('progress', '', '');
  meter.max = Math.max(total, 1);
  meter.value = Math.max(0, total - historyBytes);
  meter.setAttribute('aria-label', '日常消息占比');
  meter.hidden = !total;
  const list = element('div', 'storage-keys', '');
  list.append(
    element('span', '', '日常 ' + byteSize(total - historyBytes)),
    element('span', '', '历史 ' + byteSize(historyBytes)),
  );
  box.append(meter, list);
  return box;
}
async function storage(row = null, project = false) {
  const back = project ? () => storage(row) : row ? () => storage() : null;
  const id = sheet(
    '存储空间',
    project ? projectPath(row) : row ? deviceTitle(row) : '当前账户 · 云端',
    back,
  );
  content.append(element('p', 'section-label', '正在统计消息…'));
  try {
    const data = await api('preferences', { action: 'storage' });
    if (id !== sheetID) return;
    const rows = data.rows.filter(
      (r) => !row || (project ? sameProject(r, row) : deviceId(r) === deviceId(row)),
    );
    content.replaceChildren(
      storageSummary(
        row ? sumBytes(rows) : data.bytes,
        row ? sumBytes(rows, 'history_bytes') : data.history_bytes,
      ),
    );
    if (!row && workStore) {
      content.append(toolRow('清理本机浏览缓存', 'trash', () => {
        positions.clear();
        localWork((work) => { work.index = null; work.positions = []; });
        show('已清理本机项目预览和阅读位置，保留草稿。');
      }, '仅清理项目预览与阅读位置，保留未发送的草稿'));
    }
    content.append(element('p', 'section-label', project ? '对话' : row ? '项目' : '设备'));
    const groups = groupBy(rows, project ? (r) => r.session : row ? (r) => r.project : deviceId);
    const list = element('div', 'space-list', '');
    for (const g of [...groups.values()].sort((a, b) => sumBytes(b) - sumBytes(a))) {
      const first = g[0],
        name = project ? topic(first) : row ? first.project : deviceTitle(first);
      const extra = project
        ? first.count + ' 轮'
        : (row ? '' : new Set(g.map((r) => r.project)).size + ' 个项目 · ') + g.length + ' 个对话';
      const el = toolRow(
        name,
        project ? 'chat' : row ? 'project' : 'desktop',
        () => (project ? detailsFor(first, () => storage(row, true)) : storage(first, !!row)),
        extra,
      );
      el.lastChild.before(element('b', 'bytes', byteSize(sumBytes(g))));
      list.append(el);
    }
    if (!rows.length) list.append(element('p', 'option-hint', '暂无可管理的记录。'));
    content.append(
      list,
      note('按消息文本估算，不含数据库和备份。历史缓存自同步起保留 24 小时。', 'history'),
    );
  } catch (e) {
    report(id, e);
  }
}
async function detailsFor(scope, back) {
  const id = sheet('管理云端记录', projectPath(scope), back);
  content.append(element('p', 'section-label', '正在读取对话信息…'));
  try {
    const data = await api('preferences', { action: 'storage' });
    if (id !== sheetID) return;
    const row = data.rows.find((r) => sameChat(r, scope));
    if (!row) {
      content.replaceChildren(note('记录已过期或已移除。'));
      return;
    }
    const again = () => detailsFor(row, back);
    const about = element('div', 'record-details', '');
    about.append(element('b', '', topic(row)));
    for (const [k, v] of [
      ['会话编号', '…' + row.session.slice(-6)],
      ['云端记录', row.count + ' 轮 · ' + byteSize(row.bytes)],
      ['其中历史缓存', row.history_count + ' 轮 · ' + byteSize(row.history_bytes)],
      ['上次同步历史', row.last_sync ? stamp(row.last_sync) : '暂无'],
    ]) {
      const line = element('div', 'row', '');
      line.append(element('span', '', k), element('span', '', v));
      about.append(line);
    }
    content.replaceChildren(about);
    if (row.bytes || row.count) {
      content.append(
        toolRow('选择消息', 'select', () => chooseTurns(row, again), '按轮次选择，可多选'),
      );
      if (row.history_count)
        content.append(
          toolRow(
            '清理历史缓存',
            'history',
            () => confirmErase(row, 'history', again),
            byteSize(row.history_bytes) + ' · 保留日常消息',
          ),
        );
      content.append(
        toolRow(
          '清空云端记录',
          'trash',
          () => confirmErase(row, 'all', again),
          '保留名称、置顶和对话入口',
          'warn-row',
        ),
      );
    } else {
      content.append(
        toolRow(
          '移除空对话入口',
          'trash',
          () => confirmErase(row, 'forget', again),
          '同时移除云端名称和置顶',
          'warn-row',
        ),
      );
    }
    content.append(note('仅管理此账户的云端副本，不会改动电脑上的 Codex 会话。', 'desktop'));
  } catch (e) {
    report(id, e);
  }
}
function chooseTurns(row, back) {
  const id = sheet('选择消息', projectPath(row), back);
  const selectAll = button('全选本页', 'plain', () => toggleAll());
  const header = element('div', 'row', '');
  header.append(element('b', '', topic(row)), selectAll);
  content.append(header);
  const list = element('div', 'select-turns', '');
  const more = button('加载更早的记录', 'plain', () => load());
  content.append(list, more);
  const selected = new Set();
  const remove = primary(
    '删除所选记录',
    () => confirmErase(row, 'selected', () => chooseTurns(row, back), [...selected]),
    true,
  );
  let cursor, revisionKey;
  function update() {
    selectAll.textContent =
      selected.size === list.childElementCount && selected.size ? '取消全选' : '全选已加载';
    remove.textContent = selected.size ? '删除所选 ' + selected.size + ' 条记录' : '删除所选记录';
    remove.disabled = !selected.size || selected.size > 500;
    selectAll.disabled = !list.childElementCount;
  }
  function toggleAll() {
    const next = selected.size !== list.childElementCount;
    if (next && list.childElementCount > 500)
      return report(id, { status: 422, message: '每次最多选择 500 条记录。' });
    for (const box of list.querySelectorAll('input')) {
      box.checked = next;
      if (next) selected.add(box.value);
      else selected.delete(box.value);
    }
    update();
  }
  async function load() {
    more.disabled = true;
    more.textContent = '正在加载…';
    try {
      const result = await api('inbox' + chatQuery({ ...row, origin: row.source }, cursor));
      if (id !== sheetID) return;
      if (cursor && revisionKey !== result.history_revision)
        throw { status: 409, message: '记录已变化，请返回后重新选择。' };
      revisionKey = result.history_revision;
      for (const item of result.items) {
        const line = element('label', 'select-line', '');
        const check = element('input', '', '');
        check.type = 'checkbox';
        check.value = item.id;
        check.onchange = () => {
          if (check.checked && selected.size >= 500) {
            check.checked = false;
            return report(id, { status: 422, message: '每次最多选择 500 条记录。' });
          }
          if (check.checked) selected.add(item.id);
          else selected.delete(item.id);
          update();
        };
        const text = element('span', 'tool-label', '');
        const preview = item.mobile_start
          ? item.followup?.text
          : item.desktop_prompt || item.body || item.full_text || item.title;
        const kind = item.mobile_start
          ? '手机首条消息'
          : item.history
            ? '历史同步'
            : item.category === 'stop'
              ? '日常对话'
              : '提醒';
        text.append(
          element('b', '', snippet(preview).slice(0, 92) || '消息'),
          element(
            'small',
            '',
            stamp(item.created_at) +
              ' · ' +
              kind +
              (item.followup && !item.mobile_start ? ' · 含追问' : ''),
          ),
        );
        line.append(check, text);
        list.append(line);
      }
      cursor = result.items.at(-1)?.id;
      more.hidden = !result.has_more;
      update();
    } catch (e) {
      report(id, e);
    } finally {
      more.disabled = false;
      more.textContent = '加载更早的记录';
    }
  }
  update();
  load();
}
async function confirmErase(row, mode, back, ids) {
  const desc = {
    delete: ['删除对话', '将删除此对话的云端消息、归档、历史缓存、名称和置顶。', ''],
    all: ['清空云端记录', '移除此对话的所有云端消息，保留对话入口。', byteSize(row.bytes)],
    history: ['清理历史缓存', '仅移除主动同步的历史，保留日常消息。', byteSize(row.history_bytes)],
    selected: [
      '删除所选记录',
      '将移除选中的 ' + ids?.length + ' 条云端记录及其关联的追问和补充。',
      '',
    ],
    forget: ['移除空对话入口', '移除对话名称、置顶和入口。需要时可通过项目重新查找。', ''],
  }[mode];
  const id = sheet(desc[0] + '？', projectPath(row), back);
  const alert = element('div', 'erase-review', '');
  alert.append(
    icon('trash'),
    element('b', '', topic(row)),
    element('p', '', desc[1] + (desc[2] ? ' 消息文本约 ' + desc[2] + '。' : '')),
  );
  content.append(
    alert,
    note('同一账户的其他设备也会生效。电脑原始记录不受影响，仍可读取时可手动重新同步。', 'desktop'),
  );
  const copies = searchEnabled && ['delete', 'all'].includes(mode)
    ? await favoriteChoice(row, false, id) : null;
  if (sheetID !== id) return;
  const cancel = button('取消', '', back);
  bottom.append(cancel);
  const auth = token;
  const confirm = primary(
    '确认' + (mode === 'all' ? '清空' : mode === 'forget' ? '移除' : '删除'),
    async () => {
      if (id !== sheetID || auth !== token) return;
      cancel.disabled =
        confirm.disabled =
        $('historyClose').disabled =
        $('historyBack').disabled =
          true;
      try {
        const result = await api('preferences', {
          action: 'erase',
          ...scopeOf(row),
          ...(row.erase_revision ? { revision: row.erase_revision } : {}),
          mode,
          ...(copies?.checked ? { favorite_revision: copies.value } : {}),
          ...(ids ? { ids } : {}),
        });
        if (auth !== token || id !== sheetID) return;
        if (!result.ok) throw new Error();
        const current = activeChat(row);
        const inSettings = !$('panel').hidden;
        closeHistory();
        if (current && (mode === 'forget' || mode === 'delete')) await $('exitThread').onclick();
        else if (current) await changeScope();
        else await sync();
        if (auth !== token) return;
        if (inSettings) storage();
        else show(mode === 'forget' ? '已移除对话入口。' : '云端记录已清理，电脑原件保留。');
      } catch (e) {
        report(id, e);
      } finally {
        cancel.disabled =
          confirm.disabled =
          $('historyClose').disabled =
          $('historyBack').disabled =
            false;
      }
    },
    true,
  );
}

// New conversations are project actions. Keep request IDs separate from the
// follow-up queue. Reopening a pending request may only query its status.
let createProjects = [],
  newDraftStore = '';
const newDrafts = new Map();
const draftTTL = 24 * 60 * 60 * 1000;
const draftKey = (row) => JSON.stringify([deviceId(row), row.project]);
const containsSecret = (text) => /anp_|anf_|an_(phone|invite|pair|agent|owner)_/.test(text);
// Restore only after authenticating the same account. Local storage follows the
// private-device login choice. No answers, approvals or signing data go here.
let workStore = '', cacheStore = '', preview = null;
const positions = new Map();
const safeDraft = (text) => typeof text === 'string' && text.length <= 4000 &&
  !containsSecret(text) && !/(?:\bBearer\s+|\bsk-[\w-]{16}|-----BEGIN .*PRIVATE KEY|(?:password|api[_-]?key|secret|token)\s*[:=])/i.test(text);
function localWork(run) {
  if (!workStore || storedToken() !== token) return;
  try {
    const store = window[cacheStore];
    const key = workspaceKey();
    const legacy = store.getItem(workRoot());
    const data = JSON.parse(store.getItem(key) || legacy || '{}');
    const fresh = (item) => item && Date.now() >= item.at && Date.now() - item.at < draftTTL;
    const recent = (rows) => Array.isArray(rows) ? rows.filter(fresh).slice(-32) : [];
    const current = {
      drafts: recent(data?.drafts),
      positions: recent(data?.positions),
      index: fresh(data?.index) ? data.index : null,
    };
    run(current);
    store.setItem(key, JSON.stringify(current));
    if (legacy) store.removeItem(workRoot());
  } catch {
    // A denied or full store leaves this tab's in-memory drafts usable.
  }
}
function restoreWork() {
  if (!newDraftStore || workStore || !token || storedToken() !== token) return;
  workStore = newDraftStore.slice('agentnote.new.'.length);
  cacheStore = savedLogin('sessionStorage') === token ? 'sessionStorage' : 'localStorage';
  cleanWorkStores(false);
  localWork((work) => {
    for (const { key, text, id, model, effort } of work.drafts) {
      if (typeof key !== 'string' || !/^(continue|steer|desktop):\[/.test(key) || !safeDraft(text)) continue;
      drafts.set(key, text);
      if (key.startsWith('continue:') && typeof model === 'string' &&
          /^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$/.test(model) && (!effort || Object.hasOwn(effortLabels, effort)))
        modelChoices.set(key, { model, effort });
      if (typeof id === 'string' && /^[0-9a-f-]{36}$/i.test(id))
        retryIds.set(key, { id, text: text.trim(), ...modelChoices.get(key) });
    }
    for (const row of work.positions)
      if (typeof row.id === 'string' && Number.isFinite(row.y)) positions.set(row.id, row);
  });
}
function persistDraft(key) {
  const text = drafts.get(key);
  const pending = retryIds.get(key);
  localWork((work) => {
    work.drafts = work.drafts.filter((d) => d.key !== key).slice(-31);
    if (text && safeDraft(text) && safeDraft(key)) {
      const choice = modelChoices.get(key);
      const id = pending?.text === text.trim() && !pending.retry_of && sameChoice(pending, choice)
        ? pending.id : undefined;
      work.drafts.push({ key, text, id, ...choice, at: Date.now() });
    }
  });
}
function forgetWork() {
  hidePreview();
  positions.clear();
  cleanWorkStores(true);
  workStore = cacheStore = '';
}
function cacheDirectory() {
  if (!workStore || !catalog) return;
  const labels = [];
  for (const row of catalog) {
    const label = [row.device_name || row.source, row.project].filter(Boolean).join(' / ');
    if (label && label.length <= 120 && safeDraft(label) && !labels.includes(label)) labels.push(label);
    if (labels.length === 5) break;
  }
  localWork((work) => { work.index = labels.length ? { at: Date.now(), labels } : null; });
}
function hidePreview() {
  preview?.remove();
  preview = null;
}
async function showPreview(auth, key) {
  if (!crypto.subtle || storedToken() !== auth) return;
  try {
    const name = 'agentnote.work.' + await fingerprint(utf8.encode(auth));
    if (key !== revision || auth !== token || $('intro').hidden || storedToken() !== auth) return;
    const store = savedLogin('sessionStorage') === auth ? sessionStorage : localStorage;
    const keyName = name + '.' + sessionStorage.getItem('agentnote.window');
    const index = JSON.parse(store.getItem(keyName) || '{}')?.index;
    if (!index || !(Date.now() >= index.at && Date.now() - index.at < draftTTL) ||
        !Array.isArray(index.labels) || !index.labels.length) return;
    hidePreview();
    preview = element('section', 'sheet', '');
    preview.append(element('b', '', '正在同步 · 上次浏览的项目'));
    for (const label of index.labels.slice(0, 5))
      if (safeDraft(label)) preview.append(element('p', 'note', label));
    $('login').before(preview);
  } catch {}
}
function saveNewDrafts() {
  directorySignature = '';
  if (!newDraftStore) return false;
  try {
    if (!newDrafts.size) sessionStorage.removeItem(newDraftStore);
    else sessionStorage.setItem(newDraftStore, JSON.stringify([...newDrafts.values()]));
    return true;
  } catch {
    return false;
  }
}
function clearNewDrafts() {
  newDrafts.clear();
  saveNewDrafts();
  newDraftStore = '';
}
async function restoreNewDrafts(auth, key) {
  if (!newDraftStore && crypto.subtle) {
    try {
      const name = 'agentnote.new.' + (await fingerprint(utf8.encode(auth)));
      if (auth !== token || key !== revision) return true;
      newDraftStore = name;
      for (const d of JSON.parse(sessionStorage.getItem(name) || '[]')) {
        if (d?.project && d.device && typeof d.text === 'string' && !containsSecret(d.text))
          newDrafts.set(draftKey(d), d);
      }
    } catch {
      // Some privacy modes only allow in-memory drafts.
    }
  }
  for (const [id, d] of newDrafts) {
    const age = Date.now() - d.changed;
    if (!(age >= 0 && age < draftTTL)) {
      newDrafts.delete(id);
      saveNewDrafts();
    }
  }
  return auth !== token || key !== revision;
}
function createGrant(row) {
  const p = createProjects.find((grant) => sameProject(grant, row));
  if (!p?.epoch || !p.permission_mode || !permissionMode(p)) return;
  if (p.access === 'readonly' || (p.access === 'workspace' && p.permission_mode === 'inherit'))
    return p;
}
function composeNew(row) {
  const auth = token;
  const key = draftKey(row);
  const saved = newDrafts.get(key);
  const grant = createGrant(row);
  const view = sheet('新建对话', projectPath(row));
  const current = () => view === sheetID && auth === token;
  const { device, source, project } = grant || saved || row;
  const scope = { device, source, project };
  const fail = (message) => report(view, { status: 400, message });
  if (saved?.id) {
    track(saved);
    return;
  }
  const discard = button('清除草稿', 'plain', () => {
    newDrafts.delete(key);
    setFileDraft(newFileKey(row),[]);
    saveNewDrafts();
    composeNew(row);
  });
  if (!grant) {
    content.append(
      note(
        '请在电脑上进入该项目目录，运行下方命令并开启「新建对话」。若已授权，请确认电脑端已更新、Bridge 在线，且手机未关闭项目回复或回合结束通知。',
        'desktop',
      ),
      element('code', 'history-command', '~/.local/bin/agentnote-client mobile manage'),
    );
    if (saved) {
      content.append(
        element('div', 'user-message', saved.text),
        copyControl(saved.text, '复制草稿'),
      );
      bottom.append(discard);
    }
    primary('刷新授权', async () => {
      if ((await sync()) && current()) composeNew(row);
      else if (current()) fail('无法刷新授权，请检查网络。');
    });
    return;
  }
  const form = element('form', 'start-form', '');
  const input = element('textarea', '', '');
  input.id = 'startText';
  input.placeholder = '希望 Codex 在这个项目里做什么？';
  input.setAttribute('aria-label', '第一条消息');
  input.maxLength = 4000;
  input.rows = 5;
  input.value = saved?.text || '';
  const models = grant.models || [];
  const { controls, model, effort, restore } = modelControls('start', models, (choice) => {
    reselect = restore(choice);
    $('historyError').hidden = true;
    save();
  });
  let reselect = restore(saved);
  if (reselect) fail('可用模型或推理强度已变化，请重新选择后发送。');
  const inherit = permissionMode(grant) === 'inherit';
  const write = grant.access === 'workspace';
  const info = element('div', 'row start-access', '');
  info.append(permissionBadge(grant), element('span', '', write ? '可写入工作区' : '只读访问'));
  const hint = element('div', 'start-hint', '');
  hint.setAttribute('role', 'status');
  form.append(info, input, controls);
  const newFiles=fileActions ? fileComposer(row,newFileKey(row),form,input,null) : null;
  if (write) form.append(note('Codex 可修改项目文件并执行命令。请核对项目和任务。', 'desktop'));
  else if (inherit) form.append(note('新对话仅允许只读访问。此项目仍需验证，不能写入项目文件。'));
  const verifier = inherit ? projectVerifier({ ...grant, id: 'new' }, form, update, fail, true) : null;
  form.append(hint);
  content.append(form);
  bottom.append(discard);
  const send = primary(write ? '按电脑权限发送' : '只读发送并新建', submit);
  if (inherit) send.before(verifier.action);
  let busy = false;
  function update() {
    input.disabled = busy;
    if (newFiles) newFiles.disabled = busy;
    if (inherit) send.hidden = !verifier.action.hidden;
    send.disabled = busy || !!reselect || !input.value.trim() || (inherit && !verifier.ready());
    discard.disabled = busy;
    discard.hidden = !newDrafts.has(key) && !filesFor(newFileKey(row)).length;
  }
  function save(id) {
    const text = input.value;
    if (text && !containsSecret(text)) {
      newDrafts.set(key, {
        ...scope,
        text,
        id,
        model: reselect ? saved.model : model.value,
        effort: reselect ? saved.effort : effort.value,
        changed: Date.now(),
      });
    } else newDrafts.delete(key);
    const stored = saveNewDrafts();
    hint.textContent = containsSecret(text)
      ? '请移除消息中的验证码或令牌。此内容不会保存或发送。'
      : !text
        ? '发送第一条消息后才会创建独立对话。'
        : stored
          ? '草稿已保存在此标签页，最多保留 24 小时。'
          : '草稿仅保留到页面刷新。';
    update();
  }
  input.oninput = () => save();
  form.onsubmit = (e) => {
    e.preventDefault();
    submit();
  };
  hint.textContent = saved ? '已恢复本机草稿。' : '发送第一条消息后才会创建独立对话。';
  update();
  verifier?.open();
  async function submit() {
    if (busy || !current() || send.disabled || newDrafts.get(key)?.id) return;
    if (!newFiles && filesFor(newFileKey(row)).length) return fail('请恢复文件连接后再发送。');
    const text = input.value.trim();
    if (containsSecret(text) || text.includes(fileMarker)) return fail('请将验证码或令牌从消息中移除。');
    if (!crypto.randomUUID) return fail('请使用 HTTPS 安全连接后重试。');
    $('historyError').hidden = true;
    busy = true;
    update();
    controls.disabled = true;
    const request = {
      action: 'create',
      ...scope,
      id: crypto.randomUUID(),
      epoch: grant.epoch,
      access: grant.access,
      text:fileText(newFileKey(row),text),
      model: model.value || null,
      effort: effort.value || null,
    };
    try {
      if (newFiles && !(await prepareFiles(row,newFileKey(row),request,'new'))) return;
      if (inherit && !(await verifier.sign(request))) return;
      if (!current()) return;
      const latest = createGrant(row);
      if (
        !latest ||
        latest.epoch !== grant.epoch ||
        latest.access !== grant.access ||
        latest.permission_mode !== grant.permission_mode ||
        latest.key_id !== grant.key_id
      )
        return fail('项目授权已变化，请关闭后重新核对。');
      if (request.model && !latest.models?.some((m) => m.model === request.model &&
        (!request.effort || m.efforts?.includes(request.effort))))
        return fail('可用模型或推理强度已变化，请关闭后重新选择。');
      save(request.id);
      await track(newDrafts.get(key), request);
    } catch {
      if (current()) fail('暂时无法确认创建状态，请关闭后重试。');
    } finally {
      busy = false;
      if (form.isConnected) {
        controls.disabled = false;
        update();
      }
    }
  }
  async function track(draft, initial) {
    const status = element('p', 'start-status', initial ? '正在提交…' : '正在核对创建进度…');
    status.setAttribute('role', 'status');
    content.replaceChildren(element('div', 'user-message', draft.text), status);
    bottom.replaceChildren();
    const check = { action: 'create_status', id: draft.id };
    function edit(message) {
      delete draft.id;
      saveNewDrafts();
      status.textContent = message;
      primary('返回编辑', () => composeNew(row));
    }
    let action = initial || check;
    const start = performance.now();
    for (let i = 0; i < 30 && current() && performance.now() - start < 100000; ++i) {
      if (!document.hidden || action === initial) {
        try {
          const result = await api('preferences', action);
          if (!current()) return;
          if (result.id !== draft.id) throw new Error();
          if (result.status === 'bound' && result.session) {
            newDrafts.delete(key);
            setFileDraft(newFileKey(row),[]);
            saveNewDrafts();
            closeHistory();
            navigate(deviceId(row), row.project);
            openThread({ ...scope, session: result.session }, true);
            return;
          }
          if (result.status === 'failed' || result.status === 'expired')
            return edit(
              result.error || (result.status === 'expired' ? '请求已过期。' : '创建失败。'),
            );
          status.textContent =
            result.status === 'received' ? '电脑已接收，正在创建对话…' : '等待电脑接收…';
        } catch (err) {
          if (!current()) return;
          if (err.status === 401) return report(view, err);
          if (action === initial && [403, 404, 409, 422, 429].includes(err.status))
            return edit(err.message);
          // A check after a quick close/reopen may beat the initial POST.
          // Do not release its id until the submit timeout has passed.
          if (action === check && err.status === 404 && Date.now() - draft.changed > 15000)
            return edit('未找到这次请求。请先检查项目内是否已有新对话，再决定是否发送。');
          status.textContent = '暂时无法确认，正在查询进度，不会重发消息。';
        }
        action = check;
      }
      await new Promise((resolve) => setTimeout(resolve, i < 6 ? 2000 : 4000));
    }
    if (!current()) return;
    status.textContent = '尚未确认创建结果。可先关闭，稍后回到项目查看进度。';
    primary('查询进度', () => composeNew(row));
  }
}

// --- Conversation management ---
const manager = $('manageDialog');
let managing = null;
function manage(row, project) {
  if (!row || (!project && !row.id) || manager.open) return;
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
  $('promptOptions').hidden = !project || !row.id;
  if (project) {
    const local = row.prompt_allowed === true;
    const on = local && row.prompt_sync === true;
    $('promptToggle').setAttribute('aria-checked', String(on));
    $('promptToggle').disabled = !local;
    $('promptSetup').hidden = local;
    $('promptInfo').textContent = !local
      ? '电脑尚未授权此项目。'
      : on
        ? '已开启。更新电脑端并启用输入 Hook 后，提交问题即可在聊天中查看，不用等回答结束。'
        : '已暂停。开启后只同步新回合，不补传之前的输入。';
  }
  historyMenu(row, project);
  if (!project && activeChat(row) && routeOf(row)) {
    $('historyActions').hidden = false;
    $('historyActions').append(toolRow('离线保存', 'storage', () => offlineChat(row),
      '保存已加载的回答与提问，图片和 PDF 需另存'));
  }
  if (!project && conversationURL(row)) {
    $('historyActions').hidden = false;
    $('historyActions').prepend(toolRow('对话窗口', 'sidebar', () => workspaceActions(row), '新窗口、并排与标签管理'));
  }
  if (searchEnabled && !project && row.project) {
    const menu = $('historyActions');
    menu.hidden = false;
    const back = () => { closeHistory(); manage(row, false); };
    menu.prepend(toolRow('搜索本对话', 'search', () => openSearch({ row, back })));
  }
  if (inboxActions && row.project && (project || row.erase_revision)) {
    const back = () => {
      closeHistory();
      manage(row, project);
    };
    const menu = $('historyActions');
    menu.hidden = false;
    menu.append(toolRow(project ? '删除项目' : '删除对话', 'trash',
      () => project ? confirmRemoval(row, 'project', back) : confirmErase(row, 'delete', back),
      '清除云端记录，保留电脑原件', 'warn-row'));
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
  $('historyActions').replaceChildren();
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
    const response = await api(
      'preferences',
      target.row.id
        ? { action: 'organize', id: target.row.id, ...change }
        : { action: 'project_pin', ...scopeOf(target.row), pinned: change.project_pinned },
    );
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

// Keep the document as the chat scroll container, including on iPad Safari.
// A short phone in landscape stays single-column.
const wideView = matchMedia('(min-width: 740px) and (min-height: 500px), (min-width: 1024px)');
const splitView = () => wideView.matches && catalog !== null;
let collapsed = false;
function activeChat(row) {
  return thread?.chat && sameChat(row, { ...thread, source: thread.origin });
}
function sessionEntry(row, showPath) {
  const node = chatLink(row, '', 'dir-entry session-row', () => {
    if (!activeChat(row) || !thread.opened) openThread(row, true);
  });
  if (activeChat(row)) node.setAttribute('aria-current', 'page');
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
        '会话 ' + row.session.slice(-6) + (row.temporary ? ' · 首轮' : ' · ' + row.count + ' 轮'),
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
// Combine the same device-scoped projects used by the directory, including
// projects with a grant or a draft but no conversation yet.
function directoryRows() {
  const available = [...catalog];
  const known = new Set(catalog.map(draftKey));
  for (const grant of [...historyProjects, ...createProjects, ...newDrafts.values()]) {
    const key = draftKey(grant);
    if (!known.has(key)) available.push(grant);
    known.add(key);
  }
  return available;
}
function chooseProject(create) {
  if (!catalog) return;
  const groups = groupBy(directoryRows().filter(row =>
    row.project && (deviceKey === null || deviceKey === deviceId(row))), draftKey);
  const open = row => {
    if (create) composeNew(row);
    else fileDesk.open({...row, session:null, id:null});
  };
  if (groups.size === 1) return open(groups.values().next().value[0]);
  sheet(create ? '新建对话' : '项目文件', '选择电脑和项目');
  if (!groups.size) {
    content.append(note('暂无项目。请先在电脑上运行 anc manage，核对项目授权。', 'desktop'));
    return;
  }
  for (const [key, [row]] of groups) {
    const detail = [deviceTitle(row)];
    if (create && newDrafts.has(key)) detail.push(newDrafts.get(key).id ? '查看进度' : '有草稿');
    content.append(toolRow(row.project, 'project', () => {
      closeHistory();
      const latest = catalog && directoryRows().find(candidate => draftKey(candidate) === key);
      if (latest) open(latest);
      else show('项目已变化，请刷新目录。');
    }, detail.join(' · ')));
  }
}
$('quickCreate').onclick = () => chooseProject(true);
$('quickFiles').onclick = () => chooseProject(false);

// Count calendar days in the browser's time zone, including 23/25-hour days.
function localDay(date) {
  return Date.UTC(date.getFullYear(), date.getMonth(), date.getDate()) / 86400000;
}
let directoryDay;
const directoryLimits = new Map();
function appendDirectoryPage(list, rows, render, limit) {
  // Keep already revealed entries across read receipts and status refreshes.
  const key = list.dataset.period || list.id;
  let count = 0;
  const next = button('', 'plain dir-more', () => {
    next.remove();
    const first = append(limit);
    directoryLimits.set(key, count);
    (first.matches('.dir-entry') ? first : first.querySelector('.dir-entry'))?.focus();
  });
  function append(size) {
    const page = rows.slice(count, count + size).map(render);
    list.append(...page);
    count += page.length;
    if (count < rows.length) {
      next.textContent = '显示更多（余 ' + (rows.length - count) + '）';
      list.append(next);
    }
    return page[0];
  }
  append(directoryLimits.get(key) || limit);
}
function showRecent(rows, today) {
  const byDay = groupBy(rows, row => {
    const days = today - localDay(new Date(row.created_at * 1000));
    return days <= 0 ? '今天' : days === 1 ? '昨天' : days <= 7 ? '过去 7 天' : '更早';
  });
  const recent = $('recentRows');
  const prior = new Map([...recent.children].map(group => [group.dataset.period, group.open]));
  recent.replaceChildren();
  for (const [label, entries] of byDay) {
    const group = element('details', 'dir-period', '');
    group.dataset.period = label;
    group.open = prior.get(label) ?? true;
    const heading = element('summary', '', label);
    heading.append(icon('next'));
    group.append(heading);
    appendDirectoryPage(group, entries, row => sessionEntry(row, true), 10);
    recent.append(group);
  }
}
function drawDirectory() {
  directoryDay = localDay(new Date());
  refreshQuotaRing();
  const query = $('search').value.trim().toLocaleLowerCase();
  const senders = [...bridges.keys()].sort();
  const signature = JSON.stringify([
    catalog,
    thread?.chat && [thread.device, thread.origin, thread.project, thread.session],
    deviceKey,
    projectKey,
    query,
    directoryDay,
    senders.map((id) => [id, bridges.get(id)[0].source]),
    historyProjects.map((p) => [deviceId(p), p.project, p.prompts, p.device_name, p.project_pinned]),
    createProjects.map((p) => [deviceId(p), p.project, p.device_name, p.project_pinned, p.epoch]),
    [...newDrafts.keys()],
  ]);
  if (signature === directorySignature) return;
  directorySignature = signature;
  const available = directoryRows();
  const devices = groupBy(available, deviceId);
  // A live Bridge with no projects is visible, but grants no actions.
  for (const id of senders) if (!devices.has(id)) devices.set(id, []);
  const sender = (id) => devices.get(id)?.[0] || bridges.get(id)?.[0];
  deviceAliases.clear();
  const names = groupBy([...devices.keys()].map(sender), deviceTitle);
  for (const [name, matches] of names) {
    if (matches.length > 1)
      for (const row of matches)
        deviceAliases.set(deviceId(row), name + ' · ' + row.device.slice(-5));
  }
  const deviceRows = devices.get(deviceKey) || [];
  const device = sender(deviceKey) ? deviceTitle(sender(deviceKey)) : '设备';
  const home = deviceKey === null,
    projects = projectKey === null;
  for (const id of ['deviceRows', 'projectRows', 'sessionRows', 'pinnedRows', 'runningRows', 'shortcutRows'])
    $(id).replaceChildren();
  if (!home || query) $('recentRows').replaceChildren();
  $('dirPath').hidden = home;
  $('dirHeading').hidden = home && !query;
  $('homeProjects').hidden = true;
  $('quickCreate').hidden = $('quickFiles').hidden =
    !projects || !!query || !(home ? available : deviceRows).some(row => row.project);
  $('openTasks').hidden = !home || !!query;
  const live = catalog.filter((r) => taskGroup(r) === 'live').length;
  const waiting = catalog.filter((r) => taskGroup(r) === 'approval' && r.approval_status !== 'decided').length;
  $('taskSummary').textContent = [waiting && waiting + ' 待审批', live && live + ' 进行中']
    .filter(Boolean).join(' · ') || '查看全部';
  $('dirParent').textContent = projects ? '全部设备' : device;
  $('dirTitle').textContent = query
    ? '搜索结果'
    : home
      ? '对话'
      : projects
        ? device
        : projectKey || '未分项目';
  $('recent').hidden = $('pinned').hidden = $('running').hidden = $('devices').hidden = true;
  $('dirEmpty').hidden = true;
  const local = deviceRows.find((r) => r.project === projectKey);
  $('projectFiles').hidden = !local?.project || !!query;
  $('projectFiles').onclick = () => fileDesk.open({...local,session:null,id:null});
  $('newChat').hidden = !local?.project || !!query;
  const saved = local && newDrafts.get(draftKey(local));
  $('newLabel').textContent = saved?.id ? '查看新建进度' : saved ? '继续新建 · 草稿' : '新建对话';
  $('newChat').onclick = () => composeNew(local);
  $('findLocal').hidden = !local?.project || !historyEnabled || !!query;
  $('findLocal').onclick = () => discover(local);
  let rows = home ? available : deviceRows;
  if (!projects || query)
    rows = rows.filter((row) => row.session && (projects || row.project === projectKey));
  if (query)
    rows = rows.filter((row) =>
      [topic(row), row.body, deviceTitle(row), row.project, row.session.slice(-6)].some((value) =>
        value?.toLocaleLowerCase().includes(query),
      ),
    );
  if (!rows.length && !(home && !query && devices.size)) {
    $('recentRows').replaceChildren();
    $('dirEmpty').hidden = false;
    $('dirEmpty').textContent = query
      ? searchEnabled ? '目录中没有匹配项。试试「全文搜索」。' : '没有匹配的对话。'
      : local
        ? '这里还没有对话。'
        : '这里还没有对话。在电脑上启用项目同步后，新回复会出现在这里。普通通知和提问可在通知中心查看。';
  } else if (query || !projects) {
    for (const row of [...rows].sort((a, b) => Number(!!b.pinned) - Number(!!a.pinned)))
      $('sessionRows').append(sessionEntry(row, !!query));
  } else if (home) {
    for (const [id, group] of devices) {
      const name = deviceTitle(sender(id));
      const detail =
        new Set(group.map((r) => r.project)).size +
        ' 个项目 · ' +
        group.filter((r) => r.session).length +
        ' 个对话';
      const entry = listEntry('device', name, detail, () => navigate(id, null));
      const status = element('span', 'bridge-status', '');
      status.dataset.device = id;
      entry.lastElementChild.before(status);
      $('deviceRows').append(entry);
    }
    $('devices').hidden = false;
    const shortcuts = [];
    for (const group of groupBy(rows, draftKey).values()) {
      const row = group[0];
      if (row.project_pinned) $('pinnedRows').append(projectEntry(group, true));
      else if (row.project) shortcuts.push(row);
    }
    $('homeProjects').hidden = !shortcuts.length;
    appendDirectoryPage($('shortcutRows'), shortcuts, row =>
      listEntry('project', row.project, devices.size > 1 ? deviceTitle(row) : '',
        () => navigate(deviceId(row), row.project)), 4);
    const recent = [];
    for (const row of catalog) {
      const group = taskGroup(row);
      if (group === 'live' || group === 'approval')
        $('runningRows').append(sessionEntry(row, true));
      else if (row.pinned) $('pinnedRows').append(sessionEntry(row, true));
      else recent.push(row);
    }
    showRecent(recent, directoryDay);
    for (const id of ['running', 'pinned', 'recent']) $(id).hidden = !$(id + 'Rows').childElementCount;
  } else {
    const projects = [...groupBy(rows, (r) => r.project).values()];
    projects.sort((a, b) => Number(!!b[0].project_pinned) - Number(!!a[0].project_pinned));
    for (const group of projects) $('projectRows').append(projectEntry(group));
  }
  tickBridges();
}
// Search only on submission. Keep keywords and synchronized excerpts out of
// URLs, local storage, and the directory cache.
function markedText(tag, value, query) {
  const node = element(tag, '', '');
  const index = query ? value.toLowerCase().indexOf(query.toLowerCase()) : -1;
  if (index < 0) node.textContent = value;
  else node.append(value.slice(0, index), element('mark', '', value.slice(index, index + query.length)),
    value.slice(index + query.length));
  return node;
}

function openSearch({ favorites = false, row, query = '', back, scope = {} } = {}) {
  const view = sheet(favorites ? '我的收藏' : row ? '搜索本对话' : '全文搜索',
    favorites ? '按标题、备注或回答内容查找' : row ? topic(row) : '搜索已同步的对话标题、提问和回答', back);
  const form = element('form', 'text-search', '');
  const input = element('input', '', '');
  input.type = 'search';
  input.maxLength = 96;
  input.value = query;
  input.autocomplete = 'off';
  input.placeholder = favorites ? '搜索收藏' : '输入关键词';
  input.setAttribute('aria-label', input.placeholder);
  const submit = element('button', 'solid', '搜索');
  submit.type = 'submit';
  form.append(input, submit);
  const filters = element('div', 'text-filters', '');
  function choices(label, entries) {
    const select = element('select', '', '');
    select.setAttribute('aria-label', label);
    select.add(new Option(label, ''));
    for (const [value, text] of entries) select.add(new Option(text, value));
    filters.append(select);
    return select;
  }
  let devices, projects, days;
  if (!favorites) {
    if (!row) {
      const rows = catalog || [];
      devices = choices('全部设备', new Map(rows.map((r) => [deviceId(r), deviceTitle(r)])));
      projects = choices('全部项目', []);
      const resetProjects = () => {
        projects.length = 1;
        const names = rows.filter((r) => !devices.value || deviceId(r) === devices.value)
          .map((r) => r.project).filter(Boolean);
        for (const name of new Set(names)) projects.add(new Option(name, name));
      };
      devices.onchange = resetProjects;
      if (scope.device) devices.value = deviceId(scope);
      resetProjects();
      if (scope.project) projects.value = scope.project;
    }
    days = choices('全部时间', [[1, '近 24 小时'], [7, '近 7 天'], [30, '近 30 天']]);
    form.append(filters);
  }
  const results = element('div', 'text-results', '');
  const state = element('p', 'text-state', '');
  state.setAttribute('role', 'status');
  content.append(form, results, state);
  let generation = 0;
  const more = button('加载更多', '', () => run(results.childElementCount));
  async function run(offset = 0) {
    const keyword = input.value.trim();
    const attempt = ++generation;
    $('historyError').hidden = more.hidden = true;
    if (!offset) results.replaceChildren();
    if (!favorites && !keyword) {
      state.textContent = '请输入搜索内容。';
      return;
    }
    const filter = row ? scopeOf(row) : {};
    if (devices?.value) {
      const [device, source] = JSON.parse(devices.value);
      filter.device = device;
      if (source) filter.source = source;
    }
    if (projects?.value) filter.project = projects.value;
    if (days?.value) filter.days = Number(days.value);
    state.textContent = '正在查找…';
    try {
      const page = await api('preferences', {
        action: favorites ? 'list_favorites' : 'find_text', query: keyword, offset, ...filter,
      });
      if (view !== sheetID || generation !== attempt) return;
      const kinds = { title: '标题', answer: '回答', desktop: '电脑提问', phone: '手机提问', favorite: '收藏' };
      for (const item of page.items) {
        const hit = favorites
          ? button('', 'text-hit', () => favoriteDetails(item.id, () => openSearch({ favorites, query: keyword })))
          : chatLink(item, '', 'text-hit', () => locateText(item, keyword), item.kind === 'title' ? null : item.id);
        hit.dataset.kind = item.kind;
        hit.append(markedText('b', item.title, keyword), markedText('span', item.preview, keyword),
          element('small', '', [kinds[item.kind], projectPath(item), stamp(item.created_at)].join(' · ')));
        results.append(hit);
      }
      more.hidden = !page.more;
      state.textContent = results.childElementCount
        ? (page.more ? '已显示 ' : '共 ') + results.childElementCount + ' 条'
        : favorites && !keyword ? '暂无收藏。在回答下方点「收藏」，即可在这里查看。' : '没有找到匹配的内容。';
    } catch (e) {
      if (generation !== attempt || view !== sheetID) return;
      state.textContent = '';
      more.hidden = !offset;
      report(view, e);
    }
  }
  content.append(more);
  more.hidden = true;
  form.onsubmit = (event) => { event.preventDefault(); run(); };
  form.oninput = () => {
    generation++;
    state.textContent = '';
    results.replaceChildren();
    more.hidden = true;
    if (favorites && !input.value) run();
  };
  filters.onchange = () => { if (input.value.trim()) run(); };
  if (favorites || query) run();
  else input.focus();
}

async function locateText(hit, query = '', historyRoute = false) {
  closeHistory();
  const pending = activeChat(hit) ? null : openThread(hit, true, false, historyRoute);
  const href = conversationURL(hit, hit.kind === 'title' ? null : hit.id);
  if (!historyRoute && href) history.replaceState(null, '', href);
  const current = thread;
  if (pending) await pending;
  if (thread !== current || hit.kind === 'title') return;
  while (!nodes.has(hit.id) && current.hasMore && items.length && !$('older').disabled) {
    const cursor = items.at(-1).id;
    await $('older').onclick();
    if (thread !== current) return;
    if (items.at(-1)?.id === cursor) break;
  }
  requestAnimationFrame(() => {
    if (thread !== current) return;
    const turn = materialize(hit.id);
    const selector = hit.kind === 'phone' ? '[data-job="' + CSS.escape(hit.target) + '"]'
      : hit.kind === 'desktop' ? '.desktop-prompt' : '.agent-text';
    const target = hit.kind === 'message' ? turn : turn?.querySelector(selector);
    if (!target) return show('找不到原文，记录可能已更新或清理。');
    if (target.offsetHeight > window.innerHeight / 2) {
      const y = target.getBoundingClientRect().top - $('threadBar').offsetHeight - 16;
      window.scrollBy(0, y);
    } else target.scrollIntoView({ block: 'center' });
    target.classList.add('located-text');
    setTimeout(() => target.classList.remove('located-text'), 3200);
    if (!query) return;
    // Leave Markdown, math and media nodes untouched, including copy controls.
    const walker = document.createTreeWalker(target, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const start = node.data.toLowerCase().indexOf(query.toLowerCase());
      if (start === -1 || start + query.length > node.length) continue;
      const range = document.createRange();
      range.setStart(node, start);
      range.setEnd(node, start + query.length);
      const rect = range.getBoundingClientRect();
      if (!rect.height) continue;
      window.scrollBy(0, rect.top - window.innerHeight / 2);
      if (CSS.highlights && window.Highlight) {
        const match = new Highlight(range);
        CSS.highlights.set('found', match);
        setTimeout(() => { if (CSS.highlights.get('found') === match) CSS.highlights.delete('found'); }, 5000);
      }
      break;
    }
  });
}

function updateFavorite(id, saved) {
  // Older cached pages may be outside the next incremental refresh.
  const item = items.find((item) => item.id === id);
  if (item && thread?.chat) {
    item.favorite = saved;
    drawChat();
  }
  sync();
}
function editFavorite(item, back) {
  const editing = !!item.revision;
  const view = sheet(editing ? '编辑收藏' : '收藏回答', projectPath(item), back);
  function field(tag, label, max, value) {
    const box = element('label', 'favorite-field', label);
    const input = element(tag, '', '');
    input.maxLength = max;
    input.value = value;
    box.append(input);
    content.append(box);
    return input;
  }
  const firstLine = snippet(item.full_text.trim().split('\n', 1)[0]);
  const title = field('input', '标题', 80, editing ? item.title : Array.from(firstLine).slice(0, 48).join('') || '收藏回答');
  const memo = field('textarea', '备注（选填）', 1000, item.note || '');
  if (!editing) content.append(note((item.truncated ? '此回答已截断。' : '') +
    '已同步的回答文字将独立保存在云端，直到你删除收藏。图片和 PDF 仅保留引用。', 'bookmark'));
  const save = primary('保存', async () => {
    if (save.disabled || !title.value.trim()) return title.focus();
    save.disabled = true;
    try {
      await api('preferences', {
        action: editing ? 'edit_favorite' : 'add_favorite', id: item.id,
        title: title.value, note: memo.value, revision: item.revision,
      });
      if (view !== sheetID) return;
      if (editing) return back();
      closeHistory();
      updateFavorite(item.id, true);
      show('已保存到我的收藏。');
    } catch (e) {
      report(view, e);
    } finally {
      save.disabled = false;
    }
  });
}
async function favoriteDetails(id, back) {
  const view = sheet('收藏详情', '正在加载…', back);
  try {
    const item = await api('preferences', { action: 'favorite_detail', id });
    if (view !== sheetID) return;
    $('historyScope').textContent = projectPath(item) + ' · 收藏于 ' + stamp(item.saved_at);
    const reopen = () => favoriteDetails(id, back);
    const remove = button('取消收藏', 'plain warn-row', async () => {
      if (!confirm('删除这条收藏和备注？原对话不受影响。')) return;
      remove.disabled = true;
      try {
        await api('preferences', { action: 'remove_favorite', id, revision: item.revision });
        if (view !== sheetID) return;
        if (back) back();
        else closeHistory();
        updateFavorite(id, false);
      } catch (e) {
        report(view, e);
      } finally {
        remove.disabled = false;
      }
    });
    const actions = element('div', 'row favorite-actions', '');
    actions.append(copyControl(item.full_text, '复制回答'), button('编辑', 'plain', () => editFavorite(item, reopen)), remove);
    actions.append(button('离线保存','plain', () => saveOffline({
      kind:'收藏',id,title:item.title,group:projectPath(item),range:'收藏文字与备注',
    },[{text:item.full_text,prompt:item.note}])));
    content.append(element('h3', '', item.title), actions);
    if (item.note) content.append(element('p', 'favorite-memo', item.note));
    if (item.truncated) content.append(note('收藏时原文已截断。'));
    const body = element('div', 'agent-text saved-answer', '');
    body.append(markdown(item.full_text, { ...item, category: 'stop' }));
    content.append(body);
    if (item.linked) bottom.append(chatLink(item, '回到原文', 'solid', () => locateText(item), item.id));
    else content.append(note('原文已清理，仍可查看收藏的回答文字。', 'bookmark'));
  } catch (e) {
    report(view, e);
  }
}

async function favoriteChoice(row, project, view) {
  const { device, source } = row;
  try {
    const copies = await api('preferences', { action: 'review_favorites', device, source,
      project: row.project, session: project ? undefined : row.session });
    if (sheetID !== view || !copies.count) return;
    const choice = element('label', 'favorite-choice', '');
    const box = element('input', '', '');
    box.type = 'checkbox';
    box.value = copies.revision;
    choice.append(box, '同时删除' + (project ? '项目' : '对话') + '中的 ' + copies.count + ' 条收藏');
    content.append(choice);
    return box;
  } catch (e) {
    if (view !== sheetID) return;
    if (e.status === 401) return report(view, e);
    content.append(note('暂时无法核对收藏。已收藏的文字副本会保留。', 'bookmark'));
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
  if (splitView()) $('directory').scrollTop = 0;
  else window.scrollTo(0, 0);
}
$('dirBack').onclick = () => navigate(projectKey === null ? null : deviceKey, null);
$('searchToggle').onclick = () => {
  if (!$('searchBar').hidden) return $('searchClose').click();
  $('searchBar').hidden = false;
  if (splitView()) $('directory').scrollTop = 0;
  $('searchToggle').setAttribute('aria-expanded', 'true');
  $('search').focus();
};
$('searchClose').onclick = () => {
  hideSearch();
  drawDirectory();
};
$('search').oninput = drawDirectory;
$('openFavorites').onclick = () => openSearch({ favorites: true });
$('searchText').onclick = () => {
  const row = catalog?.find((r) => deviceId(r) === deviceKey);
  const scope = row ? { device: row.device, source: row.source, project: projectKey } : {};
  const query = Array.from($('search').value.trim()).slice(0, 96).join('');
  openSearch({ query, scope });
};
$('search').onkeydown = (event) => {
  if (searchEnabled && event.key === 'Enter' && !event.isComposing) $('searchText').click();
};
$('openDirectory').onclick = () => {
  if (directory) return navigate(null, null);
  forgetFocus();
  directory = true;
  tasksOnly = archived = pendingOnly = noticesOnly = false;
  window.scrollTo(0, 0);
  changeScope();
};
$('openInbox').onclick = () => {
  openFolder(false);
  window.scrollTo(0, 0);
};
$('toggleDirectory').onclick = () => {
  collapsed = !collapsed;
  layout();
  if (!collapsed) refreshSidebar();
};
wideView.addEventListener('change', () => {
  if (!token || !catalog) return;
  if (thread?.chat) {
    layout();
    requestAnimationFrame(chatScroll);
  } else render();
  if (splitView()) refreshSidebar();
});
// Conversation links contain only a server-issued scope handle and optionally
// an opaque message ID. Resolve it against the current login's catalog.
const opaqueID = v => typeof v === 'string' && /^[a-f0-9]{32}$|^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i.test(v);
const routeOf = row => opaqueID(row?.route) ? row.route : opaqueID(row?.id) ? row.id : '';
function catalogRow(row) {
  return row?.session && catalog?.find(c => sameChat(c, row));
}
function conversationURL(row, turn) {
  const scope = opaqueID(row?.route) ? row.route : routeOf(catalogRow(row) || row);
  return scope ? '/#chat/' + scope + (opaqueID(turn) ? '/' + turn : '') : '';
}
function routeFromHash() {
  const [prefix, key, turn, extra, version, ...rest] = location.hash.split('/');
  if (prefix === '#chat' && opaqueID(key) && turn === 'file' && opaqueID(extra) &&
      opaqueID(version) && !rest.length) return {key, file:{id:extra,version}};
  if (prefix === '#chat' && opaqueID(key) && (!turn || opaqueID(turn)) && !extra)
    return { key, turn };
}
function chatLink(row, label, css, run, turn) {
  const href = conversationURL(row, turn);
  if (!href) return button(label, css, run);
  const a = element('a', 'conversation-link ' + css, label);
  a.href = href;
  a.rel = 'noopener';
  a.onclick = event => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button) return;
    event.preventDefault();
    run();
  };
  return a;
}
function newChatWindow(row) {
  const url = conversationURL(row);
  if (!url) return;
  // A popup can be blocked or unsupported in a standalone Home Screen app.
  const popup = matchMedia('(display-mode: standalone)').matches ? null : window.open(url, '_blank');
  if (popup) popup.opener = null;
  else {
    closeHistory();
    openThread(row, true);
  }
}
async function followChatRoute(route) {
  const row = catalog?.find(c => routeOf(c) === route.key);
  if (!row) {
    if (thread?.chat) await $('exitThread').onclick();
    show('此对话不存在或当前登录无权查看。');
    return false;
  }
  if (route.turn) await locateText({ ...row, id: route.turn, kind: 'message' }, '', true);
  else await openThread(row, true, true, true);
  if (route.file && activeChat(row)) fileDesk.open(row,{route:route.file});
  return true;
}

// Use an independent draft namespace per browsing context. Duplicating a page
// can copy its sessionStorage; Web Locks disambiguate even a cloned history.
let workTab = '', releaseTab;
const workRoot = () => 'agentnote.work.' + workStore;
const tabID = () => hex(crypto.getRandomValues(new Uint8Array(16)));
async function reserveWorkTab(auth) {
  if (workTab) return;
  let prior = '';
  try { prior = sessionStorage.getItem('agentnote.window'); } catch {}
  const reuse = navigator.locks || ['reload', 'back_forward'].includes(
    performance.getEntriesByType('navigation')[0]?.type,
  );
  let candidate = reuse && opaqueID(prior) ? prior : tabID();
  if (navigator.locks) {
    const take = id => new Promise(resolve => {
      navigator.locks.request('agentnote.window.' + id, { ifAvailable: true }, lock => {
        if (!lock || auth !== token) return resolve(false);
        return new Promise(done => {
          releaseTab = done;
          resolve(true);
        });
      }).catch(() => resolve(true));
    });
    if (!await take(candidate) && auth === token) {
      candidate = tabID();
      await take(candidate);
    }
  }
  if (auth !== token) return;
  workTab = candidate;
  try { sessionStorage.setItem('agentnote.window', candidate); } catch {}
}
function workspaceKey() {
  return workRoot() + '.' + workTab;
}
function otherDrafts() {
  // Explicit copy only. Never restore another window's pending request ID.
  if (!workStore || !thread?.chat || cacheStore !== 'localStorage') return [];
  const keys = new Set();
  const desktop = desktopActivity();
  if (desktop) keys.add(conversationKey(desktop));
  for (const item of items) {
    keys.add(conversationKey(item));
    for (const { entry } of followupEntries(item.followup)) {
      keys.add(conversationKey(item, true, entry.id));
      keys.add(conversationKey(item, false, entry.id));
    }
  }
  const result = [];
  try {
    for (const name of Object.keys(localStorage)) {
      if (!name.startsWith(workRoot() + '.') || name === workspaceKey()) continue;
      const data = JSON.parse(localStorage.getItem(name));
      for (const d of data?.drafts || [])
        if (keys.has(d.key) && safeDraft(d.text) && Date.now() - d.at < draftTTL)
          result.push(d);
    }
  } catch {}
  return result.sort((a, b) => b.at - a.at);
}
function showDraftCopies(copies) {
  sheet('其他窗口草稿', '仅复制文字，请核对当前回合、模型和权限后再发送。', () => workspaceActions(thread.info));
  for (const d of copies)
    content.append(element('small', '', stamp(d.at / 1000)), element('p', 'answer', d.text),
      copyControl(d.text, '复制草稿'));
}
function cleanWorkStores(all) {
  if (!workStore) return;
  for (const type of ['sessionStorage', 'localStorage']) {
    try {
      const store = window[type];
      for (const key of Object.keys(store)) {
        if (!key.startsWith(workRoot() + '.') && key !== workRoot()) continue;
        if (all) store.removeItem(key);
        else {
          const data = JSON.parse(store.getItem(key));
          const fresh = row => row && Date.now() - row.at < draftTTL;
          if (!fresh(data?.index) && !data?.drafts?.some(fresh) && !data?.positions?.some(fresh))
            store.removeItem(key);
        }
      }
    } catch {}
  }
}
let logoutBus;
try {
  logoutBus = new BroadcastChannel('agentnote.signout');
  logoutBus.onmessage = e => {
    if (workStore && e.data === workStore) clearLogin(false);
  };
} catch {}
window.addEventListener('storage', e => {
  if (token && e.key === storageKey && e.oldValue === token && savedLogin('localStorage') !== token &&
      savedLogin('sessionStorage') !== token) clearLogin(false);
});
function clearWorkspace(announce) {
  fileDesk.reset();
  if (announce && workStore) logoutBus?.postMessage(workStore);
  releaseTab?.();
  workTab = '';
  closeOtherPane();
  openTabs = [];
  recentTabs = [];
  closedTabs = [];
  editPositions.clear();
  $('workTabs').replaceChildren();
  $('workTabs').hidden = $('switchBack').hidden = $('recentSwitch').hidden = true;
  $('switchBack').title = '';
  tabSignature = '';
  document.title = 'AgentNote';
  try { sessionStorage.removeItem('agentnote.tabs.' + workStore); } catch {}
}

// Drafts are scoped independently. Only the foreground conversation may
// submit, stop or approve after fetching the current state of its target.
const pairWidth = matchMedia('(min-width: 1120px)');
let otherPane = null;
function closeOtherPane() {
  otherPane = null;
  $('sideChat').hidden = true;
  $('sideChat').replaceChildren();
  $('inbox').classList.remove('paired');
}
function updatePaneWidth() {
  const active = !!otherPane && !!thread?.chat && pairWidth.matches;
  $('inbox').classList.toggle('paired', active);
  $('sideChat').hidden = !active;
  if (active && !otherPane.tag && !otherPane.loading) refreshOtherPane();
}
function beside(row) {
  if (!thread?.info || activeChat(row)) return;
  closeHistory();
  closeOtherPane();
  otherPane = { row, tag: '' };
  touchTab(row, false);
  layout();
}
function sideEditor(pane, data, swap) {
  if (pane.row.desktop_live) return swap;
  const latest = data.items.find(item => item.category === 'stop' && !item.history);
  const {allowed, steering, resume} = composerState(latest, pane.row);
  if (!allowed || data.items.some(actionable) || !sameChat(latest,pane.row)) return swap;
  const key = conversationKey(latest, steering, resume ? latest.followup.id : undefined);
  if (sending.has(key) || retryIds.has(key)) return swap;
  if (pane.editor?.key === key) return pane.editor;
  const box = element('div','side-compose','');
  box.key = key;
  const input = element('textarea','','');
  input.rows = 2;
  input.maxLength = 4000;
  input.placeholder = steering ? '起草补充说明…' : '在此起草回复…';
  input.setAttribute('aria-label', topic(pane.row) + ' · 并排草稿');
  input.value = drafts.get(key) || '';
  input.oninput = () => {
    if (pane !== otherPane || !box.isConnected || sending.has(key)) return;
    if (input.value) drafts.set(key,input.value);
    else drafts.delete(key);
    persistDraft(key);
  };
  const actions = element('div','row','');
  actions.append(element('span','','切换后核对并发送'),swap);
  box.append(input,actions);
  return box;
}
async function refreshOtherPane() {
  const pane = otherPane;
  if (!pane || $('sideChat').hidden) return;
  if (pane.loading) {
    pane.again = true;
    return;
  }
  pane.loading = true;
  const host = $('sideChat');
  if (!host.childElementCount) host.append(element('p', 'note', '正在打开对话…'));
  try {
    const data = await api('inbox' + chatQuery({ ...pane.row, origin: pane.row.source }),
      null, { tag: pane.tag, texts: new Map() });
    if (pane !== otherPane) return;
    host.querySelector('.side-error')?.remove();
    if (data.unchanged) return;
    if (!data.conversation || !sameChat(data.conversation, pane.row)) {
      closeOtherPane();
      show('并排对话已不可用。');
      return;
    }
    pane.row = data.conversation;
    pane.tag = data.view_tag || '';
    const old = host.querySelector('.side-body');
    const heading = element('div', 'side-heading', '');
    const close = button('关闭并排', 'plain', () => { closeOtherPane(); layout(); });
    heading.append(element('b', '', topic(pane.row)), close);
    const scope = element('div', 'side-scope', projectPath(pane.row));
    scope.append(taskBadge(pane.row));
    const body = element('div', 'side-body', '');
    body.tabIndex = 0;
    for (const msg of data.items.slice().reverse()) {
      const turn = element('article', 'side-turn', '');
      turn.dataset.id = msg.id;
      if (msg.desktop_prompt) turn.append(element('div', 'user-message', msg.desktop_prompt));
      if (!msg.history)
        for (const entry of msg.desktop_steers || []) appendChatInput(turn, entry, true);
      if (msg.category === 'permission') {
        const notice = element('div', 'side-approval', '');
        if (actionable(msg)) {
          notice.append(element('b','','等待审批 · ' + msg.approval.tool),
            element('p','',msg.approval.reason), element('pre','history-command',msg.approval.command),
            element('small','','切换到此对话核对最新权限申请'));
        } else notice.append(element('span','note',approvalStatus(msg)));
        turn.append(notice);
      } else if (!msg.mobile_start && (msg.full_text || msg.body)) {
        const answer = element('div', 'agent-text', '');
        answer.append(markdown(msg.full_text || msg.body, null));
        if (msg.progress?.length) turn.append(progressPanel(msg.progress, false));
        turn.append(answer);
      }
      for (const { entry } of followupEntries(msg.followup))
        if (entry.text) turn.append(element('div', 'user-message', entry.text));
      body.append(turn);
    }
    if (data.pending_input?.text) body.append(element('div', 'user-message', data.pending_input.text));
    for (const entry of data.conversation?.desktop_live?.steers || []) appendChatInput(body, entry, true);
    if (data.pending_progress?.length) body.append(progressPanel(data.pending_progress, true));
    if (data.has_more) body.prepend(element('p', 'note', '切换到此对话可查看更早的消息'));
    if (!body.childElementCount) body.append(element('p', 'note', '正在等待消息'));
    const swap = button('切换到此对话', 'side-swap', () => openThread(pane.row, true));
    const y = old?.scrollTop;
    const editor = sideEditor(pane,data,swap);
    // Keep a focused editor mounted across background updates, including IME input.
    if (pane.editor === editor && editor.isConnected) {
      for (const node of [...host.children]) if (node !== editor) node.remove();
      host.prepend(heading,scope,body);
    } else host.replaceChildren(heading,scope,body,editor);
    pane.editor = editor;
    if (y !== undefined) body.scrollTop = y;
    else {
      const saved = positions.get(routeOf(pane.row));
      const turn = [...body.children].find(el => saved?.turn && el.dataset.id === saved.turn);
      body.scrollTop = turn ? turn.offsetTop - saved.y : body.scrollHeight;
    }
  } catch (err) {
    if (pane !== otherPane) return;
    if (err.status === 401) return clearLogin();
    if (err.status === 403 || err.status === 404) return closeOtherPane();
    if (!host.querySelector('.side-error'))
      host.prepend(button('并排对话未更新，点击重试', 'plain side-error', refreshOtherPane));
  } finally {
    pane.loading = false;
    if (pane.again && pane === otherPane) {
      pane.again = false;
      refreshOtherPane();
    }
  }
}
function savePaneAnchor() {
  const body = $('sideChat').querySelector('.side-body');
  if (!body || $('sideChat').hidden) return;
  const turn = [...body.children].find(el => el.dataset.id &&
    el.getBoundingClientRect().bottom > body.getBoundingClientRect().top);
  if (turn && body.scrollHeight - body.scrollTop - body.clientHeight > 80)
    positions.set(routeOf(otherPane.row), { turn: turn.dataset.id, y: turn.getBoundingClientRect().top, at: Date.now() });
}
pairWidth.addEventListener('change', updatePaneWidth);

// Persist only opaque handles in this window. Titles and activity always come
// from an authenticated response, never from URL parameters or old storage.
let openTabs = [], recentTabs = [], closedTabs = [], tabSignature = '';
const editPositions = new Map();
function saveTabs() {
  if (!workStore) return;
  try {
    sessionStorage.setItem('agentnote.tabs.' + workStore, JSON.stringify({
      open: openTabs.map(t => ({ id: routeOf(t.row), pinned: !!t.pinned })),
      recent: recentTabs, closed: closedTabs,
    }));
  } catch {}
}
function restoreTabs() {
  if (!workStore || !catalog) return;
  try {
    const saved = JSON.parse(sessionStorage.getItem('agentnote.tabs.' + workStore));
    const valid = id => opaqueID(id) && catalog.some(row => routeOf(row) === id);
    openTabs = (saved?.open || []).filter(t => valid(t.id)).map(t => ({
      row: catalog.find(c => routeOf(c) === t.id), pinned: t.pinned === true,
    }));
    recentTabs = (saved?.recent || []).filter(valid);
    closedTabs = (saved?.closed || []).filter(valid);
  } catch {}
}
function touchTab(row, active = true) {
  const id = routeOf(row);
  if (!id) return;
  const prior = openTabs.find(t => sameChat(t.row, row));
  if (prior) {
    const old = routeOf(prior.row);
    if (old !== id) recentTabs = recentTabs.map(key => key === old ? id : key);
    prior.row = row;
    if (old === id && (!active || recentTabs[0] === id)) return;
  } else openTabs.push({ row, pinned: false });
  if (active) recentTabs = [id, ...recentTabs.filter(r => r !== id)];
  closedTabs = closedTabs.filter(r => r !== id);
  saveTabs();
}
function previousTab() {
  for (const id of recentTabs) {
    const prev = openTabs.find(t => routeOf(t.row) === id);
    if (prev && !activeChat(prev.row)) return prev.row;
  }
}
function closeTab(row) {
  const id = routeOf(row);
  if (otherPane && sameChat(otherPane.row, row)) closeOtherPane();
  openTabs = openTabs.filter(t => !sameChat(t.row, row));
  recentTabs = recentTabs.filter(key => key !== id);
  closedTabs = [id, ...closedTabs.filter(key => key !== id)].slice(0, 12);
  saveTabs();
  if (activeChat(row)) {
    const prev = previousTab() || openTabs[0]?.row;
    if (prev) openThread(prev, true);
    else $('exitThread').click();
  } else paintTabs();
}
function editTab(row, action) {
  closeHistory();
  const i = openTabs.findIndex(t => sameChat(t.row, row));
  const tab = openTabs[i];
  if (!tab) return;
  if (action === 'pin') {
    tab.pinned = !tab.pinned;
    openTabs.sort((a, b) => Number(b.pinned) - Number(a.pinned));
  } else if (action === 'close') return closeTab(row);
  else {
    const target = i + (action === 'left' ? -1 : 1);
    if (openTabs[target]?.pinned === tab.pinned) {
      openTabs.splice(i, 1);
      openTabs.splice(target, 0, tab);
    }
  }
  saveTabs();
  paintTabs();
}
function workspaceActions(row) {
  sheet('对话窗口', topic(row), () => switcher());
  const i = openTabs.findIndex(t => sameChat(t.row, row));
  const tab = openTabs[i];
  if (!activeChat(row)) {
    content.append(toolRow('打开对话', 'chat', () => { closeHistory(); openThread(row, true); }));
    if (thread?.info && pairWidth.matches)
      content.append(toolRow('在旁边打开', 'sidebar', () => beside(row), '同时阅读，切换后再输入或审批'));
  }
  if (conversationURL(row)) content.append(toolRow('在新窗口打开', 'expand', () => newChatWindow(row)));
  if (tab) {
    content.append(toolRow(tab.pinned ? '取消固定标签' : '固定标签', 'pin', () => editTab(row, 'pin')));
    if (openTabs[i - 1]?.pinned === tab.pinned)
      content.append(toolRow('标签左移', 'prev', () => editTab(row, 'left')));
    if (openTabs[i + 1]?.pinned === tab.pinned)
      content.append(toolRow('标签右移', 'next', () => editTab(row, 'right')));
    if (activeChat(row)) {
      const copies = otherDrafts();
      if (copies.length)
        content.append(toolRow('其他窗口草稿', 'copy', () => showDraftCopies(copies), copies.length + ' 份'));
    }
    content.append(toolRow('关闭标签', 'close', () => editTab(row, 'close'), '保留草稿，不停止任务'));
  }
}
function tabAction(row) {
  const a = button('', 'plain tab-action', () => workspaceActions(row));
  a.setAttribute('aria-label', '窗口选项 ' + topic(row));
  a.append(icon('more'));
  return a;
}
function paintTabs() {
  updatePaneWidth();
  const host = $('workTabs');
  const current = thread?.chat && thread.info;
  const previous = previousTab();
  $('switchBack').hidden = !current || !previous;
  $('switchBack').title = previous ? '切回上个对话 · ' + topic(previous) : '';
  $('recentSwitch').hidden = !catalog || !(openTabs.length || closedTabs.length);
  host.hidden = !current || !splitView() || !openTabs.length;
  if (host.hidden) return;
  const sig = JSON.stringify([!!otherPane, !!previous, openTabs.map(({ row, pinned }) =>
    [routeOf(row), pinned, topic(row), row.unread, taskGroup(row), activeChat(row)])]);
  if (sig === tabSignature) return;
  tabSignature = sig;
  host.replaceChildren();
  const strip = element('div', 'tab-strip', '');
  for (const { row, pinned } of openTabs) {
    const tab = element('div', 'work-tab', '');
    const choose = chatLink(row, '', 'tab-choose', () => {
      if (!activeChat(row)) openThread(row, true);
    });
    if (activeChat(row)) choose.setAttribute('aria-current', 'page');
    if (pinned) choose.append(icon('pin'));
    choose.append(element('span', '', topic(row)));
    const state = taskGroup(row);
    if (state === 'approval' || state === 'live' || row.unread)
      choose.append(element('small', state === 'approval' ? 'tab-urgent' : '',
        state === 'approval' ? '待审批' : state === 'live' ? '运行中' : String(row.unread)));
    tab.append(choose, tabAction(row));
    strip.append(tab);
  }
  const list = button('', 'plain tab-list', () => switcher());
  list.title = '最近打开 · 切换对话';
  list.setAttribute('aria-label', list.title);
  list.append(icon('list'));
  host.append(strip, list);
  const split = button('', 'plain tab-split', () => {
    if (otherPane) { closeOtherPane(); layout(); }
    else if (previousTab()) beside(previousTab());
    else switcher();
  });
  split.append(icon('split'));
  split.title = otherPane ? '结束并排' : '并排查看上个对话';
  split.setAttribute('aria-label',split.title);
  split.setAttribute('aria-pressed',String(!!otherPane));
  if (previous || otherPane) host.append(split);
  const active = strip.querySelector('[aria-current]')?.parentNode;
  if (active) strip.scrollLeft = active.offsetLeft - (strip.clientWidth - active.clientWidth) / 2;
}
$('recentSwitch').onclick = () => switcher();
let switchKeys = 'k';
try {
  const key = localStorage.getItem('agentnote.switchKey');
  if (key === 'shift-k' || key === 'off') switchKeys = key;
} catch {}
function shortcutMenu() {
  const label = element('label', 'switch-keys', '切换快捷键');
  const select = element('select', '', '');
  select.append(new Option('Ctrl / ⌘ + K', 'k'), new Option('Ctrl / ⌘ + Shift + K', 'shift-k'),
    new Option('关闭', 'off'));
  select.value = switchKeys;
  select.onchange = () => {
    switchKeys = select.value;
    try { localStorage.setItem('agentnote.switchKey', switchKeys); } catch {}
  };
  label.append(select);
  return label;
}
function switcher(keyboard = false) {
  if (!catalog || !$('panel').hidden) return;
  sheet('切换对话', '最近打开', null);
  const find = element('input', 'switch-search', '');
  find.type = 'search';
  find.placeholder = '搜索设备、项目或对话';
  find.setAttribute('aria-label', '搜索并切换对话');
  const list = element('div', 'switch-list', '');
  content.append(find, list);
  if (keyboard || splitView()) content.append(shortcutMenu());
  const rows = new Map();
  for (const id of recentTabs) {
    const tab = openTabs.find(t => routeOf(t.row) === id);
    if (tab) rows.set(id, tab.row);
  }
  for (const row of [...openTabs.map(t => t.row), ...catalog]) {
    const id = routeOf(row);
    if (id && !rows.has(id)) rows.set(id, row);
  }
  const reopen = catalog.find(c => routeOf(c) === closedTabs[0]);
  if (reopen) bottom.append(button('重新打开上个关闭的对话', 'plain', () => {
    closeHistory();
    openThread(reopen, true);
  }));
  let index = 0;
  const populate = () => {
    const q = find.value.trim().toLowerCase();
    list.replaceChildren();
    index = 0;
    for (const row of rows.values()) {
      if (!([topic(row), projectPath(row)].join(' ').toLowerCase().includes(q))) continue;
      const group = element('div', 'switch-row', '');
      const choose = chatLink(row, '', 'switch-choice', () => {
        closeHistory();
        if (!activeChat(row)) openThread(row, true);
      });
      const caption = element('span', '', '');
      caption.append(element('b', '', topic(row)), element('small', '', projectPath(row)));
      choose.append(caption, activeChat(row) ? element('small', '', '当前') : taskBadge(row));
      if (!list.childElementCount) choose.classList.add('chosen');
      group.append(choose, tabAction(row));
      list.append(group);
      if (list.childElementCount >= 40) break;
    }
    if (!list.childElementCount) list.append(element('p', 'note', '没有匹配的对话。'));
  };
  find.oninput = populate;
  find.onkeydown = event => {
    if (event.isComposing) return;
    const choices = list.querySelectorAll('.switch-choice');
    if (!choices.length) return;
    if (event.key === 'Enter') {
      // Closing the dialog restores focus. Do not let native activation also
      // trigger the previously focused tab or switch-back button.
      event.preventDefault();
      return choices[index].click();
    }
    if (!['ArrowDown', 'ArrowUp'].includes(event.key)) return;
    event.preventDefault();
    choices[index].classList.remove('chosen');
    index = (index + (event.key === 'ArrowDown' ? 1 : -1) + choices.length) % choices.length;
    choices[index].classList.add('chosen');
    choices[index].scrollIntoView({ block: 'nearest' });
  };
  populate();
  if (keyboard) find.focus();
}
window.addEventListener('keydown', e => {
  if (!token || !catalog || !$('panel').hidden || document.querySelector('dialog[open]') ||
      e.isComposing || e.repeat || e.altKey || !(e.ctrlKey || e.metaKey)) return;
  if (e.key.toLowerCase() !== 'k' || switchKeys !== (e.shiftKey ? 'shift-k' : 'k')) return;
  e.preventDefault();
  switcher(true);
});
function rememberEditor() {
  const area = $('composer').querySelector('textarea');
  const id = routeOf(thread?.info);
  if (!id || !area || !area.value) return;
  editPositions.set(id, { start: area.selectionStart, end: area.selectionEnd, y: area.scrollTop });
}
function restoreEditor() {
  const area = $('composer').querySelector('textarea');
  const saved = editPositions.get(routeOf(thread?.info));
  if (saved && area?.value) {
    area.setSelectionRange(saved.start, saved.end);
    area.scrollTop = saved.y;
  }
}
function syncWorkspaceCatalog() {
  if (!catalog) return;
  openTabs = openTabs.filter(tab => {
    const match = catalogRow(tab.row);
    if (match) tab.row = match;
    return !!match;
  });
  if (otherPane && !catalogRow(otherPane.row)) closeOtherPane();
  saveTabs();
  if (thread?.chat) paintTabs();
}
function enterChat(row, fromHistory) {
  rememberEditor();
  if (otherPane && sameChat(otherPane.row, row)) {
    savePaneAnchor();
    const previous = thread?.info;
    closeOtherPane();
    if (previous && !sameChat(previous, row)) otherPane = { row: previous, tag: '' };
  }
  const href = conversationURL(row);
  const replace = fromHistory || !!pushTarget || !href || location.hash === href.substring(1);
  pushTarget = focused = '';
  if (!fromHistory || !routeFromHash())
    history[replace ? 'replaceState' : 'pushState'](null, '', href || '/');
  if (row) touchTab(row);
}
function workspaceTitle() {
  const route = routeOf(thread?.info);
  // Keep window titles distinguishable without exposing conversation text.
  if (route) document.title = 'AgentNote · 对话 ' + route.slice(0, 6);
}
function noticeTools(card, open = true) {
  const more = card.querySelector('.notice-more');
  if (!more) return;
  more.setAttribute('aria-expanded', String(open));
  card.querySelector('.notice-options').hidden = !open;
}
// Sliding reveals actions only. Preserve native selection, edge-back gestures,
// and horizontal scrolling inside charts, formulas, code and tables.
let touchGesture = null;
function resetGesture() {
  clearTimeout(touchGesture?.timer);
  touchGesture = null;
  $('pullStatus').hidden = true;
}
$('inbox').addEventListener('touchstart', e => {
  resetGesture();
  if (e.touches.length !== 1 || e.touches[0].clientX < 28 ||
      e.target.closest('input, textarea, select, button, pre, table, .markdown, .tab-strip, #sideChat')) return;
  const card = e.target.closest('#cards article.sheet');
  const link = e.target.closest('.session-row, .tab-choose');
  const row = link && catalog?.find(c => conversationURL(c) === link.getAttribute('href'));
  const area = e.target.closest('#directory');
  const pull = area ? area.scrollTop === 0 && (splitView() || window.scrollY <= 0) :
    !thread && window.scrollY <= 0;
  if (!card && !row && !pull) return;
  const { clientX, clientY } = e.touches[0];
  const gesture = touchGesture = { card, row, pull, area, clientX, clientY };
  if (row || card) gesture.timer = setTimeout(() => {
    if (touchGesture !== gesture || !getSelection()?.isCollapsed) return;
    resetGesture();
    if (row) workspaceActions(row);
    else noticeTools(card);
  }, 560);
}, { passive: true });
$('inbox').addEventListener('touchmove', e => {
  const g = touchGesture;
  if (!g || e.touches.length !== 1) return resetGesture();
  const x = e.touches[0].clientX - g.clientX;
  const y = e.touches[0].clientY - g.clientY;
  if (Math.abs(x) + Math.abs(y) > 9) clearTimeout(g.timer);
  if (g.pull && y > 15 && y > 2 * Math.abs(x)) {
    g.refresh = y > 78;
    $('pullStatus').hidden = false;
    $('pullStatus').textContent = g.refresh ? '松开刷新' : '下拉刷新';
  } else {
    g.refresh = false;
    g.slide = x < -65 && -x > 2 * Math.abs(y);
  }
}, { passive: true });
$('inbox').addEventListener('touchcancel', resetGesture, { passive: true });
$('inbox').addEventListener('touchend', () => {
  const g = touchGesture;
  resetGesture();
  if (!g || !getSelection()?.isCollapsed) return;
  if (g.refresh) (g.area ? $('dirRefresh') : $('refresh')).click();
  else if (g.slide && g.card) noticeTools(g.card);
  else if (g.slide && g.row) workspaceActions(g.row);
}, { passive: true });

// A worker gets only a ranking, never a credential, message, or route. The
// current login must be able to read the exact message before claiming it.
async function notificationRank(id) {
  if (!token || !opaqueID(id) || !$('intro').hidden || !$('panel').hidden ||
      document.querySelector('dialog[open]')) return 0;
  const auth = token;
  try {
    const match = items.find(m => m.id === id) || await api('inbox?id=' + encodeURIComponent(id));
    if (token !== auth || match.id !== id || match.dismissed) return 0;
    if (match.session && activeChat(match)) return 3;
    return document.querySelector('#composer textarea')?.value ? 1 : 2;
  } catch { return 0; }
}

function layout() {
  const chat = !!thread?.chat;
  const split = splitView();
  const browsing = !split && !thread && catalog !== null && directory;
  $('inbox').classList.toggle('split', split);
  $('sidebar').classList.toggle('collapsed', split && collapsed);
  const toggle = $('toggleDirectory');
  toggle.hidden = !split;
  toggle.title = collapsed ? '展开侧边栏' : '收起侧边栏';
  toggle.setAttribute('aria-label', toggle.title);
  toggle.setAttribute('aria-expanded', String(!collapsed));
  const list = !thread && !browsing;
  $('inbox').classList.toggle('browsing', browsing);
  $('inbox').classList.toggle('chatting', chat);
  $('appTop').hidden = chat && !split;
  $('openInbox').hidden = !split && !browsing;
  $('openInbox').classList.toggle('selected', split && list && !tasksOnly);
  $('openTasks').setAttribute('aria-pressed', String(tasksOnly));
  $('inbox').classList.toggle('tasks', tasksOnly);
  $('pageTitle').textContent = tasksOnly ? '任务' : '通知中心';
  $('refresh').setAttribute('aria-label', tasksOnly ? '刷新任务' : '刷新通知中心');
  $('taskFilters').hidden = !list || !tasksOnly;
  if (!list || (!tasksOnly && !pendingOnly)) $('taskBoard').hidden = $('taskIssues').hidden = true;
  $('openDirectory').hidden = split || !list || !catalog;
  $('notices').hidden = !catalog;
  $('inboxHeading').hidden = chat || browsing;
  $('readAll').hidden = !list || tasksOnly || !inboxActions;
  $('readAll').title = archived ? '标记所有归档消息为已读' : '标记所有未归档消息为已读';
  $('directory').hidden = split ? collapsed : !browsing;
  if (!split || collapsed) $('dirOffline').hidden = true;
  if (split && !collapsed) drawDirectory();
  $('cards').hidden = browsing || tasksOnly;
  $('threadBar').hidden = !thread;
  $('tabs').hidden = !list || tasksOnly;
  if (!list || tasksOnly) $('projectBar').hidden = true;
  $('composer').hidden = !chat;
  $('older').hidden = !chat || !thread.hasMore;
  $('importOlder').hidden =
    !chat || !historyEnabled || !thread.info?.project || thread.hasMore || thread.info.temporary;
  if (!chat) $('jumpLatest').hidden = true;
  $('threadMeta').hidden = !chat;
  $('threadMore').hidden = !chat || !thread.info?.id || !Object.hasOwn(thread.info, 'pinned');
  $('chatRefresh').hidden = !chat;
  $('threadFiles').hidden = !chat || !thread.info?.project;
  fileDesk.update();

  document.title = 'AgentNote · ' + (thread ? '对话' : browsing ? '对话目录' : tasksOnly ? '任务' : '通知中心');
  workspaceTitle();
  paintTabs();
}

function compactAction(control, symbol) {
  control.title = control.textContent;
  control.replaceChildren(icon(symbol), element('span', 'sr', control.title));
  return control;
}
function appendChatInput(block, entry, steering) {
  const user = element('div', 'user-message', '');
  user.dataset.job = entry.id;
  if (steering) user.append(element('b', '', '补充说明'));
  user.append(element('div', '', entry.text));
  const state = entry.history_result_id ? 'stored' : entry.status;
  const line = element('div', 'user-status ' + state, stamp(entry.created_at));
  if (entry.model && state !== 'completed')
    line.append(document.createTextNode(' · ' + modelLabel(entry.model, entry.effort)));
  if (state === 'completed') line.append(icon('check'));
  else line.append(document.createTextNode(' · ' + receiptLabel(entry)));
  if (entry.error && !entry.history_result_id)
    line.append(document.createTextNode(' · ' + entry.error));
  block.append(user, line);
}
// The history contains synced final answers and follow-ups from AgentNote.
// Never infer a missing desktop prompt from model output.
function chatTurn(item, previousText) {
  const block = element('article', 'turn', '');
  block.dataset.id = item.id;
  const time = stamp(item.created_at);
  if (item.category === 'permission' && !item.history && (item.approval || item.approval_handled || item.approval_kind)) {
    block.append(approvalCard(item));
  } else if (item.connected === true) {
    const notice = element('div', 'history-connected', '');
    notice.append(icon('check'), document.createTextNode('已连接原会话'));
    block.append(notice);
  } else if (!item.mobile_start && (item.category === 'stop' || item.category === 'live')) {
    if (item.desktopStatus) {
      const status = element('div', 'desktop-live-status', '');
      status.append(icon('desktop'), document.createTextNode(item.desktopStatus));
      block.append(status);
    }
    if (item.desktop_prompt) {
      const prompt = element('div', 'user-message desktop-prompt', '');
      const label = element('b', '', item.history ? '历史输入' : '电脑端输入');
      label.prepend(icon('desktop'));
      prompt.append(label, element('div', '', item.desktop_prompt));
      if (item.prompt_truncated)
        prompt.append(element('small', '', '已截断，完整输入请在电脑查看。'));
      if (item.category === 'live') prompt.classList.add('live-prompt');
      block.append(prompt);
    }
    if (!item.history)
      for (const entry of item.desktop_steers || []) appendChatInput(block, entry, true);
    if (item.category === 'live') return block;
    const header = element('div', 'author', '');
    const mark = element('img', '', '');
    mark.alt = '';
    mark.src = '/icon.svg';
    header.append(mark, element('b', '', 'Codex'), element('time', '', time));
    const duration = finishedTime('completed', item.duration_seconds);
    if (duration) header.append(element('span', 'task-time', duration));
    if (item.history) header.append(element('span', 'source-history', '历史同步'));
    if (item.archived) header.append(element('span', '', '已归档'));
    const content = item.full_text || item.body;
    const text = previousText || element('div', 'agent-text', '');
    if (!previousText) {
      text.append(markdown(content, item));
      if (item.truncated) text.append(element('p', 'warn', '内容已截断，完整回答请在原会话中查看。'));
    }
    block.append(header);
    if (item.selected_model)
      block.append(element('div', 'model-hint', '已选 ' + modelLabel(item.selected_model, item.selected_effort)));
    if (item.progress?.length) block.append(progressPanel(item.progress, false));
    block.append(text);
    if (item.category==='stop' && !item.history && item.full_text && item.session && item.project && fileActions)
      block.append(turnCard(item));
    const copy = compactAction(copyControl(content, '复制回答'), 'copy');
    block.append(copy);
    if (searchEnabled && item.full_text && item.session && item.project) {
      const save = button(item.favorite ? '已收藏' : '收藏', 'plain answer-save',
        () => item.favorite ? favoriteDetails(item.id) : editFavorite(item));
      compactAction(save, 'star');
      save.setAttribute('aria-pressed', String(!!item.favorite));
      copy.classList.add('with-favorite');
      block.append(save);
    }
    if (navigator.share && content) {
      const share = button('分享回答', 'plain answer-share', async () => {
        try {
          await navigator.share({ text: content });
        } catch (err) {
          if (err.name !== 'AbortError' && block.isConnected) show('无法分享，请复制回答。');
        }
      });
      block.append(compactAction(share, 'share'));
    }
  } else if (!item.mobile_start) {
    const notice = element('aside', 'chat-notice', '');
    notice.append(icon('bell'), element('span', '', item.title + ' · ' + time));
    if (item.body !== item.title) notice.append(element('p', '', item.body));
    block.append(notice);
    if (item.status === 'pending') block.append(formFor(item));
    if (item.answer) block.append(element('div', 'user-message', item.answer));
  }
  for (const { entry, steering } of followupEntries(item.followup)) appendChatInput(block, entry, steering);
  staleDraft(item, block);
  return block;
}
const seenInChat = new IntersectionObserver(
  (entries) => {
    for (const entry of entries) {
      if (!thread?.chat || document.hidden || $('inbox').hidden ||
          !entry.isIntersecting || !entry.target.isConnected) continue;
      const item = items.find((i) => i.id === entry.target.dataset.id);
      seenInChat.unobserve(entry.target);
      if (item && !item.read) mark(item, { read: true });
    }
  },
  { rootMargin: '-70px 0px -100px 0px' },
);
document.addEventListener('visibilitychange', () => {
  if (!thread?.chat || document.hidden) return;
  for (const item of items) {
    const node = nodes.get(item.id);
    if (!item.read && node && !node.parked) {
      seenInChat.unobserve(node.el);
      seenInChat.observe(node.el);
    }
  }
});
function composerState(latest, row) {
  const step = latest?.followup;
  const task = taskState(row);
  const uncertain =
    task === 'disconnected' ||
    (task === 'unknown' && (step?.status === 'running' || row?.started_at));
  const steering = !uncertain && step?.status === 'running' && step.steerable;
  const busy = uncertain || task === 'approval' || liveStates.has(task);
  const resume = !busy && canContinue(latest);
  const allowed = latest && !latest.stop_disabled && permissionMode(latest) &&
    (steering || resume || (!busy && !step && latest.can_reply));
  return {step, task, uncertain, steering, busy, resume, allowed};
}
function chatComposer(latest) {
  const root = $('composer');
  const {step,task,uncertain,steering,busy,resume,allowed} = composerState(latest,thread.info);
  const recover = !busy && canRecover(latest);
  const retry = !busy && canRetry(latest);
  const row = thread.info;
  const desktop = desktopActivity();
  const canSteer = desktopCanSteer(desktop);
  const approval = items.find(actionable) ||
    (task === 'approval' && items.find((i) => i.category === 'permission' && !i.history));
  const approvalHint = approval && (approval.approval || approval.approval_handled || approval.approval_kind)
    ? actionable(approval) ? '请核对本轮的权限申请。' : approvalStatus(approval)
    : '等待电脑端审批，请在原会话中确认。';
  // A desktop notification can precede the first activity heartbeat. Retain
  // the historical anchor until the server reports a live turn or a real Stop.
  const watchable = thread.desktopLive && (task === 'running' || task === 'approval');
  const linkTarget = historyConnect && !latest && !row?.desktop_live && row?.history_count > 0 &&
    ((!busy && row.stub) || watchable) && items.find(i => i.history && sameChat(i, row))?.id;
  // A sync-time snapshot can explain the next step. Only a fresh desktop_live
  // record can identify an active turn or authorize a steer.
  const liveHint = linkTarget && row.stub && thread.desktopLive && !thread.fromCache &&
    (row.live_hint === 'running' ? '同步时正在运行' : row.live_hint === 'approval' ? '同步时等待审批' : '');
  const next = JSON.stringify([
    task,
    linkTarget,
    liveHint,
    // A fresh capabilities response must not rebuild an unrelated draft
    // editor restored from the local page cache.
    !!linkTarget && thread.desktopLive,
    desktop && conversationKey(desktop),
    canSteer,
    approvalHint,
    approval?.id,
    (retry || resume) && [step.id, step.text],
    latest?.stop_disabled,
    step?.result_id,
    step?.not_submitted,
    recover && step.id,
    step?.history_result_id,
    latest && conversationKey(latest, steering),
    step?.status,
    !!allowed,
    allowed && !steering && followupModels(latest),
  ]);
  if (composerSignature === next) return;
  composerSignature = next;
  root.replaceChildren();
  $('threadPermission').replaceChildren();
  if (desktop || latest) $('threadPermission').append(permissionBadge(desktop || latest));
  if (actionable(approval)) {
    const open = button('核对权限申请', 'approval-open', () =>
      reviewApproval(items.find((i) => i.id === approval.id)));
    open.prepend(icon('lock'));
    root.append(open);
  } else if (canSteer) {
    conversationInput(desktop, null, root, true);
  } else if (desktop) {
    const message = task === 'approval' ? approvalHint :
      task !== 'running' ? '无法确认电脑上的本轮状态，请在原会话核对，不要重复发送。' :
        '本轮暂不可追加。可在电脑端 anc manage → H → L 核对「电脑回合追加」。';
    root.append(element('p', 'chat-state', message));
  } else if (allowed) {
    conversationInput(latest, null, root, steering);
  } else if (linkTarget) {
    const action = button(liveHint ? '连接并查看进展' : '连接原会话', 'connect-turn', () =>
      requestHistory(row, { kind: 'connect', latest_id: linkTarget }, closeHistory),
    );
    action.prepend(icon('chat'));
    const hint = liveHint ? liveHint + '。连接后核对当前状态，不会发送消息。' :
      thread.desktopLive ? '可查看正在运行的回合，连接不会发送消息。' :
        '按现有权限核对最新一轮，不会发送消息。';
    root.append(action, element('p', 'recover-hint', hint));
  } else if (!busy && latest?.stop_disabled) {
    root.append(element('p', 'chat-state', stopDisabledHint));
  } else if (retry) {
    root.append(retryButton(latest), element('p', 'recover-hint', '核对原消息和项目权限后再发送。'));
  } else if (recover) {
    const hint = step.history_result_id
      ? '核对本轮回答后可继续对话，不会重发问题。'
      : '只查找本轮回答，不会重发问题。';
    root.append(recoveryButton(latest), element('p', 'recover-hint', hint));
  } else if (!busy && step?.history_result_id) {
    root.append(element('p', 'chat-state', '已从历史找回回答。请从最新可回复的会话继续。'));
  } else {
    const message = uncertain
      ? '暂时无法确认进度，请在电脑端核对。'
      : task === 'approval'
        ? approvalHint
        : busy && !step
          ? 'Codex 正在处理本轮输入。'
          : liveStates.has(step?.status)
            ? states[step.status]
            : step?.status === 'completed'
              ? step.result_id
                ? '等待同步新回答'
                : '任务已完成，回答可能已被通知规则过滤。请在电脑端核对。'
              : step?.not_submitted
                ? '消息未提交，请从最新可回复的会话继续。'
                : step
                  ? '本轮未完成，请在原会话核对。'
                  : '当前仅可查看，需从最新可回复的会话继续。';
    root.append(element('p', 'chat-state', message));
  }
}
// Keep a stop shortcut next to an empty steering field, or beside the read-only
// run status. Refresh a changed ticket without reconstructing a focused editor.
function syncComposerStop() {
  const root = $('composer');
  const host = root.querySelector('.continue .actions, .chat-state');
  const previous = root.querySelector('.compose-stop');
  const row = thread?.info;
  if (!host || taskState(row) !== 'running' || row?.interrupt?.state !== 'ready' || !row.interrupt.ticket) {
    previous?.remove();
    return;
  }
  const ticket = row.interrupt.ticket;
  if (previous?.ticket === ticket) return;
  previous?.remove();
  const stop = button('停止本轮运行', 'compose-stop', () => {
    const current = thread?.info;
    if (stop.isConnected && taskState(current) === 'running' &&
        current.interrupt?.state === 'ready' && current.interrupt.ticket === ticket)
      confirmInterrupt(current);
  });
  stop.ticket = ticket;
  host.append(compactAction(stop, 'stopSquare'));
}
// Use a turn anchor instead of the total page height, which changes on iPad
// rotation and when new answers arrive. Do not redirect a notification tap.
function rememberReading() {
  if (!thread?.chat || !thread.opened || $('inbox').hidden || !workStore || reading || fullscreen)
    return;
  const id = routeOf(thread.info) || thread.source;
  if (!id) return;
  const anchor = !$('jumpLatest').hidden && [...$('cards').children].find((el) =>
    el.dataset.id && el.getBoundingClientRect().bottom > $('threadBar').offsetHeight);
  if (!anchor && !positions.has(id)) return;
  positions.delete(id);
  if (anchor) positions.set(id, {
    id, at: Date.now(), turn: anchor.dataset.id, y: anchor.getBoundingClientRect().top,
  });
  localWork((work) => {
    work.positions = work.positions.filter((entry) => entry.id !== id).slice(-31);
    if (anchor) work.positions.push(positions.get(id));
  });
}
let readingTimer;
window.addEventListener('scroll', () => {
  clearTimeout(readingTimer);
  if (thread?.chat) readingTimer = setTimeout(rememberReading, 350);
}, { passive: true });
window.addEventListener('pagehide', rememberReading);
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
  if (height) document.body.style.setProperty('--compose-height', height + 10 + 'px');
}).observe($('composer'));
window.addEventListener('scroll', chatScroll, { passive: true });
$('jumpLatest').onclick = jumpToEnd;
// Recycle heavy markdown descendants outside the reading window. Keep a
// measured shell per message so existing anchors, pagination and find-in-chat
// still point at a real element. Never evict a focused editor or open viewer.
function materialize(id) {
  const node = nodes.get(id);
  if (node?.parked) {
    const el = node.el;
    const item = items.find(row => row.id === id);
    if (!item) return;
    const full = chatTurn(item);
    el.style.height = '';
    el.classList.remove('parked');
    el.replaceChildren(...full.childNodes);
    node.parked = false;
    if (!item.read) seenInChat.observe(el);
  }
  return node?.el;
}
let recycleFrame = 0;
function scheduleWindow() {
  if (recycleFrame || !thread?.chat || items.length <= 40) return;
  recycleFrame = requestAnimationFrame(() => {
    recycleFrame = 0;
    if (!thread?.chat || items.length <= 40 || $('inbox').hidden || reading || fullscreen) return;
    const selection = window.getSelection();
    const margin = innerHeight * 2;
    const positions = [...nodes.entries()].map(([id,node]) => [id,node,node.el.getBoundingClientRect()]);
    const anchor = positions.find(([, , rect]) => rect.bottom > $('threadBar').offsetHeight);
    for (const [id, node, rect] of positions) {
      const {el} = node;
      if (rect.bottom >= -margin && rect.top <= innerHeight + margin) {
        materialize(id);
      } else if (!node.parked && rect.height > 0 && !el.contains(document.activeElement) &&
        !selection?.containsNode(el,true) && el.querySelector('.agent-text') &&
        !el.querySelector('textarea, .media-panel, details[open], .located-text')) {
        seenInChat.unobserve(el);
        el.style.height = rect.height + 'px';
        el.classList.add('parked');
        el.replaceChildren();
        node.parked = true;
      }
    }
    if (anchor) {
      const delta = anchor[1].el.getBoundingClientRect().top - anchor[2].top;
      if (Math.abs(delta) > 1) window.scrollBy(0, delta);
    }
  });
}
window.addEventListener('scroll', scheduleWindow, {passive:true});
window.addEventListener('resize', scheduleWindow, {passive:true});

function drawChat(prepend = false) {
  $('cards').querySelector(':scope > .chat-loading')?.remove();
  scheduleWindow();
  const container = $('cards');
  const current = thread;
  if (current.info) {
    touchTab(current.info);
    paintTabs();
    workspaceTitle();
    $('threadName').textContent = topic(current.info);
    $('threadInfo').textContent = [deviceTitle(current.info), current.project]
      .filter(Boolean)
      .join(' / ');
  }
  const task = taskState(current.info);
  const timing = JSON.stringify([
    task,
    current.info?.not_submitted,
    current.info?.started_at,
    current.info?.approval_at,
    current.info?.approval_status,
    current.info?.interrupt,
    current.info?.duration_seconds,
    task === 'disconnected' && current.info.last_heartbeat,
  ]);
  if (!$('threadTask').firstChild || current.timing !== timing) {
    current.timing = timing;
    $('threadTask').replaceChildren(taskBadge(current.info));
    const stop = interruptControl(current.info);
    if (stop) $('threadTask').append(stop);
  }
  const nearEnd = document.documentElement.scrollHeight - window.innerHeight - window.scrollY < 145;
  const latest = items.find((i) => i.category === 'stop' && !i.history);
  // The pending input shares its ID with the final answer. It is never a
  // message, read receipt, reply target or history cursor.
  const ordered = [...items].reverse();
  const desktop = desktopActivity();
  const pending = !desktop || current.pending?.id === desktop.id ? current.pending : null;
  const activeId = desktop?.id || pending?.id;
  if (activeId && !items.some((item) => item.id === activeId)) {
    ordered.push({
      id: activeId,
      category: 'live',
      created_at: pending?.created_at || current.info?.started_at,
      read: true,
      desktop_prompt: pending?.text,
      prompt_truncated: pending?.truncated,
      desktopStatus: desktop && (task === 'running' ? '已连接电脑回合 · 运行中' :
        task === 'approval' ? '已连接电脑回合 · 等待审批' : '电脑回合 · 状态待确认'),
      desktop_steers: desktop?.steers,
    });
  }
  const lastSteer = desktop?.steers.at(-1)?.id;
  const moved =
    items[0]?.id !== current.newest ||
    current.lastMessage !== items[0]?.followup?.id ||
    current.lastPending !== activeId || current.lastSteer !== lastSteer;
  current.lastPending = activeId;
  current.lastSteer = lastSteer;
  current.newest = items[0]?.id;
  current.lastMessage = items[0]?.followup?.id;
  const visible = new Set(ordered.map((i) => i.id));
  for (const [id, n] of nodes)
    if (!visible.has(id)) {
      unmount(n);
      nodes.delete(id);
    }
  ordered.forEach((item, i) => {
    let n = nodes.get(item.id);
    const content = item.full_text || item.body;
    const signature = JSON.stringify([
      item.category,
      item.mobile_start,
      item.favorite,
      item.connected,
      item.approval?.live ? { ...item.approval, expires_at: null } : item.approval,
      item.approval_handled,
      item.approval_kind,
      item.duration_seconds,
      item.selected_model,
      item.selected_effort,
      item.progress,
      item.history,
      visibleFollowup(item.followup),
      item.desktop_prompt,
      item.desktopStatus,
      item.desktop_steers,
      item.prompt_truncated,
      item.can_reply,
      item.stop_disabled,
      item.archived,
      item.status,
      item.answer,
      item.permission_mode,
      item.has_full,
      item.truncated,
      item.key_id,
    ]);
    if (!n || n.signature !== signature || n.content !== content) {
      // Updating receipts or reply permissions must not tear down an open
      // viewer. Only reuse rendered content for the same answer and scope.
      const reusable = n && n.content === content && n.history === item.history &&
        n.truncated === item.truncated && n.target === conversationKey(item);
      const el = chatTurn(item, reusable && n.el.querySelector('.agent-text'));
      if (n) {
        seenInChat.unobserve(n.el);
        n.el.replaceWith(el);
      }
      n = {
        el, signature, content, history: item.history, truncated: item.truncated,
        target: conversationKey(item),
      };
      nodes.set(item.id, n);
      if (!item.read) seenInChat.observe(el);
    }
    if (container.children[i] !== n.el) container.insertBefore(n.el, container.children[i] || null);
  });
  // In a figure-heavy answer the floating shortcut would obscure labels and
  // the attachment footer. Give it a fixed slot in the conversation toolbar.
  const jump = $('jumpLatest');
  if (container.querySelector('.media-panel')) {
    if (jump.parentNode !== $('threadBar')) $('chatRefresh').before(jump);
  } else if (jump.parentNode === $('threadBar')) $('composer').before(jump);
  const advanced = currentProgress(container, current);
  const stale = [...desktopDrafts(current.info)].filter(({key}) =>
    !sending.has(key) && (!desktop || key !== conversationKey(desktop) || !desktopCanSteer(desktop)));
  const draftTag = JSON.stringify(stale.map(({key}) => [key, retryIds.has(key), drafts.get(key)]));
  if (draftTag !== current.desktopDraftTag) {
    current.desktopDraftTag = draftTag;
    container.querySelector('.desktop-drafts')?.remove();
    if (stale.length) {
      const section = element('aside', 'desktop-drafts', '');
      for (const {key} of stale) showStaleDraft(key, section);
      container.append(section);
    }
  }
  discardStaleMedia();
  $('empty').hidden = !!ordered.length || !!current.progress?.length;
  $('empty').querySelector('p').textContent = current.info?.temporary
    ? task === 'failed'
      ? '本轮已中断，没有生成回答。'
      : task === 'disconnected' || task === 'unknown'
        ? '尚未收到本轮回答。'
        : '正在等待本轮回答。'
    : current.info?.stub
      ? '云端暂无记录。原电脑仍保留对话时，可在上方重新同步。'
      : '该对话的记录已清理或已过期。';
  $('older').hidden = !current.hasMore;
  $('importOlder').hidden =
    !historyEnabled || !current.info?.project || current.hasMore || current.info.temporary;
  chatComposer(latest);
  syncComposerStop();
  if (prepend) return;
  // Do not move a reader who is scrolling through previous turns. Long new
  // answers start at their own heading, never at the last line of a code block.
  const first = !current.opened;
  if (first) restoreEditor();
  current.opened = true;
  requestAnimationFrame(() => {
    if (thread !== current || !$('panel').hidden) return;
    const saved = first && current.restorePosition && task !== 'approval' && (positions.get(routeOf(current.info)) || positions.get(current.source));
    const anchor = saved && materialize(saved.turn);
    if (anchor && Date.now() - saved.at < draftTTL)
      window.scrollBy(0, anchor.getBoundingClientRect().top - saved.y);
    else if (first || (nearEnd && (moved || advanced))) {
      const last = container.lastElementChild;
      const height = window.innerHeight - $('threadBar').offsetHeight - $('composer').offsetHeight;
      if (last && last.offsetHeight > height && !items[0]?.followup)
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
    if (result.history_revision != null && result.history_revision !== scope.historyRevision)
      return sync();
    const anchor = nodes.get(cursor).el;
    const y = anchor.getBoundingClientRect().top;
    thread.hasMore = result.has_more;
    items.push(...result.items);
    retainPage();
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
  if (reading && n.el.contains(reading.owner)) releaseMedia();
  if (fullscreen && n.el.contains(fullscreen.owner)) fullscreen.close();
  seenInChat.unobserve(n.el);
  inView.unobserve(n.el);
  n.el.remove();
}
function isNotice(item) {
  return !item.session || item.category !== 'stop' || item.status === 'pending';
}
function render() {
  if (tasksOnly && location.hash) tasksOnly = false;
  layout();
  if (thread?.chat) return drawChat();
  if (!thread && catalog && directory && !splitView()) {
    $('empty').hidden = true;
    return drawDirectory();
  }
  if (tasksOnly) return renderTasks();
  filterProjects();
  $('tabs').hidden = !!thread;
  $('threadBar').hidden = !thread;
  $('count').hidden = archived;
  const project = thread ? '' : $('project').value;
  const matches = (item) =>
    (!project || project === item.project) && (!noticesOnly || isNotice(item));
  const filtered = items.filter(matches);
  const { approvals, issues } = archived || thread ? { approvals: [], issues: [] } : reviewTasks(project);
  const count = filtered.filter((i) => i.status === 'pending').length + approvals.length + issues.length;
  if (pendingOnly) renderBoard(approvals, issues);
  $('count').textContent = count;
  $('notices').setAttribute('aria-pressed', String(noticesOnly));
  $('all').setAttribute('aria-pressed', String(!pendingOnly && !archived && !noticesOnly));
  $('pending').setAttribute('aria-pressed', String(pendingOnly));
  $('archived').setAttribute('aria-pressed', String(archived));
  $('empty').hidden = !!(pendingOnly ? count : filtered.length);
  $('empty').querySelector('p').textContent = pendingOnly
    ? '暂无待处理事项。'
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
      visibleFollowup(item.followup),
      item.can_reply,
      item.stop_disabled,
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
      item.title,
      item.notice_title,
      inboxActions,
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
    if (!isNotice(items.find((i) => i.id === id))) noticesOnly = false;
    $('project').value = '';
    render();
    if ($('panel').hidden) nodes.get(id).el.scrollIntoView({ block: 'start' });
  }
}
function clearLogin(announce = true) {
  controlCloud('reset');
  if (workStore) clearShelf(workStore).catch(shelfProblem);
  else if (token && crypto.subtle) fingerprint(utf8.encode(token)).then(owner => clearShelf(owner)).catch(shelfProblem);
  $('offlineStartup').hidden = true;
  clearWorkspace(announce);
  endWatch();
  checkedPush = 0;
  localReceipts.clear();
  releaseMedia();
  dismissManager();
  closeHistory();
  pendingHistory.clear();
  submittedApprovals.clear();
  clearNewDrafts();
  forgetWork();
  viewTag = sidebarTag = '';
  idleTicks = failedReads = 0;
  bridges.clear();
  drawQuotaRing([],0);
  createProjects = [];
  historyProjects = [];
  historyTitles = false;
  historyConnect = false;
  historyEnabled = false;
  closeExtras();
  searchEnabled = false;
  $('openFavorites').hidden = $('searchText').hidden = true;
  stopFileCalls();
  projectKeys.clear();
  keyTransaction((store) => store.clear());
  token = '';
  pushInventory = supportsDevicePush = false;
  resetPushFocus();
  taskClock = null;
  revision++;
  syncInFlight = 0;
  const forgotten = announce ? forgetLogin() : writeLogin('sessionStorage', null);
  items = [];
  nodes.clear();
  expanded.clear();
  clearFileDrafts();
  drafts.clear();
  retryIds.clear();
  modelChoices.clear();
  sending.clear();
  inView.disconnect();
  seenInChat.disconnect();
  hideSearch();
  deviceKey = projectKey = catalog = null;
  sidebarRequest = null;
  catalogUnread.clear();
  collapsed = false;
  $('dirOffline').hidden = true;
  $('directory').scrollTop = 0;
  $('homeProjects').open = true;
  directoryLimits.clear();
  deviceAliases.clear();
  directory = true;
  composerSignature = directorySignature = boardSignature = '';
  for (const id of ['taskDevice', 'taskProject']) delete $(id).dataset.options;
  $('taskSummary').textContent = '';
  for (const id of [
    'taskBoard',
    'taskIssues',
    'taskDevice',
    'taskProject',
    'composer',
    'deviceRows',
    'projectRows',
    'shortcutRows',
    'sessionRows',
    'recentRows',
    'threadPermission',
    'threadTask',
    'threadBridge',
    'bridgeDetails',
    'bridgeNodes',
    'pinnedRows',
    'runningRows',
  ])
    $(id).replaceChildren();
  $('dirTitle').textContent = $('dirParent').textContent = '';
  $('projectFiles').onclick = $('newChat').onclick = $('findLocal').onclick = null;
  $('newLabel').textContent = '新建对话';
  $('cards').replaceChildren();
  $('project').replaceChildren();
  delete $('project').dataset.items;
  $('projects').replaceChildren();
  $('threadNumber').textContent = $('threadName').textContent = $('threadInfo').textContent = '';
  $('issuedKey').replaceChildren();
  $('issued').hidden = true;
  $('login').hidden = false;
  $('login').reset();
  $('loginError').hidden = $('retrySaved').hidden = true;
  connecting(false);
  if (!forgotten) loginError('无法确认本机登录信息已清除。请检查浏览器的网站数据。');
  $('panel').hidden = $('inbox').hidden = true;
  base = draft = null;
  prefSeq++;
  loadingPrefs = false;
  $('quickState').hidden = true;
  $('intro').hidden = false;
  tasksOnly = pendingOnly = noticesOnly = false;
  pushTarget = '';
  inboxActions = mobileEnabled = autoExpand = archived = false;
  thread = null;
  focused = '';
  history.replaceState(null, '', '/');
}
let sidebarRequest = null, lastCatalog = 0;
function applyCatalog(result) {
  sidebarTag = result.view_tag || '';
  lastCatalog = Date.now();
  $('dirOffline').hidden = true;
  bridges = groupBy(Array.isArray(result.bridges) ? result.bridges : [], deviceId);
  refreshQuotaRing();
  catalog = Array.isArray(result.catalog) ? result.catalog : null;
  // Discard cached copies of removed chats and obsolete history pages.
  for (const [key, cached] of hotPages) {
    const row = catalog?.find(candidate => sameChat(candidate, cached.rows[0]));
    if (!row || row.history_revision !== cached.version ||
        (row.erase_revision !== cached.erase && row.count < cached.count)) hotPages.delete(key);
  }
  syncWorkspaceCatalog();
  historyProjects = result.history_projects || [];
  historyTitles = result.history_titles === true;
  createProjects = Array.isArray(result.create_projects) ? result.create_projects : [];
  catalogUnread.clear();
  for (const item of result.items)
    if (item.status === 'pending' || item.read === false) catalogUnread.add(item.id);
  showInboxCount();
}
// Mirror confirmed read receipts without fetching the full catalog for every
// visible turn. Pending questions still count until they have been answered.
const catalogUnread = new Set();
function updateCatalogRead(item, read) {
  if (!catalog || item.archived || item.status === 'pending' || catalogUnread.has(item.id) !== read)
    return;
  if (read) catalogUnread.delete(item.id);
  else catalogUnread.add(item.id);
  showInboxCount();
  const row = item.session && catalog.find((entry) => sameChat(entry, item));
  if (row) {
    row.unread = Math.max(0, (row.unread || 0) + (read ? -1 : 1));
    if (!$('directory').hidden) drawDirectory();
  }
}
function showInboxCount() {
  const count = catalogUnread.size;
  $('openInbox').setAttribute('aria-label', count ? '通知中心，' + count + ' 条待处理或未读' : '通知中心');
  $('inboxCount').textContent = count;
  $('inboxCount').hidden = !count;
}
// Never replace open chat items, drafts or the current history cursor with a
// directory response. A foreground catalog read or account change supersedes it.
async function refreshSidebar(force = false) {
  if (!splitView() || collapsed || (!thread && !archived) || $('inbox').hidden) return;
  if (!force && (sidebarRequest || Date.now() - lastCatalog < 15000)) return;
  const request = {};
  sidebarRequest = request;
  lastCatalog = Date.now();
  try {
    const result = await api('inbox?catalog=1', null, { tag: force ? '' : sidebarTag, texts: new Map() });
    if (sidebarRequest !== request || !splitView() || collapsed) return;
    if (result.unchanged) {
      $('dirOffline').hidden = true;
      return;
    }
    if (!Array.isArray(result.catalog)) throw new Error();
    applyCatalog(result);
    cacheDirectory();
    drawDirectory();
  } catch (err) {
    if (sidebarRequest !== request) return;
    if (err.status === 401) clearLogin();
    else if (splitView() && !collapsed) $('dirOffline').hidden = false;
  } finally {
    if (sidebarRequest === request) sidebarRequest = null;
  }
}

let syncInFlight = 0, viewTag = '', sidebarTag = '', failedReads = 0, idleTicks = 0;
function inboxView(automatic, onConnected, key) {
  // Validators are scoped to this view and the latest 20 in-memory turns.
  // Never skip a fresh server response for a push, recovery or an action.
  const tag = automatic && !pushTarget && !onConnected && !failedReads ? viewTag : '';
  const texts = new Map();
  if (thread?.chat)
    for (const row of items.slice(0, 20))
      if (row.text_tag && typeof row.full_text === 'string') texts.set(row.text_tag, row);
  const auth = token;
  return { tag, texts, onReady: onConnected ? () => showPreview(auth, key) : null };
}
async function sync(onConnected, automatic = false) {
  if (!token || exchangeBusy || !$('issued').hidden) return;
  if (syncInFlight && !$('intro').hidden) return;
  const key = ++revision;
  syncInFlight = key;
  controlCloud('syncing');
  const catalogAtStart = catalog;
  try {
    if (!thread && !archived) sidebarRequest = null;
    const query = thread?.chat
      ? chatQuery(thread)
      : thread
        ? '?' + new URLSearchParams({ session: thread.session, device: thread.device })
        : archived
          ? '?archived=1'
          : '?catalog=1';
    const result = await api('inbox' + query, null, inboxView(automatic, onConnected, key));
    if (key !== revision) return;
    failedReads = 0;
    startWatch(result.cursor);
    taskClock = Number.isFinite(result.server_now)
      ? result.server_now - performance.now() / 1000
      : null;
    $('offline').hidden = true;
    controlCloud('ok');
    $('clock').textContent =
      new Date().toLocaleTimeString('zh-CN', {
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      }) + ' 更新';
    if (result.unchanged) {
      if (!$('directory').hidden && directoryDay !== localDay(new Date())) drawDirectory();
      // Older pagination is not part of the current page's validator.
      if (thread?.chat && items.some((i) => !i.history && i.created_at <= result.cutoff)) {
        items = items.filter((i) => i.history || i.created_at > result.cutoff);
        render();
      }
      tickTasks();
      refreshSidebar();
      return true;
    }
    inboxActions = result.inbox_actions === true;
    searchEnabled = result.supports_search === true;
    $('openFavorites').hidden = $('searchText').hidden = !searchEnabled;
    mediaActions = result.media_actions === true;
    fileActions = result.file_actions === true;
    historyConnect = result.history_connect === true;
    if (thread?.chat) {
      thread.fromCache = false;
      thread.desktopLive = result.desktop_live === true && !!result.conversation && activeChat(result.conversation);
      thread.bridges = groupBy(Array.isArray(result.bridges) ? result.bridges : [], deviceId);
      const resetHistory = thread.historyRevision !== result.history_revision;
      thread.historyRevision = result.history_revision;
      if (Object.hasOwn(result, 'conversation')) {
        thread.info = result.conversation;
        // The chat and catalog use the same task snapshot. Keep a confirmed
        // receipt available during the next catalog fetch, without replacing
        // another conversation or a sidebar refreshed since this read began.
        if (thread.info?.interrupt?.state === 'interrupted' && catalog && catalogAtStart === catalog) {
          const index = catalog.findIndex((row) => sameChat(row, thread.info));
          if (index >= 0 && catalog[index].interrupt?.state !== 'interrupted') {
            catalog[index] = { ...thread.info };
            sidebarTag = '';
          }
        }
      }
      thread.pending = result.pending_input || null;
      thread.progress = result.pending_progress || null;
      const previous = items.findIndex((i) => i.id === result.items.at(-1)?.id);
      // Keep older pages only if the freshly fetched page overlaps our cache.
      if (!resetHistory && result.has_more && previous >= 0 && previous < items.length - 1) {
        const older = items
          .slice(previous + 1)
          .filter((i) => i.history || i.created_at > (result.cutoff || 0));
        if (result.favorite_ids) {
          const favorites = new Set(result.favorite_ids);
          for (const item of older) item.favorite = favorites.has(item.id);
        }
        result.items.push(...older);
        if (!older.length) thread.hasMore = result.has_more;
      } else thread.hasMore = result.has_more;
    } else if (!thread && !archived) {
      sidebarRequest = null;
      applyCatalog(result);
      if (await restoreNewDrafts(token, key)) return;
      if (location.hash && !routeFromHash()) directory = false;
      if (!catalog) noticesOnly = false;
    }
    items = result.items;
    mobileEnabled = !!result.mobile || /^0\.([4-9]|\d{2,})\./.test(result.version || '');
    historyEnabled =
      /^0\.(?:[7-9]|\d{2,})\./.test(result.version || '') ||
      Array.isArray(result.history_projects) ||
      result.history_revision != null;
    $('storageSettings').hidden = !historyEnabled;
    autoExpand = !!result.mobile?.expanded;
    for (const id of ['account', 'mobile', 'archived', 'notifyTitle'])
      $(id).hidden = !mobileEnabled;
    vapid = result.vapid_key;
    supportsDevicePush = result.supports_device_push === true;
    pushInventory = result.supports_push_devices === true;
    if (result.cursor) checkLocalPush();
    $('versions').hidden = !result.supports_versions;
    document.querySelector('footer').textContent =
      'AgentNote' + (result.version ? ' · v' + result.version : '');
    $('offlineStartup').hidden = true;
    $('intro').hidden = true;
    $('inbox').hidden = !$('panel').hidden;
    // A slow notification lookup must not hold up the successful login.
    onConnected?.();
    if (onConnected) {
      const auth = token;
      await reserveWorkTab(auth);
      if (auth !== token || key !== revision) return;
      restoreWork();
      restoreTabs();
    }
    if (retryIds.size) {
      for (const item of items) reconcileDrafts(item);
      if (thread?.chat) reconcileDesktop(thread.info);
    }
    if (result.catalog) cacheDirectory();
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
    if (onConnected && routeFromHash() && await followChatRoute(routeFromHash())) return true;
    if (!thread && !archived && pushTarget && $('panel').hidden) {
      const id = pushTarget;
      let target = items.find((i) => i.id === id);
      // A delayed lock-screen tap can refer to a message outside the 200-item page.
      // Only resolve a real message UUID, once, under the current phone login.
      if (!target && catalog && /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(id)) {
        try {
          const detail = await api('inbox?id=' + encodeURIComponent(id));
          if (key !== revision || pushTarget !== id || !$('panel').hidden) return;
          if (detail.dismissed) show('这条通知已删除。');
          else if (detail.id === id) {
            target = detail;
            if (isNotice(detail)) items.unshift(detail);
          }
        } catch (err) {
          if (key !== revision || pushTarget !== id || !$('panel').hidden) return;
          if (err.status === 401) throw err;
          show(err.status === 404 ? '消息已清理或不可用。' : '暂时无法定位这条消息。');
        }
      }
      pushTarget = '';
      const permissionChat = target?.category === 'permission' && target.session &&
        catalog?.some((row) => sameChat(row, target));
      if (catalog && target && (!isNotice(target) || permissionChat)) {
        // A delayed tap may refer to an older turn. Resolve it inside the
        // authorized conversation, even when it is outside the newest page.
        const opening = openThread(target, true, false, true);
        const destination = thread;
        const href = conversationURL(target, id);
        if (href) history.replaceState(null, '', href);
        const fresh = await opening;
        if (fresh && thread === destination && items[0]?.id !== id && !$('inbox').hidden &&
            !document.querySelector('dialog[open]'))
          await locateText({ ...target, kind: 'message' }, '', true);
        return fresh;
      }
      noticesOnly = !!catalog;
    }
    render();
    // A desktop often starts another turn right after Stop. Check twice
    // before applying idle backoff so live inputs aren't missed in between.
    if (thread?.chat && needsUpdates(taskState(thread.info))) thread.settleTicks = 2;
    viewTag = result.view_tag || '';
    retainPage();
    tickTasks();
    refreshSidebar(!automatic);
    if (!base && $('panel').hidden && !loadingPrefs) loadPreferences(true);
    return true;
  } catch (err) {
    if (key !== revision) return;
    if (err.status === 401) {
      clearLogin();
      loginError(err.message);
    } else if (!$('intro').hidden) {
      token = '';
      const networkError =
        err.name === 'TimeoutError'
          ? '同步超时，请检查网络后重试。'
          : '连接失败，请检查网络和服务地址后重试。';
      loginError(err.status ? err.message : networkError);
    } else {
      failedReads++;
      controlCloud('error');
      $('offline').textContent =
        err.name === 'TimeoutError'
          ? '同步超时。请检查网络后刷新。'
          : '同步失败。请检查连接后刷新。';
      $('offline').hidden = false;
      tickTasks();
    }
  } finally {
    if (onConnected) hidePreview();
    if (syncInFlight === key) syncInFlight = 0;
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
function loginError(message) {
  $('loginError').textContent = message;
  $('loginError').hidden = false;
}
function connecting(busy) {
  if (busy) $('loginError').hidden = $('retrySaved').hidden = true;
  $('token').disabled = $('remember').disabled = $('loginSubmit').disabled = busy;
  $('loginSubmit').textContent = busy ? '正在连接…' : '连接';
}
async function login(restoring = false) {
  connecting(true);
  const auth = token;
  let connected = false;
  try {
    await sync(() => {
      connected = true;
      if (!restoring) saveLogin($('remember').checked);
      $('token').value = '';
      connecting(false);
    });
    if (!connected && restoring && !token && storedToken() === auth) {
      $('retrySaved').hidden = false;
      $('offlineStartup').hidden = savedLogin('localStorage') !== auth;
    }
  } finally {
    if (!connected) connecting(false);
  }
}
$('retrySaved').onclick = () => {
  const saved = storedToken();
  if (!saved) return loginError('未找到已保存的令牌，请重新输入。');
  token = saved;
  return login(true);
};
$('login').onsubmit = async (e) => {
  e.preventDefault();
  const input = $('token').value.trim();
  if (!input || $('loginSubmit').disabled) return;
  token = input;
  if (!/^an_(invite|pair)_/.test(input)) return login();
  exchangeBusy = true;
  connecting(true);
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
    loginError(err.status ? err.message : '无法确认兑换结果，请联系邀请人核对。');
  } finally {
    exchangeBusy = false;
    connecting(false);
  }
};
$('continueLogin').onclick = () => {
  $('issued').hidden = true;
  $('issuedKey').replaceChildren();
  $('login').hidden = false;
  login();
};
// Text and validated view metadata only. No DOM, blobs or media URLs survive
// leaving a chat. Never reuse an approval or live action from memory.
const hotPages = new Map();
function hotKey(scope) {
  return JSON.stringify([scope.device, scope.device === 'owner' ? scope.origin : '', scope.project, scope.session]);
}
function retainPage() {
  if (!thread?.chat || !thread.info || !items.length || thread.fromCache || failedReads) return;
  const key = hotKey(thread);
  hotPages.delete(key);
  // At most 5 recent scopes, 3M text characters in total. Drop deep pages
  // first, and always let the server validate the latest 20-turn snapshot.
  const rows = items.slice(0, 80);
  const size = rows.reduce((n, item) => n + (item.full_text || item.body || '').length, 0);
  if (size > 3000000 || rows.some(item => item.approval || item.category === 'permission' && !item.approval_handled)) return;
  hotPages.set(key, {at:Date.now(), rows, size, more:items.length > rows.length || thread.hasMore,
    version:thread.historyRevision, bridges:thread.bridges, erase:thread.info.erase_revision, count:thread.info.count});
  let total = [...hotPages.values()].reduce((n, page) => n + page.size, 0);
  while (hotPages.size > 5 || total > 3000000) {
    const first = hotPages.keys().next().value;
    total -= hotPages.get(first).size;
    hotPages.delete(first);
  }
}
function restorePage() {
  if (!thread?.chat || !thread.info) return false;
  const page = hotPages.get(hotKey(thread));
  if (!page || Date.now() - page.at > 300000 || thread.info.history_revision !== page.version ||
      thread.info.task === 'approval') return false;
  items = page.rows.slice();
  thread.historyRevision = page.version;
  thread.hasMore = page.more;
  thread.bridges = page.bridges;
  thread.fromCache = true;
  // Request fresh metadata even if the text validators still match.
  render();
  return true;
}

function changeScope() {
  viewTag = '';
  idleTicks = failedReads = 0;
  releaseMedia();
  composerSignature = '';
  $('composer').replaceChildren();
  $('threadPermission').replaceChildren();
  $('threadTask').replaceChildren();
  bridgeText($('threadBridge'), '');
  bridgeText($('bridgeDetails'), '');
  layout();
  for (const n of nodes.values()) unmount(n);
  nodes.clear();
  // Live progress belongs to the previous conversation and has no entry in nodes.
  $('cards').replaceChildren();
  items = [];
  $('empty').hidden = true;
  $('projectBar').hidden = true;
  $('clock').textContent = '同步中…';
  $('project').value = '';
  if (tasksOnly && !thread) renderTasks();
  if (thread?.chat && !restorePage()) {
    const placeholder = element('p', 'chat-loading', '正在加载对话…');
    placeholder.setAttribute('role', 'status');
    $('cards').append(placeholder);
  } else if (!thread && directory && catalog) drawDirectory();
  return sync(undefined, true);
}
function forgetFocus() {
  pushTarget = focused = '';
  history.replaceState(null, '', '/');
}
function switchFolder(next, waiting = false, notices = false, tasks = false) {
  tasksOnly = tasks;
  directory = false;
  noticesOnly = notices;
  rememberReading();
  rememberEditor();
  closeOtherPane();
  const reload = !!thread || archived !== next;
  thread = null;
  pendingOnly = waiting;
  archived = next;
  if (reload) return changeScope();
  if (!items.length) sync();
  render();
}
function openThread(item, fromDirectory = false, restorePosition = fromDirectory, historyRoute = false) {
  rememberReading();
  const info = catalog?.find(
    (r) =>
      deviceId(r) === deviceId(item) && r.session === item.session && r.project === item.project,
  );
  enterChat(info || item, historyRoute);
  thread = {
    session: item.session,
    device: item.device,
    project: item.project || '',
    archived,
    waiting: pendingOnly && !fromDirectory,
    tasks: tasksOnly && !fromDirectory,
    notices: noticesOnly,
    source: item.id,
    origin: item.source,
    info,
    fromDirectory,
    restorePosition,
    scrollY: splitView() && fromDirectory ? 0 : window.scrollY,
    filter: $('project').value,
    chat: catalog !== null,
  };
  $('threadTitle').setAttribute('aria-expanded', 'false');
  $('threadNumber').textContent = '会话 ' + item.session.slice(-6);
  $('threadPath').setAttribute('aria-expanded', 'false');
  $('threadName').textContent = info ? topic(info) : item.project || '会话历史';
  $('threadInfo').textContent = [deviceTitle(info || item), item.project]
    .filter(Boolean)
    .join(' / ');
  tasksOnly = archived = pendingOnly = noticesOnly = false;
  window.scrollTo(0, 0);
  return changeScope();
}
$('switchBack').onclick = () => {
  const row = previousTab();
  if (row) openThread(row, true);
};
$('threadName').onclick = () => catalog ? switcher() : $('threadPath').click();
$('threadPath').onclick = () => {
  const expanded = String($('threadPath').getAttribute('aria-expanded') !== 'true');
  $('threadTitle').setAttribute('aria-expanded', expanded);
  $('threadPath').setAttribute('aria-expanded', expanded);
};
$('exitThread').onclick = async () => {
  if (!thread) return;
  rememberReading();
  const old = thread;
  rememberEditor();
  closeOtherPane();
  forgetFocus();
  thread = null;
  archived = old.archived;
  tasksOnly = old.tasks;
  pendingOnly = old.waiting;
  noticesOnly = old.notices;
  directory = old.fromDirectory;
  if (!directory && !tasksOnly && !pendingOnly) history.replaceState(null, '', '/#' + encodeURIComponent(old.source));
  const fresh = await changeScope();
  if (thread || !token) return;
  if (directory) window.scrollTo(0, splitView() ? 0 : old.scrollY);
  else if (tasksOnly) window.scrollTo(0, old.scrollY);
  else if (old.filter) {
    $('project').value = old.filter;
    render();
  }
  return fresh;
};
function openFolder(next, waiting = false, notices = false) {
  forgetFocus();
  switchFolder(next, waiting, notices);
}
$('notices').onclick = () => openFolder(false, false, true);
$('all').onclick = () => openFolder(false);
$('pending').onclick = () => openFolder(false, true);
$('archived').onclick = () => openFolder(true);
$('project').onchange = () => {
  forgetFocus();
  render();
};
$('dirRefresh').onclick = () => {
  if (splitView() && (thread || archived)) return refreshSidebar(true);
  return $('refresh').onclick();
};
$('chatRefresh').onclick = $('refresh').onclick = async () => {
  if (await sync()) {
    const action = thread?.chat && $('composer').querySelector('.recover-turn');
    show(action ? '已刷新云端记录。如需核对原回合，请点「' + action.textContent + '」。' : '已更新');
  }
};
window.addEventListener('hashchange', () => {
  focused = '';
  if (!token) return;
  if (!$('panel').hidden && !dirty() && !saving && !mobileDirty() && !accountBusy && !mobileBusy)
    closeSettings();
  const route = routeFromHash();
  if (route && catalog) return followChatRoute(route);
  if (!location.hash && thread?.chat) return $('exitThread').click();
  pushTarget = location.hash.slice(1);
  if (thread || archived) switchFolder(false);
  else sync();
});
// One read-only change stream per saved credential. Other visible pages queue
// on the same Web Lock and take over if the current reader closes or hides.
// Only opaque invalidations cross tabs. Actual data always requires auth.
let liveWatch = null, watchWake = 0, latestCursor = '', lastEventCheck = 0;
const validCursor = (value) => typeof value === 'string' && /^[0-9a-f]{32}$/.test(value);
function pauseWatch() {
  clearTimeout(watchWake);
  const old = liveWatch;
  liveWatch = null;
  old?.controller.abort();
  old?.channel?.close();
}
function endWatch() {
  latestCursor = '';
  pauseWatch();
  hotPages.clear();
  watchWake = lastEventCheck = 0;
}
function refreshFromEvent(state, cursor) {
  if (state !== liveWatch || document.hidden || !validCursor(cursor)) return;
  latestCursor = state.cursor = cursor;
  clearTimeout(watchWake);
  const refresh = async () => {
    if (state !== liveWatch || document.hidden || !token) return;
    if (syncInFlight) {
      watchWake = setTimeout(refresh, 100);
      return;
    }
    lastEventCheck = Date.now();
    lastCatalog = 0;
    await sync(undefined, true);
    if (state === liveWatch) window.refreshOtherPane?.();
  };
  // Group read receipts and uploads that committed in one short burst.
  watchWake = setTimeout(refresh, Math.max(60, 650 - (Date.now() - lastEventCheck)));
}
async function followChanges(state) {
  const {signal} = state.controller;
  let failures = 0;
  while (state === liveWatch && !signal.aborted && !document.hidden) {
    const old = state.cursor;
    const abort = new AbortController();
    const cancel = () => abort.abort();
    signal.addEventListener('abort', cancel, { once: true });
    const timeout = setTimeout(cancel, 32000);
    try {
      const response = await fetch('/api/inbox?watch=' + old, {
        headers: { Authorization: 'Bearer ' + token },
        cache: 'no-store', redirect: 'error', signal: abort.signal,
      });
      if (signal.aborted || state !== liveWatch) return;
      if (response.status === 401) return clearLogin();
      if (!response.ok) throw new Error('event channel unavailable');
      const data = await response.json();
      if (!validCursor(data.cursor) || typeof data.changed !== 'boolean')
        throw new Error('incompatible event channel');
      if (signal.aborted || state !== liveWatch) return;
      failures = 0;
      state.fallback = false;
      if (old !== data.cursor) {
        state.channel?.postMessage(data.cursor);
        refreshFromEvent(state, data.cursor);
        await new Promise(resolve => setTimeout(resolve, 360));
      }
    } catch {
      if (signal.aborted || state !== liveWatch) return;
      state.fallback = true;
      state.channel?.postMessage('fallback');
      await new Promise(resolve => {
        const done = () => {
          clearTimeout(delay);
          signal.removeEventListener('abort', done);
          resolve();
        };
        const delay = setTimeout(done, Math.min(60000, 1500 * 2 ** Math.min(6, failures++)) + Math.random() * 500);
        signal.addEventListener('abort', done, { once: true });
      });
    } finally {
      clearTimeout(timeout);
      signal.removeEventListener('abort', cancel);
    }
  }
}
async function startWatch(cursor) {
  if (!validCursor(cursor) || !token || liveWatch) return;
  latestCursor = cursor;
  if (document.hidden) return;
  const state = liveWatch = {controller:new AbortController(), cursor, fallback:false};
  try {
    if (navigator.locks && window.BroadcastChannel && crypto.subtle) {
      const name = 'agentnote.events.' + await fingerprint(utf8.encode(token));
      if (state !== liveWatch) return;
      state.channel = new BroadcastChannel(name);
      state.channel.onmessage = ({ data }) => {
        if (data === 'fallback') state.fallback = true;
        if (!validCursor(data)) return;
        state.fallback = false;
        if (data !== state.cursor) refreshFromEvent(state, data);
      };
      await navigator.locks.request(name, {signal: state.controller.signal}, () => followChanges(state));
      return;
    }
  } catch {
    if (state !== liveWatch) return;
  }
  if (state === liveWatch) await followChanges(state);
}
window.addEventListener('pagehide', pauseWatch);

// Reconnect only by reading. No pending write or approval is replayed.
let ticks = 0;
function reconnect() {
  if (document.hidden || !token || !$('issued').hidden) return;
  ticks = idleTicks = 0;
  checkLocalPush();
  sync();
}
document.addEventListener('visibilitychange', () => {
  if (document.hidden) { rememberReading(); pauseWatch(); }
  else reconnect();
});
window.addEventListener('online', reconnect);
window.addEventListener('pageshow', (event) => { if (event.persisted) reconnect(); });
// Keep a 3 s cadence while the selected view contains a live turn or approval.
// Quiet views back off to 15, 30 and 60 s. Server push remains immediate.
const needsUpdates = (status) => status === 'approval' || liveStates.has(status);
setInterval(() => {
  if (document.hidden || $('inbox').hidden || syncInFlight) return;
  const active = (thread?.chat ? needsUpdates(taskState(thread.info)) :
      !archived && catalog?.some((row) => needsUpdates(taskState(row)))) ||
    items.some((item) => needsUpdates(item.followup?.task || item.followup?.status) ||
      item.approval?.state === 'waiting');
  const settling = !active && thread?.settleTicks > 0;
  if (settling) thread.settleTicks--;
  if (active || settling) idleTicks = 0;
  // Keep a bounded safety refresh for time-based expiry and older gateways.
  if (liveWatch && !liveWatch.fallback && !failedReads && !(active || settling)) {
    if (++ticks < 20) return;
    ticks = 0;
    sync(undefined, true);
    return;
  }
  const interval = failedReads ? Math.min(20, 2 ** Math.min(5, failedReads - 1)) :
    liveWatch && !liveWatch.fallback ? 5 : active || settling ? 1 : idleTicks === 0 ? 5 : idleTicks === 1 ? 10 : 20;
  if (++ticks >= interval) {
    ticks = 0;
    if (!active && !settling && !failedReads) idleTicks++;
    sync(undefined, true);
  }
}, 3000);

let workerStatus = 'unsupported';
let checkedPush = 0;
const localReceipts = new Set();
async function pushReceipt({id, state}) {
  if (!token || !id || !['clicked','received'].includes(state)) return;
  const auth = token;
  const key = id + ':' + state;
  if (localReceipts.has(key)) return;
  localReceipts.add(key);
  if (localReceipts.size > 80) localReceipts.delete(localReceipts.values().next().value);
  try {
    const active = await subscription();
    if (auth !== token || !active) return;
    await api('preferences', {action:'push_receipt',id,endpoint:active.endpoint,state});
  } catch {} // No confirmed receipt means unknown. Never retry a user action.
}
async function checkLocalPush() {
  if (!token || !pushInventory || !vapid || !sw?.pushManager ||
      document.hidden || !window.Notification || Date.now() - checkedPush < 300000) return;
  const auth = token;
  checkedPush = Date.now();
  try {
    const active = await subscription();
    if (!active || auth !== token) return;
    const data = await api('preferences', {
      action:'push_devices',platform:pushPlatform(),...subscriptionData(active),
    });
    if (token === auth && (!data.registered || Notification.permission !== 'granted' ||
        (active.expirationTime && Number(active.expirationTime) <= Date.now())))
      show('这台设备的推送需要修复，请打开设置 → 当前设备。');
  } catch {} // Leave the manual repair flow available.
}
function deliveryRows(row) {
  const entries = element('details','delivery-log','');
  entries.append(element('summary','','最近投递记录'));
  const states = {pending:'等待投递',retry:'等待重试',accepted:'推送服务已接收',failed:'提交失败',
    auth:'认证失败',limited:'服务限流',expired:'已过期',suppressed:'按当前设置跳过'};
  for (const record of row.recent) {
    const line = [stamp(record.queued_at),states[record.status] || '未知',
      '尝试 ' + record.attempts + ' 次',record.retry_at && '下次 ' + stamp(record.retry_at),
      record.clicked_at ? '已点击' : record.received_at ? '浏览器已处理' : '浏览器回执未知'];
    entries.append(element('p','note',line.filter(Boolean).join(' · ')));
  }
  return entries;
}

async function preparePush() {
  // Some privacy settings throw even when reading navigator.serviceWorker.
  const worker = navigator.serviceWorker;
  worker.addEventListener('message', (e) => {
    if (e.data?.type === 'push_receipt') return pushReceipt(e.data);
    if (e.data?.type === 'agentnote-route') {
      const channel = e.ports?.[0];
      if (channel) notificationRank(e.data.id).then(rank => channel.postMessage({ rank }));
      return;
    }
    if (!e.data?.reload || !token) return;
    // A notification tap must never overwrite unsaved settings or a reply.
    if (!$('panel').hidden) {
      if (!canLeave()) return;
      closeSettings();
    }
    focused = '';
    if (typeof e.data.id === 'string')
      history.pushState(null, '', '/' + (e.data.id ? '#' + encodeURIComponent(e.data.id) : ''));
    pushTarget = location.hash.slice(1);
    directory = false;
    if (thread || archived) switchFolder(false);
    else sync();
  });
  await worker.register('/sw.js', {updateViaCache:'none'});
  sw = await worker.ready;
  workerStatus = 'ready';
  checkLocalPush();
}
if (window.isSecureContext && 'serviceWorker' in navigator) {
  workerStatus = 'loading';
  preparePush()
    .catch(() => {
      workerStatus = 'failed';
    })
    .finally(() => {
      if (!$('panel').hidden) pushState().catch(() => show('暂时无法获取本机订阅状态。'));
    });
}
async function subscription() {
  return sw?.pushManager?.getSubscription();
}
let supportsDevicePush = false, pushSeq = 0, focusEndpoint = '';
let pushInventory = false, lastLocalPush = null;
function resetPushFocus() {
  pushSeq++;
  focusEndpoint = '';
  lastLocalPush = null;
  $('repairPush').hidden = $('deviceFocusRow').hidden = $('pushInventory').hidden = true;
  $('deviceFocus').setAttribute('aria-checked', 'false');
  $('pushList').replaceChildren();
}
function pushPlatform() {
  const ua = navigator.userAgent;
  if (/iPhone|iPod/.test(ua)) return 'iPhone';
  if (/iPad/.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1)) return 'iPad';
  if (/Android/.test(ua)) return 'Android';
  if (/Windows/.test(ua)) return 'Windows';
  if (/Macintosh/.test(ua)) return 'macOS';
  return /Linux/.test(ua) ? 'Linux' : '浏览器';
}
function subscriptionData(sub) {
  const { endpoint, keys } = sub.toJSON();
  return { endpoint, keys: { auth: keys.auth, p256dh: keys.p256dh } };
}
function showPushDevices(data) {
  const list = $('pushList');
  for (const row of data.devices) {
    const status = {
      accepted: '推送服务已接收', auth: '推送服务拒绝认证', limited: '推送服务限流',
      failed: '提交失败', unknown: '暂无投递记录',
    }[row.status] || '未知';
    const label = (row.current ? '本机 · ' : '') + row.platform + ' · ' + row.provider;
    const detail = [row.name, row.focus ? '只提醒待处理' : '按分类提醒',
      row.last_at && stamp(row.last_at), status].filter(Boolean).join(' · ');
    list.append(deviceRow(label, detail));
    if (row.recent?.length) list.append(deliveryRows(row));
    if (row.current) lastLocalPush = row;
  }
  $('pushInventory').hidden = !list.children.length;
}
async function pushState() {
  let info = '此服务未启用 Web Push。打开通知中心可自动刷新。';
  resetPushFocus();
  const auth = token, seq = pushSeq;
  const current = () => token && token === auth && seq === pushSeq;
  $('enable').hidden = $('disable').hidden = $('testPush').hidden = true;
  if (vapid && sw?.pushManager && 'Notification' in window) {
    $('pushInfo').textContent = '正在核对本机订阅…';
    const active = await subscription();
    if (!current()) return;
    const allowed = Notification.permission === 'granted';
    const denied = Notification.permission === 'denied';
    $('enable').hidden = !!active || denied;
    $('disable').hidden = !active;
    $('testPush').hidden = !active || !allowed;
    info = active ? '本机已订阅。测试推送会忽略静音设置。' : '开启推送后，即使通知中心未打开也可收到提醒。';
    let focus;
    try {
      if (pushInventory) {
        const data = await api('preferences', {
          action: 'push_devices', platform: pushPlatform(), ...(active ? subscriptionData(active) : {}),
        });
        if (!current()) return;
        showPushDevices(data);
        const expired = active?.expirationTime && Number(active.expirationTime) <= Date.now();
        if (active && (!data.registered || expired || !allowed)) {
          info = !allowed ? '本机通知权限已变化，请重新授权。' :
            expired ? '本机订阅已过期。' : '本机与云端的订阅不一致，暂时无法接收推送。';
          $('repairPush').hidden = denied;
          $('testPush').hidden = true;
        } else if (active) {
          focus = lastLocalPush?.focus;
          if (lastLocalPush?.status === 'failed') info += ' 最近一次提交失败，请测试推送。';
          if (lastLocalPush?.status === 'auth') info += ' 推送服务认证失败，请核对云端配置。';
        }
      } else if (active && supportsDevicePush) {
        ({ focus } = await api('preferences', { action: 'device_push', endpoint: active.endpoint }));
      }
      if (!current()) return;
      if (active && allowed && typeof focus === 'boolean') {
        focusEndpoint = active.endpoint;
        $('deviceFocus').setAttribute('aria-checked', String(focus));
        $('deviceFocusRow').hidden = false;
      }
    } catch (error) {
      if (!current()) return;
      if (active && (pushInventory || error.status === 404)) {
        info = '浏览器保留着订阅，暂时无法核对云端记录。请重新检查。';
        if (error.status === 404) {
          info = '云端找不到本机订阅，请修复。';
          $('repairPush').hidden = denied;
          $('testPush').hidden = true;
        }
      }
    }
    if (denied) info = '浏览器已阻止通知。请在网站权限和系统设置中允许通知，再打开此页面。';
  } else if (vapid && workerStatus === 'loading') info = '正在准备系统推送…';
  else if (vapid && workerStatus === 'failed')
    info = '推送服务不可用。请检查浏览器权限、HTTPS 证书和 /sw.js，再重新打开应用。';
  else if (vapid)
    info = '请使用支持推送的 HTTPS 浏览器。iPhone 和 iPad 需通过 Safari 添加到主屏幕后，从图标打开。';
  if (current()) $('pushInfo').textContent = info;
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
async function enablePush(repair) {
  const auth = token;
  const previousFocus = lastLocalPush?.focus;
  if ((await Notification.requestPermission()) !== 'granted') {
    show('未获通知权限，仍可打开通知中心查看消息。');
    return;
  }
  if (!auth || token !== auth) return;
  if (repair) {
    try {
      await unsubscribe();
    } catch (error) {
      // A subscription from an earlier login may belong to another device.
      if (error.status !== 404) throw error;
    }
    if (token !== auth) return;
  }
  const key = vapid.replace(/-/g, '+').replace(/_/g, '/');
  const bytes = Uint8Array.from(atob(key), (ch) => ch.charCodeAt(0));
  const sub = await sw.pushManager.subscribe({
    userVisibleOnly: true,
    applicationServerKey: bytes,
  });
  try {
    // Send only the fields understood by older servers, even on WebKit.
    if (!token || auth !== token) throw new Error('登录已变化');
    const data = subscriptionData(sub);
    if (pushInventory) data.platform = pushPlatform();
    await api('subscribe', data);
  } catch (err) {
    try {
      await sub.unsubscribe();
    } catch {
      // Keep the original registration error if browser cleanup also fails.
    }
    throw err;
  }
  if (auth !== token) return;
  if (repair && previousFocus) {
    await api('preferences', { action: 'device_push', endpoint: sub.endpoint, focus: true });
  }
  show(repair ? '本机订阅已修复，请发送测试通知。' : '推送已开启，请发送测试通知。');
}
action('enable', () => enablePush(false));
action('repairPush', () => enablePush(true));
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
action('deviceFocus', async () => {
  const seq = pushSeq, auth = token;
  const focus = $('deviceFocus').getAttribute('aria-checked') !== 'true';
  const sub = await subscription();
  if (!token || token !== auth || seq !== pushSeq) return;
  if (!supportsDevicePush || !sub || sub.endpoint !== focusEndpoint) {
    show('本机订阅已变化，请重新确认。');
    return;
  }
  const result = await api('preferences', { action: 'device_push', endpoint: sub.endpoint, focus });
  if (token !== auth || seq !== pushSeq) return;
  if (result.focus !== focus) throw new Error('无法确认本机推送设置。');
  show(focus ? '本机只提醒待处理事项。' : '本机已恢复按消息分类推送。');
});

// Phone-only preferences. Server time anchors pauses even if this phone travels.
const icons = {
  compose: 'M12 4H6a3 3 0 0 0-3 3v11a3 3 0 0 0 3 3h11a3 3 0 0 0 3-3v-6M9 15l1-4 9-9 3 3-9 9z',
  gear: 'M10 2h4l.7 2.4 2.1 1.2 2.4-.6 2 3.5-1.7 1.8v3.4l1.7 1.8-2 3.5-2.4-.6-2.1 1.2L14 22h-4l-.7-2.4-2.1-1.2-2.4.6-2-3.5 1.7-1.8v-3.4L2.8 8.5l2-3.5 2.4.6 2.1-1.2ZM15.5 12a3.5 3.5 0 1 1-7 0 3.5 3.5 0 0 1 7 0',
  table: 'M4 4h16v16H4z M4 9h16M4 14h16M10 9v11',
  grid: 'M4 4h6v6H4z M14 4h6v6h-6z M4 14h6v6H4z M14 14h6v6h-6z',
  transfer: 'M7 3v15M3 14l4 4 4-4M17 21V6m-4 4 4-4 4 4',
  upload: 'M12 15V3M7 8l5-5 5 5M4 15v5h16v-5',
  star: 'm12 3 2.9 5.8 6.4.9-4.65 4.55 1.1 6.4L12 17.6l-5.75 3.05 1.1-6.4L2.7 9.7l6.4-.9z',
  clip: 'M21 11 12 20a6 6 0 0 1-8-8L14 2a4 4 0 0 1 5.7 5.7L9.3 18.1a2.1 2.1 0 0 1-3-3l9-9',
  bookmark: 'M6 3h12v18l-6-4-6 4z',
  split: 'M5 4h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z M12 4v16',
  sidebar: 'M5 4h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z M9 4v16',
  expand: 'M8 4H4v4M16 4h4v4M20 16v4h-4M8 20H4v-4',
  code: 'M7 7l-5 5 5 5M17 7l5 5-5 5M14 4l-4 16',
  flow: 'M8 3h8v5H8zM3 16h7v5H3zM14 16h7v5h-7zM12 8v4M6.5 16v-4h11v4',
  image: 'M5 4h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z M3 17l5-5 4 4 5-6 4 5M10 9a1.5 1.5 0 1 1-3 0 1.5 1.5 0 1 1 3 0',
  share: 'M12 15V2m-4 4 4-4 4 4M8 10H5a1 1 0 0 0-1 1v9a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-9a1 1 0 0 0-1-1h-3',
  save: 'M12 3v12m-4-4 4 4 4-4M4 15v4a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-4',
  minus: 'M4 12h16',
  plus: 'M4 12h16M12 4v16',
  sendArrow: 'M12 20V4M5 11l7-7 7 7',
  stopSquare: 'M6 6h12v12H6z',
  fit: 'M9 3v6H3m12-6v6h6m0 6h-6v6M3 15h6v6',
  shell: 'm4 6 6 6-6 6m9 0h7',
  list: 'M8 5h12M8 12h12M8 19h12M3 5h1M3 12h1M3 19h1',
  file: 'M5 3h10l4 4v14H5zM14 3v5h5M8 12h8M8 16h8',

  cloud: 'M7 18H6a5 5 0 0 1-.2-10 7 7 0 0 1 13 1A4.5 4.5 0 0 1 18 18h-1M12 12v10m-3-3 3 3 3-3',
  storage: 'M4 7a8 3 0 1 1 16 0 8 3 0 1 1-16 0M4 7v10a8 3 0 1 0 16 0V7M4 12a8 3 0 1 0 16 0',
  trash: 'M3 6h18M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7m4-7v7',
  select: 'M12 4H5a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h13a2 2 0 0 0 2-2v-7M8 11l4 4 9-11',
  calendar: 'M4 5h16v16H4zM4 10h16M8 3v4m8-4v4',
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
// File browser start
// Encrypted project browser. A single active pane owns the plaintext; tabs
// keep only entry metadata and a reading position. Never put paths in URLs.
const fileDesk = (() => {
  const desk = $('appFiles');
  const make = (tag, css, ...children) => {
    const el = element(tag, css, '');
    el.append(...children.filter(v => v != null));
    return el;
  };
  const box = (css, ...children) => make('div', 'fd-' + css, ...children);
  const bar = (...kids) => box('bar', ...kids);
  const small = text => element('small', '', text);
  const label = text => element('strong', '', text);
  const current = (el, on) => {
    el.setAttribute('aria-pressed', String(!!on));
    return el;
  };
  const act = (text, glyph, run, css = 'plain') => {
    const el = button('', 'fd-act ' + css, run);
    if (glyph) el.append(icon(glyph));
    if (text) el.append(element('span', '', text));
    return el;
  };
  const tool = (name, glyph, fn) => {
    const b = act('', glyph, fn, 'plain fd-tool');
    b.title = name;
    b.setAttribute('aria-label', name);
    return b;
  };
  const metadata = (name, text) => box('meta', small(name), label(text));
  const types = {dir:'目录',image:'图片',pdf:'PDF',table:'数据表',text:'文档和代码',log:'日志',other:'其他'};
  const glyph = f => ({dir:'project',image:'image',table:'table',log:'shell',text:'file',pdf:'file'})[f.kind] || 'file';
  const badge = f => box('badge ' + (Object.hasOwn(types, f.kind) ? f.kind : 'other'), icon(glyph(f)));
  const reference = f => ({id:f.id, version:f.version});
  const time = t => t ? new Date(t*1000).toLocaleString('zh-CN', {
    month:'numeric', day:'numeric', hour:'2-digit', minute:'2-digit',
  }) : '';
  const header = (title, detail = '') => box('title', label(title), detail ? small(detail) : null);
  const safeMessage = e => e?.message || '未能连接到原电脑，请稍后重试。';
  const kinds = new Set(['image/png','image/jpeg','image/webp']);
  const sessions = new Map();
  let active, gate, running = 0, thumbQueue = [], thumbEpoch = 0;
  const observers = new Map(), thumbnailReads = new Set();

  // Lazy observers never hold detached cards indefinitely. Limit decryption
  // concurrency before submitting requests, even when a whole grid is visible.
  function drain() {
    while (running < 2 && thumbQueue.length) {
      const {img,row,item,auth,epoch,done} = thumbQueue.shift();
      if (!img.isConnected || token !== auth || epoch !== thumbEpoch) { done(false); continue; }
      const controller = new AbortController();
      thumbnailReads.add(controller);
      running++;
      fileRPC(row, {op:'thumb', ...reference(item)}, {signal:controller.signal}).then(result => {
        if (token !== auth || !img.isConnected || epoch !== thumbEpoch ||
            !kinds.has(result.mime) || !result.data || controller.signal.aborted) return done(false);
        img.src = 'data:' + result.mime + ';base64,' + result.data;
        img.hidden = false;
        img.classList.add('fd-thumb');
        done(true);
      }).catch(() => done(false)).finally(() => {
        thumbnailReads.delete(controller);
        running--;
        drain();
      });
    }
  }
  const observer = new IntersectionObserver(entries => {
    for (const e of entries) {
      if (!e.isIntersecting) continue;
      const req = observers.get(e.target);
      observer.unobserve(e.target);
      observers.delete(e.target);
      if (req) thumbQueue.push(req);
    }
    drain();
  }, {rootMargin:'100px'});
  function cleanObservers() {
    for (const [node, req] of observers) {
      if (node.isConnected) continue;
      observer.unobserve(node);
      observers.delete(node);
      req.done(false);
    }
  }
  function thumb(row, item, img) {
    if (!row?.project || item.kind !== 'image' || !token) return Promise.resolve(false);
    return new Promise(done => {
      const target = img.hidden ? img.parentElement : img;
      if (!target) return done(false);
      if (observers.has(target)) observers.get(target).done(false);
      observers.set(target, {row,item,img,auth:token,epoch:thumbEpoch,done});
      observer.observe(target);
      setTimeout(cleanObservers, 1000);
    });
  }
  function clearThumbnails() {
    thumbEpoch++;
    thumbnailReads.forEach(c => c.abort());
    observer.disconnect();
    observers.forEach(o => o.done(false));
    observers.clear();
    thumbQueue.forEach(o => o.done(false));
    thumbQueue = [];
    document.querySelectorAll('img.fd-thumb').forEach(img => {
      img.removeAttribute('src');
      img.hidden = true;
    });
  }

  function currentDesk(s) { return s === active && token === s.auth && desk.open; }
  function stopPage(s) {
    if (s.screen === 'list' && s.scroller) s.memo.scroll = s.scroller.scrollTop;
    if (s.file && s.scroller) s.offsets.set(s.file.id, [s.scroller.scrollTop, s.scroller.scrollLeft]);
    s.request?.abort();
    clearTimeout(s.logTimer);
    clearTimeout(s.searchTimer);
    s.scroller = null;
    s.dispose?.();
    s.dispose = null;
    s.file = null;
    if (s.transfer?.pending) {
      s.transfer.pending = false;
      s.transfer.status = '已取消，请核对电脑端状态';
    }
    s.transfer = null;
    s.page++;
    cleanObservers();
  }
  function sideLayout() {
    const s = active;
    const together = !!s && !s.parent && !!thread?.chat && !!thread.info &&
      sameProject(s.row,thread.info) && !s.options.select && s.side && splitView();
    const panel = !!s && !together;
    const before = document.body.classList.contains('fd-beside');
    const stayAtEnd = thread?.chat && $('jumpLatest').hidden;
    const anchor = !stayAtEnd && before !== together && [...$('cards').children]
      .find(el => el.getBoundingClientRect().bottom > $('threadBar').offsetHeight);
    const anchorY = anchor?.getBoundingClientRect?.().top;
    document.body.classList.toggle('fd-beside', together);
    $('threadFiles').setAttribute('aria-expanded', String(!!s));
    document.body.classList.toggle('fd-alone', panel);
    $('inbox').inert = panel;
    if (before !== together) {
      if (stayAtEnd) jumpToEnd();
      else if (anchor) window.scrollBy(0, anchor.getBoundingClientRect().top - anchorY);
    }
  }
  function close() {
    const s = active;
    if (!s) return;
    stopPage(s);
    s.lifetime.abort();
    gate?.close();
    gate?.remove();
    gate = null;
    active = null;
    if (desk.open) desk.close();
    desk.replaceChildren();
    sideLayout();
    cleanObservers();
    if (s.returnTo?.isConnected) s.returnTo.focus({preventScroll:true});
  }
  function reset() {
    close();
    clearThumbnails();
    sessions.clear();
  }
  function frame(s, screen, title, sub, back, ...actions) {
    stopPage(s);
    s.screen = screen;
    s.request = new AbortController();
    const page = s.page;
    const signal = s.request.signal;
    const valid = () => currentDesk(s) && page === s.page && !signal.aborted;
    const body = box('body');
    const foot = box('foot');
    const status = box('status');
    status.setAttribute('role','status');
    const progress = (done,total) => {
      if (!valid() || !total) return;
      status.textContent = '加密传输中　' + Math.min(100,Math.round(done*100/total)) + '%';
      const meter = element('progress','','');
      meter.max = total;
      meter.value = done;
      status.append(meter);
    };
    async function rpc(payload, reporting=false) {
      if (!valid()) throw new DOMException('请求已取消','AbortError');
      const result = await fileRPC(s.row,payload,{signal,onProgress:reporting ? progress : undefined});
      if (!valid()) throw new DOMException('请求已取消','AbortError');
      return result;
    }
    const fail = (e, retry) => {
      if (!valid()) return;
      if (e.status === 403 && screen !== 'pair') {
        sessions.delete(s.namespace);
        clearThumbnails();
        s.memo = fresh();
        s.rail.replaceChildren();
        s.options = {};
        pairing(s, safeMessage(e), true);
        return;
      }
      status.classList.add('fd-warn');
      status.replaceChildren(small(safeMessage(e)));
      if (retry) status.append(act('重试','refresh',retry));
    };
    const head = box('head', tool(back ? '返回' : '关闭文件', 'prev', back || close),
      header(title, sub), ...actions);
    if (thread?.info && sameProject(s.row,thread.info) && !s.options.select && !s.parent && screen !== 'pair') {
      const toggle = () => {
        side.replaceChildren(icon(s.side ? 'expand' : 'sidebar'));
        side.title = s.side ? '全屏查看文件' : '与对话并排';
        side.setAttribute('aria-label',side.title);
      };
      const side = tool('与对话并排','sidebar',() => {
        s.side = !s.side;
        toggle();
        sideLayout();
      });
      side.classList.add('fd-toggle-side');
      toggle();
      head.append(side);
    }
    if (back) head.append(tool('关闭文件', 'close',close));
    s.head = head;
    s.tabs = box('tabs');
    s.back = back || close;
    s.scroller = body;
    s.center.replaceChildren(s.tabs, head, status, body, foot);
    if (s.screen !== 'list') requestAnimationFrame(()=> {
      if (valid() && (!document.activeElement || document.activeElement===document.body ||
          document.activeElement===desk)) head.querySelector('button')?.focus({preventScroll:true});
    });
    renderTabs(s);
    return {valid,body,foot,status,signal,rpc,fail,head};
  }

  function fresh() {
    return {id:'',scroll:0,sort:'name',desc:false,mode:'list',q:'',kind:'',dates:'',subtree:false,
      branch:new Map(),tabs:[],entries:[],transfers:[],favorites:new Map()};
  }
  function pairing(s, message = '', already = false) {
    s.namespace = '';
    s.rail.hidden = true;
    const view = frame(s,'pair','文件权限',projectPath(s.row),null);
    const {body,status,valid,signal} = view;
    body.classList.add('fd-center');
    const card = box('card');
    const detail = '文件内容在原电脑和本机之间端到端加密。对话正文、文件引用的文字仍按原设置同步。';
    card.append(bar(badge({kind:'dir'}),header(s.row.project,deviceTitle(s.row)),
      box('pill',icon('lock'),already ? '待核对' : '未配对')),
      label('在原电脑取得配对码'), small('已有授权时运行以下命令。配对码一次有效，10 分钟内完成。'),
      element('code','','~/.local/bin/agentnote-client mobile files pair'),
      small('首次授权时，请在项目目录运行以下命令。把 results 换成允许查看的子目录。更改授权会撤销旧配对。'),
      element('code','','~/.local/bin/agentnote-client mobile files readonly --allow results'),
      small('还需要上传时，请指定单独的接收目录。'),
      element('code','','~/.local/bin/agentnote-client mobile files upload --allow results --inbox uploads'));
    const field = element('input','','');
    field.type = 'password';
    field.autocomplete = 'off';
    field.spellcheck = false;
    field.placeholder = '粘贴文件配对码';
    field.setAttribute('aria-label', '文件配对码');
    field.maxLength = 4096;
    const connect = act('配对并打开文件','lock',async () => {
      let code = field.value.trim();
      field.value = '';
      if (!code.startsWith('anf_')) { status.textContent='请粘贴原电脑生成的文件配对码。'; return; }
      connect.disabled = true;
      status.textContent = '正在与原电脑核验…';
      try {
        const pairing = pairFiles(s.row,code,{signal});
        code = '';
        const grant = await pairing;
        if (!valid()) return;
        const namespace = await fileNamespace(s.row);
        if (!valid()) return;
        if (!namespace) throw new Error('未能保存配对，请检查当前浏览器的存储权限。');
        authorized(s,namespace,grant);
        if (grant.temporaryPair) show('未能保存配对，关闭页面后需重新配对。');
        if (typeof refreshTurnFiles==='function') refreshTurnFiles();
      } catch (e) {
        if (valid()) { status.textContent = safeMessage(e); connect.disabled = false; }
      }
    },'solid');
    field.onkeydown = e => {
      if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); connect.click(); }
    };
    if (message) card.append(box('tip',message));
    card.append(label('在当前设备配对'), small(detail),field, connect,
      small('配对码仅在这里使用。请勿发给 Codex 或粘贴到对话。未保持登录时，配对仅在当前页面有效。'));
    if (already) card.append(act('重新检查','refresh',() => open(s.row,s.options)),
      act('移除此设备的文件配对','lock',() => forget(s)));
    body.append(card);
  }

  function authorized(s, namespace, grant) {
    s.namespace = namespace;
    s.grant = grant;
    s.memo = sessions.get(namespace) || fresh();
    if (!sessions.has(namespace)) {
      if (sessions.size >= 8) sessions.delete(sessions.keys().next().value);
      sessions.set(namespace,s.memo);
    }
    try {
      const saved = localStorage.getItem('agentnote.files.stars.' + namespace);
      if (saved) s.memo.favorites = new Map(JSON.parse(saved).slice(0,64));
    } catch {}
    s.rail.hidden = false;
    s.memo.branch.clear();
    s.selecting = !!s.options.select;
    const {items,item,recent,upload} = s.options;
    if (s.options.select) Object.assign(s.memo,{q:'',kind:'',dates:'',mode:'list',scroll:0});
    if (items?.length) Object.assign(s.memo,{mode:'turn',q:'',kind:'',dates:'',scroll:0});
    else if (s.memo.mode === 'turn' && !items?.length) s.memo.mode = 'list';
    if (recent) setMode(s,'recent');
    else if (item && item.kind !== 'dir') preview(s,item);
    else if (upload) uploadForm(s);
    else if (item) toDir(s,item.id);
    else listing(s);
    if (!s.memo.branch.has('') && (s.screen!=='list' || s.memo.mode!=='list' || s.memo.id)) loadBranch(s,'');
  }
  async function open(row, options = {}) {
    if (!token || !row?.project) return show('请先打开一个已授权的项目。');
    close();
    const center = box('main'), rail = element('aside','fd-rail','');
    const s = active = {
      auth:token, row:{...row}, options, center, rail, memo:fresh(), page:0, selected:new Map(),
      side:!options.route,
      offsets:new Map(), lifetime:new AbortController(),returnTo:document.activeElement,
      parent:!!document.querySelector('dialog[open]'),
    };
    desk.replaceChildren(rail,center);
    desk.classList.toggle('fd-picker',!!options.select);
    if (s.parent) desk.showModal();
    else desk.show();
    sideLayout();
    const view = frame(s,'pair','文件权限',projectPath(row));
    rail.hidden = true;
    view.status.textContent='正在核对设备与文件权限…';
    try {
      const namespace = await fileNamespace(row);
      if (!view.valid()) return;
      if (!namespace) return pairing(s);
      const grant = await view.rpc({op:'status'});
      if (options.route && view.valid()) {
        const {item} = await view.rpc({op:'stat',...options.route});
        options.item = item;
      }
      if (!view.valid()) return;
      authorized(s,namespace,grant);
    } catch (e) {
      if (view.valid()) {
        if (options.route && e.status===409) {
          close();
          show('文件已变化或当前账号没有访问权限。');
          return;
        }
        pairing(s,safeMessage(e),true);
      }
    }
  }

  function sheetFor(s, title, draw) {
    if (!currentDesk(s)) return;
    gate?.close();
    gate?.remove();
    const modal = gate = element('dialog','fd-sheet','');
    modal.setAttribute('aria-label',title);
    const done = () => {
      modal.close();
      modal.remove();
      if (gate === modal) gate = null;
    };
    const body = box('details');
    modal.append(bar(label(title), tool('关闭','close',done)),body);
    modal.oncancel = e => { e.preventDefault(); done(); };
    modal.onclick = e => {
      if (e.target !== modal) return;
      const r = modal.getBoundingClientRect();
      if (e.clientY < r.top || e.clientY > r.bottom || e.clientX < r.left || e.clientX > r.right) done();
    };
    document.body.append(modal);
    modal.showModal();
    draw(body,done);
  }
  function forget(s) {
    sheetFor(s,'移除文件配对', (body,done) => {
      body.append(small('此浏览器将失去项目文件访问权限。要撤销其他设备的权限，请在原电脑操作。'),
        act('确认移除','lock',async event => {
          const btn = event.currentTarget;
          btn.disabled = true;
          try {
            await forgetFiles(s.row);
            if (!currentDesk(s)) return;
            done();
            reset();
            if (typeof refreshTurnFiles==='function') refreshTurnFiles();
            show('已移除此浏览器的文件配对。');
          } catch (e) { body.append(small(safeMessage(e))); btn.disabled = false; }
        }, 'solid'));
    });
  }
  function menu(s) {
    sheetFor(s,'项目文件',(body,done) => {
      const item = (name, glyph, fn) => body.append(act(name, glyph, () => { done(); fn(); }));
      item('项目根目录','project',() => toDir(s,''));
      item('最近修改','history',() => setMode(s,'recent'));
      item('文件收藏','star',() => setMode(s,'favorites'));
      item('传输记录','transfer',() => historyView(s,false));
      if (s.grant.upload || s.memo.uploadDir) item('上传文件','upload',() => uploadForm(s));
      item('文件权限','lock',() => permissions(s));
      if (s.file) item('文件详情','file',() => details(s,s.file));
    });
  }
  function permissions(s) {
    const {body} = frame(s,'access','文件权限',projectPath(s.row),() => listing(s));
    const {roots,upload,node} = s.grant;
    const card = box('card',
      bar(badge({kind:'dir'}),header(s.row.project,deviceTitle(s.row)),
        box('pill',icon('lock'),upload ? '只读与上传':'只读')),
      metadata('节点', String(node || '原电脑').slice(0,16)),
      metadata('本机配对编号',String(s.grant.peer || '').slice(0,8)),
      metadata('可见目录', Array.isArray(roots) ? roots.map(r => r.name || r).join('、') : '按电脑授权'),
      metadata('上传到', s.memo.uploadDir?.path || (typeof upload === 'string' && upload) || '未开启'),
      label('文件端到端加密'),
      small('原电脑逐次核验目录和文件版本。对话中的文件名和引用文字按原同步设置处理，下载到本机的原件无法远程撤回。'),
      act('重新检查','refresh',() => open(s.row)),
      act('查看访问记录','history',() => historyView(s,true)),
      act('移除此设备的文件配对','lock',() => forget(s)));
    body.classList.add('fd-center');
    body.append(card);
  }
  async function historyView(s, audit) {
    const title = audit ? '文件访问记录' : '传输记录';
    const {body,status,rpc,valid,fail} = frame(s,'records',title,projectPath(s.row),() => listing(s));
    const names = {upload:'上传',download:'下载',preview:'预览',stat:'核验',list:'目录',
      search:'搜索',recent:'最近修改',thumb:'缩略图',turn:'回合文件',prepare:'引用',status:'授权',origin:'来源'};
    const dates = audit ? '记录来自原电脑，仅显示最近操作。' : '本窗口的近期传输，退出登录时清空。';
    body.append(small(dates));
    try {
      if (audit) status.textContent = '正在向原电脑请求记录…';
      const entries = audit ? (await rpc({op:'audit'})).items : s.memo.transfers;
      if (!valid()) return;
      status.textContent = '';
      if (!entries?.length) body.append(blank('暂无记录','history'));
      for (const record of entries) {
        const text = audit ? record.ok ? '成功':'已拒绝' : record.status;
        body.append(box('record', icon(record.op==='upload' ? 'upload' : 'file'),
          header(record.name || names[record.op] || '文件操作',
            [(names[record.op] || '操作'),time(record.time),record.destination,record.peer?.slice(0,8)].filter(Boolean).join(' · ')),
          box('tag', text)));
      }
    } catch (e) { fail(e,() => historyView(s,audit)); }
  }
  function renderTabs(s) {
    s.tabs.replaceChildren();
    if (!s.namespace || s.options.select || s.screen==='pair') return;
    const tabs = s.memo.tabs;
    const top = current(act('文件','project',() => listing(s)),s.screen === 'list');
    s.tabs.append(top);
    for (const f of tabs) {
      const activeTab = s.file?.id === f.id;
      const choose = act(f.name,glyph(f),() => { if (!activeTab) preview(s,f); });
      choose.title = f.path;
      const tab = box('tab',choose,tool('关闭标签 ' + f.name,'close',() => {
        s.memo.tabs = tabs.filter(t => t.id !== f.id);
        if (activeTab) listing(s);
        else renderTabs(s);
      }));
      if (activeTab) tab.classList.add('fd-picked');
      s.tabs.append(tab);
      if (activeTab) requestAnimationFrame(() => {
        if (tab.isConnected) s.tabs.scrollLeft = Math.max(0,tab.offsetLeft - s.tabs.clientWidth + tab.offsetWidth);
      });
    }
  }
  function drawRail(s) {
    if (!currentDesk(s) || !s.namespace) return;
    const {rail,row,memo:m} = s;
    const scroll = rail.querySelector('.fd-tree')?.scrollTop || 0;
    const logo = element('img','','');
    logo.src='/icon.svg';
    logo.alt='';
    const shortcuts = box('shortcuts',
      act('最近修改','history',() => setMode(s,'recent')),
      act('收藏','star',() => setMode(s,'favorites')),
      act('传输记录','transfer',() => historyView(s,false)));
    const tree = box('tree');
    function branch(dir, depth) {
      const nested = dir.kind === 'dir';
      const open = nested && m.branch.has(dir.id);
      const toggle = nested ? tool((open?'收起 ':'展开 ') + dir.name,open ? 'down' : 'next',() => {
        if (open) { m.branch.delete(dir.id); drawRail(s); }
        else loadBranch(s,dir.id);
      }) : box('indent');
      if (nested) toggle.setAttribute('aria-expanded',String(open));
      const go = act(dir.name,glyph(dir),() => nested ? toDir(s,dir.id) : preview(s,dir));
      go.title = dir.path || dir.name;
      const node = box('branch',toggle,go);
      if (dir.id === (s.file?.id || m.id)) node.classList.add('fd-picked');
      node.style.paddingLeft = Math.min(6,depth)*12 + 'px';
      tree.append(node);
      if (open && depth < 12) {
        const list = m.branch.get(dir.id);
        if (!list) tree.append(small('正在打开…'));
        else {
          for (const child of list.slice(0,32)) branch(child,depth+1);
          if (list.length >= 32) tree.append(act('查看整个目录','next',()=>toDir(s,dir.id)));
        }
      }
    }
    branch({id:'',name:row.project,kind:'dir'},0);
    const chats = act('对话','',close);
    const pages = bar(chats,current(act('文件','',() => listing(s)),true));
    pages.classList.add('fd-segment');
    const connect = box('device',icon('desktop'),label(deviceTitle(row)),small('已配对'));
    const tools = bar(small('项目目录'), tool('刷新目录树','refresh',() => {
      m.branch.clear();
      loadBranch(s,'');
    }));
    const compact = tool('收起侧栏','sidebar',() => desk.classList.add('fd-fold'));
    rail.replaceChildren(bar(logo,label('AgentNote'),compact),connect,pages,
      act('搜索项目文件','search',() => {
        if (s.screen !== 'list') listing(s);
        s.center.querySelector('input[type=search]')?.focus();
      },'plain fd-find'),
      shortcuts,tools,tree,
      act(s.grant.upload ? '只读与上传' : '文件只读','lock',() => permissions(s),'plain fd-shield'));
    tree.scrollTop = scroll;
    if (!s.head.querySelector('.fd-unfold')) {
      const unfold = tool('展开侧栏','sidebar',() => desk.classList.remove('fd-fold'));
      unfold.classList.add('fd-unfold');
      s.head.prepend(unfold);
    }
  }
  async function loadBranch(s, id) {
    if (!currentDesk(s) || !wideView.matches) return;
    const m = s.memo;
    m.branch.set(id,null);
    drawRail(s);
    try {
      const result = await fileRPC(s.row,{op:'list',id},{signal:s.lifetime.signal});
      if (!currentDesk(s) || m !== s.memo || m.branch.get(id) !== null) return;
      m.branch.set(id,result.items);
      m.uploadDir = result.uploadDir;
      drawRail(s);
    } catch (e) {
      if (!currentDesk(s) || m !== s.memo) return;
      m.branch.delete(id);
      drawRail(s);
    }
  }
  function toDir(s, id) {
    Object.assign(s.memo,{id,scroll:0,mode:'list',q:'',kind:'',dates:'',subtree:false});
    listing(s);
  }
  function setMode(s, mode) {
    Object.assign(s.memo,{mode,q:'',kind:'',dates:'',scroll:0});
    listing(s);
  }
  function blank(text, image='project') {
    return box('empty',icon(image),small(text));
  }
  function selectMenu(title, opts, value, fn) {
    const el = element('select','fd-select','');
    el.setAttribute('aria-label',title);
    for (const [v,text] of Object.entries(opts)) el.append(new Option(text,v));
    el.value = value;
    el.onchange = () => fn(el.value);
    return el;
  }
  function crumb(s, result) {
    const path = box('path',act(s.row.project,'',() => toDir(s,'')));
    const seen = new Set(['']);
    for (const f of [...(result?.parents || []),result?.dir]) {
      if (!f?.id || seen.has(f.id)) continue;
      seen.add(f.id);
      path.append(icon('next'),act(f.name,'',() => toDir(s,f.id)));
    }
    requestAnimationFrame(() => { path.scrollLeft = path.scrollWidth; });
    return path;
  }
  function filtering(s, run) {
    const m = s.memo;
    const values = {...m};
    sheetFor(s,'排序与筛选',(body,done) => {
      const order = selectMenu('排序',{name:'名称',time:'修改时间',size:'文件大小'},m.sort,v => values.sort=v);
      const dir = selectMenu('顺序',{asc:'升序',desc:'降序'},m.desc?'desc':'asc',v => values.desc=v==='desc');
      const kind = selectMenu('类型',{'':'全部类型',...types},m.kind,v => values.kind=v);
      const dates = selectMenu('修改时间',{'':'不限时间',today:'今天',week:'近 7 天',month:'近 30 天',custom:'自定义日期'},
        m.dates,v => {values.dates=v; custom.hidden = v !== 'custom';});
      const start = element('input','',''), end = element('input','','');
      start.type=end.type='date';
      start.setAttribute('aria-label','起始日期');
      end.setAttribute('aria-label','结束日期');
      start.value=m.start || '';
      end.value=m.end || '';
      const custom = box('details',small('起始日期（本地时间）'),start,small('结束日期（含当天）'),end);
      custom.hidden=m.dates!=='custom';
      const area = selectMenu('搜索范围',{all:'整个项目',folder:'当前目录及其子目录'},m.subtree?'folder':'all',
        v => values.subtree=v==='folder');
      body.append(small('排序'),bar(order,dir),small('文件类型'),kind,
        small('修改时间 · ' + Intl.DateTimeFormat().resolvedOptions().timeZone),dates,custom,
        small('搜索范围'),area,
        bar(act('重置','',() => {done(); Object.assign(m,{sort:'name',desc:false,kind:'',dates:'',subtree:false});run();}),
        act('应用筛选','check',() => {
          if (values.dates === 'custom' && start.value && end.value && start.value > end.value) {
            start.setCustomValidity('请检查日期范围。');
            start.reportValidity();
            start.setCustomValidity('');
            return;
          }
          done();
          for (const k of ['sort','desc','kind','dates','subtree']) m[k]=values[k];
          m.start=start.value;
          m.end=end.value;
          run();
        },'solid')));
    });
  }
  function timeRange(m) {
    const d = new Date();
    d.setHours(0,0,0,0);
    if (m.dates==='custom') {
      const end = m.end && new Date(m.end + 'T00:00');
      if (end) end.setDate(end.getDate()+1);
      return {since:m.start ? +new Date(m.start+'T00:00')/1000 : 0,...(end ? {until:+end/1000} : {})};
    }
    const days = {week:6,month:29,today:0}[m.dates];
    if (days==null) return {};
    d.setDate(d.getDate()-days);
    return {since:d.getTime()/1000};
  }

  function star(s, f, action) {
    const m = s.memo;
    const chosen = m.favorites.has(f.id);
    const toggle = current(tool((chosen ? '取消收藏 ' : '收藏 ') + f.name,'star',() => {
      if (chosen) m.favorites.delete(f.id);
      else if (m.favorites.size >= 64) return show('本项目最多收藏 64 项。');
      else m.favorites.set(f.id,f.version);
      try {
        localStorage.setItem('agentnote.files.stars.'+s.namespace,JSON.stringify([...m.favorites]));
      } catch { show('浏览器暂时无法保存，收藏仅本窗口可见。'); }
      toggle.replaceWith(star(s,f,action));
      action?.();
    }),chosen);
    if (chosen) toggle.classList.add('fd-starred');
    return toggle;
  }
  async function cite(s, entries) {
    if (!entries.length || !currentDesk(s)) return;
    const target = !s.options.select && thread?.info && sameProject(thread.info,s.row) ? thread.info : s.row;
    const handler = s.options.select || (list => addProjectFiles(target,list));
    const inline = !s.options.select && document.body.classList.contains('fd-beside') && activeChat(target);
    if (!inline) close();
    try {
      if ((await handler(entries)) !== false && inline && currentDesk(s)) {
        s.selected.clear();
        s.selecting = false;
        if (s.screen === 'list') listing(s);
        show('已加入当前对话草稿，发送前可移除。');
      }
    } catch (e) { if (s.auth===token) show(safeMessage(e)); }
  }
  function choose(s, f) {
    if (s.selected.has(f.id)) s.selected.delete(f.id);
    else if (s.selected.size>=8) { s.center.querySelector('.fd-status').textContent='每份草稿最多 8 个文件。'; return; }
    else s.selected.set(f.id,f);
    for (const node of s.center.querySelectorAll('[data-pick]')) {
      const chosen = s.selected.has(node.dataset.pick);
      current(node,chosen);
      node.closest('.fd-entry')?.classList.toggle('fd-picked',chosen);
    }
    listFooter(s);
  }
  function listFooter(s) {
    const footer = s.center.querySelector('.fd-foot');
    if (!s.selecting) {
      const permission = act(s.grant.upload ? '只读与上传' : '文件只读','lock',() => permissions(s));
      footer.replaceChildren(permission,act('选择文件','select',() => {
        s.selecting=true;
        listing(s);
      },'fd-soft'));
      return;
    }
    const chips = box('chips');
    for (const f of s.selected.values()) {
      const chip = act(f.name,'close',()=>choose(s,f),'fd-soft');
      chip.title='移除 '+f.path;
      chips.append(chip);
    }
    const add = act('加入草稿' + (s.selected.size ? ' · '+s.selected.size : ''),'check',
      () => cite(s,[...s.selected.values()]),'solid');
    add.disabled=!s.selected.size;
    footer.replaceChildren(chips,bar(
      act(s.options.select?'取消':'结束选择','',() => {
        if (s.options.select) return close();
        s.selecting=false;
        s.selected.clear();
        listing(s);
      }),add));
    footer.classList.add('fd-multi');
  }
  function fileRow(s, f, grid=false) {
    const dir = f.kind === 'dir';
    const select = s.selecting && !dir && !f.missing;
    const row = box('entry');
    const info = dir ? '文件夹' : byteSize(f.size);
    const size = [info,(grid && f.mtime ? time(f.mtime).split(' ').at(-1) : time(f.mtime))].filter(Boolean).join('　');
    const secondary = f.missing ? '引用不可用，可取消收藏' :
      (s.memo.mode !== 'list'||s.memo.q) && f.path && f.path!==f.name ? f.path+' · '+size:size;
    const entry = act('','',() => {
      if (blocked) { blocked=false; return; }
      if (select) return choose(s,f);
      if (dir) toDir(s,f.id);
      else preview(s,f);
    },'plain fd-entry-main');
    entry.disabled=!!f.missing;
    let hold, blocked = false;
    entry.onpointerdown = e => {
      if (e.pointerType==='mouse') return;
      blocked=false;
      hold=setTimeout(() => {blocked=true;details(s,f);},600);
    };
    entry.onpointermove = entry.onpointerleave = entry.onpointercancel = entry.onpointerup = () => clearTimeout(hold);
    entry.oncontextmenu = e => { e.preventDefault(); clearTimeout(hold); details(s,f); };
    if (select) {
      entry.dataset.pick=f.id;
      const on = s.selected.has(f.id);
      current(entry,on);
      row.classList.toggle('fd-picked',on);
      entry.append(box('tick',icon('check')));
    }
    const em = badge(f);
    if (grid && f.kind === 'image') {
      const img=element('img','','');
      img.alt='';
      img.hidden=true;
      em.append(img);
      thumb(s.row,f,img);
    }
    entry.append(em,header(f.name,secondary));
    row.append(entry);
    if (dir) entry.append(icon('next'));
    if (s.memo.mode==='favorites' || s.memo.favorites.has(f.id))
      row.append(star(s,f,() => {if (s.memo.mode==='favorites') row.remove();}));
    if (!f.missing) row.append(tool('文件操作 '+f.name,'more',()=>details(s,f)));
    return row;
  }
  function details(s,f) {
    sheetFor(s,f.name,async (body,done) => {
      const dir=f.kind==='dir';
      const action = (text, icon, fn) => act(text,icon,() => {done(); fn();});
      body.append(bar(badge(f),header(f.name,f.path),star(s,f)),
        metadata('修改时间',time(f.mtime) || '未知'));
      if (!dir) body.append(metadata('大小',byteSize(f.size)));
      body.append(action(dir?'打开文件夹':'预览文件',glyph(f),() => dir ? toDir(s,f.id) : preview(s,f)));
      if (!dir) {
        if (f.download) body.append(action('下载原件','save',() => download(s,f)));
        body.append(action('引用到对话','chat',() => cite(s,[f])));
      }
      body.append(action('在文件夹中显示','project',() => toDir(s,f.parent || '')));
      if (dir) return;
      const chat = s.row.session ? s.row : catalog?.find(c=>c.session && sameProject(c,s.row));
      const link = chat && conversationURL(chat);
      if (link && opaqueID(f.id) && opaqueID(f.version)) {
        body.append(action('在新窗口预览','expand',() => {
          const url=link+'/file/'+f.id+'/'+f.version;
          const win=matchMedia('(display-mode: standalone)').matches ? null : window.open(url,'_blank');
          if (win) win.opener=null;
          else preview(s,f);
        }));
      }
      try {
        const {mid} = await fileRPC(s.row,{op:'origin', ...reference(f)},{signal:s.lifetime.signal});
        if (mid && opaqueID(mid) && currentDesk(s) && body.isConnected)
          body.append(action('回到原对话','reply',async () => {
            try {
              const msg = await api('inbox?id=' + encodeURIComponent(mid));
              if (!currentDesk(s)) return;
              if (!sameProject(s.row,msg) || msg.id!==mid || !msg.session) throw new Error();
              close();
              await locateText({...msg,kind:'message'});
            } catch { if (s.auth === token) show('原对话不可用或已经清理。'); }
          }));
      } catch {} // Missing origin never blocks regular preview or download.
    });
  }
  function listing(s) {
    const m = s.memo;
    const position = m.scroll;
    const more = tool('文件选项','more',() => menu(s));
    const upload = tool('上传文件','upload',() => uploadForm(s));
    upload.hidden = !s.grant.upload && !m.uploadDir;
    const v = frame(s,'list',s.options.select ? '选择文件' : s.row.project,deviceTitle(s.row),null,upload,more);
    const {body,status,valid,rpc,fail} = v;
    drawRail(s);
    const field = element('input','','');
    field.type = 'search';
    field.placeholder = '搜索项目内的文件和目录';
    field.setAttribute('aria-label',field.placeholder);
    field.autocomplete = 'off';
    field.value=m.q;
    const find = box('search',icon('search'),field);
    const grid = current(tool(m.grid?'列表视图':'网格视图',m.grid?'list':'grid',()=>{
      m.grid=!m.grid;
      listing(s);
    }),m.grid);
    const filters = tool('排序与筛选','sliders',()=>{
      filtering(s,() => {m.scroll=0; run();});
    });
    const modes=box('modes');
    if (s.options.items?.length) modes.append(current(act('本轮文件','',()=>setMode(s,'turn')),m.mode==='turn'));
    for (const [mode,title] of [['list','全部'],['recent','最近修改'],['favorites','收藏']])
      modes.append(current(act(title,'',() => setMode(s,mode)),m.mode===mode));
    const tools = bar(modes,filters,grid);
    const list = box('list');
    const heading = box('list-heading');
    const end = box('end');
    const summary = box('summary');
    const pages = box('pages',list,end);
    body.append(find,tools,heading,summary,pages);
    body.classList.add('fd-listing');
    list.classList.toggle('fd-grid',!!m.grid);
    listFooter(s);
    let generation=0;
    let controller;
    function missing(id) { return {id,name:'暂时无法访问',kind:'other',missing:true}; }
    async function run(append=false, offset=0, scan=0, restore=0) {
      const id = ++generation;
      controller?.abort();
      controller = new AbortController();
      const here = () => valid() && generation === id;
      status.classList.remove('fd-warn');
      status.replaceChildren();
      if (!append) {
        body.scrollTop=0;
        heading.replaceChildren();
        summary.replaceChildren();
        list.replaceChildren();
        m.entries = [];
      }
      end.replaceChildren(small('正在向电脑请求文件…'));
      const range=timeRange(m);
      let op = m.q ? 'search' : m.mode;
      const at = op==='list' || m.subtree ? m.id : '';
      const params = {op,id:at,offset,kind:m.kind,sort:m.sort,desc:m.desc,...range};
      if (op==='recent') Object.assign(params,{sort:'time',desc:true});
      if (op==='search') params.q=m.q;
      if (scan) params.scan=scan;
      let result;
      try {
        if (op==='turn') {
          // A turn is already a bounded set of verified references. Group it
          // locally without another file listing or disclosing paths.
          const entries = s.options.items.filter(f => (!m.kind || f.kind === m.kind) &&
            (!range.since || f.mtime >= range.since) && (!range.until || f.mtime < range.until));
          const order = m.sort === 'time' ? 'mtime' : m.sort;
          entries.sort((a,b) => (m.desc ? -1 : 1) * (order === 'name'
            ? a.name.localeCompare(b.name,'zh-CN',{numeric:true}) : a[order] - b[order]));
          result={items:entries};
        } else if (op==='favorites') {
          const entries=[...m.favorites].map(([id,version]) => ({id,version}));
          const rows=[];
          for (const f of entries.slice(offset,offset+8)) {
            if (!here()) return;
            try {
              rows.push((await rpc({op:'stat',...reference(f)})).item);
            } catch (e) {
              if (e.status===403) throw e;
              rows.push(missing(f.id));
            }
          }
          result={items:rows,more:entries.length>offset+8};
        } else {
          const resultPromise = fileRPC(s.row,params,{signal:controller.signal});
          result=await resultPromise;
        }
        if (!here()) return;
        const entries=result.items;
        m.entries.push(...entries);
        if (op==='list') {
          m.uploadDir=result.uploadDir;
          upload.hidden=!result.uploadDir;
          if (!m.kind && !m.dates && !offset && !scan) {
            m.branch.set(m.id,entries);
            drawRail(s);
          }
        }
        if (!append) {
          if (op==='list') heading.replaceChildren(crumb(s,result),tool('刷新文件列表','refresh',()=>run()));
          else {
            const msg={favorites:'本机文件收藏',turn:'本轮文件',recent:'按电脑修改时间 · 未确认回合来源',search:'文件和目录搜索'};
            heading.replaceChildren(label(msg[op]),tool('刷新文件列表','refresh',()=>run()));
          }
          if (result.uploadDir && result.dir?.id === result.uploadDir.id) {
            const drop = act('将文件拖到这里，或点按选择','upload',() => uploadForm(s),'fd-drop');
            summary.append(drop);
          }
          if (m.kind || m.dates || (m.subtree && op==='search')) summary.append(small(
            [types[m.kind],m.dates && '按时间筛选',m.subtree && '当前目录及其子目录'].filter(Boolean).join(' · ')));
        }
        if (op === 'turn') {
          for (const [kind,title] of fileRelations) {
            const group = entries.filter(f => f.relation === kind);
            if (!group.length) continue;
            list.append(box('group',label(title + ' · ' + group.length)));
            for (const f of group) list.append(fileRow(s,f,!!m.grid));
          }
        }
        let previous = null;
        if (op !== 'turn') for (const f of entries) {
          const group = f.kind==='dir' ? '目录' : '文件';
          if (op==='list' && !m.grid && !append && previous!==group) {
            list.append(box('group',label(group),small((m.sort==='name'?'按名称':m.sort==='time'?'按修改时间':'按大小') +
              (m.desc?' ↓':' ↑'))));
            previous=group;
          }
          list.append(fileRow(s,f,!!m.grid));
        }
        end.replaceChildren();
        if (!m.entries.length) end.append(blank(op==='favorites' ? '暂无收藏。点文件旁的更多按钮即可收藏。' :
          result.partial ? '仅搜索了部分目录，当前范围内没有匹配结果。' :
          op==='list'&&!m.kind&&!m.dates?'此目录内没有可见文件。':'未找到匹配的文件。'));
        if (result.partial) end.append(small('仅部分结果。可继续查找或缩小范围。'));
        if (result.more) end.append(act('加载更多','down',()=>run(true,offset+entries.length,scan)));
        else if (result.partial && result.scan) end.append(act('继续查找','next',()=>run(true,0,result.scan)));
        if (restore) body.scrollTop=restore;

      } catch (e) {
        if (!here()) return;
        end.replaceChildren();
        fail(e,()=>run(append,offset,scan));
        if (m.id) end.append(act('返回项目根目录','project',()=>toDir(s,'')));
      }
    }
    v.signal.addEventListener('abort',()=>{ controller?.abort(); },{once:true});
    field.oninput = () => {
      generation++;
      controller?.abort();
      clearTimeout(s.searchTimer);
      m.q=field.value.trim().slice(0,120);
      s.searchTimer=setTimeout(()=>run(),350);
    };
    field.onkeydown = e => {
      if (e.key==='Enter' && !e.isComposing) { e.preventDefault(); clearTimeout(s.searchTimer); run(); }
    };
    run(false,0,0,position);
  }

  function asFile(result) {
    const raw = atob(result.data);
    if (raw.length !== result.item.size || raw.length > attachmentLimit)
      throw new Error('未能取得完整原件，请刷新后重试。');
    return new File([Uint8Array.from(raw,c=>c.charCodeAt(0))],result.item.name,{type:result.mime});
  }
  function transfer(s,op,name,destination) {
    const record = {op, time:Date.now()/1000, name,destination,status:'传输中',pending:true};
    s.memo.transfers.unshift(record);
    s.memo.transfers.length = Math.min(s.memo.transfers.length,24);
    s.transfer=record;
    return record;
  }
  function saveOriginal(file, status) {
    return act('保存'+(file.type.startsWith('image/')?'原图':'原件'),'save',async () => {
      status.textContent = '已交给浏览器，请在系统中确认保存。';
      await saveFile(file,false,status);
    },'fd-soft');
  }
  async function download(s,f) {
    const v=frame(s,'download','下载文件',projectPath(s.row),()=>listing(s));
    drawRail(s);
    const t=transfer(s,'download',f.name,'本机');
    const card = box('card',bar(badge(f),header(f.name,byteSize(f.size))),
      metadata('来自',f.path), small('完成传输后请点击保存原件。'));
    v.body.classList.add('fd-center');
    v.body.append(card);
    v.foot.append(act('取消','close',s.back));
    v.status.textContent='等待原电脑读取…';
    try {
      const result=await v.rpc({op:'download',...reference(f)},true);
      if (!v.valid()) return;
      const file=asFile(result);
      t.status='已取回';
      t.pending=false;
      v.status.textContent='完整性已核对。';
      v.foot.replaceChildren(act('返回目录','project',s.back),saveOriginal(file,v.status));
    } catch(e) {
      if (!v.valid()) return;
      t.status='下载失败';
      t.pending=false;
      v.fail(e,()=>download(s,f));
    }
  }
  const accept = '.png,.jpeg,.jpg,.webp,.pdf,.csv,.tsv,.xlsx,.md,.markdown,.txt';
  function chooseFile(s) {
    const picker = element('input','','');
    picker.type='file';
    picker.accept=accept;
    picker.onchange=()=> {
      if (picker.files[0] && currentDesk(s)) uploadForm(s,picker.files[0]);
    };
    picker.click();
  }
  async function uploadForm(s,file) {
    const v = frame(s,'upload','上传文件',projectPath(s.row),()=>listing(s));
    drawRail(s);
    v.body.classList.add('fd-center');
    v.status.textContent='核实上传目录…';
    try {
      const target = (await v.rpc({op:'list',id:''})).uploadDir;
      if (!v.valid()) return;
      if (!target?.upload) throw new Error('此项目未开启上传，或目标目录不满足安全条件。请在原电脑检查。');
      v.status.textContent='';
      const location=projectPath(s.row)+' / '+target.path;
      const card=box('card',metadata('上传到',location));
      v.body.append(card);
      if (!file) {
        card.append(act('拖放单个文件或选择本机文件','upload',()=>chooseFile(s),'fd-drop'),
          small('仅向指定目录新增文件，重名时另存。每个文件最多 8 MiB。'),
          small('PNG、JPEG、WebP、PDF、CSV、TSV、XLSX、TXT、Markdown'));
        return;
      }
      card.prepend(bar(badge({kind:'other'}),header(file.name,byteSize(file.size)),act('重选','',()=>chooseFile(s))));
      if (!(file.size>0 && file.size<=attachmentLimit && /\.(png|jpe?g|webp|pdf|csv|tsv|xlsx|txt|md|markdown)$/i.test(file.name)))
        throw new Error('此文件为空、格式不支持或超过 8 MiB 上限。');
      const name = element('input','','');
      name.type='text';
      name.value=file.name;
      name.autocomplete='off';
      name.setAttribute('aria-label','保存文件名');
      const notice = box('tip');
      let requestId,requestName;
      const submit = act('确认上传','upload',async () => {
        const chosen=name.value.trim();
        const ext=f=>f.slice(f.lastIndexOf('.')).toLowerCase();
        if (!chosen || chosen.startsWith('.') || /[\\/\x00-\x1f]/.test(chosen) || ext(chosen)!==ext(file.name)) {
          notice.textContent='请保留文件扩展名，名称中不能含路径。';
          return;
        }
        if (requestName!==chosen) {
          requestId=tabID();
          requestName=chosen;
        }
        name.disabled=submit.disabled=true;
        notice.textContent='';
        const t=transfer(s,'upload',chosen,target.path);
        v.status.textContent='准备加密…';
        try {
          const bytes=new Uint8Array(await file.arrayBuffer());
          if (!v.valid()) return;
          let raw='';
          for (let i=0;i<bytes.length;i+=16384) raw+=String.fromCharCode(...bytes.subarray(i,i+16384));
          const result=await v.rpc({op:'upload',id:target.id,name:chosen,requestId,data:btoa(raw)},true);
          if (!v.valid()) return;
          t.status='已写入';
          t.pending=false;
          const item=result.item;
          s.memo.branch.delete(target.id);
          v.status.textContent='上传完成';
          card.replaceChildren(bar(badge(item),header(item.name,byteSize(item.size)),icon('check')),
            metadata('已写入',item.path),small('未发送给 Codex。选中后可以在草稿里继续编辑。'));
          v.foot.replaceChildren(act('打开目录','project',()=>toDir(s,target.id),'fd-soft'),
            act('加入草稿','chat',()=>cite(s,[item]),'solid'));
        } catch(e) {
          if (!v.valid()) return;
          t.status='未确认';
          t.pending=false;
          name.disabled=submit.disabled=false;
          v.status.textContent='';
          if (e.status===403) { v.fail(e); return; }
          if (/同名/.test(e.message || '')) {
            const suffix=ext(chosen);
            const stem=chosen.slice(0,-suffix.length);
            const count=Number(stem.match(/ \((\d+)\)$/)?.[1]||0)+1;
            name.value=stem.replace(/ \(\d+\)$/,'')+' ('+count+')'+suffix;
            notice.textContent='该目录已有同名文件，原件会保留。请核对新名称。';
            submit.querySelector('span').textContent='确认另存';
          } else notice.textContent=safeMessage(e)+' 请先核对接收目录，原名重试会复用请求。';
        }
      },'solid');
      card.append(label('保存文件名'),name,notice,small('确认后文件将写入原电脑，不覆盖同名文件，也不会自动发送。'));
      v.foot.append(act('取消','',s.back),submit);
    } catch (e) { v.fail(e); }
  }
  function preview(s, file, state = {}) {
    const m=s.memo;
    const v = frame(s,'preview',file.name,projectPath(s.row),()=>listing(s),
      star(s,file),tool('文件详情','more',()=>details(s,file)));
    s.file=file;
    const existing=m.tabs.findIndex(f=>f.id===file.id);
    if (existing===-1) m.tabs.push(file);
    else m.tabs[existing]=file;
    if (m.tabs.length>8) m.tabs.shift();
    renderTabs(s);
    drawRail(s);
    const f=file;
    const {body,foot,status,rpc,valid,fail} = v;
    const path = act(f.path || f.name,'project',()=>toDir(s,f.parent||''),'plain fd-location');
    path.title='在文件夹中显示';
    const title = bar(path,small(byteSize(f.size)+' · '+time(f.mtime)));
    title.classList.add('fd-subtitle');
    body.classList.add('fd-preview');
    body.before(title);
    const citeFile = act('引用到对话','clip',()=>cite(s,[s.file]),'solid');
    const save = act('下载','save',()=>download(s,s.file),'fd-soft');
    if (f.download) foot.append(save);
    foot.append(citeFile);
    const visual=f.kind==='image' || f.kind==='pdf';
    const run = async () => {
      status.textContent='正在从原电脑读取…';
      try {
        const log=f.kind==='log';
        const params={op:f.kind==='other'?'stat':'preview',...reference(f)};
        if (log) delete params.version;
        if (state.offset!=null) params.offset=state.offset;
        if (state.sheet) params.sheet=state.sheet;
        if (state.column) params.column=state.column;
        const data=await rpc(params,true);
        if (!valid()) return;
        status.replaceChildren();
        s.file=data.item;
        if (f.kind==='other') {
          body.append(blank('此格式暂不支持预览或下载。','file'),metadata('文件名',f.name),
            metadata('所在位置',f.path),metadata('修改时间',time(f.mtime)));
        } else if (visual) {
          const file=asFile(data);
          save.replaceWith(saveOriginal(file,status));
          await visualPane(s,v,file);
        } else if (log) logPane(s,v,data);
        else if (Array.isArray(data.rows)) tablePane(s,v,data,state);
        else textPane(s,v,data,state);
        if (!valid()) return;
        if (!state.page && !log && s.offsets.has(f.id)) {
          const [y,x]=s.offsets.get(f.id);
          body.scrollTop=y;
          body.scrollLeft=x;
        }
      } catch (e) {
        if (!valid()) return;
        if (/变化|已移走|不再存在/.test(e.message || '')) {
          status.textContent = '文件已变化或无法访问。旧版未保存，请先复核当前文件。';
          foot.replaceChildren();
          body.append(act('检查当前版本','refresh',async () => {
            try {
              const {item}=await rpc({op:'stat',id:f.id});
              if (!valid()) return;
              body.replaceChildren(metadata('文件名',item.name),metadata('更新时间',time(item.mtime)),
                metadata('大小',byteSize(item.size)),act('查看当前版本','file',()=>preview(s,item),'solid'));
            } catch (err) { fail(err); }
          }));
        } else fail(e,()=>preview(s,f,state));
      }
    };
    run();
  }
  async function visualPane(s,v,file) {
    const f=s.file, pdf=f.kind==='pdf';
    const {body,status,valid}=v;
    if (!pdf && !kinds.has(file.type) || pdf && file.type!=='application/pdf')
      throw new Error('文件类型不匹配，请核对原件。');
    const state={file,actions:mediaActions,owner:body,title:f.name,auth:s.auth,fileCurrent:valid};
    s.dispose = () => {
      if (fullscreen?.owner===body) fullscreen.close();
      state.dispose?.();
    };
    status.textContent=pdf?'正在排版 PDF…':'正在打开原图…';
    try {
      state.graphic=pdf ? await loadPDF(file,state) : await readPicture(file);
      if (!valid()) return;
    } catch {
      throw new Error('预览失败，请检查文件格式或保存后在本机查看。');
    }
    status.textContent='';
    const graphic=state.graphic;
    state.info=pdf ? 'PDF · '+state.pdf.numPages+' 页':
      graphic.naturalWidth+' × '+graphic.naturalHeight+' px';
    const art = act('','',()=>openViewer(state),'plain fd-visual');
    art.setAttribute('aria-label','全屏查看 '+f.name);
    art.append(graphic);
    const zoom=act('全屏查看','expand',()=>openViewer(state));
    body.classList.add('fd-art');
    body.append(art);
    if (!pdf) {
      let images=s.options.items?.some(x=>x.id===f.id)?s.options.items:s.memo.entries;
      images=images.filter(x=>x.kind==='image' && !x.missing);
      const pos=images.findIndex(x=>x.id===f.id);
      if (images.length>1 && pos>=0) {
        const step=dx=>{
          if (images[pos+dx] && valid()) preview(s,images[pos+dx]);
        };
        let finger;
        art.ontouchstart = e=>{ finger=e.touches.length===1 ? e.touches[0] : null; };
        art.ontouchend = e=>{
          const end=e.changedTouches[0];
          if (!finger || !end || e.touches.length) return;
          const x=end.clientX-finger.clientX, y=end.clientY-finger.clientY;
          if (Math.abs(x)>55 && Math.abs(x)>Math.abs(y)*2) step(x<0?1:-1);
        };
        const prev=tool('上一张','prev',()=>step(-1));
        const next=tool('下一张','next',()=>step(1));
        prev.disabled=pos===0;
        next.disabled=pos===images.length-1;
        const thumbs=box('strips');
        const start=Math.max(0,Math.min(pos-2,images.length-5));
        for (const x of images.slice(start,start+5)) {
          const item=current(act('','',()=>preview(s,x),'plain fd-strip'),x.id===f.id);
          item.setAttribute('aria-label','查看 '+x.name);
          const img=element('img','','');
          img.alt=x.name;
          img.hidden=true;
          item.append(icon('image'),img);
          thumbs.append(item);
          thumb(s.row,x,img);
        }
        const controls=bar(prev,thumbs,next);
        controls.classList.add('fd-carousel');
        body.append(controls);
        state.info+=' · '+(pos+1)+' / '+images.length;
      }
    }
    body.append(bar(small(state.info),zoom),act('在文件夹中显示','project',()=>toDir(s,f.parent||'')));
  }

  function textSearch(placeholder, run) {
    const input=element('input','','');
    input.type='search';
    input.placeholder=placeholder;
    input.setAttribute('aria-label',placeholder);
    input.autocomplete='off';
    input.oninput=()=>run(input.value.trim().toLowerCase());
    return box('search',icon('search'),input);
  }
  function paging(s,v,data,state) {
    const page=state.page||1;
    const stack=state.stack||[];
    const previous=act('上一页','prev',()=>preview(s,s.file,{...state,offset:stack.at(-1),page:page-1,stack:stack.slice(0,-1)}));
    const next=act('下一页','next',()=>preview(s,s.file,{...state,offset:data.next,page:page+1,stack:[...stack,state.offset||0]}));
    previous.disabled=!stack.length;
    next.disabled=!data.more;
    const pages=bar(previous,small('第 '+page+' 页'),next);
    pages.classList.add('fd-pagination');
    if (data.more || stack.length) v.body.after(pages);
  }
  function tablePane(s,v,data,state) {
    const table=element('table','fd-table','');
    const head=table.createTHead(), rows=table.createTBody();
    data.rows.forEach((row,index)=>{
      const tr=(index ? rows:head).insertRow();
      const no=element('th','',index ? String(index) : '#');
      no.scope=index?'row':'col';
      tr.append(no);
      for (const value of row) {
        const cell=element(index?'td':'th','',String(value??''));
        if (!index) cell.scope='col';
        tr.append(cell);
      }
    });
    table.tabIndex=0;
    table.title='点按单元格可查看或复制内容';
    table.onclick=e=>{
      if (e.target.tagName!=='TD' || !getSelection().isCollapsed) return;
      const text=e.target.textContent;
      sheetFor(s,'单元格内容',(body,done)=>body.append(element('pre','',text),copyControl(text,'复制内容'),
        act('完成','check',done)));
    };
    const count=small('');
    const filter=text=>{
      let n=0;
      for (const tr of rows.rows) {
        tr.hidden=!!text && !tr.textContent.toLowerCase().includes(text);
        if (!tr.hidden) n++;
      }
      count.textContent=n+' 行'+(data.more?' · 部分结果':'');
    };
    filter('');
    const tools=bar(textSearch('筛选当前页',filter),count);
    tools.classList.add('fd-data-tools');
    if (data.sheets?.length) tools.prepend(selectMenu('工作表',data.sheets,data.sheet,
      sheet=>preview(s,s.file,{sheet:Number(sheet)})));
    if (data.column || data.columns>50) {
      const opts={};
      for (let i=0;i<Math.min(data.columns,16384);i+=50)
        opts[i]='列 '+(i+1)+'–'+Math.min(i+50,data.columns);
      tools.append(selectMenu('列范围',opts,data.column,c=>preview(s,s.file,{...state,column:Number(c)})));
    }
    if (data.truncated) v.status.textContent='部分单元格已截断，原始数据请下载后核对。';
    v.body.before(tools);
    v.body.append(table);
    paging(s,v,data,state);
  }
  function codeLines(text) {
    const block=element('pre','fd-code','');
    const lines=text.split('\n');
    if (lines.length>5000 || text.length>100000) {
      block.textContent=text;
      return block;
    }
    let budget=6000;
    for (const line of lines) {
      const row=element('span','fd-code-line','');
      let start=0;
      if (budget>0 && line.length<2000)
        for (const m of line.matchAll(/(#.*$|\/\/.*$)|("[^\n"]*"|'[^\n']*')|\b(import|from|export|def|class|fn|function|return|in|if|elif|else|for|do|done|while|let|const|true|false|TRUE|FALSE|null|None|\d+)\b/g)) {
          row.append(line.slice(start,m.index),element('span',m[1]?'fd-comment':m[2]?'fd-string':'fd-word',m[0]));
          start=m.index+m[0].length;
          if (--budget<=0) break;
        }
      row.append(line.slice(start),'\n');
      block.append(row);
    }
    return block;
  }
  function textPane(s,v,data,state) {
    const isMarkdown=/\.(md|markdown)$/i.test(s.file.name);
    let rendered=isMarkdown;
    const render=()=>{
      v.body.replaceChildren(rendered ? markdown(data.text) : codeLines(data.text));
    };
    const tools=bar(small('从 '+byteSize(data.offset)+' 起 · '+byteSize(data.next-data.offset)),copyControl(data.text,'复制此页'));
    if (isMarkdown) {
      const toggle=act('查看源码','file',()=>{
        rendered=!rendered;
        toggle.querySelector('span').textContent=rendered?'查看源码':'阅读';
        render();
      });
      tools.prepend(toggle);
    }
    v.body.before(tools);
    render();
    paging(s,v,data,state);
  }
  function logPane(s,v,data) {
    let follow=false, loading=false, pos=-1, matches=[], query='', raw=data.text, deferred=0;
    const log=element('pre','fd-log','');
    const next=tool('下一个匹配','down',()=>jump(1));
    const prev=tool('上一个匹配','prev',()=>jump(-1));
    const info=small('');
    function jump(n) {
      if (!matches.length) return;
      matches[pos]?.classList.remove('fd-match');
      pos=(pos+n+matches.length)%matches.length;
      matches[pos].classList.add('fd-match');
      matches[pos].scrollIntoView({block:'center'});
      info.textContent=(pos+1)+' / '+matches.length;
    }
    function render() {
      const lines=raw.split('\n').slice(-2000);
      matches=[];
      pos=-1;
      log.replaceChildren();
      lines.forEach(line=>{
        const item=element('span',/\b(WARN|WARNING|ERROR|FATAL)\b/i.test(line)?'fd-alert':'',line+'\n');
        if (query && line.toLowerCase().includes(query)) {item.classList.add('fd-found');matches.push(item);}
        log.append(item);
      });
      next.disabled=prev.disabled=!matches.length;
      info.textContent=query?matches.length+' 处':(data.offset && lines.length<=201?'最近 '+(lines.length-Number(!lines.at(-1)))+' 行':'已加载 '+lines.length+' 行');
      if (query && matches.length) jump(1);
    }
    const start=act('跟随','down',()=>setFollow(!follow),'fd-soft');
    const update=act('刷新','refresh',()=>append(false));
    const find=textSearch('查找已加载的行',text=>{ query=text; setFollow(false); render(); });
    const toolbar=bar(info,copyControl(raw,'复制本段'),update,start);
    function setFollow(on) {
      clearTimeout(s.logTimer);
      follow=on;
      current(start,on);
      start.querySelector('span').textContent=follow?'暂停':deferred?deferred+' 行新内容':'跟随';
      if (on) {
        deferred=0;
        query='';
        find.querySelector('input').value='';
        render();
        v.body.scrollTop=v.body.scrollHeight;
        append(true);
      }
    }
    async function append(auto) {
      if (!v.valid() || loading || document.hidden) return;
      loading=true;
      update.disabled=true;
      try {
        const response=await v.rpc({op:'preview',id:s.file.id,offset:data.next,cursor:data.cursor});
        if (!v.valid()) return;
        data=response;
        s.file=data.item;
        if (data.text) {
          raw=(raw+data.text).slice(-262144);
          const y=v.body.scrollTop;
          render();
          toolbar.children[1].replaceWith(copyControl(raw,'复制本段'));
          if (follow || !auto) v.body.scrollTop=v.body.scrollHeight;
          else {
            v.body.scrollTop=y;
            deferred+=Math.max(1,data.text.split('\n').length-1);
            setFollow(false);
          }
        }
      } catch (e) {
        if (!v.valid()) return;
        setFollow(false);
        v.fail(e,()=>preview(s,{...s.file,version:undefined}));
      } finally {
        loading=false;
        update.disabled=false;
        if (follow && v.valid()) s.logTimer=setTimeout(()=>append(true),3000);
      }
    }
    v.body.classList.add('fd-log-area');
    v.body.before(bar(find,prev,next),toolbar);
    v.body.append(log);
    render();
    v.body.scrollTop=v.body.scrollHeight;
    v.body.onscroll=()=> {
      if (follow && v.body.scrollHeight-v.body.scrollTop-v.body.clientHeight>42) setFollow(false);
    };
    document.addEventListener('visibilitychange',()=>{
      clearTimeout(s.logTimer);
      if (!document.hidden && follow) append(true);
    },{signal:v.signal});
  }
  function update() {
    if (!active) return;
    if (!$('panel').hidden || (document.body.classList.contains('fd-beside') &&
        (!thread?.info || !sameProject(thread.info,active.row) ||
        (active.row.session && !sameChat(active.row,thread.info))))) close();
    else sideLayout();
  }
  desk.addEventListener('cancel',event=>{
    event.preventDefault();
    if (active) active.back();
  });
  window.addEventListener('keydown',e=>{
    if (!active || gate || fullscreen || e.isComposing || e.defaultPrevented ||
        document.querySelector('dialog[open]:not(#appFiles):modal') && !active.parent) return;
    if (e.key==='Escape' && !e.target.closest('input,textarea,select,[contenteditable]')) {
      e.preventDefault();
      active.back();
    } else if (!active.parent && (e.ctrlKey || e.metaKey) && e.key.toLowerCase()==='k' &&
        switchKeys!=='off' && e.shiftKey===(switchKeys==='shift-k')) {
      e.preventDefault();
      close();
      switcher(true);
    }
  });
  desk.ondragover=e=>{
    if (e.dataTransfer.types.includes('Files')) {
      e.preventDefault();
      desk.classList.add('fd-drag');
    }
  };
  desk.ondragleave=e=>{ if (!desk.contains(e.relatedTarget)) desk.classList.remove('fd-drag'); };
  desk.ondrop=e=>{
    e.preventDefault();
    desk.classList.remove('fd-drag');
    if (!active?.namespace || active.transfer?.pending) return;
    if (e.dataTransfer.files.length!==1) {
      active.center.querySelector('.fd-status').textContent='每次只能上传一个文件。';
      return;
    }
    uploadForm(active,e.dataTransfer.files[0]);
  };
  // Drop visible previews and file listings on a fresh denial after resuming.
  document.addEventListener('visibilitychange',async () => {
    const s = active;
    if (!s?.namespace || document.hidden || s.transfer?.pending) return;
    try {
      const status = await fileRPC(s.row,{op:'status'},{signal:s.lifetime.signal});
      if (!currentDesk(s)) return;
      if (status.epoch!==s.grant.epoch || status.peer!==s.grant.peer) throw new Error('文件授权已改变。');
    } catch (e) {
      if (!currentDesk(s)) return;
      reset();
      if (typeof refreshTurnFiles==='function') refreshTurnFiles();
      show('暂时无法核对文件权限，已关闭预览。请重新连接。');
    }
  });
  window.addEventListener('resize',update);
  window.addEventListener('hashchange',close);
  $('threadFiles').onclick=()=> {
    if (active) close();
    else if (thread?.info) open(thread.info,{items:currentTurnFiles(thread.info)});
  };
  return {open,close,reset,update,thumb};
})();

// File browser end
const types = {
  stop: ['回合结束', 'Codex 完成一轮回复'],
  permission: ['权限申请', '关闭提醒后仍可在已授权的对话中审批'],
  ask: ['主动提问', '可在通知中心直接回复'],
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
  $('codexQuota').open = false;
  clearQuota();
  $('projectScope').replaceChildren();
  $('projectScope').hidden = true;
  $('pushInventory').open = false;
  checkSeq++;
  versionSeq++;
  $('versions').open = false;
  $('versionRows').replaceChildren();
  $('versionResult').textContent = '';
  $('displayPrefs').open = false;
  $('diagnostics').open = false;
  $('checks').replaceChildren();
  $('checkPush').textContent = '';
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
// Read a snapshot on demand. Do not change the open chat, preferences or any
// approval, and never infer the local project's grants from its notification mode.
let ringTimer, ringSheet;
function drawQuotaRing(nodes, current) {
  clearTimeout(ringTimer);
  const ring = $('quotaRing');
  const live = nodes.filter(n => n.online && n.daemon && n.quota?.kind === 'chatgpt' &&
    n.stamp > current - 45 && n.quota.sampled > current - 150);
  const choices = live.filter(n => !deviceKey || deviceId(n) === deviceKey)
    .sort((a,b) => b.quota.sampled - a.quota.sampled || a.node.localeCompare(b.node));
  const node = choices.find(n => n.quota.primary &&
    (!n.quota.primary.reset || n.quota.primary.reset > current));
  const w = node?.quota.primary;
  if (!w) {
    ring.hidden = true;
    $('quotaInitial').textContent = '';
    $('quotaArc').removeAttribute('stroke-dasharray');
    ring.removeAttribute('aria-label');
    ring.removeAttribute('title');
    ringSheet?.close();
    return;
  }
  ring.classList.toggle('low', w.remaining <= 10);
  $('quotaInitial').textContent = node.quota.initial?.toUpperCase() || 'C';
  $('quotaArc').setAttribute('stroke-dasharray', w.remaining + ' 100');
  ring.setAttribute('aria-label', '查看 Codex 额度，' + quotaPeriod(w.minutes, 'primary') + '剩余 ' + w.remaining + '%');
  ring.hidden = false;
  if (ringSheet?.open) {
    const ordered = [node, ...choices.filter(n => n !== node)];
    $('ringDetails').replaceChildren(...ordered.map(n => quotaCard(n, current)));
  }
  const expiry = Math.min(...choices.flatMap(n => [n.stamp + 45, n.quota.sampled + 150,
    n.quota.primary?.reset, n.quota.secondary?.reset].filter(t => t > current)));
  ringTimer = setTimeout(refreshQuotaRing, Math.ceil((expiry - current) * 1000) + 10);
}
function refreshQuotaRing() {
  if (navigator.onLine === false || !$('offline').hidden || taskClock === null) return drawQuotaRing([],0);
  drawQuotaRing([...bridges.values()].flat(), taskClock + performance.now()/1000);
}
$('quotaRing').onclick = () => {
  refreshQuotaRing();
  if ($('quotaRing').hidden) return;
  const sheet = ringSheet = controlSheet('Codex 额度', 'ring-sheet');
  const head = element('div', 'quota-line', '');
  const close = button('', 'plain', () => sheet.close());
  close.setAttribute('aria-label', '关闭额度详情');
  close.append(icon('close'));
  head.append(element('h3', '', 'Codex 账号与额度'), close);
  $('quotaRing').setAttribute('aria-expanded', 'true');
  const details = element('div', '', '');
  details.id = 'ringDetails';
  sheet.append(head, details);
  document.body.append(sheet);
  sheet.onclose = () => {
    if (ringSheet === sheet) {
      ringSheet = null;
      $('quotaRing').setAttribute('aria-expanded', 'false');
    }
    sheet.remove();
  };
  openControlSheet(sheet, $('quotaRing'));
  refreshQuotaRing();
};
window.addEventListener('offline', () => drawQuotaRing([],0));

let quotaSeq = 0, quotaTimer;
function clearQuota() {
  quotaSeq++;
  clearTimeout(quotaTimer);
  $('quotaRows').replaceChildren();
  $('refreshQuota').disabled = false;
}
function quotaPeriod(minutes, key) {
  if (!minutes) return key === 'primary' ? '主要窗口' : '次要窗口';
  if (minutes === 10080) return '每周';
  if (minutes % 1440 === 0) return minutes / 1440 + ' 天';
  if (minutes % 60 === 0) return minutes / 60 + ' 小时';
  return minutes + ' 分钟';
}
function quotaPlan(q) {
  return q.plan ? 'ChatGPT ' + q.plan[0].toUpperCase() + q.plan.slice(1) : 'ChatGPT';
}
function quotaCard(node, current) {
  const q = node.quota;
  const card = element('section', 'quota-card', '');
  const source = deviceTitle(node) + ' · 节点 ' + node.node;
  const message = !node.online ? '桥接离线' : !node.daemon ? 'Codex 未运行' :
    !q ? '暂无上报。请检查电脑端版本及 V 开关。' :
    q.sampled <= current - 150 ? '快照已过期，请刷新。' :
    q.kind === 'apiKey' ? 'API Key 登录 · 无 ChatGPT 套餐额度' :
    q.kind === 'signedOut' ? 'Codex 未登录' :
    q.kind !== 'chatgpt' ? '暂时无法读取账号' : '';
  if (message) {
    card.append(element('h3', '', source), element('p', 'note', message));
    return card;
  }
  const title = element('div', 'quota-identity', '');
  const name = element('div', '', '');
  name.append(element('h3', '', quotaPlan(q)), element('p', 'note', source));
  const avatar = element('span', 'quota-initial', q.initial?.toUpperCase() || 'C');
  title.append(avatar, name);
  card.append(title);
  for (const key of ['primary', 'secondary']) {
    const w = q[key];
    if (!w) continue;
    const label = quotaPeriod(w.minutes, key) + '限额';
    const row = element('div', 'quota-line', '');
    const expired = w.reset && w.reset <= current;
    const low = !expired && w.remaining <= 10;
    row.append(
      element('span', '', label),
      element('strong', low ? 'low' : '', expired ? '等待更新' : '剩余 ' + w.remaining + '%'),
    );
    card.append(row);
    if (expired) continue;
    const bar = element('progress', '', '');
    bar.setAttribute('aria-label', label + '剩余额度');
    bar.max = 100;
    bar.value = w.remaining;
    if (low) bar.className = 'low';
    card.append(bar, element('div', 'note', w.reset ? stamp(w.reset) + ' 重置' : '未提供重置时间'));
  }
  if (!q.primary && !q.secondary) card.append(element('p', 'note', '暂时无法读取额度'));
  card.append(element('div', 'note quota-time', '采集于 ' + stamp(q.sampled)));
  return card;
}
async function showQuota() {
  clearQuota();
  const seq = quotaSeq, auth = token, rows = $('quotaRows');
  const active = () => quotaSeq === seq && token === auth && $('codexQuota').open;
  $('refreshQuota').disabled = true;
  rows.textContent = '正在读取…';
  try {
    const data = await api('inbox?catalog=1');
    if (!active()) return;
    const nodes = data.bridges || [];
    rows.replaceChildren(...nodes.map(node => quotaCard(node, data.server_now || now())));
    if (!nodes.length) rows.textContent = '暂无电脑节点，请检查桥接连接。';
    quotaTimer = setTimeout(() => {
      if (active()) rows.textContent = '快照已过期，请刷新。';
    }, 90000);
  } catch {
    if (active()) rows.textContent = '读取失败，请检查网络后刷新。';
  } finally {
    if (active()) $('refreshQuota').disabled = false;
  }
}
$('codexQuota').ontoggle = () => {
  if ($('codexQuota').open && token) showQuota();
  else clearQuota();
};
$('refreshQuota').onclick = showQuota;

let versionSeq = 0;
function versionOrder(a, b) {
  const left = a.split('.').map(Number), right = b.split('.').map(Number);
  return left[0] - right[0] || left[1] - right[1] || left[2] - right[2];
}
async function versions(check) {
  const seq = ++versionSeq, auth = token;
  const current = () => seq === versionSeq && token === auth && $('versions').open;
  const rows = $('versionRows'), result = $('versionResult'), commands = $('updateCommands');
  $('stableCheck').disabled = true;
  if (!check) rows.textContent = '正在读取版本…';
  result.textContent = check ? '正在查询稳定版…' : '';
  commands.replaceChildren();
  try {
    const data = await api('inbox?catalog=1');
    if (!current()) return;
    const nodes = data.bridges || [];
    rows.replaceChildren(deviceRow('云端服务', 'v' + data.version));
    if (!nodes.length) rows.append(deviceRow('电脑端', '没有最近上报的桥接，请在电脑上查看版本。'));
    for (const item of nodes) {
      const version = item.version;
      const status = !version ? '未上报版本，请在电脑上检查' :
        'v' + version + (version === data.version ? ' · 与云端一致' : ' · 与云端版本不同');
      rows.append(deviceRow(item.source + ' · ' + item.node, (item.online ? '在线 · ' : '上次上报 · ') + status));
    }
    if (versionOrder(data.version, '0.14.0') >= 0 &&
        nodes.some(item => !item.version || versionOrder(item.version,'0.14.0') < 0))
      rows.append(note('检测到旧版或未报告版本的电脑。连接运行中的回合，请先将电脑端升级到 v0.14.0。'));
    const command = (label, cmd) => {
      const row = deviceRow(label, cmd);
      row.append(copyControl(cmd));
      commands.append(row);
    };
    if (nodes.some(n => n.version && versionOrder(n.version, '0.9.9') >= 0))
      command('电脑端 · v0.9.9 起', 'anc update');
    if (!nodes.length || nodes.some(n => !n.version || versionOrder(n.version, '0.9.9') < 0))
      command('电脑端 · 通用命令', '~/.local/bin/agentnote-client update');
    command('云端服务', 'sudo /usr/local/bin/agentnote update');
    if (!check) return;
    const { stable } = await api('preferences', { action: 'check_version' });
    if (!current()) return;
    const older = nodes.filter(n => n.version && versionOrder(stable, n.version) > 0).length;
    const cloud = versionOrder(stable, data.version);
    result.textContent = '稳定版 v' + stable + ' · ' +
      (cloud > 0 ? '云端可更新' : cloud < 0 ? '云端版本更高' : '云端已是稳定版') +
      (older ? ' · ' + older + ' 个电脑节点可更新' : '');
  } catch {
    if (!current()) return;
    if (!commands.children.length) rows.textContent = '暂时无法获取本机版本。';
    result.textContent = '暂时无法查询，请稍后重试或查看版本记录。';
  } finally {
    if (current()) $('stableCheck').disabled = false;
  }
}
$('versions').ontoggle = () => {
  if ($('versions').open && token) versions(false);
  else versionSeq++;
};
$('stableCheck').onclick = () => versions(true);

let checkSeq = 0;
async function diagnose() {
  const seq = ++checkSeq, auth = token;
  const checks = $('checks');
  const current = () => token === auth && seq === checkSeq && $('diagnostics').open;
  $('recheck').disabled = true;
  $('checkPush').textContent = '';
  checks.textContent = '正在检查…';
  try {
    await pushState().catch(() => {});
    const data = await api('inbox?catalog=1');
    if (!current()) return;
    checks.replaceChildren(deviceRow('云端服务', '已连接 · ' + stamp(data.server_now || now())));
    const devices = groupBy(data.bridges || [], deviceId);
    if (!devices.size)
      checks.append(deviceRow('电脑桥接', '尚无节点上报。请在原电脑检查 Bridge 是否运行。'));
    for (const nodes of devices.values()) {
      const reports = nodes.map((n) => '节点 ' + n.node + ' · ' +
        (n.version ? 'v' + n.version : '版本未上报') + ' · 上次心跳 ' + stamp(n.stamp) + ' · ' +
        (n.online ? n.daemon ? '桥接在线，Codex 运行中' : '桥接在线，Codex 按需启动'
          : '桥接离线，请检查电脑桥接服务'));
      checks.append(deviceRow(deviceTitle(nodes[0]), reports.join('\n')));
    }
    const tasks = (data.catalog || []).filter((r) => taskGroup(r) === 'approval' && r.approval_status !== 'decided');
    const active = tasks.filter((r) => r.approval_status === 'waiting').length;
    let summary = tasks.length
      ? tasks.length + ' 个对话等待审批。' + (active ? active + ' 个可在对话中核对。' : '')
      : '暂无待审批任务。';
    if (!active) summary += '在项目目录运行 anc manage 查看手机审批授权，用 /hooks 核对信任状态。';
    checks.append(deviceRow('手机审批', summary));
    if (base) {
      const setting = '默认' + modes[base.levels.permission];
      checks.append(deviceRow('权限申请提醒', [setting, muted(base), '另受项目规则影响'].filter(Boolean).join(' · ')));
    }
    const last = pushInventory
      ? lastLocalPush?.category === 'permission' && { at: lastLocalPush.last_at, status: lastLocalPush.status }
      : data.approval_delivery;
    if (last) {
      const status = { accepted: '推送服务已接收，请在本机确认送达', failed: '提交失败，请测试本机推送', unavailable: '推送不可用' };
      checks.append(deviceRow('本机最近一次审批推送', stamp(last.at) + ' · ' + (status[last.status] || '状态未知')));
    }
    $('checkPush').textContent = $('pushInfo').textContent;
    if (!$('repairPush').hidden) checks.append(deviceRow('订阅需修复', '点「查看本机推送」前往修复。'));
  } catch (e) {
    if (!current()) return;
    if (e.status === 401) return clearLogin();
    checks.textContent = navigator.onLine === false
      ? '本机网络不可用。请恢复连接后重试。'
      : '云端请求失败，电脑与审批状态暂时无法确认。请检查网络及云端服务。';
  } finally {
    if (current()) $('recheck').disabled = false;
  }
}
$('diagnostics').ontoggle = () => {
  // Subscription repairs share one set of controls and the same browser state.
  const open = $('diagnostics').open;
  $(open ? 'diagnostics' : 'notificationPrefs').querySelector('.settings-page').append($('browserPush'));
  if (open && token) diagnose();
};
$('recheck').onclick = diagnose;
$('checkSubscription').onclick = () => $('device').scrollIntoView({ block: 'center' });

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
      invite ? '新用户有独立的通知中心与设置。' : '绑定到当前账户，共用通知中心。配对码只供本人使用。',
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
  $('previewHint').textContent = mobileDraft.preview === 'summary'
    ? '锁屏会显示设备、项目、对话名称和本轮总结。请先开启全文同步，并将「回合结束」设为推送。'
    : '旁人也可能在锁屏上看到消息标题。';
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
function showProjectScope() {
  const scope = $('projectScope');
  scope.hidden = true;
  scope.replaceChildren();
  // Only report capabilities listed in the last catalog for this exact sender
  // and project. A notification preference is never a local Codex grant.
  const row = thread?.info || (directory && projectKey && !$('search').value.trim() &&
    [...(catalog || []), ...createProjects, ...historyProjects]
      .find(r => deviceId(r) === deviceKey && r.project === projectKey));
  if (!row?.project || !$('offline').hidden || navigator.onLine === false) return;
  const create = createGrant(row);
  const history = historyProjects.find(r => sameProject(r, row));
  const reported = [];
  if (create) reported.push('新建对话（' + (create.access === 'workspace' ? '可写入工作区' : '只读') + '）');
  if (history) reported.push('查找历史对话');
  if (history?.prompts) reported.push('导入历史提问');
  scope.append(
    element('h3', '', '当前项目 · ' + projectPath(row)),
    element('p', 'note', reported.length ? '上次同步的授权包括' + reported.join('、') + '。' : '暂无项目授权信息。'),
    element('p', 'note', '在电脑的项目目录运行 anc manage 查看或修改授权。'),
  );
  scope.hidden = false;
}
$('mobile').ontoggle = () => {
  if (!$('mobile').open || !token) return;
  showProjectScope();
  if (!mobileBase) mobileSettings(false);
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
  const notificationsChanged = dirty(), mobileChanged = mobileDirty();
  const changed = notificationsChanged || mobileChanged;
  const busy = saving || (mobileBusy && mobileChanged);
  $('save').disabled = !changed || busy;
  $('save').textContent = busy ? '保存中' : changed ? '保存' : '已保存';
  $('panel').classList.toggle('changed', changed);
  $('mobileChanged').hidden = !mobileChanged;
  $('notificationsChanged').hidden = !notificationsChanged;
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
    t > now() ? '暂停至' + until(t) + '。到时恢复原设置。' : '暂停期间保留通知中心消息。';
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
const settingsWide = matchMedia('(min-width: 800px)');
const settingsEntries = document.querySelectorAll('#settingsIndex > details');
function selectSettings(entry) {
  // Keep a single active page on older browsers without grouped details.
  for (const other of settingsEntries) other.open = other === entry;
  if (entry) entry.querySelector('.settings-page').scrollTop = 0;
}
for (const entry of settingsEntries) {
  entry.querySelector('summary').onclick = event => {
    event.preventDefault();
    if (accountBusy) return show('正在更新账户，请稍候。');
    const next = entry.open ? (settingsWide.matches ? $('notificationPrefs') : null) : entry;
    selectSettings(next);
    if (next && !settingsWide.matches) next.scrollIntoView({ block: 'start' });
  };
}
settingsWide.addEventListener('change', () => {
  if (settingsWide.matches && !$('settingsIndex').querySelector(':scope > details[open]'))
    selectSettings($('notificationPrefs'));
});
$('settings').onclick = $('quickState').onclick = event => {
  oldY = window.scrollY;
  fileDesk.close();
  $('inbox').hidden = true;
  $('panel').hidden = false;
  selectSettings($('notificationPrefs'));
  $('settingsIndex').scrollTop = 0;
  window.scrollTo(0, 0);
  if (event.currentTarget === $('quickState') && !settingsWide.matches)
    $('notificationPrefs').scrollIntoView({ block: 'start' });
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
    if (!token) return;
    if (mobileDirty()) {
      selectSettings($('mobile'));
      $('mobileStatus').scrollIntoView({ block: 'center' });
      return;
    }
  }
  if (!dirty() || saving) return;
  if (
    draft.quiet_enabled &&
    (!draft.quiet_start || !draft.quiet_end || draft.quiet_start === draft.quiet_end)
  ) {
    show('请选择两个不同的免打扰时间。');
    if (!$('notificationPrefs').open) selectSettings($('notificationPrefs'));
    $('start').focus();
    return;
  }
  if (
    draft.levels.ask === 'off' &&
    base.levels.ask !== 'off' &&
    !confirm('关闭后，新问题不会存入通知中心，也无法回复。确定关闭？')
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
    selectSettings($('notificationPrefs'));
    $('prefError').scrollIntoView({ block: 'center' });
  } finally {
    saving = $prefs.disabled = false;
    setDirty();
  }
};
setInterval(updateTimers, 15000);
// Never expose a form that can navigate away before its submit handler is ready.
$('startup').hidden = true;
$('login').hidden = false;
if (token) login(true);
else connecting(false);

/*! KaTeX 0.19.5 (dist/katex.min.js) | https://katex.org/
The MIT License (MIT)

Copyright (c) 2013-2020 Khan Academy and other contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
*/
// prettier-ignore
!function(e,t){"object"==typeof exports&&"object"==typeof module?module.exports=t():"function"==typeof define&&define.amd?define([],t):"object"==typeof exports?exports.katex=t():e.katex=t()}("undefined"!=typeof self?self:this,function(){return function(){"use strict";var e={d:function(t,r){for(var n in r)e.o(r,n)&&!e.o(t,n)&&Object.defineProperty(t,n,{enumerable:!0,get:r[n]})},o:function(e,t){return Object.prototype.hasOwnProperty.call(e,t)}},t={};e.d(t,{default:function(){return go}});class r extends Error{constructor(e,t){let n,o,s="KaTeX parse error: "+e;const i=t&&t.loc;if(i&&i.start<=i.end){const e=i.lexer.input;n=i.start,o=i.end,n===e.length?s+=" at end of input: ":s+=" at position "+(n+1)+": ";const t=e.slice(n,o).replace(/[^]/g,"$&\u0332");let r,l;r=n>15?"\u2026"+e.slice(n-15,n):e.slice(0,n),l=o+15<e.length?e.slice(o,o+15)+"\u2026":e.slice(o),s+=r+t+l}super(s),this.name="ParseError",this.position=void 0,this.length=void 0,this.rawMessage=void 0,Object.setPrototypeOf(this,r.prototype),this.position=n,null!=n&&null!=o&&(this.length=o-n),this.rawMessage=e}}var n=r;const o=/([A-Z])/g,s=e=>e.replace(o,"-$1").toLowerCase(),i={"&":"&amp;",">":"&gt;","<":"&lt;",'"':"&quot;","'":"&#x27;"},l=/[&><"']/g,a=e=>String(e).replace(l,e=>i[e]),c=e=>"ordgroup"===e.type||"color"===e.type?1===e.body.length?c(e.body[0]):e:"font"===e.type?c(e.body):e,h=new Set(["mathord","textord","atom"]),m=e=>h.has(c(e).type),u={displayMode:{type:"boolean",description:"Render math in display mode, which puts the math in display style (so \\int and \\sum are large, for example), and centers the math on the page on its own line.",cli:"-d, --display-mode"},output:{type:{enum:["htmlAndMathml","html","mathml"]},description:"Determines the markup language of the output.",cli:"-F, --format <type>"},leqno:{type:"boolean",description:"Render display math in leqno style (left-justified tags)."},fleqn:{type:"boolean",description:"Render display math flush left."},throwOnError:{type:"boolean",default:!0,cli:"-t, --no-throw-on-error",cliDescription:"Render errors (in the color given by --error-color) instead of throwing a ParseError exception when encountering an error."},errorColor:{type:"string",default:"#cc0000",cli:"-c, --error-color <color>",cliDescription:"A color string given in the format 'rgb' or 'rrggbb' (no #). This option determines the color of errors rendered by the -t option.",cliProcessor:e=>"#"+e},macros:{type:"object",cli:"-m, --macro <def>",cliDescription:"Define custom macro of the form '\\foo:expansion' (use multiple -m arguments for multiple macros).",cliDefault:[],cliProcessor:(e,t)=>(t.push(e),t)},minRuleThickness:{type:"number",description:"Specifies a minimum thickness, in ems, for fraction lines, `\\sqrt` top lines, `{array}` vertical lines, `\\hline`, `\\hdashline`, `\\underline`, `\\overline`, and the borders of `\\fbox`, `\\boxed`, and `\\fcolorbox`.",processor:e=>Math.max(0,e),cli:"--min-rule-thickness <size>",cliProcessor:parseFloat},colorIsTextColor:{type:"boolean",description:"Makes \\color behave like LaTeX's 2-argument \\textcolor, instead of LaTeX's one-argument \\color mode change.",cli:"-b, --color-is-text-color"},strict:{type:[{enum:["warn","ignore","error"]},"boolean","function"],description:"Turn on strict / LaTeX faithfulness mode, which throws an error if the input uses features that are not supported by LaTeX.",cli:"-S, --strict",cliDefault:!1},trust:{type:["boolean","function"],description:"Trust the input, enabling all HTML features such as \\url.",cli:"-T, --trust"},maxSize:{type:"number",default:1/0,description:"If non-zero, all user-specified sizes, e.g. in \\rule{500em}{500em}, will be capped to maxSize ems. Otherwise, elements and spaces can be arbitrarily large",processor:e=>Math.max(0,e),cli:"-s, --max-size <n>",cliProcessor:parseInt},maxExpand:{type:"number",default:1e3,description:"Limit the number of macro expansions to the specified number, to prevent e.g. infinite macro loops. If set to Infinity, the macro expander will try to fully expand as in LaTeX.",processor:e=>Math.max(0,e),cli:"-e, --max-expand <n>",cliProcessor:e=>"Infinity"===e?1/0:parseInt(e)},globalGroup:{type:"boolean",cli:!1}};function p(e){if(Object.prototype.hasOwnProperty.call(e,"default")&&void 0!==e.default)return e.default;return function(e){if("string"!=typeof e)return e.enum[0];switch(e){case"boolean":return!1;case"string":return"";case"number":return 0;case"object":return{};default:throw new Error("Unexpected schema type; settings must declare an explicit default.")}}(Array.isArray(e.type)?e.type[0]:e.type)}function d(e,t,r,n){const o=Object.prototype.hasOwnProperty.call(r,t)?r[t]:void 0,s=Object.prototype.hasOwnProperty.call(n,"processor")?n.processor:void 0;e[t]=void 0!==o?s?s(o):o:p(n)}class g{constructor(e){void 0===e&&(e={}),this.displayMode=void 0,this.output=void 0,this.leqno=void 0,this.fleqn=void 0,this.throwOnError=void 0,this.errorColor=void 0,this.macros=void 0,this.minRuleThickness=void 0,this.colorIsTextColor=void 0,this.strict=void 0,this.trust=void 0,this.maxSize=void 0,this.maxExpand=void 0,this.globalGroup=void 0,e=e||{};for(const t of Object.keys(u)){const r=u[t];r&&d(this,t,e,r)}}isTrusted(e){if("url"in e&&e.url&&!e.protocol){const t=(e=>{const t=/^[\x00-\x20]*([^\\/#?]*?)(:|&#0*58|&#x0*3a|&colon)/i.exec(e);return t?":"!==t[2]?null:/^[a-zA-Z][a-zA-Z0-9+\-.]*$/.test(t[1])?t[1].toLowerCase():null:"_relative"})(e.url);if(null==t)return!1;e.protocol=t}const t="function"==typeof this.trust?this.trust(e):this.trust;return Boolean(t)}}class f{constructor(e,t,r){this.id=void 0,this.size=void 0,this.cramped=void 0,this.id=e,this.size=t,this.cramped=r}sup(){return b[y[this.id]]}sub(){return b[x[this.id]]}fracNum(){return b[w[this.id]]}fracDen(){return b[v[this.id]]}cramp(){return b[k[this.id]]}text(){return b[z[this.id]]}isTight(){return this.size>=2}}const b=[new f(0,0,!1),new f(1,0,!0),new f(2,1,!1),new f(3,1,!0),new f(4,2,!1),new f(5,2,!0),new f(6,3,!1),new f(7,3,!0)],y=[4,5,4,5,6,7,6,7],x=[5,5,5,5,7,7,7,7],w=[2,3,4,5,6,7,6,7],v=[3,3,5,5,7,7,7,7],k=[1,1,3,3,5,5,7,7],z=[0,1,2,3,2,3,2,3];var S={DISPLAY:b[0],TEXT:b[2],SCRIPT:b[4],SCRIPTSCRIPT:b[6]};const M=[{name:"latin",blocks:[[256,591],[768,879]]},{name:"cyrillic",blocks:[[1024,1279]]},{name:"armenian",blocks:[[1328,1423]]},{name:"brahmic",blocks:[[2304,4255]]},{name:"georgian",blocks:[[4256,4351]]},{name:"cjk",blocks:[[12288,12543],[19968,40879],[65280,65376]]},{name:"hangul",blocks:[[44032,55215]]}];const A=[];function T(e){for(let t=0;t<A.length;t+=2)if(e>=A[t]&&e<=A[t+1])return!0;return!1}M.forEach(e=>e.blocks.forEach(e=>A.push(...e)));const C=e=>e+" "+e,B=80,q={doubleleftarrow:"M262 157\nl10-10c34-36 62.7-77 86-123 3.3-8 5-13.3 5-16 0-5.3-6.7-8-20-8-7.3\n 0-12.2.5-14.5 1.5-2.3 1-4.8 4.5-7.5 10.5-49.3 97.3-121.7 169.3-217 216-28\n 14-57.3 25-88 33-6.7 2-11 3.8-13 5.5-2 1.7-3 4.2-3 7.5s1 5.8 3 7.5\nc2 1.7 6.3 3.5 13 5.5 68 17.3 128.2 47.8 180.5 91.5 52.3 43.7 93.8 96.2 124.5\n 157.5 9.3 8 15.3 12.3 18 13h6c12-.7 18-4 18-10 0-2-1.7-7-5-15-23.3-46-52-87\n-86-123l-10-10h399738v-40H218c328 0 0 0 0 0l-10-8c-26.7-20-65.7-43-117-69 2.7\n-2 6-3.7 10-5 36.7-16 72.3-37.3 107-64l10-8h399782v-40z\nm8 0v40h399730v-40zm0 194v40h399730v-40z",doublerightarrow:"M399738 392l\n-10 10c-34 36-62.7 77-86 123-3.3 8-5 13.3-5 16 0 5.3 6.7 8 20 8 7.3 0 12.2-.5\n 14.5-1.5 2.3-1 4.8-4.5 7.5-10.5 49.3-97.3 121.7-169.3 217-216 28-14 57.3-25 88\n-33 6.7-2 11-3.8 13-5.5 2-1.7 3-4.2 3-7.5s-1-5.8-3-7.5c-2-1.7-6.3-3.5-13-5.5-68\n-17.3-128.2-47.8-180.5-91.5-52.3-43.7-93.8-96.2-124.5-157.5-9.3-8-15.3-12.3-18\n-13h-6c-12 .7-18 4-18 10 0 2 1.7 7 5 15 23.3 46 52 87 86 123l10 10H0v40h399782\nc-328 0 0 0 0 0l10 8c26.7 20 65.7 43 117 69-2.7 2-6 3.7-10 5-36.7 16-72.3 37.3\n-107 64l-10 8H0v40zM0 157v40h399730v-40zm0 194v40h399730v-40z",leftarrow:"M400000 241H110l3-3c68.7-52.7 113.7-120\n 135-202 4-14.7 6-23 6-25 0-7.3-7-11-21-11-8 0-13.2.8-15.5 2.5-2.3 1.7-4.2 5.8\n-5.5 12.5-1.3 4.7-2.7 10.3-4 17-12 48.7-34.8 92-68.5 130S65.3 228.3 18 247\nc-10 4-16 7.7-18 11 0 8.7 6 14.3 18 17 47.3 18.7 87.8 47 121.5 85S196 441.3 208\n 490c.7 2 1.3 5 2 9s1.2 6.7 1.5 8c.3 1.3 1 3.3 2 6s2.2 4.5 3.5 5.5c1.3 1 3.3\n 1.8 6 2.5s6 1 10 1c14 0 21-3.7 21-11 0-2-2-10.3-6-25-20-79.3-65-146.7-135-202\n l-3-3h399890zM100 241v40h399900v-40z",leftbrace:"M6 548l-6-6v-35l6-11c56-104 135.3-181.3 238-232 57.3-28.7 117\n-45 179-50h399577v120H403c-43.3 7-81 15-113 26-100.7 33-179.7 91-237 174-2.7\n 5-6 9-10 13-.7 1-7.3 1-20 1H6z",leftbraceunder:"M0 6l6-6h17c12.688 0 19.313.3 20 1 4 4 7.313 8.3 10 13\n 35.313 51.3 80.813 93.8 136.5 127.5 55.688 33.7 117.188 55.8 184.5 66.5.688\n 0 2 .3 4 1 18.688 2.7 76 4.3 172 5h399450v120H429l-6-1c-124.688-8-235-61.7\n-331-161C60.687 138.7 32.312 99.3 7 54L0 41V6z",leftgroup:"M400000 80\nH435C64 80 168.3 229.4 21 260c-5.9 1.2-18 0-18 0-2 0-3-1-3-3v-38C76 61 257 0\n 435 0h399565z",leftgroupunder:"M400000 262\nH435C64 262 168.3 112.6 21 82c-5.9-1.2-18 0-18 0-2 0-3 1-3 3v38c76 158 257 219\n 435 219h399565z",leftharpoon:"M0 267c.7 5.3 3 10 7 14h399993v-40H93c3.3\n-3.3 10.2-9.5 20.5-18.5s17.8-15.8 22.5-20.5c50.7-52 88-110.3 112-175 4-11.3 5\n-18.3 3-21-1.3-4-7.3-6-18-6-8 0-13 .7-15 2s-4.7 6.7-8 16c-42 98.7-107.3 174.7\n-196 228-6.7 4.7-10.7 8-12 10-1.3 2-2 5.7-2 11zm100-26v40h399900v-40z",leftharpoonplus:"M0 267c.7 5.3 3 10 7 14h399993v-40H93c3.3-3.3 10.2-9.5\n 20.5-18.5s17.8-15.8 22.5-20.5c50.7-52 88-110.3 112-175 4-11.3 5-18.3 3-21-1.3\n-4-7.3-6-18-6-8 0-13 .7-15 2s-4.7 6.7-8 16c-42 98.7-107.3 174.7-196 228-6.7 4.7\n-10.7 8-12 10-1.3 2-2 5.7-2 11zm100-26v40h399900v-40zM0 435v40h400000v-40z\nm0 0v40h400000v-40z",leftharpoondown:"M7 241c-4 4-6.333 8.667-7 14 0 5.333.667 9 2 11s5.333\n 5.333 12 10c90.667 54 156 130 196 228 3.333 10.667 6.333 16.333 9 17 2 .667 5\n 1 9 1h5c10.667 0 16.667-2 18-6 2-2.667 1-9.667-3-21-32-87.333-82.667-157.667\n-152-211l-3-3h399907v-40zM93 281 H400000 v-40L7 241z",leftharpoondownplus:"M7 435c-4 4-6.3 8.7-7 14 0 5.3.7 9 2 11s5.3 5.3 12\n 10c90.7 54 156 130 196 228 3.3 10.7 6.3 16.3 9 17 2 .7 5 1 9 1h5c10.7 0 16.7\n-2 18-6 2-2.7 1-9.7-3-21-32-87.3-82.7-157.7-152-211l-3-3h399907v-40H7zm93 0\nv40h399900v-40zM0 241v40h399900v-40zm0 0v40h399900v-40z",lefthook:"M400000 281 H103s-33-11.2-61-33.5S0 197.3 0 164s14.2-61.2 42.5\n-83.5C70.8 58.2 104 47 142 47 c16.7 0 25 6.7 25 20 0 12-8.7 18.7-26 20-40 3.3\n-68.7 15.7-86 37-10 12-15 25.3-15 40 0 22.7 9.8 40.7 29.5 54 19.7 13.3 43.5 21\n 71.5 23h399859zM103 281v-40h399897v40z",leftlinesegment:C("M40 281 V428 H0 V94 H40 V241 H400000 v40z"),leftbracketunder:C("M0 0 h120 V290 H399995 v120 H0z"),leftbracketover:C("M0 440 h120 V150 H399995 v-120 H0z"),leftmapsto:C("M40 281 V448H0V74H40V241H400000v40z"),leftToFrom:"M0 147h400000v40H0zm0 214c68 40 115.7 95.7 143 167h22c15.3 0 23\n-.3 23-1 0-1.3-5.3-13.7-16-37-18-35.3-41.3-69-70-101l-7-8h399905v-40H95l7-8\nc28.7-32 52-65.7 70-101 10.7-23.3 16-35.7 16-37 0-.7-7.7-1-23-1h-22C115.7 265.3\n 68 321 0 361zm0-174v-40h399900v40zm100 154v40h399900v-40z",longequal:C("M0 50 h400000 v40H0z m0 194h40000v40H0z"),midbrace:"M200428 334\nc-100.7-8.3-195.3-44-280-108-55.3-42-101.7-93-139-153l-9-14c-2.7 4-5.7 8.7-9 14\n-53.3 86.7-123.7 153-211 199-66.7 36-137.3 56.3-212 62H0V214h199568c178.3-11.7\n 311.7-78.3 403-201 6-8 9.7-12 11-12 .7-.7 6.7-1 18-1s17.3.3 18 1c1.3 0 5 4 11\n 12 44.7 59.3 101.3 106.3 170 141s145.3 54.3 229 60h199572v120z",midbraceunder:"M199572 214\nc100.7 8.3 195.3 44 280 108 55.3 42 101.7 93 139 153l9 14c2.7-4 5.7-8.7 9-14\n 53.3-86.7 123.7-153 211-199 66.7-36 137.3-56.3 212-62h199568v120H200432c-178.3\n 11.7-311.7 78.3-403 201-6 8-9.7 12-11 12-.7.7-6.7 1-18 1s-17.3-.3-18-1c-1.3 0\n-5-4-11-12-44.7-59.3-101.3-106.3-170-141s-145.3-54.3-229-60H0V214z",oiintSize1:"M512.6 71.6c272.6 0 320.3 106.8 320.3 178.2 0 70.8-47.7 177.6\n-320.3 177.6S193.1 320.6 193.1 249.8c0-71.4 46.9-178.2 319.5-178.2z\nm368.1 178.2c0-86.4-60.9-215.4-368.1-215.4-306.4 0-367.3 129-367.3 215.4 0 85.8\n60.9 214.8 367.3 214.8 307.2 0 368.1-129 368.1-214.8z",oiintSize2:"M757.8 100.1c384.7 0 451.1 137.6 451.1 230 0 91.3-66.4 228.8\n-451.1 228.8-386.3 0-452.7-137.5-452.7-228.8 0-92.4 66.4-230 452.7-230z\nm502.4 230c0-111.2-82.4-277.2-502.4-277.2s-504 166-504 277.2\nc0 110 84 276 504 276s502.4-166 502.4-276z",oiiintSize1:"M681.4 71.6c408.9 0 480.5 106.8 480.5 178.2 0 70.8-71.6 177.6\n-480.5 177.6S202.1 320.6 202.1 249.8c0-71.4 70.5-178.2 479.3-178.2z\nm525.8 178.2c0-86.4-86.8-215.4-525.7-215.4-437.9 0-524.7 129-524.7 215.4 0\n85.8 86.8 214.8 524.7 214.8 438.9 0 525.7-129 525.7-214.8z",oiiintSize2:"M1021.2 53c603.6 0 707.8 165.8 707.8 277.2 0 110-104.2 275.8\n-707.8 275.8-606 0-710.2-165.8-710.2-275.8C311 218.8 415.2 53 1021.2 53z\nm770.4 277.1c0-131.2-126.4-327.6-770.5-327.6S248.4 198.9 248.4 330.1\nc0 130 128.8 326.4 772.7 326.4s770.5-196.4 770.5-326.4z",rightarrow:"M0 241v40h399891c-47.3 35.3-84 78-110 128\n-16.7 32-27.7 63.7-33 95 0 1.3-.2 2.7-.5 4-.3 1.3-.5 2.3-.5 3 0 7.3 6.7 11 20\n 11 8 0 13.2-.8 15.5-2.5 2.3-1.7 4.2-5.5 5.5-11.5 2-13.3 5.7-27 11-41 14.7-44.7\n 39-84.5 73-119.5s73.7-60.2 119-75.5c6-2 9-5.7 9-11s-3-9-9-11c-45.3-15.3-85\n-40.5-119-75.5s-58.3-74.8-73-119.5c-4.7-14-8.3-27.3-11-40-1.3-6.7-3.2-10.8-5.5\n-12.5-2.3-1.7-7.5-2.5-15.5-2.5-14 0-21 3.7-21 11 0 2 2 10.3 6 25 20.7 83.3 67\n 151.7 139 205zm0 0v40h399900v-40z",rightbrace:"M400000 542l\n-6 6h-17c-12.7 0-19.3-.3-20-1-4-4-7.3-8.3-10-13-35.3-51.3-80.8-93.8-136.5-127.5\ns-117.2-55.8-184.5-66.5c-.7 0-2-.3-4-1-18.7-2.7-76-4.3-172-5H0V214h399571l6 1\nc124.7 8 235 61.7 331 161 31.3 33.3 59.7 72.7 85 118l7 13v35z",rightbraceunder:"M399994 0l6 6v35l-6 11c-56 104-135.3 181.3-238 232-57.3\n 28.7-117 45-179 50H-300V214h399897c43.3-7 81-15 113-26 100.7-33 179.7-91 237\n-174 2.7-5 6-9 10-13 .7-1 7.3-1 20-1h17z",rightgroup:"M0 80h399565c371 0 266.7 149.4 414 180 5.9 1.2 18 0 18 0 2 0\n 3-1 3-3v-38c-76-158-257-219-435-219H0z",rightgroupunder:"M0 262h399565c371 0 266.7-149.4 414-180 5.9-1.2 18 0 18\n 0 2 0 3 1 3 3v38c-76 158-257 219-435 219H0z",rightharpoon:"M0 241v40h399993c4.7-4.7 7-9.3 7-14 0-9.3\n-3.7-15.3-11-18-92.7-56.7-159-133.7-199-231-3.3-9.3-6-14.7-8-16-2-1.3-7-2-15-2\n-10.7 0-16.7 2-18 6-2 2.7-1 9.7 3 21 15.3 42 36.7 81.8 64 119.5 27.3 37.7 58\n 69.2 92 94.5zm0 0v40h399900v-40z",rightharpoonplus:"M0 241v40h399993c4.7-4.7 7-9.3 7-14 0-9.3-3.7-15.3-11\n-18-92.7-56.7-159-133.7-199-231-3.3-9.3-6-14.7-8-16-2-1.3-7-2-15-2-10.7 0-16.7\n 2-18 6-2 2.7-1 9.7 3 21 15.3 42 36.7 81.8 64 119.5 27.3 37.7 58 69.2 92 94.5z\nm0 0v40h399900v-40z m100 194v40h399900v-40zm0 0v40h399900v-40z",rightharpoondown:"M399747 511c0 7.3 6.7 11 20 11 8 0 13-.8 15-2.5s4.7-6.8\n 8-15.5c40-94 99.3-166.3 178-217 13.3-8 20.3-12.3 21-13 5.3-3.3 8.5-5.8 9.5\n-7.5 1-1.7 1.5-5.2 1.5-10.5s-2.3-10.3-7-15H0v40h399908c-34 25.3-64.7 57-92 95\n-27.3 38-48.7 77.7-64 119-3.3 8.7-5 14-5 16zM0 241v40h399900v-40z",rightharpoondownplus:"M399747 705c0 7.3 6.7 11 20 11 8 0 13-.8\n 15-2.5s4.7-6.8 8-15.5c40-94 99.3-166.3 178-217 13.3-8 20.3-12.3 21-13 5.3-3.3\n 8.5-5.8 9.5-7.5 1-1.7 1.5-5.2 1.5-10.5s-2.3-10.3-7-15H0v40h399908c-34 25.3\n-64.7 57-92 95-27.3 38-48.7 77.7-64 119-3.3 8.7-5 14-5 16zM0 435v40h399900v-40z\nm0-194v40h400000v-40zm0 0v40h400000v-40z",righthook:"M399859 241c-764 0 0 0 0 0 40-3.3 68.7-15.7 86-37 10-12 15-25.3\n 15-40 0-22.7-9.8-40.7-29.5-54-19.7-13.3-43.5-21-71.5-23-17.3-1.3-26-8-26-20 0\n-13.3 8.7-20 26-20 38 0 71 11.2 99 33.5 0 0 7 5.6 21 16.7 14 11.2 21 33.5 21\n 66.8s-14 61.2-42 83.5c-28 22.3-61 33.5-99 33.5L0 241z M0 281v-40h399859v40z",rightlinesegment:C("M399960 241 V94 h40 V428 h-40 V281 H0 v-40z"),rightbracketunder:C("M399995 0 h-120 V290 H0 v120 H400000z"),rightbracketover:C("M399995 440 h-120 V150 H0 v-120 H399995z"),rightToFrom:"M400000 167c-70.7-42-118-97.7-142-167h-23c-15.3 0-23 .3-23\n 1 0 1.3 5.3 13.7 16 37 18 35.3 41.3 69 70 101l7 8H0v40h399905l-7 8c-28.7 32\n-52 65.7-70 101-10.7 23.3-16 35.7-16 37 0 .7 7.7 1 23 1h23c24-69.3 71.3-125 142\n-167z M100 147v40h399900v-40zM0 341v40h399900v-40z",twoheadleftarrow:"M0 167c68 40\n 115.7 95.7 143 167h22c15.3 0 23-.3 23-1 0-1.3-5.3-13.7-16-37-18-35.3-41.3-69\n-70-101l-7-8h125l9 7c50.7 39.3 85 86 103 140h46c0-4.7-6.3-18.7-19-42-18-35.3\n-40-67.3-66-96l-9-9h399716v-40H284l9-9c26-28.7 48-60.7 66-96 12.7-23.333 19\n-37.333 19-42h-46c-18 54-52.3 100.7-103 140l-9 7H95l7-8c28.7-32 52-65.7 70-101\n 10.7-23.333 16-35.7 16-37 0-.7-7.7-1-23-1h-22C115.7 71.3 68 127 0 167z",twoheadrightarrow:"M400000 167\nc-68-40-115.7-95.7-143-167h-22c-15.3 0-23 .3-23 1 0 1.3 5.3 13.7 16 37 18 35.3\n 41.3 69 70 101l7 8h-125l-9-7c-50.7-39.3-85-86-103-140h-46c0 4.7 6.3 18.7 19 42\n 18 35.3 40 67.3 66 96l9 9H0v40h399716l-9 9c-26 28.7-48 60.7-66 96-12.7 23.333\n-19 37.333-19 42h46c18-54 52.3-100.7 103-140l9-7h125l-7 8c-28.7 32-52 65.7-70\n 101-10.7 23.333-16 35.7-16 37 0 .7 7.7 1 23 1h22c27.3-71.3 75-127 143-167z",tilde1:"M200 55.538c-77 0-168 73.953-177 73.953-3 0-7\n-2.175-9-5.437L2 97c-1-2-2-4-2-6 0-4 2-7 5-9l20-12C116 12 171 0 207 0c86 0\n 114 68 191 68 78 0 168-68 177-68 4 0 7 2 9 5l12 19c1 2.175 2 4.35 2 6.525 0\n 4.35-2 7.613-5 9.788l-19 13.05c-92 63.077-116.937 75.308-183 76.128\n-68.267.847-113-73.952-191-73.952z",tilde2:"M344 55.266c-142 0-300.638 81.316-311.5 86.418\n-8.01 3.762-22.5 10.91-23.5 5.562L1 120c-1-2-1-3-1-4 0-5 3-9 8-10l18.4-9C160.9\n 31.9 283 0 358 0c148 0 188 122 331 122s314-97 326-97c4 0 8 2 10 7l7 21.114\nc1 2.14 1 3.21 1 4.28 0 5.347-3 9.626-7 10.696l-22.3 12.622C852.6 158.372 751\n 181.476 676 181.476c-149 0-189-126.21-332-126.21z",tilde3:"M786 59C457 59 32 175.242 13 175.242c-6 0-10-3.457\n-11-10.37L.15 138c-1-7 3-12 10-13l19.2-6.4C378.4 40.7 634.3 0 804.3 0c337 0\n 411.8 157 746.8 157 328 0 754-112 773-112 5 0 10 3 11 9l1 14.075c1 8.066-.697\n 16.595-6.697 17.492l-21.052 7.31c-367.9 98.146-609.15 122.696-778.15 122.696\n -338 0-409-156.573-744-156.573z",tilde4:"M786 58C457 58 32 177.487 13 177.487c-6 0-10-3.345\n-11-10.035L.15 143c-1-7 3-12 10-13l22-6.7C381.2 35 637.15 0 807.15 0c337 0 409\n 177 744 177 328 0 754-127 773-127 5 0 10 3 11 9l1 14.794c1 7.805-3 13.38-9\n 14.495l-20.7 5.574c-366.85 99.79-607.3 139.372-776.3 139.372-338 0-409\n -175.236-744-175.236z",vec:"M377 20c0-5.333 1.833-10 5.5-14S391 0 397 0c4.667 0 8.667 1.667 12 5\n3.333 2.667 6.667 9 10 19 6.667 24.667 20.333 43.667 41 57 7.333 4.667 11\n10.667 11 18 0 6-1 10-3 12s-6.667 5-14 9c-28.667 14.667-53.667 35.667-75 63\n-1.333 1.333-3.167 3.5-5.5 6.5s-4 4.833-5 5.5c-1 .667-2.5 1.333-4.5 2s-4.333 1\n-7 1c-4.667 0-9.167-1.833-13.5-5.5S337 184 337 178c0-12.667 15.667-32.333 47-59\nH213l-171-1c-8.667-6-13-12.333-13-19 0-4.667 4.333-11.333 13-20h359\nc-16-25.333-24-45-24-59z",widehat1:"M529 0h5l519 115c5 1 9 5 9 10 0 1-1 2-1 3l-4 22\nc-1 5-5 9-11 9h-2L532 67 19 159h-2c-5 0-9-4-11-9l-5-22c-1-6 2-12 8-13z",widehat2:"M1181 0h2l1171 176c6 0 10 5 10 11l-2 23c-1 6-5 10\n-11 10h-1L1182 67 15 220h-1c-6 0-10-4-11-10l-2-23c-1-6 4-11 10-11z",widehat3:"M1181 0h2l1171 236c6 0 10 5 10 11l-2 23c-1 6-5 10\n-11 10h-1L1182 67 15 280h-1c-6 0-10-4-11-10l-2-23c-1-6 4-11 10-11z",widehat4:"M1181 0h2l1171 296c6 0 10 5 10 11l-2 23c-1 6-5 10\n-11 10h-1L1182 67 15 340h-1c-6 0-10-4-11-10l-2-23c-1-6 4-11 10-11z",widecheck1:"M529,159h5l519,-115c5,-1,9,-5,9,-10c0,-1,-1,-2,-1,-3l-4,-22c-1,\n-5,-5,-9,-11,-9h-2l-512,92l-513,-92h-2c-5,0,-9,4,-11,9l-5,22c-1,6,2,12,8,13z",widecheck2:"M1181,220h2l1171,-176c6,0,10,-5,10,-11l-2,-23c-1,-6,-5,-10,\n-11,-10h-1l-1168,153l-1167,-153h-1c-6,0,-10,4,-11,10l-2,23c-1,6,4,11,10,11z",widecheck3:"M1181,280h2l1171,-236c6,0,10,-5,10,-11l-2,-23c-1,-6,-5,-10,\n-11,-10h-1l-1168,213l-1167,-213h-1c-6,0,-10,4,-11,10l-2,23c-1,6,4,11,10,11z",widecheck4:"M1181,340h2l1171,-296c6,0,10,-5,10,-11l-2,-23c-1,-6,-5,-10,\n-11,-10h-1l-1168,273l-1167,-273h-1c-6,0,-10,4,-11,10l-2,23c-1,6,4,11,10,11z",baraboveleftarrow:"M400000 620h-399890l3 -3c68.7 -52.7 113.7 -120 135 -202\nc4 -14.7 6 -23 6 -25c0 -7.3 -7 -11 -21 -11c-8 0 -13.2 0.8 -15.5 2.5\nc-2.3 1.7 -4.2 5.8 -5.5 12.5c-1.3 4.7 -2.7 10.3 -4 17c-12 48.7 -34.8 92 -68.5 130\ns-74.2 66.3 -121.5 85c-10 4 -16 7.7 -18 11c0 8.7 6 14.3 18 17c47.3 18.7 87.8 47\n121.5 85s56.5 81.3 68.5 130c0.7 2 1.3 5 2 9s1.2 6.7 1.5 8c0.3 1.3 1 3.3 2 6\ns2.2 4.5 3.5 5.5c1.3 1 3.3 1.8 6 2.5s6 1 10 1c14 0 21 -3.7 21 -11\nc0 -2 -2 -10.3 -6 -25c-20 -79.3 -65 -146.7 -135 -202l-3 -3h399890z\nM100 620v40h399900v-40z M0 241v40h399900v-40zM0 241v40h399900v-40z",rightarrowabovebar:"M0 241v40h399891c-47.3 35.3-84 78-110 128-16.7 32\n-27.7 63.7-33 95 0 1.3-.2 2.7-.5 4-.3 1.3-.5 2.3-.5 3 0 7.3 6.7 11 20 11 8 0\n13.2-.8 15.5-2.5 2.3-1.7 4.2-5.5 5.5-11.5 2-13.3 5.7-27 11-41 14.7-44.7 39\n-84.5 73-119.5s73.7-60.2 119-75.5c6-2 9-5.7 9-11s-3-9-9-11c-45.3-15.3-85-40.5\n-119-75.5s-58.3-74.8-73-119.5c-4.7-14-8.3-27.3-11-40-1.3-6.7-3.2-10.8-5.5\n-12.5-2.3-1.7-7.5-2.5-15.5-2.5-14 0-21 3.7-21 11 0 2 2 10.3 6 25 20.7 83.3 67\n151.7 139 205zm96 379h399894v40H0zm0 0h399904v40H0z",baraboveshortleftharpoon:"M507,435c-4,4,-6.3,8.7,-7,14c0,5.3,0.7,9,2,11\nc1.3,2,5.3,5.3,12,10c90.7,54,156,130,196,228c3.3,10.7,6.3,16.3,9,17\nc2,0.7,5,1,9,1c0,0,5,0,5,0c10.7,0,16.7,-2,18,-6c2,-2.7,1,-9.7,-3,-21\nc-32,-87.3,-82.7,-157.7,-152,-211c0,0,-3,-3,-3,-3l399351,0l0,-40\nc-398570,0,-399437,0,-399437,0z M593 435 v40 H399500 v-40z\nM0 281 v-40 H399908 v40z M0 281 v-40 H399908 v40z",rightharpoonaboveshortbar:"M0,241 l0,40c399126,0,399993,0,399993,0\nc4.7,-4.7,7,-9.3,7,-14c0,-9.3,-3.7,-15.3,-11,-18c-92.7,-56.7,-159,-133.7,-199,\n-231c-3.3,-9.3,-6,-14.7,-8,-16c-2,-1.3,-7,-2,-15,-2c-10.7,0,-16.7,2,-18,6\nc-2,2.7,-1,9.7,3,21c15.3,42,36.7,81.8,64,119.5c27.3,37.7,58,69.2,92,94.5z\nM0 241 v40 H399908 v-40z M0 475 v-40 H399500 v40z M0 475 v-40 H399500 v40z",shortbaraboveleftharpoon:"M7,435c-4,4,-6.3,8.7,-7,14c0,5.3,0.7,9,2,11\nc1.3,2,5.3,5.3,12,10c90.7,54,156,130,196,228c3.3,10.7,6.3,16.3,9,17c2,0.7,5,1,9,\n1c0,0,5,0,5,0c10.7,0,16.7,-2,18,-6c2,-2.7,1,-9.7,-3,-21c-32,-87.3,-82.7,-157.7,\n-152,-211c0,0,-3,-3,-3,-3l399907,0l0,-40c-399126,0,-399993,0,-399993,0z\nM93 435 v40 H400000 v-40z M500 241 v40 H400000 v-40z M500 241 v40 H400000 v-40z",shortrightharpoonabovebar:"M53,241l0,40c398570,0,399437,0,399437,0\nc4.7,-4.7,7,-9.3,7,-14c0,-9.3,-3.7,-15.3,-11,-18c-92.7,-56.7,-159,-133.7,-199,\n-231c-3.3,-9.3,-6,-14.7,-8,-16c-2,-1.3,-7,-2,-15,-2c-10.7,0,-16.7,2,-18,6\nc-2,2.7,-1,9.7,3,21c15.3,42,36.7,81.8,64,119.5c27.3,37.7,58,69.2,92,94.5z\nM500 241 v40 H399408 v-40z M500 435 v40 H400000 v-40z"};class I{constructor(e){this.children=void 0,this.classes=void 0,this.height=void 0,this.depth=void 0,this.maxFontSize=void 0,this.style=void 0,this.children=e,this.classes=[],this.height=0,this.depth=0,this.maxFontSize=0,this.style={}}hasClass(e){return this.classes.includes(e)}toNode(){const e=document.createDocumentFragment();for(let t=0;t<this.children.length;t++)e.appendChild(this.children[t].toNode());return e}toMarkup(){let e="";for(let t=0;t<this.children.length;t++)e+=this.children[t].toMarkup();return e}toText(){return this.children.map(e=>{if("toText"in e)return e.toText();throw new Error("Expected MathDomNode with toText, got "+e.constructor.name)}).join("")}}const R={pt:1,mm:7227/2540,cm:7227/254,in:72.27,bp:1.00375,pc:12,dd:1238/1157,cc:14856/1157,nd:685/642,nc:1370/107,sp:1/65536,px:1.00375},O={ex:!0,em:!0,mu:!0},E=function(e){return"string"!=typeof e&&(e=e.unit),e in R||e in O||"ex"===e},H=function(e,t){let r;if(e.unit in R)r=R[e.unit]/t.fontMetrics().ptPerEm/t.sizeMultiplier;else if("mu"===e.unit)r=t.fontMetrics().cssEmPerMu;else{let o;if(o=t.style.isTight()?t.havingStyle(t.style.text()):t,"ex"===e.unit)r=o.fontMetrics().xHeight;else{if("em"!==e.unit)throw new n("Invalid unit: '"+e.unit+"'");r=o.fontMetrics().quad}o!==t&&(r*=o.sizeMultiplier/t.sizeMultiplier)}return Math.min(e.number*r,t.maxSize)},N=function(e){return+e.toFixed(4)+"em"},D=function(e){return e.filter(e=>e).join(" ")},L=function(e){let t="";for(const r of Object.keys(e)){const n=e[r];void 0!==n&&(t+=s(r)+":"+n+";")}return t},F=function(e,t,r){if(this.classes=e||[],this.attributes={},this.height=0,this.depth=0,this.maxFontSize=0,this.style=r||{},t){t.style.isTight()&&this.classes.push("mtight");const e=t.getColor();e&&(this.style.color=e)}},P=function(e){const t=document.createElement(e);t.className=D(this.classes),Object.assign(t.style,this.style);for(const e of Object.keys(this.attributes))t.setAttribute(e,this.attributes[e]);for(let e=0;e<this.children.length;e++)t.appendChild(this.children[e].toNode());return t},V=/[\s"'>/=\x00-\x1f]/,G=function(e){let t="<"+e;this.classes.length&&(t+=' class="'+a(D(this.classes))+'"');const r=L(this.style);r&&(t+=' style="'+a(r)+'"');for(const e of Object.keys(this.attributes)){if(V.test(e))throw new n("Invalid attribute name '"+e+"'");t+=" "+e+'="'+a(this.attributes[e])+'"'}t+=">";for(let e=0;e<this.children.length;e++)t+=this.children[e].toMarkup();return t+="</"+e+">",t};class j{constructor(e,t,r,n){this.children=void 0,this.attributes=void 0,this.classes=void 0,this.height=void 0,this.depth=void 0,this.width=void 0,this.maxFontSize=void 0,this.style=void 0,this.italic=void 0,F.call(this,e,r,n),this.children=t||[]}setAttribute(e,t){this.attributes[e]=t}hasClass(e){return this.classes.includes(e)}toNode(){return P.call(this,"span")}toMarkup(){return G.call(this,"span")}}class U{constructor(e,t,r,n){this.children=void 0,this.attributes=void 0,this.classes=void 0,this.height=void 0,this.depth=void 0,this.maxFontSize=void 0,this.style=void 0,F.call(this,t,n),this.children=r||[],this.setAttribute("href",e)}setAttribute(e,t){this.attributes[e]=t}hasClass(e){return this.classes.includes(e)}toNode(){return P.call(this,"a")}toMarkup(){return G.call(this,"a")}}class Y{constructor(e,t,r){this.src=void 0,this.alt=void 0,this.classes=void 0,this.height=void 0,this.depth=void 0,this.maxFontSize=void 0,this.style=void 0,this.alt=t,this.src=e,this.classes=["mord"],this.height=0,this.depth=0,this.maxFontSize=0,this.style=r}hasClass(e){return this.classes.includes(e)}toNode(){const e=document.createElement("img");return e.src=this.src,e.alt=this.alt,e.className=D(this.classes),Object.assign(e.style,this.style),e}toMarkup(){let e='<img src="'+a(this.src)+'" alt="'+a(this.alt)+'" class="'+a(D(this.classes))+'"';const t=L(this.style);return t&&(e+=' style="'+a(t)+'"'),e+="/>",e}}const X={"\xee":"\u0131\u0302","\xef":"\u0131\u0308","\xed":"\u0131\u0301","\xec":"\u0131\u0300"};class W{constructor(e,t,r,n,o,s,i,l){this.text=void 0,this.height=void 0,this.depth=void 0,this.italic=void 0,this.skew=void 0,this.width=void 0,this.maxFontSize=void 0,this.classes=void 0,this.style=void 0,this.text=e,this.height=t||0,this.depth=r||0,this.italic=n||0,this.skew=o||0,this.width=s||0,this.classes=i||[],this.style=l||{},this.maxFontSize=0;const a=function(e){for(let t=0;t<M.length;t++){const r=M[t];for(let t=0;t<r.blocks.length;t++){const n=r.blocks[t];if(e>=n[0]&&e<=n[1])return r.name}}return null}(this.text.charCodeAt(0));a&&this.classes.push(a+"_fallback"),/[\xee\xef\xed\xec]/.test(this.text)&&(this.text=X[this.text])}hasClass(e){return this.classes.includes(e)}toNode(){const e=document.createTextNode(this.text);let t=null;return this.italic>0&&(t=document.createElement("span"),t.style.marginRight=N(this.italic)),this.classes.length>0&&(t=t||document.createElement("span"),t.className=D(this.classes)),Object.keys(this.style).length>0&&(t=t||document.createElement("span"),Object.assign(t.style,this.style)),t?(t.appendChild(e),t):e}toMarkup(){let e=!1,t="<span";this.classes.length&&(e=!0,t+=' class="',t+=a(D(this.classes)),t+='"');let r="";this.italic>0&&(r+="margin-right:"+N(this.italic)+";"),r+=L(this.style),r&&(e=!0,t+=' style="'+a(r)+'"');const n=a(this.text);return e?(t+=">",t+=n,t+="</span>",t):n}}class _{constructor(e,t){this.children=void 0,this.attributes=void 0,this.children=e||[],this.attributes=t||{}}toNode(){const e=document.createElementNS("http://www.w3.org/2000/svg","svg");for(const t of Object.keys(this.attributes))e.setAttribute(t,this.attributes[t]);for(let t=0;t<this.children.length;t++)e.appendChild(this.children[t].toNode());return e}toMarkup(){let e='<svg xmlns="http://www.w3.org/2000/svg"';for(const t of Object.keys(this.attributes))e+=" "+t+'="'+a(this.attributes[t])+'"';e+=">";for(let t=0;t<this.children.length;t++)e+=this.children[t].toMarkup();return e+="</svg>",e}}class ${constructor(e,t){this.pathName=void 0,this.alternate=void 0,this.pathName=e,this.alternate=t}toNode(){const e=document.createElementNS("http://www.w3.org/2000/svg","path");return this.alternate?e.setAttribute("d",this.alternate):e.setAttribute("d",q[this.pathName]),e}toMarkup(){return this.alternate?'<path d="'+a(this.alternate)+'"/>':'<path d="'+a(q[this.pathName])+'"/>'}}class Z{constructor(e){this.attributes=void 0,this.attributes=e||{}}toNode(){const e=document.createElementNS("http://www.w3.org/2000/svg","line");for(const t of Object.keys(this.attributes))e.setAttribute(t,this.attributes[t]);return e}toMarkup(){let e="<line";for(const t of Object.keys(this.attributes))e+=" "+t+'="'+a(this.attributes[t])+'"';return e+="/>",e}}var K={"AMS-Regular":{32:[0,0,0,0,.25],65:[0,.68889,0,0,.72222],66:[0,.68889,0,0,.66667],67:[0,.68889,0,0,.72222],68:[0,.68889,0,0,.72222],69:[0,.68889,0,0,.66667],70:[0,.68889,0,0,.61111],71:[0,.68889,0,0,.77778],72:[0,.68889,0,0,.77778],73:[0,.68889,0,0,.38889],74:[.16667,.68889,0,0,.5],75:[0,.68889,0,0,.77778],76:[0,.68889,0,0,.66667],77:[0,.68889,0,0,.94445],78:[0,.68889,0,0,.72222],79:[.16667,.68889,0,0,.77778],80:[0,.68889,0,0,.61111],81:[.16667,.68889,0,0,.77778],82:[0,.68889,0,0,.72222],83:[0,.68889,0,0,.55556],84:[0,.68889,0,0,.66667],85:[0,.68889,0,0,.72222],86:[0,.68889,0,0,.72222],87:[0,.68889,0,0,1],88:[0,.68889,0,0,.72222],89:[0,.68889,0,0,.72222],90:[0,.68889,0,0,.66667],107:[0,.68889,0,0,.55556],160:[0,0,0,0,.25],165:[0,.675,.025,0,.75],174:[.15559,.69224,0,0,.94666],240:[0,.68889,0,0,.55556],295:[0,.68889,0,0,.54028],710:[0,.825,0,0,2.33334],732:[0,.9,0,0,2.33334],770:[0,.825,0,0,2.33334],771:[0,.9,0,0,2.33334],989:[.08167,.58167,0,0,.77778],1008:[0,.43056,.04028,0,.66667],8245:[0,.54986,0,0,.275],8463:[0,.68889,0,0,.54028],8487:[0,.68889,0,0,.72222],8498:[0,.68889,0,0,.55556],8502:[0,.68889,0,0,.66667],8503:[0,.68889,0,0,.44445],8504:[0,.68889,0,0,.66667],8513:[0,.68889,0,0,.63889],8592:[-.03598,.46402,0,0,.5],8594:[-.03598,.46402,0,0,.5],8602:[-.13313,.36687,0,0,1],8603:[-.13313,.36687,0,0,1],8606:[.01354,.52239,0,0,1],8608:[.01354,.52239,0,0,1],8610:[.01354,.52239,0,0,1.11111],8611:[.01354,.52239,0,0,1.11111],8619:[0,.54986,0,0,1],8620:[0,.54986,0,0,1],8621:[-.13313,.37788,0,0,1.38889],8622:[-.13313,.36687,0,0,1],8624:[0,.69224,0,0,.5],8625:[0,.69224,0,0,.5],8630:[0,.43056,0,0,1],8631:[0,.43056,0,0,1],8634:[.08198,.58198,0,0,.77778],8635:[.08198,.58198,0,0,.77778],8638:[.19444,.69224,0,0,.41667],8639:[.19444,.69224,0,0,.41667],8642:[.19444,.69224,0,0,.41667],8643:[.19444,.69224,0,0,.41667],8644:[.1808,.675,0,0,1],8646:[.1808,.675,0,0,1],8647:[.1808,.675,0,0,1],8648:[.19444,.69224,0,0,.83334],8649:[.1808,.675,0,0,1],8650:[.19444,.69224,0,0,.83334],8651:[.01354,.52239,0,0,1],8652:[.01354,.52239,0,0,1],8653:[-.13313,.36687,0,0,1],8654:[-.13313,.36687,0,0,1],8655:[-.13313,.36687,0,0,1],8666:[.13667,.63667,0,0,1],8667:[.13667,.63667,0,0,1],8669:[-.13313,.37788,0,0,1],8672:[-.064,.437,0,0,1.334],8674:[-.064,.437,0,0,1.334],8705:[0,.825,0,0,.5],8708:[0,.68889,0,0,.55556],8709:[.08167,.58167,0,0,.77778],8717:[0,.43056,0,0,.42917],8722:[-.03598,.46402,0,0,.5],8724:[.08198,.69224,0,0,.77778],8726:[.08167,.58167,0,0,.77778],8733:[0,.69224,0,0,.77778],8736:[0,.69224,0,0,.72222],8737:[0,.69224,0,0,.72222],8738:[.03517,.52239,0,0,.72222],8739:[.08167,.58167,0,0,.22222],8740:[.25142,.74111,0,0,.27778],8741:[.08167,.58167,0,0,.38889],8742:[.25142,.74111,0,0,.5],8756:[0,.69224,0,0,.66667],8757:[0,.69224,0,0,.66667],8764:[-.13313,.36687,0,0,.77778],8765:[-.13313,.37788,0,0,.77778],8769:[-.13313,.36687,0,0,.77778],8770:[-.03625,.46375,0,0,.77778],8774:[.30274,.79383,0,0,.77778],8776:[-.01688,.48312,0,0,.77778],8778:[.08167,.58167,0,0,.77778],8782:[.06062,.54986,0,0,.77778],8783:[.06062,.54986,0,0,.77778],8785:[.08198,.58198,0,0,.77778],8786:[.08198,.58198,0,0,.77778],8787:[.08198,.58198,0,0,.77778],8790:[0,.69224,0,0,.77778],8791:[.22958,.72958,0,0,.77778],8796:[.08198,.91667,0,0,.77778],8806:[.25583,.75583,0,0,.77778],8807:[.25583,.75583,0,0,.77778],8808:[.25142,.75726,0,0,.77778],8809:[.25142,.75726,0,0,.77778],8812:[.25583,.75583,0,0,.5],8814:[.20576,.70576,0,0,.77778],8815:[.20576,.70576,0,0,.77778],8816:[.30274,.79383,0,0,.77778],8817:[.30274,.79383,0,0,.77778],8818:[.22958,.72958,0,0,.77778],8819:[.22958,.72958,0,0,.77778],8822:[.1808,.675,0,0,.77778],8823:[.1808,.675,0,0,.77778],8828:[.13667,.63667,0,0,.77778],8829:[.13667,.63667,0,0,.77778],8830:[.22958,.72958,0,0,.77778],8831:[.22958,.72958,0,0,.77778],8832:[.20576,.70576,0,0,.77778],8833:[.20576,.70576,0,0,.77778],8840:[.30274,.79383,0,0,.77778],8841:[.30274,.79383,0,0,.77778],8842:[.13597,.63597,0,0,.77778],8843:[.13597,.63597,0,0,.77778],8847:[.03517,.54986,0,0,.77778],8848:[.03517,.54986,0,0,.77778],8858:[.08198,.58198,0,0,.77778],8859:[.08198,.58198,0,0,.77778],8861:[.08198,.58198,0,0,.77778],8862:[0,.675,0,0,.77778],8863:[0,.675,0,0,.77778],8864:[0,.675,0,0,.77778],8865:[0,.675,0,0,.77778],8872:[0,.69224,0,0,.61111],8873:[0,.69224,0,0,.72222],8874:[0,.69224,0,0,.88889],8876:[0,.68889,0,0,.61111],8877:[0,.68889,0,0,.61111],8878:[0,.68889,0,0,.72222],8879:[0,.68889,0,0,.72222],8882:[.03517,.54986,0,0,.77778],8883:[.03517,.54986,0,0,.77778],8884:[.13667,.63667,0,0,.77778],8885:[.13667,.63667,0,0,.77778],8888:[0,.54986,0,0,1.11111],8890:[.19444,.43056,0,0,.55556],8891:[.19444,.69224,0,0,.61111],8892:[.19444,.69224,0,0,.61111],8901:[0,.54986,0,0,.27778],8903:[.08167,.58167,0,0,.77778],8905:[.08167,.58167,0,0,.77778],8906:[.08167,.58167,0,0,.77778],8907:[0,.69224,0,0,.77778],8908:[0,.69224,0,0,.77778],8909:[-.03598,.46402,0,0,.77778],8910:[0,.54986,0,0,.76042],8911:[0,.54986,0,0,.76042],8912:[.03517,.54986,0,0,.77778],8913:[.03517,.54986,0,0,.77778],8914:[0,.54986,0,0,.66667],8915:[0,.54986,0,0,.66667],8916:[0,.69224,0,0,.66667],8918:[.0391,.5391,0,0,.77778],8919:[.0391,.5391,0,0,.77778],8920:[.03517,.54986,0,0,1.33334],8921:[.03517,.54986,0,0,1.33334],8922:[.38569,.88569,0,0,.77778],8923:[.38569,.88569,0,0,.77778],8926:[.13667,.63667,0,0,.77778],8927:[.13667,.63667,0,0,.77778],8928:[.30274,.79383,0,0,.77778],8929:[.30274,.79383,0,0,.77778],8934:[.23222,.74111,0,0,.77778],8935:[.23222,.74111,0,0,.77778],8936:[.23222,.74111,0,0,.77778],8937:[.23222,.74111,0,0,.77778],8938:[.20576,.70576,0,0,.77778],8939:[.20576,.70576,0,0,.77778],8940:[.30274,.79383,0,0,.77778],8941:[.30274,.79383,0,0,.77778],8994:[.19444,.69224,0,0,.77778],8995:[.19444,.69224,0,0,.77778],9416:[.15559,.69224,0,0,.90222],9484:[0,.69224,0,0,.5],9488:[0,.69224,0,0,.5],9492:[0,.37788,0,0,.5],9496:[0,.37788,0,0,.5],9585:[.19444,.68889,0,0,.88889],9586:[.19444,.74111,0,0,.88889],9632:[0,.675,0,0,.77778],9633:[0,.675,0,0,.77778],9650:[0,.54986,0,0,.72222],9651:[0,.54986,0,0,.72222],9654:[.03517,.54986,0,0,.77778],9660:[0,.54986,0,0,.72222],9661:[0,.54986,0,0,.72222],9664:[.03517,.54986,0,0,.77778],9674:[.11111,.69224,0,0,.66667],9733:[.19444,.69224,0,0,.94445],10003:[0,.69224,0,0,.83334],10016:[0,.69224,0,0,.83334],10731:[.11111,.69224,0,0,.66667],10846:[.19444,.75583,0,0,.61111],10877:[.13667,.63667,0,0,.77778],10878:[.13667,.63667,0,0,.77778],10885:[.25583,.75583,0,0,.77778],10886:[.25583,.75583,0,0,.77778],10887:[.13597,.63597,0,0,.77778],10888:[.13597,.63597,0,0,.77778],10889:[.26167,.75726,0,0,.77778],10890:[.26167,.75726,0,0,.77778],10891:[.48256,.98256,0,0,.77778],10892:[.48256,.98256,0,0,.77778],10901:[.13667,.63667,0,0,.77778],10902:[.13667,.63667,0,0,.77778],10933:[.25142,.75726,0,0,.77778],10934:[.25142,.75726,0,0,.77778],10935:[.26167,.75726,0,0,.77778],10936:[.26167,.75726,0,0,.77778],10937:[.26167,.75726,0,0,.77778],10938:[.26167,.75726,0,0,.77778],10949:[.25583,.75583,0,0,.77778],10950:[.25583,.75583,0,0,.77778],10955:[.28481,.79383,0,0,.77778],10956:[.28481,.79383,0,0,.77778],57350:[.08167,.58167,0,0,.22222],57351:[.08167,.58167,0,0,.38889],57352:[.08167,.58167,0,0,.77778],57353:[0,.43056,.04028,0,.66667],57356:[.25142,.75726,0,0,.77778],57357:[.25142,.75726,0,0,.77778],57358:[.41951,.91951,0,0,.77778],57359:[.30274,.79383,0,0,.77778],57360:[.30274,.79383,0,0,.77778],57361:[.41951,.91951,0,0,.77778],57366:[.25142,.75726,0,0,.77778],57367:[.25142,.75726,0,0,.77778],57368:[.25142,.75726,0,0,.77778],57369:[.25142,.75726,0,0,.77778],57370:[.13597,.63597,0,0,.77778],57371:[.13597,.63597,0,0,.77778]},"Caligraphic-Regular":{32:[0,0,0,0,.25],65:[0,.68333,0,.19445,.79847],66:[0,.68333,.03041,.13889,.65681],67:[0,.68333,.05834,.13889,.52653],68:[0,.68333,.02778,.08334,.77139],69:[0,.68333,.08944,.11111,.52778],70:[0,.68333,.09931,.11111,.71875],71:[.09722,.68333,.0593,.11111,.59487],72:[0,.68333,.00965,.11111,.84452],73:[0,.68333,.07382,0,.54452],74:[.09722,.68333,.18472,.16667,.67778],75:[0,.68333,.01445,.05556,.76195],76:[0,.68333,0,.13889,.68972],77:[0,.68333,0,.13889,1.2009],78:[0,.68333,.14736,.08334,.82049],79:[0,.68333,.02778,.11111,.79611],80:[0,.68333,.08222,.08334,.69556],81:[.09722,.68333,0,.11111,.81667],82:[0,.68333,0,.08334,.8475],83:[0,.68333,.075,.13889,.60556],84:[0,.68333,.25417,0,.54464],85:[0,.68333,.09931,.08334,.62583],86:[0,.68333,.08222,0,.61278],87:[0,.68333,.08222,.08334,.98778],88:[0,.68333,.14643,.13889,.7133],89:[.09722,.68333,.08222,.08334,.66834],90:[0,.68333,.07944,.13889,.72473],160:[0,0,0,0,.25]},"Fraktur-Regular":{32:[0,0,0,0,.25],33:[0,.69141,0,0,.29574],34:[0,.69141,0,0,.21471],38:[0,.69141,0,0,.73786],39:[0,.69141,0,0,.21201],40:[.24982,.74947,0,0,.38865],41:[.24982,.74947,0,0,.38865],42:[0,.62119,0,0,.27764],43:[.08319,.58283,0,0,.75623],44:[0,.10803,0,0,.27764],45:[.08319,.58283,0,0,.75623],46:[0,.10803,0,0,.27764],47:[.24982,.74947,0,0,.50181],48:[0,.47534,0,0,.50181],49:[0,.47534,0,0,.50181],50:[0,.47534,0,0,.50181],51:[.18906,.47534,0,0,.50181],52:[.18906,.47534,0,0,.50181],53:[.18906,.47534,0,0,.50181],54:[0,.69141,0,0,.50181],55:[.18906,.47534,0,0,.50181],56:[0,.69141,0,0,.50181],57:[.18906,.47534,0,0,.50181],58:[0,.47534,0,0,.21606],59:[.12604,.47534,0,0,.21606],61:[-.13099,.36866,0,0,.75623],63:[0,.69141,0,0,.36245],65:[0,.69141,0,0,.7176],66:[0,.69141,0,0,.88397],67:[0,.69141,0,0,.61254],68:[0,.69141,0,0,.83158],69:[0,.69141,0,0,.66278],70:[.12604,.69141,0,0,.61119],71:[0,.69141,0,0,.78539],72:[.06302,.69141,0,0,.7203],73:[0,.69141,0,0,.55448],74:[.12604,.69141,0,0,.55231],75:[0,.69141,0,0,.66845],76:[0,.69141,0,0,.66602],77:[0,.69141,0,0,1.04953],78:[0,.69141,0,0,.83212],79:[0,.69141,0,0,.82699],80:[.18906,.69141,0,0,.82753],81:[.03781,.69141,0,0,.82699],82:[0,.69141,0,0,.82807],83:[0,.69141,0,0,.82861],84:[0,.69141,0,0,.66899],85:[0,.69141,0,0,.64576],86:[0,.69141,0,0,.83131],87:[0,.69141,0,0,1.04602],88:[0,.69141,0,0,.71922],89:[.18906,.69141,0,0,.83293],90:[.12604,.69141,0,0,.60201],91:[.24982,.74947,0,0,.27764],93:[.24982,.74947,0,0,.27764],94:[0,.69141,0,0,.49965],97:[0,.47534,0,0,.50046],98:[0,.69141,0,0,.51315],99:[0,.47534,0,0,.38946],100:[0,.62119,0,0,.49857],101:[0,.47534,0,0,.40053],102:[.18906,.69141,0,0,.32626],103:[.18906,.47534,0,0,.5037],104:[.18906,.69141,0,0,.52126],105:[0,.69141,0,0,.27899],106:[0,.69141,0,0,.28088],107:[0,.69141,0,0,.38946],108:[0,.69141,0,0,.27953],109:[0,.47534,0,0,.76676],110:[0,.47534,0,0,.52666],111:[0,.47534,0,0,.48885],112:[.18906,.52396,0,0,.50046],113:[.18906,.47534,0,0,.48912],114:[0,.47534,0,0,.38919],115:[0,.47534,0,0,.44266],116:[0,.62119,0,0,.33301],117:[0,.47534,0,0,.5172],118:[0,.52396,0,0,.5118],119:[0,.52396,0,0,.77351],120:[.18906,.47534,0,0,.38865],121:[.18906,.47534,0,0,.49884],122:[.18906,.47534,0,0,.39054],160:[0,0,0,0,.25],8216:[0,.69141,0,0,.21471],8217:[0,.69141,0,0,.21471],58112:[0,.62119,0,0,.49749],58113:[0,.62119,0,0,.4983],58114:[.18906,.69141,0,0,.33328],58115:[.18906,.69141,0,0,.32923],58116:[.18906,.47534,0,0,.50343],58117:[0,.69141,0,0,.33301],58118:[0,.62119,0,0,.33409],58119:[0,.47534,0,0,.50073]},"Main-Bold":{32:[0,0,0,0,.25],33:[0,.69444,0,0,.35],34:[0,.69444,0,0,.60278],35:[.19444,.69444,0,0,.95833],36:[.05556,.75,0,0,.575],37:[.05556,.75,0,0,.95833],38:[0,.69444,0,0,.89444],39:[0,.69444,0,0,.31944],40:[.25,.75,0,0,.44722],41:[.25,.75,0,0,.44722],42:[0,.75,0,0,.575],43:[.13333,.63333,0,0,.89444],44:[.19444,.15556,0,0,.31944],45:[0,.44444,0,0,.38333],46:[0,.15556,0,0,.31944],47:[.25,.75,0,0,.575],48:[0,.64444,0,0,.575],49:[0,.64444,0,0,.575],50:[0,.64444,0,0,.575],51:[0,.64444,0,0,.575],52:[0,.64444,0,0,.575],53:[0,.64444,0,0,.575],54:[0,.64444,0,0,.575],55:[0,.64444,0,0,.575],56:[0,.64444,0,0,.575],57:[0,.64444,0,0,.575],58:[0,.44444,0,0,.31944],59:[.19444,.44444,0,0,.31944],60:[.08556,.58556,0,0,.89444],61:[-.10889,.39111,0,0,.89444],62:[.08556,.58556,0,0,.89444],63:[0,.69444,0,0,.54305],64:[0,.69444,0,0,.89444],65:[0,.68611,0,0,.86944],66:[0,.68611,0,0,.81805],67:[0,.68611,0,0,.83055],68:[0,.68611,0,0,.88194],69:[0,.68611,0,0,.75555],70:[0,.68611,0,0,.72361],71:[0,.68611,0,0,.90416],72:[0,.68611,0,0,.9],73:[0,.68611,0,0,.43611],74:[0,.68611,0,0,.59444],75:[0,.68611,0,0,.90138],76:[0,.68611,0,0,.69166],77:[0,.68611,0,0,1.09166],78:[0,.68611,0,0,.9],79:[0,.68611,0,0,.86388],80:[0,.68611,0,0,.78611],81:[.19444,.68611,0,0,.86388],82:[0,.68611,0,0,.8625],83:[0,.68611,0,0,.63889],84:[0,.68611,0,0,.8],85:[0,.68611,0,0,.88472],86:[0,.68611,.01597,0,.86944],87:[0,.68611,.01597,0,1.18888],88:[0,.68611,0,0,.86944],89:[0,.68611,.02875,0,.86944],90:[0,.68611,0,0,.70277],91:[.25,.75,0,0,.31944],92:[.25,.75,0,0,.575],93:[.25,.75,0,0,.31944],94:[0,.69444,0,0,.575],95:[.31,.13444,.03194,0,.575],97:[0,.44444,0,0,.55902],98:[0,.69444,0,0,.63889],99:[0,.44444,0,0,.51111],100:[0,.69444,0,0,.63889],101:[0,.44444,0,0,.52708],102:[0,.69444,.10903,0,.35139],103:[.19444,.44444,.01597,0,.575],104:[0,.69444,0,0,.63889],105:[0,.69444,0,0,.31944],106:[.19444,.69444,0,0,.35139],107:[0,.69444,0,0,.60694],108:[0,.69444,0,0,.31944],109:[0,.44444,0,0,.95833],110:[0,.44444,0,0,.63889],111:[0,.44444,0,0,.575],112:[.19444,.44444,0,0,.63889],113:[.19444,.44444,0,0,.60694],114:[0,.44444,0,0,.47361],115:[0,.44444,0,0,.45361],116:[0,.63492,0,0,.44722],117:[0,.44444,0,0,.63889],118:[0,.44444,.01597,0,.60694],119:[0,.44444,.01597,0,.83055],120:[0,.44444,0,0,.60694],121:[.19444,.44444,.01597,0,.60694],122:[0,.44444,0,0,.51111],123:[.25,.75,0,0,.575],124:[.25,.75,0,0,.31944],125:[.25,.75,0,0,.575],126:[.35,.34444,0,0,.575],160:[0,0,0,0,.25],163:[0,.69444,0,0,.86853],168:[0,.69444,0,0,.575],172:[0,.44444,0,0,.76666],176:[0,.69444,0,0,.86944],177:[.13333,.63333,0,0,.89444],184:[.17014,0,0,0,.51111],198:[0,.68611,0,0,1.04166],215:[.13333,.63333,0,0,.89444],216:[.04861,.73472,0,0,.89444],223:[0,.69444,0,0,.59722],230:[0,.44444,0,0,.83055],247:[.13333,.63333,0,0,.89444],248:[.09722,.54167,0,0,.575],305:[0,.44444,0,0,.31944],338:[0,.68611,0,0,1.16944],339:[0,.44444,0,0,.89444],567:[.19444,.44444,0,0,.35139],710:[0,.69444,0,0,.575],711:[0,.63194,0,0,.575],713:[0,.59611,0,0,.575],714:[0,.69444,0,0,.575],715:[0,.69444,0,0,.575],728:[0,.69444,0,0,.575],729:[0,.69444,0,0,.31944],730:[0,.69444,0,0,.86944],732:[0,.69444,0,0,.575],733:[0,.69444,0,0,.575],915:[0,.68611,0,0,.69166],916:[0,.68611,0,0,.95833],920:[0,.68611,0,0,.89444],923:[0,.68611,0,0,.80555],926:[0,.68611,0,0,.76666],928:[0,.68611,0,0,.9],931:[0,.68611,0,0,.83055],933:[0,.68611,0,0,.89444],934:[0,.68611,0,0,.83055],936:[0,.68611,0,0,.89444],937:[0,.68611,0,0,.83055],8211:[0,.44444,.03194,0,.575],8212:[0,.44444,.03194,0,1.14999],8216:[0,.69444,0,0,.31944],8217:[0,.69444,0,0,.31944],8220:[0,.69444,0,0,.60278],8221:[0,.69444,0,0,.60278],8224:[.19444,.69444,0,0,.51111],8225:[.19444,.69444,0,0,.51111],8242:[0,.55556,0,0,.34444],8407:[0,.72444,.15486,0,.575],8463:[0,.69444,0,0,.66759],8465:[0,.69444,0,0,.83055],8467:[0,.69444,0,0,.47361],8472:[.19444,.44444,0,0,.74027],8476:[0,.69444,0,0,.83055],8501:[0,.69444,0,0,.70277],8592:[-.10889,.39111,0,0,1.14999],8593:[.19444,.69444,0,0,.575],8594:[-.10889,.39111,0,0,1.14999],8595:[.19444,.69444,0,0,.575],8596:[-.10889,.39111,0,0,1.14999],8597:[.25,.75,0,0,.575],8598:[.19444,.69444,0,0,1.14999],8599:[.19444,.69444,0,0,1.14999],8600:[.19444,.69444,0,0,1.14999],8601:[.19444,.69444,0,0,1.14999],8636:[-.10889,.39111,0,0,1.14999],8637:[-.10889,.39111,0,0,1.14999],8640:[-.10889,.39111,0,0,1.14999],8641:[-.10889,.39111,0,0,1.14999],8656:[-.10889,.39111,0,0,1.14999],8657:[.19444,.69444,0,0,.70277],8658:[-.10889,.39111,0,0,1.14999],8659:[.19444,.69444,0,0,.70277],8660:[-.10889,.39111,0,0,1.14999],8661:[.25,.75,0,0,.70277],8704:[0,.69444,0,0,.63889],8706:[0,.69444,.06389,0,.62847],8707:[0,.69444,0,0,.63889],8709:[.05556,.75,0,0,.575],8711:[0,.68611,0,0,.95833],8712:[.08556,.58556,0,0,.76666],8715:[.08556,.58556,0,0,.76666],8722:[.13333,.63333,0,0,.89444],8723:[.13333,.63333,0,0,.89444],8725:[.25,.75,0,0,.575],8726:[.25,.75,0,0,.575],8727:[-.02778,.47222,0,0,.575],8728:[-.02639,.47361,0,0,.575],8729:[-.02639,.47361,0,0,.575],8730:[.18,.82,0,0,.95833],8733:[0,.44444,0,0,.89444],8734:[0,.44444,0,0,1.14999],8736:[0,.69224,0,0,.72222],8739:[.25,.75,0,0,.31944],8741:[.25,.75,0,0,.575],8743:[0,.55556,0,0,.76666],8744:[0,.55556,0,0,.76666],8745:[0,.55556,0,0,.76666],8746:[0,.55556,0,0,.76666],8747:[.19444,.69444,.12778,0,.56875],8764:[-.10889,.39111,0,0,.89444],8768:[.19444,.69444,0,0,.31944],8771:[.00222,.50222,0,0,.89444],8773:[.027,.638,0,0,.894],8776:[.02444,.52444,0,0,.89444],8781:[.00222,.50222,0,0,.89444],8801:[.00222,.50222,0,0,.89444],8804:[.19667,.69667,0,0,.89444],8805:[.19667,.69667,0,0,.89444],8810:[.08556,.58556,0,0,1.14999],8811:[.08556,.58556,0,0,1.14999],8826:[.08556,.58556,0,0,.89444],8827:[.08556,.58556,0,0,.89444],8834:[.08556,.58556,0,0,.89444],8835:[.08556,.58556,0,0,.89444],8838:[.19667,.69667,0,0,.89444],8839:[.19667,.69667,0,0,.89444],8846:[0,.55556,0,0,.76666],8849:[.19667,.69667,0,0,.89444],8850:[.19667,.69667,0,0,.89444],8851:[0,.55556,0,0,.76666],8852:[0,.55556,0,0,.76666],8853:[.13333,.63333,0,0,.89444],8854:[.13333,.63333,0,0,.89444],8855:[.13333,.63333,0,0,.89444],8856:[.13333,.63333,0,0,.89444],8857:[.13333,.63333,0,0,.89444],8866:[0,.69444,0,0,.70277],8867:[0,.69444,0,0,.70277],8868:[0,.69444,0,0,.89444],8869:[0,.69444,0,0,.89444],8900:[-.02639,.47361,0,0,.575],8901:[-.02639,.47361,0,0,.31944],8902:[-.02778,.47222,0,0,.575],8968:[.25,.75,0,0,.51111],8969:[.25,.75,0,0,.51111],8970:[.25,.75,0,0,.51111],8971:[.25,.75,0,0,.51111],8994:[-.13889,.36111,0,0,1.14999],8995:[-.13889,.36111,0,0,1.14999],9651:[.19444,.69444,0,0,1.02222],9657:[-.02778,.47222,0,0,.575],9661:[.19444,.69444,0,0,1.02222],9667:[-.02778,.47222,0,0,.575],9711:[.19444,.69444,0,0,1.14999],9824:[.12963,.69444,0,0,.89444],9825:[.12963,.69444,0,0,.89444],9826:[.12963,.69444,0,0,.89444],9827:[.12963,.69444,0,0,.89444],9837:[0,.75,0,0,.44722],9838:[.19444,.69444,0,0,.44722],9839:[.19444,.69444,0,0,.44722],10216:[.25,.75,0,0,.44722],10217:[.25,.75,0,0,.44722],10815:[0,.68611,0,0,.9],10927:[.19667,.69667,0,0,.89444],10928:[.19667,.69667,0,0,.89444],57376:[.19444,.69444,0,0,0]},"Main-BoldItalic":{32:[0,0,0,0,.25],33:[0,.69444,.11417,0,.38611],34:[0,.69444,.07939,0,.62055],35:[.19444,.69444,.06833,0,.94444],37:[.05556,.75,.12861,0,.94444],38:[0,.69444,.08528,0,.88555],39:[0,.69444,.12945,0,.35555],40:[.25,.75,.15806,0,.47333],41:[.25,.75,.03306,0,.47333],42:[0,.75,.14333,0,.59111],43:[.10333,.60333,.03306,0,.88555],44:[.19444,.14722,0,0,.35555],45:[0,.44444,.02611,0,.41444],46:[0,.14722,0,0,.35555],47:[.25,.75,.15806,0,.59111],48:[0,.64444,.13167,0,.59111],49:[0,.64444,.13167,0,.59111],50:[0,.64444,.13167,0,.59111],51:[0,.64444,.13167,0,.59111],52:[.19444,.64444,.13167,0,.59111],53:[0,.64444,.13167,0,.59111],54:[0,.64444,.13167,0,.59111],55:[.19444,.64444,.13167,0,.59111],56:[0,.64444,.13167,0,.59111],57:[0,.64444,.13167,0,.59111],58:[0,.44444,.06695,0,.35555],59:[.19444,.44444,.06695,0,.35555],61:[-.10889,.39111,.06833,0,.88555],63:[0,.69444,.11472,0,.59111],64:[0,.69444,.09208,0,.88555],65:[0,.68611,0,0,.86555],66:[0,.68611,.0992,0,.81666],67:[0,.68611,.14208,0,.82666],68:[0,.68611,.09062,0,.87555],69:[0,.68611,.11431,0,.75666],70:[0,.68611,.12903,0,.72722],71:[0,.68611,.07347,0,.89527],72:[0,.68611,.17208,0,.8961],73:[0,.68611,.15681,0,.47166],74:[0,.68611,.145,0,.61055],75:[0,.68611,.14208,0,.89499],76:[0,.68611,0,0,.69777],77:[0,.68611,.17208,0,1.07277],78:[0,.68611,.17208,0,.8961],79:[0,.68611,.09062,0,.85499],80:[0,.68611,.0992,0,.78721],81:[.19444,.68611,.09062,0,.85499],82:[0,.68611,.02559,0,.85944],83:[0,.68611,.11264,0,.64999],84:[0,.68611,.12903,0,.7961],85:[0,.68611,.17208,0,.88083],86:[0,.68611,.18625,0,.86555],87:[0,.68611,.18625,0,1.15999],88:[0,.68611,.15681,0,.86555],89:[0,.68611,.19803,0,.86555],90:[0,.68611,.14208,0,.70888],91:[.25,.75,.1875,0,.35611],93:[.25,.75,.09972,0,.35611],94:[0,.69444,.06709,0,.59111],95:[.31,.13444,.09811,0,.59111],97:[0,.44444,.09426,0,.59111],98:[0,.69444,.07861,0,.53222],99:[0,.44444,.05222,0,.53222],100:[0,.69444,.10861,0,.59111],101:[0,.44444,.085,0,.53222],102:[.19444,.69444,.21778,0,.4],103:[.19444,.44444,.105,0,.53222],104:[0,.69444,.09426,0,.59111],105:[0,.69326,.11387,0,.35555],106:[.19444,.69326,.1672,0,.35555],107:[0,.69444,.11111,0,.53222],108:[0,.69444,.10861,0,.29666],109:[0,.44444,.09426,0,.94444],110:[0,.44444,.09426,0,.64999],111:[0,.44444,.07861,0,.59111],112:[.19444,.44444,.07861,0,.59111],113:[.19444,.44444,.105,0,.53222],114:[0,.44444,.11111,0,.50167],115:[0,.44444,.08167,0,.48694],116:[0,.63492,.09639,0,.385],117:[0,.44444,.09426,0,.62055],118:[0,.44444,.11111,0,.53222],119:[0,.44444,.11111,0,.76777],120:[0,.44444,.12583,0,.56055],121:[.19444,.44444,.105,0,.56166],122:[0,.44444,.13889,0,.49055],126:[.35,.34444,.11472,0,.59111],160:[0,0,0,0,.25],168:[0,.69444,.11473,0,.59111],176:[0,.69444,0,0,.94888],184:[.17014,0,0,0,.53222],198:[0,.68611,.11431,0,1.02277],216:[.04861,.73472,.09062,0,.88555],223:[.19444,.69444,.09736,0,.665],230:[0,.44444,.085,0,.82666],248:[.09722,.54167,.09458,0,.59111],305:[0,.44444,.09426,0,.35555],338:[0,.68611,.11431,0,1.14054],339:[0,.44444,.085,0,.82666],567:[.19444,.44444,.04611,0,.385],710:[0,.69444,.06709,0,.59111],711:[0,.63194,.08271,0,.59111],713:[0,.59444,.10444,0,.59111],714:[0,.69444,.08528,0,.59111],715:[0,.69444,0,0,.59111],728:[0,.69444,.10333,0,.59111],729:[0,.69444,.12945,0,.35555],730:[0,.69444,0,0,.94888],732:[0,.69444,.11472,0,.59111],733:[0,.69444,.11472,0,.59111],915:[0,.68611,.12903,0,.69777],916:[0,.68611,0,0,.94444],920:[0,.68611,.09062,0,.88555],923:[0,.68611,0,0,.80666],926:[0,.68611,.15092,0,.76777],928:[0,.68611,.17208,0,.8961],931:[0,.68611,.11431,0,.82666],933:[0,.68611,.10778,0,.88555],934:[0,.68611,.05632,0,.82666],936:[0,.68611,.10778,0,.88555],937:[0,.68611,.0992,0,.82666],8211:[0,.44444,.09811,0,.59111],8212:[0,.44444,.09811,0,1.18221],8216:[0,.69444,.12945,0,.35555],8217:[0,.69444,.12945,0,.35555],8220:[0,.69444,.16772,0,.62055],8221:[0,.69444,.07939,0,.62055]},"Main-Italic":{32:[0,0,0,0,.25],33:[0,.69444,.12417,0,.30667],34:[0,.69444,.06961,0,.51444],35:[.19444,.69444,.06616,0,.81777],37:[.05556,.75,.13639,0,.81777],38:[0,.69444,.09694,0,.76666],39:[0,.69444,.12417,0,.30667],40:[.25,.75,.16194,0,.40889],41:[.25,.75,.03694,0,.40889],42:[0,.75,.14917,0,.51111],43:[.05667,.56167,.03694,0,.76666],44:[.19444,.10556,0,0,.30667],45:[0,.43056,.02826,0,.35778],46:[0,.10556,0,0,.30667],47:[.25,.75,.16194,0,.51111],48:[0,.64444,.13556,0,.51111],49:[0,.64444,.13556,0,.51111],50:[0,.64444,.13556,0,.51111],51:[0,.64444,.13556,0,.51111],52:[.19444,.64444,.13556,0,.51111],53:[0,.64444,.13556,0,.51111],54:[0,.64444,.13556,0,.51111],55:[.19444,.64444,.13556,0,.51111],56:[0,.64444,.13556,0,.51111],57:[0,.64444,.13556,0,.51111],58:[0,.43056,.0582,0,.30667],59:[.19444,.43056,.0582,0,.30667],61:[-.13313,.36687,.06616,0,.76666],63:[0,.69444,.1225,0,.51111],64:[0,.69444,.09597,0,.76666],65:[0,.68333,0,0,.74333],66:[0,.68333,.10257,0,.70389],67:[0,.68333,.14528,0,.71555],68:[0,.68333,.09403,0,.755],69:[0,.68333,.12028,0,.67833],70:[0,.68333,.13305,0,.65277],71:[0,.68333,.08722,0,.77361],72:[0,.68333,.16389,0,.74333],73:[0,.68333,.15806,0,.38555],74:[0,.68333,.14028,0,.525],75:[0,.68333,.14528,0,.76888],76:[0,.68333,0,0,.62722],77:[0,.68333,.16389,0,.89666],78:[0,.68333,.16389,0,.74333],79:[0,.68333,.09403,0,.76666],80:[0,.68333,.10257,0,.67833],81:[.19444,.68333,.09403,0,.76666],82:[0,.68333,.03868,0,.72944],83:[0,.68333,.11972,0,.56222],84:[0,.68333,.13305,0,.71555],85:[0,.68333,.16389,0,.74333],86:[0,.68333,.18361,0,.74333],87:[0,.68333,.18361,0,.99888],88:[0,.68333,.15806,0,.74333],89:[0,.68333,.19383,0,.74333],90:[0,.68333,.14528,0,.61333],91:[.25,.75,.1875,0,.30667],93:[.25,.75,.10528,0,.30667],94:[0,.69444,.06646,0,.51111],95:[.31,.12056,.09208,0,.51111],97:[0,.43056,.07671,0,.51111],98:[0,.69444,.06312,0,.46],99:[0,.43056,.05653,0,.46],100:[0,.69444,.10333,0,.51111],101:[0,.43056,.07514,0,.46],102:[.19444,.69444,.21194,0,.30667],103:[.19444,.43056,.08847,0,.46],104:[0,.69444,.07671,0,.51111],105:[0,.65536,.1019,0,.30667],106:[.19444,.65536,.14467,0,.30667],107:[0,.69444,.10764,0,.46],108:[0,.69444,.10333,0,.25555],109:[0,.43056,.07671,0,.81777],110:[0,.43056,.07671,0,.56222],111:[0,.43056,.06312,0,.51111],112:[.19444,.43056,.06312,0,.51111],113:[.19444,.43056,.08847,0,.46],114:[0,.43056,.10764,0,.42166],115:[0,.43056,.08208,0,.40889],116:[0,.61508,.09486,0,.33222],117:[0,.43056,.07671,0,.53666],118:[0,.43056,.10764,0,.46],119:[0,.43056,.10764,0,.66444],120:[0,.43056,.12042,0,.46389],121:[.19444,.43056,.08847,0,.48555],122:[0,.43056,.12292,0,.40889],126:[.35,.31786,.11585,0,.51111],160:[0,0,0,0,.25],168:[0,.66786,.10474,0,.51111],176:[0,.69444,0,0,.83129],184:[.17014,0,0,0,.46],198:[0,.68333,.12028,0,.88277],216:[.04861,.73194,.09403,0,.76666],223:[.19444,.69444,.10514,0,.53666],230:[0,.43056,.07514,0,.71555],248:[.09722,.52778,.09194,0,.51111],338:[0,.68333,.12028,0,.98499],339:[0,.43056,.07514,0,.71555],710:[0,.69444,.06646,0,.51111],711:[0,.62847,.08295,0,.51111],713:[0,.56167,.10333,0,.51111],714:[0,.69444,.09694,0,.51111],715:[0,.69444,0,0,.51111],728:[0,.69444,.10806,0,.51111],729:[0,.66786,.11752,0,.30667],730:[0,.69444,0,0,.83129],732:[0,.66786,.11585,0,.51111],733:[0,.69444,.1225,0,.51111],915:[0,.68333,.13305,0,.62722],916:[0,.68333,0,0,.81777],920:[0,.68333,.09403,0,.76666],923:[0,.68333,0,0,.69222],926:[0,.68333,.15294,0,.66444],928:[0,.68333,.16389,0,.74333],931:[0,.68333,.12028,0,.71555],933:[0,.68333,.11111,0,.76666],934:[0,.68333,.05986,0,.71555],936:[0,.68333,.11111,0,.76666],937:[0,.68333,.10257,0,.71555],8211:[0,.43056,.09208,0,.51111],8212:[0,.43056,.09208,0,1.02222],8216:[0,.69444,.12417,0,.30667],8217:[0,.69444,.12417,0,.30667],8220:[0,.69444,.1685,0,.51444],8221:[0,.69444,.06961,0,.51444],8463:[0,.68889,0,0,.54028]},"Main-Regular":{32:[0,0,0,0,.25],33:[0,.69444,0,0,.27778],34:[0,.69444,0,0,.5],35:[.19444,.69444,0,0,.83334],36:[.05556,.75,0,0,.5],37:[.05556,.75,0,0,.83334],38:[0,.69444,0,0,.77778],39:[0,.69444,0,0,.27778],40:[.25,.75,0,0,.38889],41:[.25,.75,0,0,.38889],42:[0,.75,0,0,.5],43:[.08333,.58333,0,0,.77778],44:[.19444,.10556,0,0,.27778],45:[0,.43056,0,0,.33333],46:[0,.10556,0,0,.27778],47:[.25,.75,0,0,.5],48:[0,.64444,0,0,.5],49:[0,.64444,0,0,.5],50:[0,.64444,0,0,.5],51:[0,.64444,0,0,.5],52:[0,.64444,0,0,.5],53:[0,.64444,0,0,.5],54:[0,.64444,0,0,.5],55:[0,.64444,0,0,.5],56:[0,.64444,0,0,.5],57:[0,.64444,0,0,.5],58:[0,.43056,0,0,.27778],59:[.19444,.43056,0,0,.27778],60:[.0391,.5391,0,0,.77778],61:[-.13313,.36687,0,0,.77778],62:[.0391,.5391,0,0,.77778],63:[0,.69444,0,0,.47222],64:[0,.69444,0,0,.77778],65:[0,.68333,0,0,.75],66:[0,.68333,0,0,.70834],67:[0,.68333,0,0,.72222],68:[0,.68333,0,0,.76389],69:[0,.68333,0,0,.68056],70:[0,.68333,0,0,.65278],71:[0,.68333,0,0,.78472],72:[0,.68333,0,0,.75],73:[0,.68333,0,0,.36111],74:[0,.68333,0,0,.51389],75:[0,.68333,0,0,.77778],76:[0,.68333,0,0,.625],77:[0,.68333,0,0,.91667],78:[0,.68333,0,0,.75],79:[0,.68333,0,0,.77778],80:[0,.68333,0,0,.68056],81:[.19444,.68333,0,0,.77778],82:[0,.68333,0,0,.73611],83:[0,.68333,0,0,.55556],84:[0,.68333,0,0,.72222],85:[0,.68333,0,0,.75],86:[0,.68333,.01389,0,.75],87:[0,.68333,.01389,0,1.02778],88:[0,.68333,0,0,.75],89:[0,.68333,.025,0,.75],90:[0,.68333,0,0,.61111],91:[.25,.75,0,0,.27778],92:[.25,.75,0,0,.5],93:[.25,.75,0,0,.27778],94:[0,.69444,0,0,.5],95:[.31,.12056,.02778,0,.5],97:[0,.43056,0,0,.5],98:[0,.69444,0,0,.55556],99:[0,.43056,0,0,.44445],100:[0,.69444,0,0,.55556],101:[0,.43056,0,0,.44445],102:[0,.69444,.07778,0,.30556],103:[.19444,.43056,.01389,0,.5],104:[0,.69444,0,0,.55556],105:[0,.66786,0,0,.27778],106:[.19444,.66786,0,0,.30556],107:[0,.69444,0,0,.52778],108:[0,.69444,0,0,.27778],109:[0,.43056,0,0,.83334],110:[0,.43056,0,0,.55556],111:[0,.43056,0,0,.5],112:[.19444,.43056,0,0,.55556],113:[.19444,.43056,0,0,.52778],114:[0,.43056,0,0,.39167],115:[0,.43056,0,0,.39445],116:[0,.61508,0,0,.38889],117:[0,.43056,0,0,.55556],118:[0,.43056,.01389,0,.52778],119:[0,.43056,.01389,0,.72222],120:[0,.43056,0,0,.52778],121:[.19444,.43056,.01389,0,.52778],122:[0,.43056,0,0,.44445],123:[.25,.75,0,0,.5],124:[.25,.75,0,0,.27778],125:[.25,.75,0,0,.5],126:[.35,.31786,0,0,.5],160:[0,0,0,0,.25],163:[0,.69444,0,0,.76909],167:[.19444,.69444,0,0,.44445],168:[0,.66786,0,0,.5],172:[0,.43056,0,0,.66667],176:[0,.69444,0,0,.75],177:[.08333,.58333,0,0,.77778],182:[.19444,.69444,0,0,.61111],184:[.17014,0,0,0,.44445],198:[0,.68333,0,0,.90278],215:[.08333,.58333,0,0,.77778],216:[.04861,.73194,0,0,.77778],223:[0,.69444,0,0,.5],230:[0,.43056,0,0,.72222],247:[.08333,.58333,0,0,.77778],248:[.09722,.52778,0,0,.5],305:[0,.43056,0,0,.27778],338:[0,.68333,0,0,1.01389],339:[0,.43056,0,0,.77778],567:[.19444,.43056,0,0,.30556],710:[0,.69444,0,0,.5],711:[0,.62847,0,0,.5],713:[0,.56778,0,0,.5],714:[0,.69444,0,0,.5],715:[0,.69444,0,0,.5],728:[0,.69444,0,0,.5],729:[0,.66786,0,0,.27778],730:[0,.69444,0,0,.75],732:[0,.66786,0,0,.5],733:[0,.69444,0,0,.5],915:[0,.68333,0,0,.625],916:[0,.68333,0,0,.83334],920:[0,.68333,0,0,.77778],923:[0,.68333,0,0,.69445],926:[0,.68333,0,0,.66667],928:[0,.68333,0,0,.75],931:[0,.68333,0,0,.72222],933:[0,.68333,0,0,.77778],934:[0,.68333,0,0,.72222],936:[0,.68333,0,0,.77778],937:[0,.68333,0,0,.72222],8211:[0,.43056,.02778,0,.5],8212:[0,.43056,.02778,0,1],8216:[0,.69444,0,0,.27778],8217:[0,.69444,0,0,.27778],8220:[0,.69444,0,0,.5],8221:[0,.69444,0,0,.5],8224:[.19444,.69444,0,0,.44445],8225:[.19444,.69444,0,0,.44445],8230:[0,.123,0,0,1.172],8242:[0,.55556,0,0,.275],8407:[0,.71444,.15382,0,.5],8463:[0,.68889,0,0,.54028],8465:[0,.69444,0,0,.72222],8467:[0,.69444,0,.11111,.41667],8472:[.19444,.43056,0,.11111,.63646],8476:[0,.69444,0,0,.72222],8501:[0,.69444,0,0,.61111],8592:[-.13313,.36687,0,0,1],8593:[.19444,.69444,0,0,.5],8594:[-.13313,.36687,0,0,1],8595:[.19444,.69444,0,0,.5],8596:[-.13313,.36687,0,0,1],8597:[.25,.75,0,0,.5],8598:[.19444,.69444,0,0,1],8599:[.19444,.69444,0,0,1],8600:[.19444,.69444,0,0,1],8601:[.19444,.69444,0,0,1],8614:[.011,.511,0,0,1],8617:[.011,.511,0,0,1.126],8618:[.011,.511,0,0,1.126],8636:[-.13313,.36687,0,0,1],8637:[-.13313,.36687,0,0,1],8640:[-.13313,.36687,0,0,1],8641:[-.13313,.36687,0,0,1],8652:[.011,.671,0,0,1],8656:[-.13313,.36687,0,0,1],8657:[.19444,.69444,0,0,.61111],8658:[-.13313,.36687,0,0,1],8659:[.19444,.69444,0,0,.61111],8660:[-.13313,.36687,0,0,1],8661:[.25,.75,0,0,.61111],8704:[0,.69444,0,0,.55556],8706:[0,.69444,.05556,.08334,.5309],8707:[0,.69444,0,0,.55556],8709:[.05556,.75,0,0,.5],8711:[0,.68333,0,0,.83334],8712:[.0391,.5391,0,0,.66667],8715:[.0391,.5391,0,0,.66667],8722:[.08333,.58333,0,0,.77778],8723:[.08333,.58333,0,0,.77778],8725:[.25,.75,0,0,.5],8726:[.25,.75,0,0,.5],8727:[-.03472,.46528,0,0,.5],8728:[-.05555,.44445,0,0,.5],8729:[-.05555,.44445,0,0,.5],8730:[.2,.8,0,0,.83334],8733:[0,.43056,0,0,.77778],8734:[0,.43056,0,0,1],8736:[0,.69224,0,0,.72222],8739:[.25,.75,0,0,.27778],8741:[.25,.75,0,0,.5],8743:[0,.55556,0,0,.66667],8744:[0,.55556,0,0,.66667],8745:[0,.55556,0,0,.66667],8746:[0,.55556,0,0,.66667],8747:[.19444,.69444,.11111,0,.41667],8764:[-.13313,.36687,0,0,.77778],8768:[.19444,.69444,0,0,.27778],8771:[-.03625,.46375,0,0,.77778],8773:[-.022,.589,0,0,.778],8776:[-.01688,.48312,0,0,.77778],8781:[-.03625,.46375,0,0,.77778],8784:[-.133,.673,0,0,.778],8801:[-.03625,.46375,0,0,.77778],8804:[.13597,.63597,0,0,.77778],8805:[.13597,.63597,0,0,.77778],8810:[.0391,.5391,0,0,1],8811:[.0391,.5391,0,0,1],8826:[.0391,.5391,0,0,.77778],8827:[.0391,.5391,0,0,.77778],8834:[.0391,.5391,0,0,.77778],8835:[.0391,.5391,0,0,.77778],8838:[.13597,.63597,0,0,.77778],8839:[.13597,.63597,0,0,.77778],8846:[0,.55556,0,0,.66667],8849:[.13597,.63597,0,0,.77778],8850:[.13597,.63597,0,0,.77778],8851:[0,.55556,0,0,.66667],8852:[0,.55556,0,0,.66667],8853:[.08333,.58333,0,0,.77778],8854:[.08333,.58333,0,0,.77778],8855:[.08333,.58333,0,0,.77778],8856:[.08333,.58333,0,0,.77778],8857:[.08333,.58333,0,0,.77778],8866:[0,.69444,0,0,.61111],8867:[0,.69444,0,0,.61111],8868:[0,.69444,0,0,.77778],8869:[0,.69444,0,0,.77778],8872:[.249,.75,0,0,.867],8900:[-.05555,.44445,0,0,.5],8901:[-.05555,.44445,0,0,.27778],8902:[-.03472,.46528,0,0,.5],8904:[.005,.505,0,0,.9],8942:[.03,.903,0,0,.278],8943:[-.19,.313,0,0,1.172],8945:[-.1,.823,0,0,1.282],8968:[.25,.75,0,0,.44445],8969:[.25,.75,0,0,.44445],8970:[.25,.75,0,0,.44445],8971:[.25,.75,0,0,.44445],8994:[-.14236,.35764,0,0,1],8995:[-.14236,.35764,0,0,1],9136:[.244,.744,0,0,.412],9137:[.244,.745,0,0,.412],9651:[.19444,.69444,0,0,.88889],9657:[-.03472,.46528,0,0,.5],9661:[.19444,.69444,0,0,.88889],9667:[-.03472,.46528,0,0,.5],9711:[.19444,.69444,0,0,1],9824:[.12963,.69444,0,0,.77778],9825:[.12963,.69444,0,0,.77778],9826:[.12963,.69444,0,0,.77778],9827:[.12963,.69444,0,0,.77778],9837:[0,.75,0,0,.38889],9838:[.19444,.69444,0,0,.38889],9839:[.19444,.69444,0,0,.38889],10216:[.25,.75,0,0,.38889],10217:[.25,.75,0,0,.38889],10222:[.244,.744,0,0,.412],10223:[.244,.745,0,0,.412],10229:[.011,.511,0,0,1.609],10230:[.011,.511,0,0,1.638],10231:[.011,.511,0,0,1.859],10232:[.024,.525,0,0,1.609],10233:[.024,.525,0,0,1.638],10234:[.024,.525,0,0,1.858],10236:[.011,.511,0,0,1.638],10815:[0,.68333,0,0,.75],10927:[.13597,.63597,0,0,.77778],10928:[.13597,.63597,0,0,.77778],57376:[.19444,.69444,0,0,0]},"Math-BoldItalic":{32:[0,0,0,0,.25],48:[0,.44444,0,0,.575],49:[0,.44444,0,0,.575],50:[0,.44444,0,0,.575],51:[.19444,.44444,0,0,.575],52:[.19444,.44444,0,0,.575],53:[.19444,.44444,0,0,.575],54:[0,.64444,0,0,.575],55:[.19444,.44444,0,0,.575],56:[0,.64444,0,0,.575],57:[.19444,.44444,0,0,.575],65:[0,.68611,0,0,.86944],66:[0,.68611,.04835,0,.8664],67:[0,.68611,.06979,0,.81694],68:[0,.68611,.03194,0,.93812],69:[0,.68611,.05451,0,.81007],70:[0,.68611,.15972,0,.68889],71:[0,.68611,0,0,.88673],72:[0,.68611,.08229,0,.98229],73:[0,.68611,.07778,0,.51111],74:[0,.68611,.10069,0,.63125],75:[0,.68611,.06979,0,.97118],76:[0,.68611,0,0,.75555],77:[0,.68611,.11424,0,1.14201],78:[0,.68611,.11424,0,.95034],79:[0,.68611,.03194,0,.83666],80:[0,.68611,.15972,0,.72309],81:[.19444,.68611,0,0,.86861],82:[0,.68611,.00421,0,.87235],83:[0,.68611,.05382,0,.69271],84:[0,.68611,.15972,0,.63663],85:[0,.68611,.11424,0,.80027],86:[0,.68611,.25555,0,.67778],87:[0,.68611,.15972,0,1.09305],88:[0,.68611,.07778,0,.94722],89:[0,.68611,.25555,0,.67458],90:[0,.68611,.06979,0,.77257],97:[0,.44444,0,0,.63287],98:[0,.69444,0,0,.52083],99:[0,.44444,0,0,.51342],100:[0,.69444,0,0,.60972],101:[0,.44444,0,0,.55361],102:[.19444,.69444,.11042,0,.56806],103:[.19444,.44444,.03704,0,.5449],104:[0,.69444,0,0,.66759],105:[0,.69326,0,0,.4048],106:[.19444,.69326,.0622,0,.47083],107:[0,.69444,.01852,0,.6037],108:[0,.69444,.0088,0,.34815],109:[0,.44444,0,0,1.0324],110:[0,.44444,0,0,.71296],111:[0,.44444,0,0,.58472],112:[.19444,.44444,0,0,.60092],113:[.19444,.44444,.03704,0,.54213],114:[0,.44444,.03194,0,.5287],115:[0,.44444,0,0,.53125],116:[0,.63492,0,0,.41528],117:[0,.44444,0,0,.68102],118:[0,.44444,.03704,0,.56666],119:[0,.44444,.02778,0,.83148],120:[0,.44444,0,0,.65903],121:[.19444,.44444,.03704,0,.59028],122:[0,.44444,.04213,0,.55509],160:[0,0,0,0,.25],915:[0,.68611,.15972,0,.65694],916:[0,.68611,0,0,.95833],920:[0,.68611,.03194,0,.86722],923:[0,.68611,0,0,.80555],926:[0,.68611,.07458,0,.84125],928:[0,.68611,.08229,0,.98229],931:[0,.68611,.05451,0,.88507],933:[0,.68611,.15972,0,.67083],934:[0,.68611,0,0,.76666],936:[0,.68611,.11653,0,.71402],937:[0,.68611,.04835,0,.8789],945:[0,.44444,0,0,.76064],946:[.19444,.69444,.03403,0,.65972],947:[.19444,.44444,.06389,0,.59003],948:[0,.69444,.03819,0,.52222],949:[0,.44444,0,0,.52882],950:[.19444,.69444,.06215,0,.50833],951:[.19444,.44444,.03704,0,.6],952:[0,.69444,.03194,0,.5618],953:[0,.44444,0,0,.41204],954:[0,.44444,0,0,.66759],955:[0,.69444,0,0,.67083],956:[.19444,.44444,0,0,.70787],957:[0,.44444,.06898,0,.57685],958:[.19444,.69444,.03021,0,.50833],959:[0,.44444,0,0,.58472],960:[0,.44444,.03704,0,.68241],961:[.19444,.44444,0,0,.6118],962:[.09722,.44444,.07917,0,.42361],963:[0,.44444,.03704,0,.68588],964:[0,.44444,.13472,0,.52083],965:[0,.44444,.03704,0,.63055],966:[.19444,.44444,0,0,.74722],967:[.19444,.44444,0,0,.71805],968:[.19444,.69444,.03704,0,.75833],969:[0,.44444,.03704,0,.71782],977:[0,.69444,0,0,.69155],981:[.19444,.69444,0,0,.7125],982:[0,.44444,.03194,0,.975],1009:[.19444,.44444,0,0,.6118],1013:[0,.44444,0,0,.48333],57649:[0,.44444,0,0,.39352],57911:[.19444,.44444,0,0,.43889]},"Math-Italic":{32:[0,0,0,0,.25],48:[0,.43056,0,0,.5],49:[0,.43056,0,0,.5],50:[0,.43056,0,0,.5],51:[.19444,.43056,0,0,.5],52:[.19444,.43056,0,0,.5],53:[.19444,.43056,0,0,.5],54:[0,.64444,0,0,.5],55:[.19444,.43056,0,0,.5],56:[0,.64444,0,0,.5],57:[.19444,.43056,0,0,.5],65:[0,.68333,0,.13889,.75],66:[0,.68333,.05017,.08334,.75851],67:[0,.68333,.07153,.08334,.71472],68:[0,.68333,.02778,.05556,.82792],69:[0,.68333,.05764,.08334,.7382],70:[0,.68333,.13889,.08334,.64306],71:[0,.68333,0,.08334,.78625],72:[0,.68333,.08125,.05556,.83125],73:[0,.68333,.07847,.11111,.43958],74:[0,.68333,.09618,.16667,.55451],75:[0,.68333,.07153,.05556,.84931],76:[0,.68333,0,.02778,.68056],77:[0,.68333,.10903,.08334,.97014],78:[0,.68333,.10903,.08334,.80347],79:[0,.68333,.02778,.08334,.76278],80:[0,.68333,.13889,.08334,.64201],81:[.19444,.68333,0,.08334,.79056],82:[0,.68333,.00773,.08334,.75929],83:[0,.68333,.05764,.08334,.6132],84:[0,.68333,.13889,.08334,.58438],85:[0,.68333,.10903,.02778,.68278],86:[0,.68333,.22222,0,.58333],87:[0,.68333,.13889,0,.94445],88:[0,.68333,.07847,.08334,.82847],89:[0,.68333,.22222,0,.58056],90:[0,.68333,.07153,.08334,.68264],97:[0,.43056,0,0,.52859],98:[0,.69444,0,0,.42917],99:[0,.43056,0,.05556,.43276],100:[0,.69444,0,.16667,.52049],101:[0,.43056,0,.05556,.46563],102:[.19444,.69444,.10764,.16667,.48959],103:[.19444,.43056,.03588,.02778,.47697],104:[0,.69444,0,0,.57616],105:[0,.65952,0,0,.34451],106:[.19444,.65952,.05724,0,.41181],107:[0,.69444,.03148,0,.5206],108:[0,.69444,.01968,.08334,.29838],109:[0,.43056,0,0,.87801],110:[0,.43056,0,0,.60023],111:[0,.43056,0,.05556,.48472],112:[.19444,.43056,0,.08334,.50313],113:[.19444,.43056,.03588,.08334,.44641],114:[0,.43056,.02778,.05556,.45116],115:[0,.43056,0,.05556,.46875],116:[0,.61508,0,.08334,.36111],117:[0,.43056,0,.02778,.57246],118:[0,.43056,.03588,.02778,.48472],119:[0,.43056,.02691,.08334,.71592],120:[0,.43056,0,.02778,.57153],121:[.19444,.43056,.03588,.05556,.49028],122:[0,.43056,.04398,.05556,.46505],160:[0,0,0,0,.25],915:[0,.68333,.13889,.08334,.61528],916:[0,.68333,0,.16667,.83334],920:[0,.68333,.02778,.08334,.76278],923:[0,.68333,0,.16667,.69445],926:[0,.68333,.07569,.08334,.74236],928:[0,.68333,.08125,.05556,.83125],931:[0,.68333,.05764,.08334,.77986],933:[0,.68333,.13889,.05556,.58333],934:[0,.68333,0,.08334,.66667],936:[0,.68333,.11,.05556,.61222],937:[0,.68333,.05017,.08334,.7724],945:[0,.43056,.0037,.02778,.6397],946:[.19444,.69444,.05278,.08334,.56563],947:[.19444,.43056,.05556,0,.51773],948:[0,.69444,.03785,.05556,.44444],949:[0,.43056,0,.08334,.46632],950:[.19444,.69444,.07378,.08334,.4375],951:[.19444,.43056,.03588,.05556,.49653],952:[0,.69444,.02778,.08334,.46944],953:[0,.43056,0,.05556,.35394],954:[0,.43056,0,0,.57616],955:[0,.69444,0,0,.58334],956:[.19444,.43056,0,.02778,.60255],957:[0,.43056,.06366,.02778,.49398],958:[.19444,.69444,.04601,.11111,.4375],959:[0,.43056,0,.05556,.48472],960:[0,.43056,.03588,0,.57003],961:[.19444,.43056,0,.08334,.51702],962:[.09722,.43056,.07986,.08334,.36285],963:[0,.43056,.03588,0,.57141],964:[0,.43056,.1132,.02778,.43715],965:[0,.43056,.03588,.02778,.54028],966:[.19444,.43056,0,.08334,.65417],967:[.19444,.43056,0,.05556,.62569],968:[.19444,.69444,.03588,.11111,.65139],969:[0,.43056,.03588,0,.62245],977:[0,.69444,0,.08334,.59144],981:[.19444,.69444,0,.08334,.59583],982:[0,.43056,.02778,0,.82813],1009:[.19444,.43056,0,.08334,.51702],1013:[0,.43056,0,.05556,.4059],57649:[0,.43056,0,.02778,.32246],57911:[.19444,.43056,0,.08334,.38403]},"SansSerif-Bold":{32:[0,0,0,0,.25],33:[0,.69444,0,0,.36667],34:[0,.69444,0,0,.55834],35:[.19444,.69444,0,0,.91667],36:[.05556,.75,0,0,.55],37:[.05556,.75,0,0,1.02912],38:[0,.69444,0,0,.83056],39:[0,.69444,0,0,.30556],40:[.25,.75,0,0,.42778],41:[.25,.75,0,0,.42778],42:[0,.75,0,0,.55],43:[.11667,.61667,0,0,.85556],44:[.10556,.13056,0,0,.30556],45:[0,.45833,0,0,.36667],46:[0,.13056,0,0,.30556],47:[.25,.75,0,0,.55],48:[0,.69444,0,0,.55],49:[0,.69444,0,0,.55],50:[0,.69444,0,0,.55],51:[0,.69444,0,0,.55],52:[0,.69444,0,0,.55],53:[0,.69444,0,0,.55],54:[0,.69444,0,0,.55],55:[0,.69444,0,0,.55],56:[0,.69444,0,0,.55],57:[0,.69444,0,0,.55],58:[0,.45833,0,0,.30556],59:[.10556,.45833,0,0,.30556],61:[-.09375,.40625,0,0,.85556],63:[0,.69444,0,0,.51945],64:[0,.69444,0,0,.73334],65:[0,.69444,0,0,.73334],66:[0,.69444,0,0,.73334],67:[0,.69444,0,0,.70278],68:[0,.69444,0,0,.79445],69:[0,.69444,0,0,.64167],70:[0,.69444,0,0,.61111],71:[0,.69444,0,0,.73334],72:[0,.69444,0,0,.79445],73:[0,.69444,0,0,.33056],74:[0,.69444,0,0,.51945],75:[0,.69444,0,0,.76389],76:[0,.69444,0,0,.58056],77:[0,.69444,0,0,.97778],78:[0,.69444,0,0,.79445],79:[0,.69444,0,0,.79445],80:[0,.69444,0,0,.70278],81:[.10556,.69444,0,0,.79445],82:[0,.69444,0,0,.70278],83:[0,.69444,0,0,.61111],84:[0,.69444,0,0,.73334],85:[0,.69444,0,0,.76389],86:[0,.69444,.01528,0,.73334],87:[0,.69444,.01528,0,1.03889],88:[0,.69444,0,0,.73334],89:[0,.69444,.0275,0,.73334],90:[0,.69444,0,0,.67223],91:[.25,.75,0,0,.34306],93:[.25,.75,0,0,.34306],94:[0,.69444,0,0,.55],95:[.35,.10833,.03056,0,.55],97:[0,.45833,0,0,.525],98:[0,.69444,0,0,.56111],99:[0,.45833,0,0,.48889],100:[0,.69444,0,0,.56111],101:[0,.45833,0,0,.51111],102:[0,.69444,.07639,0,.33611],103:[.19444,.45833,.01528,0,.55],104:[0,.69444,0,0,.56111],105:[0,.69444,0,0,.25556],106:[.19444,.69444,0,0,.28611],107:[0,.69444,0,0,.53056],108:[0,.69444,0,0,.25556],109:[0,.45833,0,0,.86667],110:[0,.45833,0,0,.56111],111:[0,.45833,0,0,.55],112:[.19444,.45833,0,0,.56111],113:[.19444,.45833,0,0,.56111],114:[0,.45833,.01528,0,.37222],115:[0,.45833,0,0,.42167],116:[0,.58929,0,0,.40417],117:[0,.45833,0,0,.56111],118:[0,.45833,.01528,0,.5],119:[0,.45833,.01528,0,.74445],120:[0,.45833,0,0,.5],121:[.19444,.45833,.01528,0,.5],122:[0,.45833,0,0,.47639],126:[.35,.34444,0,0,.55],160:[0,0,0,0,.25],168:[0,.69444,0,0,.55],176:[0,.69444,0,0,.73334],180:[0,.69444,0,0,.55],184:[.17014,0,0,0,.48889],305:[0,.45833,0,0,.25556],567:[.19444,.45833,0,0,.28611],710:[0,.69444,0,0,.55],711:[0,.63542,0,0,.55],713:[0,.63778,0,0,.55],728:[0,.69444,0,0,.55],729:[0,.69444,0,0,.30556],730:[0,.69444,0,0,.73334],732:[0,.69444,0,0,.55],733:[0,.69444,0,0,.55],915:[0,.69444,0,0,.58056],916:[0,.69444,0,0,.91667],920:[0,.69444,0,0,.85556],923:[0,.69444,0,0,.67223],926:[0,.69444,0,0,.73334],928:[0,.69444,0,0,.79445],931:[0,.69444,0,0,.79445],933:[0,.69444,0,0,.85556],934:[0,.69444,0,0,.79445],936:[0,.69444,0,0,.85556],937:[0,.69444,0,0,.79445],8211:[0,.45833,.03056,0,.55],8212:[0,.45833,.03056,0,1.10001],8216:[0,.69444,0,0,.30556],8217:[0,.69444,0,0,.30556],8220:[0,.69444,0,0,.55834],8221:[0,.69444,0,0,.55834]},"SansSerif-Italic":{32:[0,0,0,0,.25],33:[0,.69444,.05733,0,.31945],34:[0,.69444,.00316,0,.5],35:[.19444,.69444,.05087,0,.83334],36:[.05556,.75,.11156,0,.5],37:[.05556,.75,.03126,0,.83334],38:[0,.69444,.03058,0,.75834],39:[0,.69444,.07816,0,.27778],40:[.25,.75,.13164,0,.38889],41:[.25,.75,.02536,0,.38889],42:[0,.75,.11775,0,.5],43:[.08333,.58333,.02536,0,.77778],44:[.125,.08333,0,0,.27778],45:[0,.44444,.01946,0,.33333],46:[0,.08333,0,0,.27778],47:[.25,.75,.13164,0,.5],48:[0,.65556,.11156,0,.5],49:[0,.65556,.11156,0,.5],50:[0,.65556,.11156,0,.5],51:[0,.65556,.11156,0,.5],52:[0,.65556,.11156,0,.5],53:[0,.65556,.11156,0,.5],54:[0,.65556,.11156,0,.5],55:[0,.65556,.11156,0,.5],56:[0,.65556,.11156,0,.5],57:[0,.65556,.11156,0,.5],58:[0,.44444,.02502,0,.27778],59:[.125,.44444,.02502,0,.27778],61:[-.13,.37,.05087,0,.77778],63:[0,.69444,.11809,0,.47222],64:[0,.69444,.07555,0,.66667],65:[0,.69444,0,0,.66667],66:[0,.69444,.08293,0,.66667],67:[0,.69444,.11983,0,.63889],68:[0,.69444,.07555,0,.72223],69:[0,.69444,.11983,0,.59722],70:[0,.69444,.13372,0,.56945],71:[0,.69444,.11983,0,.66667],72:[0,.69444,.08094,0,.70834],73:[0,.69444,.13372,0,.27778],74:[0,.69444,.08094,0,.47222],75:[0,.69444,.11983,0,.69445],76:[0,.69444,0,0,.54167],77:[0,.69444,.08094,0,.875],78:[0,.69444,.08094,0,.70834],79:[0,.69444,.07555,0,.73611],80:[0,.69444,.08293,0,.63889],81:[.125,.69444,.07555,0,.73611],82:[0,.69444,.08293,0,.64584],83:[0,.69444,.09205,0,.55556],84:[0,.69444,.13372,0,.68056],85:[0,.69444,.08094,0,.6875],86:[0,.69444,.1615,0,.66667],87:[0,.69444,.1615,0,.94445],88:[0,.69444,.13372,0,.66667],89:[0,.69444,.17261,0,.66667],90:[0,.69444,.11983,0,.61111],91:[.25,.75,.15942,0,.28889],93:[.25,.75,.08719,0,.28889],94:[0,.69444,.0799,0,.5],95:[.35,.09444,.08616,0,.5],97:[0,.44444,.00981,0,.48056],98:[0,.69444,.03057,0,.51667],99:[0,.44444,.08336,0,.44445],100:[0,.69444,.09483,0,.51667],101:[0,.44444,.06778,0,.44445],102:[0,.69444,.21705,0,.30556],103:[.19444,.44444,.10836,0,.5],104:[0,.69444,.01778,0,.51667],105:[0,.67937,.09718,0,.23889],106:[.19444,.67937,.09162,0,.26667],107:[0,.69444,.08336,0,.48889],108:[0,.69444,.09483,0,.23889],109:[0,.44444,.01778,0,.79445],110:[0,.44444,.01778,0,.51667],111:[0,.44444,.06613,0,.5],112:[.19444,.44444,.0389,0,.51667],113:[.19444,.44444,.04169,0,.51667],114:[0,.44444,.10836,0,.34167],115:[0,.44444,.0778,0,.38333],116:[0,.57143,.07225,0,.36111],117:[0,.44444,.04169,0,.51667],118:[0,.44444,.10836,0,.46111],119:[0,.44444,.10836,0,.68334],120:[0,.44444,.09169,0,.46111],121:[.19444,.44444,.10836,0,.46111],122:[0,.44444,.08752,0,.43472],126:[.35,.32659,.08826,0,.5],160:[0,0,0,0,.25],168:[0,.67937,.06385,0,.5],176:[0,.69444,0,0,.73752],184:[.17014,0,0,0,.44445],305:[0,.44444,.04169,0,.23889],567:[.19444,.44444,.04169,0,.26667],710:[0,.69444,.0799,0,.5],711:[0,.63194,.08432,0,.5],713:[0,.60889,.08776,0,.5],714:[0,.69444,.09205,0,.5],715:[0,.69444,0,0,.5],728:[0,.69444,.09483,0,.5],729:[0,.67937,.07774,0,.27778],730:[0,.69444,0,0,.73752],732:[0,.67659,.08826,0,.5],733:[0,.69444,.09205,0,.5],915:[0,.69444,.13372,0,.54167],916:[0,.69444,0,0,.83334],920:[0,.69444,.07555,0,.77778],923:[0,.69444,0,0,.61111],926:[0,.69444,.12816,0,.66667],928:[0,.69444,.08094,0,.70834],931:[0,.69444,.11983,0,.72222],933:[0,.69444,.09031,0,.77778],934:[0,.69444,.04603,0,.72222],936:[0,.69444,.09031,0,.77778],937:[0,.69444,.08293,0,.72222],8211:[0,.44444,.08616,0,.5],8212:[0,.44444,.08616,0,1],8216:[0,.69444,.07816,0,.27778],8217:[0,.69444,.07816,0,.27778],8220:[0,.69444,.14205,0,.5],8221:[0,.69444,.00316,0,.5]},"SansSerif-Regular":{32:[0,0,0,0,.25],33:[0,.69444,0,0,.31945],34:[0,.69444,0,0,.5],35:[.19444,.69444,0,0,.83334],36:[.05556,.75,0,0,.5],37:[.05556,.75,0,0,.83334],38:[0,.69444,0,0,.75834],39:[0,.69444,0,0,.27778],40:[.25,.75,0,0,.38889],41:[.25,.75,0,0,.38889],42:[0,.75,0,0,.5],43:[.08333,.58333,0,0,.77778],44:[.125,.08333,0,0,.27778],45:[0,.44444,0,0,.33333],46:[0,.08333,0,0,.27778],47:[.25,.75,0,0,.5],48:[0,.65556,0,0,.5],49:[0,.65556,0,0,.5],50:[0,.65556,0,0,.5],51:[0,.65556,0,0,.5],52:[0,.65556,0,0,.5],53:[0,.65556,0,0,.5],54:[0,.65556,0,0,.5],55:[0,.65556,0,0,.5],56:[0,.65556,0,0,.5],57:[0,.65556,0,0,.5],58:[0,.44444,0,0,.27778],59:[.125,.44444,0,0,.27778],61:[-.13,.37,0,0,.77778],63:[0,.69444,0,0,.47222],64:[0,.69444,0,0,.66667],65:[0,.69444,0,0,.66667],66:[0,.69444,0,0,.66667],67:[0,.69444,0,0,.63889],68:[0,.69444,0,0,.72223],69:[0,.69444,0,0,.59722],70:[0,.69444,0,0,.56945],71:[0,.69444,0,0,.66667],72:[0,.69444,0,0,.70834],73:[0,.69444,0,0,.27778],74:[0,.69444,0,0,.47222],75:[0,.69444,0,0,.69445],76:[0,.69444,0,0,.54167],77:[0,.69444,0,0,.875],78:[0,.69444,0,0,.70834],79:[0,.69444,0,0,.73611],80:[0,.69444,0,0,.63889],81:[.125,.69444,0,0,.73611],82:[0,.69444,0,0,.64584],83:[0,.69444,0,0,.55556],84:[0,.69444,0,0,.68056],85:[0,.69444,0,0,.6875],86:[0,.69444,.01389,0,.66667],87:[0,.69444,.01389,0,.94445],88:[0,.69444,0,0,.66667],89:[0,.69444,.025,0,.66667],90:[0,.69444,0,0,.61111],91:[.25,.75,0,0,.28889],93:[.25,.75,0,0,.28889],94:[0,.69444,0,0,.5],95:[.35,.09444,.02778,0,.5],97:[0,.44444,0,0,.48056],98:[0,.69444,0,0,.51667],99:[0,.44444,0,0,.44445],100:[0,.69444,0,0,.51667],101:[0,.44444,0,0,.44445],102:[0,.69444,.06944,0,.30556],103:[.19444,.44444,.01389,0,.5],104:[0,.69444,0,0,.51667],105:[0,.67937,0,0,.23889],106:[.19444,.67937,0,0,.26667],107:[0,.69444,0,0,.48889],108:[0,.69444,0,0,.23889],109:[0,.44444,0,0,.79445],110:[0,.44444,0,0,.51667],111:[0,.44444,0,0,.5],112:[.19444,.44444,0,0,.51667],113:[.19444,.44444,0,0,.51667],114:[0,.44444,.01389,0,.34167],115:[0,.44444,0,0,.38333],116:[0,.57143,0,0,.36111],117:[0,.44444,0,0,.51667],118:[0,.44444,.01389,0,.46111],119:[0,.44444,.01389,0,.68334],120:[0,.44444,0,0,.46111],121:[.19444,.44444,.01389,0,.46111],122:[0,.44444,0,0,.43472],126:[.35,.32659,0,0,.5],160:[0,0,0,0,.25],168:[0,.67937,0,0,.5],176:[0,.69444,0,0,.66667],184:[.17014,0,0,0,.44445],305:[0,.44444,0,0,.23889],567:[.19444,.44444,0,0,.26667],710:[0,.69444,0,0,.5],711:[0,.63194,0,0,.5],713:[0,.60889,0,0,.5],714:[0,.69444,0,0,.5],715:[0,.69444,0,0,.5],728:[0,.69444,0,0,.5],729:[0,.67937,0,0,.27778],730:[0,.69444,0,0,.66667],732:[0,.67659,0,0,.5],733:[0,.69444,0,0,.5],915:[0,.69444,0,0,.54167],916:[0,.69444,0,0,.83334],920:[0,.69444,0,0,.77778],923:[0,.69444,0,0,.61111],926:[0,.69444,0,0,.66667],928:[0,.69444,0,0,.70834],931:[0,.69444,0,0,.72222],933:[0,.69444,0,0,.77778],934:[0,.69444,0,0,.72222],936:[0,.69444,0,0,.77778],937:[0,.69444,0,0,.72222],8211:[0,.44444,.02778,0,.5],8212:[0,.44444,.02778,0,1],8216:[0,.69444,0,0,.27778],8217:[0,.69444,0,0,.27778],8220:[0,.69444,0,0,.5],8221:[0,.69444,0,0,.5]},"Script-Regular":{32:[0,0,0,0,.25],65:[0,.7,.22925,0,.80253],66:[0,.7,.04087,0,.90757],67:[0,.7,.1689,0,.66619],68:[0,.7,.09371,0,.77443],69:[0,.7,.18583,0,.56162],70:[0,.7,.13634,0,.89544],71:[0,.7,.17322,0,.60961],72:[0,.7,.29694,0,.96919],73:[0,.7,.19189,0,.80907],74:[.27778,.7,.19189,0,1.05159],75:[0,.7,.31259,0,.91364],76:[0,.7,.19189,0,.87373],77:[0,.7,.15981,0,1.08031],78:[0,.7,.3525,0,.9015],79:[0,.7,.08078,0,.73787],80:[0,.7,.08078,0,1.01262],81:[0,.7,.03305,0,.88282],82:[0,.7,.06259,0,.85],83:[0,.7,.19189,0,.86767],84:[0,.7,.29087,0,.74697],85:[0,.7,.25815,0,.79996],86:[0,.7,.27523,0,.62204],87:[0,.7,.27523,0,.80532],88:[0,.7,.26006,0,.94445],89:[0,.7,.2939,0,.70961],90:[0,.7,.24037,0,.8212],160:[0,0,0,0,.25]},"Size1-Regular":{32:[0,0,0,0,.25],40:[.35001,.85,0,0,.45834],41:[.35001,.85,0,0,.45834],47:[.35001,.85,0,0,.57778],91:[.35001,.85,0,0,.41667],92:[.35001,.85,0,0,.57778],93:[.35001,.85,0,0,.41667],123:[.35001,.85,0,0,.58334],125:[.35001,.85,0,0,.58334],160:[0,0,0,0,.25],710:[0,.72222,0,0,.55556],732:[0,.72222,0,0,.55556],770:[0,.72222,0,0,.55556],771:[0,.72222,0,0,.55556],8214:[-99e-5,.601,0,0,.77778],8593:[1e-5,.6,0,0,.66667],8595:[1e-5,.6,0,0,.66667],8657:[1e-5,.6,0,0,.77778],8659:[1e-5,.6,0,0,.77778],8719:[.25001,.75,0,0,.94445],8720:[.25001,.75,0,0,.94445],8721:[.25001,.75,0,0,1.05556],8730:[.35001,.85,0,0,1],8739:[-.00599,.606,0,0,.33333],8741:[-.00599,.606,0,0,.55556],8747:[.30612,.805,.19445,0,.47222],8748:[.306,.805,.19445,0,.47222],8749:[.306,.805,.19445,0,.47222],8750:[.30612,.805,.19445,0,.47222],8896:[.25001,.75,0,0,.83334],8897:[.25001,.75,0,0,.83334],8898:[.25001,.75,0,0,.83334],8899:[.25001,.75,0,0,.83334],8968:[.35001,.85,0,0,.47222],8969:[.35001,.85,0,0,.47222],8970:[.35001,.85,0,0,.47222],8971:[.35001,.85,0,0,.47222],9168:[-99e-5,.601,0,0,.66667],10216:[.35001,.85,0,0,.47222],10217:[.35001,.85,0,0,.47222],10752:[.25001,.75,0,0,1.11111],10753:[.25001,.75,0,0,1.11111],10754:[.25001,.75,0,0,1.11111],10756:[.25001,.75,0,0,.83334],10758:[.25001,.75,0,0,.83334]},"Size2-Regular":{32:[0,0,0,0,.25],40:[.65002,1.15,0,0,.59722],41:[.65002,1.15,0,0,.59722],47:[.65002,1.15,0,0,.81111],91:[.65002,1.15,0,0,.47222],92:[.65002,1.15,0,0,.81111],93:[.65002,1.15,0,0,.47222],123:[.65002,1.15,0,0,.66667],125:[.65002,1.15,0,0,.66667],160:[0,0,0,0,.25],710:[0,.75,0,0,1],732:[0,.75,0,0,1],770:[0,.75,0,0,1],771:[0,.75,0,0,1],8719:[.55001,1.05,0,0,1.27778],8720:[.55001,1.05,0,0,1.27778],8721:[.55001,1.05,0,0,1.44445],8730:[.65002,1.15,0,0,1],8747:[.86225,1.36,.44445,0,.55556],8748:[.862,1.36,.44445,0,.55556],8749:[.862,1.36,.44445,0,.55556],8750:[.86225,1.36,.44445,0,.55556],8896:[.55001,1.05,0,0,1.11111],8897:[.55001,1.05,0,0,1.11111],8898:[.55001,1.05,0,0,1.11111],8899:[.55001,1.05,0,0,1.11111],8968:[.65002,1.15,0,0,.52778],8969:[.65002,1.15,0,0,.52778],8970:[.65002,1.15,0,0,.52778],8971:[.65002,1.15,0,0,.52778],10216:[.65002,1.15,0,0,.61111],10217:[.65002,1.15,0,0,.61111],10752:[.55001,1.05,0,0,1.51112],10753:[.55001,1.05,0,0,1.51112],10754:[.55001,1.05,0,0,1.51112],10756:[.55001,1.05,0,0,1.11111],10758:[.55001,1.05,0,0,1.11111]},"Size3-Regular":{32:[0,0,0,0,.25],40:[.95003,1.45,0,0,.73611],41:[.95003,1.45,0,0,.73611],47:[.95003,1.45,0,0,1.04445],91:[.95003,1.45,0,0,.52778],92:[.95003,1.45,0,0,1.04445],93:[.95003,1.45,0,0,.52778],123:[.95003,1.45,0,0,.75],125:[.95003,1.45,0,0,.75],160:[0,0,0,0,.25],710:[0,.75,0,0,1.44445],732:[0,.75,0,0,1.44445],770:[0,.75,0,0,1.44445],771:[0,.75,0,0,1.44445],8730:[.95003,1.45,0,0,1],8968:[.95003,1.45,0,0,.58334],8969:[.95003,1.45,0,0,.58334],8970:[.95003,1.45,0,0,.58334],8971:[.95003,1.45,0,0,.58334],10216:[.95003,1.45,0,0,.75],10217:[.95003,1.45,0,0,.75]},"Size4-Regular":{32:[0,0,0,0,.25],40:[1.25003,1.75,0,0,.79167],41:[1.25003,1.75,0,0,.79167],47:[1.25003,1.75,0,0,1.27778],91:[1.25003,1.75,0,0,.58334],92:[1.25003,1.75,0,0,1.27778],93:[1.25003,1.75,0,0,.58334],123:[1.25003,1.75,0,0,.80556],125:[1.25003,1.75,0,0,.80556],160:[0,0,0,0,.25],710:[0,.825,0,0,1.8889],732:[0,.825,0,0,1.8889],770:[0,.825,0,0,1.8889],771:[0,.825,0,0,1.8889],8730:[1.25003,1.75,0,0,1],8968:[1.25003,1.75,0,0,.63889],8969:[1.25003,1.75,0,0,.63889],8970:[1.25003,1.75,0,0,.63889],8971:[1.25003,1.75,0,0,.63889],9115:[.64502,1.155,0,0,.875],9116:[1e-5,.6,0,0,.875],9117:[.64502,1.155,0,0,.875],9118:[.64502,1.155,0,0,.875],9119:[1e-5,.6,0,0,.875],9120:[.64502,1.155,0,0,.875],9121:[.64502,1.155,0,0,.66667],9122:[-99e-5,.601,0,0,.66667],9123:[.64502,1.155,0,0,.66667],9124:[.64502,1.155,0,0,.66667],9125:[-99e-5,.601,0,0,.66667],9126:[.64502,1.155,0,0,.66667],9127:[1e-5,.9,0,0,.88889],9128:[.65002,1.15,0,0,.88889],9129:[.90001,0,0,0,.88889],9130:[0,.3,0,0,.88889],9131:[1e-5,.9,0,0,.88889],9132:[.65002,1.15,0,0,.88889],9133:[.90001,0,0,0,.88889],9143:[.88502,.915,0,0,1.05556],10216:[1.25003,1.75,0,0,.80556],10217:[1.25003,1.75,0,0,.80556],57344:[-.00499,.605,0,0,1.05556],57345:[-.00499,.605,0,0,1.05556],57680:[0,.12,0,0,.45],57681:[0,.12,0,0,.45],57682:[0,.12,0,0,.45],57683:[0,.12,0,0,.45]},"Typewriter-Regular":{32:[0,0,0,0,.525],33:[0,.61111,0,0,.525],34:[0,.61111,0,0,.525],35:[0,.61111,0,0,.525],36:[.08333,.69444,0,0,.525],37:[.08333,.69444,0,0,.525],38:[0,.61111,0,0,.525],39:[0,.61111,0,0,.525],40:[.08333,.69444,0,0,.525],41:[.08333,.69444,0,0,.525],42:[0,.52083,0,0,.525],43:[-.08056,.53055,0,0,.525],44:[.13889,.125,0,0,.525],45:[-.08056,.53055,0,0,.525],46:[0,.125,0,0,.525],47:[.08333,.69444,0,0,.525],48:[0,.61111,0,0,.525],49:[0,.61111,0,0,.525],50:[0,.61111,0,0,.525],51:[0,.61111,0,0,.525],52:[0,.61111,0,0,.525],53:[0,.61111,0,0,.525],54:[0,.61111,0,0,.525],55:[0,.61111,0,0,.525],56:[0,.61111,0,0,.525],57:[0,.61111,0,0,.525],58:[0,.43056,0,0,.525],59:[.13889,.43056,0,0,.525],60:[-.05556,.55556,0,0,.525],61:[-.19549,.41562,0,0,.525],62:[-.05556,.55556,0,0,.525],63:[0,.61111,0,0,.525],64:[0,.61111,0,0,.525],65:[0,.61111,0,0,.525],66:[0,.61111,0,0,.525],67:[0,.61111,0,0,.525],68:[0,.61111,0,0,.525],69:[0,.61111,0,0,.525],70:[0,.61111,0,0,.525],71:[0,.61111,0,0,.525],72:[0,.61111,0,0,.525],73:[0,.61111,0,0,.525],74:[0,.61111,0,0,.525],75:[0,.61111,0,0,.525],76:[0,.61111,0,0,.525],77:[0,.61111,0,0,.525],78:[0,.61111,0,0,.525],79:[0,.61111,0,0,.525],80:[0,.61111,0,0,.525],81:[.13889,.61111,0,0,.525],82:[0,.61111,0,0,.525],83:[0,.61111,0,0,.525],84:[0,.61111,0,0,.525],85:[0,.61111,0,0,.525],86:[0,.61111,0,0,.525],87:[0,.61111,0,0,.525],88:[0,.61111,0,0,.525],89:[0,.61111,0,0,.525],90:[0,.61111,0,0,.525],91:[.08333,.69444,0,0,.525],92:[.08333,.69444,0,0,.525],93:[.08333,.69444,0,0,.525],94:[0,.61111,0,0,.525],95:[.09514,0,0,0,.525],96:[0,.61111,0,0,.525],97:[0,.43056,0,0,.525],98:[0,.61111,0,0,.525],99:[0,.43056,0,0,.525],100:[0,.61111,0,0,.525],101:[0,.43056,0,0,.525],102:[0,.61111,0,0,.525],103:[.22222,.43056,0,0,.525],104:[0,.61111,0,0,.525],105:[0,.61111,0,0,.525],106:[.22222,.61111,0,0,.525],107:[0,.61111,0,0,.525],108:[0,.61111,0,0,.525],109:[0,.43056,0,0,.525],110:[0,.43056,0,0,.525],111:[0,.43056,0,0,.525],112:[.22222,.43056,0,0,.525],113:[.22222,.43056,0,0,.525],114:[0,.43056,0,0,.525],115:[0,.43056,0,0,.525],116:[0,.55358,0,0,.525],117:[0,.43056,0,0,.525],118:[0,.43056,0,0,.525],119:[0,.43056,0,0,.525],120:[0,.43056,0,0,.525],121:[.22222,.43056,0,0,.525],122:[0,.43056,0,0,.525],123:[.08333,.69444,0,0,.525],124:[.08333,.69444,0,0,.525],125:[.08333,.69444,0,0,.525],126:[0,.61111,0,0,.525],127:[0,.61111,0,0,.525],160:[0,0,0,0,.525],176:[0,.61111,0,0,.525],184:[.19445,0,0,0,.525],305:[0,.43056,0,0,.525],567:[.22222,.43056,0,0,.525],711:[0,.56597,0,0,.525],713:[0,.56555,0,0,.525],714:[0,.61111,0,0,.525],715:[0,.61111,0,0,.525],728:[0,.61111,0,0,.525],730:[0,.61111,0,0,.525],770:[0,.61111,0,0,.525],771:[0,.61111,0,0,.525],776:[0,.61111,0,0,.525],915:[0,.61111,0,0,.525],916:[0,.61111,0,0,.525],920:[0,.61111,0,0,.525],923:[0,.61111,0,0,.525],926:[0,.61111,0,0,.525],928:[0,.61111,0,0,.525],931:[0,.61111,0,0,.525],933:[0,.61111,0,0,.525],934:[0,.61111,0,0,.525],936:[0,.61111,0,0,.525],937:[0,.61111,0,0,.525],8216:[0,.61111,0,0,.525],8217:[0,.61111,0,0,.525],8242:[0,.61111,0,0,.525],9251:[.11111,.21944,0,0,.525]}};const J={slant:[.25,.25,.25],space:[0,0,0],stretch:[0,0,0],shrink:[0,0,0],xHeight:[.431,.431,.431],quad:[1,1.171,1.472],extraSpace:[0,0,0],num1:[.677,.732,.925],num2:[.394,.384,.387],num3:[.444,.471,.504],denom1:[.686,.752,1.025],denom2:[.345,.344,.532],sup1:[.413,.503,.504],sup2:[.363,.431,.404],sup3:[.289,.286,.294],sub1:[.15,.143,.2],sub2:[.247,.286,.4],supDrop:[.386,.353,.494],subDrop:[.05,.071,.1],delim1:[2.39,1.7,1.98],delim2:[1.01,1.157,1.42],axisHeight:[.25,.25,.25],defaultRuleThickness:[.04,.049,.049],bigOpSpacing1:[.111,.111,.111],bigOpSpacing2:[.166,.166,.166],bigOpSpacing3:[.2,.2,.2],bigOpSpacing4:[.6,.611,.611],bigOpSpacing5:[.1,.143,.143],sqrtRuleThickness:[.04,.04,.04],ptPerEm:[10,10,10],doubleRuleSep:[.2,.2,.2],arrayRuleWidth:[.04,.04,.04],fboxsep:[.3,.3,.3],fboxrule:[.04,.04,.04]},Q={"\xc5":"A","\xd0":"D","\xde":"o","\xe5":"a","\xf0":"d","\xfe":"o","\u0410":"A","\u0411":"B","\u0412":"B","\u0413":"F","\u0414":"A","\u0415":"E","\u0416":"K","\u0417":"3","\u0418":"N","\u0419":"N","\u041a":"K","\u041b":"N","\u041c":"M","\u041d":"H","\u041e":"O","\u041f":"N","\u0420":"P","\u0421":"C","\u0422":"T","\u0423":"y","\u0424":"O","\u0425":"X","\u0426":"U","\u0427":"h","\u0428":"W","\u0429":"W","\u042a":"B","\u042b":"X","\u042c":"B","\u042d":"3","\u042e":"X","\u042f":"R","\u0430":"a","\u0431":"b","\u0432":"a","\u0433":"r","\u0434":"y","\u0435":"e","\u0436":"m","\u0437":"e","\u0438":"n","\u0439":"n","\u043a":"n","\u043b":"n","\u043c":"m","\u043d":"n","\u043e":"o","\u043f":"n","\u0440":"p","\u0441":"c","\u0442":"o","\u0443":"y","\u0444":"b","\u0445":"x","\u0446":"n","\u0447":"n","\u0448":"w","\u0449":"w","\u044a":"a","\u044b":"m","\u044c":"a","\u044d":"e","\u044e":"m","\u044f":"r"};function ee(e,t,r){if(!K[t])throw new Error("Font metrics not found for font: "+t+".");let n=e.charCodeAt(0),o=K[t][n];if(!o&&e[0]in Q&&(n=Q[e[0]].charCodeAt(0),o=K[t][n]),o||"text"!==r||T(n)&&(o=K[t][77]),o)return{depth:o[0],height:o[1],italic:o[2],skew:o[3],width:o[4]}}const te={};const re={math:{},text:{}};var ne=re;function oe(e,t,r,n,o,s){re[e][o]={font:t,group:r,replace:n},s&&n&&(re[e][n]=re[e][o])}const se="math",ie="text",le="main",ae="ams",ce="accent-token",he="bin",me="close",ue="inner",pe="mathord",de="op-token",ge="open",fe="punct",be="rel",ye="spacing",xe="textord";oe(se,le,be,"\u2261","\\equiv",!0),oe(se,le,be,"\u227a","\\prec",!0),oe(se,le,be,"\u227b","\\succ",!0),oe(se,le,be,"\u223c","\\sim",!0),oe(se,le,be,"\u22a5","\\perp"),oe(se,le,be,"\u2aaf","\\preceq",!0),oe(se,le,be,"\u2ab0","\\succeq",!0),oe(se,le,be,"\u2243","\\simeq",!0),oe(se,le,be,"\u2223","\\mid",!0),oe(se,le,be,"\u226a","\\ll",!0),oe(se,le,be,"\u226b","\\gg",!0),oe(se,le,be,"\u224d","\\asymp",!0),oe(se,le,be,"\u2225","\\parallel"),oe(se,le,be,"\u22c8","\\bowtie",!0),oe(se,le,be,"\u2323","\\smile",!0),oe(se,le,be,"\u2291","\\sqsubseteq",!0),oe(se,le,be,"\u2292","\\sqsupseteq",!0),oe(se,le,be,"\u2250","\\doteq",!0),oe(se,le,be,"\u2322","\\frown",!0),oe(se,le,be,"\u220b","\\ni",!0),oe(se,le,be,"\u221d","\\propto",!0),oe(se,le,be,"\u22a2","\\vdash",!0),oe(se,le,be,"\u22a3","\\dashv",!0),oe(se,le,be,"\u220b","\\owns"),oe(se,le,fe,".","\\ldotp"),oe(se,le,fe,"\u22c5","\\cdotp"),oe(se,le,fe,"\u22c5","\xb7"),oe(ie,le,xe,"\u22c5","\xb7"),oe(se,le,xe,"#","\\#"),oe(ie,le,xe,"#","\\#"),oe(se,le,xe,"&","\\&"),oe(ie,le,xe,"&","\\&"),oe(se,le,xe,"\u2135","\\aleph",!0),oe(se,le,xe,"\u2200","\\forall",!0),oe(se,le,xe,"\u210f","\\hbar",!0),oe(se,le,xe,"\u2203","\\exists",!0),oe(se,le,xe,"\u2207","\\nabla",!0),oe(se,le,xe,"\u266d","\\flat",!0),oe(se,le,xe,"\u2113","\\ell",!0),oe(se,le,xe,"\u266e","\\natural",!0),oe(se,le,xe,"\u2663","\\clubsuit",!0),oe(se,le,xe,"\u2118","\\wp",!0),oe(se,le,xe,"\u266f","\\sharp",!0),oe(se,le,xe,"\u2662","\\diamondsuit",!0),oe(se,le,xe,"\u211c","\\Re",!0),oe(se,le,xe,"\u2661","\\heartsuit",!0),oe(se,le,xe,"\u2111","\\Im",!0),oe(se,le,xe,"\u2660","\\spadesuit",!0),oe(se,le,xe,"\xa7","\\S",!0),oe(ie,le,xe,"\xa7","\\S"),oe(se,le,xe,"\xb6","\\P",!0),oe(ie,le,xe,"\xb6","\\P"),oe(se,le,xe,"\u2020","\\dag"),oe(ie,le,xe,"\u2020","\\dag"),oe(ie,le,xe,"\u2020","\\textdagger"),oe(se,le,xe,"\u2021","\\ddag"),oe(ie,le,xe,"\u2021","\\ddag"),oe(ie,le,xe,"\u2021","\\textdaggerdbl"),oe(se,le,me,"\u23b1","\\rmoustache",!0),oe(se,le,ge,"\u23b0","\\lmoustache",!0),oe(se,le,me,"\u27ef","\\rgroup",!0),oe(se,le,ge,"\u27ee","\\lgroup",!0),oe(se,le,he,"\u2213","\\mp",!0),oe(se,le,he,"\u2296","\\ominus",!0),oe(se,le,he,"\u228e","\\uplus",!0),oe(se,le,he,"\u2293","\\sqcap",!0),oe(se,le,he,"\u2217","\\ast"),oe(se,le,he,"\u2294","\\sqcup",!0),oe(se,le,he,"\u25ef","\\bigcirc",!0),oe(se,le,he,"\u2219","\\bullet",!0),oe(se,le,he,"\u2021","\\ddagger"),oe(se,le,he,"\u2240","\\wr",!0),oe(se,le,he,"\u2a3f","\\amalg"),oe(se,le,he,"&","\\And"),oe(se,le,be,"\u27f5","\\longleftarrow",!0),oe(se,le,be,"\u21d0","\\Leftarrow",!0),oe(se,le,be,"\u27f8","\\Longleftarrow",!0),oe(se,le,be,"\u27f6","\\longrightarrow",!0),oe(se,le,be,"\u21d2","\\Rightarrow",!0),oe(se,le,be,"\u27f9","\\Longrightarrow",!0),oe(se,le,be,"\u2194","\\leftrightarrow",!0),oe(se,le,be,"\u27f7","\\longleftrightarrow",!0),oe(se,le,be,"\u21d4","\\Leftrightarrow",!0),oe(se,le,be,"\u27fa","\\Longleftrightarrow",!0),oe(se,le,be,"\u21a6","\\mapsto",!0),oe(se,le,be,"\u27fc","\\longmapsto",!0),oe(se,le,be,"\u2197","\\nearrow",!0),oe(se,le,be,"\u21a9","\\hookleftarrow",!0),oe(se,le,be,"\u21aa","\\hookrightarrow",!0),oe(se,le,be,"\u2198","\\searrow",!0),oe(se,le,be,"\u21bc","\\leftharpoonup",!0),oe(se,le,be,"\u21c0","\\rightharpoonup",!0),oe(se,le,be,"\u2199","\\swarrow",!0),oe(se,le,be,"\u21bd","\\leftharpoondown",!0),oe(se,le,be,"\u21c1","\\rightharpoondown",!0),oe(se,le,be,"\u2196","\\nwarrow",!0),oe(se,le,be,"\u21cc","\\rightleftharpoons",!0),oe(se,ae,be,"\u226e","\\nless",!0),oe(se,ae,be,"\ue010","\\@nleqslant"),oe(se,ae,be,"\ue011","\\@nleqq"),oe(se,ae,be,"\u2a87","\\lneq",!0),oe(se,ae,be,"\u2268","\\lneqq",!0),oe(se,ae,be,"\ue00c","\\@lvertneqq"),oe(se,ae,be,"\u22e6","\\lnsim",!0),oe(se,ae,be,"\u2a89","\\lnapprox",!0),oe(se,ae,be,"\u2280","\\nprec",!0),oe(se,ae,be,"\u22e0","\\npreceq",!0),oe(se,ae,be,"\u22e8","\\precnsim",!0),oe(se,ae,be,"\u2ab9","\\precnapprox",!0),oe(se,ae,be,"\u2241","\\nsim",!0),oe(se,ae,be,"\ue006","\\@nshortmid"),oe(se,ae,be,"\u2224","\\nmid",!0),oe(se,ae,be,"\u22ac","\\nvdash",!0),oe(se,ae,be,"\u22ad","\\nvDash",!0),oe(se,ae,be,"\u22ea","\\ntriangleleft"),oe(se,ae,be,"\u22ec","\\ntrianglelefteq",!0),oe(se,ae,be,"\u228a","\\subsetneq",!0),oe(se,ae,be,"\ue01a","\\@varsubsetneq"),oe(se,ae,be,"\u2acb","\\subsetneqq",!0),oe(se,ae,be,"\ue017","\\@varsubsetneqq"),oe(se,ae,be,"\u226f","\\ngtr",!0),oe(se,ae,be,"\ue00f","\\@ngeqslant"),oe(se,ae,be,"\ue00e","\\@ngeqq"),oe(se,ae,be,"\u2a88","\\gneq",!0),oe(se,ae,be,"\u2269","\\gneqq",!0),oe(se,ae,be,"\ue00d","\\@gvertneqq"),oe(se,ae,be,"\u22e7","\\gnsim",!0),oe(se,ae,be,"\u2a8a","\\gnapprox",!0),oe(se,ae,be,"\u2281","\\nsucc",!0),oe(se,ae,be,"\u22e1","\\nsucceq",!0),oe(se,ae,be,"\u22e9","\\succnsim",!0),oe(se,ae,be,"\u2aba","\\succnapprox",!0),oe(se,ae,be,"\u2246","\\ncong",!0),oe(se,ae,be,"\ue007","\\@nshortparallel"),oe(se,ae,be,"\u2226","\\nparallel",!0),oe(se,ae,be,"\u22af","\\nVDash",!0),oe(se,ae,be,"\u22eb","\\ntriangleright"),oe(se,ae,be,"\u22ed","\\ntrianglerighteq",!0),oe(se,ae,be,"\ue018","\\@nsupseteqq"),oe(se,ae,be,"\u228b","\\supsetneq",!0),oe(se,ae,be,"\ue01b","\\@varsupsetneq"),oe(se,ae,be,"\u2acc","\\supsetneqq",!0),oe(se,ae,be,"\ue019","\\@varsupsetneqq"),oe(se,ae,be,"\u22ae","\\nVdash",!0),oe(se,ae,be,"\u2ab5","\\precneqq",!0),oe(se,ae,be,"\u2ab6","\\succneqq",!0),oe(se,ae,be,"\ue016","\\@nsubseteqq"),oe(se,ae,he,"\u22b4","\\unlhd"),oe(se,ae,he,"\u22b5","\\unrhd"),oe(se,ae,be,"\u219a","\\nleftarrow",!0),oe(se,ae,be,"\u219b","\\nrightarrow",!0),oe(se,ae,be,"\u21cd","\\nLeftarrow",!0),oe(se,ae,be,"\u21cf","\\nRightarrow",!0),oe(se,ae,be,"\u21ae","\\nleftrightarrow",!0),oe(se,ae,be,"\u21ce","\\nLeftrightarrow",!0),oe(se,ae,be,"\u25b3","\\vartriangle"),oe(se,ae,xe,"\u210f","\\hslash"),oe(se,ae,xe,"\u25bd","\\triangledown"),oe(se,ae,xe,"\u25ca","\\lozenge"),oe(se,ae,xe,"\u24c8","\\circledS"),oe(se,ae,xe,"\xae","\\circledR"),oe(ie,ae,xe,"\xae","\\circledR"),oe(se,ae,xe,"\u2221","\\measuredangle",!0),oe(se,ae,xe,"\u2204","\\nexists"),oe(se,ae,xe,"\u2127","\\mho"),oe(se,ae,xe,"\u2132","\\Finv",!0),oe(se,ae,xe,"\u2141","\\Game",!0),oe(se,ae,xe,"\u2035","\\backprime"),oe(se,ae,xe,"\u25b2","\\blacktriangle"),oe(se,ae,xe,"\u25bc","\\blacktriangledown"),oe(se,ae,xe,"\u25a0","\\blacksquare"),oe(se,ae,xe,"\u29eb","\\blacklozenge"),oe(se,ae,xe,"\u2605","\\bigstar"),oe(se,ae,xe,"\u2222","\\sphericalangle",!0),oe(se,ae,xe,"\u2201","\\complement",!0),oe(se,ae,xe,"\xf0","\\eth",!0),oe(ie,le,xe,"\xf0","\xf0"),oe(se,ae,xe,"\u2571","\\diagup"),oe(se,ae,xe,"\u2572","\\diagdown"),oe(se,ae,xe,"\u25a1","\\square"),oe(se,ae,xe,"\u25a1","\\Box"),oe(se,ae,xe,"\u25ca","\\Diamond"),oe(se,ae,xe,"\xa5","\\yen",!0),oe(ie,ae,xe,"\xa5","\\yen",!0),oe(se,ae,xe,"\u2713","\\checkmark",!0),oe(ie,ae,xe,"\u2713","\\checkmark"),oe(se,ae,xe,"\u2136","\\beth",!0),oe(se,ae,xe,"\u2138","\\daleth",!0),oe(se,ae,xe,"\u2137","\\gimel",!0),oe(se,ae,xe,"\u03dd","\\digamma",!0),oe(se,ae,xe,"\u03f0","\\varkappa"),oe(se,ae,ge,"\u250c","\\@ulcorner",!0),oe(se,ae,me,"\u2510","\\@urcorner",!0),oe(se,ae,ge,"\u2514","\\@llcorner",!0),oe(se,ae,me,"\u2518","\\@lrcorner",!0),oe(se,ae,be,"\u2266","\\leqq",!0),oe(se,ae,be,"\u2a7d","\\leqslant",!0),oe(se,ae,be,"\u2a95","\\eqslantless",!0),oe(se,ae,be,"\u2272","\\lesssim",!0),oe(se,ae,be,"\u2a85","\\lessapprox",!0),oe(se,ae,be,"\u224a","\\approxeq",!0),oe(se,ae,he,"\u22d6","\\lessdot"),oe(se,ae,be,"\u22d8","\\lll",!0),oe(se,ae,be,"\u2276","\\lessgtr",!0),oe(se,ae,be,"\u22da","\\lesseqgtr",!0),oe(se,ae,be,"\u2a8b","\\lesseqqgtr",!0),oe(se,ae,be,"\u2251","\\doteqdot"),oe(se,ae,be,"\u2253","\\risingdotseq",!0),oe(se,ae,be,"\u2252","\\fallingdotseq",!0),oe(se,ae,be,"\u223d","\\backsim",!0),oe(se,ae,be,"\u22cd","\\backsimeq",!0),oe(se,ae,be,"\u2ac5","\\subseteqq",!0),oe(se,ae,be,"\u22d0","\\Subset",!0),oe(se,ae,be,"\u228f","\\sqsubset",!0),oe(se,ae,be,"\u227c","\\preccurlyeq",!0),oe(se,ae,be,"\u22de","\\curlyeqprec",!0),oe(se,ae,be,"\u227e","\\precsim",!0),oe(se,ae,be,"\u2ab7","\\precapprox",!0),oe(se,ae,be,"\u22b2","\\vartriangleleft"),oe(se,ae,be,"\u22b4","\\trianglelefteq"),oe(se,ae,be,"\u22a8","\\vDash",!0),oe(se,ae,be,"\u22aa","\\Vvdash",!0),oe(se,ae,be,"\u2323","\\smallsmile"),oe(se,ae,be,"\u2322","\\smallfrown"),oe(se,ae,be,"\u224f","\\bumpeq",!0),oe(se,ae,be,"\u224e","\\Bumpeq",!0),oe(se,ae,be,"\u2267","\\geqq",!0),oe(se,ae,be,"\u2a7e","\\geqslant",!0),oe(se,ae,be,"\u2a96","\\eqslantgtr",!0),oe(se,ae,be,"\u2273","\\gtrsim",!0),oe(se,ae,be,"\u2a86","\\gtrapprox",!0),oe(se,ae,he,"\u22d7","\\gtrdot"),oe(se,ae,be,"\u22d9","\\ggg",!0),oe(se,ae,be,"\u2277","\\gtrless",!0),oe(se,ae,be,"\u22db","\\gtreqless",!0),oe(se,ae,be,"\u2a8c","\\gtreqqless",!0),oe(se,ae,be,"\u2256","\\eqcirc",!0),oe(se,ae,be,"\u2257","\\circeq",!0),oe(se,ae,be,"\u225c","\\triangleq",!0),oe(se,ae,be,"\u223c","\\thicksim"),oe(se,ae,be,"\u2248","\\thickapprox"),oe(se,ae,be,"\u2ac6","\\supseteqq",!0),oe(se,ae,be,"\u22d1","\\Supset",!0),oe(se,ae,be,"\u2290","\\sqsupset",!0),oe(se,ae,be,"\u227d","\\succcurlyeq",!0),oe(se,ae,be,"\u22df","\\curlyeqsucc",!0),oe(se,ae,be,"\u227f","\\succsim",!0),oe(se,ae,be,"\u2ab8","\\succapprox",!0),oe(se,ae,be,"\u22b3","\\vartriangleright"),oe(se,ae,be,"\u22b5","\\trianglerighteq"),oe(se,ae,be,"\u22a9","\\Vdash",!0),oe(se,ae,be,"\u2223","\\shortmid"),oe(se,ae,be,"\u2225","\\shortparallel"),oe(se,ae,be,"\u226c","\\between",!0),oe(se,ae,be,"\u22d4","\\pitchfork",!0),oe(se,ae,be,"\u221d","\\varpropto"),oe(se,ae,be,"\u25c0","\\blacktriangleleft"),oe(se,ae,be,"\u2234","\\therefore",!0),oe(se,ae,be,"\u220d","\\backepsilon"),oe(se,ae,be,"\u25b6","\\blacktriangleright"),oe(se,ae,be,"\u2235","\\because",!0),oe(se,ae,be,"\u22d8","\\llless"),oe(se,ae,be,"\u22d9","\\gggtr"),oe(se,ae,he,"\u22b2","\\lhd"),oe(se,ae,he,"\u22b3","\\rhd"),oe(se,ae,be,"\u2242","\\eqsim",!0),oe(se,le,be,"\u22c8","\\Join"),oe(se,ae,be,"\u2251","\\Doteq",!0),oe(se,ae,he,"\u2214","\\dotplus",!0),oe(se,ae,he,"\u2216","\\smallsetminus"),oe(se,ae,he,"\u22d2","\\Cap",!0),oe(se,ae,he,"\u22d3","\\Cup",!0),oe(se,ae,he,"\u2a5e","\\doublebarwedge",!0),oe(se,ae,he,"\u229f","\\boxminus",!0),oe(se,ae,he,"\u229e","\\boxplus",!0),oe(se,ae,he,"\u22c7","\\divideontimes",!0),oe(se,ae,he,"\u22c9","\\ltimes",!0),oe(se,ae,he,"\u22ca","\\rtimes",!0),oe(se,ae,he,"\u22cb","\\leftthreetimes",!0),oe(se,ae,he,"\u22cc","\\rightthreetimes",!0),oe(se,ae,he,"\u22cf","\\curlywedge",!0),oe(se,ae,he,"\u22ce","\\curlyvee",!0),oe(se,ae,he,"\u229d","\\circleddash",!0),oe(se,ae,he,"\u229b","\\circledast",!0),oe(se,ae,he,"\u22c5","\\centerdot"),oe(se,ae,he,"\u22ba","\\intercal",!0),oe(se,ae,he,"\u22d2","\\doublecap"),oe(se,ae,he,"\u22d3","\\doublecup"),oe(se,ae,he,"\u22a0","\\boxtimes",!0),oe(se,ae,be,"\u21e2","\\dashrightarrow",!0),oe(se,ae,be,"\u21e0","\\dashleftarrow",!0),oe(se,ae,be,"\u21c7","\\leftleftarrows",!0),oe(se,ae,be,"\u21c6","\\leftrightarrows",!0),oe(se,ae,be,"\u21da","\\Lleftarrow",!0),oe(se,ae,be,"\u219e","\\twoheadleftarrow",!0),oe(se,ae,be,"\u21a2","\\leftarrowtail",!0),oe(se,ae,be,"\u21ab","\\looparrowleft",!0),oe(se,ae,be,"\u21cb","\\leftrightharpoons",!0),oe(se,ae,be,"\u21b6","\\curvearrowleft",!0),oe(se,ae,be,"\u21ba","\\circlearrowleft",!0),oe(se,ae,be,"\u21b0","\\Lsh",!0),oe(se,ae,be,"\u21c8","\\upuparrows",!0),oe(se,ae,be,"\u21bf","\\upharpoonleft",!0),oe(se,ae,be,"\u21c3","\\downharpoonleft",!0),oe(se,le,be,"\u22b6","\\origof",!0),oe(se,le,be,"\u22b7","\\imageof",!0),oe(se,ae,be,"\u22b8","\\multimap",!0),oe(se,ae,be,"\u21ad","\\leftrightsquigarrow",!0),oe(se,ae,be,"\u21c9","\\rightrightarrows",!0),oe(se,ae,be,"\u21c4","\\rightleftarrows",!0),oe(se,ae,be,"\u21a0","\\twoheadrightarrow",!0),oe(se,ae,be,"\u21a3","\\rightarrowtail",!0),oe(se,ae,be,"\u21ac","\\looparrowright",!0),oe(se,ae,be,"\u21b7","\\curvearrowright",!0),oe(se,ae,be,"\u21bb","\\circlearrowright",!0),oe(se,ae,be,"\u21b1","\\Rsh",!0),oe(se,ae,be,"\u21ca","\\downdownarrows",!0),oe(se,ae,be,"\u21be","\\upharpoonright",!0),oe(se,ae,be,"\u21c2","\\downharpoonright",!0),oe(se,ae,be,"\u21dd","\\rightsquigarrow",!0),oe(se,ae,be,"\u21dd","\\leadsto"),oe(se,ae,be,"\u21db","\\Rrightarrow",!0),oe(se,ae,be,"\u21be","\\restriction"),oe(se,le,xe,"\u2018","`"),oe(se,le,xe,"$","\\$"),oe(ie,le,xe,"$","\\$"),oe(ie,le,xe,"$","\\textdollar"),oe(se,le,xe,"%","\\%"),oe(ie,le,xe,"%","\\%"),oe(se,le,xe,"_","\\_"),oe(ie,le,xe,"_","\\_"),oe(ie,le,xe,"_","\\textunderscore"),oe(se,le,xe,"\u2220","\\angle",!0),oe(se,le,xe,"\u221e","\\infty",!0),oe(se,le,xe,"\u2032","\\prime"),oe(se,le,xe,"\u25b3","\\triangle"),oe(se,le,xe,"\u0393","\\Gamma",!0),oe(se,le,xe,"\u0394","\\Delta",!0),oe(se,le,xe,"\u0398","\\Theta",!0),oe(se,le,xe,"\u039b","\\Lambda",!0),oe(se,le,xe,"\u039e","\\Xi",!0),oe(se,le,xe,"\u03a0","\\Pi",!0),oe(se,le,xe,"\u03a3","\\Sigma",!0),oe(se,le,xe,"\u03a5","\\Upsilon",!0),oe(se,le,xe,"\u03a6","\\Phi",!0),oe(se,le,xe,"\u03a8","\\Psi",!0),oe(se,le,xe,"\u03a9","\\Omega",!0),oe(se,le,xe,"A","\u0391"),oe(se,le,xe,"B","\u0392"),oe(se,le,xe,"E","\u0395"),oe(se,le,xe,"Z","\u0396"),oe(se,le,xe,"H","\u0397"),oe(se,le,xe,"I","\u0399"),oe(se,le,xe,"K","\u039a"),oe(se,le,xe,"M","\u039c"),oe(se,le,xe,"N","\u039d"),oe(se,le,xe,"O","\u039f"),oe(se,le,xe,"P","\u03a1"),oe(se,le,xe,"T","\u03a4"),oe(se,le,xe,"X","\u03a7"),oe(se,le,xe,"\xac","\\neg",!0),oe(se,le,xe,"\xac","\\lnot"),oe(se,le,xe,"\u22a4","\\top"),oe(se,le,xe,"\u22a5","\\bot"),oe(se,le,xe,"\u2205","\\emptyset"),oe(se,ae,xe,"\u2205","\\varnothing"),oe(se,le,pe,"\u03b1","\\alpha",!0),oe(se,le,pe,"\u03b2","\\beta",!0),oe(se,le,pe,"\u03b3","\\gamma",!0),oe(se,le,pe,"\u03b4","\\delta",!0),oe(se,le,pe,"\u03f5","\\epsilon",!0),oe(se,le,pe,"\u03b6","\\zeta",!0),oe(se,le,pe,"\u03b7","\\eta",!0),oe(se,le,pe,"\u03b8","\\theta",!0),oe(se,le,pe,"\u03b9","\\iota",!0),oe(se,le,pe,"\u03ba","\\kappa",!0),oe(se,le,pe,"\u03bb","\\lambda",!0),oe(se,le,pe,"\u03bc","\\mu",!0),oe(se,le,pe,"\u03bd","\\nu",!0),oe(se,le,pe,"\u03be","\\xi",!0),oe(se,le,pe,"\u03bf","\\omicron",!0),oe(se,le,pe,"\u03c0","\\pi",!0),oe(se,le,pe,"\u03c1","\\rho",!0),oe(se,le,pe,"\u03c3","\\sigma",!0),oe(se,le,pe,"\u03c4","\\tau",!0),oe(se,le,pe,"\u03c5","\\upsilon",!0),oe(se,le,pe,"\u03d5","\\phi",!0),oe(se,le,pe,"\u03c7","\\chi",!0),oe(se,le,pe,"\u03c8","\\psi",!0),oe(se,le,pe,"\u03c9","\\omega",!0),oe(se,le,pe,"\u03b5","\\varepsilon",!0),oe(se,le,pe,"\u03d1","\\vartheta",!0),oe(se,le,pe,"\u03d6","\\varpi",!0),oe(se,le,pe,"\u03f1","\\varrho",!0),oe(se,le,pe,"\u03c2","\\varsigma",!0),oe(se,le,pe,"\u03c6","\\varphi",!0),oe(se,le,he,"\u2217","*",!0),oe(se,le,he,"+","+"),oe(se,le,he,"\u2212","-",!0),oe(se,le,he,"\u22c5","\\cdot",!0),oe(se,le,he,"\u2218","\\circ",!0),oe(se,le,he,"\xf7","\\div",!0),oe(se,le,he,"\xb1","\\pm",!0),oe(se,le,he,"\xd7","\\times",!0),oe(se,le,he,"\u2229","\\cap",!0),oe(se,le,he,"\u222a","\\cup",!0),oe(se,le,he,"\u2216","\\setminus",!0),oe(se,le,he,"\u2227","\\land"),oe(se,le,he,"\u2228","\\lor"),oe(se,le,he,"\u2227","\\wedge",!0),oe(se,le,he,"\u2228","\\vee",!0),oe(se,le,xe,"\u221a","\\surd"),oe(se,le,ge,"\u27e8","\\langle",!0),oe(se,le,ge,"\u2223","\\lvert"),oe(se,le,ge,"\u2225","\\lVert"),oe(se,le,me,"?","?"),oe(se,le,me,"!","!"),oe(se,le,me,"\u27e9","\\rangle",!0),oe(se,le,me,"\u2223","\\rvert"),oe(se,le,me,"\u2225","\\rVert"),oe(se,le,be,"=","="),oe(se,le,be,":",":"),oe(se,le,be,"\u2248","\\approx",!0),oe(se,le,be,"\u2245","\\cong",!0),oe(se,le,be,"\u2265","\\ge"),oe(se,le,be,"\u2265","\\geq",!0),oe(se,le,be,"\u2190","\\gets"),oe(se,le,be,">","\\gt",!0),oe(se,le,be,"\u2208","\\in",!0),oe(se,le,be,"\ue020","\\@not"),oe(se,le,be,"\u2282","\\subset",!0),oe(se,le,be,"\u2283","\\supset",!0),oe(se,le,be,"\u2286","\\subseteq",!0),oe(se,le,be,"\u2287","\\supseteq",!0),oe(se,ae,be,"\u2288","\\nsubseteq",!0),oe(se,ae,be,"\u2289","\\nsupseteq",!0),oe(se,le,be,"\u22a8","\\models"),oe(se,le,be,"\u2190","\\leftarrow",!0),oe(se,le,be,"\u2264","\\le"),oe(se,le,be,"\u2264","\\leq",!0),oe(se,le,be,"<","\\lt",!0),oe(se,le,be,"\u2192","\\rightarrow",!0),oe(se,le,be,"\u2192","\\to"),oe(se,ae,be,"\u2271","\\ngeq",!0),oe(se,ae,be,"\u2270","\\nleq",!0),oe(se,le,ye,"\xa0","\\ "),oe(se,le,ye,"\xa0","\\space"),oe(se,le,ye,"\xa0","\\nobreakspace"),oe(ie,le,ye,"\xa0","\\ "),oe(ie,le,ye,"\xa0"," "),oe(ie,le,ye,"\xa0","\\space"),oe(ie,le,ye,"\xa0","\\nobreakspace"),oe(se,le,ye,"","\\nobreak"),oe(se,le,ye,"","\\allowbreak"),oe(se,le,fe,",",","),oe(se,le,fe,";",";"),oe(se,ae,he,"\u22bc","\\barwedge",!0),oe(se,ae,he,"\u22bb","\\veebar",!0),oe(se,le,he,"\u2299","\\odot",!0),oe(se,le,he,"\u2295","\\oplus",!0),oe(se,le,he,"\u2297","\\otimes",!0),oe(se,le,xe,"\u2202","\\partial",!0),oe(se,le,he,"\u2298","\\oslash",!0),oe(se,ae,he,"\u229a","\\circledcirc",!0),oe(se,ae,he,"\u22a1","\\boxdot",!0),oe(se,le,he,"\u25b3","\\bigtriangleup"),oe(se,le,he,"\u25bd","\\bigtriangledown"),oe(se,le,he,"\u2020","\\dagger"),oe(se,le,he,"\u22c4","\\diamond"),oe(se,le,he,"\u22c6","\\star"),oe(se,le,he,"\u25c3","\\triangleleft"),oe(se,le,he,"\u25b9","\\triangleright"),oe(se,le,ge,"{","\\{"),oe(ie,le,xe,"{","\\{"),oe(ie,le,xe,"{","\\textbraceleft"),oe(se,le,me,"}","\\}"),oe(ie,le,xe,"}","\\}"),oe(ie,le,xe,"}","\\textbraceright"),oe(se,le,ge,"{","\\lbrace"),oe(se,le,me,"}","\\rbrace"),oe(se,le,ge,"[","\\lbrack",!0),oe(ie,le,xe,"[","\\lbrack",!0),oe(se,le,me,"]","\\rbrack",!0),oe(ie,le,xe,"]","\\rbrack",!0),oe(se,le,ge,"(","\\lparen",!0),oe(se,le,me,")","\\rparen",!0),oe(ie,le,xe,"<","\\textless",!0),oe(ie,le,xe,">","\\textgreater",!0),oe(se,le,ge,"\u230a","\\lfloor",!0),oe(se,le,me,"\u230b","\\rfloor",!0),oe(se,le,ge,"\u2308","\\lceil",!0),oe(se,le,me,"\u2309","\\rceil",!0),oe(se,le,xe,"\\","\\backslash"),oe(se,le,xe,"\u2223","|"),oe(se,le,xe,"\u2223","\\vert"),oe(ie,le,xe,"|","\\textbar",!0),oe(se,le,xe,"\u2225","\\|"),oe(se,le,xe,"\u2225","\\Vert"),oe(ie,le,xe,"\u2225","\\textbardbl"),oe(ie,le,xe,"~","\\textasciitilde"),oe(ie,le,xe,"\\","\\textbackslash"),oe(ie,le,xe,"^","\\textasciicircum"),oe(se,le,be,"\u2191","\\uparrow",!0),oe(se,le,be,"\u21d1","\\Uparrow",!0),oe(se,le,be,"\u2193","\\downarrow",!0),oe(se,le,be,"\u21d3","\\Downarrow",!0),oe(se,le,be,"\u2195","\\updownarrow",!0),oe(se,le,be,"\u21d5","\\Updownarrow",!0),oe(se,le,de,"\u2210","\\coprod"),oe(se,le,de,"\u22c1","\\bigvee"),oe(se,le,de,"\u22c0","\\bigwedge"),oe(se,le,de,"\u2a04","\\biguplus"),oe(se,le,de,"\u22c2","\\bigcap"),oe(se,le,de,"\u22c3","\\bigcup"),oe(se,le,de,"\u222b","\\int"),oe(se,le,de,"\u222b","\\intop"),oe(se,le,de,"\u222c","\\iint"),oe(se,le,de,"\u222d","\\iiint"),oe(se,le,de,"\u220f","\\prod"),oe(se,le,de,"\u2211","\\sum"),oe(se,le,de,"\u2a02","\\bigotimes"),oe(se,le,de,"\u2a01","\\bigoplus"),oe(se,le,de,"\u2a00","\\bigodot"),oe(se,le,de,"\u222e","\\oint"),oe(se,le,de,"\u222f","\\oiint"),oe(se,le,de,"\u2230","\\oiiint"),oe(se,le,de,"\u2a06","\\bigsqcup"),oe(se,le,de,"\u222b","\\smallint"),oe(ie,le,ue,"\u2026","\\textellipsis"),oe(se,le,ue,"\u2026","\\mathellipsis"),oe(ie,le,ue,"\u2026","\\ldots",!0),oe(se,le,ue,"\u2026","\\ldots",!0),oe(se,le,ue,"\u22ef","\\@cdots",!0),oe(se,le,ue,"\u22f1","\\ddots",!0),oe(se,le,xe,"\u22ee","\\varvdots"),oe(ie,le,xe,"\u22ee","\\varvdots"),oe(se,le,ce,"\u02ca","\\acute"),oe(se,le,ce,"\u02cb","\\grave"),oe(se,le,ce,"\xa8","\\ddot"),oe(se,le,ce,"~","\\tilde"),oe(se,le,ce,"\u02c9","\\bar"),oe(se,le,ce,"\u02d8","\\breve"),oe(se,le,ce,"\u02c7","\\check"),oe(se,le,ce,"^","\\hat"),oe(se,le,ce,"\u20d7","\\vec"),oe(se,le,ce,"\u02d9","\\dot"),oe(se,le,ce,"\u02da","\\mathring"),oe(se,le,pe,"\ue131","\\@imath"),oe(se,le,pe,"\ue237","\\@jmath"),oe(se,le,xe,"\u0131","\u0131"),oe(se,le,xe,"\u0237","\u0237"),oe(ie,le,xe,"\u0131","\\i",!0),oe(ie,le,xe,"\u0237","\\j",!0),oe(ie,le,xe,"\xdf","\\ss",!0),oe(ie,le,xe,"\xe6","\\ae",!0),oe(ie,le,xe,"\u0153","\\oe",!0),oe(ie,le,xe,"\xf8","\\o",!0),oe(ie,le,xe,"\xc6","\\AE",!0),oe(ie,le,xe,"\u0152","\\OE",!0),oe(ie,le,xe,"\xd8","\\O",!0),oe(ie,le,ce,"\u02ca","\\'"),oe(ie,le,ce,"\u02cb","\\`"),oe(ie,le,ce,"\u02c6","\\^"),oe(ie,le,ce,"\u02dc","\\~"),oe(ie,le,ce,"\u02c9","\\="),oe(ie,le,ce,"\u02d8","\\u"),oe(ie,le,ce,"\u02d9","\\."),oe(ie,le,ce,"\xb8","\\c"),oe(ie,le,ce,"\u02da","\\r"),oe(ie,le,ce,"\u02c7","\\v"),oe(ie,le,ce,"\xa8",'\\"'),oe(ie,le,ce,"\u02dd","\\H"),oe(ie,le,ce,"\u25ef","\\textcircled");const we={"--":!0,"---":!0,"``":!0,"''":!0};oe(ie,le,xe,"\u2013","--",!0),oe(ie,le,xe,"\u2013","\\textendash"),oe(ie,le,xe,"\u2014","---",!0),oe(ie,le,xe,"\u2014","\\textemdash"),oe(ie,le,xe,"\u2018","`",!0),oe(ie,le,xe,"\u2018","\\textquoteleft"),oe(ie,le,xe,"\u2019","'",!0),oe(ie,le,xe,"\u2019","\\textquoteright"),oe(ie,le,xe,"\u201c","``",!0),oe(ie,le,xe,"\u201c","\\textquotedblleft"),oe(ie,le,xe,"\u201d","''",!0),oe(ie,le,xe,"\u201d","\\textquotedblright"),oe(se,le,xe,"\xb0","\\degree",!0),oe(ie,le,xe,"\xb0","\\degree"),oe(ie,le,xe,"\xb0","\\textdegree",!0),oe(se,le,xe,"\xa3","\\pounds"),oe(se,le,xe,"\xa3","\\mathsterling",!0),oe(ie,le,xe,"\xa3","\\pounds"),oe(ie,le,xe,"\xa3","\\textsterling",!0),oe(se,ae,xe,"\u2720","\\maltese"),oe(ie,ae,xe,"\u2720","\\maltese");const ve='0123456789/@."';for(let e=0;e<14;e++){const t=ve.charAt(e);oe(se,le,xe,t,t)}const ke='0123456789!@*()-=+";:?/.,';for(let e=0;e<25;e++){const t=ke.charAt(e);oe(ie,le,xe,t,t)}const ze="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz";for(let e=0;e<52;e++){const t=ze.charAt(e);oe(se,le,pe,t,t),oe(ie,le,xe,t,t)}let Se;oe(se,ae,xe,"C","\u2102"),oe(ie,ae,xe,"C","\u2102"),oe(se,ae,xe,"H","\u210d"),oe(ie,ae,xe,"H","\u210d"),oe(se,ae,xe,"N","\u2115"),oe(ie,ae,xe,"N","\u2115"),oe(se,ae,xe,"P","\u2119"),oe(ie,ae,xe,"P","\u2119"),oe(se,ae,xe,"Q","\u211a"),oe(ie,ae,xe,"Q","\u211a"),oe(se,ae,xe,"R","\u211d"),oe(ie,ae,xe,"R","\u211d"),oe(se,ae,xe,"Z","\u2124"),oe(ie,ae,xe,"Z","\u2124"),oe(se,le,pe,"h","\u210e"),oe(ie,le,pe,"h","\u210e");for(let e=0;e<52;e++){const t=ze.charAt(e);Se=String.fromCharCode(55349,56320+e),oe(se,le,pe,t,Se),oe(ie,le,xe,t,Se),Se=String.fromCharCode(55349,56372+e),oe(se,le,pe,t,Se),oe(ie,le,xe,t,Se),Se=String.fromCharCode(55349,56424+e),oe(se,le,pe,t,Se),oe(ie,le,xe,t,Se),Se=String.fromCharCode(55349,56580+e),oe(se,le,pe,t,Se),oe(ie,le,xe,t,Se),Se=String.fromCharCode(55349,56684+e),oe(se,le,pe,t,Se),oe(ie,le,xe,t,Se),Se=String.fromCharCode(55349,56736+e),oe(se,le,pe,t,Se),oe(ie,le,xe,t,Se),Se=String.fromCharCode(55349,56788+e),oe(se,le,pe,t,Se),oe(ie,le,xe,t,Se),Se=String.fromCharCode(55349,56840+e),oe(se,le,pe,t,Se),oe(ie,le,xe,t,Se),Se=String.fromCharCode(55349,56944+e),oe(se,le,pe,t,Se),oe(ie,le,xe,t,Se),e<26&&(Se=String.fromCharCode(55349,56632+e),oe(se,le,pe,t,Se),oe(ie,le,xe,t,Se),Se=String.fromCharCode(55349,56476+e),oe(se,le,pe,t,Se),oe(ie,le,xe,t,Se))}Se=String.fromCharCode(55349,56668),oe(se,le,pe,"k",Se),oe(ie,le,xe,"k",Se);for(let e=0;e<10;e++){const t=e.toString();Se=String.fromCharCode(55349,57294+e),oe(se,le,pe,t,Se),oe(ie,le,xe,t,Se),Se=String.fromCharCode(55349,57314+e),oe(se,le,pe,t,Se),oe(ie,le,xe,t,Se),Se=String.fromCharCode(55349,57324+e),oe(se,le,pe,t,Se),oe(ie,le,xe,t,Se),Se=String.fromCharCode(55349,57334+e),oe(se,le,pe,t,Se),oe(ie,le,xe,t,Se)}const Me="\xd0\xde\xfe";for(let e=0;e<3;e++){const t=Me.charAt(e);oe(se,le,pe,t,t),oe(ie,le,xe,t,t)}const Ae={mathClass:"mathbf",textClass:"textbf",font:"Main-Bold"},Te={mathClass:"mathnormal",textClass:"textit",font:"Math-Italic"},Ce={mathClass:"boldsymbol",textClass:"boldsymbol",font:"Main-BoldItalic"},Be={mathClass:"",textClass:"",font:""},qe={mathClass:"mathfrak",textClass:"textfrak",font:"Fraktur-Regular"},Ie={mathClass:"mathbb",textClass:"textbb",font:"AMS-Regular"},Re={mathClass:"mathboldfrak",textClass:"textboldfrak",font:"Fraktur-Regular"},Oe={mathClass:"mathsf",textClass:"textsf",font:"SansSerif-Regular"},Ee={mathClass:"mathboldsf",textClass:"textboldsf",font:"SansSerif-Bold"},He={mathClass:"mathitsf",textClass:"textitsf",font:"SansSerif-Italic"},Ne={mathClass:"mathtt",textClass:"texttt",font:"Typewriter-Regular"},De=[Ae,Ae,Te,Te,Ce,Ce,{mathClass:"mathscr",textClass:"textscr",font:"Script-Regular"},Be,Be,Be,qe,qe,Ie,Ie,Re,Re,Oe,Oe,Ee,Ee,He,He,Be,Be,Ne,Ne],Le=[Ae,Be,Oe,Ee,Ne];function Fe(e){const t=e.strict,r=e.errorCode,o=e.errorMsg,s=e.token,i=e.report;let l=t;if("function"==typeof t)if(i)l=t(r,o,s);else try{l=t(r,o,s)}catch(e){l="error"}switch(l){case!0:case"error":if(i)throw new n("LaTeX-incompatible input and strict mode is set to 'error': "+o+" ["+r+"]",s);return!0;case!1:case"ignore":if(!i)return!1;break;default:if("undefined"!=typeof console&&console.warn("LaTeX-incompatible input and strict mode is set to 'warn': "+o+" ["+r+"]"),!i)return!1}}const Pe=function(e,t,r){if(ne[r][e]){const t=ne[r][e].replace;t&&(e=t)}return{value:e,metrics:ee(e,t,r)}},Ve=function(e,t,r,n,o){const s=Pe(e,t,r),i=s.metrics;let l;if(e=s.value,i){let t=i.italic;("text"===r||n&&"mathit"===n.font)&&(t=0),l=new W(e,i.height,i.depth,t,i.skew,i.width,o)}else Fe({strict:n.strict,errorCode:"symbolNotInFont",errorMsg:"No character metrics for '"+e+"' in style '"+t+"' and mode '"+r+"'",report:!0}),l=new W(e,0,0,0,0,0,o);l.maxFontSize=n.sizeMultiplier,n.style.isTight()&&l.classes.push("mtight");const a=n.getColor();return a&&(l.style.color=a),l},Ge=function(e,t,r,n){return void 0===n&&(n=[]),"boldsymbol"===r.font&&Pe(e,"Main-Bold",t).metrics?Ve(e,"Main-Bold",t,r,n.concat(["mathbf"])):"\\"===e||"main"===ne[t][e].font?Ve(e,"Main-Regular",t,r,n):Ve(e,"AMS-Regular",t,r,n.concat(["amsrm"]))},je=function(e,t){const r="mathord"===e.type?"mathord":"textord",o=e.mode,s=e.text,i=["mord"],l=t.font,a=t.fontFamily,c=t.fontWeight,h=t.fontShape,m="math"===o||"text"===o&&!!l,u=m?l:a;let p="",d="";if(55349===s.charCodeAt(0)){const e=(e=>{const t=1024*(e.charCodeAt(0)-55296)+(e.charCodeAt(1)-56320)+65536;if(119808<=t&&t<120484){const e=Math.floor((t-119808)/26);return De[e]}if(120782<=t&&t<=120831){const e=Math.floor((t-120782)/10);return Le[e]}if(120485===t||120486===t)return De[0];if(120486<t&&t<120782)return Be;throw new n("Unsupported character: "+e)})(s);p=e.font,d=e[o+"Class"]}if(p)return Ve(s,p,o,t,i.concat(d));if(u){let e,n;if("boldsymbol"===u){const t=function(e,t,r){return"textord"!==r&&Pe(e,"Math-BoldItalic",t).metrics?{fontName:"Math-BoldItalic",fontClass:"boldsymbol"}:{fontName:"Main-Bold",fontClass:"mathbf"}}(s,o,r);e=t.fontName,n=[t.fontClass]}else m?(e=tt[l].fontName,n=[l]):(e=et(a,c,h),n=[a,c,h]);if(Pe(s,e,o).metrics)return Ve(s,e,o,t,i.concat(n));if(Object.prototype.hasOwnProperty.call(we,s)&&"Typewriter"===e.slice(0,10)){const r=[];for(let l=0;l<s.length;l++)r.push(Ve(s[l],e,o,t,i.concat(n)));return Ze(r)}}if("mathord"===r)return Ve(s,"Math-Italic",o,t,i.concat(["mathnormal"]));if("textord"===r){const e=ne[o][s]&&ne[o][s].font;if("ams"===e){const e=et("amsrm",c,h);return Ve(s,e,o,t,i.concat("amsrm",c,h))}if("main"!==e&&e){const r=et(e,c,h);return Ve(s,r,o,t,i.concat(r,c,h))}{const e=et("textrm",c,h);return Ve(s,e,o,t,i.concat(c,h))}}throw new Error("unexpected type: "+r+" in makeOrd")},Ue=(e,t)=>{if(D(e.classes)!==D(t.classes)||e.skew!==t.skew||e.maxFontSize!==t.maxFontSize||0!==e.italic&&e.hasClass("mathnormal"))return!1;if(1===e.classes.length){const t=e.classes[0];if("mbin"===t||"mord"===t)return!1}for(const r of Object.keys(e.style))if(e.style[r]!==t.style[r])return!1;for(const r of Object.keys(t.style))if(e.style[r]!==t.style[r])return!1;return!0},Ye=e=>{for(let t=0;t<e.length-1;t++){const r=e[t],n=e[t+1];r instanceof W&&n instanceof W&&Ue(r,n)&&(r.text+=n.text,r.height=Math.max(r.height,n.height),r.depth=Math.max(r.depth,n.depth),r.italic=n.italic,e.splice(t+1,1),t--)}return e},Xe=function(e){let t=0,r=0,n=0;for(let o=0;o<e.children.length;o++){const s=e.children[o];s.height>t&&(t=s.height),s.depth>r&&(r=s.depth),s.maxFontSize>n&&(n=s.maxFontSize)}e.height=t,e.depth=r,e.maxFontSize=n},We=function(e,t,r,n){const o=new j(e,t,r,n);return Xe(o),o},_e=(e,t,r,n)=>new j(e,t,r,n),$e=function(e,t,r){const n=We([e],[],t);return n.height=Math.max(r||t.fontMetrics().defaultRuleThickness,t.minRuleThickness),n.style.borderBottomWidth=N(n.height),n.maxFontSize=1,n},Ze=function(e){const t=new I(e);return Xe(t),t},Ke=function(e,t){return e instanceof I?We([],[e],t):e},Je=function(e,t){const r=function(e){if("individualShift"===e.positionType){const t=e.children,r=[t[0]],n=-t[0].shift-t[0].elem.depth;let o=n;for(let e=1;e<t.length;e++){const n=-t[e].shift-o-t[e].elem.depth,s=n-(t[e-1].elem.height+t[e-1].elem.depth);o+=n,r.push({type:"kern",size:s}),r.push(t[e])}return{children:r,depth:n}}let t;if("top"===e.positionType){let r=e.positionData;for(let t=0;t<e.children.length;t++){const n=e.children[t];r-="kern"===n.type?n.size:n.elem.height+n.elem.depth}t=r}else if("bottom"===e.positionType)t=-e.positionData;else{const r=e.children[0];if("elem"!==r.type)throw new Error('First child must have type "elem".');if("shift"===e.positionType)t=-r.elem.depth-e.positionData;else{if("firstBaseline"!==e.positionType)throw new Error("Invalid positionType "+e.positionType+".");t=-r.elem.depth}}return{children:e.children,depth:t}}(e),n=r.children,o=r.depth;let s=0;for(let e=0;e<n.length;e++){const t=n[e];if("elem"===t.type){const e=t.elem;s=Math.max(s,e.maxFontSize,e.height)}}s+=2;const i=We(["pstrut"],[]);i.style.height=N(s);const l=[];let a=o,c=o,h=o;for(let e=0;e<n.length;e++){const t=n[e];if("kern"===t.type)h+=t.size;else{const e=t.elem,r=t.wrapperClasses||[],n=t.wrapperStyle||{},o=We(r,[i,e],void 0,n);o.style.top=N(-s-h-e.depth),t.marginLeft&&(o.style.marginLeft=t.marginLeft),t.marginRight&&(o.style.marginRight=t.marginRight),l.push(o),h+=e.height+e.depth}a=Math.min(a,h),c=Math.max(c,h)}const m=We(["vlist"],l);let u;if(m.style.height=N(c),a<0){const e=We([],[]),t=We(["vlist"],[e]);t.style.height=N(-a);const r=We(["vlist-s"],[new W("\u200b")]);u=[We(["vlist-r"],[m,r]),We(["vlist-r"],[t])]}else u=[We(["vlist-r"],[m])];const p=We(["vlist-t"],u);return 2===u.length&&p.classes.push("vlist-t2"),p.height=c,p.depth=-a,p},Qe=(e,t)=>{const r=We(["mspace"],[],t),n=H(e,t);return r.style.marginRight=N(n),r},et=(e,t,r)=>{let n,o;switch(e){case"amsrm":n="AMS";break;case"textrm":n="Main";break;case"textsf":n="SansSerif";break;case"texttt":n="Typewriter";break;default:n=e}return o="textbf"===t&&"textit"===r?"BoldItalic":"textbf"===t?"Bold":"textit"===r?"Italic":"Regular",n+"-"+o},tt={mathbf:{variant:"bold",fontName:"Main-Bold"},mathrm:{variant:"normal",fontName:"Main-Regular"},textit:{variant:"italic",fontName:"Main-Italic"},mathit:{variant:"italic",fontName:"Main-Italic"},mathnormal:{variant:"italic",fontName:"Math-Italic"},mathsfit:{variant:"sans-serif-italic",fontName:"SansSerif-Italic"},mathbb:{variant:"double-struck",fontName:"AMS-Regular"},mathcal:{variant:"script",fontName:"Caligraphic-Regular"},mathfrak:{variant:"fraktur",fontName:"Fraktur-Regular"},mathscr:{variant:"script",fontName:"Script-Regular"},mathsf:{variant:"sans-serif",fontName:"SansSerif-Regular"},mathtt:{variant:"monospace",fontName:"Typewriter-Regular"}},rt={vec:["vec",.471,.714],oiintSize1:["oiintSize1",.957,.499],oiintSize2:["oiintSize2",1.472,.659],oiiintSize1:["oiiintSize1",1.304,.499],oiiintSize2:["oiiintSize2",1.98,.659]},nt=function(e,t){const r=rt[e],n=r[0],o=r[1],s=r[2],i=new $(n),l=new _([i],{width:N(o),height:N(s),style:"width:"+N(o),viewBox:"0 0 "+1e3*o+" "+1e3*s,preserveAspectRatio:"xMinYMin"}),a=_e(["katex-overlay"],[l],t);return a.height=s,a.style.height=N(s),a.style.width=N(o),a},ot={number:3,unit:"mu"},st={number:4,unit:"mu"},it={number:5,unit:"mu"},lt={mord:{mop:ot,mbin:st,mrel:it,minner:ot},mop:{mord:ot,mop:ot,mrel:it,minner:ot},mbin:{mord:st,mop:st,mopen:st,minner:st},mrel:{mord:it,mop:it,mopen:it,minner:it},mopen:{},mclose:{mop:ot,mbin:st,mrel:it,minner:ot},mpunct:{mord:ot,mop:ot,mrel:it,mopen:ot,mclose:ot,mpunct:ot,minner:ot},minner:{mord:ot,mop:ot,mbin:st,mrel:it,mopen:ot,mpunct:ot,minner:ot}},at={mord:{mop:ot},mop:{mord:ot,mop:ot},mbin:{},mrel:{},mopen:{},mclose:{mop:ot},mpunct:{},minner:{mop:ot}},ct={},ht={},mt={};function ut(e){const t=e.type,r=e.names,n=e.htmlBuilder,o=e.mathmlBuilder;for(let t=0;t<r.length;++t)ct[r[t]]=e;t&&(n&&(ht[t]=n),o&&(mt[t]=o))}function pt(e){let t=e.type,r=e.htmlBuilder,n=e.mathmlBuilder;r&&(ht[t]=r),n&&(mt[t]=n)}const dt=function(e){return"ordgroup"===e.type&&1===e.body.length?e.body[0]:e},gt=function(e){return"ordgroup"===e.type?e.body:[e]},ft=new Set(["leftmost","mbin","mopen","mrel","mop","mpunct"]),bt=new Set(["rightmost","mrel","mclose","mpunct"]),yt={display:S.DISPLAY,text:S.TEXT,script:S.SCRIPT,scriptscript:S.SCRIPTSCRIPT},xt={mord:"mord",mop:"mop",mbin:"mbin",mrel:"mrel",mopen:"mopen",mclose:"mclose",mpunct:"mpunct",minner:"minner"},wt=function(e,t,r,n){void 0===n&&(n=[null,null]);const o=[];for(let r=0;r<e.length;r++){const n=At(e[r],t);if(n instanceof I){const e=n.children;o.push(...e)}else o.push(n)}if(Ye(o),!r)return o;let s=t;if(1===e.length){const r=e[0];"sizing"===r.type?s=t.havingSize(r.size):"styling"===r.type&&(s=t.havingStyle(yt[r.style]))}const i=We([n[0]||"leftmost"],[],t),l=We([n[1]||"rightmost"],[],t),a="root"===r;return vt(o,(e,t)=>{const r=t.classes[0],n=e.classes[0];"mbin"===r&&bt.has(n)?t.classes[0]="mord":"mbin"===n&&ft.has(r)&&(e.classes[0]="mord")},{node:i},l,a),vt(o,(e,t)=>{var r,n;const o=St(t),i=St(e),l=o&&i?e.hasClass("mtight")?null==(r=at[o])?void 0:r[i]:null==(n=lt[o])?void 0:n[i]:null;if(l)return Qe(l,s)},{node:i},l,a),o},vt=function(e,t,r,n,o){n&&e.push(n);let s=0;for(;s<e.length;s++){const n=e[s],i=kt(n);if(i){vt(i.children,t,r,null,o);continue}const l=!n.hasClass("mspace");if(l){const o=t(n,r.node);o&&(r.insertAfter?r.insertAfter(o):(e.unshift(o),s++))}l?r.node=n:o&&n.hasClass("katex-newline")&&(r.node=We(["leftmost"])),r.insertAfter=(t=>r=>{e.splice(t+1,0,r),s++})(s)}n&&e.pop()},kt=function(e){return e instanceof I||e instanceof U||e instanceof j&&e.hasClass("enclosing")?e:null},zt=function(e,t){const r=kt(e);if(r){const e=r.children;if(e.length){if("right"===t)return zt(e[e.length-1],"right");if("left"===t)return zt(e[0],"left")}}return e},St=function(e,t){if(!e)return null;t&&(e=zt(e,t));const r=e.classes[0];return xt[r]||null},Mt=function(e,t){const r=["nulldelimiter"].concat(e.baseSizingClasses());return We(t.concat(r))},At=function(e,t,r){if(!e)return We();if(ht[e.type]){let n=ht[e.type](e,t);if(r&&t.size!==r.size){n=We(t.sizingClasses(r),[n],t);const e=t.sizeMultiplier/r.sizeMultiplier;n.height*=e,n.depth*=e}return n}throw new n("Got group of unknown type: '"+e.type+"'")};function Tt(e,t){const r=We(["katex-base"],e,t),n=We(["katex-strut"]);return n.style.height=N(r.height+r.depth),r.depth&&(n.style.verticalAlign=N(-r.depth)),r.children.unshift(n),r}function Ct(e,t){let r=null;1===e.length&&"tag"===e[0].type&&(r=e[0].tag,e=e[0].body);const n=wt(e,t,"root");let o;2===n.length&&n[1].hasClass("katex-tag")&&(o=n.pop());const s=[];let i,l=[];for(let e=0;e<n.length;e++)if(l.push(n[e]),n[e].hasClass("mbin")||n[e].hasClass("mrel")||n[e].hasClass("allowbreak")){let r=!1;for(;e<n.length-1&&n[e+1].hasClass("mspace")&&!n[e+1].hasClass("katex-newline");)e++,l.push(n[e]),n[e].hasClass("nobreak")&&(r=!0);r||(s.push(Tt(l,t)),l=[])}else n[e].hasClass("katex-newline")&&(l.pop(),l.length>0&&(s.push(Tt(l,t)),l=[]),s.push(n[e]));l.length>0&&s.push(Tt(l,t)),r?(i=Tt(wt(r,t,!0),t),i.classes=["katex-tag"],s.push(i)):o&&s.push(o);const a=We(["katex-html"],s);if(a.setAttribute("aria-hidden","true"),i){const e=i.children[0];e.style.height=N(a.height+a.depth),a.depth&&(e.style.verticalAlign=N(-a.depth))}return a}function Bt(e){return new I(e)}class qt{constructor(e,t,r){this.type=void 0,this.attributes=void 0,this.children=void 0,this.classes=void 0,this.type=e,this.attributes={},this.children=t||[],this.classes=r||[]}setAttribute(e,t){this.attributes[e]=t}getAttribute(e){return this.attributes[e]}toNode(){const e=document.createElementNS("http://www.w3.org/1998/Math/MathML",this.type);for(const t of Object.entries(this.attributes)){const r=t[0],n=t[1];e.setAttribute(r,n)}this.classes.length>0&&(e.className=D(this.classes));for(let t=0;t<this.children.length;t++)if(this.children[t]instanceof It&&this.children[t+1]instanceof It){let r=this.children[t].toText()+this.children[++t].toText();for(;this.children[t+1]instanceof It;)r+=this.children[++t].toText();e.appendChild(new It(r).toNode())}else e.appendChild(this.children[t].toNode());return e}toMarkup(){let e="<"+this.type;for(const t of Object.entries(this.attributes)){const r=t[0],n=t[1];e+=" "+r+'="',e+=a(n),e+='"'}this.classes.length>0&&(e+=' class ="'+a(D(this.classes))+'"'),e+=">";for(let t=0;t<this.children.length;t++)e+=this.children[t].toMarkup();return e+="</"+this.type+">",e}toText(){return this.children.map(e=>e.toText()).join("")}}class It{constructor(e){this.text=void 0,this.text=e}toNode(){return document.createTextNode(this.text)}toMarkup(){return a(this.toText())}toText(){return this.text}}class Rt{constructor(e){this.width=void 0,this.character=void 0,this.width=e,this.character=e>=.05555&&e<=.05556?"\u200a":e>=.1666&&e<=.1667?"\u2009":e>=.2222&&e<=.2223?"\u2005":e>=.2777&&e<=.2778?"\u2005\u200a":e>=-.05556&&e<=-.05555?"\u200a\u2063":e>=-.1667&&e<=-.1666?"\u2009\u2063":e>=-.2223&&e<=-.2222?"\u205f\u2063":e>=-.2778&&e<=-.2777?"\u2005\u2063":null}toNode(){if(this.character)return document.createTextNode(this.character);{const e=document.createElementNS("http://www.w3.org/1998/Math/MathML","mspace");return e.setAttribute("width",N(this.width)),e}}toMarkup(){return this.character?"<mtext>"+this.character+"</mtext>":'<mspace width="'+N(this.width)+'"/>'}toText(){return this.character?this.character:" "}}const Ot=new Set(["\\imath","\\jmath"]),Et=new Set(["mrow","mtable"]),Ht=function(e,t,r){var n,o;return ne[t][e]&&ne[t][e].replace&&55349!==e.charCodeAt(0)&&(!Object.prototype.hasOwnProperty.call(we,e)||"tt"!==(null==r||null==(n=r.fontFamily)?void 0:n.slice(4,6))&&"tt"!==(null==r||null==(o=r.font)?void 0:o.slice(4,6)))&&(e=ne[t][e].replace),new It(e)},Nt=function(e){return 1!==e.length||e[0]instanceof I?new qt("mrow",e):e[0]},Dt={mathit:"italic",boldsymbol:e=>"textord"===e.type?"bold":"bold-italic",mathbf:"bold",mathbb:"double-struck",mathsfit:"sans-serif-italic",mathfrak:"fraktur",mathscr:"script",mathcal:"script",mathsf:"sans-serif",mathtt:"monospace"},Lt=(e,t)=>{if("text"===e.mode){if("texttt"===t.fontFamily)return"monospace";if("textsf"===t.fontFamily)return"textit"===t.fontShape&&"textbf"===t.fontWeight?"sans-serif-bold-italic":"textit"===t.fontShape?"sans-serif-italic":"textbf"===t.fontWeight?"bold-sans-serif":"sans-serif";if("textit"===t.fontShape&&"textbf"===t.fontWeight)return"bold-italic";if("textit"===t.fontShape)return"italic";if("textbf"===t.fontWeight)return"bold"}const r=t.font;if(!r||"mathnormal"===r)return null;const n=e.mode,o=Dt[r];if(o)return"function"==typeof o?o(e):o;let s=e.text;if(Ot.has(s))return null;if(ne[n][s]){const e=ne[n][s].replace;e&&(s=e)}return ee(s,tt[r].fontName,n)?tt[r].variant:null};function Ft(e){if(!e)return!1;if("mi"===e.type&&1===e.children.length){const t=e.children[0];return t instanceof It&&"."===t.text}if("mo"===e.type&&1===e.children.length&&"true"===e.getAttribute("separator")&&"0em"===e.getAttribute("lspace")&&"0em"===e.getAttribute("rspace")){const t=e.children[0];return t instanceof It&&","===t.text}return!1}const Pt=function(e,t,r){if(1===e.length){const n=Gt(e[0],t);return r&&n instanceof qt&&"mo"===n.type&&(n.setAttribute("lspace","0em"),n.setAttribute("rspace","0em")),[n]}const n=[];let o;for(let r=0;r<e.length;r++){const s=Gt(e[r],t);if(s instanceof qt&&o instanceof qt){if("mtext"===s.type&&"mtext"===o.type&&s.getAttribute("mathvariant")===o.getAttribute("mathvariant")){o.children.push(...s.children);continue}if("mn"===s.type&&"mn"===o.type){o.children.push(...s.children);continue}if(Ft(s)&&"mn"===o.type){o.children.push(...s.children);continue}if("mn"===s.type&&Ft(o))s.children=[...o.children,...s.children],n.pop();else if(("msup"===s.type||"msub"===s.type)&&s.children.length>=1&&("mn"===o.type||Ft(o))){const e=s.children[0];e instanceof qt&&"mn"===e.type&&(e.children=[...o.children,...e.children],n.pop())}else if("mi"===o.type&&1===o.children.length){const e=o.children[0];if(e instanceof It&&"\u0338"===e.text&&("mo"===s.type||"mi"===s.type||"mn"===s.type)){const e=s.children[0];e instanceof It&&e.text.length>0&&(e.text=e.text.slice(0,1)+"\u0338"+e.text.slice(1),n.pop())}}}n.push(s),o=s}return n},Vt=function(e,t,r){return Nt(Pt(e,t,r))},Gt=function(e,t){if(!e)return new qt("mrow");if(mt[e.type])return mt[e.type](e,t);throw new n("Got group of unknown type: '"+e.type+"'")};function jt(e,t,r,n,o){const s=Pt(e,r);let i;i=1===s.length&&s[0]instanceof qt&&Et.has(s[0].type)?s[0]:new qt("mrow",s);const l=new qt("annotation",[new It(t)]);l.setAttribute("encoding","application/x-tex");const a=new qt("semantics",[i,l]),c=new qt("math",[a]);c.setAttribute("xmlns","http://www.w3.org/1998/Math/MathML"),n&&c.setAttribute("display","block");return We([o?"katex":"katex-mathml"],[c])}const Ut=[[1,1,1],[2,1,1],[3,1,1],[4,2,1],[5,2,1],[6,3,1],[7,4,2],[8,6,3],[9,7,6],[10,8,7],[11,10,9]],Yt=[.5,.6,.7,.8,.9,1,1.2,1.44,1.728,2.074,2.488],Xt=function(e,t){return t.size<2?e:Ut[e-1][t.size-1]};class Wt{constructor(e){this.style=void 0,this.color=void 0,this.size=void 0,this.textSize=void 0,this.phantom=void 0,this.font=void 0,this.fontFamily=void 0,this.fontWeight=void 0,this.fontShape=void 0,this.sizeMultiplier=void 0,this.maxSize=void 0,this.minRuleThickness=void 0,this._fontMetrics=void 0,this.strict=void 0,this.style=e.style,this.color=e.color,this.size=e.size||Wt.BASESIZE,this.textSize=e.textSize||this.size,this.phantom=!!e.phantom,this.font=e.font||"",this.fontFamily=e.fontFamily||"",this.fontWeight=e.fontWeight||"",this.fontShape=e.fontShape||"",this.sizeMultiplier=Yt[this.size-1],this.maxSize=e.maxSize,this.minRuleThickness=e.minRuleThickness,this.strict=e.strict,this._fontMetrics=void 0}extend(e){const t={style:this.style,size:this.size,textSize:this.textSize,color:this.color,phantom:this.phantom,font:this.font,fontFamily:this.fontFamily,fontWeight:this.fontWeight,fontShape:this.fontShape,maxSize:this.maxSize,minRuleThickness:this.minRuleThickness,strict:this.strict};return Object.assign(t,e),new Wt(t)}havingStyle(e){return this.style===e?this:this.extend({style:e,size:Xt(this.textSize,e)})}havingCrampedStyle(){return this.havingStyle(this.style.cramp())}havingSize(e){return this.size===e&&this.textSize===e?this:this.extend({style:this.style.text(),size:e,textSize:e,sizeMultiplier:Yt[e-1]})}havingBaseStyle(e){e=e||this.style.text();const t=Xt(Wt.BASESIZE,e);return this.size===t&&this.textSize===Wt.BASESIZE&&this.style===e?this:this.extend({style:e,size:t})}havingBaseSizing(){let e;switch(this.style.id){case 4:case 5:e=3;break;case 6:case 7:e=1;break;default:e=6}return this.extend({style:this.style.text(),size:e})}withColor(e){return this.extend({color:e})}withPhantom(){return this.extend({phantom:!0})}withFont(e){return this.extend({font:e})}withTextFontFamily(e){return this.extend({fontFamily:e,font:""})}withTextFontWeight(e){return this.extend({fontWeight:e,font:""})}withTextFontShape(e){return this.extend({fontShape:e,font:""})}sizingClasses(e){return e.size!==this.size?["katex-sizing","reset-size"+e.size,"size"+this.size]:[]}baseSizingClasses(){return this.size!==Wt.BASESIZE?["katex-sizing","reset-size"+this.size,"size"+Wt.BASESIZE]:[]}fontMetrics(){return this._fontMetrics||(this._fontMetrics=function(e){let t;if(t=e>=5?0:e>=3?1:2,!te[t]){const e=te[t]={cssEmPerMu:J.quad[t]/18};for(const r of Object.keys(J))e[r]=J[r][t]}return te[t]}(this.size)),this._fontMetrics}getColor(){return this.phantom?"transparent":this.color}}Wt.BASESIZE=6;var _t=Wt;const $t=e=>new _t({style:e.displayMode?S.DISPLAY:S.TEXT,maxSize:e.maxSize,minRuleThickness:e.minRuleThickness,strict:e.strict}),Zt=function(e,t){if(t.displayMode){const r=["katex-display"];t.leqno&&r.push("leqno"),t.fleqn&&r.push("fleqn"),e=We(r,[e])}return e},Kt=function(e,t,r){const n=$t(r);let o;if("mathml"===r.output)return jt(e,t,n,r.displayMode,!0);if("html"===r.output){const t=Ct(e,n);o=We(["katex"],[t])}else{const s=jt(e,t,n,r.displayMode,!1),i=Ct(e,n);o=We(["katex"],[s,i])}return Zt(o,r)};const Jt={widehat:"^",widecheck:"\u02c7",widetilde:"~",utilde:"~",overleftarrow:"\u2190",underleftarrow:"\u2190",xleftarrow:"\u2190",overrightarrow:"\u2192",underrightarrow:"\u2192",xrightarrow:"\u2192",underbrace:"\u23df",overbrace:"\u23de",underbracket:"\u23b5",overbracket:"\u23b4",overgroup:"\u23e0",undergroup:"\u23e1",overleftrightarrow:"\u2194",underleftrightarrow:"\u2194",xleftrightarrow:"\u2194",Overrightarrow:"\u21d2",xRightarrow:"\u21d2",overleftharpoon:"\u21bc",xleftharpoonup:"\u21bc",overrightharpoon:"\u21c0",xrightharpoonup:"\u21c0",xLeftarrow:"\u21d0",xLeftrightarrow:"\u21d4",xhookleftarrow:"\u21a9",xhookrightarrow:"\u21aa",xmapsto:"\u21a6",xrightharpoondown:"\u21c1",xleftharpoondown:"\u21bd",xrightleftharpoons:"\u21cc",xleftrightharpoons:"\u21cb",xtwoheadleftarrow:"\u219e",xtwoheadrightarrow:"\u21a0",xlongequal:"=",xtofrom:"\u21c4",xrightleftarrows:"\u21c4",xrightequilibrium:"\u21cc",xleftequilibrium:"\u21cb","\\cdrightarrow":"\u2192","\\cdleftarrow":"\u2190","\\cdlongequal":"="},Qt=function(e){const t=new qt("mo",[new It(Jt[e.replace(/^\\/,"")])]);return t.setAttribute("stretchy","true"),t},er={overrightarrow:[["rightarrow"],.888,522,"xMaxYMin"],overleftarrow:[["leftarrow"],.888,522,"xMinYMin"],underrightarrow:[["rightarrow"],.888,522,"xMaxYMin"],underleftarrow:[["leftarrow"],.888,522,"xMinYMin"],xrightarrow:[["rightarrow"],1.469,522,"xMaxYMin"],"\\cdrightarrow":[["rightarrow"],3,522,"xMaxYMin"],xleftarrow:[["leftarrow"],1.469,522,"xMinYMin"],"\\cdleftarrow":[["leftarrow"],3,522,"xMinYMin"],Overrightarrow:[["doublerightarrow"],.888,560,"xMaxYMin"],xRightarrow:[["doublerightarrow"],1.526,560,"xMaxYMin"],xLeftarrow:[["doubleleftarrow"],1.526,560,"xMinYMin"],overleftharpoon:[["leftharpoon"],.888,522,"xMinYMin"],xleftharpoonup:[["leftharpoon"],.888,522,"xMinYMin"],xleftharpoondown:[["leftharpoondown"],.888,522,"xMinYMin"],overrightharpoon:[["rightharpoon"],.888,522,"xMaxYMin"],xrightharpoonup:[["rightharpoon"],.888,522,"xMaxYMin"],xrightharpoondown:[["rightharpoondown"],.888,522,"xMaxYMin"],xlongequal:[["longequal"],.888,334,"xMinYMin"],"\\cdlongequal":[["longequal"],3,334,"xMinYMin"],xtwoheadleftarrow:[["twoheadleftarrow"],.888,334,"xMinYMin"],xtwoheadrightarrow:[["twoheadrightarrow"],.888,334,"xMaxYMin"],overleftrightarrow:[["leftarrow","rightarrow"],.888,522],overbrace:[["leftbrace","midbrace","rightbrace"],1.6,548],underbrace:[["leftbraceunder","midbraceunder","rightbraceunder"],1.6,548],underleftrightarrow:[["leftarrow","rightarrow"],.888,522],xleftrightarrow:[["leftarrow","rightarrow"],1.75,522],xLeftrightarrow:[["doubleleftarrow","doublerightarrow"],1.75,560],xrightleftharpoons:[["leftharpoondownplus","rightharpoonplus"],1.75,716],xleftrightharpoons:[["leftharpoonplus","rightharpoondownplus"],1.75,716],xhookleftarrow:[["leftarrow","righthook"],1.08,522],xhookrightarrow:[["lefthook","rightarrow"],1.08,522],overlinesegment:[["leftlinesegment","rightlinesegment"],.888,522],underlinesegment:[["leftlinesegment","rightlinesegment"],.888,522],overbracket:[["leftbracketover","rightbracketover"],1.6,440],underbracket:[["leftbracketunder","rightbracketunder"],1.6,410],overgroup:[["leftgroup","rightgroup"],.888,342],undergroup:[["leftgroupunder","rightgroupunder"],.888,342],xmapsto:[["leftmapsto","rightarrow"],1.5,522],xtofrom:[["leftToFrom","rightToFrom"],1.75,528],xrightleftarrows:[["baraboveleftarrow","rightarrowabovebar"],1.75,901],xrightequilibrium:[["baraboveshortleftharpoon","rightharpoonaboveshortbar"],1.75,716],xleftequilibrium:[["shortbaraboveleftharpoon","shortrightharpoonabovebar"],1.75,716]},tr=new Set(["widehat","widecheck","widetilde","utilde"]),rr=function(e,t){const r=function(){let r=4e5;const n=e.label.slice(1);if(tr.has(n)&&"base"in e){const o="ordgroup"===e.base.type?e.base.body.length:1;let s,i,l;if(o>5)"widehat"===n||"widecheck"===n?(s=420,r=2364,l=.42,i=n+"4"):(s=312,r=2340,l=.34,i="tilde4");else{const e=[1,1,2,2,3,3][o];"widehat"===n||"widecheck"===n?(r=[0,1062,2364,2364,2364][e],s=[0,239,300,360,420][e],l=[0,.24,.3,.3,.36,.42][e],i=n+e):(r=[0,600,1033,2339,2340][e],s=[0,260,286,306,312][e],l=[0,.26,.286,.3,.306,.34][e],i="tilde"+e)}const a=new $(i),c=new _([a],{width:"100%",height:N(l),viewBox:"0 0 "+r+" "+s,preserveAspectRatio:"none"});return{span:_e([],[c],t),minWidth:0,height:l}}{const e=[],o=er[n];if(!o)throw new Error('No SVG data for "'+n+'".');const s=o[0],i=o[1],l=o[2],a=l/1e3,c=s.length;let h,m;if(1===c){if(4!==o.length)throw new Error('Expected 4-tuple for single-path SVG data "'+n+'".');h=["hide-tail"],m=[o[3]]}else if(2===c)h=["halfarrow-left","halfarrow-right"],m=["xMinYMin","xMaxYMin"];else{if(3!==c)throw new Error("Correct katexImagesData or update code here to support\n                    "+c+" children.");h=["brace-left","brace-center","brace-right"],m=["xMinYMin","xMidYMin","xMaxYMin"]}for(let n=0;n<c;n++){const o=new $(s[n]),u=new _([o],{width:"400em",height:N(a),viewBox:"0 0 "+r+" "+l,preserveAspectRatio:m[n]+" slice"}),p=_e([h[n]],[u],t);if(1===c)return{span:p,minWidth:i,height:a};p.style.height=N(a),e.push(p)}return{span:We(["katex-stretchy"],e,t),minWidth:i,height:a}}}(),n=r.span,o=r.minWidth,s=r.height;return n.height=s,n.style.height=N(s),o>0&&(n.style.minWidth=N(o)),n},nr=new Set(["bin","close","inner","open","punct","rel"]),or=new Set(["accent-token","mathord","op-token","spacing","textord"]);function sr(e,t){if(!e||e.type!==t)throw new Error("Expected node of type "+t+", but got "+(e?"node of type "+e.type:String(e)));return e}function ir(e){const t=lr(e);if(!t)throw new Error("Expected node of symbol group type, but got "+(e?"node of type "+e.type:String(e)));return t}function lr(e){return"atom"===e.type||or.has(e.type)?e:null}function ar(e,t,r){let o="";for(const s of e.body)if("textord"===s.type)o+=s.text;else{if(!r||"spacing"!==s.type||" "!==s.text)throw new n(t,e);o+=" "}return o}const cr=e=>{return e instanceof W?e:((t=e)instanceof j||t instanceof U||t instanceof I)&&1===e.children.length?cr(e.children[0]):void 0;var t},hr=(e,t)=>{let r,n,o;e&&"supsub"===e.type?(n=sr(e.base,"accent"),r=n.base,e.base=r,o=function(e){if(e instanceof j)return e;throw new Error("Expected span<HtmlDomNode> but got "+String(e)+".")}(At(e,t)),e.base=n):(n=sr(e,"accent"),r=n.base);const s=At(r,t.havingCrampedStyle());let i=0;var l,a;n.isShifty&&m(r)&&(i=null!=(l=null==(a=cr(s))?void 0:a.skew)?l:0);const c="\\c"===n.label;let h,u=c?s.height+s.depth:Math.min(s.height,t.fontMetrics().xHeight);if(n.isStretchy)h=rr(n,t),h=Je({positionType:"firstBaseline",children:[{type:"elem",elem:s},{type:"elem",elem:h,wrapperClasses:["svg-align"],wrapperStyle:i>0?{width:"calc(100% - "+N(2*i)+")",marginLeft:N(2*i)}:void 0}]});else{let e,r;"\\vec"===n.label?(e=nt("vec",t),r=rt.vec[1]):(e=je({type:"textord",mode:n.mode,text:n.label},t),e=function(e){if(e instanceof W)return e;throw new Error("Expected symbolNode but got "+String(e)+".")}(e),e.italic=0,r=e.width,c&&(u+=e.depth)),h=We(["accent-body"],[e]);const o="\\textcircled"===n.label;o&&(h.classes.push("accent-full"),u=s.height);let l=i;o||(l-=r/2),h.style.left=N(l),"\\textcircled"===n.label&&(h.style.top=".2em"),h=Je({positionType:"firstBaseline",children:[{type:"elem",elem:s},{type:"kern",size:-u},{type:"elem",elem:h}]})}const p=We(["mord","katex-accent"],[h],t);return o?(o.children[0]=p,o.height=Math.max(p.height,o.height),o.classes[0]="mord",o):p},mr=new RegExp(["\\acute","\\grave","\\ddot","\\tilde","\\bar","\\breve","\\check","\\hat","\\vec","\\dot","\\mathring"].map(e=>"\\"+e).join("|"));ut({type:"accent",names:["\\acute","\\grave","\\ddot","\\tilde","\\bar","\\breve","\\check","\\hat","\\vec","\\dot","\\mathring","\\widecheck","\\widehat","\\widetilde","\\overrightarrow","\\overleftarrow","\\Overrightarrow","\\overleftrightarrow","\\overgroup","\\overlinesegment","\\overleftharpoon","\\overrightharpoon"],numArgs:1,handler:(e,t)=>{const r=dt(t[0]),n=!mr.test(e.funcName),o=!n||"\\widehat"===e.funcName||"\\widetilde"===e.funcName||"\\widecheck"===e.funcName;return{type:"accent",mode:e.parser.mode,label:e.funcName,isStretchy:n,isShifty:o,base:r}},htmlBuilder:hr,mathmlBuilder:(e,t)=>{const r=e.isStretchy?Qt(e.label):new qt("mo",[Ht(e.label,e.mode)]),n=new qt("mover",[Gt(e.base,t),r]);return n.setAttribute("accent","true"),n}}),ut({type:"accent",names:["\\'","\\`","\\^","\\~","\\=","\\u","\\.",'\\"',"\\c","\\r","\\H","\\v","\\textcircled"],numArgs:1,allowedInText:!0,allowedInMath:!0,argTypes:["primitive"],handler:(e,t)=>{const r=t[0];let n=e.parser.mode;return"math"===n&&(Fe({strict:e.parser.settings.strict,errorCode:"mathVsTextAccents",errorMsg:"LaTeX's accent "+e.funcName+" works only in text mode",report:!0}),n="text"),{type:"accent",mode:n,label:e.funcName,isStretchy:!1,isShifty:!0,base:r}}}),ut({type:"accentUnder",names:["\\underleftarrow","\\underrightarrow","\\underleftrightarrow","\\undergroup","\\underlinesegment","\\utilde"],numArgs:1,handler:(e,t)=>{let r=e.parser,n=e.funcName;const o=t[0];return{type:"accentUnder",mode:r.mode,label:n,base:o}},htmlBuilder:(e,t)=>{const r=At(e.base,t),n=rr(e,t),o="\\utilde"===e.label?.12:0,s=Je({positionType:"top",positionData:r.height,children:[{type:"elem",elem:n,wrapperClasses:["svg-align"]},{type:"kern",size:o},{type:"elem",elem:r}]});return We(["mord","accentunder"],[s],t)},mathmlBuilder:(e,t)=>{const r=Qt(e.label),n=new qt("munder",[Gt(e.base,t),r]);return n.setAttribute("accentunder","true"),n}});const ur=e=>{const t=new qt("mpadded",e?[e]:[]);return t.setAttribute("width","+0.6em"),t.setAttribute("lspace","0.3em"),t};ut({type:"xArrow",names:["\\xleftarrow","\\xrightarrow","\\xLeftarrow","\\xRightarrow","\\xleftrightarrow","\\xLeftrightarrow","\\xhookleftarrow","\\xhookrightarrow","\\xmapsto","\\xrightharpoondown","\\xrightharpoonup","\\xleftharpoondown","\\xleftharpoonup","\\xrightleftharpoons","\\xleftrightharpoons","\\xlongequal","\\xtwoheadrightarrow","\\xtwoheadleftarrow","\\xtofrom","\\xrightleftarrows","\\xrightequilibrium","\\xleftequilibrium","\\\\cdrightarrow","\\\\cdleftarrow","\\\\cdlongequal"],numArgs:1,numOptionalArgs:1,handler(e,t,r){let n=e.parser,o=e.funcName;return{type:"xArrow",mode:n.mode,label:o,body:t[0],below:r[0]}},htmlBuilder(e,t){const r=t.style;let n=t.havingStyle(r.sup());const o=Ke(At(e.body,n,t),t),s="\\x"===e.label.slice(0,2)?"x":"cd";let i;o.classes.push(s+"-arrow-pad"),e.below&&(n=t.havingStyle(r.sub()),i=Ke(At(e.below,n,t),t),i.classes.push(s+"-arrow-pad"));const l=rr(e,t),a=-t.fontMetrics().axisHeight+.5*l.height;let c,h=-t.fontMetrics().axisHeight-.5*l.height-.111;if((o.depth>.25||"\\xleftequilibrium"===e.label)&&(h-=o.depth),i){const e=-t.fontMetrics().axisHeight+i.height+.5*l.height+.111;c=Je({positionType:"individualShift",children:[{type:"elem",elem:o,shift:h},{type:"elem",elem:l,shift:a,wrapperClasses:["svg-align"]},{type:"elem",elem:i,shift:e}]})}else c=Je({positionType:"individualShift",children:[{type:"elem",elem:o,shift:h},{type:"elem",elem:l,shift:a,wrapperClasses:["svg-align"]}]});return We(["mrel","x-arrow"],[c],t)},mathmlBuilder(e,t){const r=Qt(e.label);let n;if(r.setAttribute("minsize","x"===e.label.charAt(0)?"1.75em":"3.0em"),e.body){const o=ur(Gt(e.body,t));if(e.below){const s=ur(Gt(e.below,t));n=new qt("munderover",[r,s,o])}else n=new qt("mover",[r,o])}else if(e.below){const o=ur(Gt(e.below,t));n=new qt("munder",[r,o])}else n=ur(),n=new qt("mover",[r,n]);return n}}),ut({type:"mclass",names:["\\mathord","\\mathbin","\\mathrel","\\mathopen","\\mathclose","\\mathpunct","\\mathinner"],numArgs:1,primitive:!0,handler(e,t){let r=e.parser,n=e.funcName;const o=t[0];return{type:"mclass",mode:r.mode,mclass:"m"+n.slice(5),body:gt(o),isCharacterBox:m(o)}},htmlBuilder:function(e,t){const r=wt(e.body,t,!0);return We([e.mclass],r,t)},mathmlBuilder:function(e,t){let r;const n=Pt(e.body,t);return"minner"===e.mclass?r=new qt("mpadded",n):"mord"===e.mclass?e.isCharacterBox?(r=n[0],r.type="mi"):r=new qt("mi",n):(e.isCharacterBox?(r=n[0],r.type="mo"):r=new qt("mo",n),"mbin"===e.mclass?(r.attributes.lspace="0.22em",r.attributes.rspace="0.22em"):"mpunct"===e.mclass?(r.attributes.lspace="0em",r.attributes.rspace="0.17em"):"mopen"!==e.mclass&&"mclose"!==e.mclass||(r.attributes.lspace="0em",r.attributes.rspace="0em")),r}});const pr=e=>{const t="ordgroup"===e.type&&e.body.length?e.body[0]:e;return"atom"!==t.type||"bin"!==t.family&&"rel"!==t.family?"mord":"m"+t.family};ut({type:"mclass",names:["\\@binrel"],numArgs:2,handler(e,t){return{type:"mclass",mode:e.parser.mode,mclass:pr(t[0]),body:gt(t[1]),isCharacterBox:m(t[1])}}}),ut({type:"mclass",names:["\\stackrel","\\overset","\\underset"],numArgs:2,handler(e,t){let r=e.parser,n=e.funcName;const o=t[1],s=t[0];let i;i="\\stackrel"!==n?pr(o):"mrel";const l={type:"op",mode:o.mode,limits:!0,alwaysHandleSupSub:!0,parentIsSupSub:!1,symbol:!1,suppressBaseShift:"\\stackrel"!==n,body:gt(o)},a="\\underset"===n?{type:"supsub",mode:s.mode,base:l,sub:s}:{type:"supsub",mode:s.mode,base:l,sup:s};return{type:"mclass",mode:r.mode,mclass:i,body:[a],isCharacterBox:m(a)}}}),ut({type:"pmb",names:["\\pmb"],numArgs:1,allowedInText:!0,handler(e,t){return{type:"pmb",mode:e.parser.mode,mclass:pr(t[0]),body:gt(t[0])}},htmlBuilder(e,t){const r=wt(e.body,t,!0),n=We([e.mclass],r,t);return n.style.textShadow="0.02em 0.01em 0.04px",n},mathmlBuilder(e,t){const r=Pt(e.body,t),n=new qt("mstyle",r);return n.setAttribute("style","text-shadow: 0.02em 0.01em 0.04px"),n}});const dr={">":"\\\\cdrightarrow","<":"\\\\cdleftarrow","=":"\\\\cdlongequal",A:"\\uparrow",V:"\\downarrow","|":"\\Vert",".":"no arrow"},gr=()=>({type:"styling",body:[],mode:"math",style:"display",resetFont:!0}),fr=e=>"textord"===e.type&&"@"===e.text,br=(e,t)=>("mathord"===e.type||"atom"===e.type)&&e.text===t;function yr(e,t,r){const n=dr[e];switch(n){case"\\\\cdrightarrow":case"\\\\cdleftarrow":return r.callFunction(n,[t[0]],[t[1]]);case"\\uparrow":case"\\downarrow":{const e={type:"atom",text:n,mode:"math",family:"rel"},o={type:"ordgroup",mode:"math",body:[r.callFunction("\\\\cdleft",[t[0]],[]),r.callFunction("\\Big",[e],[]),r.callFunction("\\\\cdright",[t[1]],[])]};return r.callFunction("\\\\cdparent",[o],[])}case"\\\\cdlongequal":return r.callFunction("\\\\cdlongequal",[],[]);case"\\Vert":{const e={type:"textord",text:"\\Vert",mode:"math"};return r.callFunction("\\Big",[e],[])}default:return{type:"textord",text:" ",mode:"math"}}}ut({type:"cdlabel",names:["\\\\cdleft","\\\\cdright"],numArgs:1,handler(e,t){let r=e.parser,n=e.funcName;return{type:"cdlabel",mode:r.mode,side:n.slice(4),label:t[0]}},htmlBuilder(e,t){const r=t.havingStyle(t.style.sup()),n=Ke(At(e.label,r,t),t);return n.classes.push("cd-label-"+e.side),n.style.bottom=N(.8-n.depth),n.height=0,n.depth=0,n},mathmlBuilder(e,t){let r=new qt("mrow",[Gt(e.label,t)]);return r=new qt("mpadded",[r]),r.setAttribute("width","0"),"left"===e.side&&r.setAttribute("lspace","-1width"),r.setAttribute("voffset","0.7em"),r=new qt("mstyle",[r]),r.setAttribute("displaystyle","false"),r.setAttribute("scriptlevel","1"),r}}),ut({type:"cdlabelparent",names:["\\\\cdparent"],numArgs:1,handler(e,t){return{type:"cdlabelparent",mode:e.parser.mode,fragment:t[0]}},htmlBuilder(e,t){const r=Ke(At(e.fragment,t),t);return r.classes.push("cd-vert-arrow"),r},mathmlBuilder(e,t){return new qt("mrow",[Gt(e.fragment,t)])}}),ut({type:"textord",names:["\\@char"],numArgs:1,allowedInText:!0,handler(e,t){let r=e.parser;const o=ar(sr(t[0],"ordgroup"),"\\@char has non-numeric argument");let s,i=parseInt(o);if(isNaN(i))throw new n("\\@char has non-numeric argument "+o);if(i<0||i>1114111)throw new n("\\@char with invalid code point "+o);return i<=65535?s=String.fromCharCode(i):(i-=65536,s=String.fromCharCode(55296+(i>>10),56320+(1023&i))),{type:"textord",mode:r.mode,text:s}}});ut({type:"color",names:["\\textcolor"],numArgs:2,allowedInText:!0,argTypes:["color","original"],handler(e,t){let r=e.parser;const n=sr(t[0],"color-token").color,o=t[1];return{type:"color",mode:r.mode,color:n,body:gt(o)}},htmlBuilder:(e,t)=>{const r=wt(e.body,t.withColor(e.color),!1);return Ze(r)},mathmlBuilder:(e,t)=>{const r=Pt(e.body,t.withColor(e.color)),n=new qt("mstyle",r);return n.setAttribute("mathcolor",e.color),n}}),ut({type:"color",names:["\\color"],numArgs:1,allowedInText:!0,argTypes:["color"],handler(e,t){let r=e.parser,n=e.breakOnTokenText;const o=sr(t[0],"color-token").color;r.gullet.macros.set("\\current@color",o);const s=r.parseExpression(!0,n);return{type:"color",mode:r.mode,color:o,body:s}}}),ut({type:"cr",names:["\\\\"],numArgs:0,numOptionalArgs:0,allowedInText:!0,handler(e){let t=e.parser;const r="["===t.gullet.future().text?t.parseSizeGroup(!0):null,n=!t.settings.displayMode||!Fe({strict:t.settings.strict,errorCode:"newLineInDisplayMode",errorMsg:"In LaTeX, \\\\ or \\newline does nothing in display mode",report:!1});return{type:"cr",mode:t.mode,newLine:n,size:r&&sr(r,"size").value}},htmlBuilder(e,t){const r=We(["mspace"],[],t);return e.newLine&&(r.classes.push("katex-newline"),e.size&&(r.style.marginTop=N(H(e.size,t)))),r},mathmlBuilder(e,t){const r=new qt("mspace");return e.newLine&&(r.setAttribute("linebreak","newline"),e.size&&r.setAttribute("height",N(H(e.size,t)))),r}});const xr={"\\global":"\\global","\\long":"\\\\globallong","\\\\globallong":"\\\\globallong","\\def":"\\gdef","\\gdef":"\\gdef","\\edef":"\\xdef","\\xdef":"\\xdef","\\let":"\\\\globallet","\\futurelet":"\\\\globalfuture"},wr=e=>{const t=e.text;if(/^(?:[\\{}$&#^_]|EOF)$/.test(t))throw new n("Expected a control sequence",e);return t},vr=(e,t,r,n)=>{let o=e.gullet.macros.get(r.text);null==o&&(r.noexpand=!0,o={tokens:[r],numArgs:0,unexpandable:!e.gullet.isExpandable(r.text)}),e.gullet.macros.set(t,o,n)};ut({type:"internal",names:["\\global","\\long","\\\\globallong"],numArgs:0,allowedInText:!0,handler(e){let t=e.parser,r=e.funcName;t.consumeSpaces();const o=t.fetch();if(xr[o.text])return"\\global"!==r&&"\\\\globallong"!==r||(o.text=xr[o.text]),sr(t.parseFunction(),"internal");throw new n("Invalid token after macro prefix",o)}}),ut({type:"internal",names:["\\def","\\gdef","\\edef","\\xdef"],numArgs:0,allowedInText:!0,primitive:!0,handler(e){let t=e.parser,r=e.funcName,o=t.gullet.popToken();const s=o.text;if(/^(?:[\\{}$&#^_]|EOF)$/.test(s))throw new n("Expected a control sequence",o);let i,l=0;const a=[[]];for(;"{"!==t.gullet.future().text;)if(o=t.gullet.popToken(),"#"===o.text){if("{"===t.gullet.future().text){i=t.gullet.future(),a[l].push("{");break}if(o=t.gullet.popToken(),!/^[1-9]$/.test(o.text))throw new n('Invalid argument number "'+o.text+'"');if(parseInt(o.text)!==l+1)throw new n('Argument number "'+o.text+'" out of order');l++,a.push([])}else{if("EOF"===o.text)throw new n("Expected a macro definition");a[l].push(o.text)}let c=t.gullet.consumeArg().tokens;return i&&c.unshift(i),"\\edef"!==r&&"\\xdef"!==r||(c=t.gullet.expandTokens(c),c.reverse()),t.gullet.macros.set(s,{tokens:c,numArgs:l,delimiters:a},r===xr[r]),{type:"internal",mode:t.mode}}}),ut({type:"internal",names:["\\let","\\\\globallet"],numArgs:0,allowedInText:!0,primitive:!0,handler(e){let t=e.parser,r=e.funcName;const n=wr(t.gullet.popToken());t.gullet.consumeSpaces();const o=(e=>{let t=e.gullet.popToken();return"="===t.text&&(t=e.gullet.popToken()," "===t.text&&(t=e.gullet.popToken())),t})(t);return vr(t,n,o,"\\\\globallet"===r),{type:"internal",mode:t.mode}}}),ut({type:"internal",names:["\\futurelet","\\\\globalfuture"],numArgs:0,allowedInText:!0,primitive:!0,handler(e){let t=e.parser,r=e.funcName;const n=wr(t.gullet.popToken()),o=t.gullet.popToken(),s=t.gullet.popToken();return vr(t,n,s,"\\\\globalfuture"===r),t.gullet.pushToken(s),t.gullet.pushToken(o),{type:"internal",mode:t.mode}}});const kr=function(e,t,r){const n=ee(ne.math[e]&&ne.math[e].replace||e,t,r);if(!n)throw new Error("Unsupported symbol "+e+" and font size "+t+".");return n},zr=function(e,t,r,n){const o=r.havingBaseStyle(t),s=We(n.concat(o.sizingClasses(r)),[e],r),i=o.sizeMultiplier/r.sizeMultiplier;return s.height*=i,s.depth*=i,s.maxFontSize=o.sizeMultiplier,s},Sr=function(e,t,r){const n=t.havingBaseStyle(r),o=(1-t.sizeMultiplier/n.sizeMultiplier)*t.fontMetrics().axisHeight;e.classes.push("delimcenter"),e.style.top=N(o),e.height-=o,e.depth+=o},Mr=function(e,t,r,n,o,s){const i=function(e,t,r,n){return Ve(e,"Size"+t+"-Regular",r,n)}(e,t,o,n),l=zr(We(["delimsizing","size"+t],[i],n),S.TEXT,n,s);return r&&Sr(l,n,S.TEXT),l},Ar=function(e,t,r,n){let o;o="Size1-Regular"===t?"delim-size1":"delim-size4";return{type:"elem",elem:We(["delimsizinginner",o],[We([],[Ve(e,t,r,n)])])}},Tr=function(e,t,r){const n=K["Size4-Regular"][e.charCodeAt(0)]?K["Size4-Regular"][e.charCodeAt(0)][4]:K["Size1-Regular"][e.charCodeAt(0)][4],o=new $("inner",function(e,t){switch(e){case"\u239c":return C("M291 0 H417 V"+t+" H291z");case"\u2223":return C("M145 0 H188 V"+t+" H145z");case"\u2225":return C("M145 0 H188 V"+t+" H145z")+C("M367 0 H410 V"+t+" H367z");case"\u239f":return C("M457 0 H583 V"+t+" H457z");case"\u23a2":return C("M319 0 H403 V"+t+" H319z");case"\u23a5":return C("M263 0 H347 V"+t+" H263z");case"\u23aa":return C("M384 0 H504 V"+t+" H384z");case"\u23d0":return C("M312 0 H355 V"+t+" H312z");case"\u2016":return C("M257 0 H300 V"+t+" H257z")+C("M478 0 H521 V"+t+" H478z");default:return""}}(e,Math.round(1e3*t))),s=new _([o],{width:N(n),height:N(t),style:"width:"+N(n),viewBox:"0 0 "+1e3*n+" "+Math.round(1e3*t),preserveAspectRatio:"xMinYMin"}),i=_e([],[s],r);return i.height=t,i.style.height=N(t),i.style.width=N(n),{type:"elem",elem:i}},Cr={type:"kern",size:-.008},Br=new Set(["|","\\lvert","\\rvert","\\vert"]),qr=new Set(["\\|","\\lVert","\\rVert","\\Vert"]),Ir=function(e,t,r,n,o,s){let i,l,a,c,h="",m=0;i=a=c=e,l=null;let u="Size1-Regular";"\\uparrow"===e?a=c="\u23d0":"\\Uparrow"===e?a=c="\u2016":"\\downarrow"===e?i=a="\u23d0":"\\Downarrow"===e?i=a="\u2016":"\\updownarrow"===e?(i="\\uparrow",a="\u23d0",c="\\downarrow"):"\\Updownarrow"===e?(i="\\Uparrow",a="\u2016",c="\\Downarrow"):Br.has(e)?(a="\u2223",h="vert",m=333):qr.has(e)?(a="\u2225",h="doublevert",m=556):"["===e||"\\lbrack"===e?(i="\u23a1",a="\u23a2",c="\u23a3",u="Size4-Regular",h="lbrack",m=667):"]"===e||"\\rbrack"===e?(i="\u23a4",a="\u23a5",c="\u23a6",u="Size4-Regular",h="rbrack",m=667):"\\lfloor"===e||"\u230a"===e?(a=i="\u23a2",c="\u23a3",u="Size4-Regular",h="lfloor",m=667):"\\lceil"===e||"\u2308"===e?(i="\u23a1",a=c="\u23a2",u="Size4-Regular",h="lceil",m=667):"\\rfloor"===e||"\u230b"===e?(a=i="\u23a5",c="\u23a6",u="Size4-Regular",h="rfloor",m=667):"\\rceil"===e||"\u2309"===e?(i="\u23a4",a=c="\u23a5",u="Size4-Regular",h="rceil",m=667):"("===e||"\\lparen"===e?(i="\u239b",a="\u239c",c="\u239d",u="Size4-Regular",h="lparen",m=875):")"===e||"\\rparen"===e?(i="\u239e",a="\u239f",c="\u23a0",u="Size4-Regular",h="rparen",m=875):"\\{"===e||"\\lbrace"===e?(i="\u23a7",l="\u23a8",c="\u23a9",a="\u23aa",u="Size4-Regular"):"\\}"===e||"\\rbrace"===e?(i="\u23ab",l="\u23ac",c="\u23ad",a="\u23aa",u="Size4-Regular"):"\\lgroup"===e||"\u27ee"===e?(i="\u23a7",c="\u23a9",a="\u23aa",u="Size4-Regular"):"\\rgroup"===e||"\u27ef"===e?(i="\u23ab",c="\u23ad",a="\u23aa",u="Size4-Regular"):"\\lmoustache"===e||"\u23b0"===e?(i="\u23a7",c="\u23ad",a="\u23aa",u="Size4-Regular"):"\\rmoustache"!==e&&"\u23b1"!==e||(i="\u23ab",c="\u23a9",a="\u23aa",u="Size4-Regular");const p=kr(i,u,o),d=p.height+p.depth,g=kr(a,u,o),f=g.height+g.depth,b=kr(c,u,o),y=b.height+b.depth;let x=0,w=1;if(null!==l){const e=kr(l,u,o);x=e.height+e.depth,w=2}const v=d+y+x,k=v+Math.max(0,Math.ceil((t-v)/(w*f)))*w*f;let z=n.fontMetrics().axisHeight;r&&(z*=n.sizeMultiplier);const M=k/2-z,A=[];if(h.length>0){const e=k-d-y,t=Math.round(1e3*k),r=function(e,t){switch(e){case"lbrack":return"M403 1759 V84 H666 V0 H319 V1759 v"+t+" v1759 v84 h347 v-84\nH403z M403 1759 V0 H319 V1759 v"+t+" v1759 v84 h84z";case"rbrack":return"M347 1759 V0 H0 V84 H263 V1759 v"+t+" v1759 H0 v84 H347z\nM347 1759 V0 H263 V1759 v"+t+" v1759 h84z";case"vert":return"M145 15 v585 v"+t+" v585 c2.667,10,9.667,15,21,15\nc10,0,16.667,-5,20,-15 v-585 v"+-t+" v-585 c-2.667,-10,-9.667,-15,-21,-15\nc-10,0,-16.667,5,-20,15z M188 15 H145 v585 v"+t+" v585 h43z";case"doublevert":return"M145 15 v585 v"+t+" v585 c2.667,10,9.667,15,21,15\nc10,0,16.667,-5,20,-15 v-585 v"+-t+" v-585 c-2.667,-10,-9.667,-15,-21,-15\nc-10,0,-16.667,5,-20,15z M188 15 H145 v585 v"+t+" v585 h43z\nM367 15 v585 v"+t+" v585 c2.667,10,9.667,15,21,15\nc10,0,16.667,-5,20,-15 v-585 v"+-t+" v-585 c-2.667,-10,-9.667,-15,-21,-15\nc-10,0,-16.667,5,-20,15z M410 15 H367 v585 v"+t+" v585 h43z";case"lfloor":return"M319 602 V0 H403 V602 v"+t+" v1715 h263 v84 H319z\nMM319 602 V0 H403 V602 v"+t+" v1715 H319z";case"rfloor":return"M319 602 V0 H403 V602 v"+t+" v1799 H0 v-84 H319z\nMM319 602 V0 H403 V602 v"+t+" v1715 H319z";case"lceil":return"M403 1759 V84 H666 V0 H319 V1759 v"+t+" v602 h84z\nM403 1759 V0 H319 V1759 v"+t+" v602 h84z";case"rceil":return"M347 1759 V0 H0 V84 H263 V1759 v"+t+" v602 h84z\nM347 1759 V0 h-84 V1759 v"+t+" v602 h84z";case"lparen":return"M863,9c0,-2,-2,-5,-6,-9c0,0,-17,0,-17,0c-12.7,0,-19.3,0.3,-20,1\nc-5.3,5.3,-10.3,11,-15,17c-242.7,294.7,-395.3,682,-458,1162c-21.3,163.3,-33.3,349,\n-36,557 l0,"+(t+84)+"c0.2,6,0,26,0,60c2,159.3,10,310.7,24,454c53.3,528,210,\n949.7,470,1265c4.7,6,9.7,11.7,15,17c0.7,0.7,7,1,19,1c0,0,18,0,18,0c4,-4,6,-7,6,-9\nc0,-2.7,-3.3,-8.7,-10,-18c-135.3,-192.7,-235.5,-414.3,-300.5,-665c-65,-250.7,-102.5,\n-544.7,-112.5,-882c-2,-104,-3,-167,-3,-189\nl0,-"+(t+92)+"c0,-162.7,5.7,-314,17,-454c20.7,-272,63.7,-513,129,-723c65.3,\n-210,155.3,-396.3,270,-559c6.7,-9.3,10,-15.3,10,-18z";case"rparen":return"M76,0c-16.7,0,-25,3,-25,9c0,2,2,6.3,6,13c21.3,28.7,42.3,60.3,\n63,95c96.7,156.7,172.8,332.5,228.5,527.5c55.7,195,92.8,416.5,111.5,664.5\nc11.3,139.3,17,290.7,17,454c0,28,1.7,43,3.3,45l0,"+(t+9)+"\nc-3,4,-3.3,16.7,-3.3,38c0,162,-5.7,313.7,-17,455c-18.7,248,-55.8,469.3,-111.5,664\nc-55.7,194.7,-131.8,370.3,-228.5,527c-20.7,34.7,-41.7,66.3,-63,95c-2,3.3,-4,7,-6,11\nc0,7.3,5.7,11,17,11c0,0,11,0,11,0c9.3,0,14.3,-0.3,15,-1c5.3,-5.3,10.3,-11,15,-17\nc242.7,-294.7,395.3,-681.7,458,-1161c21.3,-164.7,33.3,-350.7,36,-558\nl0,-"+(t+144)+"c-2,-159.3,-10,-310.7,-24,-454c-53.3,-528,-210,-949.7,\n-470,-1265c-4.7,-6,-9.7,-11.7,-15,-17c-0.7,-0.7,-6.7,-1,-18,-1z";default:throw new Error("Unknown stretchy delimiter.")}}(h,Math.round(1e3*e)),o=new $(h,r),s=N(m/1e3),i=N(t/1e3),l=new _([o],{width:s,height:i,viewBox:"0 0 "+m+" "+t}),a=_e([],[l],n);a.height=t/1e3,a.style.width=s,a.style.height=i,A.push({type:"elem",elem:a})}else{if(A.push(Ar(c,u,o,n)),A.push(Cr),null===l){const e=k-d-y+.016;A.push(Tr(a,e,n))}else{const e=(k-d-y-x)/2+.016;A.push(Tr(a,e,n)),A.push(Cr),A.push(Ar(l,u,o,n)),A.push(Cr),A.push(Tr(a,e,n))}A.push(Cr),A.push(Ar(i,u,o,n))}const T=n.havingBaseStyle(S.TEXT),C=Je({positionType:"bottom",positionData:M,children:A});return zr(We(["delimsizing","mult"],[C],T),S.TEXT,n,s)},Rr=.08,Or=function(e,t,r,n,o){const s=function(e,t,r){t*=1e3;let n="";switch(e){case"sqrtMain":n=function(e,t){return"M95,"+(622+e+t)+"\nc-2.7,0,-7.17,-2.7,-13.5,-8c-5.8,-5.3,-9.5,-10,-9.5,-14\nc0,-2,0.3,-3.3,1,-4c1.3,-2.7,23.83,-20.7,67.5,-54\nc44.2,-33.3,65.8,-50.3,66.5,-51c1.3,-1.3,3,-2,5,-2c4.7,0,8.7,3.3,12,10\ns173,378,173,378c0.7,0,35.3,-71,104,-213c68.7,-142,137.5,-285,206.5,-429\nc69,-144,104.5,-217.7,106.5,-221\nl"+e/2.075+" -"+e+"\nc5.3,-9.3,12,-14,20,-14\nH400000v"+(40+e)+"H845.2724\ns-225.272,467,-225.272,467s-235,486,-235,486c-2.7,4.7,-9,7,-19,7\nc-6,0,-10,-1,-12,-3s-194,-422,-194,-422s-65,47,-65,47z\nM"+(834+e)+" "+t+"h400000v"+(40+e)+"h-400000z"}(t,B);break;case"sqrtSize1":n=function(e,t){return"M263,"+(601+e+t)+"c0.7,0,18,39.7,52,119\nc34,79.3,68.167,158.7,102.5,238c34.3,79.3,51.8,119.3,52.5,120\nc340,-704.7,510.7,-1060.3,512,-1067\nl"+e/2.084+" -"+e+"\nc4.7,-7.3,11,-11,19,-11\nH40000v"+(40+e)+"H1012.3\ns-271.3,567,-271.3,567c-38.7,80.7,-84,175,-136,283c-52,108,-89.167,185.3,-111.5,232\nc-22.3,46.7,-33.8,70.3,-34.5,71c-4.7,4.7,-12.3,7,-23,7s-12,-1,-12,-1\ns-109,-253,-109,-253c-72.7,-168,-109.3,-252,-110,-252c-10.7,8,-22,16.7,-34,26\nc-22,17.3,-33.3,26,-34,26s-26,-26,-26,-26s76,-59,76,-59s76,-60,76,-60z\nM"+(1001+e)+" "+t+"h400000v"+(40+e)+"h-400000z"}(t,B);break;case"sqrtSize2":n=function(e,t){return"M983 "+(10+e+t)+"\nl"+e/3.13+" -"+e+"\nc4,-6.7,10,-10,18,-10 H400000v"+(40+e)+"\nH1013.1s-83.4,268,-264.1,840c-180.7,572,-277,876.3,-289,913c-4.7,4.7,-12.7,7,-24,7\ns-12,0,-12,0c-1.3,-3.3,-3.7,-11.7,-7,-25c-35.3,-125.3,-106.7,-373.3,-214,-744\nc-10,12,-21,25,-33,39s-32,39,-32,39c-6,-5.3,-15,-14,-27,-26s25,-30,25,-30\nc26.7,-32.7,52,-63,76,-91s52,-60,52,-60s208,722,208,722\nc56,-175.3,126.3,-397.3,211,-666c84.7,-268.7,153.8,-488.2,207.5,-658.5\nc53.7,-170.3,84.5,-266.8,92.5,-289.5z\nM"+(1001+e)+" "+t+"h400000v"+(40+e)+"h-400000z"}(t,B);break;case"sqrtSize3":n=function(e,t){return"M424,"+(2398+e+t)+"\nc-1.3,-0.7,-38.5,-172,-111.5,-514c-73,-342,-109.8,-513.3,-110.5,-514\nc0,-2,-10.7,14.3,-32,49c-4.7,7.3,-9.8,15.7,-15.5,25c-5.7,9.3,-9.8,16,-12.5,20\ns-5,7,-5,7c-4,-3.3,-8.3,-7.7,-13,-13s-13,-13,-13,-13s76,-122,76,-122s77,-121,77,-121\ns209,968,209,968c0,-2,84.7,-361.7,254,-1079c169.3,-717.3,254.7,-1077.7,256,-1081\nl"+e/4.223+" -"+e+"c4,-6.7,10,-10,18,-10 H400000\nv"+(40+e)+"H1014.6\ns-87.3,378.7,-272.6,1166c-185.3,787.3,-279.3,1182.3,-282,1185\nc-2,6,-10,9,-24,9\nc-8,0,-12,-0.7,-12,-2z M"+(1001+e)+" "+t+"\nh400000v"+(40+e)+"h-400000z"}(t,B);break;case"sqrtSize4":n=function(e,t){return"M473,"+(2713+e+t)+"\nc339.3,-1799.3,509.3,-2700,510,-2702 l"+e/5.298+" -"+e+"\nc3.3,-7.3,9.3,-11,18,-11 H400000v"+(40+e)+"H1017.7\ns-90.5,478,-276.2,1466c-185.7,988,-279.5,1483,-281.5,1485c-2,6,-10,9,-24,9\nc-8,0,-12,-0.7,-12,-2c0,-1.3,-5.3,-32,-16,-92c-50.7,-293.3,-119.7,-693.3,-207,-1200\nc0,-1.3,-5.3,8.7,-16,30c-10.7,21.3,-21.3,42.7,-32,64s-16,33,-16,33s-26,-26,-26,-26\ns76,-153,76,-153s77,-151,77,-151c0.7,0.7,35.7,202,105,604c67.3,400.7,102,602.7,104,\n606zM"+(1001+e)+" "+t+"h400000v"+(40+e)+"H1017.7z"}(t,B);break;case"sqrtTall":n=function(e,t,r){return"M702 "+(e+t)+"H400000"+(40+e)+"\nH742v"+(r-54-t-e)+"l-4 4-4 4c-.667.7 -2 1.5-4 2.5s-4.167 1.833-6.5 2.5-5.5 1-9.5 1\nh-12l-28-84c-16.667-52-96.667 -294.333-240-727l-212 -643 -85 170\nc-4-3.333-8.333-7.667-13 -13l-13-13l77-155 77-156c66 199.333 139 419.667\n219 661 l218 661zM702 "+t+"H400000v"+(40+e)+"H742z"}(t,B,r)}return n}(e,n,r),i=new $(e,s),l=new _([i],{width:"400em",height:N(t),viewBox:"0 0 400000 "+r,preserveAspectRatio:"xMinYMin slice"});return _e(["hide-tail"],[l],o)},Er=new Set(["(","\\lparen",")","\\rparen","[","\\lbrack","]","\\rbrack","\\{","\\lbrace","\\}","\\rbrace","\\lfloor","\\rfloor","\u230a","\u230b","\\lceil","\\rceil","\u2308","\u2309","\\surd"]),Hr=new Set(["\\uparrow","\\downarrow","\\updownarrow","\\Uparrow","\\Downarrow","\\Updownarrow","|","\\|","\\vert","\\Vert","\\lvert","\\rvert","\\lVert","\\rVert","\\lgroup","\\rgroup","\u27ee","\u27ef","\\lmoustache","\\rmoustache","\u23b0","\u23b1"]),Nr=new Set(["<",">","\\langle","\\rangle","/","\\backslash","\\lt","\\gt"]),Dr=[0,1.2,1.8,2.4,3],Lr=function(e,t,r,o,s){if("<"===e||"\\lt"===e||"\u27e8"===e?e="\\langle":">"!==e&&"\\gt"!==e&&"\u27e9"!==e||(e="\\rangle"),Er.has(e)||Nr.has(e))return Mr(e,t,!1,r,o,s);if(Hr.has(e))return Ir(e,Dr[t],!1,r,o,s);throw new n("Illegal delimiter: '"+e+"'")},Fr=[{type:"small",style:S.SCRIPTSCRIPT},{type:"small",style:S.SCRIPT},{type:"small",style:S.TEXT},{type:"large",size:1},{type:"large",size:2},{type:"large",size:3},{type:"large",size:4}],Pr=[{type:"small",style:S.SCRIPTSCRIPT},{type:"small",style:S.SCRIPT},{type:"small",style:S.TEXT},{type:"stack"}],Vr=[{type:"small",style:S.SCRIPTSCRIPT},{type:"small",style:S.SCRIPT},{type:"small",style:S.TEXT},{type:"large",size:1},{type:"large",size:2},{type:"large",size:3},{type:"large",size:4},{type:"stack"}],Gr=function(e){if("small"===e.type)return"Main-Regular";if("large"===e.type)return"Size"+e.size+"-Regular";if("stack"===e.type)return"Size4-Regular";{const t=e.type;throw new Error("Add support for delim type '"+t+"' here.")}},jr=function(e,t,r,n){for(let o=Math.min(2,3-n.style.size);o<r.length;o++){const s=r[o];if("stack"===s.type)break;const i=kr(e,Gr(s),"math");let l=i.height+i.depth;if("small"===s.type){l*=n.havingBaseStyle(s.style).sizeMultiplier}if(l>t)return s}return r[r.length-1]},Ur=function(e,t,r,n,o,s){let i;"<"===e||"\\lt"===e||"\u27e8"===e?e="\\langle":">"!==e&&"\\gt"!==e&&"\u27e9"!==e||(e="\\rangle"),i=Nr.has(e)?Fr:Er.has(e)?Vr:Pr;const l=jr(e,t,i,n);return"small"===l.type?function(e,t,r,n,o,s){const i=Ve(e,"Main-Regular",o,n),l=zr(i,t,n,s);return r&&Sr(l,n,t),l}(e,l.style,r,n,o,s):"large"===l.type?Mr(e,l.size,r,n,o,s):Ir(e,t,r,n,o,s)},Yr=function(e,t,r,n,o,s){const i=n.fontMetrics().axisHeight*n.sizeMultiplier,l=5/n.fontMetrics().ptPerEm,a=Math.max(t-i,r+i),c=Math.max(a/500*901,2*a-l);return Ur(e,c,!0,n,o,s)},Xr={"\\bigl":{mclass:"mopen",size:1},"\\Bigl":{mclass:"mopen",size:2},"\\biggl":{mclass:"mopen",size:3},"\\Biggl":{mclass:"mopen",size:4},"\\bigr":{mclass:"mclose",size:1},"\\Bigr":{mclass:"mclose",size:2},"\\biggr":{mclass:"mclose",size:3},"\\Biggr":{mclass:"mclose",size:4},"\\bigm":{mclass:"mrel",size:1},"\\Bigm":{mclass:"mrel",size:2},"\\biggm":{mclass:"mrel",size:3},"\\Biggm":{mclass:"mrel",size:4},"\\big":{mclass:"mord",size:1},"\\Big":{mclass:"mord",size:2},"\\bigg":{mclass:"mord",size:3},"\\Bigg":{mclass:"mord",size:4}},Wr=new Set(["(","\\lparen",")","\\rparen","[","\\lbrack","]","\\rbrack","\\{","\\lbrace","\\}","\\rbrace","\\lfloor","\\rfloor","\u230a","\u230b","\\lceil","\\rceil","\u2308","\u2309","<",">","\\langle","\u27e8","\\rangle","\u27e9","\\lt","\\gt","\\lvert","\\rvert","\\lVert","\\rVert","\\lgroup","\\rgroup","\u27ee","\u27ef","\\lmoustache","\\rmoustache","\u23b0","\u23b1","/","\\backslash","|","\\vert","\\|","\\Vert","\\uparrow","\\Uparrow","\\downarrow","\\Downarrow","\\updownarrow","\\Updownarrow","."]);function _r(e){return"isMiddle"in e}function $r(e,t){const r=lr(e);if(r&&Wr.has(r.text))return r;throw new n(r?"Invalid delimiter '"+r.text+"' after '"+t.funcName+"'":"Invalid delimiter type '"+e.type+"'",e)}function Zr(e){if(!e.body)throw new Error("Bug: The leftright ParseNode wasn't fully parsed.")}ut({type:"delimsizing",names:["\\bigl","\\Bigl","\\biggl","\\Biggl","\\bigr","\\Bigr","\\biggr","\\Biggr","\\bigm","\\Bigm","\\biggm","\\Biggm","\\big","\\Big","\\bigg","\\Bigg"],numArgs:1,argTypes:["primitive"],handler:(e,t)=>{const r=$r(dt(t[0]),e);return{type:"delimsizing",mode:e.parser.mode,size:Xr[e.funcName].size,mclass:Xr[e.funcName].mclass,delim:r.text}},htmlBuilder:(e,t)=>"."===e.delim?We([e.mclass]):Lr(e.delim,e.size,t,e.mode,[e.mclass]),mathmlBuilder:e=>{const t=[];"."!==e.delim&&t.push(Ht(e.delim,e.mode));const r=new qt("mo",t);"mopen"===e.mclass||"mclose"===e.mclass?r.setAttribute("fence","true"):r.setAttribute("fence","false"),r.setAttribute("stretchy","true");const n=N(Dr[e.size]);return r.setAttribute("minsize",n),r.setAttribute("maxsize",n),r}}),ut({type:"leftright-right",names:["\\right"],numArgs:1,primitive:!0,handler:(e,t)=>{const r=e.parser.gullet.macros.get("\\current@color");if(r&&"string"!=typeof r)throw new n("\\current@color set to non-string in \\right");return{type:"leftright-right",mode:e.parser.mode,delim:$r(t[0],e).text,color:r}}}),ut({type:"leftright",names:["\\left"],numArgs:1,primitive:!0,handler:(e,t)=>{const r=$r(t[0],e),n=e.parser;++n.leftrightDepth;const o=n.parseExpression(!1);--n.leftrightDepth,n.expect("\\right",!1);const s=sr(n.parseFunction(),"leftright-right");return{type:"leftright",mode:n.mode,body:o,left:r.text,right:s.delim,rightColor:s.color}},htmlBuilder:(e,t)=>{Zr(e);const r=wt(e.body,t,!0,["mopen","mclose"]);let n,o,s=0,i=0,l=!1;for(let e=0;e<r.length;e++){_r(r[e])?l=!0:(s=Math.max(r[e].height,s),i=Math.max(r[e].depth,i))}if(s*=t.sizeMultiplier,i*=t.sizeMultiplier,n="."===e.left?Mt(t,["mopen"]):Yr(e.left,s,i,t,e.mode,["mopen"]),r.unshift(n),l)for(let t=1;t<r.length;t++){const n=r[t];if(_r(n)){const o=n.isMiddle;r[t]=Yr(o.delim,s,i,o.options,e.mode,[])}}if("."===e.right)o=Mt(t,["mclose"]);else{const r=e.rightColor?t.withColor(e.rightColor):t;o=Yr(e.right,s,i,r,e.mode,["mclose"])}return r.push(o),We(["minner"],r,t)},mathmlBuilder:(e,t)=>{Zr(e);const r=Pt(e.body,t);if("."!==e.left){const t=new qt("mo",[Ht(e.left,e.mode)]);t.setAttribute("fence","true"),r.unshift(t)}if("."!==e.right){const t=new qt("mo",[Ht(e.right,e.mode)]);t.setAttribute("fence","true"),e.rightColor&&t.setAttribute("mathcolor",e.rightColor),r.push(t)}return Nt(r)}}),ut({type:"middle",names:["\\middle"],numArgs:1,primitive:!0,handler:(e,t)=>{const r=$r(t[0],e);if(!e.parser.leftrightDepth)throw new n("\\middle without preceding \\left",r);return{type:"middle",mode:e.parser.mode,delim:r.text}},htmlBuilder:(e,t)=>{let r;return"."===e.delim?r=Mt(t,[]):(r=Lr(e.delim,1,t,e.mode,[]),r.isMiddle={delim:e.delim,options:t}),r},mathmlBuilder:(e,t)=>{const r="\\vert"===e.delim||"|"===e.delim?Ht("|","text"):Ht(e.delim,e.mode),n=new qt("mo",[r]);return n.setAttribute("fence","true"),n.setAttribute("lspace","0.05em"),n.setAttribute("rspace","0.05em"),n}});ut({type:"enclose",names:["\\colorbox"],numArgs:2,allowedInText:!0,argTypes:["color","hbox"],handler(e,t,r){let n=e.parser,o=e.funcName;const s=sr(t[0],"color-token").color,i=t[1];return{type:"enclose",mode:n.mode,label:o,backgroundColor:s,body:i}},htmlBuilder:(e,t)=>{const r=Ke(At(e.body,t),t),n=e.label.slice(1);let o,s,i=t.sizeMultiplier;const l=m(e.body);if("sout"===n)o=We(["katex-stretchy","katex-sout"]),o.height=t.fontMetrics().defaultRuleThickness/i,s=-.5*t.fontMetrics().xHeight;else if("phase"===n){const e=H({number:.6,unit:"pt"},t),n=H({number:.35,unit:"ex"},t);i/=t.havingBaseSizing().sizeMultiplier;const l=r.height+r.depth+e+n;r.style.paddingLeft=N(l/2+e);const c=Math.floor(1e3*l*i),h="M400000 "+(a=c)+" H0 L"+a/2+" 0 l65 45 L145 "+(a-80)+" H400000z",m=new _([new $("phase",h)],{width:"400em",height:N(c/1e3),viewBox:"0 0 400000 "+c,preserveAspectRatio:"xMinYMin slice"});o=_e(["hide-tail"],[m],t),o.style.height=N(l),s=r.depth+e+n}else{let i,a;/cancel/.test(n)?l||r.classes.push("cancel-pad"):"angl"===n?r.classes.push("anglpad"):r.classes.push("boxpad");let c=0;/box/.test(n)?(c=Math.max(t.fontMetrics().fboxrule,t.minRuleThickness),i=t.fontMetrics().fboxsep+("colorbox"===n?0:c),a=i):"angl"===n?(c=Math.max(t.fontMetrics().defaultRuleThickness,t.minRuleThickness),i=4*c,a=Math.max(0,.25-r.depth)):(i=l?.2:0,a=i),o=function(e,t,r,n,o){let s;const i=e.height+e.depth+r+n;if(/fbox|color|angl/.test(t)){if(s=We(["katex-stretchy",t],[],o),"fbox"===t){const e=o.color&&o.getColor();e&&(s.style.borderColor=e)}}else{const e=[];/^[bx]cancel$/.test(t)&&e.push(new Z({x1:"0",y1:"0",x2:"100%",y2:"100%","stroke-width":"0.046em"})),/^x?cancel$/.test(t)&&e.push(new Z({x1:"0",y1:"100%",x2:"100%",y2:"0","stroke-width":"0.046em"}));const r=new _(e,{width:"100%",height:N(i)});s=_e([],[r],o)}return s.height=i,s.style.height=N(i),s}(r,n,i,a,t),/fbox|boxed|fcolorbox/.test(n)?(o.style.borderStyle="solid",o.style.borderWidth=N(c)):"angl"===n&&.049!==c&&(o.style.borderTopWidth=N(c),o.style.borderRightWidth=N(c)),s=r.depth+a,e.backgroundColor&&(o.style.backgroundColor=e.backgroundColor,e.borderColor&&(o.style.borderColor=e.borderColor))}var a;let c;if(e.backgroundColor)c=Je({positionType:"individualShift",children:[{type:"elem",elem:o,shift:s},{type:"elem",elem:r,shift:0}]});else{const e=/cancel|phase/.test(n)?["svg-align"]:[];c=Je({positionType:"individualShift",children:[{type:"elem",elem:r,shift:0},{type:"elem",elem:o,shift:s,wrapperClasses:e}]})}return/cancel/.test(n)&&(c.height=r.height,c.depth=r.depth),/cancel/.test(n)&&!l?We(["mord","cancel-lap"],[c],t):We(["mord"],[c],t)},mathmlBuilder:(e,t)=>{let r;const n=new qt(e.label.includes("colorbox")?"mpadded":"menclose",[Gt(e.body,t)]);switch(e.label){case"\\cancel":n.setAttribute("notation","updiagonalstrike");break;case"\\bcancel":n.setAttribute("notation","downdiagonalstrike");break;case"\\phase":n.setAttribute("notation","phasorangle");break;case"\\sout":n.setAttribute("notation","horizontalstrike");break;case"\\fbox":n.setAttribute("notation","box");break;case"\\angl":n.setAttribute("notation","actuarial");break;case"\\fcolorbox":case"\\colorbox":if(r=t.fontMetrics().fboxsep*t.fontMetrics().ptPerEm,n.setAttribute("width","+"+2*r+"pt"),n.setAttribute("height","+"+2*r+"pt"),n.setAttribute("lspace",r+"pt"),n.setAttribute("voffset",r+"pt"),"\\fcolorbox"===e.label){const r=Math.max(t.fontMetrics().fboxrule,t.minRuleThickness);n.setAttribute("style","border: "+N(r)+" solid "+e.borderColor)}break;case"\\xcancel":n.setAttribute("notation","updiagonalstrike downdiagonalstrike")}return e.backgroundColor&&n.setAttribute("mathbackground",e.backgroundColor),n}}),ut({type:"enclose",names:["\\fcolorbox"],numArgs:3,allowedInText:!0,argTypes:["color","color","hbox"],handler(e,t,r){let n=e.parser,o=e.funcName;const s=sr(t[0],"color-token").color,i=sr(t[1],"color-token").color,l=t[2];return{type:"enclose",mode:n.mode,label:o,backgroundColor:i,borderColor:s,body:l}}}),ut({type:"enclose",names:["\\fbox"],numArgs:1,argTypes:["hbox"],allowedInText:!0,handler(e,t){return{type:"enclose",mode:e.parser.mode,label:"\\fbox",body:t[0]}}}),ut({type:"enclose",names:["\\cancel","\\bcancel","\\xcancel","\\phase"],numArgs:1,handler(e,t){let r=e.parser,n=e.funcName;const o=t[0];return{type:"enclose",mode:r.mode,label:n,body:o}}}),ut({type:"enclose",names:["\\sout"],numArgs:1,allowedInText:!0,handler(e,t){let r=e.parser,n=e.funcName;"math"===r.mode&&Fe({strict:r.settings.strict,errorCode:"mathVsSout",errorMsg:"LaTeX's \\sout works only in text mode",report:!0});const o=t[0];return{type:"enclose",mode:r.mode,label:n,body:o}}}),ut({type:"enclose",names:["\\angl"],numArgs:1,argTypes:["hbox"],allowedInText:!1,handler(e,t){return{type:"enclose",mode:e.parser.mode,label:"\\angl",body:t[0]}}});const Kr={};function Jr(e){let t=e.type,r=e.names,n=e.props,o=e.handler,s=e.htmlBuilder,i=e.mathmlBuilder;const l={type:t,numArgs:n.numArgs||0,allowedInText:!1,numOptionalArgs:0,handler:o};for(let e=0;e<r.length;++e)Kr[r[e]]=l;s&&(ht[t]=s),i&&(mt[t]=i)}const Qr={};function en(e,t){Qr[e]=t}class tn{constructor(e,t,r){this.lexer=void 0,this.start=void 0,this.end=void 0,this.lexer=e,this.start=t,this.end=r}static range(e,t){return t?e&&e.loc&&t.loc&&e.loc.lexer===t.loc.lexer?new tn(e.loc.lexer,e.loc.start,t.loc.end):null:e&&e.loc}}class rn{constructor(e,t){this.text=void 0,this.loc=void 0,this.noexpand=void 0,this.treatAsRelax=void 0,this.text=e,this.loc=t}range(e,t){return new rn(t,tn.range(this,e))}}function nn(e){const t=[];e.consumeSpaces();let r=e.fetch().text;for("\\relax"===r&&(e.consume(),e.consumeSpaces(),r=e.fetch().text);"\\hline"===r||"\\hdashline"===r;)e.consume(),t.push("\\hdashline"===r),e.consumeSpaces(),r=e.fetch().text;return t}const on=e=>{if(!e.parser.settings.displayMode)throw new n("{"+e.envName+"} can be used only in display mode.")},sn=new Set(["gather","gather*"]);function ln(e){if(!e.includes("ed"))return!e.includes("*")}function an(e,t,r){let o=t.hskipBeforeAndAfter,s=t.addJot,i=t.cols,l=t.arraystretch,a=t.colSeparationType,c=t.autoTag,h=t.singleRow,m=t.emptySingleRow,u=t.maxNumCols,p=t.leqno;if(e.gullet.beginGroup(),h||e.gullet.macros.set("\\cr","\\\\\\relax"),!l){const t=e.gullet.expandMacroAsText("\\arraystretch");if(null==t)l=1;else if(l=parseFloat(t),!l||l<0)throw new n("Invalid \\arraystretch: "+t)}e.gullet.beginGroup();let d=[];const g=[d],f=[],b=[],y=null!=c?[]:void 0;function x(){c&&e.gullet.macros.set("\\@eqnsw","1",!0)}function w(){y&&(e.gullet.macros.get("\\df@tag")?(y.push(e.subparse([new rn("\\df@tag")])),e.gullet.macros.set("\\df@tag",void 0,!0)):y.push(Boolean(c)&&"1"===e.gullet.macros.get("\\@eqnsw")))}for(x(),b.push(nn(e));;){const t=e.parseExpression(!1,h?"\\end":"\\\\");e.gullet.endGroup(),e.gullet.beginGroup();let o={type:"ordgroup",mode:e.mode,body:t};r&&(o={type:"styling",mode:e.mode,style:r,resetFont:!0,body:[o]}),d.push(o);const s=e.fetch().text;if("&"===s){if(u&&d.length===u){if(h||a)throw new n("Too many tab characters: &",e.nextToken);Fe({strict:e.settings.strict,errorCode:"textEnv",errorMsg:"Too few columns specified in the {array} column argument.",report:!0})}e.consume()}else{if("\\end"===s){w(),1!==d.length||"styling"!==o.type||1!==o.body.length||"ordgroup"!==o.body[0].type||0!==o.body[0].body.length||!(g.length>1)&&m||Array.isArray(null==y?void 0:y[y.length-1])||c&&!0===(null==y?void 0:y[y.length-1])||g.pop(),b.length<g.length+1&&b.push([]);break}if("\\\\"!==s)throw new n("Expected & or \\\\ or \\cr or \\end",e.nextToken);{let t;e.consume()," "!==e.gullet.future().text&&(t=e.parseSizeGroup(!0)),f.push(t?t.value:null),w(),b.push(nn(e)),d=[],g.push(d),x()}}}return e.gullet.endGroup(),e.gullet.endGroup(),{type:"array",mode:e.mode,addJot:s,arraystretch:l,body:g,cols:i,rowGaps:f,hskipBeforeAndAfter:o,hLinesBeforeRow:b,colSeparationType:a,tags:y,leqno:p}}function cn(e){return"d"===e.slice(0,1)?"display":"text"}const hn=function(e,t){let r,o;const s=e.body.length,i=e.hLinesBeforeRow;let l=0;const a=new Array(s),c=[],h=Math.max(t.fontMetrics().arrayRuleWidth,t.minRuleThickness),m=1/t.fontMetrics().ptPerEm;let u=5*m;if(e.colSeparationType&&"small"===e.colSeparationType){u=t.havingStyle(S.SCRIPT).sizeMultiplier/t.sizeMultiplier*.2778}const p="CD"===e.colSeparationType?H({number:3,unit:"ex"},t):12*m,d=3*m,g=e.arraystretch*p,f=.7*g,b=.3*g;let y=0;function x(e){for(let t=0;t<e.length;++t)t>0&&(y+=.25),c.push({pos:y,isDashed:e[t]})}for(x(i[0]),r=0;r<e.body.length;++r){const n=e.body[r];let s=f,c=b;l<n.length&&(l=n.length);const h={cells:new Array(n.length),height:0,depth:0,pos:0};for(o=0;o<n.length;++o){const e=At(n[o],t);c<e.depth&&(c=e.depth),s<e.height&&(s=e.height),h.cells[o]=e}const m=e.rowGaps[r];let u=0;m&&(u=H(m,t),u>0&&(u+=b,c<u&&(c=u),u=0)),e.addJot&&r<e.body.length-1&&(c+=d),h.height=s,h.depth=c,y+=s,h.pos=y,y+=c+u,a[r]=h,x(i[r+1])}const w=y/2+t.fontMetrics().axisHeight,v=e.cols||[],k=[];let z,M;const A=[];if(e.tags&&e.tags.some(e=>e))for(r=0;r<s;++r){const n=a[r],o=n.pos-w,s=e.tags[r];let i;i=!0===s?We(["eqn-num"],[],t):We([],!1===s?[]:wt(s,t,!0),t),i.depth=n.depth,i.height=n.height,A.push({type:"elem",elem:i,shift:o})}for(o=0,M=0;o<l||M<v.length;++o,++M){var T;let i,c=v[M],m=!0;for(;"separator"===(null==(C=c)?void 0:C.type);){var C;if(m||(z=We(["arraycolsep"],[]),z.style.width=N(t.fontMetrics().doubleRuleSep),k.push(z)),"|"!==c.separator&&":"!==c.separator)throw new n("Invalid separator type: "+c.separator);{const e="|"===c.separator?"solid":"dashed",r=We(["vertical-separator"],[],t);r.style.height=N(y),r.style.borderRightWidth=N(h),r.style.borderRightStyle=e,r.style.margin="0 "+N(-h/2);const n=y-w;n&&(r.style.verticalAlign=N(-n)),k.push(r)}M++,c=v[M],m=!1}if(o>=l)continue;var B,q;if(o>0||e.hskipBeforeAndAfter)i=null!=(B=null==(q=c)?void 0:q.pregap)?B:u,0!==i&&(z=We(["arraycolsep"],[]),z.style.width=N(i),k.push(z));const p=[];for(r=0;r<s;++r){const e=a[r],t=e.cells[o];if(!t)continue;const n=e.pos-w;t.depth=e.depth,t.height=e.height,p.push({type:"elem",elem:t,shift:n})}const d=Je({positionType:"individualShift",children:p}),g=We(["col-align-"+((null==(T=c)?void 0:T.align)||"c")],[d]);var I,R;if(k.push(g),o<l-1||e.hskipBeforeAndAfter)i=null!=(I=null==(R=c)?void 0:R.postgap)?I:u,0!==i&&(z=We(["arraycolsep"],[]),z.style.width=N(i),k.push(z))}let O=We(["mtable"],k);if(c.length>0){const e=$e("katex-hline",t,h),r=$e("katex-hdashline",t,h),n=[{type:"elem",elem:O,shift:0}];for(;c.length>0;){const t=c.pop(),o=t.pos-w;t.isDashed?n.push({type:"elem",elem:r,shift:o}):n.push({type:"elem",elem:e,shift:o})}O=Je({positionType:"individualShift",children:n})}if(0===A.length)return We(["mord"],[O],t);{const e=Je({positionType:"individualShift",children:A}),r=We(["katex-tag"],[e],t);return Ze([O,r])}},mn={c:"center ",l:"left ",r:"right "},un=function(e,t){const r=[],n=new qt("mtd",[],["mtr-glue"]),o=new qt("mtd",[],["mml-eqn-num"]);for(let s=0;s<e.body.length;s++){const i=e.body[s],l=[];for(let e=0;e<i.length;e++)l.push(new qt("mtd",[Gt(i[e],t)]));e.tags&&e.tags[s]&&(l.unshift(n),l.push(n),e.leqno?l.unshift(o):l.push(o)),r.push(new qt("mtr",l))}let s=new qt("mtable",r);const i=.5===e.arraystretch?.1:.16+e.arraystretch-1+(e.addJot?.09:0);s.setAttribute("rowspacing",N(i));let l="",a="";if(e.cols&&e.cols.length>0){const t=e.cols;let r="",n=!1,o=0,i=t.length;"separator"===t[0].type&&(l+="top ",o=1),"separator"===t[t.length-1].type&&(l+="bottom ",i-=1);for(let e=o;e<i;e++){const o=t[e];"align"===o.type?(a+=mn[o.align],n&&(r+="none "),n=!0):"separator"===o.type&&n&&(r+="|"===o.separator?"solid ":"dashed ",n=!1)}s.setAttribute("columnalign",a.trim()),/[sd]/.test(r)&&s.setAttribute("columnlines",r.trim())}if("align"===e.colSeparationType){const t=e.cols||[];let r="";for(let e=1;e<t.length;e++)r+=e%2?"0em ":"1em ";s.setAttribute("columnspacing",r.trim())}else"alignat"===e.colSeparationType||"gather"===e.colSeparationType?s.setAttribute("columnspacing","0em"):"small"===e.colSeparationType?s.setAttribute("columnspacing","0.2778em"):"CD"===e.colSeparationType?s.setAttribute("columnspacing","0.5em"):s.setAttribute("columnspacing","1em");let c="";const h=e.hLinesBeforeRow;l+=h[0].length>0?"left ":"",l+=h[h.length-1].length>0?"right ":"";for(let e=1;e<h.length-1;e++)c+=0===h[e].length?"none ":h[e][0]?"dashed ":"solid ";return/[sd]/.test(c)&&s.setAttribute("rowlines",c.trim()),""!==l&&(s=new qt("menclose",[s]),s.setAttribute("notation",l.trim())),e.arraystretch&&e.arraystretch<1&&(s=new qt("mstyle",[s]),s.setAttribute("scriptlevel","1")),s},pn=function(e,t){e.envName.includes("ed")||on(e);const r=[],o="split"===e.envName,s=an(e.parser,{cols:r,addJot:!0,autoTag:o?void 0:ln(e.envName),emptySingleRow:!0,colSeparationType:e.envName.includes("at")?"alignat":"align",maxNumCols:o?2:void 0,leqno:e.parser.settings.leqno},"display");let i=0,l=0;const a={type:"ordgroup",mode:e.mode,body:[]};if(t[0]&&"ordgroup"===t[0].type){const e="Number of columns should be a positive integer",r=ar(t[0],e);if(!/^[0-9]+$/.test(r)||Number(r)<1)throw new n(e,t[0]);i=Number(r),l=2*i}const c=!l;s.body.forEach(function(e){for(let t=1;t<e.length;t+=2){const r=sr(e[t],"styling");sr(r.body[0],"ordgroup").body.unshift(a)}if(c)l<e.length&&(l=e.length);else{const t=e.length/2;if(i<t)throw new n("Too many math in a row: expected "+i+", but got "+t,e[0])}});for(let e=0;e<l;++e){let t="r",n=0;e%2==1?t="l":e>0&&c&&(n=1),r[e]={type:"align",align:t,pregap:n,postgap:0}}return s.colSeparationType=c?"align":"alignat",s};Jr({type:"array",names:["array","darray"],props:{numArgs:1},handler(e,t){const r=(lr(t[0])?[t[0]]:sr(t[0],"ordgroup").body).map(function(e){const t=ir(e).text;if("lcr".includes(t))return{type:"align",align:t};if("|"===t)return{type:"separator",separator:"|"};if(":"===t)return{type:"separator",separator:":"};throw new n("Unknown column alignment: "+t,e)}),o={cols:r,hskipBeforeAndAfter:!0,maxNumCols:r.length};return an(e.parser,o,cn(e.envName))},htmlBuilder:hn,mathmlBuilder:un}),Jr({type:"array",names:["matrix","pmatrix","bmatrix","Bmatrix","vmatrix","Vmatrix","matrix*","pmatrix*","bmatrix*","Bmatrix*","vmatrix*","Vmatrix*"],props:{numArgs:0},handler(e){const t={matrix:null,pmatrix:["(",")"],bmatrix:["[","]"],Bmatrix:["\\{","\\}"],vmatrix:["|","|"],Vmatrix:["\\Vert","\\Vert"]}[e.envName.replace("*","")];let r="c";const o={hskipBeforeAndAfter:!1,cols:[{type:"align",align:r}]};if("*"===e.envName.charAt(e.envName.length-1)){const t=e.parser;if(t.consumeSpaces(),"["===t.fetch().text){if(t.consume(),t.consumeSpaces(),r=t.fetch().text,!"lcr".includes(r))throw new n("Expected l or c or r",t.nextToken);t.consume(),t.consumeSpaces(),t.expect("]"),t.consume(),o.cols=[{type:"align",align:r}]}}const s=an(e.parser,o,cn(e.envName)),i=Math.max(0,...s.body.map(e=>e.length));return s.cols=new Array(i).fill({type:"align",align:r}),t?{type:"leftright",mode:e.mode,body:[s],left:t[0],right:t[1],rightColor:void 0}:s},htmlBuilder:hn,mathmlBuilder:un}),Jr({type:"array",names:["smallmatrix"],props:{numArgs:0},handler(e){const t=an(e.parser,{arraystretch:.5},"script");return t.colSeparationType="small",t},htmlBuilder:hn,mathmlBuilder:un}),Jr({type:"array",names:["subarray"],props:{numArgs:1},handler(e,t){const r=(lr(t[0])?[t[0]]:sr(t[0],"ordgroup").body).map(function(e){const t=ir(e).text;if("lc".includes(t))return{type:"align",align:t};throw new n("Unknown column alignment: "+t,e)});if(r.length>1)throw new n("{subarray} can contain only one column");const o={cols:r,hskipBeforeAndAfter:!1,arraystretch:.5},s=an(e.parser,o,"script");if(s.body.length>0&&s.body[0].length>1)throw new n("{subarray} can contain only one column");return s},htmlBuilder:hn,mathmlBuilder:un}),Jr({type:"array",names:["cases","dcases","rcases","drcases"],props:{numArgs:0},handler(e){const t=an(e.parser,{arraystretch:1.2,cols:[{type:"align",align:"l",pregap:0,postgap:1},{type:"align",align:"l",pregap:0,postgap:0}]},cn(e.envName));return{type:"leftright",mode:e.mode,body:[t],left:e.envName.includes("r")?".":"\\{",right:e.envName.includes("r")?"\\}":".",rightColor:void 0}},htmlBuilder:hn,mathmlBuilder:un}),Jr({type:"array",names:["align","align*","aligned","split"],props:{numArgs:0},handler:pn,htmlBuilder:hn,mathmlBuilder:un}),Jr({type:"array",names:["gathered","gather","gather*"],props:{numArgs:0},handler(e){sn.has(e.envName)&&on(e);const t={cols:[{type:"align",align:"c"}],addJot:!0,colSeparationType:"gather",autoTag:ln(e.envName),emptySingleRow:!0,leqno:e.parser.settings.leqno};return an(e.parser,t,"display")},htmlBuilder:hn,mathmlBuilder:un}),Jr({type:"array",names:["alignat","alignat*","alignedat"],props:{numArgs:1},handler:pn,htmlBuilder:hn,mathmlBuilder:un}),Jr({type:"array",names:["equation","equation*"],props:{numArgs:0},handler(e){on(e);const t={autoTag:ln(e.envName),emptySingleRow:!0,singleRow:!0,maxNumCols:1,leqno:e.parser.settings.leqno};return an(e.parser,t,"display")},htmlBuilder:hn,mathmlBuilder:un}),Jr({type:"array",names:["CD"],props:{numArgs:0},handler(e){return on(e),function(e){const t=[];for(e.gullet.beginGroup(),e.gullet.macros.set("\\cr","\\\\\\relax"),e.gullet.beginGroup();;){t.push(e.parseExpression(!1,"\\\\")),e.gullet.endGroup(),e.gullet.beginGroup();const r=e.fetch().text;if("&"!==r&&"\\\\"!==r){if("\\end"===r){0===t[t.length-1].length&&t.pop();break}throw new n("Expected \\\\ or \\cr or \\end",e.nextToken)}e.consume()}let r=[];const o=[r];for(let s=0;s<t.length;s++){const i=t[s];let l=gr();for(let t=0;t<i.length;t++)if(fr(i[t])){r.push(l),t+=1;const o=ir(i[t]).text,s=new Array(2);if(s[0]={type:"ordgroup",mode:"math",body:[]},s[1]={type:"ordgroup",mode:"math",body:[]},"=|.".includes(o));else{if(!"<>AV".includes(o))throw new n('Expected one of "<>AV=|." after @',i[t]);for(let e=0;e<2;e++){let r=!0;for(let l=t+1;l<i.length;l++){if(br(i[l],o)){r=!1,t=l;break}if(fr(i[l]))throw new n("Missing a "+o+" character to complete a CD arrow.",i[l]);s[e].body.push(i[l])}if(r)throw new n("Missing a "+o+" character to complete a CD arrow.",i[t])}}const a={type:"styling",body:[yr(o,s,e)],mode:"math",style:"display",resetFont:!0};r.push(a),l=gr()}else l.body.push(i[t]);s%2==0?r.push(l):r.shift(),r=[],o.push(r)}return e.gullet.endGroup(),e.gullet.endGroup(),{type:"array",mode:"math",body:o,arraystretch:1,addJot:!0,rowGaps:[null],cols:new Array(o[0].length).fill({type:"align",align:"c",pregap:.25,postgap:.25}),colSeparationType:"CD",hLinesBeforeRow:new Array(o.length+1).fill([])}}(e.parser)},htmlBuilder:hn,mathmlBuilder:un}),en("\\nonumber","\\gdef\\@eqnsw{0}"),en("\\notag","\\nonumber"),ut({type:"text",names:["\\hline","\\hdashline"],numArgs:0,allowedInText:!0,allowedInMath:!0,handler(e,t){throw new n(e.funcName+" valid only within array environment")}});var dn=Kr;ut({type:"environment",names:["\\begin","\\end"],numArgs:1,argTypes:["text"],handler(e,t){let r=e.parser,o=e.funcName;const s=t[0];if("ordgroup"!==s.type)throw new n("Invalid environment name",s);const i=ar(s,"Environment name should contain only text characters and spaces",!0);if("\\begin"===o){if(!Object.prototype.hasOwnProperty.call(dn,i))throw new n("No such environment: "+i,s);const e=dn[i],t=r.parseArguments("\\begin{"+i+"}",e),o=t.args,l=t.optArgs,a={mode:r.mode,envName:i,parser:r},c=e.handler(a,o,l);r.expect("\\end",!1);const h=r.nextToken,m=sr(r.parseFunction(),"environment");if(m.name!==i)throw new n("Mismatch: \\begin{"+i+"} matched by \\end{"+m.name+"}",h);return c}return{type:"environment",mode:r.mode,name:i,nameGroup:s}}});const gn={"\\Bbb":"\\mathbb","\\bold":"\\mathbf","\\frak":"\\mathfrak"};ut({type:"font",names:["\\mathrm","\\mathit","\\mathbf","\\mathnormal","\\mathsfit","\\mathbb","\\mathcal","\\mathfrak","\\mathscr","\\mathsf","\\mathtt","\\Bbb","\\bold","\\frak"],numArgs:1,allowedInArgument:!0,handler:(e,t)=>{let r=e.parser,n=e.funcName;const o=dt(t[0]),s=n in gn?gn[n]:n;return{type:"font",mode:r.mode,font:s.slice(1),body:o}},htmlBuilder:(e,t)=>{const r=e.font,n=t.withFont(r);return At(e.body,n)},mathmlBuilder:(e,t)=>{const r=e.font,n=t.withFont(r);return Gt(e.body,n)}}),ut({type:"mclass",names:["\\boldsymbol","\\bm"],numArgs:1,handler:(e,t)=>{let r=e.parser;const n=t[0];return{type:"mclass",mode:r.mode,mclass:pr(n),body:[{type:"font",mode:r.mode,font:"boldsymbol",body:n}],isCharacterBox:m(n)}}}),ut({type:"font",names:["\\rm","\\sf","\\tt","\\bf","\\it","\\cal"],numArgs:0,allowedInText:!0,handler:(e,t)=>{let r=e.parser,n=e.funcName,o=e.breakOnTokenText;const s=r.mode,i=r.parseExpression(!0,o);return{type:"font",mode:s,font:"math"+n.slice(1),body:{type:"ordgroup",mode:r.mode,body:i}}}});const fn=(e,t)=>{if(!t)return e;return{type:"styling",mode:e.mode,style:t,body:[e]}};ut({type:"genfrac",names:["\\cfrac","\\dfrac","\\frac","\\tfrac","\\dbinom","\\binom","\\tbinom","\\\\atopfrac","\\\\bracefrac","\\\\brackfrac"],numArgs:2,allowedInArgument:!0,handler:(e,t)=>{let r=e.parser,n=e.funcName;const o=t[0],s=t[1];let i,l=null,a=null;switch(n){case"\\cfrac":case"\\dfrac":case"\\frac":case"\\tfrac":i=!0;break;case"\\\\atopfrac":i=!1;break;case"\\dbinom":case"\\binom":case"\\tbinom":i=!1,l="(",a=")";break;case"\\\\bracefrac":i=!1,l="\\{",a="\\}";break;case"\\\\brackfrac":i=!1,l="[",a="]";break;default:throw new Error("Unrecognized genfrac command")}const c="\\cfrac"===n;let h=null;return c||n.startsWith("\\d")?h="display":n.startsWith("\\t")&&(h="text"),fn({type:"genfrac",mode:r.mode,numer:o,denom:s,continued:c,hasBarLine:i,leftDelim:l,rightDelim:a,barSize:null},h)},htmlBuilder:(e,t)=>{const r=t.style,n=r.fracNum(),o=r.fracDen();let s;s=t.havingStyle(n);const i=At(e.numer,s,t);if(e.continued){const e=8.5/t.fontMetrics().ptPerEm,r=3.5/t.fontMetrics().ptPerEm;i.height=i.height<e?e:i.height,i.depth=i.depth<r?r:i.depth}s=t.havingStyle(o);const l=At(e.denom,s,t);let a,c,h,m,u,p,d,g,f,b;if(e.hasBarLine?(e.barSize?(c=H(e.barSize,t),a=$e("frac-line",t,c)):a=$e("frac-line",t),c=a.height,h=a.height):(a=null,c=0,h=t.fontMetrics().defaultRuleThickness),r.size===S.DISPLAY.size?(m=t.fontMetrics().num1,u=c>0?3*h:7*h,p=t.fontMetrics().denom1):(c>0?(m=t.fontMetrics().num2,u=h):(m=t.fontMetrics().num3,u=3*h),p=t.fontMetrics().denom2),a){const e=t.fontMetrics().axisHeight;m-i.depth-(e+.5*c)<u&&(m+=u-(m-i.depth-(e+.5*c))),e-.5*c-(l.height-p)<u&&(p+=u-(e-.5*c-(l.height-p)));d=Je({positionType:"individualShift",children:[{type:"elem",elem:l,shift:p},{type:"elem",elem:a,shift:-(e-.5*c)},{type:"elem",elem:i,shift:-m}]})}else{const e=m-i.depth-(l.height-p);e<u&&(m+=.5*(u-e),p+=.5*(u-e)),d=Je({positionType:"individualShift",children:[{type:"elem",elem:l,shift:p},{type:"elem",elem:i,shift:-m}]})}return s=t.havingStyle(r),d.height*=s.sizeMultiplier/t.sizeMultiplier,d.depth*=s.sizeMultiplier/t.sizeMultiplier,g=r.size===S.DISPLAY.size?t.fontMetrics().delim1:r.size===S.SCRIPTSCRIPT.size?t.havingStyle(S.SCRIPT).fontMetrics().delim2:t.fontMetrics().delim2,f=null==e.leftDelim?Mt(t,["mopen"]):Ur(e.leftDelim,g,!0,t.havingStyle(r),e.mode,["mopen"]),b=e.continued?We([]):null==e.rightDelim?Mt(t,["mclose"]):Ur(e.rightDelim,g,!0,t.havingStyle(r),e.mode,["mclose"]),We(["mord"].concat(s.sizingClasses(t)),[f,We(["mfrac"],[d]),b],t)},mathmlBuilder:(e,t)=>{const r=new qt("mfrac",[Gt(e.numer,t),Gt(e.denom,t)]);if(e.hasBarLine){if(e.barSize){const n=H(e.barSize,t);r.setAttribute("linethickness",N(n))}}else r.setAttribute("linethickness","0px");if(null!=e.leftDelim||null!=e.rightDelim){const t=[];if(null!=e.leftDelim){const r=new qt("mo",[new It(e.leftDelim.replace("\\",""))]);r.setAttribute("fence","true"),t.push(r)}if(t.push(r),null!=e.rightDelim){const r=new qt("mo",[new It(e.rightDelim.replace("\\",""))]);r.setAttribute("fence","true"),t.push(r)}return Nt(t)}return r}}),ut({type:"infix",names:["\\over","\\choose","\\atop","\\brace","\\brack"],numArgs:0,infix:!0,handler(e){let t,r=e.parser,n=e.funcName,o=e.token;switch(n){case"\\over":t="\\frac";break;case"\\choose":t="\\binom";break;case"\\atop":t="\\\\atopfrac";break;case"\\brace":t="\\\\bracefrac";break;case"\\brack":t="\\\\brackfrac";break;default:throw new Error("Unrecognized infix genfrac command")}return{type:"infix",mode:r.mode,replaceWith:t,token:o}}});const bn=["display","text","script","scriptscript"],yn=function(e){let t=null;return e.length>0&&(t=e,t="."===t?null:t),t};ut({type:"genfrac",names:["\\genfrac"],numArgs:6,allowedInArgument:!0,argTypes:["math","math","size","text","math","math"],handler(e,t){let r=e.parser;const n=t[4],o=t[5],s=dt(t[0]),i="atom"===s.type&&"open"===s.family?yn(s.text):null,l=dt(t[1]),a="atom"===l.type&&"close"===l.family?yn(l.text):null,c=sr(t[2],"size");let h,m=null;c.isBlank?h=!0:(m=c.value,h=m.number>0);let u=null,p=t[3];if("ordgroup"===p.type){if(p.body.length>0){const e=sr(p.body[0],"textord");u=bn[Number(e.text)]}}else p=sr(p,"textord"),u=bn[Number(p.text)];return fn({type:"genfrac",mode:r.mode,numer:n,denom:o,continued:!1,hasBarLine:h,barSize:m,leftDelim:i,rightDelim:a},u)}}),ut({type:"infix",names:["\\above"],numArgs:1,argTypes:["size"],infix:!0,handler(e,t){let r=e.parser,n=(e.funcName,e.token);return{type:"infix",mode:r.mode,replaceWith:"\\\\abovefrac",size:sr(t[0],"size").value,token:n}}}),ut({type:"genfrac",names:["\\\\abovefrac"],numArgs:3,argTypes:["math","size","math"],handler:(e,t)=>{let r=e.parser;e.funcName;const n=t[0],o=sr(t[1],"infix").size;if(!o)throw new Error("\\\\abovefrac expected size, but got "+String(o));const s=t[2],i=o.number>0;return{type:"genfrac",mode:r.mode,numer:n,denom:s,continued:!1,hasBarLine:i,barSize:o,leftDelim:null,rightDelim:null}}});const xn=(e,t)=>{const r=t.style;let n,o;"supsub"===e.type?(n=e.sup?At(e.sup,t.havingStyle(r.sup()),t):At(e.sub,t.havingStyle(r.sub()),t),o=sr(e.base,"horizBrace")):o=sr(e,"horizBrace");const s=At(o.base,t.havingBaseStyle(S.DISPLAY)),i=rr(o,t);let l;if(l=o.isOver?Je({positionType:"firstBaseline",children:[{type:"elem",elem:s},{type:"kern",size:.1},{type:"elem",elem:i,wrapperClasses:["svg-align"]}]}):Je({positionType:"bottom",positionData:s.depth+.1+i.height,children:[{type:"elem",elem:i,wrapperClasses:["svg-align"]},{type:"kern",size:.1},{type:"elem",elem:s}]}),n){const e=We(["minner",o.isOver?"mover":"munder"],[l],t);l=o.isOver?Je({positionType:"firstBaseline",children:[{type:"elem",elem:e},{type:"kern",size:.2},{type:"elem",elem:n}]}):Je({positionType:"bottom",positionData:e.depth+.2+n.height+n.depth,children:[{type:"elem",elem:n},{type:"kern",size:.2},{type:"elem",elem:e}]})}return We(["minner",o.isOver?"mover":"munder"],[l],t)};ut({type:"horizBrace",names:["\\overbrace","\\underbrace","\\overbracket","\\underbracket"],numArgs:1,handler(e,t){let r=e.parser,n=e.funcName;return{type:"horizBrace",mode:r.mode,label:n,isOver:n.includes("\\over"),base:t[0]}},htmlBuilder:xn,mathmlBuilder:(e,t)=>{const r=Qt(e.label);return new qt(e.isOver?"mover":"munder",[Gt(e.base,t),r])}}),ut({type:"href",names:["\\href"],numArgs:2,argTypes:["url","original"],allowedInText:!0,handler:(e,t)=>{let r=e.parser;const n=t[1],o=sr(t[0],"url").url;return r.settings.isTrusted({command:"\\href",url:o})?{type:"href",mode:r.mode,href:o,body:gt(n)}:r.formatUnsupportedCmd("\\href")},htmlBuilder:(e,t)=>{const r=wt(e.body,t,!1);return function(e,t,r,n){const o=new U(e,t,r,n);return Xe(o),o}(e.href,[],r,t)},mathmlBuilder:(e,t)=>{let r=Vt(e.body,t);return r instanceof qt||(r=new qt("mrow",[r])),r.setAttribute("href",e.href),r}}),ut({type:"href",names:["\\url"],numArgs:1,argTypes:["url"],allowedInText:!0,handler:(e,t)=>{let r=e.parser;const n=sr(t[0],"url").url;if(!r.settings.isTrusted({command:"\\url",url:n}))return r.formatUnsupportedCmd("\\url");const o=[];for(let e=0;e<n.length;e++){let t=n[e];"~"===t&&(t="\\textasciitilde"),o.push({type:"textord",mode:"text",text:t})}const s={type:"text",mode:r.mode,font:"\\texttt",body:o};return{type:"href",mode:r.mode,href:n,body:gt(s)}}}),ut({type:"hbox",names:["\\hbox"],numArgs:1,argTypes:["text"],allowedInText:!0,primitive:!0,handler(e,t){return{type:"hbox",mode:e.parser.mode,body:gt(t[0])}},htmlBuilder(e,t){const r=wt(e.body,t.withFont(""),!1);return Ze(r)},mathmlBuilder(e,t){return new qt("mrow",Pt(e.body,t.withFont("")))}}),ut({type:"html",names:["\\htmlClass","\\htmlId","\\htmlStyle","\\htmlData"],numArgs:2,argTypes:["raw","original"],allowedInText:!0,handler:(e,t)=>{let r=e.parser,o=e.funcName;e.token;const s=sr(t[0],"raw").string,i=t[1];let l;r.settings.strict&&Fe({strict:r.settings.strict,errorCode:"htmlExtension",errorMsg:"HTML extension is disabled on strict mode",report:!0});const a={};switch(o){case"\\htmlClass":a.class=s,l={command:"\\htmlClass",class:s};break;case"\\htmlId":a.id=s,l={command:"\\htmlId",id:s};break;case"\\htmlStyle":a.style=s,l={command:"\\htmlStyle",style:s};break;case"\\htmlData":{const e="{,}",t=[];let r="";for(let n=0;n<s.length;n++)s.startsWith(e,n)?(r+=",",n+=e.length-1):","===s[n]?(t.push(r),r=""):r+=s[n];t.push(r);for(let e=0;e<t.length;e++){const r=t[e],o=r.indexOf("=");if(o<0)throw new n("\\htmlData key/value '"+r+"' missing equals sign");const s=r.slice(0,o),i=r.slice(o+1);a["data-"+s.trim()]=i}l={command:"\\htmlData",attributes:a};break}default:throw new Error("Unrecognized html command")}return r.settings.isTrusted(l)?{type:"html",mode:r.mode,attributes:a,body:gt(i)}:r.formatUnsupportedCmd(o)},htmlBuilder:(e,t)=>{const r=wt(e.body,t,!1),n=["enclosing"];e.attributes.class&&n.push(...e.attributes.class.trim().split(/\s+/));const o=We(n,r,t);for(const t of Object.entries(e.attributes)){const e=t[0],r=t[1];"class"!==e&&o.setAttribute(e,r)}return o},mathmlBuilder:(e,t)=>Vt(e.body,t)}),ut({type:"htmlmathml",names:["\\html@mathml"],numArgs:2,allowedInArgument:!0,allowedInText:!0,handler:(e,t)=>({type:"htmlmathml",mode:e.parser.mode,html:gt(t[0]),mathml:gt(t[1])}),htmlBuilder:(e,t)=>{const r=wt(e.html,t,!1);return Ze(r)},mathmlBuilder:(e,t)=>Vt(e.mathml,t)});const wn=function(e){if(/^[-+]? *(\d+(\.\d*)?|\.\d+)$/.test(e))return{number:+e,unit:"bp"};{const t=/([-+]?) *(\d+(?:\.\d*)?|\.\d+) *([a-z]{2})/.exec(e);if(!t)throw new n("Invalid size: '"+e+"' in \\includegraphics");const r={number:+(t[1]+t[2]),unit:t[3]};if(!E(r))throw new n("Invalid unit: '"+r.unit+"' in \\includegraphics.");return r}};ut({type:"includegraphics",names:["\\includegraphics"],numArgs:1,numOptionalArgs:1,argTypes:["raw","url"],allowedInText:!1,handler:(e,t,r)=>{let o=e.parser,s={number:0,unit:"em"},i={number:.9,unit:"em"},l={number:0,unit:"em"},a="";if(r[0]){const e=sr(r[0],"raw").string.split(",");for(let t=0;t<e.length;t++){const r=e[t].split("=");if(2===r.length){const e=r[1].trim();switch(r[0].trim()){case"alt":a=e;break;case"width":s=wn(e);break;case"height":i=wn(e);break;case"totalheight":l=wn(e);break;default:throw new n("Invalid key: '"+r[0]+"' in \\includegraphics.")}}}}const c=sr(t[0],"url").url;return""===a&&(a=c,a=a.replace(/^.*[\\/]/,""),a=a.substring(0,a.lastIndexOf("."))),o.settings.isTrusted({command:"\\includegraphics",url:c})?{type:"includegraphics",mode:o.mode,alt:a,width:s,height:i,totalheight:l,src:c}:o.formatUnsupportedCmd("\\includegraphics")},htmlBuilder:(e,t)=>{const r=H(e.height,t);let n=0;e.totalheight.number>0&&(n=H(e.totalheight,t)-r);let o=0;e.width.number>0&&(o=H(e.width,t));const s={height:N(r+n)};o>0&&(s.width=N(o)),n>0&&(s.verticalAlign=N(-n));const i=new Y(e.src,e.alt,s);return i.height=r,i.depth=n,i},mathmlBuilder:(e,t)=>{const r=new qt("mglyph",[]);r.setAttribute("alt",e.alt);const n=H(e.height,t);let o=0;if(e.totalheight.number>0&&(o=H(e.totalheight,t)-n,r.setAttribute("valign",N(-o))),r.setAttribute("height",N(n+o)),e.width.number>0){const n=H(e.width,t);r.setAttribute("width",N(n))}return r.setAttribute("src",e.src),r}}),ut({type:"kern",names:["\\kern","\\mkern","\\hskip","\\mskip"],numArgs:1,argTypes:["size"],primitive:!0,allowedInText:!0,handler(e,t){let r=e.parser,n=e.funcName;const o=sr(t[0],"size");if(r.settings.strict){const e="m"===n[1],t="mu"===o.value.unit;e?(t||Fe({strict:r.settings.strict,errorCode:"mathVsTextUnits",errorMsg:"LaTeX's "+n+" supports only mu units, not "+o.value.unit+" units",report:!0}),"math"!==r.mode&&Fe({strict:r.settings.strict,errorCode:"mathVsTextUnits",errorMsg:"LaTeX's "+n+" works only in math mode",report:!0})):t&&Fe({strict:r.settings.strict,errorCode:"mathVsTextUnits",errorMsg:"LaTeX's "+n+" doesn't support mu units",report:!0})}return{type:"kern",mode:r.mode,dimension:o.value}},htmlBuilder(e,t){return Qe(e.dimension,t)},mathmlBuilder(e,t){const r=H(e.dimension,t);return new Rt(r)}}),ut({type:"lap",names:["\\mathllap","\\mathrlap","\\mathclap"],numArgs:1,allowedInText:!0,handler:(e,t)=>{let r=e.parser,n=e.funcName;const o=t[0];return{type:"lap",mode:r.mode,alignment:n.slice(5),body:o}},htmlBuilder:(e,t)=>{let r;"clap"===e.alignment?(r=We([],[At(e.body,t)]),r=We(["katex-inner"],[r],t)):r=We(["katex-inner"],[At(e.body,t)]);const n=We(["katex-fix"],[]);let o=We([e.alignment],[r,n],t);const s=We(["katex-strut"]);return s.style.height=N(o.height+o.depth),o.depth&&(s.style.verticalAlign=N(-o.depth)),o.children.unshift(s),o=We(["katex-thinbox"],[o],t),We(["mord","katex-vbox"],[o],t)},mathmlBuilder:(e,t)=>{const r=new qt("mpadded",[Gt(e.body,t)]);if("rlap"!==e.alignment){const t="llap"===e.alignment?"-1":"-0.5";r.setAttribute("lspace",t+"width")}return r.setAttribute("width","0px"),r}}),ut({type:"styling",names:["\\(","$"],numArgs:0,allowedInText:!0,allowedInMath:!1,handler(e,t){let r=e.funcName,n=e.parser;const o=n.mode;n.switchMode("math");const s="\\("===r?"\\)":"$",i=n.parseExpression(!1,s);return n.expect(s),n.switchMode(o),{type:"styling",mode:n.mode,style:"text",resetFont:!0,body:i}}}),ut({type:"text",names:["\\)","\\]"],numArgs:0,allowedInText:!0,allowedInMath:!1,handler(e,t){throw new n("Mismatched "+e.funcName)}});const vn=(e,t)=>{switch(t.style.size){case S.DISPLAY.size:return e.display;case S.TEXT.size:return e.text;case S.SCRIPT.size:return e.script;case S.SCRIPTSCRIPT.size:return e.scriptscript;default:return e.text}};ut({type:"mathchoice",names:["\\mathchoice"],numArgs:4,primitive:!0,handler:(e,t)=>({type:"mathchoice",mode:e.parser.mode,display:gt(t[0]),text:gt(t[1]),script:gt(t[2]),scriptscript:gt(t[3])}),htmlBuilder:(e,t)=>{const r=vn(e,t),n=wt(r,t,!1);return Ze(n)},mathmlBuilder:(e,t)=>{const r=vn(e,t);return Vt(r,t)}});const kn=(e,t,r,n,o,s,i)=>{e=We([],[e]);const l=r&&m(r);let a,c,h;if(t){const e=At(t,n.havingStyle(o.sup()),n);c={elem:e,kern:Math.max(n.fontMetrics().bigOpSpacing1,n.fontMetrics().bigOpSpacing3-e.depth)}}if(r){const e=At(r,n.havingStyle(o.sub()),n);a={elem:e,kern:Math.max(n.fontMetrics().bigOpSpacing2,n.fontMetrics().bigOpSpacing4-e.height)}}if(c&&a){const t=n.fontMetrics().bigOpSpacing5+a.elem.height+a.elem.depth+a.kern+e.depth+i;h=Je({positionType:"bottom",positionData:t,children:[{type:"kern",size:n.fontMetrics().bigOpSpacing5},{type:"elem",elem:a.elem,marginLeft:N(-s)},{type:"kern",size:a.kern},{type:"elem",elem:e},{type:"kern",size:c.kern},{type:"elem",elem:c.elem,marginLeft:N(s)},{type:"kern",size:n.fontMetrics().bigOpSpacing5}]})}else if(a){const t=e.height-i;h=Je({positionType:"top",positionData:t,children:[{type:"kern",size:n.fontMetrics().bigOpSpacing5},{type:"elem",elem:a.elem,marginLeft:N(-s)},{type:"kern",size:a.kern},{type:"elem",elem:e}]})}else{if(!c)return e;{const t=e.depth+i;h=Je({positionType:"bottom",positionData:t,children:[{type:"elem",elem:e},{type:"kern",size:c.kern},{type:"elem",elem:c.elem,marginLeft:N(s)},{type:"kern",size:n.fontMetrics().bigOpSpacing5}]})}}const u=[h];if(a&&0!==s&&!l){const e=We(["mspace"],[],n);e.style.marginRight=N(s),u.unshift(e)}return We(["mop","op-limits"],u,n)},zn=new Set(["\\smallint"]),Sn=(e,t)=>{let r,n,o,s=!1;"supsub"===e.type?(r=e.sup,n=e.sub,o=sr(e.base,"op"),s=!0):o=sr(e,"op");const i=t.style;let l,a,c=!1;if(i.size===S.DISPLAY.size&&o.symbol&&!zn.has(o.name)&&(c=!0),o.symbol){const e=c?"Size2-Regular":"Size1-Regular";let r="";if("\\oiint"!==o.name&&"\\oiiint"!==o.name||(r=o.name.slice(1),o.name="oiint"===r?"\\iint":"\\iiint"),l=Ve(o.name,e,"math",t,["mop","op-symbol",c?"large-op":"small-op"]),a=l.italic,r.length>0){const e=nt(r+"Size"+(c?"2":"1"),t);l=Je({positionType:"individualShift",children:[{type:"elem",elem:l,shift:0},{type:"elem",elem:e,shift:c?.08:0}]}),o.name="\\"+r,l.classes.unshift("mop"),l.italic=a}}else if(o.body){const e=wt(o.body,t,!0);1===e.length&&e[0]instanceof W?(l=e[0],l.classes[0]="mop"):l=We(["mop"],e,t)}else{const e=[];for(let r=1;r<o.name.length;r++)e.push(Ge(o.name[r],o.mode,t));l=We(["mop"],e,t)}let h=0,m=0;var u;(l instanceof W||"\\oiint"===o.name||"\\oiiint"===o.name)&&!o.suppressBaseShift&&(h=(l.height-l.depth)/2-t.fontMetrics().axisHeight,m=null!=(u=l.italic)?u:0);return s?kn(l,r,n,t,i,m,h):(h&&(l.style.position="relative",l.style.top=N(h)),l)},Mn={"\u220f":"\\prod","\u2210":"\\coprod","\u2211":"\\sum","\u22c0":"\\bigwedge","\u22c1":"\\bigvee","\u22c2":"\\bigcap","\u22c3":"\\bigcup","\u2a00":"\\bigodot","\u2a01":"\\bigoplus","\u2a02":"\\bigotimes","\u2a04":"\\biguplus","\u2a06":"\\bigsqcup"};ut({type:"op",names:["\\coprod","\\bigvee","\\bigwedge","\\biguplus","\\bigcap","\\bigcup","\\intop","\\prod","\\sum","\\bigotimes","\\bigoplus","\\bigodot","\\bigsqcup","\\smallint","\u220f","\u2210","\u2211","\u22c0","\u22c1","\u22c2","\u22c3","\u2a00","\u2a01","\u2a02","\u2a04","\u2a06"],numArgs:0,handler:(e,t)=>{let r=e.parser,n=e.funcName;return 1===n.length&&(n=Mn[n]),{type:"op",mode:r.mode,limits:!0,parentIsSupSub:!1,symbol:!0,name:n}},htmlBuilder:Sn,mathmlBuilder:(e,t)=>{let r;if(e.symbol)r=new qt("mo",[Ht(e.name,e.mode)]),zn.has(e.name)&&r.setAttribute("largeop","false");else if(e.body)r=new qt("mo",Pt(e.body,t));else{r=new qt("mi",[new It(e.name.slice(1))]);const t=new qt("mo",[Ht("\u2061","text")]);r=e.parentIsSupSub?new qt("mrow",[r,t]):Bt([r,t])}return r}}),ut({type:"op",names:["\\mathop"],numArgs:1,primitive:!0,handler:(e,t)=>{let r=e.parser;const n=t[0];return{type:"op",mode:r.mode,limits:!1,parentIsSupSub:!1,symbol:!1,body:gt(n)}}});const An={"\u222b":"\\int","\u222c":"\\iint","\u222d":"\\iiint","\u222e":"\\oint","\u222f":"\\oiint","\u2230":"\\oiiint"};ut({type:"op",names:["\\arcsin","\\arccos","\\arctan","\\arctg","\\arcctg","\\arg","\\ch","\\cos","\\cosec","\\cosh","\\cot","\\cotg","\\coth","\\csc","\\ctg","\\cth","\\deg","\\dim","\\exp","\\hom","\\ker","\\lg","\\ln","\\log","\\sec","\\sin","\\sinh","\\sh","\\tan","\\tanh","\\tg","\\th"],numArgs:0,handler(e){let t=e.parser,r=e.funcName;return{type:"op",mode:t.mode,limits:!1,parentIsSupSub:!1,symbol:!1,name:r}}}),ut({type:"op",names:["\\det","\\gcd","\\inf","\\lim","\\max","\\min","\\Pr","\\sup"],numArgs:0,handler(e){let t=e.parser,r=e.funcName;return{type:"op",mode:t.mode,limits:!0,parentIsSupSub:!1,symbol:!1,name:r}}}),ut({type:"op",names:["\\int","\\iint","\\iiint","\\oint","\\oiint","\\oiiint","\u222b","\u222c","\u222d","\u222e","\u222f","\u2230"],numArgs:0,allowedInArgument:!0,handler(e){let t=e.parser,r=e.funcName;return 1===r.length&&(r=An[r]),{type:"op",mode:t.mode,limits:!1,parentIsSupSub:!1,symbol:!0,name:r}}});const Tn=(e,t)=>{let r,n,o,s,i=!1;if("supsub"===e.type?(r=e.sup,n=e.sub,o=sr(e.base,"operatorname"),i=!0):o=sr(e,"operatorname"),o.body.length>0){const e=o.body.map(e=>{const t="text"in e?e.text:void 0;return"string"==typeof t?{type:"textord",mode:e.mode,text:t}:e}),r=wt(e,t.withFont("mathrm"),!0);for(let e=0;e<r.length;e++){const t=r[e];t instanceof W&&(t.text=t.text.replace(/\u2212/,"-").replace(/\u2217/,"*"))}s=We(["mop"],r,t)}else s=We(["mop"],[],t);return i?kn(s,r,n,t,t.style,0,0):s};ut({type:"operatorname",names:["\\operatorname@","\\operatornamewithlimits"],numArgs:1,handler:(e,t)=>{let r=e.parser,n=e.funcName;const o=t[0];return{type:"operatorname",mode:r.mode,body:gt(o),alwaysHandleSupSub:"\\operatornamewithlimits"===n,limits:!1,parentIsSupSub:!1}},htmlBuilder:Tn,mathmlBuilder:(e,t)=>{let r=Pt(e.body,t.withFont("mathrm")),n=!0;for(let e=0;e<r.length;e++){const t=r[e];if(t instanceof Rt);else if(t instanceof qt)switch(t.type){case"mi":case"mn":case"mspace":case"mtext":break;case"mo":{const e=t.children[0];1===t.children.length&&e instanceof It?e.text=e.text.replace(/\u2212/,"-").replace(/\u2217/,"*"):n=!1;break}default:n=!1}else n=!1}if(n){const e=r.map(e=>e.toText()).join("");r=[new It(e)]}const o=new qt("mi",r);o.setAttribute("mathvariant","normal");const s=new qt("mo",[Ht("\u2061","text")]);return e.parentIsSupSub?new qt("mrow",[o,s]):Bt([o,s])}}),en("\\operatorname","\\@ifstar\\operatornamewithlimits\\operatorname@"),pt({type:"ordgroup",htmlBuilder(e,t){return e.semisimple?Ze(wt(e.body,t,!1)):We(["mord"],wt(e.body,t,!0),t)},mathmlBuilder(e,t){return Vt(e.body,t,!0)}}),ut({type:"overline",names:["\\overline"],numArgs:1,handler(e,t){let r=e.parser;const n=t[0];return{type:"overline",mode:r.mode,body:n}},htmlBuilder(e,t){const r=At(e.body,t.havingCrampedStyle()),n=$e("overline-line",t),o=t.fontMetrics().defaultRuleThickness,s=Je({positionType:"firstBaseline",children:[{type:"elem",elem:r},{type:"kern",size:3*o},{type:"elem",elem:n},{type:"kern",size:o}]});return We(["mord","katex-overline"],[s],t)},mathmlBuilder(e,t){const r=new qt("mo",[new It("\u203e")]);r.setAttribute("stretchy","true");const n=new qt("mover",[Gt(e.body,t),r]);return n.setAttribute("accent","true"),n}}),ut({type:"phantom",names:["\\phantom"],numArgs:1,allowedInText:!0,handler:(e,t)=>{let r=e.parser;const n=t[0];return{type:"phantom",mode:r.mode,body:gt(n)}},htmlBuilder:(e,t)=>{const r=wt(e.body,t.withPhantom(),!1);return Ze(r)},mathmlBuilder:(e,t)=>{const r=Pt(e.body,t);return new qt("mphantom",r)}}),en("\\hphantom","\\smash{\\phantom{#1}}"),ut({type:"vphantom",names:["\\vphantom"],numArgs:1,allowedInText:!0,handler:(e,t)=>{let r=e.parser;const n=t[0];return{type:"vphantom",mode:r.mode,body:n}},htmlBuilder:(e,t)=>{const r=We(["katex-inner"],[At(e.body,t.withPhantom())]),n=We(["katex-fix"],[]);return We(["mord","rlap"],[r,n],t)},mathmlBuilder:(e,t)=>{const r=Pt(gt(e.body),t),n=new qt("mphantom",r),o=new qt("mpadded",[n]);return o.setAttribute("width","0px"),o}}),ut({type:"raisebox",names:["\\raisebox"],numArgs:2,argTypes:["size","hbox"],allowedInText:!0,handler(e,t){let r=e.parser;const n=sr(t[0],"size").value,o=t[1];return{type:"raisebox",mode:r.mode,dy:n,body:o}},htmlBuilder(e,t){const r=At(e.body,t),n=H(e.dy,t);return Je({positionType:"shift",positionData:-n,children:[{type:"elem",elem:r}]})},mathmlBuilder(e,t){const r=new qt("mpadded",[Gt(e.body,t)]),n=e.dy.number+e.dy.unit;return r.setAttribute("voffset",n),r}});const Cn=(e,t)=>({type:"reflectbox",mode:e.parser.mode,body:t[0]});function Bn(e,t,r){const n=wt(e,t,!1),o=t.sizeMultiplier/r.sizeMultiplier;for(let e=0;e<n.length;e++){const s=n[e].classes.indexOf("katex-sizing");s<0?Array.prototype.push.apply(n[e].classes,t.sizingClasses(r)):n[e].classes[s+1]==="reset-size"+t.size&&(n[e].classes[s+1]="reset-size"+r.size),n[e].height*=o,n[e].depth*=o}return Ze(n)}ut({type:"reflectbox",names:["\\reflectbox"],numArgs:1,argTypes:["hbox"],allowedInText:!0,handler:Cn,htmlBuilder(e,t){return We(["mord","reflectbox"],[At(e.body,t)],t)},mathmlBuilder(e,t){return Gt(e.body,t)}}),ut({type:"reflectbox",names:["\\mathreflectbox"],numArgs:1,argTypes:["math"],handler:Cn}),ut({type:"internal",names:["\\relax"],numArgs:0,allowedInText:!0,allowedInArgument:!0,handler(e){return{type:"internal",mode:e.parser.mode}}}),ut({type:"rule",names:["\\rule"],numArgs:2,numOptionalArgs:1,allowedInText:!0,allowedInMath:!0,argTypes:["size","size","size"],handler(e,t,r){let n=e.parser;const o=r[0],s=sr(t[0],"size"),i=sr(t[1],"size");return{type:"rule",mode:n.mode,shift:o&&sr(o,"size").value,width:s.value,height:i.value}},htmlBuilder(e,t){const r=We(["mord","katex-rule"],[],t),n=H(e.width,t),o=H(e.height,t),s=e.shift?H(e.shift,t):0;return r.style.borderRightWidth=N(n),r.style.borderTopWidth=N(o),r.style.bottom=N(s),r.width=n,r.height=o+s,r.depth=-s,r.maxFontSize=1.125*o*t.sizeMultiplier,r},mathmlBuilder(e,t){const r=H(e.width,t),n=H(e.height,t),o=e.shift?H(e.shift,t):0,s=t.color&&t.getColor()||"black",i=new qt("mspace");i.setAttribute("mathbackground",s),i.setAttribute("width",N(r)),i.setAttribute("height",N(n));const l=new qt("mpadded",[i]);return o>=0?l.setAttribute("height",N(o)):(l.setAttribute("height",N(o)),l.setAttribute("depth",N(-o))),l.setAttribute("voffset",N(o)),l}});const qn=["\\tiny","\\sixptsize","\\scriptsize","\\footnotesize","\\small","\\normalsize","\\large","\\Large","\\LARGE","\\huge","\\Huge"];ut({type:"sizing",names:qn,numArgs:0,allowedInText:!0,handler:(e,t)=>{let r=e.breakOnTokenText,n=e.funcName,o=e.parser;const s=o.parseExpression(!1,r);return{type:"sizing",mode:o.mode,size:qn.indexOf(n)+1,body:s}},htmlBuilder:(e,t)=>{const r=t.havingSize(e.size);return Bn(e.body,r,t)},mathmlBuilder:(e,t)=>{const r=t.havingSize(e.size),n=Pt(e.body,r),o=new qt("mstyle",n);return o.setAttribute("mathsize",N(r.sizeMultiplier)),o}}),ut({type:"smash",names:["\\smash"],numArgs:1,numOptionalArgs:1,allowedInText:!0,handler:(e,t,r)=>{let n=e.parser,o=!1,s=!1;const i=r[0]&&sr(r[0],"ordgroup");if(i){let e;for(let t=0;t<i.body.length;++t){if(e=ir(i.body[t]).text,"t"===e)o=!0;else{if("b"!==e){o=!1,s=!1;break}s=!0}}}else o=!0,s=!0;const l=t[0];return{type:"smash",mode:n.mode,body:l,smashHeight:o,smashDepth:s}},htmlBuilder:(e,t)=>{const r=We([],[At(e.body,t)]);if(!e.smashHeight&&!e.smashDepth)return r;if(e.smashHeight&&(r.height=0),e.smashDepth&&(r.depth=0),e.smashHeight&&e.smashDepth)return We(["mord","katex-smash"],[r],t);if(r.children)for(let t=0;t<r.children.length;t++)e.smashHeight&&(r.children[t].height=0),e.smashDepth&&(r.children[t].depth=0);const n=Je({positionType:"firstBaseline",children:[{type:"elem",elem:r}]});return We(["mord"],[n],t)},mathmlBuilder:(e,t)=>{const r=new qt("mpadded",[Gt(e.body,t)]);return e.smashHeight&&r.setAttribute("height","0px"),e.smashDepth&&r.setAttribute("depth","0px"),r}}),ut({type:"sqrt",names:["\\sqrt"],numArgs:1,numOptionalArgs:1,handler(e,t,r){let n=e.parser;const o=r[0],s=t[0];return{type:"sqrt",mode:n.mode,body:s,index:o}},htmlBuilder(e,t){let r=At(e.body,t.havingCrampedStyle());0===r.height&&(r.height=t.fontMetrics().xHeight),r=Ke(r,t);const n=t.fontMetrics().defaultRuleThickness;let o=n;t.style.id<S.TEXT.id&&(o=t.fontMetrics().xHeight);let s=n+o/4;const i=function(e,t){const r=t.havingBaseSizing(),n=jr("\\surd",e*r.sizeMultiplier,Vr,r);let o=r.sizeMultiplier;const s=Math.max(0,t.minRuleThickness-t.fontMetrics().sqrtRuleThickness);let i,l,a,c,h;return"small"===n.type?(c=1e3+1e3*s+80,e<1?o=1:e<1.4&&(o=.7),l=(1+s+Rr)/o,a=(1+s)/o,i=Or("sqrtMain",l,c,s,t),i.style.minWidth="0.853em",h=.833/o):"large"===n.type?(c=1080*Dr[n.size],a=(Dr[n.size]+s)/o,l=(Dr[n.size]+s+Rr)/o,i=Or("sqrtSize"+n.size,l,c,s,t),i.style.minWidth="1.02em",h=1/o):(l=e+s+Rr,a=e+s,c=Math.floor(1e3*e+s)+80,i=Or("sqrtTall",l,c,s,t),i.style.minWidth="0.742em",h=1.056),i.height=a,i.style.height=N(l),{span:i,advanceWidth:h,ruleWidth:(t.fontMetrics().sqrtRuleThickness+s)*o}}(r.height+r.depth+s+n,t),l=i.span,a=i.ruleWidth,c=i.advanceWidth,h=l.height-a;h>r.height+r.depth+s&&(s=(s+h-r.height-r.depth)/2);const m=l.height-r.height-s-a;r.style.paddingLeft=N(c);const u=Je({positionType:"firstBaseline",children:[{type:"elem",elem:r,wrapperClasses:["svg-align"]},{type:"kern",size:-(r.height+m)},{type:"elem",elem:l},{type:"kern",size:a}]});if(e.index){const r=t.havingStyle(S.SCRIPTSCRIPT),n=At(e.index,r,t),o=.6*(u.height-u.depth),s=Je({positionType:"shift",positionData:-o,children:[{type:"elem",elem:n}]}),i=We(["katex-root"],[s]);return We(["mord","sqrt"],[i,u],t)}return We(["mord","sqrt"],[u],t)},mathmlBuilder(e,t){const r=e.body,n=e.index;return n?new qt("mroot",[Gt(r,t),Gt(n,t)]):new qt("msqrt",[Gt(r,t)])}});const In={display:S.DISPLAY,text:S.TEXT,script:S.SCRIPT,scriptscript:S.SCRIPTSCRIPT};ut({type:"styling",names:["\\displaystyle","\\textstyle","\\scriptstyle","\\scriptscriptstyle"],numArgs:0,allowedInText:!0,primitive:!0,handler(e,t){let r=e.breakOnTokenText,n=e.funcName,o=e.parser;const s=o.parseExpression(!0,r),i=n.slice(1,n.length-5);if(!(i in In))throw new Error("Unknown style: "+i);return{type:"styling",mode:o.mode,style:i,body:s}},htmlBuilder(e,t){const r=In[e.style];let n=t.havingStyle(r);return e.resetFont&&(n=n.withFont("")),Bn(e.body,n,t)},mathmlBuilder(e,t){const r=In[e.style];let n=t.havingStyle(r);e.resetFont&&(n=n.withFont(""));const o=Pt(e.body,n),s=new qt("mstyle",o),i={display:["0","true"],text:["0","false"],script:["1","false"],scriptscript:["2","false"]}[e.style];return s.setAttribute("scriptlevel",i[0]),s.setAttribute("displaystyle",i[1]),s}});pt({type:"supsub",htmlBuilder(e,t){const r=function(e,t){const r=e.base;if(r)return"op"===r.type?r.limits&&(t.style.size===S.DISPLAY.size||r.alwaysHandleSupSub)?Sn:null:"operatorname"===r.type?r.alwaysHandleSupSub&&(t.style.size===S.DISPLAY.size||r.limits)?Tn:null:"accent"===r.type?m(r.base)?hr:null:"horizBrace"===r.type&&!e.sub===r.isOver?xn:null;return null}(e,t);if(r)return r(e,t);const n=e.base,o=e.sup,s=e.sub,i=At(n,t);let l,a;const c=t.fontMetrics();let h=0,u=0;const p=n&&m(n);if(o){const e=t.havingStyle(t.style.sup());l=At(o,e,t),p||(h=i.height-e.fontMetrics().supDrop*e.sizeMultiplier/t.sizeMultiplier)}if(s){const e=t.havingStyle(t.style.sub());a=At(s,e,t),p||(u=i.depth+e.fontMetrics().subDrop*e.sizeMultiplier/t.sizeMultiplier)}let d;d=t.style===S.DISPLAY?c.sup1:t.style.cramped?c.sup3:c.sup2;const g=t.sizeMultiplier,f=N(.5/c.ptPerEm/g);let b,y=null;if(a){const t=e.base&&"op"===e.base.type&&e.base.name&&("\\oiint"===e.base.name||"\\oiiint"===e.base.name);var x;if(i instanceof W||t)y=N(-(null!=(x=i.italic)?x:0))}if(l&&a){h=Math.max(h,d,l.depth+.25*c.xHeight),u=Math.max(u,c.sub2);const e=4*c.defaultRuleThickness;if(h-l.depth-(a.height-u)<e){u=e-(h-l.depth)+a.height;const t=.8*c.xHeight-(h-l.depth);t>0&&(h+=t,u-=t)}b=Je({positionType:"individualShift",children:[{type:"elem",elem:a,shift:u,marginRight:f,marginLeft:y},{type:"elem",elem:l,shift:-h,marginRight:f}]})}else if(a){u=Math.max(u,c.sub1,a.height-.8*c.xHeight);b=Je({positionType:"shift",positionData:u,children:[{type:"elem",elem:a,marginLeft:y,marginRight:f}]})}else{if(!l)throw new Error("supsub must have either sup or sub.");h=Math.max(h,d,l.depth+.25*c.xHeight),b=Je({positionType:"shift",positionData:-h,children:[{type:"elem",elem:l,marginRight:f}]})}const w=St(i,"right")||"mord";return We([w],[i,We(["msupsub"],[b])],t)},mathmlBuilder(e,t){let r,n,o=!1;e.base&&"horizBrace"===e.base.type&&(n=!!e.sup,n===e.base.isOver&&(o=!0,r=e.base.isOver)),!e.base||"op"!==e.base.type&&"operatorname"!==e.base.type||(e.base.parentIsSupSub=!0);const s=[Gt(e.base,t)];let i;if(e.sub&&s.push(Gt(e.sub,t)),e.sup&&s.push(Gt(e.sup,t)),o)i=r?"mover":"munder";else if(e.sub)if(e.sup){const r=e.base;i=r&&"op"===r.type&&r.limits&&t.style===S.DISPLAY||r&&"operatorname"===r.type&&r.alwaysHandleSupSub&&(t.style===S.DISPLAY||r.limits)?"munderover":"msubsup"}else{const r=e.base;i=r&&"op"===r.type&&r.limits&&(t.style===S.DISPLAY||r.alwaysHandleSupSub)||r&&"operatorname"===r.type&&r.alwaysHandleSupSub&&(r.limits||t.style===S.DISPLAY)?"munder":"msub"}else{const r=e.base;i=r&&"op"===r.type&&r.limits&&(t.style===S.DISPLAY||r.alwaysHandleSupSub)||r&&"operatorname"===r.type&&r.alwaysHandleSupSub&&(r.limits||t.style===S.DISPLAY)?"mover":"msup"}return new qt(i,s)}}),pt({type:"atom",htmlBuilder(e,t){return Ge(e.text,e.mode,t,["m"+e.family])},mathmlBuilder(e,t){const r=new qt("mo",[Ht(e.text,e.mode)]);if("bin"===e.family){const n=Lt(e,t);"bold-italic"===n&&r.setAttribute("mathvariant",n)}else"punct"===e.family?r.setAttribute("separator","true"):"open"!==e.family&&"close"!==e.family||r.setAttribute("stretchy","false");return r}});const Rn={mi:"italic",mn:"normal",mtext:"normal"};pt({type:"mathord",htmlBuilder(e,t){return je(e,t)},mathmlBuilder(e,t){const r=new qt("mi",[Ht(e.text,e.mode,t)]),n=Lt(e,t)||"italic";return n!==Rn[r.type]&&r.setAttribute("mathvariant",n),r}}),pt({type:"textord",htmlBuilder(e,t){return je(e,t)},mathmlBuilder(e,t){const r=Ht(e.text,e.mode,t),n=Lt(e,t)||"normal";let o;return o="text"===e.mode?new qt("mtext",[r]):/[0-9]/.test(e.text)?new qt("mn",[r]):"\\prime"===e.text?new qt("mo",[r]):new qt("mi",[r]),n!==Rn[o.type]&&o.setAttribute("mathvariant",n),o}});const On=new Map([["\\nobreak","nobreak"],["\\allowbreak","allowbreak"]]),En=new Map([[" ",{}],["\\ ",{}],["~",{className:"nobreak"}],["\\space",{}],["\\nobreakspace",{className:"nobreak"}]]);pt({type:"spacing",htmlBuilder(e,t){const r=En.get(e.text),o=On.get(e.text);if(r){const n=r.className||"";if("text"===e.mode){const r=je(e,t);return r.classes.push(n),r}return We(["mspace",n],[Ge(e.text,e.mode,t)],t)}if(o)return We(["mspace",o],[],t);throw new n('Unknown type of space "'+e.text+'"')},mathmlBuilder(e,t){let r;if(!En.has(e.text)){if(On.has(e.text))return new qt("mspace");throw new n('Unknown type of space "'+e.text+'"')}return r=new qt("mtext",[new It("\xa0")]),r}});const Hn=()=>{const e=new qt("mtd",[]);return e.setAttribute("width","50%"),e};pt({type:"tag",mathmlBuilder(e,t){const r=new qt("mtable",[new qt("mtr",[Hn(),new qt("mtd",[Vt(e.body,t)]),Hn(),new qt("mtd",[Vt(e.tag,t)])])]);return r.setAttribute("width","100%"),r}});const Nn={"\\text":void 0,"\\textrm":"textrm","\\textsf":"textsf","\\texttt":"texttt","\\textnormal":"textrm"},Dn={"\\textbf":"textbf","\\textmd":"textmd"},Ln={"\\textit":"textit","\\textup":"textup"},Fn=(e,t)=>{const r=e.font;return r?Nn[r]?t.withTextFontFamily(Nn[r]):Dn[r]?t.withTextFontWeight(Dn[r]):"\\emph"===r?"textit"===t.fontShape?t.withTextFontShape("textup"):t.withTextFontShape("textit"):t.withTextFontShape(Ln[r]):t};ut({type:"text",names:["\\text","\\textrm","\\textsf","\\texttt","\\textnormal","\\textbf","\\textmd","\\textit","\\textup","\\emph"],numArgs:1,argTypes:["text"],allowedInArgument:!0,allowedInText:!0,handler(e,t){let r=e.parser,n=e.funcName;const o=t[0];return{type:"text",mode:r.mode,body:gt(o),font:n}},htmlBuilder(e,t){const r=Fn(e,t),n=wt(e.body,r,!0);return We(["mord","text"],n,r)},mathmlBuilder(e,t){const r=Fn(e,t);return Vt(e.body,r)}}),ut({type:"underline",names:["\\underline"],numArgs:1,allowedInText:!0,handler(e,t){return{type:"underline",mode:e.parser.mode,body:t[0]}},htmlBuilder(e,t){const r=At(e.body,t),n=$e("underline-line",t),o=t.fontMetrics().defaultRuleThickness,s=Je({positionType:"top",positionData:r.height,children:[{type:"kern",size:o},{type:"elem",elem:n},{type:"kern",size:3*o},{type:"elem",elem:r}]});return We(["mord","katex-underline"],[s],t)},mathmlBuilder(e,t){const r=new qt("mo",[new It("\u203e")]);r.setAttribute("stretchy","true");const n=new qt("munder",[Gt(e.body,t),r]);return n.setAttribute("accentunder","true"),n}}),ut({type:"vcenter",names:["\\vcenter"],numArgs:1,argTypes:["original"],allowedInText:!1,handler(e,t){return{type:"vcenter",mode:e.parser.mode,body:t[0]}},htmlBuilder(e,t){const r=At(e.body,t),n=t.fontMetrics().axisHeight,o=.5*(r.height-n-(r.depth+n));return Je({positionType:"shift",positionData:o,children:[{type:"elem",elem:r}]})},mathmlBuilder(e,t){const r=new qt("mpadded",[Gt(e.body,t)],["vcenter"]);return new qt("mrow",[r])}}),ut({type:"verb",names:["\\verb"],numArgs:0,allowedInText:!0,handler(e,t,r){throw new n("\\verb ended by end of line instead of matching delimiter")},htmlBuilder(e,t){const r=Pn(e),n=[],o=t.havingStyle(t.style.text());for(let t=0;t<r.length;t++){let s=r[t];"~"===s&&(s="\\textasciitilde"),n.push(Ve(s,"Typewriter-Regular",e.mode,o,["mord","texttt"]))}return We(["mord","text"].concat(o.sizingClasses(t)),Ye(n),o)},mathmlBuilder(e,t){const r=new It(Pn(e)),n=new qt("mtext",[r]);return n.setAttribute("mathvariant","monospace"),n}});const Pn=e=>e.body.replace(/ /g,e.star?"\u2423":"\xa0");var Vn=ct;const Gn="[ \r\n\t]",jn="(\\\\[a-zA-Z@]+)"+Gn+"*",Un="[\u0300-\u036f]",Yn=new RegExp(Un+"+$"),Xn="("+Gn+"+)|\\\\(\n|[ \r\t]+\n?)[ \r\t]*|([!-\\[\\]-\u2027\u202a-\ud7ff\uf900-\uffff]"+Un+"*|[\ud800-\udbff][\udc00-\udfff]"+Un+"*|\\\\verb\\*([^]).*?\\4|\\\\verb([^*a-zA-Z]).*?\\5|"+jn+"|\\\\[^\ud800-\udfff])";class Wn{constructor(e,t){this.input=void 0,this.settings=void 0,this.tokenRegex=void 0,this.catcodes=void 0,this.input=e,this.settings=t,this.tokenRegex=new RegExp(Xn,"g"),this.catcodes={"%":14,"~":13}}setCatcode(e,t){this.catcodes[e]=t}lex(){const e=this.input,t=this.tokenRegex.lastIndex;if(t===e.length)return new rn("EOF",new tn(this,t,t));const r=this.tokenRegex.exec(e);if(null===r||r.index!==t)throw new n("Unexpected character: '"+e[t]+"'",new rn(e[t],new tn(this,t,t+1)));const o=r[6]||r[3]||(r[2]?"\\ ":" ");if(14===this.catcodes[o]){const t=e.indexOf("\n",this.tokenRegex.lastIndex);return-1===t?(this.tokenRegex.lastIndex=e.length,Fe({strict:this.settings.strict,errorCode:"commentAtEnd",errorMsg:"% comment has no terminating newline; LaTeX would fail because of commenting the end of math mode (e.g. $)",report:!0})):this.tokenRegex.lastIndex=t+1,this.lex()}return new rn(o,new tn(this,t,this.tokenRegex.lastIndex))}}class _n{constructor(e,t){void 0===e&&(e={}),void 0===t&&(t={}),this.current=void 0,this.builtins=void 0,this.undefStack=void 0,this.current=t,this.builtins=e,this.undefStack=[]}beginGroup(){this.undefStack.push({})}endGroup(){if(0===this.undefStack.length)throw new n("Unbalanced namespace destruction: attempt to pop global namespace; please report this as a bug");const e=this.undefStack.pop();for(const t of Object.keys(e))void 0===e[t]?delete this.current[t]:this.current[t]=e[t]}endGroups(){for(;this.undefStack.length>0;)this.endGroup()}has(e){return Object.prototype.hasOwnProperty.call(this.current,e)||Object.prototype.hasOwnProperty.call(this.builtins,e)}get(e){return Object.prototype.hasOwnProperty.call(this.current,e)?this.current[e]:Object.prototype.hasOwnProperty.call(this.builtins,e)?this.builtins[e]:void 0}set(e,t,r){if(void 0===r&&(r=!1),r){for(let t=0;t<this.undefStack.length;t++)delete this.undefStack[t][e];this.undefStack.length>0&&(this.undefStack[this.undefStack.length-1][e]=t)}else{const t=this.undefStack[this.undefStack.length-1];t&&!Object.prototype.hasOwnProperty.call(t,e)&&(t[e]=Object.prototype.hasOwnProperty.call(this.current,e)?this.current[e]:void 0)}null==t?delete this.current[e]:this.current[e]=t}}var $n=Qr;en("\\noexpand",function(e){const t=e.popToken();return e.isExpandable(t.text)&&(t.noexpand=!0,t.treatAsRelax=!0),{tokens:[t],numArgs:0}}),en("\\expandafter",function(e){const t=e.popToken();return e.expandOnce(!0),{tokens:[t],numArgs:0}}),en("\\@firstoftwo",function(e){return{tokens:e.consumeArgs(2)[0],numArgs:0}}),en("\\@secondoftwo",function(e){return{tokens:e.consumeArgs(2)[1],numArgs:0}}),en("\\@ifnextchar",function(e){const t=e.consumeArgs(3);e.consumeSpaces();const r=e.future();return 1===t[0].length&&t[0][0].text===r.text?{tokens:t[1],numArgs:0}:{tokens:t[2],numArgs:0}}),en("\\@ifstar","\\@ifnextchar *{\\@firstoftwo{#1}}"),en("\\TextOrMath",function(e){const t=e.consumeArgs(2);return"text"===e.mode?{tokens:t[0],numArgs:0}:{tokens:t[1],numArgs:0}});const Zn={0:0,1:1,2:2,3:3,4:4,5:5,6:6,7:7,8:8,9:9,a:10,A:10,b:11,B:11,c:12,C:12,d:13,D:13,e:14,E:14,f:15,F:15};en("\\char",function(e){let t,r=e.popToken(),o=0;if("'"===r.text)t=8,r=e.popToken();else if('"'===r.text)t=16,r=e.popToken();else if("`"===r.text)if(r=e.popToken(),"\\"===r.text[0])o=r.text.charCodeAt(1);else{if("EOF"===r.text)throw new n("\\char` missing argument");o=r.text.charCodeAt(0)}else t=10;if(t){if(o=Zn[r.text],null==o||o>=t)throw new n("Invalid base-"+t+" digit "+r.text);let s;for(;null!=(s=Zn[e.future().text])&&s<t;)o*=t,o+=s,e.popToken()}return"\\@char{"+o+"}"});const Kn=(e,t,r,o)=>{let s=e.consumeArg().tokens;if(1!==s.length)throw new n("\\newcommand's first argument must be a macro name");const i=s[0].text,l=e.isDefined(i);if(l&&!t)throw new n("\\newcommand{"+i+"} attempting to redefine "+i+"; use \\renewcommand");if(!l&&!r)throw new n("\\renewcommand{"+i+"} when command "+i+" does not yet exist; use \\newcommand");let a=0;if(s=e.consumeArg().tokens,1===s.length&&"["===s[0].text){let t="",r=e.expandNextToken();for(;"]"!==r.text&&"EOF"!==r.text;)t+=r.text,r=e.expandNextToken();if(!t.match(/^\s*[0-9]+\s*$/))throw new n("Invalid number of arguments: "+t);a=parseInt(t),s=e.consumeArg().tokens}return l&&o||e.macros.set(i,{tokens:s,numArgs:a}),""};en("\\newcommand",e=>Kn(e,!1,!0,!1)),en("\\renewcommand",e=>Kn(e,!0,!1,!1)),en("\\providecommand",e=>Kn(e,!0,!0,!0)),en("\\message",e=>{const t=e.consumeArgs(1)[0];return console.log(t.reverse().map(e=>e.text).join("")),""}),en("\\errmessage",e=>{const t=e.consumeArgs(1)[0];return console.error(t.reverse().map(e=>e.text).join("")),""}),en("\\show",e=>{const t=e.popToken(),r=t.text;return console.log(t,e.macros.get(r),Vn[r],ne.math[r],ne.text[r]),""}),en("\\bgroup","{"),en("\\egroup","}"),en("~","\\nobreakspace"),en("\\lq","`"),en("\\rq","'"),en("\\aa","\\r a"),en("\\AA","\\r A"),en("\\textcopyright","\\html@mathml{\\textcircled{c}}{\\char`\xa9}"),en("\\copyright","\\TextOrMath{\\textcopyright}{\\text{\\textcopyright}}"),en("\\textregistered","\\html@mathml{\\textcircled{\\scriptsize R}}{\\char`\xae}"),en("\u212c","\\mathscr{B}"),en("\u2130","\\mathscr{E}"),en("\u2131","\\mathscr{F}"),en("\u210b","\\mathscr{H}"),en("\u2110","\\mathscr{I}"),en("\u2112","\\mathscr{L}"),en("\u2133","\\mathscr{M}"),en("\u211b","\\mathscr{R}"),en("\u212d","\\mathfrak{C}"),en("\u210c","\\mathfrak{H}"),en("\u2128","\\mathfrak{Z}"),en("\\Bbbk","\\Bbb{k}"),en("\\llap","\\mathllap{\\textrm{#1}}"),en("\\rlap","\\mathrlap{\\textrm{#1}}"),en("\\clap","\\mathclap{\\textrm{#1}}"),en("\\mathstrut","\\vphantom{(}"),en("\\underbar","\\underline{\\text{#1}}"),en("\\not",'\\html@mathml{\\mathrel{\\mathrlap\\@not}\\nobreak}{\\char"338}'),en("\\neq","\\html@mathml{\\mathrel{\\not=}}{\\mathrel{\\char`\u2260}}"),en("\\ne","\\neq"),en("\u2260","\\neq"),en("\\notin","\\html@mathml{\\mathrel{{\\in}\\mathllap{/\\mskip1mu}}}{\\mathrel{\\char`\u2209}}"),en("\u2209","\\notin"),en("\u2258","\\html@mathml{\\mathrel{=\\kern{-1em}\\raisebox{0.4em}{$\\scriptsize\\frown$}}}{\\mathrel{\\char`\u2258}}"),en("\u2259","\\html@mathml{\\stackrel{\\tiny\\wedge}{=}}{\\mathrel{\\char`\u2258}}"),en("\u225a","\\html@mathml{\\stackrel{\\tiny\\vee}{=}}{\\mathrel{\\char`\u225a}}"),en("\u225b","\\html@mathml{\\stackrel{\\scriptsize\\star}{=}}{\\mathrel{\\char`\u225b}}"),en("\u225d","\\html@mathml{\\stackrel{\\tiny\\mathrm{def}}{=}}{\\mathrel{\\char`\u225d}}"),en("\u225e","\\html@mathml{\\stackrel{\\tiny\\mathrm{m}}{=}}{\\mathrel{\\char`\u225e}}"),en("\u225f","\\html@mathml{\\stackrel{\\tiny?}{=}}{\\mathrel{\\char`\u225f}}"),en("\u27c2","\\perp"),en("\u203c","\\mathclose{!\\mkern-0.8mu!}"),en("\u220c","\\notni"),en("\u231c","\\ulcorner"),en("\u231d","\\urcorner"),en("\u231e","\\llcorner"),en("\u231f","\\lrcorner"),en("\xa9","\\copyright"),en("\xae","\\textregistered"),en("\\ulcorner",'\\html@mathml{\\@ulcorner}{\\mathop{\\char"231c}}'),en("\\urcorner",'\\html@mathml{\\@urcorner}{\\mathop{\\char"231d}}'),en("\\llcorner",'\\html@mathml{\\@llcorner}{\\mathop{\\char"231e}}'),en("\\lrcorner",'\\html@mathml{\\@lrcorner}{\\mathop{\\char"231f}}'),en("\\vdots","{\\varvdots\\rule{0pt}{15pt}}"),en("\u22ee","\\vdots"),en("\\varGamma","\\mathit{\\Gamma}"),en("\\varDelta","\\mathit{\\Delta}"),en("\\varTheta","\\mathit{\\Theta}"),en("\\varLambda","\\mathit{\\Lambda}"),en("\\varXi","\\mathit{\\Xi}"),en("\\varPi","\\mathit{\\Pi}"),en("\\varSigma","\\mathit{\\Sigma}"),en("\\varUpsilon","\\mathit{\\Upsilon}"),en("\\varPhi","\\mathit{\\Phi}"),en("\\varPsi","\\mathit{\\Psi}"),en("\\varOmega","\\mathit{\\Omega}"),en("\\substack","\\begin{subarray}{c}#1\\end{subarray}"),en("\\colon","\\nobreak\\mskip2mu\\mathpunct{}\\mathchoice{\\mkern-3mu}{\\mkern-3mu}{}{}{:}\\mskip6mu\\relax"),en("\\boxed","\\fbox{$\\displaystyle{#1}$}"),en("\\iff","\\DOTSB\\;\\Longleftrightarrow\\;"),en("\\implies","\\DOTSB\\;\\Longrightarrow\\;"),en("\\impliedby","\\DOTSB\\;\\Longleftarrow\\;"),en("\\dddot","{\\overset{\\raisebox{-0.1ex}{\\normalsize ...}}{#1}}"),en("\\ddddot","{\\overset{\\raisebox{-0.1ex}{\\normalsize ....}}{#1}}");const Jn={",":"\\dotsc","\\not":"\\dotsb","+":"\\dotsb","=":"\\dotsb","<":"\\dotsb",">":"\\dotsb","-":"\\dotsb","*":"\\dotsb",":":"\\dotsb","\\DOTSB":"\\dotsb","\\coprod":"\\dotsb","\\bigvee":"\\dotsb","\\bigwedge":"\\dotsb","\\biguplus":"\\dotsb","\\bigcap":"\\dotsb","\\bigcup":"\\dotsb","\\prod":"\\dotsb","\\sum":"\\dotsb","\\bigotimes":"\\dotsb","\\bigoplus":"\\dotsb","\\bigodot":"\\dotsb","\\bigsqcup":"\\dotsb","\\And":"\\dotsb","\\longrightarrow":"\\dotsb","\\Longrightarrow":"\\dotsb","\\longleftarrow":"\\dotsb","\\Longleftarrow":"\\dotsb","\\longleftrightarrow":"\\dotsb","\\Longleftrightarrow":"\\dotsb","\\mapsto":"\\dotsb","\\longmapsto":"\\dotsb","\\hookrightarrow":"\\dotsb","\\doteq":"\\dotsb","\\mathbin":"\\dotsb","\\mathrel":"\\dotsb","\\relbar":"\\dotsb","\\Relbar":"\\dotsb","\\xrightarrow":"\\dotsb","\\xleftarrow":"\\dotsb","\\DOTSI":"\\dotsi","\\int":"\\dotsi","\\oint":"\\dotsi","\\iint":"\\dotsi","\\iiint":"\\dotsi","\\iiiint":"\\dotsi","\\idotsint":"\\dotsi","\\DOTSX":"\\dotsx"},Qn=new Set(["bin","rel"]);en("\\dots",function(e){let t="\\dotso";const r=e.expandAfterFuture().text;return r in Jn?t=Jn[r]:("\\not"===r.slice(0,4)||r in ne.math&&Qn.has(ne.math[r].group))&&(t="\\dotsb"),t});const eo={")":!0,"]":!0,"\\rbrack":!0,"\\}":!0,"\\rbrace":!0,"\\rangle":!0,"\\rceil":!0,"\\rfloor":!0,"\\rgroup":!0,"\\rmoustache":!0,"\\right":!0,"\\bigr":!0,"\\biggr":!0,"\\Bigr":!0,"\\Biggr":!0,$:!0,";":!0,".":!0,",":!0};en("\\dotso",function(e){return e.future().text in eo?"\\ldots\\,":"\\ldots"}),en("\\dotsc",function(e){const t=e.future().text;return t in eo&&","!==t?"\\ldots\\,":"\\ldots"}),en("\\cdots",function(e){return e.future().text in eo?"\\@cdots\\,":"\\@cdots"}),en("\\dotsb","\\cdots"),en("\\dotsm","\\cdots"),en("\\dotsi","\\!\\cdots"),en("\\dotsx","\\ldots\\,"),en("\\DOTSI","\\relax"),en("\\DOTSB","\\relax"),en("\\DOTSX","\\relax"),en("\\tmspace","\\TextOrMath{\\kern#1#3}{\\mskip#1#2}\\relax"),en("\\,","\\tmspace+{3mu}{.1667em}"),en("\\thinspace","\\,"),en("\\>","\\mskip{4mu}"),en("\\:","\\tmspace+{4mu}{.2222em}"),en("\\medspace","\\:"),en("\\;","\\tmspace+{5mu}{.2777em}"),en("\\thickspace","\\;"),en("\\!","\\tmspace-{3mu}{.1667em}"),en("\\negthinspace","\\!"),en("\\negmedspace","\\tmspace-{4mu}{.2222em}"),en("\\negthickspace","\\tmspace-{5mu}{.277em}"),en("\\enspace","\\kern.5em "),en("\\enskip","\\hskip.5em\\relax"),en("\\quad","\\hskip1em\\relax"),en("\\qquad","\\hskip2em\\relax"),en("\\tag","\\@ifstar\\tag@literal\\tag@paren"),en("\\tag@paren","\\tag@literal{({#1})}"),en("\\tag@literal",e=>{if(e.macros.get("\\df@tag"))throw new n("Multiple \\tag");return"\\gdef\\df@tag{\\text{#1}}"}),en("\\bmod","\\mathchoice{\\mskip1mu}{\\mskip1mu}{\\mskip5mu}{\\mskip5mu}\\mathbin{\\rm mod}\\mathchoice{\\mskip1mu}{\\mskip1mu}{\\mskip5mu}{\\mskip5mu}"),en("\\pod","\\allowbreak\\mathchoice{\\mkern18mu}{\\mkern8mu}{\\mkern8mu}{\\mkern8mu}(#1)"),en("\\pmod","\\pod{{\\rm mod}\\mkern6mu#1}"),en("\\mod","\\allowbreak\\mathchoice{\\mkern18mu}{\\mkern12mu}{\\mkern12mu}{\\mkern12mu}{\\rm mod}\\,\\,#1"),en("\\newline","\\\\\\relax"),en("\\TeX","\\textrm{\\html@mathml{T\\kern-.1667em\\raisebox{-.5ex}{E}\\kern-.125emX}{TeX}}");const to=N(K["Main-Regular"]["T".charCodeAt(0)][1]-.7*K["Main-Regular"]["A".charCodeAt(0)][1]);en("\\LaTeX","\\textrm{\\html@mathml{L\\kern-.36em\\raisebox{"+to+"}{\\scriptstyle A}\\kern-.15em\\TeX}{LaTeX}}"),en("\\KaTeX","\\textrm{\\html@mathml{K\\kern-.17em\\raisebox{"+to+"}{\\scriptstyle A}\\kern-.15em\\TeX}{KaTeX}}"),en("\\hspace","\\@ifstar\\@hspacer\\@hspace"),en("\\@hspace","\\hskip #1\\relax"),en("\\@hspacer","\\rule{0pt}{0pt}\\hskip #1\\relax"),en("\\ordinarycolon",":"),en("\\vcentcolon","\\mathrel{\\mathop\\ordinarycolon}"),en("\\dblcolon",'\\html@mathml{\\mathrel{\\vcentcolon\\mathrel{\\mkern-.9mu}\\vcentcolon}}{\\mathop{\\char"2237}}'),en("\\coloneqq",'\\html@mathml{\\mathrel{\\vcentcolon\\mathrel{\\mkern-1.2mu}=}}{\\mathop{\\char"2254}}'),en("\\Coloneqq",'\\html@mathml{\\mathrel{\\dblcolon\\mathrel{\\mkern-1.2mu}=}}{\\mathop{\\char"2237\\char"3d}}'),en("\\coloneq",'\\html@mathml{\\mathrel{\\vcentcolon\\mathrel{\\mkern-1.2mu}\\mathrel{-}}}{\\mathop{\\char"3a\\char"2212}}'),en("\\Coloneq",'\\html@mathml{\\mathrel{\\dblcolon\\mathrel{\\mkern-1.2mu}\\mathrel{-}}}{\\mathop{\\char"2237\\char"2212}}'),en("\\eqqcolon",'\\html@mathml{\\mathrel{=\\mathrel{\\mkern-1.2mu}\\vcentcolon}}{\\mathop{\\char"2255}}'),en("\\Eqqcolon",'\\html@mathml{\\mathrel{=\\mathrel{\\mkern-1.2mu}\\dblcolon}}{\\mathop{\\char"3d\\char"2237}}'),en("\\eqcolon",'\\html@mathml{\\mathrel{\\mathrel{-}\\mathrel{\\mkern-1.2mu}\\vcentcolon}}{\\mathop{\\char"2239}}'),en("\\Eqcolon",'\\html@mathml{\\mathrel{\\mathrel{-}\\mathrel{\\mkern-1.2mu}\\dblcolon}}{\\mathop{\\char"2212\\char"2237}}'),en("\\colonapprox",'\\html@mathml{\\mathrel{\\vcentcolon\\mathrel{\\mkern-1.2mu}\\approx}}{\\mathop{\\char"3a\\char"2248}}'),en("\\Colonapprox",'\\html@mathml{\\mathrel{\\dblcolon\\mathrel{\\mkern-1.2mu}\\approx}}{\\mathop{\\char"2237\\char"2248}}'),en("\\colonsim",'\\html@mathml{\\mathrel{\\vcentcolon\\mathrel{\\mkern-1.2mu}\\sim}}{\\mathop{\\char"3a\\char"223c}}'),en("\\Colonsim",'\\html@mathml{\\mathrel{\\dblcolon\\mathrel{\\mkern-1.2mu}\\sim}}{\\mathop{\\char"2237\\char"223c}}'),en("\u2237","\\dblcolon"),en("\u2239","\\eqcolon"),en("\u2254","\\coloneqq"),en("\u2255","\\eqqcolon"),en("\u2a74","\\Coloneqq"),en("\\ratio","\\vcentcolon"),en("\\coloncolon","\\dblcolon"),en("\\colonequals","\\coloneqq"),en("\\coloncolonequals","\\Coloneqq"),en("\\equalscolon","\\eqqcolon"),en("\\equalscoloncolon","\\Eqqcolon"),en("\\colonminus","\\coloneq"),en("\\coloncolonminus","\\Coloneq"),en("\\minuscolon","\\eqcolon"),en("\\minuscoloncolon","\\Eqcolon"),en("\\coloncolonapprox","\\Colonapprox"),en("\\coloncolonsim","\\Colonsim"),en("\\simcolon","\\mathrel{\\sim\\mathrel{\\mkern-1.2mu}\\vcentcolon}"),en("\\simcoloncolon","\\mathrel{\\sim\\mathrel{\\mkern-1.2mu}\\dblcolon}"),en("\\approxcolon","\\mathrel{\\approx\\mathrel{\\mkern-1.2mu}\\vcentcolon}"),en("\\approxcoloncolon","\\mathrel{\\approx\\mathrel{\\mkern-1.2mu}\\dblcolon}"),en("\\notni","\\html@mathml{\\not\\ni}{\\mathrel{\\char`\u220c}}"),en("\\limsup","\\DOTSB\\operatorname*{lim\\,sup}"),en("\\liminf","\\DOTSB\\operatorname*{lim\\,inf}"),en("\\injlim","\\DOTSB\\operatorname*{inj\\,lim}"),en("\\projlim","\\DOTSB\\operatorname*{proj\\,lim}"),en("\\varlimsup","\\DOTSB\\operatorname*{\\overline{lim}}"),en("\\varliminf","\\DOTSB\\operatorname*{\\underline{lim}}"),en("\\varinjlim","\\DOTSB\\operatorname*{\\underrightarrow{lim}}"),en("\\varprojlim","\\DOTSB\\operatorname*{\\underleftarrow{lim}}"),en("\\gvertneqq","\\html@mathml{\\@gvertneqq}{\u2269}"),en("\\lvertneqq","\\html@mathml{\\@lvertneqq}{\u2268}"),en("\\ngeqq","\\html@mathml{\\@ngeqq}{\u2271}"),en("\\ngeqslant","\\html@mathml{\\@ngeqslant}{\u2271}"),en("\\nleqq","\\html@mathml{\\@nleqq}{\u2270}"),en("\\nleqslant","\\html@mathml{\\@nleqslant}{\u2270}"),en("\\nshortmid","\\html@mathml{\\@nshortmid}{\u2224}"),en("\\nshortparallel","\\html@mathml{\\@nshortparallel}{\u2226}"),en("\\nsubseteqq","\\html@mathml{\\@nsubseteqq}{\u2288}"),en("\\nsupseteqq","\\html@mathml{\\@nsupseteqq}{\u2289}"),en("\\varsubsetneq","\\html@mathml{\\@varsubsetneq}{\u228a}"),en("\\varsubsetneqq","\\html@mathml{\\@varsubsetneqq}{\u2acb}"),en("\\varsupsetneq","\\html@mathml{\\@varsupsetneq}{\u228b}"),en("\\varsupsetneqq","\\html@mathml{\\@varsupsetneqq}{\u2acc}"),en("\\imath","\\html@mathml{\\@imath}{\u0131}"),en("\\jmath","\\html@mathml{\\@jmath}{\u0237}"),en("\\llbracket","\\html@mathml{\\mathopen{[\\mkern-3.2mu[}}{\\mathopen{\\char`\u27e6}}"),en("\\rrbracket","\\html@mathml{\\mathclose{]\\mkern-3.2mu]}}{\\mathclose{\\char`\u27e7}}"),en("\u27e6","\\llbracket"),en("\u27e7","\\rrbracket"),en("\\lBrace","\\html@mathml{\\mathopen{\\{\\mkern-3.2mu[}}{\\mathopen{\\char`\u2983}}"),en("\\rBrace","\\html@mathml{\\mathclose{]\\mkern-3.2mu\\}}}{\\mathclose{\\char`\u2984}}"),en("\u21a4","\\mapsfrom"),en("\\mapsfrom","\\html@mathml{\\mathrel{\\mathreflectbox{\\mapsto}}}{\\mathrel{\\char`\u21a4}}"),en("\u2983","\\lBrace"),en("\u2984","\\rBrace"),en("\\minuso","\\mathbin{\\html@mathml{{\\mathrlap{\\mathchoice{\\kern{0.145em}}{\\kern{0.145em}}{\\kern{0.1015em}}{\\kern{0.0725em}}\\circ}{-}}}{\\char`\u29b5}}"),en("\u29b5","\\minuso"),en("\\darr","\\downarrow"),en("\\dArr","\\Downarrow"),en("\\Darr","\\Downarrow"),en("\\lang","\\langle"),en("\\rang","\\rangle"),en("\\uarr","\\uparrow"),en("\\uArr","\\Uparrow"),en("\\Uarr","\\Uparrow"),en("\\N","\\mathbb{N}"),en("\\R","\\mathbb{R}"),en("\\Z","\\mathbb{Z}"),en("\\alef","\\aleph"),en("\\alefsym","\\aleph"),en("\\Alpha","\\mathrm{A}"),en("\\Beta","\\mathrm{B}"),en("\\bull","\\bullet"),en("\\Chi","\\mathrm{X}"),en("\\clubs","\\clubsuit"),en("\\cnums","\\mathbb{C}"),en("\\Complex","\\mathbb{C}"),en("\\Dagger","\\ddagger"),en("\\diamonds","\\diamondsuit"),en("\\empty","\\emptyset"),en("\\Epsilon","\\mathrm{E}"),en("\\Eta","\\mathrm{H}"),en("\\exist","\\exists"),en("\\harr","\\leftrightarrow"),en("\\hArr","\\Leftrightarrow"),en("\\Harr","\\Leftrightarrow"),en("\\hearts","\\heartsuit"),en("\\image","\\Im"),en("\\infin","\\infty"),en("\\Iota","\\mathrm{I}"),en("\\isin","\\in"),en("\\Kappa","\\mathrm{K}"),en("\\larr","\\leftarrow"),en("\\lArr","\\Leftarrow"),en("\\Larr","\\Leftarrow"),en("\\lrarr","\\leftrightarrow"),en("\\lrArr","\\Leftrightarrow"),en("\\Lrarr","\\Leftrightarrow"),en("\\Mu","\\mathrm{M}"),en("\\natnums","\\mathbb{N}"),en("\\Nu","\\mathrm{N}"),en("\\Omicron","\\mathrm{O}"),en("\\plusmn","\\pm"),en("\\rarr","\\rightarrow"),en("\\rArr","\\Rightarrow"),en("\\Rarr","\\Rightarrow"),en("\\real","\\Re"),en("\\reals","\\mathbb{R}"),en("\\Reals","\\mathbb{R}"),en("\\Rho","\\mathrm{P}"),en("\\sdot","\\cdot"),en("\\sect","\\S"),en("\\spades","\\spadesuit"),en("\\sub","\\subset"),en("\\sube","\\subseteq"),en("\\supe","\\supseteq"),en("\\Tau","\\mathrm{T}"),en("\\thetasym","\\vartheta"),en("\\weierp","\\wp"),en("\\Zeta","\\mathrm{Z}"),en("\\argmin","\\DOTSB\\operatorname*{arg\\,min}"),en("\\argmax","\\DOTSB\\operatorname*{arg\\,max}"),en("\\plim","\\DOTSB\\mathop{\\operatorname{plim}}\\limits"),en("\\bra","\\mathinner{\\langle{#1}|}"),en("\\ket","\\mathinner{|{#1}\\rangle}"),en("\\braket","\\mathinner{\\langle{#1}\\rangle}"),en("\\Bra","\\left\\langle#1\\right|"),en("\\Ket","\\left|#1\\right\\rangle");const ro=e=>t=>{const r=t.consumeArg().tokens,n=t.consumeArg().tokens,o=t.consumeArg().tokens,s=t.consumeArg().tokens,i=t.macros.get("|"),l=t.macros.get("\\|");t.macros.beginGroup();const a=t=>r=>{e&&(r.macros.set("|",i),o.length&&r.macros.set("\\|",l));let s=t;if(!t&&o.length){"|"===r.future().text&&(r.popToken(),s=!0)}return{tokens:s?o:n,numArgs:0}};t.macros.set("|",a(!1)),o.length&&t.macros.set("\\|",a(!0));const c=t.consumeArg().tokens,h=t.expandTokens([...s,...c,...r]);return t.macros.endGroup(),{tokens:h.reverse(),numArgs:0}};en("\\bra@ket",ro(!1)),en("\\bra@set",ro(!0)),en("\\Braket","\\bra@ket{\\left\\langle}{\\,\\middle\\vert\\,}{\\,\\middle\\vert\\,}{\\right\\rangle}"),en("\\Set","\\bra@set{\\left\\{\\:}{\\;\\middle\\vert\\;}{\\;\\middle\\Vert\\;}{\\:\\right\\}}"),en("\\set","\\bra@set{\\{\\,}{\\mid}{}{\\,\\}}"),en("\\angln","{\\angl n}"),en("\\blue","\\textcolor{##6495ed}{#1}"),en("\\orange","\\textcolor{##ffa500}{#1}"),en("\\pink","\\textcolor{##ff00af}{#1}"),en("\\red","\\textcolor{##df0030}{#1}"),en("\\green","\\textcolor{##28ae7b}{#1}"),en("\\gray","\\textcolor{gray}{#1}"),en("\\purple","\\textcolor{##9d38bd}{#1}"),en("\\blueA","\\textcolor{##ccfaff}{#1}"),en("\\blueB","\\textcolor{##80f6ff}{#1}"),en("\\blueC","\\textcolor{##63d9ea}{#1}"),en("\\blueD","\\textcolor{##11accd}{#1}"),en("\\blueE","\\textcolor{##0c7f99}{#1}"),en("\\tealA","\\textcolor{##94fff5}{#1}"),en("\\tealB","\\textcolor{##26edd5}{#1}"),en("\\tealC","\\textcolor{##01d1c1}{#1}"),en("\\tealD","\\textcolor{##01a995}{#1}"),en("\\tealE","\\textcolor{##208170}{#1}"),en("\\greenA","\\textcolor{##b6ffb0}{#1}"),en("\\greenB","\\textcolor{##8af281}{#1}"),en("\\greenC","\\textcolor{##74cf70}{#1}"),en("\\greenD","\\textcolor{##1fab54}{#1}"),en("\\greenE","\\textcolor{##0d923f}{#1}"),en("\\goldA","\\textcolor{##ffd0a9}{#1}"),en("\\goldB","\\textcolor{##ffbb71}{#1}"),en("\\goldC","\\textcolor{##ff9c39}{#1}"),en("\\goldD","\\textcolor{##e07d10}{#1}"),en("\\goldE","\\textcolor{##a75a05}{#1}"),en("\\redA","\\textcolor{##fca9a9}{#1}"),en("\\redB","\\textcolor{##ff8482}{#1}"),en("\\redC","\\textcolor{##f9685d}{#1}"),en("\\redD","\\textcolor{##e84d39}{#1}"),en("\\redE","\\textcolor{##bc2612}{#1}"),en("\\maroonA","\\textcolor{##ffbde0}{#1}"),en("\\maroonB","\\textcolor{##ff92c6}{#1}"),en("\\maroonC","\\textcolor{##ed5fa6}{#1}"),en("\\maroonD","\\textcolor{##ca337c}{#1}"),en("\\maroonE","\\textcolor{##9e034e}{#1}"),en("\\purpleA","\\textcolor{##ddd7ff}{#1}"),en("\\purpleB","\\textcolor{##c6b9fc}{#1}"),en("\\purpleC","\\textcolor{##aa87ff}{#1}"),en("\\purpleD","\\textcolor{##7854ab}{#1}"),en("\\purpleE","\\textcolor{##543b78}{#1}"),en("\\mintA","\\textcolor{##f5f9e8}{#1}"),en("\\mintB","\\textcolor{##edf2df}{#1}"),en("\\mintC","\\textcolor{##e0e5cc}{#1}"),en("\\grayA","\\textcolor{##f6f7f7}{#1}"),en("\\grayB","\\textcolor{##f0f1f2}{#1}"),en("\\grayC","\\textcolor{##e3e5e6}{#1}"),en("\\grayD","\\textcolor{##d6d8da}{#1}"),en("\\grayE","\\textcolor{##babec2}{#1}"),en("\\grayF","\\textcolor{##888d93}{#1}"),en("\\grayG","\\textcolor{##626569}{#1}"),en("\\grayH","\\textcolor{##3b3e40}{#1}"),en("\\grayI","\\textcolor{##21242c}{#1}"),en("\\kaBlue","\\textcolor{##314453}{#1}"),en("\\kaGreen","\\textcolor{##71B307}{#1}");const no={"^":!0,_:!0,"\\limits":!0,"\\nolimits":!0};class oo{constructor(e,t,r){this.settings=void 0,this.expansionCount=void 0,this.lexer=void 0,this.macros=void 0,this.stack=void 0,this.mode=void 0,this.settings=t,this.expansionCount=0,this.feed(e),this.macros=new _n($n,t.macros),this.mode=r,this.stack=[]}feed(e){this.lexer=new Wn(e,this.settings)}switchMode(e){this.mode=e}beginGroup(){this.macros.beginGroup()}endGroup(){this.macros.endGroup()}endGroups(){this.macros.endGroups()}future(){return 0===this.stack.length&&this.pushToken(this.lexer.lex()),this.stack[this.stack.length-1]}popToken(){return this.future(),this.stack.pop()}pushToken(e){this.stack.push(e)}pushTokens(e){for(const t of e)this.stack.push(t)}scanArgument(e){let t,r,n;if(e){if(this.consumeSpaces(),"["!==this.future().text)return null;t=this.popToken();var o=this.consumeArg(["]"]);n=o.tokens,r=o.end}else{var s=this.consumeArg();n=s.tokens,t=s.start,r=s.end}return this.pushToken(new rn("EOF",r.loc)),this.pushTokens(n),new rn("",tn.range(t,r))}consumeSpaces(){for(;;){if(" "!==this.future().text)break;this.stack.pop()}}consumeArg(e){const t=[],r=e&&e.length>0;r||this.consumeSpaces();const o=this.future();let s,i=0,l=0;do{if(s=this.popToken(),t.push(s),"{"===s.text)++i;else if("}"===s.text){if(--i,-1===i)throw new n("Extra }",s)}else if("EOF"===s.text)throw new n("Unexpected end of input in a macro argument, expected '"+(e&&r?e[l]:"}")+"'",s);if(e&&r)if((0===i||1===i&&"{"===e[l])&&s.text===e[l]){if(++l,l===e.length){t.splice(-l,l);break}}else l=0}while(0!==i||r);return"{"===o.text&&"}"===t[t.length-1].text&&(t.pop(),t.shift()),t.reverse(),{tokens:t,start:o,end:s}}consumeArgs(e,t){if(t){if(t.length!==e+1)throw new n("The length of delimiters doesn't match the number of args!");const r=t[0];for(let e=0;e<r.length;e++){const t=this.popToken();if(r[e]!==t.text)throw new n("Use of the macro doesn't match its definition",t)}}const r=[];for(let n=0;n<e;n++)r.push(this.consumeArg(t&&t[n+1]).tokens);return r}countExpansion(e){if(this.expansionCount+=e,this.expansionCount>this.settings.maxExpand)throw new n("Too many expansions: infinite loop or need to increase maxExpand setting")}expandOnce(e){const t=this.popToken(),r=t.text,o=t.noexpand?null:this._getExpansion(r);if(null==o||e&&o.unexpandable){if(e&&null==o&&"\\"===r[0]&&!this.isDefined(r))throw new n("Undefined control sequence: "+r);return this.pushToken(t),!1}this.countExpansion(1);let s=o.tokens;const i=this.consumeArgs(o.numArgs,o.delimiters);if(o.numArgs){const e=[];for(let t=s.length-1;t>=0;--t){let r=s[t];if("#"===r.text){if(0===t)throw new n("Incomplete placeholder at end of macro body",r);if(r=s[--t],"#"===r.text)e.push(r);else{if(!/^[1-9]$/.test(r.text))throw new n("Not a valid argument number",r);{const t=i[+r.text-1];if(void 0===t)throw new n("Not a valid argument number",r);for(let r=t.length-1;r>=0;--r)e.push(t[r])}}}else e.push(r)}s=e.reverse()}return this.pushTokens(s),s.length}expandAfterFuture(){return this.expandOnce(),this.future()}expandNextToken(){for(;;)if(!1===this.expandOnce()){const e=this.stack.pop();return e.treatAsRelax&&(e.text="\\relax"),e}}expandMacro(e){return this.macros.has(e)?this.expandTokens([new rn(e)]):void 0}expandTokens(e){const t=[],r=this.stack.length;for(this.pushTokens(e);this.stack.length>r;)if(!1===this.expandOnce(!0)){const e=this.stack.pop();e.treatAsRelax&&(e.noexpand=!1,e.treatAsRelax=!1),t.push(e)}return this.countExpansion(t.length),t}expandMacroAsText(e){const t=this.expandMacro(e);return t?t.map(e=>e.text).join(""):t}_getExpansion(e){const t=this.macros.get(e);if(null==t)return t;if(1===e.length){const t=this.lexer.catcodes[e];if(null!=t&&13!==t)return}const r="function"==typeof t?t(this):t;if("string"==typeof r){let e=0;if(r.includes("#")){const t=r.replace(/##/g,"");for(;t.includes("#"+(e+1));)++e}const t=new Wn(r,this.settings),n=[];let o=t.lex();for(;"EOF"!==o.text;)n.push(o),o=t.lex();n.reverse();return{tokens:n,numArgs:e}}return r}isDefined(e){return this.macros.has(e)||Object.prototype.hasOwnProperty.call(Vn,e)||Object.prototype.hasOwnProperty.call(ne.math,e)||Object.prototype.hasOwnProperty.call(ne.text,e)||Object.prototype.hasOwnProperty.call(no,e)}isExpandable(e){const t=this.macros.get(e);return null!=t?"string"==typeof t||"function"==typeof t||!t.unexpandable:Object.prototype.hasOwnProperty.call(Vn,e)&&!Vn[e].primitive}}const so=/^[\u208a\u208b\u208c\u208d\u208e\u2080\u2081\u2082\u2083\u2084\u2085\u2086\u2087\u2088\u2089\u2090\u2091\u2095\u1d62\u2c7c\u2096\u2097\u2098\u2099\u2092\u209a\u1d63\u209b\u209c\u1d64\u1d65\u2093\u1d66\u1d67\u1d68\u1d69\u1d6a]/,io=Object.freeze({"\u208a":"+","\u208b":"-","\u208c":"=","\u208d":"(","\u208e":")","\u2080":"0","\u2081":"1","\u2082":"2","\u2083":"3","\u2084":"4","\u2085":"5","\u2086":"6","\u2087":"7","\u2088":"8","\u2089":"9","\u2090":"a","\u2091":"e","\u2095":"h","\u1d62":"i","\u2c7c":"j","\u2096":"k","\u2097":"l","\u2098":"m","\u2099":"n","\u2092":"o","\u209a":"p","\u1d63":"r","\u209b":"s","\u209c":"t","\u1d64":"u","\u1d65":"v","\u2093":"x","\u1d66":"\u03b2","\u1d67":"\u03b3","\u1d68":"\u03c1","\u1d69":"\u03d5","\u1d6a":"\u03c7","\u207a":"+","\u207b":"-","\u207c":"=","\u207d":"(","\u207e":")","\u2070":"0","\xb9":"1","\xb2":"2","\xb3":"3","\u2074":"4","\u2075":"5","\u2076":"6","\u2077":"7","\u2078":"8","\u2079":"9","\u1d2c":"A","\u1d2e":"B","\u1d30":"D","\u1d31":"E","\u1d33":"G","\u1d34":"H","\u1d35":"I","\u1d36":"J","\u1d37":"K","\u1d38":"L","\u1d39":"M","\u1d3a":"N","\u1d3c":"O","\u1d3e":"P","\u1d3f":"R","\u1d40":"T","\u1d41":"U","\u2c7d":"V","\u1d42":"W","\u1d43":"a","\u1d47":"b","\u1d9c":"c","\u1d48":"d","\u1d49":"e","\u1da0":"f","\u1d4d":"g","\u02b0":"h","\u2071":"i","\u02b2":"j","\u1d4f":"k","\u02e1":"l","\u1d50":"m","\u207f":"n","\u1d52":"o","\u1d56":"p","\u02b3":"r","\u02e2":"s","\u1d57":"t","\u1d58":"u","\u1d5b":"v","\u02b7":"w","\u02e3":"x","\u02b8":"y","\u1dbb":"z","\u1d5d":"\u03b2","\u1d5e":"\u03b3","\u1d5f":"\u03b4","\u1d60":"\u03d5","\u1d61":"\u03c7","\u1dbf":"\u03b8"}),lo={"\u0301":{text:"\\'",math:"\\acute"},"\u0300":{text:"\\`",math:"\\grave"},"\u0308":{text:'\\"',math:"\\ddot"},"\u0303":{text:"\\~",math:"\\tilde"},"\u0304":{text:"\\=",math:"\\bar"},"\u0306":{text:"\\u",math:"\\breve"},"\u030c":{text:"\\v",math:"\\check"},"\u0302":{text:"\\^",math:"\\hat"},"\u0307":{text:"\\.",math:"\\dot"},"\u030a":{text:"\\r",math:"\\mathring"},"\u030b":{text:"\\H"},"\u0327":{text:"\\c"}},ao={"\xe1":"a\u0301","\xe0":"a\u0300","\xe4":"a\u0308","\u01df":"a\u0308\u0304","\xe3":"a\u0303","\u0101":"a\u0304","\u0103":"a\u0306","\u1eaf":"a\u0306\u0301","\u1eb1":"a\u0306\u0300","\u1eb5":"a\u0306\u0303","\u01ce":"a\u030c","\xe2":"a\u0302","\u1ea5":"a\u0302\u0301","\u1ea7":"a\u0302\u0300","\u1eab":"a\u0302\u0303","\u0227":"a\u0307","\u01e1":"a\u0307\u0304","\xe5":"a\u030a","\u01fb":"a\u030a\u0301","\u1e03":"b\u0307","\u0107":"c\u0301","\u1e09":"c\u0327\u0301","\u010d":"c\u030c","\u0109":"c\u0302","\u010b":"c\u0307","\xe7":"c\u0327","\u010f":"d\u030c","\u1e0b":"d\u0307","\u1e11":"d\u0327","\xe9":"e\u0301","\xe8":"e\u0300","\xeb":"e\u0308","\u1ebd":"e\u0303","\u0113":"e\u0304","\u1e17":"e\u0304\u0301","\u1e15":"e\u0304\u0300","\u0115":"e\u0306","\u1e1d":"e\u0327\u0306","\u011b":"e\u030c","\xea":"e\u0302","\u1ebf":"e\u0302\u0301","\u1ec1":"e\u0302\u0300","\u1ec5":"e\u0302\u0303","\u0117":"e\u0307","\u0229":"e\u0327","\u1e1f":"f\u0307","\u01f5":"g\u0301","\u1e21":"g\u0304","\u011f":"g\u0306","\u01e7":"g\u030c","\u011d":"g\u0302","\u0121":"g\u0307","\u0123":"g\u0327","\u1e27":"h\u0308","\u021f":"h\u030c","\u0125":"h\u0302","\u1e23":"h\u0307","\u1e29":"h\u0327","\xed":"i\u0301","\xec":"i\u0300","\xef":"i\u0308","\u1e2f":"i\u0308\u0301","\u0129":"i\u0303","\u012b":"i\u0304","\u012d":"i\u0306","\u01d0":"i\u030c","\xee":"i\u0302","\u01f0":"j\u030c","\u0135":"j\u0302","\u1e31":"k\u0301","\u01e9":"k\u030c","\u0137":"k\u0327","\u013a":"l\u0301","\u013e":"l\u030c","\u013c":"l\u0327","\u1e3f":"m\u0301","\u1e41":"m\u0307","\u0144":"n\u0301","\u01f9":"n\u0300","\xf1":"n\u0303","\u0148":"n\u030c","\u1e45":"n\u0307","\u0146":"n\u0327","\xf3":"o\u0301","\xf2":"o\u0300","\xf6":"o\u0308","\u022b":"o\u0308\u0304","\xf5":"o\u0303","\u1e4d":"o\u0303\u0301","\u1e4f":"o\u0303\u0308","\u022d":"o\u0303\u0304","\u014d":"o\u0304","\u1e53":"o\u0304\u0301","\u1e51":"o\u0304\u0300","\u014f":"o\u0306","\u01d2":"o\u030c","\xf4":"o\u0302","\u1ed1":"o\u0302\u0301","\u1ed3":"o\u0302\u0300","\u1ed7":"o\u0302\u0303","\u022f":"o\u0307","\u0231":"o\u0307\u0304","\u0151":"o\u030b","\u1e55":"p\u0301","\u1e57":"p\u0307","\u0155":"r\u0301","\u0159":"r\u030c","\u1e59":"r\u0307","\u0157":"r\u0327","\u015b":"s\u0301","\u1e65":"s\u0301\u0307","\u0161":"s\u030c","\u1e67":"s\u030c\u0307","\u015d":"s\u0302","\u1e61":"s\u0307","\u015f":"s\u0327","\u1e97":"t\u0308","\u0165":"t\u030c","\u1e6b":"t\u0307","\u0163":"t\u0327","\xfa":"u\u0301","\xf9":"u\u0300","\xfc":"u\u0308","\u01d8":"u\u0308\u0301","\u01dc":"u\u0308\u0300","\u01d6":"u\u0308\u0304","\u01da":"u\u0308\u030c","\u0169":"u\u0303","\u1e79":"u\u0303\u0301","\u016b":"u\u0304","\u1e7b":"u\u0304\u0308","\u016d":"u\u0306","\u01d4":"u\u030c","\xfb":"u\u0302","\u016f":"u\u030a","\u0171":"u\u030b","\u1e7d":"v\u0303","\u1e83":"w\u0301","\u1e81":"w\u0300","\u1e85":"w\u0308","\u0175":"w\u0302","\u1e87":"w\u0307","\u1e98":"w\u030a","\u1e8d":"x\u0308","\u1e8b":"x\u0307","\xfd":"y\u0301","\u1ef3":"y\u0300","\xff":"y\u0308","\u1ef9":"y\u0303","\u0233":"y\u0304","\u0177":"y\u0302","\u1e8f":"y\u0307","\u1e99":"y\u030a","\u017a":"z\u0301","\u017e":"z\u030c","\u1e91":"z\u0302","\u017c":"z\u0307","\xc1":"A\u0301","\xc0":"A\u0300","\xc4":"A\u0308","\u01de":"A\u0308\u0304","\xc3":"A\u0303","\u0100":"A\u0304","\u0102":"A\u0306","\u1eae":"A\u0306\u0301","\u1eb0":"A\u0306\u0300","\u1eb4":"A\u0306\u0303","\u01cd":"A\u030c","\xc2":"A\u0302","\u1ea4":"A\u0302\u0301","\u1ea6":"A\u0302\u0300","\u1eaa":"A\u0302\u0303","\u0226":"A\u0307","\u01e0":"A\u0307\u0304","\xc5":"A\u030a","\u01fa":"A\u030a\u0301","\u1e02":"B\u0307","\u0106":"C\u0301","\u1e08":"C\u0327\u0301","\u010c":"C\u030c","\u0108":"C\u0302","\u010a":"C\u0307","\xc7":"C\u0327","\u010e":"D\u030c","\u1e0a":"D\u0307","\u1e10":"D\u0327","\xc9":"E\u0301","\xc8":"E\u0300","\xcb":"E\u0308","\u1ebc":"E\u0303","\u0112":"E\u0304","\u1e16":"E\u0304\u0301","\u1e14":"E\u0304\u0300","\u0114":"E\u0306","\u1e1c":"E\u0327\u0306","\u011a":"E\u030c","\xca":"E\u0302","\u1ebe":"E\u0302\u0301","\u1ec0":"E\u0302\u0300","\u1ec4":"E\u0302\u0303","\u0116":"E\u0307","\u0228":"E\u0327","\u1e1e":"F\u0307","\u01f4":"G\u0301","\u1e20":"G\u0304","\u011e":"G\u0306","\u01e6":"G\u030c","\u011c":"G\u0302","\u0120":"G\u0307","\u0122":"G\u0327","\u1e26":"H\u0308","\u021e":"H\u030c","\u0124":"H\u0302","\u1e22":"H\u0307","\u1e28":"H\u0327","\xcd":"I\u0301","\xcc":"I\u0300","\xcf":"I\u0308","\u1e2e":"I\u0308\u0301","\u0128":"I\u0303","\u012a":"I\u0304","\u012c":"I\u0306","\u01cf":"I\u030c","\xce":"I\u0302","\u0130":"I\u0307","\u0134":"J\u0302","\u1e30":"K\u0301","\u01e8":"K\u030c","\u0136":"K\u0327","\u0139":"L\u0301","\u013d":"L\u030c","\u013b":"L\u0327","\u1e3e":"M\u0301","\u1e40":"M\u0307","\u0143":"N\u0301","\u01f8":"N\u0300","\xd1":"N\u0303","\u0147":"N\u030c","\u1e44":"N\u0307","\u0145":"N\u0327","\xd3":"O\u0301","\xd2":"O\u0300","\xd6":"O\u0308","\u022a":"O\u0308\u0304","\xd5":"O\u0303","\u1e4c":"O\u0303\u0301","\u1e4e":"O\u0303\u0308","\u022c":"O\u0303\u0304","\u014c":"O\u0304","\u1e52":"O\u0304\u0301","\u1e50":"O\u0304\u0300","\u014e":"O\u0306","\u01d1":"O\u030c","\xd4":"O\u0302","\u1ed0":"O\u0302\u0301","\u1ed2":"O\u0302\u0300","\u1ed6":"O\u0302\u0303","\u022e":"O\u0307","\u0230":"O\u0307\u0304","\u0150":"O\u030b","\u1e54":"P\u0301","\u1e56":"P\u0307","\u0154":"R\u0301","\u0158":"R\u030c","\u1e58":"R\u0307","\u0156":"R\u0327","\u015a":"S\u0301","\u1e64":"S\u0301\u0307","\u0160":"S\u030c","\u1e66":"S\u030c\u0307","\u015c":"S\u0302","\u1e60":"S\u0307","\u015e":"S\u0327","\u0164":"T\u030c","\u1e6a":"T\u0307","\u0162":"T\u0327","\xda":"U\u0301","\xd9":"U\u0300","\xdc":"U\u0308","\u01d7":"U\u0308\u0301","\u01db":"U\u0308\u0300","\u01d5":"U\u0308\u0304","\u01d9":"U\u0308\u030c","\u0168":"U\u0303","\u1e78":"U\u0303\u0301","\u016a":"U\u0304","\u1e7a":"U\u0304\u0308","\u016c":"U\u0306","\u01d3":"U\u030c","\xdb":"U\u0302","\u016e":"U\u030a","\u0170":"U\u030b","\u1e7c":"V\u0303","\u1e82":"W\u0301","\u1e80":"W\u0300","\u1e84":"W\u0308","\u0174":"W\u0302","\u1e86":"W\u0307","\u1e8c":"X\u0308","\u1e8a":"X\u0307","\xdd":"Y\u0301","\u1ef2":"Y\u0300","\u0178":"Y\u0308","\u1ef8":"Y\u0303","\u0232":"Y\u0304","\u0176":"Y\u0302","\u1e8e":"Y\u0307","\u0179":"Z\u0301","\u017d":"Z\u030c","\u1e90":"Z\u0302","\u017b":"Z\u0307","\u03ac":"\u03b1\u0301","\u1f70":"\u03b1\u0300","\u1fb1":"\u03b1\u0304","\u1fb0":"\u03b1\u0306","\u03ad":"\u03b5\u0301","\u1f72":"\u03b5\u0300","\u03ae":"\u03b7\u0301","\u1f74":"\u03b7\u0300","\u03af":"\u03b9\u0301","\u1f76":"\u03b9\u0300","\u03ca":"\u03b9\u0308","\u0390":"\u03b9\u0308\u0301","\u1fd2":"\u03b9\u0308\u0300","\u1fd1":"\u03b9\u0304","\u1fd0":"\u03b9\u0306","\u03cc":"\u03bf\u0301","\u1f78":"\u03bf\u0300","\u03cd":"\u03c5\u0301","\u1f7a":"\u03c5\u0300","\u03cb":"\u03c5\u0308","\u03b0":"\u03c5\u0308\u0301","\u1fe2":"\u03c5\u0308\u0300","\u1fe1":"\u03c5\u0304","\u1fe0":"\u03c5\u0306","\u03ce":"\u03c9\u0301","\u1f7c":"\u03c9\u0300","\u038e":"\u03a5\u0301","\u1fea":"\u03a5\u0300","\u03ab":"\u03a5\u0308","\u1fe9":"\u03a5\u0304","\u1fe8":"\u03a5\u0306","\u038f":"\u03a9\u0301","\u1ffa":"\u03a9\u0300"};class co{constructor(e,t){this.mode=void 0,this.gullet=void 0,this.settings=void 0,this.leftrightDepth=void 0,this.nextToken=void 0,this.mode="math",this.gullet=new oo(e,t,this.mode),this.settings=t,this.leftrightDepth=0,this.nextToken=null}expect(e,t){if(void 0===t&&(t=!0),this.fetch().text!==e)throw new n("Expected '"+e+"', got '"+this.fetch().text+"'",this.fetch());t&&this.consume()}consume(){this.nextToken=null}fetch(){return null==this.nextToken&&(this.nextToken=this.gullet.expandNextToken()),this.nextToken}switchMode(e){this.mode=e,this.gullet.switchMode(e)}parse(){this.settings.globalGroup||this.gullet.beginGroup(),this.settings.colorIsTextColor&&this.gullet.macros.set("\\color","\\textcolor");try{const e=this.parseExpression(!1);return this.expect("EOF"),this.settings.globalGroup||this.gullet.endGroup(),e}finally{this.gullet.endGroups()}}subparse(e){const t=this.nextToken;this.consume(),this.gullet.pushToken(new rn("}")),this.gullet.pushTokens(e);const r=this.parseExpression(!1);return this.expect("}"),this.nextToken=t,r}parseExpression(e,t){const r=[];for(;;){"math"===this.mode&&this.consumeSpaces();const n=this.fetch();if(co.endOfExpression.has(n.text))break;if(t&&n.text===t)break;if(e&&Vn[n.text]&&Vn[n.text].infix)break;const o=this.parseAtom(t);if(!o)break;"internal"!==o.type&&r.push(o)}return"text"===this.mode&&this.formLigatures(r),this.handleInfixNodes(r)}handleInfixNodes(e){let t,r=-1;for(let o=0;o<e.length;o++){const s=e[o];if("infix"===s.type){if(-1!==r)throw new n("only one infix operator per group",s.token);r=o,t=s.replaceWith}}if(-1!==r&&t){let n,o;const s=e.slice(0,r),i=e.slice(r+1);let l;return n=1===s.length&&"ordgroup"===s[0].type?s[0]:{type:"ordgroup",mode:this.mode,body:s},o=1===i.length&&"ordgroup"===i[0].type?i[0]:{type:"ordgroup",mode:this.mode,body:i},l="\\\\abovefrac"===t?this.callFunction(t,[n,e[r],o],[]):this.callFunction(t,[n,o],[]),[l]}return e}handleSupSubscript(e){const t=this.fetch(),r=t.text;let o;this.consume(),this.consumeSpaces();do{var s;o=this.parseGroup(e)}while("internal"===(null==(s=o)?void 0:s.type));if(!o)throw new n("Expected group after '"+r+"'",t);return o}formatUnsupportedCmd(e){const t=[];for(let r=0;r<e.length;r++)t.push({type:"textord",mode:"text",text:e[r]});const r={type:"text",mode:this.mode,body:t};return{type:"color",mode:this.mode,color:this.settings.errorColor,body:[r]}}parseAtom(e){const t=this.parseGroup("atom",e);if("internal"===(null==t?void 0:t.type))return t;if("text"===this.mode)return t;let r,o;for(;;){this.consumeSpaces();const e=this.fetch();if("\\limits"===e.text||"\\nolimits"===e.text){if(t&&"op"===t.type)t.limits="\\limits"===e.text,t.alwaysHandleSupSub=!0;else{if(!t||"operatorname"!==t.type)throw new n("Limit controls must follow a math operator",e);t.alwaysHandleSupSub&&(t.limits="\\limits"===e.text)}this.consume()}else if("^"===e.text){if(r)throw new n("Double superscript",e);r=this.handleSupSubscript("superscript")}else if("_"===e.text){if(o)throw new n("Double subscript",e);o=this.handleSupSubscript("subscript")}else if("'"===e.text){if(r)throw new n("Double superscript",e);const t={type:"textord",mode:this.mode,text:"\\prime"},o=[t];for(this.consume();"'"===this.fetch().text;)o.push(t),this.consume();"^"===this.fetch().text&&o.push(this.handleSupSubscript("superscript")),r={type:"ordgroup",mode:this.mode,body:o}}else{if(!io[e.text])break;{const t=so.test(e.text),n=[];for(n.push(new rn(io[e.text])),this.consume();;){const e=this.fetch().text;if(!io[e])break;if(so.test(e)!==t)break;n.unshift(new rn(io[e])),this.consume()}const s=this.subparse(n);t?o={type:"ordgroup",mode:"math",body:s}:r={type:"ordgroup",mode:"math",body:s}}}}return r&&o?{type:"supsub",mode:this.mode,base:t,sup:r,sub:o}:r?{type:"supsub",mode:this.mode,base:t,sup:r}:o?{type:"supsub",mode:this.mode,base:t,sub:o}:t}parseFunction(e,t){const r=this.fetch(),o=r.text,s=Vn[o];if(!s)return null;if(this.consume(),t&&"atom"!==t&&!s.allowedInArgument)throw new n("Got function '"+o+"' with no arguments"+(t?" as "+t:""),r);if("text"===this.mode&&!s.allowedInText)throw new n("Can't use function '"+o+"' in text mode",r);if("math"===this.mode&&!1===s.allowedInMath)throw new n("Can't use function '"+o+"' in math mode",r);const i=this.parseArguments(o,s),l=i.args,a=i.optArgs;return this.callFunction(o,l,a,r,e)}callFunction(e,t,r,o,s){const i={funcName:e,parser:this,token:o,breakOnTokenText:s},l=Vn[e];if(l&&l.handler)return l.handler(i,t,r);throw new n("No function handler for "+e)}parseArguments(e,t){var r;const o=null!=(r=t.numOptionalArgs)?r:0,s=t.numArgs+o;if(0===s)return{args:[],optArgs:[]};const i=[],l=[];for(let r=0;r<s;r++){var a;let s=null==(a=t.argTypes)?void 0:a[r];const c=r<o;("primitive"in t&&t.primitive&&null==s||"sqrt"===t.type&&1===r&&null==l[0])&&(s="primitive");const h=this.parseGroupOfType("argument to '"+e+"'",s,c);if(c)l.push(h);else{if(null==h)throw new n("Null argument, please report this as a bug");i.push(h)}}return{args:i,optArgs:l}}parseGroupOfType(e,t,r){switch(t){case"color":return this.parseColorGroup(r);case"size":return this.parseSizeGroup(r);case"url":return this.parseUrlGroup(r);case"math":case"text":return this.parseArgumentGroup(r,t);case"hbox":{const e=this.parseArgumentGroup(r,"text");return null!=e?{type:"styling",mode:e.mode,body:[e],style:"text",resetFont:!0}:null}case"raw":{this.gullet.consumeSpaces();const e=this.gullet.lexer.catcodes["%"];this.gullet.lexer.setCatcode("%",12);const t=this.parseStringGroup(r);return this.gullet.lexer.setCatcode("%",e),null!=t?{type:"raw",mode:"text",string:t.text}:null}case"primitive":{if(r)throw new n("A primitive argument cannot be optional");const t=this.parseGroup(e);if(null==t)throw new n("Expected group as "+e,this.fetch());return t}case"original":case void 0:return this.parseArgumentGroup(r);default:throw new n("Unknown group type as "+e,this.fetch())}}consumeSpaces(){for(;" "===this.fetch().text;)this.consume()}parseStringGroup(e){const t=this.gullet.scanArgument(e);if(null==t)return null;let r,n="";for(;"EOF"!==(r=this.fetch()).text;)n+=r.text,this.consume();return this.consume(),t.text=n,t}parseRegexGroup(e,t){const r=this.fetch();let o,s=r,i="";for(;"EOF"!==(o=this.fetch()).text&&e.test(i+o.text);)s=o,i+=s.text,this.consume();if(""===i)throw new n("Invalid "+t+": '"+r.text+"'",r);return r.range(s,i)}parseColorGroup(e){const t=this.parseStringGroup(e);if(null==t)return null;const r=/^(#[a-f0-9]{3,4}|#[a-f0-9]{6}|#[a-f0-9]{8}|[a-f0-9]{6}|[a-z]+)$/i.exec(t.text);if(!r)throw new n("Invalid color: '"+t.text+"'",t);let o=r[0];return/^[0-9a-f]{6}$/i.test(o)&&(o="#"+o),{type:"color-token",mode:this.mode,color:o}}parseSizeGroup(e){let t,r=!1;if(this.gullet.consumeSpaces(),t=e||"{"===this.gullet.future().text?this.parseStringGroup(e):this.parseRegexGroup(/^[-+]? *(?:$|\d+|\d+\.\d*|\.\d*) *[a-z]{0,2} *$/,"size"),!t)return null;e||0!==t.text.length||(t.text="0pt",r=!0);const o=/([-+]?) *(\d+(?:\.\d*)?|\.\d+) *([a-z]{2})/.exec(t.text);if(!o)throw new n("Invalid size: '"+t.text+"'",t);const s={number:+(o[1]+o[2]),unit:o[3]};if(!E(s))throw new n("Invalid unit: '"+s.unit+"'",t);return{type:"size",mode:this.mode,value:s,isBlank:r}}parseUrlGroup(e){const t=this.gullet.lexer.catcodes["%"],r=this.gullet.lexer.catcodes["~"];this.gullet.lexer.setCatcode("%",13),this.gullet.lexer.setCatcode("~",12);const n=this.parseStringGroup(e);if(this.gullet.lexer.setCatcode("%",t),this.gullet.lexer.setCatcode("~",r),null==n)return null;const o=n.text.replace(/\\([#$%&~_^{}])/g,"$1");return{type:"url",mode:this.mode,url:o}}parseArgumentGroup(e,t){const r=this.gullet.scanArgument(e);if(null==r)return null;const n=this.mode;t&&this.switchMode(t),this.gullet.beginGroup();const o=this.parseExpression(!1,"EOF");this.expect("EOF"),this.gullet.endGroup();const s={type:"ordgroup",mode:this.mode,loc:r.loc,body:o};return t&&this.switchMode(n),s}parseGroup(e,t){const r=this.fetch(),o=r.text;let s;if("{"===o||"\\begingroup"===o){this.consume();const e="{"===o?"}":"\\endgroup";this.gullet.beginGroup();const t=this.parseExpression(!1,e),n=this.fetch();this.expect(e),this.gullet.endGroup(),s={type:"ordgroup",mode:this.mode,loc:tn.range(r,n),body:t,semisimple:"\\begingroup"===o||void 0}}else if(s=this.parseFunction(t,e)||this.parseSymbol(),null==s&&"\\"===o[0]&&!Object.prototype.hasOwnProperty.call(no,o)){if(this.settings.throwOnError)throw new n("Undefined control sequence: "+o,r);s=this.formatUnsupportedCmd(o),this.consume()}return s}formLigatures(e){let t=e.length-1;for(let r=0;r<t;++r){const n=e[r];if("textord"!==n.type)continue;const o=n.text,s=e[r+1];if(s&&"textord"===s.type){if("-"===o&&"-"===s.text){const o=e[r+2];r+1<t&&o&&"textord"===o.type&&"-"===o.text?(e.splice(r,3,{type:"textord",mode:"text",loc:tn.range(n,o),text:"---"}),t-=2):(e.splice(r,2,{type:"textord",mode:"text",loc:tn.range(n,s),text:"--"}),t-=1)}"'"!==o&&"`"!==o||s.text!==o||(e.splice(r,2,{type:"textord",mode:"text",loc:tn.range(n,s),text:o+o}),t-=1)}}}parseSymbol(){const e=this.fetch();let t=e.text;if(/^\\verb[^a-zA-Z]/.test(t)){this.consume();let e=t.slice(5);const r="*"===e.charAt(0);if(r&&(e=e.slice(1)),e.length<2||e.charAt(0)!==e.slice(-1))throw new n("\\verb assertion failed --\n                    please report what input caused this bug");return e=e.slice(1,-1),{type:"verb",mode:"text",body:e,star:r}}Object.prototype.hasOwnProperty.call(ao,t[0])&&!ne[this.mode][t[0]]&&(this.settings.strict&&"math"===this.mode&&Fe({strict:this.settings.strict,errorCode:"unicodeTextInMathMode",errorMsg:'Accented Unicode text character "'+t[0]+'" used in math mode',report:!0,token:e}),t=ao[t[0]]+t.slice(1));const r=Yn.exec(t);let o;if(r&&(t=t.substring(0,r.index),"i"===t?t="\u0131":"j"===t&&(t="\u0237")),ne[this.mode][t]){this.settings.strict&&"math"===this.mode&&Me.includes(t)&&Fe({strict:this.settings.strict,errorCode:"unicodeTextInMathMode",errorMsg:'Latin-1/Unicode text character "'+t[0]+'" used in math mode',report:!0,token:e});const r=ne[this.mode][t].group,n=tn.range(e);let i;s=r,i=nr.has(s)?{type:"atom",mode:this.mode,family:r,loc:n,text:t}:{type:r,mode:this.mode,loc:n,text:t},o=i}else{if(!(t.charCodeAt(0)>=128))return null;this.settings.strict&&(T(t.charCodeAt(0))?"math"===this.mode&&Fe({strict:this.settings.strict,errorCode:"unicodeTextInMathMode",errorMsg:'Unicode text character "'+t[0]+'" used in math mode',report:!0,token:e}):Fe({strict:this.settings.strict,errorCode:"unknownSymbol",errorMsg:'Unrecognized Unicode character "'+t[0]+'" ('+t.charCodeAt(0)+")",report:!0,token:e})),o={type:"textord",mode:"text",loc:tn.range(e),text:t}}var s;if(this.consume(),r)for(let t=0;t<r[0].length;t++){const s=r[0][t];if(!lo[s])throw new n("Unknown accent ' "+s+"'",e);const i=lo[s][this.mode]||lo[s].text;if(!i)throw new n("Accent "+s+" unsupported in "+this.mode+" mode",e);o={type:"accent",mode:this.mode,loc:tn.range(e),label:i,isStretchy:!1,isShifty:!0,base:o}}return o}}co.endOfExpression=new Set(["}","\\endgroup","\\end","\\right","&"]);var ho=function(e,t){if(!("string"==typeof e||e instanceof String))throw new TypeError("KaTeX can only parse string typed expression");const r=new co(e,t);delete r.gullet.macros.current["\\df@tag"];let o=r.parse();if(delete r.gullet.macros.current["\\current@color"],delete r.gullet.macros.current["\\color"],r.gullet.macros.get("\\df@tag")){if(!t.displayMode)throw new n("\\tag works only in display equations");o=[{type:"tag",mode:"text",body:o,tag:r.subparse([new rn("\\df@tag")])}]}return o};let mo=function(e,t,r){t.textContent="";const n=po(e,r).toNode();t.appendChild(n)};"undefined"!=typeof document&&"CSS1Compat"!==document.compatMode&&("undefined"!=typeof console&&console.warn("Warning: KaTeX doesn't work in quirks mode. Make sure your website has a suitable doctype."),mo=function(){throw new n("KaTeX doesn't work in quirks mode.")});const uo=function(e,t,r){if(r.throwOnError||!(e instanceof n))throw e;const o=We(["katex-error"],[new W(t)]);return o.setAttribute("title",e.toString()),o.setAttribute("style","color:"+r.errorColor),o},po=function(e,t){const r=new g(t);try{const t=ho(e,r);return Kt(t,e,r)}catch(t){return uo(t,e,r)}};var go={version:"0.19.5",render:mo,renderToString:function(e,t){return po(e,t).toMarkup()},ParseError:n,SETTINGS_SCHEMA:u,__parse:function(e,t){const r=new g(t);return ho(e,r)},__renderToDomTree:po,__renderToHTMLTree:function(e,t){const r=new g(t);try{return function(e,t){const r=Ct(e,$t(t)),n=We(["katex"],[r]);return Zt(n,t)}(ho(e,r),r)}catch(t){return uo(t,e,r)}},__setFontMetrics:function(e,t){K[e]=t},__defineSymbol:oe,__defineFunction:ut,__defineMacro:en,__domTree:{Span:j,Anchor:U,SymbolNode:W,SvgNode:_,PathNode:$,LineNode:Z}};return t=t.default}()});
