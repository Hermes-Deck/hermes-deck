"use strict";
// Desktop control on Linux: the pinned driver archive (checksum instead of a publisher signature, the binary's
// own hash checked on every start), the app identity from /proc, and the window in front read through a
// private driver (main/cua/frontmost-linux.js). The driver itself is a fake here; tar is the real one.
// Run: cd app && npm test
const test = require("node:test");
const assert = require("node:assert/strict");
const crypto = require("crypto");
const fs = require("fs");
const os = require("os");
const path = require("path");
const { execFileSync } = require("child_process");
const { Installer, pinFor, usablePin } = require("../main/cua/installer");
const { PINS } = require("../main/cua/pins");
const { readLinuxWindow, executableOf, topWindow } = require("../main/cua/frontmost-linux");
const W = require("../main/cua/windows");
const M = require("../main/cua/manifest");
const { setLanguage } = require("../renderer/i18n");
setLanguage("en");

const POSIX = process.platform !== "win32";
const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), "deck-cua-linux-"));
const sha = (b) => crypto.createHash("sha256").update(b).digest("hex");

/** A release archive like the real one: one folder holding the driver (a script that answers --version) and a library. */
function archive({ bin = "cua-driver", version = "0.33.3" } = {}) {
  const dir = tmp();
  const root = path.join(dir, `cua-driver-rs-${version}-linux-x86_64`);
  fs.mkdirSync(root);
  fs.writeFileSync(path.join(root, bin), `#!/bin/sh\necho "cua-driver ${version}"\n`, { mode: 0o644 }); // the installer makes it runnable
  fs.writeFileSync(path.join(root, "libcua_driver_sdk.so"), "library");
  execFileSync("tar", ["-czf", path.join(dir, "d.tar.gz"), "-C", dir, path.basename(root)]);
  const buf = fs.readFileSync(path.join(dir, "d.tar.gz"));
  fs.rmSync(dir, { recursive: true, force: true });
  return buf;
}
const fetchOf = (buf) => async () => ({ ok: true, status: 200, headers: { get: () => String(buf.length) }, body: (async function* () { yield buf; })() });
const pinOf = (buf, over = {}) => ({ version: "0.33.3", platform: "linux-x64", url: "https://example.org/cua-driver-linux.tar.gz", sha256: sha(buf), size: buf.length, ...over });

test("pins: both Linux architectures are pinned to the release's own archives", () => {
  const x64 = pinFor("linux", "x64", PINS), arm = pinFor("linux", "arm64", PINS);
  for (const p of [x64, arm]) {
    assert.ok(usablePin(p, "linux"));
    assert.equal(p.version, "0.33.3");
    assert.match(p.url, /^https:\/\/github\.com\/trycua\/cua\/releases\/download\/cua-driver-rs-v0\.33\.3\/cua-driver-rs-0\.33\.3-linux-(x86_64|arm64)\.tar\.gz$/);
  }
  assert.equal(x64.sha256, "ec3e2816bc0321ba6c606b59b9cfc1eb6d08ce51029e9169114058d1131de420");
  assert.equal(x64.size, 34434832);
  assert.equal(arm.sha256, "ae0697ed784e042707eba80d854d5e68372ead545f83ad5f04ef1ca987daa4c2");
  assert.equal(arm.size, 34281109);
  assert.equal(pinFor("linux", "ia32", PINS), null);
  assert.equal(new Installer({ dir: os.tmpdir(), platform: "linux", arch: "x64", pins: PINS }).pinInfo().available, true);
  assert.equal(new Installer({ dir: os.tmpdir(), platform: "linux", arch: "riscv64", pins: PINS }).pinInfo().available, false);
});

test("installer (Linux): the checked archive is unpacked to its version folder and the driver answers", { skip: !POSIX }, async () => {
  const dir = path.join(tmp(), "cua-driver");
  const buf = archive();
  const phases = [];
  const inst = new Installer({ dir, platform: "linux", arch: "x64", pins: [pinOf(buf)], fetch: fetchOf(buf) });
  const d = await inst.install((p) => phases.push(p.phase));
  const bin = path.join(dir, "0.33.3", "cua-driver");
  assert.deepEqual(d, { status: "installed", version: "0.33.3", bin, source: "deck" });
  assert.deepEqual([...new Set(phases)], ["download", "verify", "unpack"]);
  assert.equal(fs.statSync(bin).mode & 0o111, 0o111, "the driver can run");
  assert.ok(fs.existsSync(path.join(dir, "0.33.3", "libcua_driver_sdk.so")), "the release folder is flattened");
  assert.deepEqual(fs.readdirSync(dir).sort(), ["0.33.3", "installed.json"], "nothing left from unpacking");
  const rec = JSON.parse(fs.readFileSync(path.join(dir, "installed.json"), "utf8"));
  assert.equal(rec.binSha256, sha(fs.readFileSync(bin)));
  assert.equal(rec.sha256, sha(buf));
  assert.equal(fs.statSync(path.join(dir, "installed.json")).mode & 0o077, 0, "the record is the user's alone");
  // a new start finds it again; installing again keeps the old folder aside
  assert.equal((await new Installer({ dir, platform: "linux", arch: "x64", pins: [pinOf(buf)] }).detect()).status, "installed");
  await inst.install();
  assert.equal(fs.readdirSync(dir).filter((n) => /^0\.33\.3\.replaced-\d+$/.test(n)).length, 1);
  fs.rmSync(path.dirname(dir), { recursive: true, force: true });
});

test("installer (Linux): a wrong checksum, a wrong size or an archive without the driver installs nothing", { skip: !POSIX }, async () => {
  const dir = path.join(tmp(), "cua-driver");
  const buf = archive();
  const mk = (pin, body = buf) => new Installer({ dir, platform: "linux", arch: "x64", pins: [pin], fetch: fetchOf(body) });
  await assert.rejects(mk(pinOf(buf, { sha256: "0".repeat(64) })).install(), /checksum|SHA|hash/i);
  await assert.rejects(mk(pinOf(buf, { size: buf.length + 1 })).install());
  const other = archive({ bin: "something-else" });
  await assert.rejects(mk(pinOf(other), other).install(), /no cua-driver program/);
  assert.deepEqual(fs.existsSync(dir) ? fs.readdirSync(dir) : [], [], "no folder, no record");
  assert.deepEqual(await mk(pinOf(buf)).detect(), { status: "missing" });
  fs.rmSync(path.dirname(dir), { recursive: true, force: true });
});

test("installer (Linux): a driver that changed after it was installed, or one without a record, is never run", { skip: !POSIX }, async () => {
  const dir = path.join(tmp(), "cua-driver");
  const buf = archive();
  const inst = () => new Installer({ dir, platform: "linux", arch: "x64", pins: [pinOf(buf)], fetch: fetchOf(buf) });
  const d = await inst().install();
  fs.appendFileSync(d.bin, "\necho changed\n");
  const changed = await inst().detect();
  assert.equal(changed.status, "error");
  assert.match(changed.error, /not the one that was installed/);
  // the same process notices too (its earlier check is tied to the folder's files as they were)
  const same = inst();
  await same.install();
  assert.equal((await same.detect()).status, "installed");
  fs.appendFileSync(path.join(dir, "0.33.3", "cua-driver"), "\n# again\n");
  assert.equal((await same.detect()).status, "error");
  // a record without a hash (edited by hand) and a version folder without a record
  const file = path.join(dir, "installed.json");
  const rec = JSON.parse(fs.readFileSync(file, "utf8"));
  await inst().install();
  fs.writeFileSync(file, JSON.stringify({ ...rec, binSha256: undefined }));
  assert.equal((await inst().detect()).status, "error");
  fs.rmSync(file);
  assert.deepEqual(await inst().detect(), { status: "missing" }, "a stray folder is not picked up: nothing vouches for it");
  fs.writeFileSync(file, JSON.stringify({ ...rec, bin: path.join(dir, "9.9.9", "cua-driver") }));
  assert.equal((await inst().detect()).status, "error", "the recorded file is gone");
  fs.rmSync(path.dirname(dir), { recursive: true, force: true });
});

test("app identity (Linux): /proc/<pid>/exe names the program; a grant's manifest scopes to it", () => {
  assert.equal(W.exeFromProcLink("/usr/lib/firefox/firefox"), "/usr/lib/firefox/firefox");
  assert.equal(W.exeFromProcLink("/opt/App Name/app (deleted)"), "/opt/App Name/app", "the binary was replaced while it runs");
  for (const bad of ["", "firefox", "/", "socket:[123]", "/usr/bin/x\ny", null]) assert.equal(W.exeFromProcLink(bad), null, JSON.stringify(bad));
  assert.equal(executableOf(42, (p) => { assert.equal(p, "/proc/42/exe"); return "/usr/bin/gedit"; }), "/usr/bin/gedit");
  assert.equal(executableOf(42, () => { throw Object.assign(new Error("EACCES"), { code: "EACCES" }); }), null, "another user's process");
  for (const pid of [0, -1, 1.5, "42", 2 ** 31]) assert.equal(executableOf(pid, () => "/usr/bin/x"), null);
  if (process.platform === "linux") assert.equal(executableOf(process.pid), fs.realpathSync(process.execPath));
  assert.equal(W.samePath("/usr/bin/Gedit", "/usr/bin/gedit", "linux"), false, "Linux paths are case-sensitive");
  assert.ok(W.isPasswordManager({ executable: "/usr/bin/keepassxc" }));
  assert.ok(W.isPasswordManager({ executable: "/opt/Bitwarden/bitwarden" }));
  assert.ok(!W.isPasswordManager({ executable: "/usr/bin/gedit" }));
  const grant = { agent: "Atlas", startedAt: 1, expires: Date.now() + 3600000, idleMin: 10 };
  const m = M.grantManifest({ grant, ident: { executable: "/usr/bin/gedit" }, platform: "linux" });
  assert.match(m.text, /- executable: "\/usr\/bin\/gedit"\n {6}launch: true\n {6}windows: all\n {6}terminate: deny/);
  assert.match(m.text, /display: false/);
  assert.throws(() => M.grantManifest({ grant, ident: { executable: "gedit" }, platform: "linux" }));
  assert.throws(() => M.grantManifest({ grant, ident: { bundleId: "org.gnome.gedit" }, platform: "linux" }));
});

// ---- the window in front -------------------------------------------------------------------------------
const PNG = Buffer.concat([Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), Buffer.from("fake image")]);
const ROWS = [
  { window_id: 100, pid: 10, app_name: "Gedit", title: "notes.txt", is_on_screen: true, z_index: 1, bounds: { x: 0, y: 0, width: 800, height: 600 } },
  { window_id: 200, pid: 20, app_name: "Firefox", title: "News", is_on_screen: true, z_index: 3, bounds: { x: 10, y: 10, width: 900, height: 700 } },
  { window_id: 300, pid: 30, app_name: "Hermes Deck status", title: "Hermes Deck status", is_on_screen: true, z_index: 9, bounds: { x: 1, y: 1, width: 100, height: 100 } },
  { window_id: 400, pid: 40, app_name: "Hidden", title: "minimised", is_on_screen: false, z_index: 8, bounds: { x: 0, y: 0, width: 10, height: 10 } },
];
const EXES = { 10: "/usr/bin/gedit", 20: "/usr/lib/firefox/firefox", 30: "/opt/Hermes Deck/hermes-deck", 40: "/usr/bin/hidden", 50: "/usr/bin/keepassxc" };

/** A fake driver: records the manifests it was started with and answers the two calls. */
function fakeDriver({ rows = ROWS, state = null } = {}) {
  const d = { manifests: [], calls: [], stopped: 0 };
  d.ensure = async (m) => { d.manifests.push(m); };
  d.stop = async () => { d.stopped++; };
  d.call = async (tool, args) => {
    d.calls.push([tool, args]);
    if (tool === "list_windows") return JSON.stringify({ windows: typeof rows === "function" ? rows() : rows });
    const r = ROWS.find((x) => x.window_id === args.window_id);
    return JSON.stringify(state ? state(args, r) : { pid: args.pid, window_id: args.window_id, screenshot_frame_valid: true, window_bounds: r.bounds, screenshot_png_b64: PNG.toString("base64") });
  };
  return d;
}
const base = { ownPids: new Set([30]), ownExecutable: "/opt/Hermes Deck/hermes-deck", exeOf: (pid) => EXES[pid] || null };

test("window in front (Linux): the topmost window on screen that is not the Deck's, with its program", async () => {
  assert.equal(topWindow(ROWS, new Set([30])).window_id, 200);
  assert.equal(topWindow(ROWS).window_id, 300);
  assert.equal(topWindow([ROWS[3]]), null, "nothing on screen");
  const d = fakeDriver();
  const w = await readLinuxWindow({ ...base, driver: d });
  assert.deepEqual(w, { id: 200, pid: 20, app: "Firefox", title: "News", onScreen: true, executable: "/usr/lib/firefox/firefox", bounds: ROWS[1].bounds, sourceId: "window:200:0", matched: true, blocked: null, thumb: null });
  assert.equal(d.manifests.length, 1);
  assert.equal(d.manifests[0].key, "picker", "found with the list-only daemon");
  assert.match(d.manifests[0].text, /- list_windows/);
  assert.doesNotMatch(d.manifests[0].text, /get_window_state|click|type_text/);
  assert.deepEqual(d.calls, [["list_windows", { on_screen_only: true }]]);
  assert.equal(d.stopped, 1, "the private driver never outlives the read");
});

test("window in front (Linux): the Deck's own window, a password manager and an unknown program are refused", async () => {
  const run = (over, rows) => readLinuxWindow({ ...base, ...over, driver: fakeDriver({ rows }) });
  await assert.rejects(run({ ownPids: new Set() }), /own window/, "the Deck by its executable, even from a process it does not know");
  await assert.rejects(run({}, [{ ...ROWS[0], pid: 50, z_index: 5 }, ROWS[1]]), /password manager/i);
  await assert.rejects(run({ exeOf: () => null }), /identify/i);
  await assert.rejects(run({}, [ROWS[2], ROWS[3]]), /Could not find a window in front/);
  await assert.rejects(readLinuxWindow({ ...base }), /Install the driver first/);
  const refused = fakeDriver();
  refused.call = async () => JSON.stringify({ refusal: { code: "bounded_resource_outside_manifest", message: "no" }, status: "refused" });
  await assert.rejects(readLinuxWindow({ ...base, driver: refused }), /refused/);
  assert.equal(refused.stopped, 1);
});

test("window in front (Linux): a chosen window must still be that window, run by the same program", async () => {
  const target = { id: 100, pid: 10, executable: "/usr/bin/gedit" };
  const w = await readLinuxWindow({ ...base, driver: fakeDriver(), target });
  assert.equal(w.id, 100, "the chosen window, not the topmost one");
  await assert.rejects(readLinuxWindow({ ...base, driver: fakeDriver(), target: { ...target, id: 101 } }), /changed/);
  await assert.rejects(readLinuxWindow({ ...base, driver: fakeDriver(), target: { ...target, pid: 11 } }), /changed/);
  await assert.rejects(readLinuxWindow({ ...base, driver: fakeDriver(), target, exeOf: () => "/usr/bin/other" }), /changed/, "the pid now runs something else");
});

test("window picture (Linux): read by a daemon scoped to that one window; anything that does not match is dropped", async () => {
  const d = fakeDriver();
  const r = await readLinuxWindow({ ...base, driver: d, capture: true });
  assert.equal(r.window.id, 200);
  assert.deepEqual(r.bytes, PNG);
  assert.equal(r.text, "News");
  assert.deepEqual(d.manifests.map((m) => m.key), ["picker", "appshot:20:200"]);
  assert.match(d.manifests[1].text, /windows:\n {6}- pid: 20\n {8}window_id: 200\n {4}display: false/);
  assert.match(d.manifests[1].text, /- get_window_state/);
  assert.doesNotMatch(d.manifests[1].text, /click|type_text|list_windows/);
  assert.deepEqual(d.calls[1], ["get_window_state", { pid: 20, window_id: 200, include_accessibility_tree: false, include_screenshot: true, max_image_dimension: 1920 }]);
  assert.equal(d.stopped, 1);
  const bad = (state, over = {}) => assert.rejects(readLinuxWindow({ ...base, ...over, driver: fakeDriver({ state }), capture: true }));
  const ok = (a, row) => ({ pid: a.pid, window_id: a.window_id, screenshot_frame_valid: true, window_bounds: row.bounds, screenshot_png_b64: PNG.toString("base64") });
  await bad((a, row) => ({ ...ok(a, row), window_id: 100 }));
  await bad((a, row) => ({ ...ok(a, row), screenshot_frame_valid: false }));
  await bad((a, row) => ({ ...ok(a, row), window_bounds: { ...row.bounds, width: 5 } }), {});
  await bad((a, row) => ({ ...ok(a, row), screenshot_png_b64: Buffer.from("not a png").toString("base64") }));
  await bad((a, row) => ({ ...ok(a, row), screenshot_png_b64: "" }));
  await bad(() => ({ refusal: { message: "outside the manifest" } }));
  await bad(ok, { encodeImage: () => Buffer.alloc(1000001) });
  let n = 0; // the program behind the pid changed while the picture was taken
  await bad(ok, { exeOf: (pid) => (++n > 1 ? "/usr/bin/other" : EXES[pid]) });
  let live = true; // overtaken (the app is quitting): nothing is returned
  await bad(ok, { current: () => live, encodeImage: (b) => { live = false; return b; } });
  // the MCP result shape (an image content block) is read the same way
  const mcp = fakeDriver({ state: (a, row) => ({ structuredContent: { pid: a.pid, window_id: a.window_id, screenshot_frame_valid: true, window_bounds: row.bounds }, content: [{ type: "image", mimeType: "image/png", data: PNG.toString("base64") }] }) });
  assert.deepEqual((await readLinuxWindow({ ...base, driver: mcp, capture: true })).bytes, PNG);
});
