"use strict";
// Linux "Start at login": the XDG autostart entry main/autostart.js writes, reads back and removes.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const Module = require("node:module");

const load = Module._load;
Module._load = function (name, ...rest) {
  return name === "electron" ? { app: { isPackaged: true, getAppPath: () => "/opt/Hermes Deck/resources/app.asar" } } : load.call(this, name, ...rest);
};
const A = require("../main/autostart");
Module._load = load;

const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), "deck-autostart-"));

test("autostart entry: Exec arguments are quoted by the Desktop Entry rules", () => {
  assert.equal(A.execArg("/usr/bin/hermes-deck"), "/usr/bin/hermes-deck");
  assert.equal(A.execArg("--autostart"), "--autostart");
  assert.equal(A.execArg("/opt/Hermes Deck/hermes-deck"), "\"/opt/Hermes Deck/hermes-deck\"");
  // reserved characters are escaped inside the quotes, then every backslash doubles (string escape)
  assert.equal(A.execArg("/a/$b `c` \"d\""), "\"/a/\\\\$b \\\\`c\\\\` \\\\\"d\\\\\"\"");
  assert.equal(A.execArg("/a/100%/x"), "\"/a/100%%/x\"");
  const text = A.desktopEntry({ argv: ["/opt/Hermes Deck/hermes-deck", "--autostart"], name: "Hermes Deck" });
  assert.match(text, /^\[Desktop Entry\]\nType=Application\nName=Hermes Deck\nExec="\/opt\/Hermes Deck\/hermes-deck" --autostart\n/);
  assert.match(text, /\nStartupWMClass=hermes-deck\n/);
  assert.equal(A.desktopEntry({ argv: ["/x"], name: "a\nExec=/evil" }).split("\n").filter((l) => l.startsWith("Exec=")).length, 1, "a name never adds a line");
});

test("autostart entry: the command is the AppImage file, the installed binary, or electron + the app folder", () => {
  const appPath = () => "/src/app";
  assert.deepEqual(A.linuxCommand({ env: { APPIMAGE: "/home/u/Apps/Hermes-Deck.AppImage" }, execPath: "/tmp/.mount_x/hermes-deck", packaged: true, appPath }),
    ["/home/u/Apps/Hermes-Deck.AppImage", "--autostart"]);
  assert.deepEqual(A.linuxCommand({ env: { APPIMAGE: "relative.AppImage" }, execPath: "/opt/Hermes Deck/hermes-deck", packaged: true, appPath }),
    ["/opt/Hermes Deck/hermes-deck", "--autostart"], "a relative APPIMAGE is not trusted");
  assert.deepEqual(A.linuxCommand({ env: {}, execPath: "/src/app/node_modules/electron/dist/electron", packaged: false, appPath }),
    ["/src/app/node_modules/electron/dist/electron", "/src/app", "--autostart"]);
});

test("autostart entry: the file follows XDG_CONFIG_HOME; a dev run has its own name", () => {
  assert.equal(A.linuxFile({ env: {}, home: "/home/u", packaged: true }), "/home/u/.config/autostart/hermes-deck.desktop");
  assert.equal(A.linuxFile({ env: { XDG_CONFIG_HOME: "/cfg" }, home: "/home/u", packaged: true }), "/cfg/autostart/hermes-deck.desktop");
  assert.equal(A.linuxFile({ env: { XDG_CONFIG_HOME: "cfg" }, home: "/home/u", packaged: false }), "/home/u/.config/autostart/hermes-deck-dev.desktop");
});

test("autostart entry: on writes it, off removes it, and the state is what the desktop would do", () => {
  const dir = tmp();
  const o = { env: { XDG_CONFIG_HOME: dir, APPIMAGE: "/home/u/Hermes Deck.AppImage" }, home: dir, packaged: true, execPath: "/tmp/.mount_a/hermes-deck" };
  const file = path.join(dir, "autostart", "hermes-deck.desktop");
  assert.equal(A.linuxState(o), false, "no entry yet");
  A.linuxApply(true, o);
  assert.equal(A.readEntry(fs.readFileSync(file, "utf8")).exec, "\"/home/u/Hermes Deck.AppImage\" --autostart");
  assert.equal(A.linuxState(o), true);
  // switched off in GNOME's Startup Applications, or hidden by another tool: the Deck's switch shows off
  const text = fs.readFileSync(file, "utf8");
  fs.writeFileSync(file, text.replace("X-GNOME-Autostart-enabled=true", "X-GNOME-Autostart-enabled=false"));
  assert.equal(A.linuxState(o), false);
  fs.writeFileSync(file, `${text}Hidden=true\n`);
  assert.equal(A.linuxState(o), false);
  A.linuxApply(true, o); // on again in the Deck really turns it on
  assert.equal(A.linuxState(o), true);
  A.linuxApply(false, o);
  assert.equal(fs.existsSync(file), false);
  assert.equal(A.linuxState(o), false);
  A.linuxApply(false, o); // off twice is fine
  fs.rmSync(dir, { recursive: true, force: true });
});

test("autostart entry: a moved AppImage gets its new path at the next start; a disabled entry is left alone", () => {
  const dir = tmp();
  const o = { env: { XDG_CONFIG_HOME: dir, APPIMAGE: "/old/Deck.AppImage" }, home: dir, packaged: true, execPath: "/tmp/.mount_a/hermes-deck" };
  const file = path.join(dir, "autostart", "hermes-deck.desktop");
  A.linuxApply(true, o);
  const moved = { ...o, env: { ...o.env, APPIMAGE: "/new/Deck.AppImage" } };
  assert.equal(A.linuxState(moved), true);
  assert.equal(A.readEntry(fs.readFileSync(file, "utf8")).exec, "/new/Deck.AppImage --autostart");
  const off = fs.readFileSync(file, "utf8").replace("enabled=true", "enabled=false").replace("/new/", "/older/");
  fs.writeFileSync(file, off);
  assert.equal(A.linuxState(moved), false);
  assert.equal(fs.readFileSync(file, "utf8"), off, "reading a disabled entry writes nothing");
  fs.rmSync(dir, { recursive: true, force: true });
});

test("autostart entry: keys outside [Desktop Entry] and a missing Exec do not count", () => {
  assert.deepEqual(A.readEntry("[Desktop Entry]\nExec=/x --autostart\n[Desktop Action a]\nHidden=true\nExec=/y\n"), { exec: "/x --autostart", enabled: true });
  assert.deepEqual(A.readEntry("[Desktop Entry]\nName=x\n"), { exec: "", enabled: false });
  assert.deepEqual(A.readEntry(""), { exec: "", enabled: false });
});
