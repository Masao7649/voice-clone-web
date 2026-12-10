// Service worker cho Voice Clone (PWA).
// Cache sẵn khung app (trang chính, icon, manifest, script Tailwind) để mở
// app trên điện thoại nhanh và vẫn xem được giao diện khi mất mạng.
// Các lệnh gọi API (/clone, /speak, /transcript, /fix-text...) luôn đi mạng,
// không cache, vì cần key và dữ liệu mới.
const CACHE = "voice-clone-v1";
const SHELL = [
  "/",
  "/static/manifest.json",
  "/static/icon-180.png",
  "/static/icon-192.png",
  "/static/icon-512.png",
  "/static/icon-512-maskable.png",
  "https://cdn.tailwindcss.com",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE).then((cache) => cache.addAll(SHELL)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return; // chỉ cache GET, không cache POST (clone/đọc/sửa)
  const url = new URL(req.url);
  // API và file âm thanh luôn đi mạng.
  if (url.pathname.startsWith("/clone") || url.pathname.startsWith("/speak") ||
      url.pathname.startsWith("/transcript") || url.pathname.startsWith("/fix-text") ||
      url.pathname.startsWith("/product-data") || url.pathname.startsWith("/health")) {
    return;
  }
  event.respondWith(
    caches.match(req).then((cached) => {
      const net = fetch(req).then((res) => {
        if (res && res.status === 200) {
          const copy = res.clone();
          caches.open(CACHE).then((cache) => cache.put(req, copy));
        }
        return res;
      }).catch(() => cached);
      // Có cache thì hiện ngay, đồng thời cập nhật nền; chưa có thì chờ mạng.
      return cached || net;
    })
  );
});
