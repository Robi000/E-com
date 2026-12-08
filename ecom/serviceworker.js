const assetsCache = `tulu-shell-${CONFIG.version}`;
const publicMenusCache = "tulu-public-menus-v1";
const preferenceCache = "tulu-offline-preferences-v1";
const preferenceKey = "/offline/?preference=language";
const canonicalMenu = /^\/shop\/[1-9][0-9]*\/$/;
const snapshotPath = /^\/shop\/([1-9][0-9]*)\/offline\/$/;
const assets = new Set([...CONFIG.assets, ...Object.values(CONFIG.shells)]);
let menuWrites = Promise.resolve();

self.addEventListener("install", (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(assetsCache);
    // Build the public shell from anonymous requests so it stays safe to replay.
    await cache.addAll([...assets].map((url) => new Request(url, { credentials: "omit", cache: "reload" })));
    await self.skipWaiting();
  })());
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    for (const key of await caches.keys()) {
      if (key.startsWith("tulu-shell-") && key !== assetsCache) await caches.delete(key);
    }
    await self.clients.claim();
  })());
});

async function storeMenu(url, shop) {
  try {
    const response = await fetch(url, { credentials: "omit", cache: "no-store", redirect: "error" });
    if (response.status === 404) {
      const cache = await caches.open(publicMenusCache);
      await cache.delete(`/shop/${shop}/`);
      return;
    }
    if (!response.ok || response.headers.get("X-Tulu-Public-Menu") !== "1") return;
    const cache = await caches.open(publicMenusCache);
    const key = `/shop/${shop}/`;
    await cache.delete(key);
    await cache.put(key, response);
    const keys = await cache.keys();
    for (const stale of keys.slice(0, Math.max(0, keys.length - 12))) await cache.delete(stale);
  } catch {
    // A failed refresh leaves the last successfully saved menu available.
  }
}

self.addEventListener("message", (event) => {
  const { type, url, language } = event.data || {};
  if (type === "language" && Object.hasOwn(CONFIG.shells, language)) {
    event.waitUntil(caches.open(preferenceCache).then((cache) => cache.put(preferenceKey, new Response(language))));
  } else if (type === "save-public-menu" && typeof url === "string") {
    const snapshot = new URL(url, self.location.origin);
    const shop = snapshot.pathname.match(snapshotPath)?.[1];
    if (snapshot.origin !== self.location.origin || !shop || !Object.hasOwn(CONFIG.shells, snapshot.searchParams.get("lang"))) return;
    menuWrites = menuWrites.then(() => storeMenu(snapshot, shop));
    event.waitUntil(menuWrites);
  }
});

async function navigate(request, url) {
  try {
    return await fetch(request);
  } catch {
    if (canonicalMenu.test(url.pathname)) {
      const cache = await caches.open(publicMenusCache);
      const snapshot = await cache.match(url.pathname);
      if (snapshot) return snapshot;
    }
    const preference = await caches.open(preferenceCache);
    const requestedLanguage = url.pathname === "/offline/" ? url.searchParams.get("lang") : null;
    const language = requestedLanguage || await (await preference.match(preferenceKey))?.text();
    const shell = await caches.open(assetsCache);
    return await shell.match(language === "am" ? CONFIG.shells.am : CONFIG.shells.en) || Response.error();
  }
}

self.addEventListener("fetch", (event) => {
  const { request } = event;
  const url = new URL(request.url);
  if (request.method !== "GET" || url.origin !== self.location.origin) return;
  if (request.mode === "navigate") {
    event.respondWith(navigate(request, url));
  } else if (assets.has(url.pathname + url.search)) {
    event.respondWith(caches.open(assetsCache).then(async (cache) => await cache.match(request) || fetch(request)));
  }
});
