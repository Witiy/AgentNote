'use strict';

// Cache only the public application shell. Inbox responses, credentials,
// arbitrary query strings and media never enter this cache.
const version = '0.10.0';
const shellName = 'agentnote.shell.' + version;
const assets = ['boot.js', 'core.js', 'style.css'].map(name => '/api/version?web=' + name + '&v=' + version);
const shell = ['/', ...assets];
self.addEventListener('install', (event) => event.waitUntil((async () => {
  try {
    const cache = await caches.open(shellName);
    // addAll consumes the bodies while fetching (large scripts must not
    // hold all HTTP/1.1 slots until the last response headers arrive).
    await cache.addAll(shell.map(path => new Request(path, {redirect:'error'})));
    const html = await (await cache.match('/')).text();
    if (!assets.every(path => html.includes(path.replace('&', '&amp;')))) {
      await caches.delete(shellName);
      throw new Error('Incomplete AgentNote release');
    }
  } catch (error) {
    // Do not replace a working shell during a partial rollout. First-time
    // installs can still receive pushes if local storage is unavailable.
    if (self.registration.active) throw error;
    try { await caches.delete(shellName); } catch {}
  }
  await self.skipWaiting();
})()));
self.addEventListener('activate', (event) => event.waitUntil((async () => {
  await self.clients.claim();
  try {
    for (const key of await caches.keys())
      if (key.startsWith('agentnote.shell.') && key !== shellName) await caches.delete(key);
  } catch {}
})()));
self.addEventListener('fetch', (event) => {
  const req = event.request;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin || req.method !== 'GET' || req.headers.has('authorization')) return;
  const key = url.pathname + url.search;
  if (!shell.includes(key) && key !== '/index.html') return;
  event.respondWith((async () => {
    try {
      const cache = await caches.open(shellName);
      const response = await cache.match(key === '/index.html' ? '/' : key);
      if (response) return response;
    } catch {}
    return fetch(req);
  })());
});
async function windowsForApp() {
  const list = await self.clients.matchAll({type:'window',includeUncontrolled:true});
  return list.filter(client => {
    const url = new URL(client.url);
    return url.origin === self.location.origin && ['/', '/index.html'].includes(url.pathname);
  });
}
async function receipt(id, state) {
  if (!id) return;
  for (const tab of await windowsForApp()) {
    try { tab.postMessage({type:'push_receipt', id, state}); } catch {}
  }
}
self.addEventListener('push', (event) => {
  let msg = {};
  try { msg = event.data.json() || {}; } catch {}
  const id = typeof msg.id === 'string' ? msg.id : '';
  event.waitUntil((async () => {
    await self.registration.showNotification(msg.title || 'AgentNote', {
      body: msg.body || '有新消息，请打开通知中心。',
      icon: '/icon-192.png',
      ...(id ? {tag:'agentnote.' + id, renotify:false} : {}),
      data: {id},
    });
    await receipt(id,'received');
  })());
});
function rankTab(tab, id) {
  return new Promise(resolve => {
    const {port1, port2} = new MessageChannel();
    const done = rank => {
      clearTimeout(limit);
      port1.close();
      resolve({tab,rank});
    };
    const limit = setTimeout(() => done(0), 420);
    port1.onmessage = e => done(Number(e.data?.rank) || 0);
    try { tab.postMessage({type:'agentnote-route', id}, [port2]); }
    catch { done(0); }
  });
}
self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const id = event.notification.data?.id || '';
  const dest = new URL('/', self.location.origin);
  if (id) dest.hash = encodeURIComponent(id);
  event.waitUntil((async () => {
    const tabs = await windowsForApp();
    const matches = await Promise.all(tabs.map(tab => rankTab(tab, id)));
    matches.sort((a,b) => b.rank - a.rank || Number(b.tab.focused) - Number(a.tab.focused));
    for (const {tab,rank} of matches) {
      if (rank <= 0) continue;
      try {
        await tab.focus();
        tab.postMessage({reload:true, id});
        if (id) tab.postMessage({type:'push_receipt', id, state:'clicked'});
        return;
      } catch {} // A tab may close while the notification is in flight.
    }
    // The fragment is not sent over HTTP. Keep it until the page can
    // authenticate the user and resolve the actual target.
    const opened = await self.clients.openWindow(dest.href);
    if (id && opened?.postMessage) opened.postMessage({type:'push_receipt',id,state:'clicked'});
  })());
});
