/* 钱币博物馆 PWA Service Worker
 * 策略：静态资源缓存优先（加速）、页面网络优先（保证拿到新版本）、
 *       /api/ 与 /media/ 一律走网络（数据实时、隐私不外泄）。
 * 每次发布改 CACHE 版本号，旧缓存自动清理。
 */
const CACHE = 'qianbi-v0.10.1';
const SHELL = [
  '/static/app.css?v=0.10.1',
  '/icon-192.png', '/icon-512.png',
  '/manifest.webmanifest'
];

self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', e => {
  e.waitUntil(
    caches.keys().then(keys => Promise.all(
      keys.filter(k => k !== CACHE).map(k => caches.delete(k))
    )).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;             // 写操作不拦截
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;  // 跨域不缓存

  // 数据接口与照片：始终走网络，避免拿到过期数据或缓存敏感信息
  if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/media/')
      || url.pathname === '/sw.js' || url.pathname === '/manifest.webmanifest') {
    return;
  }

  // 页面导航：网络优先，断网时回退到已缓存页面
  if (req.mode === 'navigate') {
    e.respondWith(
      fetch(req).then(res => {
        const copy = res.clone();
        caches.open(CACHE).then(c => c.put(req, copy)).catch(() => {});
        return res;
      }).catch(() => caches.match(req).then(r => r || caches.match('/dashboard')))
    );
    return;
  }

  // 静态资源：缓存优先
  e.respondWith(
    caches.match(req).then(hit => hit || fetch(req).then(res => {
      if (res.ok) {
        const copy = res.clone();
        caches.open(CACHE).then(c => c.put(req, copy)).catch(() => {});
      }
      return res;
    }))
  );
});
