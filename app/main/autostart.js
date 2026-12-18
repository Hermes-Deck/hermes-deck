"use strict";
// G2: start Hermes Deck when the user logs in. The OS holds the real state (the user can also switch it
// off in Task Manager or System Settings), so desktop.js reads it back on every start instead of
// trusting settings.json.
//   Windows: a value under HKCU\Software\Microsoft\Windows\CurrentVersion\Run that starts this exe with
//            --autostart. A dev run registers electron.exe with the app folder as its first argument.
//   macOS:   a login item for the .app bundle. Packaged builds only: a dev run would register the bare
//            Electron.app from node_modules, which opens Electron's default window instead of the deck.
//   Linux:   an XDG autostart entry, <config>/autostart/hermes-deck.desktop, that starts this app with
//            --autostart (Electron has no login item API there). An AppImage registers the .AppImage file itself
//            (its mounted copy has a new path on every start); a dev run registers the electron binary with the
//            app folder, under its own file name. GNOME, KDE, Xfce, Cinnamon and MATE all read that folder.
const { app } = require("electron");
const fs = require("fs");
const os = require("os");
const path = require("path");

const FLAG = "--autostart";
const IS_WIN = process.platform === "win32";
const IS_MAC = process.platform === "darwin";
const IS_LINUX = process.platform === "linux";
// Run value name. The NSIS uninstaller (build/installer.nsh) deletes the packaged one, so keep them equal.
const RUN_NAME = app.isPackaged ? "Hermes Deck" : "Hermes Deck (dev)";

/** "ok" when the switch works here; "mac-dev" (unpackaged macOS run) or "unsupported" otherwise. */
function support() {
  if (IS_WIN) return "ok";
  if (IS_MAC) return app.isPackaged ? "ok" : "mac-dev";
  if (IS_LINUX) return "ok";
  return "unsupported";
}

// --- Linux: the XDG autostart entry -----------------------------------------------------------------
/** One Exec argument, quoted by the Desktop Entry rules (reserved characters, then the string escapes). */
function execArg(a) {
  const s = String(a);
  const quoted = /^[A-Za-z0-9_@+=:,./-]+$/.test(s) ? s : `"${s.replace(/(["`$\\])/g, "\\$1")}"`;
  return quoted.replace(/\\/g, "\\\\").replace(/%/g, "%%");
}

/** The autostart entry's text for a command (argv[0] is the program). */
function desktopEntry({ argv, name }) {
  return [
    "[Desktop Entry]",
    "Type=Application",
    `Name=${String(name).replace(/[\r\n]/g, " ")}`,
    `Exec=${argv.map(execArg).join(" ")}`,
    "Icon=hermes-deck",
    "Terminal=false",
    "StartupWMClass=hermes-deck",
    "X-GNOME-Autostart-enabled=true",
    "",
  ].join("\n");
}

/** What an autostart entry says: its Exec line and whether the desktop will run it at login. */
function readEntry(text) {
  const out = { exec: "", enabled: true };
  let main = false;
  for (const raw of String(text || "").split(/\r?\n/)) {
    const line = raw.trim();
    if (line.startsWith("[")) { main = line === "[Desktop Entry]"; continue; }
    const m = main ? /^([A-Za-z0-9-]+)\s*=\s*(.*)$/.exec(line) : null;
    if (!m) continue;
    if (m[1] === "Exec") out.exec = m[2];
    // Hidden: the spec's "deleted"; the GNOME key is what its Startup Applications switch (and Tweaks) writes
    else if ((m[1] === "Hidden" && m[2] === "true") || (m[1] === "X-GNOME-Autostart-enabled" && m[2] === "false")) out.enabled = false;
  }
  if (!out.exec) out.enabled = false;
  return out;
}

/** The command a login should run: the AppImage file, the installed binary, or electron + the app folder. */
function linuxCommand({ env = process.env, execPath = process.execPath, packaged = app.isPackaged, appPath = () => app.getAppPath() } = {}) {
  if (packaged) return [env.APPIMAGE && path.isAbsolute(env.APPIMAGE) ? env.APPIMAGE : execPath, FLAG];
  return [execPath, appPath(), FLAG];
}

function linuxFile({ env = process.env, home = os.homedir(), packaged = app.isPackaged } = {}) {
  const config = env.XDG_CONFIG_HOME && path.isAbsolute(env.XDG_CONFIG_HOME) ? env.XDG_CONFIG_HOME : path.join(home, ".config");
  return path.join(config, "autostart", packaged ? "hermes-deck.desktop" : "hermes-deck-dev.desktop");
}

/** true when the entry exists and is enabled. A moved or updated AppImage gets its new path written in. */
function linuxState(o = {}) {
  const file = linuxFile(o);
  let entry;
  try {
    entry = readEntry(fs.readFileSync(file, "utf8"));
  } catch {
    return false;
  }
  if (!entry.enabled) return false;
  const text = desktopEntry({ argv: linuxCommand(o), name: RUN_NAME });
  if (entry.exec !== readEntry(text).exec) fs.writeFileSync(file, text, { mode: 0o644 });
  return true;
}

function linuxApply(on, o = {}) {
  const file = linuxFile(o);
  if (!on) return fs.rmSync(file, { force: true });
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, desktopEntry({ argv: linuxCommand(o), name: RUN_NAME }), { mode: 0o644 });
}

/**
 * Windows: the command the Run value holds, given the same way to set and get. Electron 44 quotes the exe
 * and every argument itself (so the app folder goes in bare, despite the typings' advice), but its lookup
 * splits an unquoted exe path at the first space ("Hermes Deck.exe"); a quoted path is matched in every
 * version (Electron strips the quotes before writing).
 */
function winOptions() {
  return {
    path: `"${process.execPath}"`,
    args: app.isPackaged ? [FLAG] : [app.getAppPath(), FLAG],
  };
}

/** true when the OS will start the deck at the next login. */
function state() {
  if (support() !== "ok") return false;
  try {
    if (IS_WIN) {
      const items = app.getLoginItemSettings(winOptions()).launchItems || [];
      // enabled = false when the user switched it off in Task Manager / Settings > Apps > Startup
      return items.some((i) => i.name === RUN_NAME && i.scope === "user" && i.enabled);
    }
    if (IS_LINUX) return linuxState();
    return !!app.getLoginItemSettings().openAtLogin;
  } catch (e) {
    console.error(`autostart: ${e.message}`);
    return false;
  }
}

/** Turns login start on or off; returns the state the OS reports afterwards. */
function apply(on) {
  if (support() !== "ok") return false;
  try {
    // enabled: true also clears a Task Manager "disabled" mark, so switching on in the deck really turns it on
    if (IS_WIN) app.setLoginItemSettings({ openAtLogin: !!on, enabled: true, name: RUN_NAME, ...winOptions() });
    else if (IS_LINUX) linuxApply(!!on);
    else app.setLoginItemSettings({ openAtLogin: !!on });
  } catch (e) {
    console.error(`autostart: ${e.message}`);
  }
  return state();
}

/** true when this process was started by the login item, not by the user. */
function launchedAtLogin() {
  if (IS_WIN || IS_LINUX) return process.argv.includes(FLAG);
  if (IS_MAC && app.isPackaged) {
    try {
      return !!app.getLoginItemSettings().wasOpenedAtLogin;
    } catch {
      return false;
    }
  }
  return false;
}

module.exports = { support, state, apply, launchedAtLogin, execArg, desktopEntry, readEntry, linuxCommand, linuxFile, linuxState, linuxApply };
