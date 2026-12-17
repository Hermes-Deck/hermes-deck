"use strict";
const { t: i18nText } = require("../../renderer/i18n");
// Linux: the one window in front (or one chosen window, checked again), read through a private driver of its own.
//   which window  the list-only daemon (manifest.pickerManifest: list_windows and nothing else) lists the windows
//                 on screen; the topmost one that is not the Deck's is the window in front. X11 stacking order is
//                 the only public "in front" there is without another tool, and the Deck has hidden itself first.
//   which app     /proc/<pid>/exe, the same identity a grant's manifest names.
//   the picture   a second, read-only daemon scoped to that one pid and window (get_window_state and nothing
//                 else), as on macOS. The window must still be the same one before and after.
// The driver is never the grant's, and it is stopped when this returns. Pure apart from the injected driver and
// /proc reader, so app/test/cua-linux.test.js covers it.
const fs = require("fs");
const W = require("./windows");
const M = require("./manifest");
const { readonlyManifest } = require("./frontmost-mac");

const PNG = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]);

/** pid -> absolute executable, or null (the process is gone, or it is another user's). */
function executableOf(pid, readlink = fs.readlinkSync) {
  if (!Number.isSafeInteger(pid) || pid <= 0 || pid > 0x7fffffff) return null;
  try {
    return W.exeFromProcLink(readlink(`/proc/${pid}/exe`));
  } catch {
    return null;
  }
}

/** What `cua-driver call` printed -> the JSON object; a refusal or anything else throws. */
function toolResult(raw) {
  let v;
  try {
    v = typeof raw === "string" ? JSON.parse(raw) : raw;
  } catch {
    throw new Error(i18nText("frontmost.macDriverDetails"));
  }
  if (v && v.result) v = v.result;
  if (v && v.structuredContent) v = { ...v.structuredContent, content: v.content };
  if (!v || typeof v !== "object" || v.refusal || v.error || v.isError) throw new Error(i18nText("frontmost.macDriverRefused"));
  return v;
}

const validBounds = (b) => b && [b.x, b.y, b.width, b.height].every((n) => typeof n === "number" && Number.isFinite(n)) && b.width > 0 && b.height > 0;
const sameBounds = (a, b) => validBounds(a) && validBounds(b) && ["x", "y", "width", "height"].every((k) => a[k] === b[k]);

/** The window in front among the driver's rows: on screen, not the Deck's, highest in the stacking order. */
function topWindow(rows, ownPids = new Set()) {
  const shown = rows.filter((r) => r && r.is_on_screen === true && Number.isSafeInteger(r.pid) && !ownPids.has(r.pid) && Number.isFinite(r.z_index) && validBounds(r.bounds));
  return shown.sort((a, b) => b.z_index - a.z_index)[0] || null;
}

/**
 * @param {object} o
 * @param {import("./driver").Driver} o.driver  a private driver (stopped on return)
 * @param {object|null} [o.target]   a window resolved before: it must still be that window ({id, pid, executable})
 * @param {boolean} [o.capture]      also return its picture: {window, bytes, text}
 * @param {Set<number>} [o.ownPids]
 * @param {string} [o.ownExecutable]
 * @param {(pid: number) => string|null} [o.exeOf]
 * @param {(png: Buffer) => Buffer|Promise<Buffer>} [o.encodeImage]
 * @param {() => boolean} [o.current]  false once the read was overtaken (quit, another read)
 * @param {Set<string>|null} [o.known]
 */
async function readLinuxWindow({ driver, target = null, capture = false, ownPids = new Set(), ownExecutable = process.execPath, exeOf = executableOf, encodeImage = (b) => b, current = () => true, known = null } = {}) {
  if (!driver) throw new Error(i18nText("frontmost.linuxDriverRequired"));
  const active = () => { if (!current()) throw new Error(i18nText("frontmost.macReadStopped")); };
  const identify = (row) => {
    const w = W.normRecord(row);
    const executable = w && w.pid ? exeOf(w.pid) : null;
    if (!w || !w.pid || !executable) throw new Error(i18nText("frontmost.appMissing"));
    if (ownPids.has(w.pid) || W.samePath(executable, ownExecutable, "linux")) throw new Error(i18nText("frontmost.ownWindow"));
    if (W.isPasswordManager({ app: w.app, executable })) throw new Error(i18nText("frontmost.passwordManager"));
    return { ...w, executable, bounds: row.bounds, sourceId: `window:${w.id}:0`, matched: true, blocked: null, thumb: null };
  };
  const find = async () => {
    active();
    await driver.ensure(M.pickerManifest({ known }));
    active();
    const rows = toolResult(await driver.call("list_windows", { on_screen_only: true })).windows;
    if (!Array.isArray(rows)) throw new Error(i18nText("frontmost.linuxWindowMissing"));
    const row = target ? rows.find((r) => r && r.window_id === target.id && r.pid === target.pid) : topWindow(rows, ownPids);
    if (!row) throw new Error(i18nText(target ? "frontmost.changed" : "frontmost.linuxWindowMissing"));
    return identify(row);
  };
  try {
    const window = await find();
    if (target && (window.id !== target.id || window.pid !== target.pid || (target.executable && !W.samePath(window.executable, target.executable, "linux")))) throw new Error(i18nText("frontmost.changed"));
    if (!capture) return window;
    active();
    await driver.ensure(readonlyManifest(window.pid, window.id));
    active();
    const state = toolResult(await driver.call("get_window_state", { pid: window.pid, window_id: window.id, include_accessibility_tree: false, include_screenshot: true, max_image_dimension: 1920 }));
    const image = Array.isArray(state.content) ? state.content.find((c) => c && c.type === "image" && c.mimeType === "image/png") : null;
    const b64 = typeof state.screenshot_png_b64 === "string" ? state.screenshot_png_b64 : image && typeof image.data === "string" ? image.data : "";
    if (state.pid !== window.pid || state.window_id !== window.id || state.screenshot_frame_valid !== true || !sameBounds(state.window_bounds, window.bounds) || !b64 || b64.length > 8000000 || !/^[A-Za-z0-9+/]+={0,2}$/.test(b64)) {
      throw new Error(i18nText("frontmost.macCaptureInvalid"));
    }
    const bytes = Buffer.from(b64, "base64");
    if (!bytes.subarray(0, 8).equals(PNG)) throw new Error(i18nText("frontmost.macCaptureInvalid"));
    // the pid still runs the same program (a pid can be reused; the window id alone does not say whose it is)
    if (!W.samePath(exeOf(window.pid), window.executable, "linux")) throw new Error(i18nText("frontmost.changed"));
    const encoded = await encodeImage(bytes);
    active();
    if (!Buffer.isBuffer(encoded) || !encoded.length || encoded.length > 1000000) throw new Error(i18nText("frontmost.macCaptureTooLarge"));
    return { window, bytes: encoded, text: window.title };
  } finally {
    await driver.stop();
  }
}

module.exports = { readLinuxWindow, executableOf, topWindow };
