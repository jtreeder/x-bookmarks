// One-time full-history capture of your X bookmarks.
//
// Usage: open https://x.com/i/bookmarks while signed in, open DevTools console,
// paste this whole file, press Enter. It scrolls to the bottom of your
// bookmarks, records the raw responses the page itself fetches (no extra API
// calls, no credentials leave the page), then downloads a JSON file. Upload
// that file at https://<your-xbm-host>/import.
//
// The first ~20 bookmarks were loaded before the hook existed; that's fine,
// the official API sync covers your newest ~800.
//
// Controls (in the console): __xbm.stop()  -> stop scrolling and save now
//                            __xbm.save()  -> save what's captured so far
(() => {
  if (window.__xbm) { console.warn("[xbm] already running; use __xbm.save() or __xbm.stop()"); return; }
  if (!location.pathname.startsWith("/i/bookmarks")) { console.error("[xbm] open https://x.com/i/bookmarks first"); return; }

  const responses = [];
  const ids = new Set();
  const isBookmarks = (u) => /\/graphql\/[^/]+\/Bookmarks(\?|$)/.test(String(u || ""));
  const record = (json) => {
    responses.push(json);
    JSON.stringify(json).replace(/"entryId":"tweet-(\d+)"/g, (m, id) => (ids.add(id), m));
  };

  const origFetch = window.fetch;
  window.fetch = async function (...args) {
    const res = await origFetch.apply(this, args);
    try {
      const u = args[0] && args[0].url ? args[0].url : args[0];
      if (isBookmarks(u)) res.clone().json().then(record).catch(() => {});
    } catch (_) {}
    return res;
  };
  const origOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (m, u, ...rest) { this.__xbm = isBookmarks(u); return origOpen.call(this, m, u, ...rest); };
  const origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.send = function (...a) {
    if (this.__xbm) this.addEventListener("load", () => { try { record(JSON.parse(this.responseText)); } catch (_) {} });
    return origSend.apply(this, a);
  };

  const badge = document.createElement("div");
  badge.style.cssText = "position:fixed;z-index:99999;right:16px;bottom:16px;padding:10px 14px;border-radius:10px;" +
    "background:#111;color:#fff;font:14px system-ui;box-shadow:0 4px 16px rgba(0,0,0,.4)";
  document.body.appendChild(badge);
  const show = (t) => { badge.textContent = "[xbm] " + t; };

  let stopped = false;
  const save = () => {
    const blob = new Blob([JSON.stringify({ xbm_capture: 1, captured_at: new Date().toISOString(), count: ids.size, responses })],
      { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `x-bookmarks-capture-${new Date().toISOString().slice(0, 10)}.json`;
    document.body.appendChild(a); a.click(); a.remove();
    show(`saved ${ids.size} bookmarks to ${a.download}`);
    console.log(`[xbm] saved ${ids.size} bookmarks`);
  };
  window.__xbm = { save, stop: () => { stopped = true; }, get count() { return ids.size; } };

  (async () => {
    const STALL_MS = 90_000;  // X throttles; wait this long without growth before concluding we're done
    let last = -1, lastGrowth = Date.now();
    while (!stopped) {
      window.scrollTo(0, document.documentElement.scrollHeight);
      await new Promise((r) => setTimeout(r, 1500 + Math.random() * 1500));
      if (ids.size !== last) { last = ids.size; lastGrowth = Date.now(); }
      const idle = Math.round((Date.now() - lastGrowth) / 1000);
      show(`${ids.size} captured${idle > 5 ? ` (waiting ${idle}s for more…)` : ""}`);
      if (Date.now() - lastGrowth > STALL_MS) break;
    }
    save();
  })();
})();
