"use strict";
// Linux: which display server the Deck asks for (main/linux-session.js).
const test = require("node:test");
const assert = require("node:assert/strict");
const { ozonePlatform, displayServer } = require("../main/linux-session");

const argv = ["/opt/Hermes Deck/hermes-deck"];

test("display server: a Wayland session with XWayland runs the Deck on X11", () => {
  assert.equal(ozonePlatform({ platform: "linux", env: { XDG_SESSION_TYPE: "wayland", WAYLAND_DISPLAY: "wayland-0", DISPLAY: ":0" }, argv }), "x11");
  assert.equal(ozonePlatform({ platform: "linux", env: { WAYLAND_DISPLAY: "wayland-1", DISPLAY: ":1" }, argv }), "x11", "a session that only sets the socket");
});

test("display server: X11 sessions, pure Wayland and other systems are left alone", () => {
  assert.equal(ozonePlatform({ platform: "linux", env: { XDG_SESSION_TYPE: "x11", DISPLAY: ":0" }, argv }), null);
  assert.equal(ozonePlatform({ platform: "linux", env: { DISPLAY: ":99" }, argv }), null);
  assert.equal(ozonePlatform({ platform: "linux", env: { XDG_SESSION_TYPE: "wayland", WAYLAND_DISPLAY: "wayland-0" }, argv }), null, "no X server to use");
  assert.equal(ozonePlatform({ platform: "linux", env: { XDG_SESSION_TYPE: "wayland", WAYLAND_DISPLAY: "wayland-0", DISPLAY: "" }, argv }), null);
  for (const platform of ["win32", "darwin"]) assert.equal(ozonePlatform({ platform, env: { XDG_SESSION_TYPE: "wayland", DISPLAY: ":0" }, argv }), null);
});

test("display server: a choice on the command line always wins, so the restart happens once", () => {
  const env = { XDG_SESSION_TYPE: "wayland", WAYLAND_DISPLAY: "wayland-0", DISPLAY: ":0" };
  for (const flag of ["--ozone-platform=x11", "--ozone-platform=wayland", "--ozone-platform-hint=auto", "--ozone-platform-hint=wayland"]) {
    assert.equal(ozonePlatform({ platform: "linux", env, argv: [...argv, "--autostart", flag] }), null, flag);
  }
  // the restarted process carries the first run's answer
  assert.equal(ozonePlatform({ platform: "linux", env, argv: [...argv, `--ozone-platform=${ozonePlatform({ platform: "linux", env, argv })}`] }), null);
  assert.equal(ozonePlatform({ platform: "linux", env, argv: [...argv, "--ozone-platformx=1"] }), "x11", "only the real switches count");
});

test("display server: what the running process uses", () => {
  const wayland = { XDG_SESSION_TYPE: "wayland", WAYLAND_DISPLAY: "wayland-0" };
  assert.equal(displayServer({ platform: "linux", env: { DISPLAY: ":0" }, argv }), "x11");
  assert.equal(displayServer({ platform: "linux", env: wayland, argv }), "wayland");
  assert.equal(displayServer({ platform: "linux", env: { ...wayland, DISPLAY: ":0" }, argv: [...argv, "--ozone-platform=x11"] }), "x11");
  assert.equal(displayServer({ platform: "linux", env: { ...wayland, DISPLAY: ":0" }, argv: [...argv, "--ozone-platform=wayland"] }), "wayland");
  assert.equal(displayServer({ platform: "win32", env: {}, argv }), "");
});
