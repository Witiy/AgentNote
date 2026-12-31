'use strict';
self.addEventListener('install', (e) => e.waitUntil(self.skipWaiting()));
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));
self.addEventListener('push', (e) => {
  let msg = {};
  try {
    msg = e.data.json() || {};
  } catch {}
  e.waitUntil(
    self.registration.showNotification(msg.title || 'AgentNote', {
      body: msg.body || '有新消息，请打开通知中心。',
      icon: '/icon-192.png',
      data: { id: msg.id || '' },
    }),
  );
});
self.addEventListener('notificationclick', (e) => {
  e.notification.close();
  const dest = new URL('/', self.location.origin);
  if (e.notification.data?.id) dest.hash = encodeURIComponent(e.notification.data.id);
  e.waitUntil(
    (async () => {
      const list = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
      const windows = list.filter((c) => {
        const url = new URL(c.url);
        return url.origin === dest.origin && url.pathname === '/';
      });
      const app =
        windows.find((c) => c.focused) ||
        windows.find((c) => c.visibilityState === 'visible') ||
        windows[0];
      if (!app) return self.clients.openWindow(dest.href);
      try {
        await app.focus();
        app.postMessage({ reload: true, id: e.notification.data?.id || '' });
      } catch {
        // A desktop tab can close between matchAll() and focus().
        return self.clients.openWindow(dest.href);
      }
    })(),
  );
});
