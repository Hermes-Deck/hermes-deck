# Hermes Deck on Linux

The desktop app runs on Linux x64 and arm64. This page covers what to install, what works differently from Windows
and macOS, and what has and has not been tried.

## Install

Download from [Releases](https://github.com/Hermes-Deck/hermes-deck/releases/latest) and check the file against
`SHA256SUMS.txt` (`sha256sum <file>`).

| File | For | Updates |
|---|---|---|
| `Hermes-Deck-<version>-linux-x86_64.AppImage` / `-linux-arm64.AppImage` | Any distribution. `chmod +x` it and start it. | In the app: it replaces its own file |
| `Hermes-Deck-<version>-linux-amd64.deb` / `-linux-arm64.deb` | Debian, Ubuntu and relatives: `sudo apt install ./<file>` (menu entry, icons, dependencies) | The app downloads and checks the new package; you install it |
| `Hermes-Deck-<version>-linux-x64.tar.gz` / `-linux-arm64.tar.gz` | Everything else: unpack anywhere, run `hermes-deck` | The app downloads and checks the new archive; you unpack it |

Notes:

- **AppImage and FUSE.** An AppImage needs FUSE 2 (`libfuse2`; on Ubuntu 24.04 the package is `libfuse2t64`). Without
  it, run the file with `--appimage-extract-and-run`.
- **Sandbox on Ubuntu 23.10 and newer.** These releases restrict unprivileged user namespaces, which Chromium's
  sandbox uses. The deb's install script handles it (an AppArmor profile on Ubuntu 24.04 and newer, a setuid sandbox
  helper where user namespaces are off). The AppImage started as it is on Ubuntu 24.04 when tried; if a tar.gz
  copy refuses to start with a sandbox error, prefer the deb rather than `--no-sandbox`.
- **Secrets.** The relay token, the Telegram session and the device key are encrypted with the desktop's keyring
  (GNOME Keyring, KWallet or another Secret Service provider). Without one, Settings warns that storage is weak, and
  saving a Telegram session is refused.
- **Tray icon.** GNOME needs the AppIndicator extension (Ubuntu ships it). Without a tray, turn off **Keep running
  in tray on close**, or reopen the window by starting the app again.

## What differs on Linux

| Feature | On Linux |
|---|---|
| Start at login | An XDG autostart entry, `~/.config/autostart/hermes-deck.desktop`, started with `--autostart`. An AppImage registers the AppImage file itself, so moving the file means switching it off and on again. |
| Updates | See the table above and [updating.md](updating.md). **Update from source** builds one AppImage and is offered to AppImage installs only. |
| Taskbar | New activity sets the window's "demands attention" hint. The unread count uses the launcher API (Ubuntu's dock, KDE Plasma, Dash to Dock) and needs the installed menu entry, so the deb shows it; other desktops show none. |
| Status pet | Works on X11. Linux gives a click-through window no pointer events, so the app reads the pointer position while the pet is shown (every 80 ms) to know when the pointer is on it. |
| Wayland | In a Wayland session the app runs through XWayland (it restarts itself once at start with `--ozone-platform=x11`). The pet's placement and always-on-top, the global Stop shortcut and desktop control need X11. Pass `--ozone-platform=wayland` to force native Wayland; those features are then limited. |
| Desktop control | Works for X11 windows through the pinned cua-driver 0.33.3 (**Settings → This device** installs it under the app's data folder). In a Wayland session only XWayland windows can be listed and handed over. |
| Driver verification | Linux driver builds carry no publisher signature the app could check. The download must match the SHA-256 pinned in `app/main/cua/pins.js`, the installed binary's hash is recorded and compared on every start, and a driver the app did not install is never run. |
| App identity for a grant | The program behind a window is `/proc/<pid>/exe`. A grant covers that executable, so apps that share one (several scripts on one interpreter, Flatpak wrappers) are not told apart by the driver; the relay still pins an agent to the one window you chose. |
| Window capture | **Attach window capture** needs the driver installed (as on macOS). The window in front is the topmost X11 window that is not the Deck's. |

## Build from source

```bash
cd app
npm ci
npm start                 # run from source
npm run dist:linux        # AppImage, deb and tar.gz for x64 and arm64, into app/dist/
npm run dist:appimage     # only the AppImage for this machine's architecture
```

Both architectures build on an x64 machine.

## What was tried

Tried while porting, on Ubuntu 24.04 x64 under Xvfb with the openbox window manager:

- the app tests and relay tests;
- building all six packages; starting the app from source and from the packaged build, first-run setup, a chat;
- the status pet: hover, click-through around it;
- desktop control with the real cua-driver 0.33.3: install, the window list, a grant's bounded daemon, a click
  delivered to the granted window, refusals outside the grant, the window capture;
- the AppImage swap helper (run for real against stand-in files, both the success and the roll-back path).

Not tried yet: a real GNOME or KDE session, a real Wayland session, the tray and notifications on a real desktop,
the launcher count, an arm64 machine, and distributions other than Ubuntu. Reports are welcome.
