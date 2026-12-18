"use strict";
// Pinned cua-driver builds. The Deck downloads only what is listed here, refuses any file whose size or
// SHA-256 differs, checks the publisher's code signature before it runs anything, and never follows "latest".
// One entry per platform:
//   { version, platform: "win32-x64" | "win32-arm64" | "darwin-arm64" | "darwin-x64" | "darwin-universal" |
//     "linux-x64" | "linux-arm64", url: "https://…", sha256: "<64 hex>", size: <bytes>,
//     signer: "<Authenticode signer CN>" (Windows) | teamId: "<Apple team id>" (macOS) }
// Linux binaries carry no code signature an installer could check offline: there the pinned SHA-256 of the
// archive is the whole check at install time, and the driver binary's own hash is recorded and compared on
// every start (installer.js). Both Linux hashes below are the ones in the release's SHA256SUMS.
// Versions must include trycua/cua#3299 (bounded app scoping).

const PINS = [
  {
    version: "0.33.3",
    platform: "win32-x64",
    url: "https://github.com/trycua/cua/releases/download/cua-driver-rs-v0.33.3/cua-driver-rs-0.33.3-windows-x86_64.zip",
    sha256: "a0ccee0acc027ea95f639c125fde671e0934a60cf3e2c5e2bbfaf7fc35afdd29",
    size: 31016817,
    signer: "Cua AI, Inc.", // every .exe/.dll/.node in the zip is Authenticode-signed by this publisher
  },
  {
    version: "0.33.3",
    platform: "darwin-universal",
    url: "https://github.com/trycua/cua/releases/download/cua-driver-rs-v0.33.3/cua-driver-rs-0.33.3-darwin-universal.tar.gz",
    sha256: "e4d5a6c2f8b1dff776bc7260717b723d753c3deeb020469a6eb85eacf862bfca",
    size: 75255030,
    teamId: "YCK386LBJ7", // Cua AI, Inc.; universal bundle verified with codesign and Gatekeeper on macOS
  },
  {
    version: "0.33.3",
    platform: "linux-x64",
    url: "https://github.com/trycua/cua/releases/download/cua-driver-rs-v0.33.3/cua-driver-rs-0.33.3-linux-x86_64.tar.gz",
    sha256: "ec3e2816bc0321ba6c606b59b9cfc1eb6d08ce51029e9169114058d1131de420",
    size: 34434832,
  },
  {
    version: "0.33.3",
    platform: "linux-arm64",
    url: "https://github.com/trycua/cua/releases/download/cua-driver-rs-v0.33.3/cua-driver-rs-0.33.3-linux-arm64.tar.gz",
    sha256: "ae0697ed784e042707eba80d854d5e68372ead545f83ad5f04ef1ca987daa4c2",
    size: 34281109,
  },
];

module.exports = { PINS };
