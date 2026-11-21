"use strict";
// Pictures and videos the agent offered: Markdown link targets as file refs, the name a link target is shown under,
// the bounded video read, and the renderer's thumbnail / player in place of a bare chip. No Electron, no host.
const { test, beforeEach } = require("node:test");
const assert = require("node:assert/strict");
const { extractFileRefs, FileOffers } = require("../main/hermes-files");
const { fetchVideo, sniffVideo, VIDEO_MAX } = require("../main/media-fetch");
const preview = require("../renderer/media-preview");
const hermesFiles = require("../renderer/hermes-files");
const I18N = require("../renderer/i18n");
beforeEach(() => I18N.setLanguage("en"));

const LINK = "/api/v1/files/0f0e0d0c-1111-2222-3333-444455556666/content";
const LINK2 = "/api/v1/files/aaaaaaaa-1111-2222-3333-444455556666/content";
const MP4 = Buffer.concat([Buffer.from([0, 0, 0, 0x18]), Buffer.from("ftypisom"), Buffer.alloc(3000, 7)]);

// ================================================================ A. Markdown link targets
test("A: a Markdown image or link with an absolute path target is a quiet link ref", () => {
  const refs = extractFileRefs(`Done:\n\n![image](${LINK})\n\nAnd the clip: [cat-jump.mp4](${LINK2})`);
  assert.deepEqual(refs, [
    { path: LINK, name: "content", media: false, quiet: true, link: LINK, embed: true },
    { path: LINK2, name: "content", media: false, quiet: true, link: LINK2, label: "cat-jump.mp4" },
  ]);
});

test("A: web links, relative targets, protocol-relative targets and code blocks are not refs", () => {
  for (const text of [
    "![logo](https://example.com/a/logo.png)",
    "[notes](docs/notes.md)",
    "![x](//example.com/a.png)",
    "```\n![image](/api/v1/files/x/content)\n```",
    "[up](/..)",
  ]) assert.deepEqual(extractFileRefs(text), [], text);
});

test("A: a link to a path that is a ref anyway keeps its kind and gains the link", () => {
  const [r] = extractFileRefs("Here: ![chart](/data/out/chart.png \"the chart\") and `/data/out/chart.png`.");
  assert.deepEqual([r.path, r.quiet, r.link, r.embed], ["/data/out/chart.png", false, "/data/out/chart.png", true]);
  const [m] = extractFileRefs("MEDIA:/data/out/a.png\n![a](/data/out/a.png)");
  assert.deepEqual([m.media, m.quiet, m.embed], [true, false, true]);
});

test("A: the page gets the link target it already has in the text, a ref and a name, never another path", () => {
  const offers = new FileOffers();
  const out = offers.collect("s1", { role: "assistant", text: `![image](${LINK})\n[cat-jump.mp4](${LINK2})\nMEDIA:/data/out/a.png` });
  assert.deepEqual(out.map((o) => Object.keys(o).sort()), [["media", "name", "ref"], ["embed", "link", "media", "name", "quiet", "ref"], ["link", "media", "name", "quiet", "ref"]]);
  assert.deepEqual(out.map((o) => o.name), ["a.png", "content", "cat-jump.mp4"]);
  assert.equal(offers.pathOf("s1", out[1].ref), LINK);
  assert.ok(!JSON.stringify(out).includes("/data/out"), "an offered path stays in main");
});

test("A: a link target is named by its label, then by the host; an offered path names itself", () => {
  const offers = new FileOffers();
  const [plain, img, clip] = offers.collect("s1", { role: "assistant", text: `![image](${LINK})\n[cat-jump.mp4](${LINK2})\nMEDIA:/data/out/a.png` });
  assert.equal(offers.nameOf("s1", img.ref, LINK, "generated-1.png"), "generated-1.png");
  assert.equal(offers.nameOf("s1", img.ref, LINK, ""), "content");
  assert.equal(offers.nameOf("s1", clip.ref, LINK2, "stored-name.mp4"), "cat-jump.mp4");
  assert.equal(offers.nameOf("s1", plain.ref, "/data/out/a.png", "other.png"), "a.png");
  offers.clear();
  assert.equal(offers.nameOf("s1", img.ref, LINK, "generated-1.png"), "content");
});

// ================================================================ B. the bounded video read
const reader = (buf, log) => async (offset, length) => {
  if (log) log.push([offset, length]);
  const bytes = buf.subarray(offset, offset + length);
  return { size: buf.length, offset, length: bytes.length, eof: offset + bytes.length >= buf.length, bytes };
};

test("B: a clip arrives whole in chunks, with its container and progress", async () => {
  const seen = [];
  const r = await fetchVideo(reader(MP4), { chunk: 1000, onProgress: (p) => seen.push(p.received) });
  assert.deepEqual([r.ok, r.mime, r.bytes.length], [true, "video/mp4", MP4.length]);
  assert.deepEqual(seen, [1000, 2000, 3000, MP4.length]);
  assert.equal(sniffVideo(Buffer.concat([Buffer.from([0x1a, 0x45, 0xdf, 0xa3]), Buffer.alloc(20)])), "video/webm");
});

test("B: not a video is decided on the first bytes; too big and refused are neutral failures", async () => {
  const log = [];
  assert.deepEqual(await fetchVideo(reader(Buffer.alloc(5000, 65), log), { chunk: 1000 }), { ok: false, reason: "not-video" });
  assert.ok(log.length <= 2);
  assert.deepEqual(await fetchVideo(async () => ({ size: VIDEO_MAX + 1 })), { ok: false, reason: "too-big" });
  assert.deepEqual(await fetchVideo(async () => { throw new Error("refused"); }), { ok: false, reason: "unavailable" });
});

// ================================================================ C. the renderer
function el(tag, attrs, ...kids) {
  const node = { tag, attrs: attrs || {}, kids: [], listeners: {}, isConnected: true, dataset: (attrs && attrs.dataset) || {} };
  for (const [k, v] of Object.entries(attrs || {})) if (k.startsWith("on")) node.listeners[k.slice(2)] = v;
  node.addEventListener = (t, f) => (node.listeners[t] = f);
  for (const k of kids.flat()) if (k != null) node.kids.push(k);
  return node;
}
const walk = (n, f) => { f(n); for (const k of n.kids || []) if (k && typeof k === "object") walk(k, f); };
const find = (n, pred) => { const out = []; if (n) walk(n, (x) => pred(x) && out.push(x)); return out; };
const cls = (n, c) => String((n.attrs && n.attrs.class) || "").split(" ").includes(c);
const tick = () => new Promise((r) => setTimeout(r, 5));
const WHERE = { sid: "s1", profile: "default" };
const PNG_URL = "data:image/png;base64,iVBORw0KGgo=";

function setup(file) {
  const calls = { info: 0, image: 0, video: 0 };
  const revoked = [];
  const deck = { bridge: { file: {
    info: async (sid, ref) => (calls.info++, file.info(ref)),
    image: async (sid, ref) => (calls.image++, file.image ? file.image(ref) : { ok: true, mime: "image/png", url: PNG_URL }),
    video: async (sid, ref) => (calls.video++, file.video ? file.video(ref) : { ok: true, mime: "video/mp4", bytes: new Uint8Array(64) }),
    download: async () => ({ status: "done", id: "d1", name: "x" }),
    onEvent: () => {},
  } } };
  const ctx = { h: el, deck, mark: () => {}, cleanErr: (e) => String(e.message || e) };
  const HF = hermesFiles.create(ctx);
  const MP = preview.create({ ...ctx, HF, document: { body: el("body") }, createObjectURL: (b, mime) => `blob:test/${mime}/${b.byteLength}`, revokeObjectURL: (u) => revoked.push(u) });
  HF.useMedia(MP);
  return { HF, MP, calls, revoked };
}

test("C: a picture the agent offered with MEDIA: is a thumbnail, not a chip", async () => {
  const { HF, calls } = setup({ info: () => ({ size: 900, name: "a.png" }) });
  const m = { role: "assistant", id: 7, text: "MEDIA:/data/out/a.png", files: [{ ref: "0000000000000001", name: "a.png", media: true }] };
  assert.equal(find(HF.chips(m, WHERE), (n) => cls(n, "mthumb-ph")).length, 1);
  await tick();
  const strip = HF.chips(m, WHERE);
  const [btn] = find(strip, (n) => cls(n, "mthumb"));
  assert.equal(btn.attrs["aria-label"], "Open picture: a.png");
  assert.equal(find(strip, (n) => cls(n, "hfile")).length, 0);
  assert.equal(calls.image, 1);
});

test("C: a picture that cannot be shown stays the download chip", async () => {
  const { HF } = setup({ info: () => ({ size: 900, name: "a.png" }), image: () => ({ ok: false, reason: "too-big" }) });
  const m = { role: "assistant", id: 7, text: "", files: [{ ref: "0000000000000001", name: "a.png", media: true }] };
  HF.chips(m, WHERE);
  await tick();
  const strip = HF.chips(m, WHERE);
  assert.equal(find(strip, (n) => cls(n, "hfile")).length, 1);
  assert.equal(find(strip, (n) => cls(n, "mthumb") || cls(n, "mchip")).length, 0);
});

test("C: a link the host does not know draws nothing and fetches nothing", async () => {
  const { HF, calls } = setup({ info: () => { throw new Error("The file is not there (any more)"); } });
  const m = { role: "assistant", id: 7, text: `![image](${LINK})`, files: [{ ref: "0000000000000001", name: "content", media: false, quiet: true, link: LINK, embed: true }] };
  assert.equal(HF.inline(m, LINK, WHERE, new Set()), null);
  await tick();
  const inlined = new Set();
  assert.equal(HF.inline(m, LINK, WHERE, inlined), null);
  assert.equal(HF.chips(m, WHERE, inlined), null);
  assert.deepEqual([calls.info, calls.image], [1, 0]);
});

test("C: a confirmed image link is drawn where the link stands and leaves the chip row", async () => {
  const { HF } = setup({ info: () => ({ size: 900, name: "generated-1.png" }) });
  const m = { role: "assistant", id: 7, text: `![image](${LINK})`, files: [{ ref: "0000000000000001", name: "content", media: false, quiet: true, link: LINK, embed: true }] };
  assert.equal(HF.inline(m, LINK, WHERE, new Set()), null, "asked first");
  await tick();
  HF.inline(m, LINK, WHERE, new Set()); // the placeholder starts the picture read
  await tick();
  const inlined = new Set();
  const node = HF.inline(m, LINK, WHERE, inlined);
  assert.ok(cls(node, "mthumb"));
  assert.equal(node.attrs.title, "generated-1.png");
  assert.deepEqual([...inlined], ["0000000000000001"]);
  assert.equal(HF.chips(m, WHERE, inlined), null);
  assert.equal(HF.inline(m, "/some/other/target", WHERE, inlined), null);
  assert.equal(HF.inline({ ...m, role: "user" }, LINK, WHERE, inlined), null);
});

test("C: a short clip loads by itself into a player above its chip; a long one waits for a click", async () => {
  const sizes = { "0000000000000001": 5 * 1024 * 1024, "0000000000000002": preview.VIDEO_AUTO + 1 };
  const { HF, calls } = setup({ info: (ref) => ({ size: sizes[ref], name: "clip.mp4" }) });
  const file = (ref) => ({ ref, name: "clip.mp4", media: false, quiet: true, link: LINK });
  const m = { role: "assistant", id: 7, text: "", files: [file("0000000000000001")] };
  assert.equal(HF.chips(m, WHERE), null);
  await tick();
  assert.equal(find(HF.chips(m, WHERE), (n) => cls(n, "mvideo-ph")).length, 1);
  await tick();
  const card = find(HF.chips(m, WHERE), (n) => cls(n, "mvideo"))[0];
  const [video] = find(card, (n) => n.tag === "video");
  assert.match(video.attrs.src, /^blob:test\/video\/mp4\//);
  assert.equal(video.attrs["aria-label"], "Video: clip.mp4");
  assert.equal(find(card, (n) => cls(n, "hfile")).length, 1, "the chip (name, size, Download) stays under the player");
  assert.equal(calls.video, 1);

  const big = { role: "assistant", id: 8, text: "", files: [file("0000000000000002")] };
  HF.chips(big, WHERE);
  await tick();
  const [load] = find(HF.chips(big, WHERE), (n) => cls(n, "mvideo-load"));
  assert.equal(load.attrs["aria-label"], "Load video: clip.mp4");
  assert.equal(calls.video, 1, "nothing is read before the click");
  load.listeners.click();
  await tick();
  assert.equal(find(HF.chips(big, WHERE), (n) => n.tag === "video").length, 1);
  assert.equal(calls.video, 2);
});

test("C: a clip that cannot play here is only its chip; past the cap the oldest loaded clip gives its memory back", async () => {
  const bad = setup({ info: () => ({ size: 1000, name: "clip.mp4" }), video: () => ({ ok: false, reason: "not-video" }) });
  const m = { role: "assistant", id: 7, text: "", files: [{ ref: "0000000000000001", name: "clip.mp4", media: true }] };
  bad.HF.chips(m, WHERE);
  await tick();
  bad.HF.chips(m, WHERE);
  await tick();
  const strip = bad.HF.chips(m, WHERE);
  assert.equal(find(strip, (n) => cls(n, "mvideo")).length, 0);
  assert.equal(find(strip, (n) => cls(n, "hfile")).length, 1);

  const { MP, revoked } = setup({ info: () => ({ size: 1000, name: "clip.mp4" }) });
  for (let i = 0; i <= preview.VIDEO_KEEP; i++) {
    MP.videoTile({ ref: `r${i}`, name: "clip.mp4", size: 1000 }, WHERE);
    await tick();
  }
  assert.equal(revoked.length, 1);
  assert.ok(cls(MP.videoTile({ ref: "r0", name: "clip.mp4", size: 1000 }, WHERE), "mvideo-load"), "the dropped clip is a click away again");
  assert.equal(MP.videoTile({ ref: `r${preview.VIDEO_KEEP}`, name: "clip.mp4", size: 1000 }, WHERE).tag, "video");
});

test("C: the video strings exist in English and Turkish", () => {
  for (const key of ["media.video", "media.videoPlay", "media.videoLoad", "media.videoLoading", "media.videoLoadingPct"]) {
    for (const lang of ["en", "tr"]) {
      I18N.setLanguage(lang);
      assert.notEqual(I18N.t(key, { name: "n", pct: "5" }), key, `${lang}:${key}`);
    }
  }
});
