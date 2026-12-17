"use strict";
// Updates on Linux (main/update-check.js): which release file belongs to which kind of install, what each kind may
// do (an AppImage replaces its own file; a deb or tar.gz is handed over), and the swap helper run for real.
const test = require("node:test");
const assert = require("node:assert/strict");
const crypto = require("crypto");
const fs = require("fs");
const os = require("os");
const path = require("path");
const { execFileSync } = require("child_process");
const { UpdateChecker, installerAsset, linuxPackage, isAppImage, LINUX_SWAP_SH } = require("../main/update-check");

const BUILT = "a".repeat(40);
const HEAD = "b".repeat(40);
// the first bytes of a type 2 AppImage: ELF, then "AI\x02" at offset 8
const APPIMAGE = Buffer.concat([Buffer.from([0x7f, 0x45, 0x4c, 0x46, 2, 1, 1, 0, 0x41, 0x49, 0x02]), Buffer.from(" fake AppImage body")]);
const sha = (b) => crypto.createHash("sha256").update(b).digest("hex");
const NAMES = {
  appimage: "Hermes-Deck-0.4.0-linux-x86_64.AppImage",
  deb: "Hermes-Deck-0.4.0-linux-amd64.deb",
  tar: "Hermes-Deck-0.4.0-linux-x64.tar.gz",
};
const ASSETS = [
  { id: 1, name: "Hermes-Deck-0.4.0-Setup.exe" }, { id: 2, name: "SHA256SUMS.txt" }, { id: 3, name: "Hermes-Deck-0.4.0-mac-arm64.zip" },
  { id: 4, name: NAMES.appimage }, { id: 5, name: "Hermes-Deck-0.4.0-linux-arm64.AppImage" },
  { id: 6, name: NAMES.deb }, { id: 7, name: "Hermes-Deck-0.4.0-linux-arm64.deb" },
  { id: 8, name: NAMES.tar }, { id: 9, name: "Hermes-Deck-0.4.0-linux-arm64.tar.gz" },
  { id: 10, name: "hermes-deck-0.4.0-source.tar.gz" },
];

/** A fake GitHub with one newer release; `body` is what every Linux asset downloads as. */
function github({ ahead = 0, body = APPIMAGE, assets = ASSETS, sum = sha(body) } = {}) {
  const calls = [];
  const fetch = async (url) => {
    calls.push(url);
    const ok = (o) => ({ ok: true, status: 200, ...o });
    if (url.includes("/git/ref/heads/")) return ok({ json: async () => ({ ref: "refs/heads/main", object: { type: "commit", sha: ahead ? HEAD : BUILT } }) });
    if (url.includes("/compare/")) {
      const commits = Array.from({ length: ahead }, (_, i) => ({ sha: i === ahead - 1 ? HEAD : String(i).repeat(40).slice(0, 40), commit: { message: `Commit ${i + 1}`, committer: { date: "2026-10-01T00:00:00Z" } } }));
      return ok({ json: async () => ({ status: ahead ? "ahead" : "identical", ahead_by: ahead, behind_by: 0, total_commits: ahead, base_commit: { sha: BUILT }, merge_base_commit: { sha: BUILT }, commits }) });
    }
    if (url.endsWith("/releases/latest") || url.endsWith("/releases/10")) return ok({ json: async () => ({ id: 10, draft: false, prerelease: false, tag_name: "v0.4.0", assets }) });
    if (url.endsWith("/assets/2")) return ok({ text: async () => Object.values(NAMES).map((n) => `${sum}  ${n}`).join("\n") + "\n" });
    if (/\/assets\/\d+$/.test(url)) return ok({ arrayBuffer: async () => body });
    return { ok: false, status: 404, json: async () => ({}) };
  };
  return { fetch, calls };
}

function checker(over = {}) {
  const ran = [];
  const work = fs.mkdtempSync(path.join(os.tmpdir(), "deck-upd-linux-"));
  const c = new UpdateChecker({
    version: "0.3.0", info: { commit: BUILT, branch: "main", repo: "o/r", dirty: false, dev: false },
    settings: () => ({ fromSource: true }), token: async () => "tok", platform: "linux", arch: "x64", workDir: work, pid: 4242,
    run: async (cmd, args, opts) => { ran.push({ cmd, args, opts }); return { code: 0, out: "" }; },
    has: async () => true, ...over,
  });
  return { c, ran, work };
}
const confirmedInstall = async (c) => { const st = await c.check(); return c.install(st.target); };

test("Linux: the kind of install comes from how the app runs", () => {
  assert.equal(linuxPackage({ platform: "linux", packaged: true, env: { APPIMAGE: "/home/u/Apps/Hermes-Deck.AppImage" }, execPath: "/tmp/.mount_x/hermes-deck" }), "appimage");
  assert.equal(linuxPackage({ platform: "linux", packaged: true, env: {}, execPath: "/opt/Hermes Deck/hermes-deck" }), "deb");
  assert.equal(linuxPackage({ platform: "linux", packaged: true, env: { APPIMAGE: "relative.AppImage" }, execPath: "/home/u/hermes-deck/hermes-deck" }), "tar");
  assert.equal(linuxPackage({ platform: "linux", packaged: false, env: { APPIMAGE: "/x.AppImage" }, execPath: "/src/node_modules/electron/dist/electron" }), "", "a dev run is no install");
  assert.equal(linuxPackage({ platform: "darwin", packaged: true, env: {}, execPath: "/opt/x" }), "");
});

test("Linux: each kind of install gets its own release file, per architecture, and nothing else", () => {
  assert.equal(installerAsset(ASSETS, "linux", "x64", "appimage").name, NAMES.appimage);
  assert.equal(installerAsset(ASSETS, "linux", "arm64", "appimage").name, "Hermes-Deck-0.4.0-linux-arm64.AppImage");
  assert.equal(installerAsset(ASSETS, "linux", "x64", "deb").name, NAMES.deb);
  assert.equal(installerAsset(ASSETS, "linux", "arm64", "deb").name, "Hermes-Deck-0.4.0-linux-arm64.deb");
  assert.equal(installerAsset(ASSETS, "linux", "x64", "tar").name, NAMES.tar);
  assert.equal(installerAsset(ASSETS, "linux", "arm64", "tar").name, "Hermes-Deck-0.4.0-linux-arm64.tar.gz", "never the source archive");
  for (const pkg of ["", "rpm", "ext", "__proto__"]) assert.equal(installerAsset(ASSETS, "linux", "x64", pkg), null, `kind "${pkg}"`);
  for (const arch of ["ia32", "ext", "constructor"]) assert.equal(installerAsset(ASSETS, "linux", arch, "appimage"), null, `arch "${arch}"`);
  assert.equal(installerAsset(ASSETS.filter((a) => !/linux/.test(a.name)), "linux", "x64", "appimage"), null, "an older release has no Linux file");
});

test("Linux: an AppImage file is told from anything else by its first bytes", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "deck-ai-"));
  const write = (name, body) => { fs.writeFileSync(path.join(dir, name), body); return path.join(dir, name); };
  assert.equal(isAppImage(write("a", APPIMAGE)), true);
  assert.equal(isAppImage(write("b", Buffer.from("#!/bin/sh\necho not an AppImage\n"))), false);
  assert.equal(isAppImage(write("c", Buffer.from([0x7f, 0x45, 0x4c, 0x46, 2, 1, 1, 0, 0, 0, 0, 0]))), false, "a plain ELF binary");
  assert.equal(isAppImage(write("d", Buffer.alloc(3))), false);
  assert.equal(isAppImage(path.join(dir, "missing")), false);
  fs.rmSync(dir, { recursive: true, force: true });
});

test("Linux AppImage: the verified release is staged beside the running file and the swap helper started", async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "deck apps "));
  const target = path.join(home, "Hermes Deck.AppImage");
  fs.writeFileSync(target, "old");
  const gh = github();
  const { c, ran, work } = checker({ fetch: gh.fetch, linuxPackage: "appimage", appImage: target });
  const st = await c.check();
  assert.equal(st.action, "release");
  assert.equal(st.release.asset, NAMES.appimage);
  assert.equal(await c.install(st.target), target);
  const staged = path.join(home, ".Hermes Deck.AppImage.update");
  assert.deepEqual(fs.readFileSync(staged), APPIMAGE);
  assert.equal(fs.statSync(staged).mode & 0o777, 0o755, "the new file can run");
  assert.equal(fs.readFileSync(target, "utf8"), "old", "the running file is untouched until the app has quit");
  assert.deepEqual(ran.map((r) => [r.cmd, r.args, r.opts.detached]), [["/bin/sh", [path.join(work, "update-swap.sh"), "4242", target, staged], true]]);
  assert.equal(fs.readFileSync(path.join(work, "update-swap.sh"), "utf8"), LINUX_SWAP_SH);
  fs.rmSync(home, { recursive: true, force: true });
});

test("Linux AppImage: a wrong checksum, a file that is no AppImage or a read-only folder installs nothing", async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "deck-apps-"));
  const target = path.join(home, "Hermes-Deck.AppImage");
  fs.writeFileSync(target, "old");
  const left = () => fs.readdirSync(home).sort();
  let k = checker({ fetch: github({ sum: "0".repeat(64) }).fetch, linuxPackage: "appimage", appImage: target });
  await assert.rejects(confirmedInstall(k.c), /updates\.badSum/);
  const fake = Buffer.from("#!/bin/sh\necho hello\n");
  k = checker({ fetch: github({ body: fake }).fetch, linuxPackage: "appimage", appImage: target });
  await assert.rejects(confirmedInstall(k.c), /updates\.badBundle/);
  assert.deepEqual(k.ran, []);
  assert.deepEqual(left(), ["Hermes-Deck.AppImage"], "nothing staged");
  if (process.platform !== "win32" && process.getuid && process.getuid() !== 0) {
    fs.chmodSync(home, 0o555);
    k = checker({ fetch: github().fetch, linuxPackage: "appimage", appImage: target });
    const err = await confirmedInstall(k.c).then(() => null, (e) => e);
    fs.chmodSync(home, 0o755);
    assert.equal(err.message, "updates.manualAppImage");
    assert.deepEqual(fs.readFileSync(err.file), APPIMAGE, "the verified file is kept for the user");
    assert.deepEqual(k.ran, [], "no helper, no password prompt");
  }
  k = checker({ fetch: github().fetch, linuxPackage: "appimage", appImage: path.join(home, "gone.AppImage") });
  assert.equal((await confirmedInstall(k.c).then(() => null, (e) => e)).message, "updates.manualAppImage", "the running file was moved away");
  fs.rmSync(home, { recursive: true, force: true });
});

test("Linux deb and tar.gz: the verified package is handed over, never installed from here", async () => {
  for (const [kind, key] of [["deb", "updates.manualDeb"], ["tar", "updates.manualTar"]]) {
    const body = Buffer.from(`fake ${kind}`);
    const { c, ran } = checker({ fetch: github({ body }).fetch, linuxPackage: kind });
    const st = await c.check();
    assert.equal(st.action, "release");
    assert.equal(st.release.asset, NAMES[kind]);
    const err = await c.install(st.target).then(() => null, (e) => e);
    assert.equal(err.message, key);
    assert.equal(path.basename(err.file), NAMES[kind]);
    assert.deepEqual(fs.readFileSync(err.file), body);
    assert.deepEqual(ran, [], "nothing is run");
  }
});

test("Linux: a dev run and a release without Linux files offer nothing to install", async () => {
  let st = await checker({ fetch: github().fetch, linuxPackage: "" }).c.check();
  assert.equal(st.action, "none");
  assert.equal(st.unavailable, "updates.noAsset");
  st = await checker({ fetch: github({ assets: ASSETS.filter((a) => !/linux/.test(a.name)) }).fetch, linuxPackage: "appimage", appImage: "/x/Deck.AppImage" }).c.check();
  assert.equal(st.action, "none");
  assert.equal(st.unavailable, "updates.noAsset");
});

test("Linux: building from source is for AppImage installs only, and builds one AppImage for this architecture", async () => {
  const none = { assets: [], ahead: 2 };
  const old = github(none);
  const fetchNoRelease = async (url) => (url.endsWith("/releases/latest") ? { ok: true, status: 200, json: async () => null } : old.fetch(url));
  for (const kind of ["deb", "tar"]) {
    const st = await checker({ fetch: fetchNoRelease, linuxPackage: kind }).c.check();
    assert.equal(st.canBuild, false, kind);
    assert.equal(st.unavailable, "updates.manual", kind);
  }
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "deck-apps-"));
  const target = path.join(home, "Hermes-Deck.AppImage");
  fs.writeFileSync(target, "old");
  const k = checker({ fetch: fetchNoRelease, linuxPackage: "appimage", appImage: target, arch: "arm64" });
  k.c.run = async (cmd, args, opts) => {
    k.ran.push({ cmd, args, opts });
    if (cmd === "git" && args[0] === "remote") return { code: 0, out: "https://github.com/Hermes-Deck/hermes-deck.git\n" };
    if (cmd === "git" && args[0] === "rev-parse") return { code: 0, out: `${HEAD}\n` };
    if (cmd === "npm" && args[0] === "run") {
      const dist = path.join(opts.cwd, "dist");
      fs.mkdirSync(dist, { recursive: true });
      fs.writeFileSync(path.join(dist, "Hermes-Deck-0.3.1-linux-x86_64.AppImage"), "the other architecture");
      fs.writeFileSync(path.join(dist, "Hermes-Deck-0.3.1-linux-arm64.AppImage"), APPIMAGE);
    }
    return { code: 0, out: "" };
  };
  const st = await k.c.check();
  assert.equal(st.action, "build");
  assert.equal(await k.c.install(st.target), target);
  assert.deepEqual(k.ran.find((r) => r.cmd === "npm" && r.args[0] === "run").args, ["run", "dist:appimage"]);
  assert.deepEqual(fs.readFileSync(path.join(home, ".Hermes-Deck.AppImage.update")), APPIMAGE, "this architecture's build is staged");
  assert.equal(k.ran.at(-1).cmd, "/bin/sh");
  fs.rmSync(home, { recursive: true, force: true });
});

test("Linux swap script: keeps the old AppImage until the new one runs, restores it when the new one does not start", { skip: process.platform === "win32" }, () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "deck swap "));
  const script = path.join(root, "swap.sh");
  fs.writeFileSync(script, LINUX_SWAP_SH);
  const target = path.join(root, "Hermes Deck.AppImage"), staged = path.join(root, ".Hermes Deck.AppImage.update"), log = path.join(root, "started");
  // a stand-in app: notes that it started (and with which argument), then stays up or exits at once
  const fakeApp = (file, mark, stays) => fs.writeFileSync(file, `#!/bin/sh\necho "${mark} $1" >> "${log}"\n${stays ? "exec sleep 3" : "exit 1"}\n`, { mode: 0o755 });
  const env = { ...process.env, DECK_SETTLE: "1" };
  const gone = "999999"; // no such process: the wait ends at once
  const left = () => fs.readdirSync(root).filter((n) => /\.(old|failed)-\d+$/.test(n));
  const started = () => fs.readFileSync(log, "utf8").trim().split("\n");
  fs.writeFileSync(path.join(root, "Hermes Deck.AppImage.old"), "leftover"); // an older leftover is never touched
  fakeApp(target, "old", true);
  fakeApp(staged, "new", true);
  execFileSync("/bin/sh", [script, gone, target, staged], { env, stdio: "ignore" });
  assert.match(fs.readFileSync(target, "utf8"), /echo "new /);
  assert.deepEqual(started(), ["new --updated"], "the new app is started from the swapped-in file");
  assert.deepEqual(left(), [], "the backup goes once the new app runs");
  assert.equal(fs.existsSync(staged), false);
  assert.equal(fs.readFileSync(path.join(root, "Hermes Deck.AppImage.old"), "utf8"), "leftover");
  fakeApp(staged, "broken", false);
  assert.throws(() => execFileSync("/bin/sh", [script, gone, target, staged], { env, stdio: "ignore" }));
  assert.match(fs.readFileSync(target, "utf8"), /echo "new /, "the working app is back");
  // the helper starts the restored app in the background and leaves: give that start a moment to be noted
  for (let i = 0; i < 40 && started().length < 3; i++) execFileSync("sleep", ["0.05"]);
  assert.deepEqual(started(), ["new --updated", "broken --updated", "new --updated"], "and running again");
  const kept = left();
  assert.equal(kept.length, 1);
  assert.match(kept[0], /\.failed-\d+$/, "the file that did not start is set aside for a look");
  assert.throws(() => execFileSync("/bin/sh", [script, gone, target, staged], { env, stdio: "ignore" }), "a missing staged file fails");
  assert.match(fs.readFileSync(target, "utf8"), /echo "new /, "and changes nothing");
  fs.rmSync(root, { recursive: true, force: true });
});
