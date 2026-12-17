// 앱 설치(홈 화면·바탕화면)용 최소 서비스 워커 — 캐시하지 않고 항상 서버의 최신 현황을 받는다.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', () => {});
