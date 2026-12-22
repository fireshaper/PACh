// PACh's service worker. It does one thing: when the browser's push service knocks, it asks this
// PACh what there is to show, and shows it. The knock itself carries no words. Nothing is cached:
// the page is always fetched fresh.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));

async function show() {
  let notes = [];
  try {
    const sub = await self.registration.pushManager.getSubscription();
    if (sub) {
      const response = await fetch('api/push/pending', { method: 'POST',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ endpoint: sub.endpoint }) });
      if (response.ok) notes = (await response.json()).notes || [];
    }
  } catch { /* PACh out of reach, or this browser signed out: say that something is waiting */ }
  if (!notes.length) {
    // Another knock already showed it. A browser that is woken and shows nothing takes the
    // permission away after a few times, so something is shown unless something already is.
    if ((await self.registration.getNotifications()).length) return;
    notes = [{ title: 'PACh', body: 'Something new is waiting for you.', where: '' }];
  }
  for (const note of notes) {
    await self.registration.showNotification(note.title, { body: note.body, tag: note.tag || undefined,
      renotify: Boolean(note.tag),        // a second message from someone sounds again; it takes the first one's place
      icon: 'icon-192.png', badge: 'icon-192.png', data: { where: note.where || '' } });
  }
}

self.addEventListener('push', (event) => event.waitUntil(show()));

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const where = (event.notification.data || {}).where || '';
  const url = new URL(where ? `./#${where}` : './', self.registration.scope).href;
  event.waitUntil((async () => {
    const open = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const page = open.find((c) => c.url.startsWith(self.registration.scope));
    if (page) {
      try { await page.navigate(url); } catch { /* it stays where it was */ }
      return page.focus();
    }
    return self.clients.openWindow(url);
  })());
});
