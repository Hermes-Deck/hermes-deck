"use strict";
var i18nText = typeof module === "object" && module.exports ? require("./i18n").t : window.DeckI18n.t;
// Images and files the user sent, and pictures and videos the agent offered, drawn in the Hermes chat view,
// window.DeckMediaPreview.create(ctx).
// Hermes stores an attachment as `@image:<path>` / `@file:<path>` lines under the caption; main (media-refs.js) takes
// those lines out of the text and the history carries `m.media = [{kind, name, ref}]`: an opaque ref and a name,
// never a host path. Here:
//   - an image becomes a thumbnail (max 240 px, aspect kept) that loads when it scrolls near the view, is kept in a
//     byte-capped in-memory cache, and opens a lightbox (Esc / backdrop / X close, Save uses the download flow);
//   - an image the host refuses, has lost or that is too big for a preview is a neutral chip with the file name;
//   - any other file is the existing file chip (hermes-files.js).
// The CSP allows data: for images but not blob:, so the cache holds data: URLs and nothing needs revoking: an evicted
// entry simply drops its string.
// A picture or a video in an ASSISTANT message (hermes-files.js decides which of its file refs are media) uses the
// same thumbnail and lightbox, and for a video an inline player: the whole clip is read once (bounded in main), held
// as a blob: URL (the CSP allows blob: for media) and revoked when it leaves the small player cache. A short clip
// loads by itself and shows its first frame; a longer one waits for a click.
(() => {
  const VIDEO_AUTO = 24 * 1024 * 1024; // a clip up to this size loads without a click
  const VIDEO_KEEP = 6; // loaded clips kept (each is the whole file in memory)
  const VIDEO_KEEP_BYTES = 256 * 1024 * 1024;
  const CACHE_BYTES = 48 * 1024 * 1024; // data: URL characters kept across all thumbnails
  const CACHE_ENTRIES = 160;
  const MAX_LOADS = 3; // image reads running at once (each is a few host calls)
  const MAX_OBSERVED = 64;

  /** Insertion-ordered LRU with a byte cap; failures count as entries without bytes. */
  function createCache({ maxBytes = CACHE_BYTES, maxEntries = CACHE_ENTRIES } = {}) {
    const map = new Map();
    let total = 0;
    return {
      get(key) {
        const e = map.get(key);
        if (e) {
          map.delete(key);
          map.set(key, e);
        }
        return e;
      },
      set(key, entry) {
        const old = map.get(key);
        if (old) total -= old.bytes || 0;
        map.delete(key);
        map.set(key, entry);
        total += entry.bytes || 0;
        while ((total > maxBytes || map.size > maxEntries) && map.size > 1) {
          const [oldest, e] = map.entries().next().value;
          map.delete(oldest);
          total -= e.bytes || 0;
        }
      },
      delete(key) {
        const e = map.get(key);
        if (e) total -= e.bytes || 0;
        map.delete(key);
      },
      get bytes() {
        return total;
      },
      get size() {
        return map.size;
      },
    };
  }

  /**
   * Whether a click at (x, y) landed on the picture itself. The lightbox <img> fills its whole stage and fits the
   * picture inside with object-fit: contain, so the element is larger than what is drawn: the bands beside or above
   * a picture belong to the element but are "outside the picture" to the eye. `rect`: the element's box; `natural`:
   * the picture's own size (unknown while loading: then the whole element counts).
   */
  function insidePicture(rect, natural, x, y) {
    if (!rect || !(rect.width > 0) || !(rect.height > 0)) return false;
    if (x < rect.left || y < rect.top || x > rect.left + rect.width || y > rect.top + rect.height) return false;
    const nw = natural && natural.width, nh = natural && natural.height;
    if (!(nw > 0) || !(nh > 0)) return true;
    const scale = Math.min(rect.width / nw, rect.height / nh);
    const w = nw * scale, hh = nh * scale;
    const left = rect.left + (rect.width - w) / 2, top = rect.top + (rect.height - hh) / 2;
    return x >= left && x <= left + w && y >= top && y <= top + hh;
  }

  /** A click in the lightbox `root` that should close it: anywhere but the picture itself and the controls. */
  function closesLightbox(e, img) {
    const t = e && e.target;
    if (!t) return false;
    if (typeof t.closest === "function" && t.closest("button, a, video")) return false;
    if (t !== img) return true;
    const rect = typeof img.getBoundingClientRect === "function" ? img.getBoundingClientRect() : null;
    return !insidePicture(rect, { width: img.naturalWidth, height: img.naturalHeight }, e.clientX, e.clientY);
  }

  function create(ctx) {
    const { h, deck, mark, cleanErr, HF } = ctx;
    const doc = ctx.document || (typeof document !== "undefined" ? document : null);
    const cache = ctx.cache || createCache();
    const inflight = new Set();
    const queue = [];
    const observed = new Set();
    let active = 0;
    let seq = 0;
    let lb = null;
    const redraw = () => mark("msgs", true);

    const io =
      typeof IntersectionObserver === "function"
        ? new IntersectionObserver(
            (entries) => {
              for (const e of entries) {
                if (!e.isIntersecting) continue;
                io.unobserve(e.target);
                observed.delete(e.target);
                const job = e.target.__mediaJob;
                if (job) request(job.key, job.where, job.a);
              }
            },
            { root: null, rootMargin: "300px 0px" }
          )
        : null;

    function sweep() {
      if (!io || observed.size <= MAX_OBSERVED) return;
      for (const el of observed) {
        if (el.isConnected === false) {
          io.unobserve(el);
          observed.delete(el);
        }
      }
    }

    function pump() {
      while (active < MAX_LOADS && queue.length) {
        const job = queue.shift();
        active++;
        deck.bridge.file
          .image(job.where.sid, job.a.ref, { profile: job.where.profile })
          .then((r) => {
            if (r && r.ok && typeof r.url === "string" && r.url.startsWith("data:image/")) cache.set(job.key, { state: "ok", url: r.url, bytes: r.url.length, mime: r.mime });
            else cache.set(job.key, { state: "fail", reason: r && r.reason === "too-big" ? "too-big" : r && r.reason === "not-image" ? "not-image" : "unavailable", bytes: 0 });
          })
          .catch(() => cache.set(job.key, { state: "fail", reason: "unavailable", bytes: 0 }))
          .finally(() => {
            active--;
            inflight.delete(job.key);
            redraw();
            pump();
          });
      }
    }

    function request(key, where, a) {
      if (inflight.has(key) || cache.get(key)) return;
      inflight.add(key);
      queue.push({ key, where, a });
      pump();
    }

    // ------------------------------------------------------------------ lightbox (the shared .lightbox styles)
    function closeLightbox() {
      if (!lb) return;
      lb.root.remove();
      const back = lb.back;
      lb = null;
      if (back && back.isConnected && typeof back.focus === "function") back.focus();
    }

    /** `item`: {name, url, save?: () => Promise<{name}>}. */
    function openLightbox(item) {
      closeLightbox();
      const back = doc.activeElement;
      const status = h("span", { class: "lb-status", role: "status" });
      const close = h("button", { class: "lb-x", type: "button", "aria-label": i18nText("media.close"), title: i18nText("media.close"), onclick: () => closeLightbox() }, "✕");
      let saving = false;
      const save = item.save
        ? h(
            "button",
            {
              class: "btn small",
              type: "button",
              onclick: async () => {
                if (saving) return;
                saving = true;
                save.disabled = true;
                status.textContent = i18nText("media.saving");
                try {
                  const r = await item.save();
                  status.textContent = r && r.name ? i18nText("download.saved", { name: r.name }) : "";
                } catch (e) {
                  status.textContent = cleanErr(e);
                } finally {
                  saving = false;
                  save.disabled = false;
                }
              },
            },
            i18nText("media.save")
          )
        : null;
      const img = h("img", { class: "lb-img", alt: item.name, draggable: "false", src: item.url });
      const stage = h("div", { class: "lb-stage" }, img);
      // Save sits right above the picture's name; a click anywhere but the picture and the controls closes, like X
      const root = h(
        "div",
        { class: "lightbox", role: "dialog", "aria-modal": "true", "aria-label": i18nText("media.lightbox", { name: item.name }) },
        h("div", { class: "lb-bar" }, close),
        stage,
        h("div", { class: "lb-foot" }, save ? h("div", { class: "lb-actions" }, save, status) : null, h("p", { class: "lb-cap" }, item.name))
      );
      root.addEventListener("click", (e) => {
        if (closesLightbox(e, img)) closeLightbox();
      });
      root.addEventListener("keydown", (e) => {
        if (e.key === "Escape") {
          e.preventDefault();
          e.stopPropagation();
          closeLightbox();
        } else if (e.key === "Tab") {
          e.preventDefault();
          const f = [close, save].filter(Boolean);
          f[(f.indexOf(doc.activeElement) + (e.shiftKey ? f.length - 1 : 1)) % f.length].focus();
        }
      });
      doc.body.appendChild(root);
      lb = { root, back };
      close.focus();
      return root;
    }

    // ------------------------------------------------------------------ pieces
    const thumbButton = (name, url, onOpen, many) =>
      h(
        "button",
        { class: `mthumb${many ? " many" : ""}`, type: "button", "aria-label": i18nText("media.open", { name }), title: name, onclick: onOpen },
        h("img", { class: "mthumb-img", src: url, alt: "", draggable: "false", decoding: "async" })
      );

    const neutralChip = (a, text, retry) =>
      h(
        "div",
        { class: "mchip", role: "group", "aria-label": `${text}: ${a.name}`, dataset: { ref: a.ref || "" } },
        h("span", { class: "mchip-ico", "aria-hidden": "true" }, "▣"),
        h("span", { class: "mchip-text" }, h("span", { class: "mchip-title" }, text), h("span", { class: "mchip-name", title: a.name }, a.name)),
        retry ? h("button", { class: "btn small", type: "button", onclick: retry }, i18nText("media.retry")) : null
      );

    /** `fallback(reason)`: what a picture that cannot be shown becomes instead of the neutral chip (assistant files). */
    function imageTile(a, where, many, fallback) {
      if (!a.ref) return neutralChip(a, i18nText("media.unavailable"));
      const key = `${where.sid}:${a.ref}`;
      const e = cache.get(key);
      if (e && e.state === "fail" && fallback) return fallback(e.reason);
      if (e && e.state === "ok") {
        const save = async () => {
          const ticket = `dl-${Date.now().toString(36)}-${++seq}`;
          const r = await deck.bridge.file.download(where.sid, a.ref, { ticket, profile: where.profile });
          return r && r.status === "done" ? { name: r.name } : null;
        };
        return thumbButton(a.name, e.url, () => openLightbox({ name: a.name, url: e.url, save }), many);
      }
      if (e && e.state === "fail") {
        if (e.reason === "too-big" && HF) return HF.chip({ ref: a.ref, name: a.name }, where); // a download chip instead
        return neutralChip(a, i18nText(e.reason === "not-image" ? "media.notImage" : "media.unavailable"), () => {
          cache.delete(key);
          redraw();
        });
      }
      const ph = h("div", { class: `mthumb-ph${many ? " many" : ""}`, role: "img", "aria-label": `${i18nText("media.loading")}: ${a.name}`, dataset: { ref: a.ref } });
      if (io) {
        ph.__mediaJob = { key, where, a };
        observed.add(ph);
        io.observe(ph);
        sweep();
      } else {
        request(key, where, a);
      }
      return ph;
    }

    // ------------------------------------------------------------------ video (files the agent offered)
    const videos = new Map(); // key -> {state: "loading" | "ok" | "fail" | "idle", url, bytes, received, size, ticket}
    let videoLoading = false;
    const videoQueue = [];
    const makeUrl = ctx.createObjectURL || ((bytes, mime) => URL.createObjectURL(new Blob([bytes], { type: mime })));
    const dropUrl = ctx.revokeObjectURL || ((url) => URL.revokeObjectURL(url));

    /** Past the cap the oldest loaded clips give their memory back and become click-to-load cards again. */
    function trimVideos() {
      const loaded = [...videos].filter(([, v]) => v.state === "ok");
      let total = loaded.reduce((n, [, v]) => n + v.bytes, 0);
      while (loaded.length > 1 && (loaded.length > VIDEO_KEEP || total > VIDEO_KEEP_BYTES)) {
        const [key, v] = loaded.shift();
        dropUrl(v.url);
        videos.set(key, { state: "idle" });
        total -= v.bytes;
      }
    }

    function pumpVideo() {
      if (videoLoading || !videoQueue.length) return;
      const job = videoQueue.shift();
      videoLoading = true;
      deck.bridge.file
        .video(job.where.sid, job.a.ref, { profile: job.where.profile, ticket: job.v.ticket })
        .then((r) => {
          if (r && r.ok && r.bytes && r.bytes.byteLength && typeof r.mime === "string" && r.mime.startsWith("video/")) {
            videos.delete(job.key); // newest last
            videos.set(job.key, { state: "ok", url: makeUrl(r.bytes, r.mime), bytes: r.bytes.byteLength });
            trimVideos();
          } else videos.set(job.key, { state: "fail", reason: (r && r.reason) || "unavailable" });
        })
        .catch(() => videos.set(job.key, { state: "fail", reason: "unavailable" }))
        .finally(() => {
          videoLoading = false;
          redraw();
          pumpVideo();
        });
    }

    function loadVideo(key, where, a) {
      const have = videos.get(key);
      if (have && have.state !== "idle") return;
      const v = { state: "loading", received: 0, size: 0, ticket: `vd-${Date.now().toString(36)}-${++seq}` };
      videos.set(key, v);
      videoQueue.push({ key, where, a, v });
      pumpVideo();
    }

    if (deck.bridge.file.onEvent) {
      deck.bridge.file.onEvent((m) => {
        if (!m || m.t !== "progress" || typeof m.ticket !== "string" || !m.ticket.startsWith("vd-")) return;
        for (const v of videos.values()) {
          if (v.state === "loading" && v.ticket === m.ticket) {
            v.received = m.received;
            v.size = m.size;
            redraw();
            break;
          }
        }
      });
    }

    /**
     * The player of a video the agent offered, or null when it cannot play here (not a video, too big, refused): the
     * caller then draws only its file chip. `a`: {ref, name, size} (size as the host reported it, 0 when unknown).
     */
    function videoTile(a, where) {
      if (!a.ref || typeof deck.bridge.file.video !== "function") return null;
      const key = `${where.sid}:${a.ref}`;
      let v = videos.get(key);
      if (!v && a.size > 0 && a.size <= VIDEO_AUTO) {
        loadVideo(key, where, a);
        v = videos.get(key);
      }
      if (v && v.state === "fail") return null;
      if (v && v.state === "ok") {
        return h("video", { class: "mvideo-el", controls: "", preload: "metadata", playsinline: "", src: v.url, "aria-label": i18nText("media.video", { name: a.name }) });
      }
      if (v && v.state === "loading") {
        const pct = v.size ? Math.min(100, Math.round((v.received / v.size) * 100)) : 0;
        return h("div", { class: "mvideo-ph", role: "status" }, h("span", { class: "mvideo-ph-text" }, v.size ? i18nText("media.videoLoadingPct", { pct: String(pct) }) : i18nText("media.videoLoading")));
      }
      return h(
        "button",
        { class: "mvideo-ph mvideo-load", type: "button", "aria-label": i18nText("media.videoLoad", { name: a.name }), onclick: () => { loadVideo(key, where, a); redraw(); } },
        h("span", { class: "mvideo-play", "aria-hidden": "true" }, "▶"),
        h("span", { class: "mvideo-ph-text" }, i18nText("media.videoPlay"))
      );
    }

    /** The attachments of one stored user message, or null. `where`: {sid, profile}. */
    function strip(m, where) {
      if (!m || m.role !== "user" || !Array.isArray(m.media) || !m.media.length) return null;
      const images = m.media.filter((a) => a.kind === "image");
      const many = images.length > 1;
      const kids = m.media.map((a) => {
        if (a.kind === "image") return imageTile(a, where, many);
        if (!a.ref) return neutralChip(a, i18nText("media.fileUnavailable"));
        return HF ? HF.chip({ ref: a.ref, name: a.name }, where) : neutralChip(a, i18nText("media.unavailable"));
      });
      return h("div", { class: "mmedia", dataset: { count: String(m.media.length) } }, ...kids);
    }

    /** The thumbnails of a just-sent message, from the tray's own previews (until the stored row replaces it). */
    function echo(previews, names) {
      const list = (previews || []).map((url, i) => ({ url, name: (names && names[i]) || "" })).filter((x) => typeof x.url === "string" && x.url.startsWith("data:image/"));
      if (!list.length) return null;
      const many = list.length > 1;
      return h("div", { class: "mmedia", dataset: { count: String(list.length), echo: "1" } }, ...list.map((x) => thumbButton(x.name || i18nText("media.lightbox", { name: "" }).trim(), x.url, () => openLightbox({ name: x.name, url: x.url }), many)));
    }

    return { strip, echo, imageTile, videoTile, videos, openLightbox, closeLightbox, cache, request, pending: () => ({ inflight: inflight.size, queued: queue.length, active }) };
  }

  const api = { create, createCache, insidePicture, closesLightbox, CACHE_BYTES, CACHE_ENTRIES, MAX_LOADS, VIDEO_AUTO, VIDEO_KEEP };
  if (typeof window !== "undefined") window.DeckMediaPreview = Object.freeze(api);
  if (typeof module === "object" && module.exports) module.exports = api;
})();
