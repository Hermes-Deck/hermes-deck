"use strict";
// Linux only: which display server the Deck's windows use.
//
// In a Wayland session Electron (38+) draws through Wayland itself. The Deck needs things that protocol does not give
// an ordinary app: the status pet places its own window, stays above the others and follows the pointer; desktop
// control lists, raises and captures other apps' windows; the Stop shortcut (Ctrl+Alt+Shift+S) has to work while
// another app has the keyboard. All of that works through XWayland, the X server every Wayland desktop runs for
// older apps, so the Deck asks for X11 whenever one is there. With no X server (a pure Wayland session) it starts
// on Wayland and the features above are limited. An explicit --ozone-platform or --ozone-platform-hint on the command
// line always wins. Pure Node (no electron import), so app/test/linux-session.test.js covers the decision.

/**
 * The --ozone-platform value to add, or null to leave Electron's own choice.
 * @param {{platform?: string, env?: object, argv?: string[]}} o
 */
function ozonePlatform({ platform = process.platform, env = process.env, argv = process.argv } = {}) {
  if (platform !== "linux") return null;
  if (argv.some((a) => /^--ozone-platform(-hint)?(=|$)/.test(a))) return null; // the user chose
  const wayland = env.XDG_SESSION_TYPE === "wayland" || !!env.WAYLAND_DISPLAY;
  if (!wayland) return null; // an X11 session (or a console): Electron picks X11 on its own
  return env.DISPLAY ? "x11" : null; // no XWayland: Wayland is all there is
}

/** "x11" | "wayland" | "" (not Linux): what the windows of this process use, for diagnostics and feature notes. */
function displayServer({ platform = process.platform, env = process.env, argv = process.argv } = {}) {
  if (platform !== "linux") return "";
  const flag = argv.map((a) => /^--ozone-platform=(.+)$/.exec(a)).find(Boolean);
  if (flag) return flag[1] === "wayland" ? "wayland" : "x11";
  return (env.XDG_SESSION_TYPE === "wayland" || !!env.WAYLAND_DISPLAY) && !env.DISPLAY ? "wayland" : "x11";
}

module.exports = { ozonePlatform, displayServer };
