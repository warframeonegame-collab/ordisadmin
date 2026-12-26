// Service Worker для Web Push-уведомлений о прибытии Баро Ки'Тира.

self.addEventListener('install', () => {
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('push', (event) => {
  let payload = {};
  try {
    payload = event.data ? event.data.json() : {};
  } catch (e) {
    payload = { body: event.data ? event.data.text() : '' };
  }
  const title = payload.title || "Баро Ки'Тир";
  const options = {
    body: payload.body || '',
    icon: '/static/img/icon-192.png',
    badge: '/static/img/icon-192.png',
    tag: payload.tag || 'baro',
    renotify: false,
    requireInteraction: true,
    data: { url: payload.url || '/timers' },
  };
  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const url = (event.notification.data && event.notification.data.url) || '/timers';
  event.waitUntil((async () => {
    const allClients = await self.clients.matchAll({
      type: 'window', includeUncontrolled: true,
    });
    for (const client of allClients) {
      if ('focus' in client) {
        try { await client.navigate(url); } catch (e) {}
        return client.focus();
      }
    }
    if (self.clients.openWindow) return self.clients.openWindow(url);
  })());
});
