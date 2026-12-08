// Minimal service worker so Android Chrome enables PWA installation.
// Never intercept navigations or /api/ calls so Cloudflare Access 302 login
// redirects and redirect:'manual' auth probes work natively in PWA mode.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));
self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  if (
    event.request.mode === 'navigate' ||
    url.origin !== self.location.origin ||
    url.pathname.startsWith('/api/')
  ) {
    return;
  }
  event.respondWith(fetch(event.request));
});
