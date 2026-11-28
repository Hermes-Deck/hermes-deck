"""hermes-deck, bridge part: native Hermes observation and the local control socket.

The plugin entry point calls start();
a control socket that cannot start is logged and removed on unload.

In the Hermes process this module:
  - keeps metadata snapshots of the live sessions it observes (state, model, tool names, bounded titles,
    context use; never prompts, tool arguments or results) in <HERMES_HOME>/hermes-deck/processes/<pid>.json;
  - opens a private Unix socket <HERMES_HOME>/hermes-deck/control-<pid>-<id>.sock (mode 0600) that stream.py
    relays Hermes Deck's JSON-RPC requests to: native steer/redirect/interrupt of the running agent,
    read-only history, and an allowlist of Hermes' own TUI-gateway methods.
The stream discovers this runtime layout only.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import sys
import threading
import time
import weakref
import socket
import uuid
import contextvars
import hashlib
import shlex
import asyncio
import re
import base64
import binascii
import errno
import shutil
import stat as statmod
import tempfile
import math
from collections import OrderedDict, deque
from contextlib import contextmanager, nullcontext
from pathlib import Path

logger = logging.getLogger(__name__)
SCHEMA = "hermes-deck.v1"
HOOKS = ("pre_llm_call", "pre_tool_call", "post_tool_call", "subagent_start", "subagent_stop", "on_session_end",
         "api_request_error", "pre_transcription")
# A turn that ends through an early return (provider retries exhausted, non-retryable client error, content policy
# block) never reaches finalize_turn, so Hermes fires no on_session_end for it. A node that still claims
# thinking/working is demoted once a real "no turn is running" signal (see Observer._turn_running) has held this long.
TURN_GRACE = 15.0
# TUI-gateway methods Hermes Deck's bridge (app/main/bridge.js) sends through the gateway socket.
# session.messages and native.* have their own handlers below; config.set is checked by allowed_request.
DECK_METHODS = {"session.create", "session.list", "session.resume", "session.interrupt", "prompt.submit", "request.answer",
                "model.options", "session.usage",
                # Botlar (the Deck's Hermes Desktop-style bot roster): two reads and one narrow write, each
                # constrained further by allowed_request / avatar_refusal below.
                "profiles.list", "profiles.get_asset", "session.title",
                # Delete one stored session from the rail's context menu (Hermes refuses a live one with 4023);
                # session.close first releases an idle runtime session this Deck resumed (also in DESK_METHODS).
                "session.delete", "session.close",
                # Session browser (all sessions of every profile): archive/unarchive one stored session and branch a
                # stored session into a new one (\"Continue here\" for a messaging-platform session). Both are
                # constrained further by allowed_request. deck.session_index / deck.session_rename have native
                # handlers below (like session.messages) and are not gateway methods.
                "session.archive", "session.branch_stored",
                # Sub-agent detail (the Deck's Agents tab): the roster and a live child's transcript tail (reads,
                # replies completed by enrich_subagent_reply), steer and interrupt (a click each). Hermes checks that
                # the child belongs to the caller's session; allowed_request checks the shapes.
                "subagent.list", "subagent.tail", "subagent.steer", "subagent.interrupt",
                # The composer's "/" suggestions: Hermes' own slash-command palette for one profile (a read; the
                # Deck never passes a session, so no runtime session is resumed for it). allowed_request checks it.
                "commands.catalog",
                # Group Chat (Bot Mode rooms the gateway hosts, tui_gateway/methods_groups.py): reads of the room list,
                # one room's state and its log, and the click-driven writes create / send / rename / stop / approve /
                # retry / disband. allowed_request checks every shape (group_params_ok); Hermes checks the rest.
                "groups.capabilities", "groups.list", "groups.state", "groups.log", "groups.create", "groups.send",
                "groups.rename", "groups.stop", "groups.approve", "groups.retry", "groups.disband"}
# Also allowed so an existing Hermes Desk install keeps working against this plugin until Desk is retired.
DESK_METHODS = {"session.active_list", "session.close", "session.steer", "session.redirect",
                "session.events.since", "subagent.list", "subagent.interrupt", "subagent.steer", "subagent.tail",
                "approval.respond"}
ALLOWED_METHODS = DECK_METHODS | DESK_METHODS
LINEAGE_MAX = 512  # remembered subagent identities (a few KB each at most)
REASONING_LEVEL_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,23}$")
# config.set reasoning values the Deck may send for one session (hermes_constants.parse_reasoning_effort words)
SESSION_REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
# config.set fast values the Deck may send for one session (tui_gateway _set_fast words; Hermes refuses a tier the
# session's model does not offer). "auto"/"cold" and the toggle/status words are not offered by the Deck.
SESSION_FAST_MODES = frozenset({"normal", "fast", "ultrafast"})


def reasoning_effort_of(agent):
    """The reasoning level the live agent will request, as a short bounded label (or "").

    Hermes keeps it in ``agent.reasoning_config``: ``{"enabled": False}`` (thinking off) or
    ``{"enabled": True, "effort": "<level>"}``. A missing/empty config means "provider default", which is not a
    level we can name, so nothing is reported rather than a guess."""
    cfg = getattr(agent, "reasoning_config", None)
    if not isinstance(cfg, dict):
        return ""
    if cfg.get("enabled", True) is False:
        return "off"
    level = str(cfg.get("effort") or "").strip().lower()
    return level if REASONING_LEVEL_RE.match(level) else ""


def fast_tier_applies(agent, tier):
    """Whether Hermes sends this speed tier on the agent's model and route: the same gate its request builders and
    its own session info ask (hermes_cli.models.resolve_fast_mode_overrides), so a profile-wide fast setting is not
    shown on a model, proxy or local server that never receives it. Without that gate the tier is taken as set."""
    try:
        from hermes_cli.models import resolve_fast_mode_overrides
    except Exception:
        return True
    try:
        base_url = None
        if getattr(agent, "api_mode", None) == "anthropic_messages":
            base_url = getattr(agent, "_anthropic_base_url", None)
        base_url = base_url or getattr(agent, "base_url", None)
        return resolve_fast_mode_overrides(getattr(agent, "model", None), provider=getattr(agent, "provider", None) or None,
                                           base_url=base_url, tier="ultrafast" if tier == "ultrafast" else None) is not None
    except Exception:
        return False


def fast_mode_of(agent):
    """The speed tier of the live agent: "fast" (OpenAI priority processing / Anthropic fast mode), "ultrafast" or
    "normal". Hermes keeps it in ``agent.service_tier`` ("priority" / "ultrafast"); any other tier (auto, cold)
    reads as "normal" because the Deck offers no control for it."""
    tier = getattr(agent, "service_tier", None)
    tier = tier.strip().lower() if isinstance(tier, str) else ""
    mode = "ultrafast" if tier == "ultrafast" else "fast" if tier in {"priority", "fast"} else ""
    return mode if mode and fast_tier_applies(agent, mode) else "normal"


def submit_appshot(request, dispatch, transport):
    """One user send: native image staging + submit on the same runtime id, no host paths exposed."""
    rid, p = request.get("id"), request.get("params", {})
    error = lambda message: {"jsonrpc": "2.0", "id": rid, "error": {"code": 4000, "message": message}}
    if (not isinstance(p, dict) or set(p) != {"session_id", "text", "content_base64", "filename"}
            or not isinstance(p["session_id"], str) or not re.fullmatch(r"[\x21-\x7e]{1,512}", p["session_id"])
            or not isinstance(p["text"], str) or not p["text"].strip() or len(p["text"]) > 32000
            or not isinstance(p["filename"], str) or not re.fullmatch(r"[^/\\\x00-\x1f]{1,160}\.(png|jpg|jpeg)", p["filename"], re.I)
            or not isinstance(p["content_base64"], str) or len(p["content_base64"]) > 1333336):
        return error("Invalid window attachment")
    try:
        blob = base64.b64decode(p["content_base64"], validate=True)
    except (ValueError, binascii.Error):
        return error("Invalid image bytes")
    if not 0 < len(blob) <= 1000000 or not (blob.startswith(b"\x89PNG\r\n\x1a\n") or blob.startswith(b"\xff\xd8\xff")):
        return error("Window attachment must be PNG/JPEG up to 1 MB")
    native = lambda method, params: dispatch({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}, transport=transport)
    attached = native("image.attach_bytes", {"session_id": p["session_id"], "content_base64": p["content_base64"], "filename": p["filename"]})
    if not isinstance(attached, dict) or "error" in attached:
        return attached if isinstance(attached, dict) else error("Hermes image attachment is unavailable")
    result = attached.get("result")
    if not isinstance(result, dict) or result.get("attached") is not True or not isinstance(result.get("path"), str):
        return error("Hermes did not accept the image")
    accepted = False
    try:
        response = native("prompt.submit", {"session_id": p["session_id"], "text": p["text"]})
        accepted = isinstance(response, dict) and "result" in response and "error" not in response
        return response if isinstance(response, dict) else error("Hermes submit is unavailable")
    finally:
        if not accepted:
            # A rejected submit must not leave pixels queued for the next unrelated text message.
            native("image.detach", {"session_id": p["session_id"], "path": result["path"]})


# --- deck.attach_submit: one user message with any number of files -------------------------------------------
# The Deck's composer attaches anything (images, video, text, PDF, archives...). Limits are enforced again by
# the Deck (app/main/media.js HERMES_*) and by stream.py's line limit; all three must agree.
ATTACH_MAX_FILES = 10
ATTACH_FILE_MAX = 25 * 1024 * 1024        # per file, decoded (Hermes' own image.attach_bytes cap)
ATTACH_TOTAL_MAX = 50 * 1024 * 1024       # all files of one message, decoded
ATTACH_TEXT_MAX = 32000
# One request line: base64 of the total plus names, text and the JSON envelope. Only this method may exceed 64 KiB.
ATTACH_LINE_MAX = ATTACH_TOTAL_MAX * 4 // 3 + 256 * 1024
ATTACH_METHOD = "deck.attach_submit"
ATTACH_DEFAULT_TEXT = "Please look at the attached file(s)."
_ATTACH_NAME = re.compile(r"[^/\\\x00-\x1f]{1,160}")
_IMAGE_MAGIC = ((b"\x89PNG\r\n\x1a\n", ".png"), (b"\xff\xd8\xff", ".jpg"), (b"GIF87a", ".gif"), (b"GIF89a", ".gif"))


def _image_ext(blob):
    """The extension of a real raster image by its first bytes, else None (anything else is an ordinary file)."""
    for magic, ext in _IMAGE_MAGIC:
        if blob.startswith(magic):
            return ext
    if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return ".webp"
    return None


def submit_attachments(request, dispatch, transport):
    """One user send with files, on one runtime id and with no host path exposed.

    Images are queued with Hermes' image.attach_bytes (the model sees the pixels). Every other file, PDFs
    included, is staged with file.attach and referenced in the prompt by the returned `@file:` ref_text, so the
    agent can open it with its tools (pdf.attach would turn a PDF into at most 25 low-fidelity page images and
    needs pdftoppm). A failure anywhere detaches the images already queued: they must never ride along with the
    next unrelated message. Files already staged on disk by file.attach stay there; nothing is queued for them."""
    rid, p = request.get("id"), request.get("params", {})
    error = lambda message: {"jsonrpc": "2.0", "id": rid, "error": {"code": 4000, "message": message}}
    if (not isinstance(p, dict) or set(p) != {"session_id", "text", "files"}
            or not isinstance(p["session_id"], str) or not re.fullmatch(r"[\x21-\x7e]{1,512}", p["session_id"])
            or not isinstance(p["text"], str) or len(p["text"]) > ATTACH_TEXT_MAX
            or not isinstance(p["files"], list) or not 0 < len(p["files"]) <= ATTACH_MAX_FILES):
        return error("Invalid attachment request")
    files, total = [], 0
    for entry in p["files"]:
        if (not isinstance(entry, dict) or set(entry) != {"filename", "content_base64"}
                or not isinstance(entry["filename"], str) or not _ATTACH_NAME.fullmatch(entry["filename"])
                or not entry["filename"].strip(". ")
                or not isinstance(entry["content_base64"], str)
                or len(entry["content_base64"]) > ATTACH_FILE_MAX * 4 // 3 + 4):
            return error("Invalid attachment")
        try:
            blob = base64.b64decode(entry["content_base64"], validate=True)
        except (ValueError, binascii.Error):
            return error("Attachment is not valid base64")
        total += len(blob)
        if not blob:
            return error("Attachment is empty: " + entry["filename"])
        if len(blob) > ATTACH_FILE_MAX:
            return error("Attachment too large (25 MB per file): " + entry["filename"])
        if total > ATTACH_TOTAL_MAX:
            return error("Attachments too large (50 MB per message)")
        files.append((entry["filename"], entry["content_base64"], blob))
    native = lambda method, params: dispatch({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}, transport=transport)
    sid, queued, refs = p["session_id"], [], []

    def undo():
        for path in queued:
            try:
                native("image.detach", {"session_id": sid, "path": path})
            except Exception:
                logger.warning("Hermes Deck bridge: could not detach a queued image", exc_info=True)

    try:
        for filename, b64, blob in files:
            ext = _image_ext(blob)
            if ext:
                stem = Path(filename).stem or "image"
                reply = native("image.attach_bytes", {"session_id": sid, "content_base64": b64, "filename": stem + ext})
                result = reply.get("result") if isinstance(reply, dict) else None
                if not isinstance(reply, dict) or "error" in reply:
                    undo()
                    return reply if isinstance(reply, dict) else error("Hermes image attachment is unavailable")
                if not isinstance(result, dict) or result.get("attached") is not True or not isinstance(result.get("path"), str):
                    undo()
                    return error("Hermes did not accept the image")
                queued.append(result["path"])
            else:
                reply = native("file.attach", {"session_id": sid, "name": filename,
                                               "data_url": "data:application/octet-stream;base64," + b64})
                result = reply.get("result") if isinstance(reply, dict) else None
                if not isinstance(reply, dict) or "error" in reply:
                    undo()
                    return reply if isinstance(reply, dict) else error("Hermes file attachment is unavailable")
                if (not isinstance(result, dict) or result.get("attached") is not True
                        or not isinstance(result.get("ref_text"), str) or not result["ref_text"].strip()):
                    undo()
                    return error("Hermes did not accept the file")
                refs.append(result["ref_text"].strip())
    except BaseException:
        undo()
        raise
    text = p["text"].strip() or ATTACH_DEFAULT_TEXT
    prompt = "\n\n".join([text] + ["\n".join(refs)] if refs else [text])
    accepted = False
    try:
        response = native("prompt.submit", {"session_id": sid, "text": prompt})
        accepted = isinstance(response, dict) and "result" in response and "error" not in response
        return response if isinstance(response, dict) else error("Hermes submit is unavailable")
    finally:
        if not accepted:
            undo()


# --- deck.attach_staged: large attachments through the relay's disk spool -----------------------------------------
# The Deck streamed each file over HTTP to the relay on this host, which wrote it to <spool>/<id>.bin plus <id>.json
# ({v, id, name, mime, size, created, expires}; relay/src/uploads.js). This request is small: it names only the 48-hex
# ids. No path ever comes from the client: the spool folder is this host's own (HERMES_DECK_UPLOAD_DIR, default
# ~/.hermes-deck/uploads, the relay's DECK_UPLOAD_DIR), and each entry must be a regular file of this user whose size
# equals its metadata. A small image still goes to the model as pixels (image.attach_bytes, exactly as
# deck.attach_submit); every other file is MOVED (never read into memory) into the session's attachments folder under
# Hermes' own naming and referenced with the same `@file:` ref Hermes' file.attach builds. stream.py advertises the
# spool's same-host id in deck.version only when the live gateway's observer lists this feature (FEATURES).
STAGED_METHOD = "deck.attach_staged"
STAGED_TIMEOUT = 300     # stream.py DEADLINES: a cross-filesystem copy of up to 4 GB; app/main/bridge.js TIMING.staged
STAGED_IMAGE_MAX = ATTACH_FILE_MAX       # an image up to Hermes' image.attach_bytes cap goes as pixels
UPLOAD_DIR_ENV = "HERMES_DECK_UPLOAD_DIR"
# in this process's snapshot file; stream.py reads it (staged_supported, grant_supported)
FEATURES = ("attach_staged", "file_grant")
_UPLOAD_ID = re.compile(r"[a-f0-9]{48}")
_UPLOAD_META_MAX = 4096
_COPY_CHUNK = 1024 * 1024
# Hermes' own attachment helpers (tui_gateway/prompt_attachments.py, published onto tui_gateway.server by its
# register() -> method_ctx.bind_module) and the session lookup its attach methods use (server._sess_building).
_STAGED_HELPERS = ("_sess_building", "_session_home_dir", "_attachment_ref_path", "_format_ref_value", "_sanitize_attachment_name")


def upload_dir(environ=None):
    """The spool folder shared with the relay (relay/src/uploads.js uploadConfig)."""
    environ = os.environ if environ is None else environ
    return Path(environ.get(UPLOAD_DIR_ENV) or Path.home() / ".hermes-deck" / "uploads").expanduser()


def machine_id(read=None, hostname=None):
    """/etc/machine-id, then /var/lib/dbus/machine-id, then the host name (relay/src/uploads.js machineId)."""
    read = read or (lambda name: Path(name).read_text(encoding="utf-8"))
    for name in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            value = str(read(name)).strip()
        except (OSError, ValueError):
            continue
        if value:
            return value
    return (hostname or socket.gethostname)()


def upload_host_id(machine, real_dir):
    """Same-host proof shared with the relay (uploads.js hostIdFrom): 16 hex of sha256(tag, machine id, real folder)."""
    return hashlib.sha256(f"hermes-deck-uploads\0{machine}\0{real_dir}".encode("utf-8")).hexdigest()[:16]


def upload_host(directory=None, machine=None):
    """The spool's same-host id (creates the folder, mode 0700, so both sides hash one real path); None if unusable."""
    directory = Path(directory) if directory is not None else upload_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory.chmod(0o700)
        return upload_host_id(machine or machine_id(), os.path.realpath(directory))
    except OSError:
        return None


class StagedError(ValueError):
    """A staged upload that cannot be used; the message names what is wrong (never a path)."""


_NOFOLLOW = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def _open_staged(spool, upload):
    """(fd, stat) of <spool>/<upload>.bin: opened without following a link, a regular file of this user, its size equal
    to the size in <upload>.json. Anything else is refused."""
    try:
        mfd = os.open(spool / f"{upload}.json", _NOFOLLOW)
    except OSError:
        raise StagedError("Upload missing or expired") from None
    try:
        st = os.fstat(mfd)
        if not statmod.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > _UPLOAD_META_MAX:
            raise StagedError("Invalid upload")
        meta = json.loads(os.read(mfd, _UPLOAD_META_MAX + 1))
    except (OSError, ValueError) as exc:
        raise StagedError(str(exc) if isinstance(exc, StagedError) else "Invalid upload") from None
    finally:
        os.close(mfd)
    if (not isinstance(meta, dict) or meta.get("v") != 1 or meta.get("id") != upload
            or type(meta.get("size")) is not int or meta["size"] < 1):
        raise StagedError("Invalid upload")
    expires = meta.get("expires")
    if isinstance(expires, (int, float)) and not isinstance(expires, bool) and expires < time.time() * 1000:
        raise StagedError("Upload expired")
    try:
        fd = os.open(spool / f"{upload}.bin", _NOFOLLOW)
    except OSError:
        raise StagedError("Upload missing or not a regular file") from None
    try:
        st = os.fstat(fd)
        if not statmod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise StagedError("Upload is not a regular file of this user")
        if st.st_size != meta["size"]:
            raise StagedError("Upload size does not match its metadata")
    except BaseException:
        os.close(fd)
        raise
    return fd, st


def _read_all(fd, size):
    """A small staged file (an image up to STAGED_IMAGE_MAX) in memory, read from the checked descriptor."""
    parts, offset = [], 0
    while offset < size:
        chunk = os.pread(fd, min(_COPY_CHUNK, size - offset), offset)
        if not chunk:
            break
        parts.append(chunk)
        offset += len(chunk)
    if offset != size:
        raise StagedError("Upload changed while it was read")
    return b"".join(parts)


def _unique_target(root, name):
    """An exclusive placeholder root/name, then root/<stem>-2<suffix>, ... (Hermes' naming in
    prompt_attachments._stage_session_file_attachment): (path, fd of the empty placeholder)."""
    stem, suffix = Path(name).stem or "attachment", Path(name).suffix
    target, counter = root / name, 2
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    while True:
        try:
            return target, os.open(target, flags, 0o600)
        except FileExistsError:
            target = root / f"{stem}-{counter}{suffix}"
            counter += 1


def _move_into(fd, st, source, root, name):
    """Moves the checked spool file into root under a unique name: rename over our own empty placeholder (atomic, no
    copy); across filesystems (EXDEV) a 1 MiB-chunk copy from the checked descriptor, fsync, then the spool copy goes.
    Returns the target path."""
    root.mkdir(parents=True, exist_ok=True)
    target, out = _unique_target(root, name)
    try:
        try:
            os.rename(source, target)
            moved = os.stat(target, follow_symlinks=False)
            if (moved.st_dev, moved.st_ino) != (st.st_dev, st.st_ino):
                raise StagedError("Upload changed while it was moved")
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            copied = 0
            while True:
                chunk = os.pread(fd, _COPY_CHUNK, copied)
                if not chunk:
                    break
                view = memoryview(chunk)
                while view:
                    view = view[os.write(out, view):]
                copied += len(chunk)
            if copied != st.st_size:
                raise StagedError("Upload changed while it was copied")
            os.fsync(out)
            os.unlink(source)
    except BaseException:
        try:
            os.unlink(target)
        except OSError:
            pass
        raise
    finally:
        os.close(out)
    return target


def _drop_spool(spool, upload):
    """The spool entry is consumed: delete whatever is left of it (the relay's sweep never sees it again)."""
    for ext in (".bin", ".json"):
        try:
            os.unlink(spool / f"{upload}{ext}")
        except OSError:
            pass


def staged_helpers(server):
    """Hermes' attachment helpers when this Hermes has them all, else None (older Hermes: native fallback)."""
    helpers = {name: getattr(server, name, None) for name in _STAGED_HELPERS}
    return helpers if all(callable(f) for f in helpers.values()) else None


def attach_staged(request, dispatch, transport, server=None, spool=None):
    """One user send with files the relay staged on this host's disk; same prompt, defaults and undo as
    submit_attachments. A failure detaches the images already queued; files already moved stay in the session's
    attachments folder (as file.attach leaves them); spool entries not consumed yet are left for the Deck to delete."""
    rid, p = request.get("id"), request.get("params", {})
    error = lambda message, code=4000: {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}
    if (not isinstance(p, dict) or set(p) != {"session_id", "text", "files"}
            or not isinstance(p["session_id"], str) or not re.fullmatch(r"[\x21-\x7e]{1,512}", p["session_id"])
            or not isinstance(p["text"], str) or len(p["text"]) > ATTACH_TEXT_MAX
            or not isinstance(p["files"], list) or not 0 < len(p["files"]) <= ATTACH_MAX_FILES):
        return error("Invalid attachment request")
    entries, seen = [], set()
    for entry in p["files"]:
        if (not isinstance(entry, dict) or set(entry) != {"upload", "filename"}
                or not isinstance(entry["upload"], str) or not _UPLOAD_ID.fullmatch(entry["upload"]) or entry["upload"] in seen
                or not isinstance(entry["filename"], str) or not _ATTACH_NAME.fullmatch(entry["filename"])
                or not entry["filename"].strip(". ")):
            return error("Invalid attachment")
        seen.add(entry["upload"])
        entries.append((entry["upload"], entry["filename"]))
    if server is None:
        from tui_gateway import server
    spool = Path(spool) if spool is not None else upload_dir()
    native = lambda method, params: dispatch({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}, transport=transport)
    sid, opened = p["session_id"], []
    try:
        for upload, filename in entries:
            try:
                fd, st = _open_staged(spool, upload)
            except StagedError as exc:
                return error(f"{exc}: {filename}")
            opened.append((upload, filename, fd, st))
        helpers = staged_helpers(server)
        session = None
        if helpers:
            # The same lookup Hermes' own attach methods use: a session whose agent is still being built is resolved
            # (its attachments folder needs only creation-time fields) and its build is started, never waited for.
            session, err = helpers["_sess_building"]({"session_id": sid}, rid)
            if err:
                return err
        else:
            # An older Hermes without the helpers: what its native methods take today (<= 25 MB per file, in memory).
            big = next((f for _, f, _, st in opened if st.st_size > ATTACH_FILE_MAX), None)
            if big is not None:
                return error("This Hermes version takes at most 25 MB per file from Hermes Deck; update Hermes to send "
                             "larger files: " + big)
        return _submit_staged(p, sid, opened, spool, helpers, session, native, error)
    finally:
        for _, _, fd, _ in opened:
            os.close(fd)


def _submit_staged(p, sid, opened, spool, helpers, session, native, error):
    queued, refs = [], []

    def undo():
        for path in queued:
            try:
                native("image.detach", {"session_id": sid, "path": path})
            except Exception:
                logger.warning("Hermes Deck bridge: could not detach a queued image", exc_info=True)

    try:
        for upload, filename, fd, st in opened:
            ext = _image_ext(os.pread(fd, 16, 0))
            if ext and st.st_size <= STAGED_IMAGE_MAX:
                b64 = base64.b64encode(_read_all(fd, st.st_size)).decode("ascii")
                reply = native("image.attach_bytes", {"session_id": sid, "content_base64": b64, "filename": (Path(filename).stem or "image") + ext})
                result = reply.get("result") if isinstance(reply, dict) else None
                if not isinstance(reply, dict) or "error" in reply:
                    undo()
                    return reply if isinstance(reply, dict) else error("Hermes image attachment is unavailable")
                if not isinstance(result, dict) or result.get("attached") is not True or not isinstance(result.get("path"), str):
                    undo()
                    return error("Hermes did not accept the image")
                queued.append(result["path"])
            elif helpers:
                root = Path(helpers["_session_home_dir"](session, "attachments"))
                target = _move_into(fd, st, spool / f"{upload}.bin", root, helpers["_sanitize_attachment_name"](filename))
                refs.append("@file:" + helpers["_format_ref_value"](helpers["_attachment_ref_path"](session, target)))
            else:
                b64 = base64.b64encode(_read_all(fd, st.st_size)).decode("ascii")
                reply = native("file.attach", {"session_id": sid, "name": filename, "data_url": "data:application/octet-stream;base64," + b64})
                result = reply.get("result") if isinstance(reply, dict) else None
                if not isinstance(reply, dict) or "error" in reply:
                    undo()
                    return reply if isinstance(reply, dict) else error("Hermes file attachment is unavailable")
                if (not isinstance(result, dict) or result.get("attached") is not True
                        or not isinstance(result.get("ref_text"), str) or not result["ref_text"].strip()):
                    undo()
                    return error("Hermes did not accept the file")
                refs.append(result["ref_text"].strip())
            _drop_spool(spool, upload)
    except StagedError as exc:
        undo()
        return error(str(exc))
    except OSError:
        undo()
        logger.warning("Hermes Deck bridge: a staged attachment could not be moved", exc_info=True)
        return error("The attachment could not be moved into the session", 5000)
    except BaseException:
        undo()
        raise
    text = p["text"].strip() or ATTACH_DEFAULT_TEXT
    prompt = "\n\n".join([text, "\n".join(refs)] if refs else [text])
    accepted = False
    try:
        response = native("prompt.submit", {"session_id": sid, "text": prompt})
        accepted = isinstance(response, dict) and "result" in response and "error" not in response
        return response if isinstance(response, dict) else error("Hermes submit is unavailable")
    finally:
        if not accepted:
            undo()


def staged_reply(request, owner, emit, server=None, spool=None):
    """deck.attach_staged on its own thread (a copy across filesystems can take minutes; the connection's reader must
    stay free for approvals and interrupts), with the connection's transport bound like the inline attach methods."""
    if server is None:
        from tui_gateway import server
    from tui_gateway.transport import bind_transport, reset_transport
    token = bind_transport(owner)
    try:
        emit(attach_staged(request, server.dispatch, owner, server=server, spool=spool))
    except Exception:
        logger.warning("Hermes Deck bridge: staged attachments unavailable", exc_info=True)
        emit({"jsonrpc": "2.0", "id": request.get("id"), "error": {"code": 5000, "message": "Hermes Deck staged attachments unavailable"}})
    finally:
        reset_transport(token)


# --- request size limits per method -------------------------------------------------------------------------
# One request is one line. Only the methods below may exceed 64 KiB: deck.appshot (a PNG/JPEG, up to 2 MiB),
# deck.attach_submit (files) and deck.transcribe (one dictation clip). stream.py keeps an equal copy of these
# numbers (it is installed on its own); test_voice_files.py checks that both agree.
TRANSCRIBE_METHOD = "deck.transcribe"
TRANSCRIBE_MAX_BYTES = 25 * 1024 * 1024      # one clip, decoded (the Deck caps a recording at 120 s: well under 1 MB)
TRANSCRIBE_LINE_MAX = TRANSCRIBE_MAX_BYTES * 4 // 3 + 64 * 1024
FRAME_MAX = 2 * 1024 * 1024
SMALL_LINE_MAX = 65536
APPSHOT_METHOD = "deck.appshot"
FILE_METHOD = "deck.file_read"
LINE_MAX = {ATTACH_METHOD: ATTACH_LINE_MAX, TRANSCRIBE_METHOD: TRANSCRIBE_LINE_MAX}


def request_limit(method):
    """The longest request line (bytes) a method may send."""
    if method in LINE_MAX:
        return LINE_MAX[method]
    return FRAME_MAX if method == APPSHOT_METHOD else SMALL_LINE_MAX


def line_refused(length, head):
    """True when a line must be dropped before it is parsed. `head`: its first bytes, where the method name sits
    (the Deck writes {"jsonrpc","id","method",...} in that order), so an oversize line of any other kind is
    never even decoded."""
    if length > max(LINE_MAX.values()):
        return True
    return length > FRAME_MAX and not any(name.encode() in head for name in LINE_MAX)


# --- deck.transcribe: dictation, transcribed by Hermes' own STT ----------------------------------------------
# {audio_base64, mime} -> {text, provider}. The clip is written to a private temp file that is always removed and
# handed to tools.transcription_tools.transcribe_audio (config `stt:` decides the provider: local faster-whisper,
# a cloud one...). One clip at a time per Hermes process (local Whisper is heavy), off the connection's reader
# thread so a long transcription never holds up an interrupt or an approval on the same connection.
TRANSCRIBE_TIMEOUT = 100.0     # seconds before the Deck gets an error; the Deck itself waits 120 s
_TRANSCRIBE_SLOT = threading.Semaphore(1)


def _audio_ext(blob):
    """The extension of an audio container by its first bytes, else None. The name the Deck gives and the mime
    it sends are never trusted: Hermes picks its decoder from the extension."""
    if blob[:4] == b"\x1a\x45\xdf\xa3":
        return ".webm"
    if blob[:4] == b"OggS":
        return ".ogg"
    if blob[:4] == b"RIFF" and blob[8:12] == b"WAVE":
        return ".wav"
    if blob[4:8] == b"ftyp":
        return ".m4a"
    if blob[:4] == b"fLaC":
        return ".flac"
    if blob[:3] == b"ID3" or blob[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return ".mp3"
    return None


TRANSCRIBE_LANGUAGE = re.compile(r"[a-z]{2,3}")


def _language_ok(value):
    """No hint (absent) is fine and means auto-detect; a hint is a short lowercase ISO 639 code, nothing else."""
    return value is None or (isinstance(value, str) and TRANSCRIBE_LANGUAGE.fullmatch(value) is not None)


def transcribe_language(request):
    """The validated language hint of a deck.transcribe request, or None (auto-detect). There is no default."""
    p = request.get("params", {})
    value = p.get("language") if isinstance(p, dict) else None
    return value if isinstance(value, str) and TRANSCRIBE_LANGUAGE.fullmatch(value) else None


# Language hints by clip path. Hermes' transcribe_audio() has no language argument (its `pre_transcription` plugin hook
# is the supported way to set one), so the clip's private temp path is registered here for the duration of the call and
# Observer.pre_transcription hands it back to Hermes. Only this plugin's own clips are in the map.
_LANGUAGE_HINTS = {}
_LANGUAGE_LOCK = threading.Lock()


@contextmanager
def _language_hint(path, language):
    with _LANGUAGE_LOCK:
        _LANGUAGE_HINTS[path] = language
    try:
        yield
    finally:
        with _LANGUAGE_LOCK:
            _LANGUAGE_HINTS.pop(path, None)


def pre_transcription_hint(file_path="", **_):
    """Hermes `pre_transcription` hook: {"language": hint} for a Deck clip that carries one, else None (untouched)."""
    with _LANGUAGE_LOCK:
        language = _LANGUAGE_HINTS.get(str(file_path))
    return {"language": language} if language else None


def parse_transcribe(request):
    """(blob, ext, None) for a valid deck.transcribe request, else (None, None, error reply)."""
    rid, p = request.get("id"), request.get("params", {})
    error = lambda message: (None, None, {"jsonrpc": "2.0", "id": rid, "error": {"code": 4000, "message": message}})
    if (not isinstance(p, dict) or not {"audio_base64", "mime"} <= set(p) <= {"audio_base64", "mime", "language"}
            or not isinstance(p["mime"], str) or not _language_ok(p.get("language"))
            or not re.fullmatch(r"(audio|video)/[A-Za-z0-9.+-]{1,40}(;[ -~]{0,80})?", p["mime"])
            or not isinstance(p["audio_base64"], str) or not p["audio_base64"]
            or len(p["audio_base64"]) > TRANSCRIBE_MAX_BYTES * 4 // 3 + 4):
        return error("Invalid dictation request")
    try:
        blob = base64.b64decode(p["audio_base64"], validate=True)
    except (ValueError, binascii.Error):
        return error("Dictation audio is not valid base64")
    if not blob:
        return error("The recording is empty")
    if len(blob) > TRANSCRIBE_MAX_BYTES:
        return error("The recording is too large (25 MB at most)")
    ext = _audio_ext(blob)
    if ext is None:
        return error("Unsupported audio format")
    return blob, ext, None


@contextmanager
def profile_secret_scope(home):
    """Bind this profile's secret scope on the current (bare) thread. A multiplexing gateway
    (gateway.multiplex_profiles) fails closed on a credential read from a thread without a scope
    (UnscopedSecretError), and a cloud STT provider reads its API key. Same binding as events.py's quota
    worker; a no-op on a Hermes without secret scoping, or when a scope is already bound."""
    token = None
    try:
        from agent import secret_scope
        if secret_scope.current_secret_scope() is None:
            token = secret_scope.set_secret_scope(secret_scope.build_profile_secret_scope(Path(home)),
                                                  profile_home=str(home))
    except Exception:
        token = None
    try:
        yield
    finally:
        if token is not None:
            try:
                from agent import secret_scope
                secret_scope.reset_secret_scope(token)
            except Exception:
                logger.warning("Hermes Deck bridge: could not reset the secret scope", exc_info=True)


def _hermes_transcribe(path, language=None):
    """Hermes' STT for one clip. `language` (an explicit hint from the Deck) rides Hermes' public
    `pre_transcription` plugin hook: the hook may set `language` and the dispatcher passes it to the backend, so no
    private API is touched. The hint is scoped to this clip's temp file (the hook receives file_path), so concurrent
    Hermes transcriptions elsewhere never see it. Without a hint nothing is set and `stt.language` (auto-detect when
    empty) decides, exactly as before."""
    from tools.transcription_tools import transcribe_audio
    if not language:
        return transcribe_audio(path, source="deck")
    with _language_hint(path, language):
        return transcribe_audio(path, source="deck")


def _hermes_home():
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


def run_transcription(blob, ext, transcribe=None, home=None, language=None):
    """Transcribe one clip; the temp file (0600, in a 0700 directory) is removed whatever happens. Returns
    Hermes' result dict ({success, transcript, error?, provider?})."""
    directory = tempfile.mkdtemp(prefix="hermes-deck-stt-")
    try:
        path = os.path.join(directory, "dictation" + ext)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(blob)
        with profile_secret_scope(home if home is not None else _hermes_home()):
            if language:
                return (transcribe or _hermes_transcribe)(path, language=language)
            return (transcribe or _hermes_transcribe)(path)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def transcription_reply(rid, result):
    """The JSON-RPC reply for Hermes' transcribe_audio result. Provider errors are short and bounded; they can
    name a missing key or a disabled STT, which is what the owner needs to fix it."""
    if isinstance(result, dict) and result.get("success") and isinstance(result.get("transcript"), str):
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "text": result["transcript"].strip()[:32000], "provider": str(result.get("provider") or "")[:40]}}
    detail = result.get("error") if isinstance(result, dict) else None
    detail = re.sub(r"[\x00-\x1f\x7f]+", " ", detail).strip()[:300] if isinstance(detail, str) else ""
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": 4074, "message": detail or "Transcription failed"}}


def start_transcription(request, write, transcribe=None, home=None, timeout=None):
    """Handle a deck.transcribe request: validate here, transcribe on a worker thread, answer once through
    `write` (a result, an error, or a timeout, whichever comes first). The slot is held until the worker really
    ends, so a stuck transcription never lets another one pile up behind it."""
    blob, ext, refused = parse_transcribe(request)
    if refused:
        return write(refused)
    rid, language = request.get("id"), transcribe_language(request)
    if not _TRANSCRIBE_SLOT.acquire(blocking=False):
        return write({"jsonrpc": "2.0", "id": rid, "error": {"code": 4073, "message": "Another dictation is being transcribed"}})
    answered, lock = [False], threading.Lock()

    def answer(reply):
        with lock:
            if answered[0]:
                return
            answered[0] = True
        timer.cancel()
        write(reply)

    def work():
        try:
            answer(transcription_reply(rid, run_transcription(blob, ext, transcribe=transcribe, home=home, language=language)))
        except BaseException:
            logger.warning("Hermes Deck bridge: dictation failed", exc_info=True)
            answer({"jsonrpc": "2.0", "id": rid, "error": {"code": 4074, "message": "Transcription failed"}})
        finally:
            _TRANSCRIBE_SLOT.release()

    timer = threading.Timer(TRANSCRIBE_TIMEOUT if timeout is None else timeout, lambda: answer(
        {"jsonrpc": "2.0", "id": rid, "error": {"code": 4074, "message": "Transcription timed out"}}))
    timer.daemon = True
    timer.start()
    threading.Thread(target=work, name="hermes-deck-stt", daemon=True).start()


# --- deck.file_read: files the agent offered in a session, to the Deck's download -----------------------------
# {session_id, path, offset, length, profile?} -> {name, size, mtime, offset, length, eof, data (base64)}.
# This is a file-read capability of the agent host, so it is narrow:
#   * the path must stand verbatim in an assistant message of that session's stored transcript (read-only):
#     the Deck can only fetch what the agent named;
#   * the real path must not be a credential or state location (denylist below, plus Hermes' own read guard when
#     this Hermes has one), the final component must not be a symlink, and it must be a regular file;
#   * a path the session's USER message names as an `@image:` / `@file:` directive line (what Hermes stores for
#     an attachment, whatever platform it came from) is readable too, but only below a Hermes attachment
#     directory (images/, attachments/, cache/images, cache/documents, ... of a Hermes home) and, for `@image:`,
#     only when the bytes are a real raster image. Anyone who can message the agent can type such a line, so this
#     second grant is narrower than the first (see user_ref_refusal);
#   * at most FILE_SIZE_MAX per file, FILE_CHUNK_MAX per call, and a per-connection rate budget;
#   * the file is opened with O_NOFOLLOW and pinned (device, inode, size, mtime) when first granted: a file
#     replaced or changed during a download is refused instead of delivered half old, half new.
FILE_CHUNK_MAX = 1024 * 1024
FILE_SIZE_MAX = 200 * 1024 * 1024
FILE_SCAN_PAGE, FILE_SCAN_PAGES = 100, 50          # newest 5,000 messages of the session are searched
FILE_GRANT_TTL, FILE_GRANTS_MAX = 600.0, 128
FILE_RATE_WINDOW, FILE_RATE_CALLS, FILE_RATE_BYTES = 60.0, 600, 512 * 1024 * 1024
# deck.file_grant {session_id, path, profile?} -> {id, name, size, mtime}: the same authorization as deck.file_read
# (FileReader.authorize, shared), then a short-lived download ticket <spool>/downloads/<id>.json for the relay on this
# host, which streams the pinned file straight from disk (relay/src/downloads.js GET /downloads/<id>, with Range).
# The ticket holds the real path and the pin (device, inode, size, mtime_ns); the relay re-opens the path with
# O_NOFOLLOW and refuses a file whose pin differs. dev, ino and mtime_ns are decimal strings (JSON numbers lose
# precision past 2**53); created/expires are epoch milliseconds (the relay's Date.now()).
FILE_GRANT_METHOD = "deck.file_grant"
FILE_GRANT_FEATURE = "file_grant"
DOWNLOAD_MAX_ENV = "HERMES_DECK_DOWNLOAD_MAX"
FILE_STREAM_MAX = 8 * 1024 * 1024 * 1024               # default per-file cap of a relay download (8 GiB)
DOWNLOAD_TTL = 15 * 60                                 # seconds a ticket stays usable (Range resumes reuse it)
DOWNLOAD_TICKETS_MAX = 64                              # live tickets; the oldest are pruned first
_DOWNLOAD_ENTRY = re.compile(r"([a-f0-9]{48})\.json(\.tmp)?")
_FILE_PATH = re.compile(r"/[^\x00-\x1f\x7f]{0,4094}")
_PATH_BEFORE = set(" \t\r\n`'\"([<{*_:>|,;=")
_PATH_AFTER = set(" \t\r\n`'\")]>}*_,;:!?|")
# names a download never serves, wherever they are
_DENY_COMPONENTS = {".ssh", ".aws", ".gnupg", ".kube", ".docker", ".azure", ".gcloud", ".config", ".mozilla",
                    ".password-store", ".gnome-keyring", "keyrings", "keychains", ".hermes-deck", ".netrc"}
_DENY_PREFIXES = ("/etc", "/proc", "/sys", "/dev", "/boot", "/run/secrets", "/var/lib", "/var/log", "/var/run")
_DENY_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx", ".jks", ".keystore", ".ppk", ".pgp", ".asc")
_DENY_NAMES = {".netrc", ".pgpass", ".npmrc", ".pypirc", ".git-credentials", ".htpasswd", ".envrc", "shadow",
               "gshadow", "authorized_keys", "credentials", "credentials.json", "client_secret.json",
               "secrets.json", "secrets.yaml", "secrets.yml", "service-account.json"}
_DENY_NAME_PREFIXES = ("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "client_secret")
_ENV_OK = {".env.example", ".env.sample", ".env.template", ".env.dist"}
# under every Hermes home (the active home, the root and each profile)
_HERMES_DENY = {".env", "auth.json", "auth.lock", ".anthropic_oauth.json", "config.yaml", "webhook_subscriptions.json",
                "google_token.json", "google_oauth_pending.json", "state.db", "state.db-wal", "state.db-shm",
                "state.db-journal", "kanban.db", "kanban.db-wal", "kanban.db-shm", "kanban.db-journal",
                "auth", "credentials", "pairing", "mcp-tokens", "vault", "sessions", "browser-profile", "hermes-deck"}


class FileError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def path_offered(text, path):
    """True when `path` stands in `text` as a whole path: after the start, whitespace, a quote/backtick, a bracket
    or `MEDIA:`, and before the end, whitespace, a quote/backtick, a closing bracket or sentence punctuation.
    /a/b.txt does not offer /a/b."""
    start = 0
    while True:
        at = text.find(path, start)
        if at < 0:
            return False
        before = text[at - 1] if at else " "
        end = at + len(path)
        after = text[end] if end < len(text) else " "
        if after == "." and (end + 1 >= len(text) or text[end + 1] in _PATH_AFTER):
            after = " "
        if before in _PATH_BEFORE and after in _PATH_AFTER:
            return True
        start = at + 1


# One directive line as Hermes persists it (agent/context_references.format_reference_value): bare, `x`, "x" or 'x'.
_USER_REF_LINE = re.compile(r"@(image|file):(`[^`\n]+`|\"[^\"\n]+\"|'[^'\n]+'|\S+)", re.IGNORECASE)
# The native-vision form of the same attachment (tui_gateway/session_history.py _IMAGE_HINT_RE).
_USER_HINT_LINE = re.compile(r"\[Image attached at: ([^\n\]]+)\]")
# Directories of a Hermes home that hold files Hermes itself stored for attachments (tui_gateway/prompt_attachments.py,
# gateway/platforms/base.py caches, including the legacy names get_hermes_dir still honours).
_ATTACHMENT_DIRS = ("images", "attachments", "cache/images", "cache/documents", "image_cache", "document_cache",
                    "cache/screenshots", "browser_screenshots")


def user_refs(text):
    """{absolute path: "image" | "file"} for every line of a user message that is exactly one `@image:` or `@file:`
    directive. An image directive wins when a path is named both ways. Relative refs name nothing the host could read."""
    found = {}
    for line in str(text).splitlines():
        hint = _USER_HINT_LINE.fullmatch(line.strip())
        if hint:
            path = hint.group(1).strip()
            if path.startswith("/") and _FILE_PATH.fullmatch(path):
                found[path] = "image"
            continue
        match = _USER_REF_LINE.fullmatch(line.strip())
        if not match:
            continue
        value = match.group(2)
        path = value[1:-1] if value[0] in "`\"'" else value
        if path.startswith("/") and _FILE_PATH.fullmatch(path):
            kind = match.group(1).lower()
            found[path] = "image" if found.get(path) == "image" else kind
    return found


def attachment_dirs(roots=None):
    """The resolved attachment directories of every Hermes home (read at call time)."""
    out = []
    for root in (_hermes_roots() if roots is None else roots):
        for sub in _ATTACHMENT_DIRS:
            try:
                resolved = os.path.realpath(os.path.join(str(root), sub))
            except (OSError, ValueError):
                continue
            if resolved not in out:
                out.append(resolved)
    return out


def user_ref_refusal(real, kind, fd, roots=None):
    """Why a file named only by a user's `@image:` / `@file:` line may not be read, or None."""
    if not any(real.startswith(d + "/") for d in attachment_dirs(roots)):
        return "outside the Hermes attachment folders"
    if kind == "image" and _image_ext(os.pread(fd, 16, 0)) is None:
        return "not a raster image"
    return None


def _message_text(message):
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b if isinstance(b, str) else b["text"] for b in content
                         if isinstance(b, str) or (isinstance(b, dict) and isinstance(b.get("text"), str)
                                                   and b.get("type", "text") in ("text", "output_text")))
    return ""


def _hermes_roots():
    """Every Hermes home: the active one, the shared root and each profile (read at call time)."""
    roots = []
    try:
        from hermes_constants import get_default_hermes_root, get_hermes_home
        for getter in (get_hermes_home, get_default_hermes_root):
            roots.append(Path(getter()))
        for entry in sorted((roots[-1] / "profiles").iterdir()):
            roots.append(entry)
    except Exception:
        pass
    out = []
    for root in roots:
        try:
            resolved = root.resolve()
        except (OSError, RuntimeError):
            continue
        if resolved not in out:
            out.append(resolved)
    return out


def file_refusal(real, roots=None):
    """Why a resolved absolute path may never be downloaded, or None. A denylist is defense in depth (the agent can
    already read what its user can): it stops a prompt-injected agent from using the Deck to carry credentials."""
    path = str(real)
    parts = Path(path).parts[1:]
    name = parts[-1].lower() if parts else ""
    if any(path == p or path.startswith(p + "/") for p in _DENY_PREFIXES):
        return "system location"
    if any(part.lower() in _DENY_COMPONENTS for part in parts):
        return "credential location"
    if name in _DENY_NAMES or name.endswith(_DENY_SUFFIXES) or name.startswith(_DENY_NAME_PREFIXES):
        return "credential file"
    if (name == ".env" or name.startswith(".env.")) and name not in _ENV_OK:
        return "credential file"
    for root in (_hermes_roots() if roots is None else roots):
        root = str(root)
        if path == root or not path.startswith(root + "/"):
            continue
        rel = path[len(root) + 1:]
        segments = rel.split("/")
        if segments[0] == "profiles" and len(segments) > 2:      # <root>/profiles/<name>/...: the profile's own home
            rel = "/".join(segments[2:])
        first = rel.split("/", 1)[0]
        if first in _HERMES_DENY or rel in ("cache/bws_cache.json", "cache/bws_cache.enc.json"):
            return "Hermes state"
        if rel.startswith("skills/.hub"):
            return "Hermes state"
    if roots is None:
        try:
            from agent.file_safety import get_read_block_error
            if get_read_block_error(path):
                return "Hermes read guard"
        except ImportError:
            pass
        except Exception:
            return "Hermes read guard"
    return None


def _size_text(n):
    """200 MB, 8 GB, 1.5 GB: the limit as the refusal names it."""
    gib, mib = 1024 ** 3, 1024 ** 2
    if n >= gib:
        return f"{n // gib} GB" if n % gib == 0 else f"{n / gib:.1f} GB"
    return f"{max(1, n // mib)} MB"


def download_max(environ=None):
    """The per-file cap of a relay download: HERMES_DECK_DOWNLOAD_MAX (bytes, a positive integer), else 8 GiB."""
    environ = os.environ if environ is None else environ
    text = str(environ.get(DOWNLOAD_MAX_ENV) or "").strip()
    return int(text) if text.isdigit() and 0 < int(text) < 2 ** 53 else FILE_STREAM_MAX


_TICKET_LOCK = threading.Lock()
_TICKET_FILE_MAX = 65536             # a ticket names one path of at most 4 KiB (escaped); the relay reads at most this
_TICKET_TMP_AGE = 60.0               # a leftover <id>.json.tmp older than this is a crashed write


def download_folder(spool):
    """<spool>/downloads (mode 0700, a real directory of this user), created on first use."""
    try:
        spool = Path(spool)
        spool.mkdir(parents=True, exist_ok=True, mode=0o700)
        folder = spool / "downloads"
        try:
            folder.mkdir(mode=0o700)
        except FileExistsError:
            pass
        st = os.lstat(folder)
        if not statmod.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise OSError(errno.EPERM, "not a private folder")
        os.chmod(folder, 0o700)
        return folder
    except OSError:
        raise FileError(5001, "The Hermes Deck download folder is unavailable") from None


def _ticket_times(path):
    """(created, expires) of one ticket file, or None when it is unreadable or not a small regular file."""
    try:
        fd = os.open(path, _NOFOLLOW)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not statmod.S_ISREG(st.st_mode) or st.st_size > _TICKET_FILE_MAX:
            return None
        data = json.loads(os.read(fd, _TICKET_FILE_MAX + 1))
        created, expires = data.get("created"), data.get("expires")
        if type(created) is not int or type(expires) is not int:
            return None
        return created, expires
    except (OSError, ValueError, AttributeError):
        return None
    finally:
        os.close(fd)


def prune_download_tickets(folder, now_ms, keep=DOWNLOAD_TICKETS_MAX):
    """Deletes expired or unreadable tickets and stale temp files, then the oldest live ones beyond `keep`."""
    live = []
    for entry in os.scandir(folder):
        match = _DOWNLOAD_ENTRY.fullmatch(entry.name)
        if not match:
            continue
        path = os.path.join(folder, entry.name)
        if match.group(2):
            try:
                if time.time() - os.lstat(path).st_mtime > _TICKET_TMP_AGE:
                    os.unlink(path)
            except OSError:
                pass
            continue
        times = _ticket_times(path)
        if times is None or times[1] <= now_ms:
            try:
                os.unlink(path)
            except OSError:
                pass
            continue
        live.append((times[0], entry.name))
    live.sort()
    while len(live) > max(0, keep):
        try:
            os.unlink(os.path.join(folder, live.pop(0)[1]))
        except OSError:
            pass
    return len(live)


def write_download_ticket(spool, real, info, now_ms, ttl=DOWNLOAD_TTL, keep=DOWNLOAD_TICKETS_MAX):
    """Writes <spool>/downloads/<id>.json (0600, atomic) for the file `real` pinned by `info` (its fstat) and returns
    the ticket. At most `keep` tickets live at once: the oldest are pruned first."""
    folder = download_folder(spool)
    ticket_id = os.urandom(24).hex()
    ticket = {"v": 1, "id": ticket_id, "path": real, "name": os.path.basename(real)[:255], "size": info.st_size,
              "mtime_ns": str(info.st_mtime_ns), "dev": str(info.st_dev), "ino": str(info.st_ino),
              "created": int(now_ms), "expires": int(now_ms + ttl * 1000)}
    data = json.dumps(ticket, ensure_ascii=True).encode("ascii")
    if len(data) > _TICKET_FILE_MAX:
        raise FileError(4080, "Hermes Deck cannot download this file")
    with _TICKET_LOCK:
        try:
            prune_download_tickets(folder, now_ms, keep - 1)
            tmp = folder / f"{ticket_id}.json.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0), 0o600)
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view):]
            finally:
                os.close(fd)
            os.replace(tmp, folder / f"{ticket_id}.json")
        except OSError:
            raise FileError(5001, "The Hermes Deck download folder is unavailable") from None
    return ticket


# --- Hermes session store: one shape for the readers below ---------------------------------------------------------
# Hermes' sessions._with_db hands its callback a SessionDB up to 0.23.2 and, since the storage split (0.23.3), a
# storage interface handle: repositories (`sessions`, `messages`, `lineage`) instead of get_session /
# list_sessions_rich / get_messages, and no raw SQL reads. StoreView gives the handle the few SessionDB methods this
# plugin calls, with the same return shapes; an object that already has them (an older Hermes, a test double) is used
# as it is.
_VIEW_TAIL_ROWS = 40            # newest rows looked at for a session's last user/assistant message
_VIEW_PLAN_ROWS = 400           # newest rows looked at for a session's last published plan
_VIEW_PREVIEW_BUDGET_S = 1.5    # one index page's previews stop here; the rest keep their first-message preview


class StoreView:
    """The SessionDB methods the Deck uses, over a Hermes storage interface handle."""

    def __init__(self, store):
        self._store = store

    def get_session(self, sid):
        record = self._store.sessions.get(sid)
        return None if record is None else record.as_session_row()

    def list_sessions_rich(self, limit=20, offset=0, order_by_last_active=False, compact_rows=False,
                           include_pinned=False, exclude_sources=None, archived_only=False):
        from persistence.conversation.sessions import SessionOrder, SessionQuery, SessionWindow
        query = SessionQuery(
            exclude_sources=tuple(exclude_sources or ()), archived_only=archived_only, include_pinned=include_pinned,
            order=SessionOrder.LAST_ACTIVE if order_by_last_active else SessionOrder.STARTED_AT)
        entries = self._store.sessions.list_sessions(
            query, SessionWindow(limit=limit, offset=max(offset, 0)), compact_rows=compact_rows)
        return [entry.as_list_row() for entry in entries]

    def resolve_resume_session_id(self, sid):
        return self._store.lineage.resolve_resume_target(sid)

    def _rows(self, sid, limit, offset=0, include_ancestors=False):
        from persistence.conversation.messages import TranscriptRead
        return self._store.messages.read_transcript(
            sid, TranscriptRead(limit=limit, offset=offset, latest=True, include_lineage=include_ancestors))

    def get_messages(self, sid, limit=None, offset=0, latest=False, include_ancestors=False):
        from persistence.conversation.messages import TranscriptRead
        rows = self._store.messages.read_transcript(
            sid, TranscriptRead(limit=limit, offset=offset, latest=latest, include_lineage=include_ancestors))
        return [row.as_wire_row() for row in rows]

    def set_session_title(self, sid, title):
        return self._store.sessions.set_title(sid, title)

    def set_session_pinned(self, sid, pinned):
        return self._store.sessions.set_pinned(sid, pinned)

    def last_dialogue(self, ids):
        """{session id: (role, text)} of each session's newest visible user/assistant message with text."""
        out, deadline = {}, time.monotonic() + _VIEW_PREVIEW_BUDGET_S
        for sid in ids:
            if time.monotonic() > deadline:
                break
            try:
                rows = self._rows(sid, _VIEW_TAIL_ROWS)
            except Exception:
                continue
            for row in reversed(rows):
                if row.role not in ("user", "assistant") or (row.display_kind or "") == "hidden":
                    continue
                text = _row_text(row.content)
                if text.strip():
                    out[sid] = (row.role, text[:1600])
                    break
        return out

    def tool_results(self, sid, names):
        """[(tool name, content)] of the session's newest results of the named tools, newest first, at most five."""
        out = []
        for row in reversed(self._rows(sid, _VIEW_PLAN_ROWS)):
            if row.role == "tool" and row.tool_name in names:
                out.append((row.tool_name, row.content))
                if len(out) == 5:
                    break
        return out


def _row_text(content):
    """The text of a stored message cell: the string itself, or the text parts of a multi-part one."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(part["text"]) for part in content
                        if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


def store_view(db):
    """`db` as the readers below expect it: a SessionDB (or a double with its methods) unchanged, a storage
    interface handle wrapped in StoreView."""
    if hasattr(db, "get_session") or not hasattr(db, "sessions"):
        return db
    return StoreView(db)


def _with_store(profile, fn, read_only):
    """Hermes' own per-profile store access (maintenance lock for writes), with `fn` given the store_view."""
    from hermes_cli.web_routers import sessions
    return sessions._with_db(profile, lambda db: fn(store_view(db)), read_only=read_only)


def _db_messages(profile, sid, limit, offset):
    """One page of a stored session's messages, newest first (read-only); None when the session does not exist."""
    if profile != "default":
        from hermes_constants import get_default_hermes_root
        if not (Path(get_default_hermes_root()) / "profiles" / profile).is_dir():
            return None

    def read(db):
        if db.get_session(sid) is None:
            return None
        # the same tip Hermes' own history read shows (a compressed session continues in a child)
        resolve = getattr(db, "resolve_resume_session_id", None)
        tip = resolve(sid) if callable(resolve) else sid
        return db.get_messages(tip or sid, limit=limit, offset=offset, latest=True, include_ancestors=True)
    return _with_store(profile, read, True)


# --- file links: a link the agent wrote that stands for a file on this host --------------------------------------
# An agent that answers through another chat frontend hands a file over as that frontend's link (for example
# `![image](/api/v1/files/<id>/content)`), which names nothing the Deck could read. Whatever delivers such files on
# this host (a Hermes plugin of that profile) may list them in <profile home>/deck-links.json:
#     {"<link exactly as written in the reply>": {"path": "/abs/file/on/this/host", "name": "shown-name.png"}}
# (a bare string is the path). deck.file_read / deck.file_grant then serve the listed file for that link. Nothing else
# changes: the link must still stand in an assistant message of the session, and the listed file passes every check
# an offered path does (denylist, regular file, no final symlink, size caps, the pin). The map only translates.
LINKS_FILE = "deck-links.json"
LINKS_MAX_BYTES = 4 * 1024 * 1024
_links_cache, _links_lock = {}, threading.Lock()        # map file -> ((mtime_ns, size), {link: (path, name)})


def profile_home(profile):
    """The Hermes home of a profile name ("default" is the root itself)."""
    from hermes_constants import get_default_hermes_root
    root = Path(get_default_hermes_root())
    return root if profile == "default" else root / "profiles" / profile


def _link_name(value):
    if not isinstance(value, str):
        return None
    name = os.path.basename(value.replace("\\", "/")).strip()
    if not name or name in (".", "..") or len(name) > 255 or re.search(r"[\x00-\x1f\x7f]", name):
        return None
    return name


def load_links(file):
    """{link: (path, name or None)} of one map file; {} when it is missing, too big or not the expected shape."""
    file = str(file)
    try:
        info = os.stat(file)
    except OSError:
        return {}
    stamp = (info.st_mtime_ns, info.st_size)
    with _links_lock:
        cached = _links_cache.get(file)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    links = {}
    try:
        if statmod.S_ISREG(info.st_mode) and info.st_size <= LINKS_MAX_BYTES:
            with open(file, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
            for link, entry in (raw.items() if isinstance(raw, dict) else ()):
                target = entry.get("path") if isinstance(entry, dict) else entry
                if (isinstance(link, str) and _FILE_PATH.fullmatch(link)
                        and isinstance(target, str) and target.startswith("/") and _FILE_PATH.fullmatch(target)):
                    links[link] = (target, _link_name(entry.get("name")) if isinstance(entry, dict) else None)
    except (OSError, ValueError):
        links = {}
    with _links_lock:
        _links_cache[file] = (stamp, links)
        while len(_links_cache) > 32:
            _links_cache.pop(next(iter(_links_cache)))
    return links


def link_target(profile, link, home=None):
    """(host path, display name or None) the profile's link map lists for `link`, else None."""
    try:
        return load_links((profile_home(profile) if home is None else Path(home)) / LINKS_FILE).get(link)
    except Exception:
        return None


class ReadBudget:
    """Calls and bytes one control connection may spend on deck.file_read in a rolling window (deck.file_grant
    spends calls only: its bytes go through the relay, not this connection)."""

    def __init__(self, clock=time.monotonic, window=FILE_RATE_WINDOW, calls=FILE_RATE_CALLS, size=FILE_RATE_BYTES):
        self.clock, self.window, self.calls, self.size = clock, window, calls, size
        self.log = []                                   # (time, bytes)

    def allow(self):
        now = self.clock()
        self.log = [e for e in self.log if now - e[0] < self.window]
        return len(self.log) < self.calls and sum(e[1] for e in self.log) < self.size

    def spend(self, nbytes):
        self.log.append((self.clock(), nbytes))


class FileReader:
    """deck.file_read and deck.file_grant: authorization against the session transcript and the path checks (one
    shared authorize()), then one chunk read (read) or one download ticket for the relay (grant)."""

    def __init__(self, load_messages=None, roots=None, clock=time.monotonic, spool=None, stream_max=None, wall_ms=None,
                 links=None):
        self.load, self.roots, self.clock = load_messages or _db_messages, roots, clock
        self.links = links or link_target               # (profile, offered text) -> (host path, name) | None
        self.grants, self.lock = OrderedDict(), threading.Lock()
        # deck.file_grant: the spool (default upload_dir() at call time), the cap (default download_max() at call time)
        self.spool, self.stream_max = (Path(spool) if spool is not None else None), stream_max
        self.wall_ms = wall_ms or (lambda: int(time.time() * 1000))

    @staticmethod
    def check(params):
        keys = {"session_id", "path", "offset", "length"}
        if (not isinstance(params, dict) or not keys <= set(params) or set(params) - keys - {"profile"}
                or not isinstance(params["session_id"], str) or not re.fullmatch(r"[\x21-\x7e]{1,512}", params["session_id"])
                or not isinstance(params["path"], str) or not _FILE_PATH.fullmatch(params["path"])
                or type(params["offset"]) is not int or params["offset"] < 0 or params["offset"] > FILE_SIZE_MAX
                or type(params["length"]) is not int or not 1 <= params["length"] <= FILE_CHUNK_MAX
                or ("profile" in params and (not isinstance(params["profile"], str)
                                             or not PROFILE_NAME.fullmatch(params["profile"])))):
            raise FileError(4000, "Invalid file request")
        return params["session_id"], params["path"], params.get("profile", "default")

    def offered(self, profile, sid, path):
        """How this session's transcript authorizes `path`: "agent" (an assistant message named it), "image" / "file"
        (only a user message did, as an `@image:` / `@file:` directive line: the narrower grant), or None."""
        user = None
        for page in range(FILE_SCAN_PAGES):
            rows = self.load(profile, sid, FILE_SCAN_PAGE, page * FILE_SCAN_PAGE)
            if rows is None:
                raise FileError(4081, "Persisted session not found")
            for message in rows:
                if not isinstance(message, dict):
                    continue
                if message.get("role") == "assistant" and path_offered(_message_text(message), path):
                    return "agent"
                if message.get("role") == "user" and user != "image":
                    user = user_refs(_message_text(message)).get(path) or user
            if len(rows) < FILE_SCAN_PAGE:
                break
        return user

    def authorize(self, sid, path, profile, limit, offset=0):
        """The one authorization of deck.file_read and deck.file_grant: (fd, stat, real path) of a file this session
        offered, opened without following a final link, a regular file of at most `limit` bytes, not a credential or
        state location, and (named only by a user's directive line) inside the narrow user grant. The caller closes
        fd. `offset` > 0 marks a continuation chunk: refused when the file changed since it was pinned."""
        key = (profile, sid, path)
        denied = FileError(4080, "Hermes Deck cannot download this file")
        if not path.startswith("/"):
            raise denied
        # A link the profile's map lists stands for its file (see LINKS_FILE). `path` stays the offered text: it is
        # what the transcript must hold and what the grant is keyed by; `target` is what is opened and checked.
        listed = self.links(profile, path)
        target = listed[0] if listed else path
        try:
            if stat_is_link(target):
                raise denied
            real = os.path.realpath(target)
            if file_refusal(target if target == os.path.normpath(target) else os.path.normpath(target), self.roots) or file_refusal(real, self.roots):
                raise denied
            fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
        except FileError:
            raise
        except OSError:
            raise FileError(4082, "The file is not there (any more)")
        try:
            info = os.fstat(fd)
            if not statmod.S_ISREG(info.st_mode):
                raise FileError(4082, "Not a regular file")
            if info.st_size > limit:
                raise FileError(4083, f"The file is too large to download ({_size_text(limit)} at most)")
            pin = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            now = self.clock()
            with self.lock:
                grant = self.grants.get(key)
                if grant is not None and now > grant[1]:
                    self.grants.pop(key, None)
                    grant = None
            if grant is not None:
                via = grant[2]
                # A continuation chunk of a changed file is refused; a new download (offset 0, also the Deck's
                # one-byte size probe) simply pins the file as it is now: the offer in the transcript still stands.
                if grant[0] != pin and offset > 0:
                    with self.lock:
                        self.grants.pop(key, None)
                    raise FileError(4084, "The file changed while it was being downloaded")
            else:
                via = self.offered(profile, sid, path)
                if via is None:
                    raise FileError(4081, "This file was not offered in this session")
            if via != "agent" and user_ref_refusal(real, via, fd, self.roots):
                # named only by a user's directive line: the narrow grant (attachment folders, real images) applies
                # to the bytes of every read, so a file swapped after the first chunk is refused too
                raise denied
            with self.lock:
                self.grants[key] = (pin, now + FILE_GRANT_TTL, via)
                self.grants.move_to_end(key)
                while len(self.grants) > FILE_GRANTS_MAX:
                    self.grants.popitem(last=False)
            return fd, info, real
        except BaseException:
            os.close(fd)
            raise

    def name_of(self, profile, path, real):
        """The name a download is shown under: the one the link map gives a listed link, else the file's own."""
        listed = self.links(profile, path)
        return ((listed[1] if listed else None) or os.path.basename(real))[:255]

    def read(self, params):
        sid, path, profile = self.check(params)
        fd, info, real = self.authorize(sid, path, profile, FILE_SIZE_MAX, params["offset"])
        try:
            offset = min(params["offset"], info.st_size)
            data = os.pread(fd, min(params["length"], info.st_size - offset), offset)
        finally:
            os.close(fd)
        return {"name": self.name_of(profile, path, real), "size": info.st_size, "mtime": info.st_mtime, "offset": offset,
                "length": len(data), "eof": offset + len(data) >= info.st_size, "data": base64.b64encode(data).decode("ascii")}

    @staticmethod
    def check_grant(params):
        keys = {"session_id", "path"}
        if (not isinstance(params, dict) or not keys <= set(params) or set(params) - keys - {"profile"}
                or not isinstance(params["session_id"], str) or not re.fullmatch(r"[\x21-\x7e]{1,512}", params["session_id"])
                or not isinstance(params["path"], str) or not _FILE_PATH.fullmatch(params["path"])
                or ("profile" in params and (not isinstance(params["profile"], str)
                                             or not PROFILE_NAME.fullmatch(params["profile"])))):
            raise FileError(4000, "Invalid file request")
        return params["session_id"], params["path"], params.get("profile", "default")

    def grant(self, params):
        """deck.file_grant: authorize exactly like read(), then write a download ticket for the relay on this host."""
        sid, path, profile = self.check_grant(params)
        limit = download_max() if self.stream_max is None else self.stream_max
        fd, info, real = self.authorize(sid, path, profile, limit)
        try:
            ticket = write_download_ticket(self.spool if self.spool is not None else upload_dir(), real, info,
                                           now_ms=self.wall_ms())
        finally:
            os.close(fd)
        listed = self.links(profile, path)
        return {"id": ticket["id"], "name": (listed[1] if listed else None) or ticket["name"], "size": info.st_size,
                "mtime": info.st_mtime}


def stat_is_link(path):
    try:
        return statmod.S_ISLNK(os.lstat(path).st_mode)
    except OSError:
        return False


def file_reply(request, reader, budget):
    rid = request.get("id")
    try:
        if not budget.allow():
            raise FileError(4085, "Too many file requests; try again in a minute")
        result = reader.read(request.get("params", {}))
        budget.spend(result["length"])
        return {"jsonrpc": "2.0", "id": rid, "result": result}
    except FileError as exc:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": exc.code, "message": exc.message}}
    except Exception:
        logger.warning("Hermes Deck bridge: file read unavailable", exc_info=True)
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": 5000, "message": "Hermes file read unavailable"}}


def file_grant_reply(request, reader, budget):
    """deck.file_grant on the control socket: one call of the connection's budget (refused or not), then the grant."""
    rid = request.get("id")
    try:
        if not budget.allow():
            raise FileError(4085, "Too many file requests; try again in a minute")
        budget.spend(0)
        return {"jsonrpc": "2.0", "id": rid, "result": reader.grant(request.get("params", {}))}
    except FileError as exc:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": exc.code, "message": exc.message}}
    except Exception:
        logger.warning("Hermes Deck bridge: file grant unavailable", exc_info=True)
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": 5000, "message": "Hermes file grant unavailable"}}


# The canonical per-bot chat of Hermes Desktop's Bot Mode: the session titled exactly this in a profile's
# state.db. session.title may set nothing else.
BOT_CHAT_TITLE = "Bot Chat"
# profiles.get_asset answers one data: URL in one reply line; stream.py and the Deck drop the whole connection
# on a line over 2 MiB. Hermes accepts avatars up to 2 MB (about 2.67 MB as base64), so bigger files are
# refused here before dispatch: 1 MB of image is about 1.33 MB of base64, which always fits.
AVATAR_MAX_BYTES = 1_000_000
# The longest profiles.get_asset reply line written to the Deck: a cap-sized avatar as base64 plus the JSON
# envelope. Still well under the 2 MiB line limit.
AVATAR_REPLY_MAX = AVATAR_MAX_BYTES * 4 // 3 + 4096
# An avatar request whose reply never came frees its connection's slot after this long.
AVATAR_STALE_SECONDS = 60.0
AVATAR_EXTS = ("png", "jpg", "webp")  # Hermes' own lookup order (tui_gateway/methods_profiles.py _ASSET_EXTS)
PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


# --- Draft Cards: fixed producer routes and the existing Gmail sender only ---------------------------------
DRAFT_METHODS = {"deck.drafts_list", "deck.draft_get", "deck.draft_edit", "deck.draft_sender", "deck.draft_prepare", "deck.draft_commit"}
DRAFT_ID = re.compile(r"d_[0-9a-f]{8}")
DRAFT_FIELDS = {"from": 320, "to": 16050, "cc": 16050, "bcc": 16050, "subject": 300, "body": 20000}


@contextmanager
def draft_target(profile, plugin_name="draft-cards"):
    """Reuse Hermes' consent-gated, profile-isolated plugin host; never import user code here."""
    from hermes_cli.web_server_profiles import _config_profile_scope
    from hermes_cli.web_server_plugin_profiles import profile_dashboard_plugins
    from hermes_cli.web_server_dashboard import _plugin_consent_withheld
    from hermes_cli.plugins import get_plugin_manager
    from hermes_constants import get_hermes_home
    with _config_profile_scope(profile):
        home = Path(get_hermes_home()).resolve()
        plugin = next((p for p in profile_dashboard_plugins(home)
                       if p.get("name") == plugin_name and p.get("source") == "user"), None)
        if not plugin or not plugin.get("_api_file") or _plugin_consent_withheld(plugin):
            raise ValueError("Mail plugin is not installed and enabled in this profile")
        host = get_plugin_manager()._plugin_host()
        if Path(host.home).resolve() != home:
            raise ValueError("Draft Cards profile owner mismatch")

        def call(method, path, payload=None):
            response = host.asgi_request(plugin_name, str(plugin["_dir"]), str(plugin["_api_file"]),
                                         method, path, "", [("content-type", "application/json")],
                                         json.dumps(payload).encode() if payload is not None else b"", timeout=45,
                                         authenticated=True)
            if response.get("status") != 200:
                # Do not forward plugin tracebacks, paths, or credentials to the renderer.
                code = response.get("status")
                if plugin_name == "gmail" and path == "/actions/commit":
                    raise ValueError("Send result unavailable. Refresh to read the stored receipt; do not send again automatically.")
                raise ValueError("Draft changed or unavailable; refresh before retrying" if code in (404, 409)
                                 else "Draft Cards refused the request; refresh before retrying")
            return json.loads(response["body"])
        yield home, call


def draft_record(record):
    """Only the current and previous real versions cross the bridge. Never normalize reviewed content."""
    if (not isinstance(record, dict) or not DRAFT_ID.fullmatch(str(record.get("id", "")))
            or record.get("kind") != "email" or not isinstance(record.get("versions"), list)
            or not record["versions"] or record["versions"][-1].get("v") != record.get("latest_version")):
        raise ValueError("Unsupported Draft Cards record")
    versions = []
    for version in record["versions"][-2:]:
        fields = version.get("fields", {})
        for key, maximum in DRAFT_FIELDS.items():
            value = fields.get(key)
            if key in ("to", "cc", "bcc"):
                valid = isinstance(value, list) and len(value) <= 50 and all(isinstance(x, str) and len(x) <= 320 for x in value)
            else:
                valid = isinstance(value, str) and len(value) <= maximum
            if not valid:
                raise ValueError("Unsupported Draft Cards fields")
        versions.append({k: version[k] for k in ("v", "card", "author", "note", "created_at")} |
                        {"fields": {k: fields[k] for k in DRAFT_FIELDS}})
    return {k: record[k] for k in ("id", "kind", "platform", "session_id", "status", "status_detail",
                                  "latest_version", "latest_card", "approved_version", "updated_at")} | {
        "versions": versions, "send_protocol": record.get("send_protocol"), "send_receipt": record.get("send_receipt")}


def draft_operation(method, params, target=None):
    """Fixed named operations; no arbitrary REST proxy and no prompt-based sending."""
    import sqlite3
    from contextlib import closing
    p = params
    keys = {"profile", "offset"} if method == "deck.drafts_list" else {"profile", "id"}
    if method == "deck.draft_edit":
        keys |= {"base_version", "card", "fields"}
    if method == "deck.draft_prepare":
        keys |= {"version", "scope"}
    if method == "deck.draft_commit":
        keys |= {"scope", "version", "confirmationToken", "confirmed"}
    if (method not in DRAFT_METHODS or not isinstance(p, dict) or set(p) != keys
            or not isinstance(p.get("profile"), str) or not PROFILE_NAME.fullmatch(p["profile"])):
        raise ValueError("Invalid Draft Cards request")
    if method == "deck.drafts_list":
        if type(p["offset"]) is not int or not 0 <= p["offset"] <= 100000:
            raise ValueError("Invalid draft page")
    elif not isinstance(p["id"], str) or not DRAFT_ID.fullmatch(p["id"]):
        raise ValueError("Invalid draft id")
    if method == "deck.draft_edit":
        if (type(p["base_version"]) is not int or p["base_version"] < 1 or type(p["card"]) is not int or p["card"] < 1
                or not isinstance(p["fields"], dict) or set(p["fields"]) != set(DRAFT_FIELDS)
                or any(not isinstance(v, str) or len(v) > DRAFT_FIELDS[k] for k, v in p["fields"].items())):
            raise ValueError("Invalid draft edit")
    if method in ("deck.draft_prepare", "deck.draft_commit"):
        if not isinstance(p["scope"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,256}", p["scope"]):
            raise ValueError("Invalid sender scope")
        if type(p["version"]) is not int or p["version"] < 1:
            raise ValueError("Invalid draft version")
        if method == "deck.draft_commit" and (p["confirmed"] is not True or not isinstance(p["confirmationToken"], str)
                or not re.fullmatch(r"dc_[A-Za-z0-9_-]{20,100}", p["confirmationToken"])):
            raise ValueError("Explicit final confirmation required")
    if method in ("deck.draft_sender", "deck.draft_prepare", "deck.draft_commit"):
        with (target or draft_target)(p["profile"]) as (_, producer):
            record = producer("GET", "/drafts/" + p["id"])
            if record.get("send_protocol") != 1 or record.get("kind") != "email":
                raise ValueError("This producer is review-only")
        with (target or draft_target)(p["profile"], "gmail") as (_, sender):
            if method == "deck.draft_sender":
                result = sender("GET", "/status")
                if result.get("draft_send_protocol") != 1:
                    raise ValueError("This sender is review-only")
                return result
            if method == "deck.draft_prepare":
                return sender("POST", "/actions/prepare", {"action": "draft-send", "scope": p["scope"],
                              "draftId": p["id"], "version": p["version"]})
            result = sender("POST", "/actions/commit", {k: p[k] for k in ("scope", "confirmationToken", "confirmed", "version")} | {"draftId": p["id"]})
            if result.get("draftId") != p["id"]:
                raise ValueError("Sender receipt identity mismatch")
            return result
    with (target or draft_target)(p["profile"]) as (home, call):
        if method == "deck.drafts_list":
            # No second store and no recent(100) completeness claim. Fixed schema, bounded page, read-only.
            path = Path(home) / "plugin-data" / "draft-cards" / "drafts.db"
            if not path.exists():
                return {"drafts": [], "has_more": False, "send_available": False}
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
                rows = db.execute("SELECT id FROM drafts WHERE kind = 'email' AND status != 'discarded' "
                                  "ORDER BY created_at DESC, id DESC LIMIT 21 OFFSET ?", (p["offset"],)).fetchall()
            return {"drafts": [r[0] for r in rows[:20]], "has_more": len(rows) > 20, "send_available": False}
        path = "/drafts/" + p["id"]
        if method == "deck.draft_edit":
            current = draft_record(call("GET", path))
            if current["latest_version"] != p["base_version"] or current["status"] not in ("draft", "failed", "approved"):
                raise ValueError("Draft changed; refresh before retrying")
            result = call("POST", path + "/edit", {k: p[k] for k in ("base_version", "card", "fields")})
        else:
            result = call("GET", path)
        if result.get("id") != p["id"]:
            raise ValueError("Draft Cards identity mismatch")
        return draft_record(result)


# --- session browser: deck.session_index (read) and deck.session_update (rename / pin) ------------------------
# session.list has no paging, no last-activity field, no archived view and no pin flag, and session.title needs a
# live runtime session. So the browser reads one page of a profile's stored sessions through Hermes' own
# list_sessions_rich (read-only handle, the REST listing's query). Edits go to the profile's canonical owner
# via its native authenticated client; only an absent owner uses the exclusive-maintenance SessionDB path.
INDEX_METHOD = "deck.session_index"
UPDATE_METHOD = "deck.session_update"
INDEX_LIMIT_MAX = 100
INDEX_OFFSET_MAX = 100_000
INDEX_DENIED_SOURCES = ("kanban", "tool", "oneshot")  # Hermes' INTERNAL_LISTING_SOURCES: never human-facing
TITLE_MAX = 100                                        # SessionDB.MAX_TITLE_LENGTH
_TITLE_FORBIDDEN = re.compile("[\\x00-\\x1f\\x7f\\u200b-\\u200f\\u2028-\\u202e\\u2060-\\u2064\\ufeff]")
_SID_VALUE = re.compile(r"[\x21-\x7e]{1,512}")


def _sid_ok(value):
    return isinstance(value, str) and bool(_SID_VALUE.fullmatch(value))


def _profile_ok(params):
    return "profile" not in params or (isinstance(params["profile"], str) and bool(PROFILE_NAME.fullmatch(params["profile"])))


def _clean_title(value):
    """The title as Hermes would store it (whitespace collapsed), or None when it is not an acceptable one."""
    if not isinstance(value, str):
        return None
    cleaned = re.sub(r"\s+", " ", value).strip()  # line breaks and tabs become one space, as Hermes stores them
    if _TITLE_FORBIDDEN.search(cleaned):
        return None
    return cleaned if cleaned and len(cleaned) <= TITLE_MAX and cleaned != BOT_CHAT_TITLE else None


def _profile_db(profile, fn, read_only):
    if profile != "default":
        from hermes_constants import get_default_hermes_root
        if not (Path(get_default_hermes_root())/"profiles"/profile).is_dir():
            raise ValueError("Unknown Hermes profile")
    return _with_store(profile, fn, read_only)


_LAST_PREVIEW_MAX = 200
_LAST_PREVIEW_SQL = (
    "SELECT s.id AS sid, (SELECT m.role || char(31) || SUBSTR(m.content, 1, 1600) FROM messages m"
    " WHERE m.session_id = s.id AND m.role IN ('user', 'assistant') AND m.content IS NOT NULL"
    " AND TRIM(m.content) <> ''{hidden} ORDER BY m.timestamp DESC, m.id DESC LIMIT 1) AS last"
    " FROM sessions s WHERE s.id IN ({marks})")
_CONTEXT_BLOCK = re.compile(r"<([a-z][a-z0-9_-]{0,40}-context)>[\s\S]*?</\1>", re.IGNORECASE)
_MD_NOISE = re.compile(r"[`*_#>~|]+")


def shape_last_preview(text):
    """One short line for the newest message: injected context blocks and markdown marks dropped, whitespace
    collapsed, cut to 200 characters."""
    text = _CONTEXT_BLOCK.sub(" ", str(text or ""))
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\s+", " ", _MD_NOISE.sub("", text)).strip()
    return text[:_LAST_PREVIEW_MAX - 1] + "…" if len(text) > _LAST_PREVIEW_MAX else text


def last_previews(db, ids):
    """{session id: (role, preview)} of each session's newest user/assistant message: ONE bounded query over the
    page's ids on the same read-only handle. Tool and system rows are skipped. Any failure (an older Hermes
    schema, a handle without raw reads) yields {} so the list still works with the first-message `preview`."""
    ids = [i for i in ids if _sid_ok(i)][:2 * INDEX_LIMIT_MAX]
    reader = getattr(db, "_read_all", None)
    if ids and reader is None and callable(getattr(db, "last_dialogue", None)):  # a storage interface handle
        try:
            found = db.last_dialogue(ids)
        except Exception:
            return {}
        return {sid: (role, shaped) for sid, (role, body) in found.items() for shaped in [shape_last_preview(body)] if shaped}
    if not ids or reader is None:
        return {}
    marks = ",".join("?" for _ in ids)
    for hidden in (" AND COALESCE(m.display_kind, '') <> 'hidden'", ""):
        try:
            rows = reader(_LAST_PREVIEW_SQL.format(hidden=hidden, marks=marks), tuple(ids))
        except Exception:
            continue
        out = {}
        for row in rows:
            sid, last = row[0], row[1]
            if not isinstance(last, str) or "\x1f" not in last:
                continue
            role, _, body = last.partition("\x1f")
            shaped = shape_last_preview(body)
            if shaped:
                out[sid] = (role, shaped)
        return out
    return {}


def session_index(params, with_db=None):
    """One page of a profile's human-facing stored sessions, most recently active first: {sessions, has_more}.
    params: profile, archived ("exclude" | "only"), limit (1-100), offset. Hidden rows, Bot Chats, subagent runs and
    Hermes' internal sources are never listed."""
    with_db = with_db or _profile_db
    if not isinstance(params, dict) or set(params) - {"profile", "archived", "limit", "offset"} or not _profile_ok(params):
        raise ValueError("Unsupported session index parameter")
    profile, archived = params.get("profile", "default"), params.get("archived", "exclude")
    limit, offset = params.get("limit", INDEX_LIMIT_MAX), params.get("offset", 0)
    if archived not in ("exclude", "only"):
        raise ValueError("archived must be exclude or only")
    if type(limit) is not int or not 1 <= limit <= INDEX_LIMIT_MAX or type(offset) is not int or not 0 <= offset <= INDEX_OFFSET_MAX:
        raise ValueError("Invalid session index paging")
    only = archived == "only"

    def read(db):
        return db.list_sessions_rich(
            limit=limit, offset=offset, order_by_last_active=True, compact_rows=True,
            include_pinned=offset == 0 and not only, exclude_sources=list(INDEX_DENIED_SOURCES), archived_only=only)

    def read_with_last(db):
        page = read(db) or []
        return page, last_previews(db, [r.get("id") for r in page if isinstance(r, dict)])

    page = with_db(profile, read_with_last, True)
    rows, last = page if isinstance(page, tuple) else (page or [], {})
    out = []
    for row in rows[:2 * INDEX_LIMIT_MAX]:  # a page, plus the pins Hermes back-fills onto the first one
        if not isinstance(row, dict) or not _sid_ok(row.get("id")):
            continue
        source = str(row.get("source") or "")[:48]
        if source.strip().lower() in INDEX_DENIED_SOURCES:
            continue
        stamp = lambda key: float(row.get(key) or 0) if isinstance(row.get(key), (int, float)) else 0.0
        out.append({
            "id": row["id"], "title": str(row.get("title") or "")[:160], "preview": str(row.get("preview") or "")[:200],
            "source": source, "started_at": stamp("started_at"), "last_active": stamp("last_active") or stamp("started_at"),
            "message_count": int(row.get("message_count") or 0) if isinstance(row.get("message_count"), (int, float)) else 0,
            "archived": bool(row.get("archived")), "pinned": bool(row.get("pinned")), "profile": profile})
        if row["id"] in last:  # newest message; `preview` stays the first one for older clients
            out[-1]["last_role"], out[-1]["last_preview"] = last[row["id"]]
    return {"sessions": out, "has_more": len(rows) >= limit}


class SessionUpdateError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _session_update_owner(profile, sid, row, payload):
    """One native, revision-fenced edit; None only when discovery proves the owner absent."""
    import asyncio
    import uuid
    from dataclasses import replace
    from hermes_cli.gateway_client import GatewayClientError, GatewayRPCError, connect_gateway
    from hermes_cli.gateway_runtime import discover_gateway_endpoint
    from hermes_cli.gateway_runtime_discovery import DiscoveryError
    from hermes_cli.web_server_sessions import _session_db_path_for_profile
    from websockets.exceptions import ConnectionClosed

    home = _session_db_path_for_profile(profile).parent.resolve()
    found = discover_gateway_endpoint(home, timeout=1.5)
    if found.state == "absent":
        return None  # _profile_db still takes the exclusive lock: discovery can race a new owner.
    if found.state != "ready" or found.endpoint is None:
        raise SessionUpdateError(5030, "Hermes session owner unavailable; refresh before retrying")
    endpoint = found.endpoint
    if not endpoint.control_home:
        # A standalone secondary mints on its own socket, not the plugin's launch profile.
        endpoint = replace(endpoint, control_home=str(home))
    revision = row.get("runtime_revision")
    if type(revision) is not int or revision < 0:
        raise SessionUpdateError(5030, "Hermes session revision unavailable")

    async def run():
        # Native peer authentication supplies the actor. Never invent a subject, attach/resume the
        # row, or route session.mutate through the legacy tui_gateway dispatcher.
        async with connect_gateway(endpoint=endpoint) as client:
            return await client.rpc("session.mutate", session_id=sid, request_id=uuid.uuid4().hex,
                                    expected_revision=revision, operation="sidebar", payload=payload)
    try:
        result = asyncio.run(run())  # session browser handlers already run off the reader thread
    except GatewayRPCError as exc:
        code, message = {
            "permission_denied": (4030, "Hermes session update not permitted"),
            "profile_mismatch": (4030, "Hermes session profile mismatch"),
            "not_found": (4040, "Persisted session not found"),
            "invalid_params": (4000, "Invalid Hermes session update"),
            "revision_conflict": (4090, "Hermes session changed; refresh before retrying"),
            "session_busy": (4090, "Hermes session is busy; refresh before retrying"),
            "runtime_draining": (5030, "Hermes session owner is draining"),
            "storage_unavailable": (5030, "Hermes session store unavailable"),
        }.get(str(exc), (4090, "Hermes session update refused"))
        raise SessionUpdateError(code, message) from exc
    except (GatewayClientError, DiscoveryError, ConnectionClosed, OSError, TimeoutError) as exc:
        # An interrupted mutation may have committed. No fallback and no automatic replay.
        raise SessionUpdateError(5030, "Hermes session update outcome unknown; refresh before retrying") from exc
    return {"ok": True, "title": str(result.get("title", row.get("title")) or ""),
            "pinned": bool(result.get("pinned", row.get("pinned")))}


def session_update(params, with_db=None):
    """Rename (user provenance) and/or pin one stored session: {ok, title, pinned}. params: session_id, profile,
    title (1-100 characters, no control characters, never the canonical "Bot Chat"), pinned (boolean)."""
    if not isinstance(params, dict) or set(params) - {"session_id", "profile", "title", "pinned"} or not _profile_ok(params):
        raise ValueError("Unsupported session update parameter")
    sid, profile = params.get("session_id"), params.get("profile", "default")
    if not _sid_ok(sid):
        raise ValueError("A persisted session ID is required")
    if "title" not in params and "pinned" not in params:
        raise ValueError("Nothing to update")
    title = None
    if "title" in params:
        title = _clean_title(params["title"])
        if title is None:
            raise ValueError("Invalid title")
    if "pinned" in params and type(params["pinned"]) is not bool:
        raise ValueError("pinned must be a boolean")

    def read(db):
        row = db.get_session(sid)
        if not row:
            raise ValueError("Persisted session not found")
        if title is not None and (row.get("title") or "") == BOT_CHAT_TITLE:
            raise ValueError("A bot's Bot Chat cannot be renamed")
        return row

    # Pre-owner engines use their existing native store helper. Its policy still decides
    # whether writing is allowed; missing client support never disables a runtime lock.
    # Import errors inside an available client do not qualify for this legacy path.
    if with_db is None and importlib.util.find_spec("hermes_cli.gateway_client") is not None:
        row = _profile_db(profile, read, True)  # also rejects missing profiles before discovery
        payload = {}
        if title is not None:
            payload["title"] = title
        if "pinned" in params:
            payload["pinned"] = params["pinned"]
            if params["pinned"]:
                payload["hidden"] = False  # match SessionDB.set_session_pinned: pin means visible
        result = _session_update_owner(profile, sid, row, payload)
        if result is not None:
            return result

    def write(db):
        row = read(db)  # recheck under the exclusive-maintenance reservation
        if title is not None:
            db.set_session_title(sid, title)
        if "pinned" in params:
            db.set_session_pinned(sid, params["pinned"])
        after = db.get_session(sid) or row
        return {"ok": True, "title": str(after.get("title") or ""), "pinned": bool(after.get("pinned"))}

    return (with_db or _profile_db)(profile, write, False)


def session_reply(request, fn, with_db=None):
    """A JSON-RPC reply for deck.session_index / deck.session_update: a result, or an error that names the problem."""
    rid = request.get("id")
    try:
        return {"jsonrpc": "2.0", "id": rid, "result": fn(request.get("params", {}), with_db)}
    except SessionUpdateError as exc:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": exc.code, "message": str(exc)}}
    except ValueError as exc:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": 4000, "message": str(exc)[:300]}}
    except Exception:
        logger.warning("Hermes Deck bridge: session browser request unavailable", exc_info=True)
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": 5000, "message": "Hermes session store unavailable"}}


# --- deck.reasoning_view: "Show thinking" for the sessions Hermes Deck drives ---------------------------------------
# Hermes streams reasoning.delta / reasoning.available only for a gateway session whose show_reasoning flag is on
# (tui_gateway server._session_show_reasoning). Its own switch, config.set {key: "reasoning", value: "show"}, also
# rewrites display.show_reasoning in config.yaml for every surface, so the Deck does not use it. This method flips the
# in-memory flag of ONE runtime session, and only of a session this plugin's control socket created or resumed
# (its event transport is this socket's fanout): never a TUI, desktop or messaging-platform session, never a file.
REASONING_METHOD = "deck.reasoning_view"


def _owned_by(transport, owner):
    """Whether a session's event transport is this control socket's: the fanout itself (the Deck created or resumed it
    alone), or a shared fanout that carries one of its peers. When the session is also open in another live client,
    Hermes attaches the Deck by flattening our fanout into its peers next to that client
    (tui_gateway/session_transports.py _attach_session_transport), so identity alone misses those sessions."""
    if owner is None or transport is None:
        return False
    if transport is owner:
        return True
    peers = getattr(owner, "transports", None)
    contains = getattr(transport, "contains", None)
    if not callable(peers) or not callable(contains):
        return False
    try:
        mine = peers()
        return isinstance(mine, (list, tuple)) and any(contains(peer) for peer in mine)
    except Exception:
        return False


TAKEOVER_METHOD = "deck.takeover"


def takeover_reply(request, owner, emit, server=None):
    """Explicit, profile-exact live transport transfer; a cold resume reports restarted.

    Never edits an active-session lease or kills a process. Unsupported foreign runtime
    owners remain fenced by Hermes' own resume checks rather than admitting two writers.
    """
    rid, params = request.get("id"), request.get("params", {})
    def error(code, message):
        emit({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})
    if (not isinstance(params, dict) or set(params) != {"session_id", "profile"}
            or not _sid_ok(params.get("session_id")) or not _profile_ok(params)):
        return error(4000, "Invalid takeover request")
    if server is None:
        from tui_gateway import server
    try:
        home = server._profile_home(params["profile"])
        home = str(home) if home is not None else None
        legacy = None
        with getattr(server, "_session_resume_lock", threading.RLock()):
            with server._sessions_lock:
                matches = [(sid, record) for sid, record in server._sessions.items()
                           if isinstance(record, dict) and (record.get("profile_home") or None) == home
                           and (record.get("session_key") == params["session_id"] or sid == params["session_id"])]
                if len(matches) > 1:
                    return error(4000, "Ambiguous takeover target")
                if matches:
                    sid, record = matches[0]
                    if "transport" in record and not record.get("_client_gone_interrupt_requested"):
                        # Events dereference this slot while the worker runs. No agent/turn mutation.
                        record["transport"] = owner
                        record["viewers"] = {}
                        record["last_active"] = time.time()
                        cancel = getattr(server, "_cancel_ws_orphan_reap", None)
                        if callable(cancel): cancel(sid)
                        emit({"jsonrpc": "2.0", "id": rid, "result": {"ok": True, "mode": "transferred", "session_id": sid}})
                        return
                    legacy = (sid, record)
        if legacy:
            # No event-transport slot (older engines), or a disconnect interrupt has already
            # started: stop and await the writer before closing/releasing its runtime. Never
            # release a running writer's lease or resume a second writer beside it.
            deadline = time.monotonic() + 10
            def native(method):
                done, answer = threading.Event(), []
                subid = "deck-takeover-" + uuid.uuid4().hex
                class Reply:
                    def write(self, obj):
                        if isinstance(obj, dict) and obj.get("id") == subid and "method" not in obj:
                            answer.append(obj); done.set(); return True
                        return owner.write(obj)
                    def close(self): pass
                response = server.dispatch({"jsonrpc": "2.0", "id": subid, "method": method,
                                            "params": {"session_id": legacy[0]}}, transport=Reply())
                if response is not None: answer.append(response); done.set()
                if not done.wait(max(0, deadline - time.monotonic())):
                    raise TimeoutError("Takeover interrupt did not settle; refresh before retrying")
                return answer[0]
            for method in ("session.interrupt", "session.close"):
                if method == "session.close":
                    while True:
                        with server._sessions_lock:
                            current = server._sessions.get(legacy[0])
                            busy = isinstance(current, dict) and current is legacy[1] and (current.get("running") or current.get("_client_gone_interrupt_requested"))
                        if not busy: break
                        if time.monotonic() >= deadline:
                            raise TimeoutError("Takeover interrupt did not settle; refresh before retrying")
                        time.sleep(.025)
                    if current is not legacy[1]: break  # engine already retired it
                reply = native(method)
                if "error" in reply:
                    emit(dict(reply, id=rid)); return
        # Reaped runtime, or an older host: native resume either safely adopts it or
        # refuses a foreign live lease. Both inline and pooled responses are supported.
        class ResumeReply:
            def write(self, obj):
                if isinstance(obj, dict) and obj.get("id") == rid and "method" not in obj:
                    result = obj.get("result")
                    if isinstance(result, dict) and isinstance(result.get("session_id"), str):
                        obj = dict(obj, result={"ok": True, "mode": "restarted", "session_id": result["session_id"]})
                    emit(obj)
                    return True
                return owner.write(obj)
            def contains(self, peer):
                return owner is peer or callable(getattr(owner, "contains", None)) and owner.contains(peer)
            def close(self): pass
        reply = ResumeReply()
        resume = {"jsonrpc": "2.0", "id": rid, "method": "session.resume",
                  "params": dict(params, omit_messages=True, inline_images=False)}
        response = server.dispatch(resume, transport=reply)
        if response is not None: reply.write(response)
    except ValueError as exc:
        error(4000, str(exc)[:300])
    except TimeoutError as exc:
        error(4009, str(exc)[:300])
    except Exception:
        logger.warning("Hermes Deck takeover unavailable", exc_info=True)
        error(5000, "Hermes takeover unavailable")


def reasoning_view(params, owner, server=None):
    """Set show_reasoning on one runtime session owned by `owner` (the control socket's FanoutTransport)."""
    if set(params) != {"session_id", "show"} or not _sid_ok(params.get("session_id")) or type(params.get("show")) is not bool:
        raise ValueError("Invalid reasoning view request")
    if server is None:
        from tui_gateway import server
    with server._sessions_lock:
        session = server._sessions.get(params["session_id"])
        if not isinstance(session, dict) or not _owned_by(session.get("transport"), owner):
            raise ValueError("Not a session of this Hermes Deck connection")
        session["show_reasoning"] = params["show"]
    return {"session_id": params["session_id"], "show": params["show"]}


def reasoning_reply(request, owner, server=None):
    """A JSON-RPC reply for deck.reasoning_view."""
    rid = request.get("id")
    try:
        return {"jsonrpc": "2.0", "id": rid, "result": reasoning_view(request.get("params", {}), owner, server)}
    except ValueError as exc:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": 4000, "message": str(exc)[:300]}}
    except Exception:
        logger.warning("Hermes Deck bridge: reasoning view unavailable", exc_info=True)
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": 5000, "message": "Hermes reasoning view unavailable"}}


# Group Chat (tui_gateway/methods_groups.py). (required keys, optional keys) per method; no other key passes, and
# group_params_ok checks the values. The Deck seats local profiles only (no peer `target`), sends to the room as the user only (Hermes
# sets the actor), and answers one exact approval; Hermes validates authority, rosters and payloads again.
GROUP_SHAPES = {
    "groups.capabilities": ((), ()),
    "groups.list": ((), ("limit", "offset")),
    "groups.state": (("room_id",), ()),
    "groups.log": (("room_id", "since_seq", "limit"), ()),
    "groups.create": (("room_id", "name", "members"), ()),
    "groups.send": (("room_id", "event_id", "payload"), ()),
    "groups.rename": (("room_id", "event_id", "name"), ()),
    "groups.stop": (("room_id",), ()),
    "groups.disband": (("room_id",), ()),
    "groups.retry": (("room_id", "task_id"), ()),
    "groups.approve": (("room_id", "member_id", "task_id", "execution_generation", "request_id", "choice"), ()),
}
GROUP_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")      # hosted_rooms_common.IDENTIFIER_RE, 128 chars
GROUP_CHOICES = frozenset({"once", "session", "always", "deny"})
GROUP_TEXT_MAX = 64 * 1024                                       # hosted_room_discussion.MAX_USER_TEXT_BYTES
GROUP_NAME_MAX = 200                                             # hosted_rooms.MAX_ROOM_NAME_CHARS


def _group_int(value, low, high):
    return type(value) is int and low <= value <= high


def _group_id(value):
    return isinstance(value, str) and bool(GROUP_ID.fullmatch(value))


def _group_name(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= GROUP_NAME_MAX


def _group_member(member):
    if not isinstance(member, dict) or not {"member_id", "profile", "handle"} <= set(member) <= {
            "member_id", "profile", "handle", "display_name"}:
        return False
    name = member.get("display_name", "")
    return (_group_id(member["member_id"]) and _group_id(member["handle"])
            and isinstance(member["profile"], str) and bool(PROFILE_NAME.fullmatch(member["profile"]))
            and isinstance(name, str) and len(name) <= GROUP_NAME_MAX)


def group_params_ok(method, params):
    """Shape check for the groups.* gateway methods the Deck sends (Group Chat)."""
    shape = GROUP_SHAPES.get(method)
    if shape is None or not isinstance(params, dict):
        return False
    required, optional = shape
    if not set(required) <= set(params) <= set(required) | set(optional):
        return False
    if "room_id" in params and not _group_id(params["room_id"]):
        return False
    if method == "groups.list":
        return (_group_int(params.get("limit", 1), 1, 500) and _group_int(params.get("offset", 0), 0, 1_000_000))
    if method == "groups.log":
        return _group_int(params["since_seq"], 0, 2 ** 53) and _group_int(params["limit"], 1, 500)
    if method == "groups.create":
        members = params["members"]
        return (_group_name(params["name"]) and isinstance(members, list) and 2 <= len(members) <= 6
                and all(_group_member(m) for m in members))
    if method == "groups.send":
        payload = params["payload"]
        return (_group_id(params["event_id"]) and isinstance(payload, dict) and set(payload) == {"text", "thread_id"}
                and isinstance(payload["text"], str) and bool(payload["text"].strip())
                and len(payload["text"].encode("utf-8")) <= GROUP_TEXT_MAX and _group_id(payload["thread_id"]))
    if method == "groups.rename":
        return _group_id(params["event_id"]) and _group_name(params["name"])
    if method == "groups.retry":
        return _group_id(params["task_id"])
    if method == "groups.approve":
        return (_group_id(params["member_id"]) and _group_id(params["task_id"])
                and _group_int(params["execution_generation"], 1, 2 ** 53) and _sid_ok(params["request_id"])
                and params["choice"] in GROUP_CHOICES)
    return True


def allowed_request(method, params, created=()):
    """Whether a gateway request may be dispatched. `created`: the runtime session ids session.create returned
    on this control connection; session.title may only name one of those "Bot Chat"."""
    if method == "session.archive":             # one stored session, a real boolean; never a live runtime lookup by key
        return (set(params) >= {"session_id", "archived"} and set(params) <= {"session_id", "archived", "profile"}
                and _sid_ok(params["session_id"]) and type(params["archived"]) is bool and _profile_ok(params))
    if method == "session.branch_stored":       # "Continue here": a copy of one stored session, nothing else settable
        key = params.get("idempotency_key")
        return (set(params) >= {"parent_session_id"} and set(params) <= {"parent_session_id", "profile", "idempotency_key"}
                and _sid_ok(params["parent_session_id"]) and _profile_ok(params)
                and (key is None or (isinstance(key, str) and bool(re.fullmatch(r"[A-Za-z0-9-]{8,128}", key)))))
    if method == "profiles.list":
        return not params                       # the roster, nothing else (no include_sessions switch)
    if method == "profiles.get_asset":
        return (set(params) == {"name", "asset"} and params["asset"] == "avatar"
                and isinstance(params["name"], str) and bool(PROFILE_NAME.fullmatch(params["name"])))
    if method == "session.title":
        sid = params.get("session_id")
        return (set(params) == {"session_id", "title"} and params["title"] == BOT_CHAT_TITLE
                and isinstance(sid, str) and sid in created)
    if method == "session.delete":
        sid = params.get("session_id")
        return (set(params) <= {"session_id", "profile"} and isinstance(sid, str)
                and bool(re.fullmatch(r"[\x21-\x7e]{1,512}", sid))
                and ("profile" not in params or (isinstance(params["profile"], str)
                                                 and bool(PROFILE_NAME.fullmatch(params["profile"])))))
    if method == "commands.catalog":            # one profile's palette, nothing else
        return (set(params) == {"profile"} and isinstance(params["profile"], str)
                and bool(PROFILE_NAME.fullmatch(params["profile"])))
    if method in SUBAGENT_METHODS:              # one session's children: strict shape, Hermes checks the owner
        return subagent_params_ok(method, params)
    if method in GROUP_SHAPES:                  # Group Chat rooms: strict shapes, Hermes checks room authority
        return group_params_ok(method, params)
    if method != "config.set":
        return method in ALLOWED_METHODS
    if params.get("key") == "reasoning":         # one session's effort level: no scope (global writes config.yaml),
        sid = params.get("session_id")          # no display word (show/hide/full/clamp write config.yaml too)
        return (set(params) == {"session_id", "key", "value"} and _sid_ok(sid)
                and isinstance(params.get("value"), str) and params["value"] in SESSION_REASONING_EFFORTS)
    if params.get("key") == "fast":              # one session's speed tier: same strict shape, session-scoped in Hermes
        sid = params.get("session_id")
        return (set(params) == {"session_id", "key", "value"} and _sid_ok(sid)
                and isinstance(params.get("value"), str) and params["value"] in SESSION_FAST_MODES)
    if params.get("key") != "model" or not params.get("session_id") or not isinstance(params.get("value"), str):
        return False
    try:
        return not {"--global", "-g"}.intersection(shlex.split(params["value"]))
    except ValueError:
        return False


def avatar_refusal(params):
    """An error message when the avatar profiles.get_asset would read is too big for one reply line, else None.
    Same file Hermes picks (first existing avatar.<ext> in its order); anything unresolvable is left to Hermes,
    which answers it with its own error."""
    try:
        from hermes_cli.profiles import get_profile_dir
        assets = Path(get_profile_dir(params["name"])) / "assets"
        for ext in AVATAR_EXTS:
            target = assets / f"avatar.{ext}"
            if target.is_file():
                size = target.stat().st_size
                return (f"Avatar too large for Hermes Deck ({size} bytes; max {AVATAR_MAX_BYTES})"
                        if size > AVATAR_MAX_BYTES else None)
    except Exception:
        return None
    return None


def creates_bot_chat(method, params):
    """Whether this request creates a Bot Chat the way the Deck does (title "Bot Chat", hidden). Only the
    runtime id such a session.create returns may later be titled "Bot Chat"; a plain session may not."""
    return method == "session.create" and params.get("title") == BOT_CHAT_TITLE and params.get("hidden") is True


def guard_avatar_reply(obj):
    """The profiles.get_asset reply as it may be written: unchanged, or error 4071 when its line would be longer
    than AVATAR_REPLY_MAX. avatar_refusal checks the file before dispatch, but Hermes reads it again later; a
    bigger file written in between (profiles.set_asset accepts 2 MB) must not become an oversized line."""
    try:
        size = len(json.dumps(obj, ensure_ascii=True))
    except (TypeError, ValueError):
        size = None
    if size is not None and size <= AVATAR_REPLY_MAX:
        return obj
    rid = obj.get("id") if isinstance(obj, dict) else None
    detail = f"reply of {size} bytes" if size is not None else "unserializable reply"
    return {"jsonrpc": "2.0", "id": rid,
            "error": {"code": 4071, "message": f"Avatar too large for Hermes Deck ({detail}; max {AVATAR_MAX_BYTES} bytes of image)"}}


def launch_profile_reply(obj, launch_home):
    """Preserve the engine's omitted-profile list scope on inline and pooled replies."""
    result = obj.get("result") if isinstance(obj, dict) else None
    if not isinstance(result, dict) or not isinstance(result.get("sessions"), list) or not callable(launch_home):
        return obj
    try:
        from hermes_constants import profile_name_for_home
        profile = profile_name_for_home(launch_home())
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        return obj
    if not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", profile):
        return obj
    return dict(obj, result=dict(result, launch_profile=profile))


def request_arrival_reply(obj, server):
    """Copy trusted, still-registered request arrival seconds and the owning profile onto live frames and reconnect rows."""
    if not isinstance(obj, dict):
        return obj
    result = obj.get("result")
    replay = isinstance(result, dict) and isinstance(result.get("open_requests"), list)
    rows = result["open_requests"] if replay else [obj]
    if not replay and ("method" not in obj or "id" not in obj):
        return obj
    requests = getattr(server, "_server_requests", None)
    sessions = getattr(server, "_sessions", None)

    def decorate(row):
        if not isinstance(row, dict):
            return row
        # This reserved field is supplied only by this boundary, never by a tool/client payload.
        clean = {k: v for k, v in row.items() if k != "request_created_at"}
        try:
            from hermes_constants import profile_name_for_home
            with requests._lock:
                req = requests._open.get(row.get("id"))
                if req is None or row.get("id") != req.id or row.get("method") != req.method:
                    return clean
                expected = req.snapshot() if replay else req.frame()
                if row.get("params") != expected["params"]:
                    return clean
                session = sessions.get(req.sid)
                if not isinstance(session, dict):
                    return clean
                home = session.get("profile_home") or server._launch_home()
                profile = profile_name_for_home(home)
                if not isinstance(profile, str) or not PROFILE_NAME.fullmatch(profile):
                    return clean
                scopes = [row, row["params"]]
                if replay:
                    if "session_id" in result and result["session_id"] != req.sid:
                        return clean
                    scopes += [result, result.get("info", {})]
                for scope in scopes:
                    if isinstance(scope, dict) and any(scope[key] != profile for key in ("profile", "profile_name") if key in scope):
                        return clean
                # The owning profile, from the registry's own session (Hermes' frames carry none): the Deck
                # answers it to that profile instead of refusing an unbound request.
                stamped = dict(clean, params=dict(row["params"], profile_name=profile))
                created = req.created_at
                if type(created) not in (int, float) or not math.isfinite(created) or created <= 0:
                    return stamped
                return dict(stamped, request_created_at=created)
        except Exception:
            return clean  # Legacy engines and compute-host mirrors keep the existing unstamped path.

    decorated = [decorate(row) for row in rows]
    return dict(obj, result=dict(result, open_requests=decorated)) if replay else decorated[0]


def open_request(server, request_id):
    """(sid, method) of a still-open server request, read before request.answer settles it; None when unknown."""
    try:
        requests = getattr(server, "_server_requests", None)
        if requests is None or not isinstance(request_id, str):
            return None
        with requests._lock:
            req = requests._open.get(request_id)
            if req is None or not isinstance(req.sid, str) or not isinstance(req.method, str):
                return None
            return req.sid, req.method
    except Exception:
        return None  # an engine without this table keeps the old behaviour


def withdraw_answered(server, request_id, opened, response):
    """Hermes sends request.cancel only when a request times out or is interrupted, never when one window answers
    it, so every other attached Deck (the phone after the desktop answered, or the reverse) kept the card and
    could not clear it. After a request.answer that settled it ("ok"), withdraw it from every window with
    Hermes' own event, routed like the request was. Never raises."""
    try:
        result = response.get("result") if isinstance(response, dict) else None
        if opened is None or not isinstance(result, dict) or result.get("status") != "ok":
            return False
        sid, method = opened
        emit = getattr(server, "_emit", None)
        if not callable(emit):
            return False
        emit("request.cancel", sid, {"id": request_id, "method": method, "reason": "answered"})
        return True
    except Exception:
        logger.debug("Hermes Deck: answered request %s not withdrawn from other windows", request_id, exc_info=True)
        return False


# --- open approvals/questions on every Deck connection, live ------------------------------------------------------
# Hermes writes a server request only to its session's own transport (tui_gateway write_json): the Deck connection
# that created or resumed the session. When that Deck left (the owner switched to another host) or another Deck only
# watches this host, nobody saw the question, and Hermes' request.cancel followed the same dead route.
# What a Deck card shows. The masked prompts (sudo password, a named secret, a password-manager unlock, a login to
# save, a one-time code) travel exactly like approvals: the frame carries only Hermes' prompt params (never a value),
# and the answer goes back through request.answer, which this module never records, logs or echoes.
SECRET_REQUEST_KINDS = frozenset({"sudo", "secret", "vault.unlock_prompt", "vault.save_login", "vault.code"})
REQUEST_KINDS = frozenset({"approval", "clarify"}) | SECRET_REQUEST_KINDS
REQUEST_CARDS_MAX = 32       # BridgeClient's open-request cap
REQUEST_POLL_SECONDS = 0.5   # registry read while a Deck is connected (server_requests offers no subscription hook)
WITHDRAWN_MAX = 512


def request_frame_id(obj):
    """The id of a server-request frame a Deck card shows (REQUEST_KINDS), else None."""
    if isinstance(obj, dict) and obj.get("method") in REQUEST_KINDS and isinstance(obj.get("id"), str):
        return obj["id"]
    return None


def cancel_frame_id(obj):
    """The request id a request.cancel event withdraws, else None."""
    params = obj.get("params") if isinstance(obj, dict) and obj.get("method") == "event" else None
    if not isinstance(params, dict) or params.get("type") != "request.cancel":
        return None
    payload = params.get("payload")
    rid = payload.get("id") if isinstance(payload, dict) else None
    return rid if isinstance(rid, str) else None


class RequestCards:
    """One Deck connection's approval/question cards: exactly one arrival and one withdrawal per request, whichever
    path delivers it first (Hermes' session transport, the reconnect restore, or RequestHub). `send(obj)` writes one
    frame and may raise OSError; `lock` serializes it with the connection's other writes. Lock order: `lock`, then the
    registry's `_lock`, then RequestHub.lock."""

    def __init__(self, send, lock, server):
        self.send, self.lock, self.server = send, lock, server
        self.subscribed = False        # listed sessions: wants every open request, not only its sessions'
        self.shown = OrderedDict()     # request id -> (registry object, profile): cards this connection shows
        self.withdrawn = OrderedDict() # request ids this connection was told are gone

    def _registry(self):
        return getattr(self.server, "_server_requests", None)

    def _withdrew(self, rid):
        self.shown.pop(rid, None)
        self.withdrawn[rid] = True
        self.withdrawn.move_to_end(rid)
        while len(self.withdrawn) > WITHDRAWN_MAX:
            self.withdrawn.popitem(last=False)

    def admit(self, obj):
        """With `lock` held, for a frame Hermes routes here: False drops a duplicate. Returns (send?, new request?)."""
        rid = request_frame_id(obj)
        if rid is not None:
            if rid in self.shown or rid in self.withdrawn:
                return False, False
            profile = obj["params"].get("profile_name") if isinstance(obj.get("params"), dict) else None
            requests = self._registry()
            if isinstance(profile, str) and requests is not None:
                # only a stamped frame (request_arrival_reply proved the registry entry and profile) is tracked
                with requests._lock:
                    req = requests._open.get(rid)
                if req is not None:
                    self.shown[rid] = (req, profile)
                    return True, True
            return True, False
        rid = cancel_frame_id(obj)
        if rid is not None:
            if rid in self.withdrawn:
                return False, False
            self._withdrew(rid)
        return True, False

    def _cancel(self, rid, req, profile, reason):
        self.send({"jsonrpc": "2.0", "method": "event", "params": {
            "type": "request.cancel", "session_id": req.sid, "profile_name": profile,
            "payload": {"id": rid, "method": req.method, "reason": reason}}})
        self._withdrew(rid)

    def sync(self, fresh, settling):
        """Withdraw cards whose request left the registry; offer (when subscribed) every open one not shown yet.
        `fresh`: [(registry object, frame)] read under the registry lock; `settling(rid)`: an answer is in flight."""
        requests = self._registry()
        if requests is None:
            return
        with self.lock:
            with requests._lock:
                ended = [(rid, req, profile) for rid, (req, profile) in self.shown.items()
                         if requests._open.get(rid) is not req and not settling(rid)]
            for rid, req, profile in ended:
                self._cancel(rid, req, profile, "expired")
            if not self.subscribed:
                return
            for req, frame in fresh:
                if req.id in self.shown or req.id in self.withdrawn:
                    continue
                obj = request_arrival_reply(frame, self.server)
                # Only the registry/owning-session check adds this field: missing, expired or conflicting-profile
                # requests are not offered.
                if "request_created_at" in obj:
                    self.send(obj)
                    self.shown[req.id] = (req, obj["params"]["profile_name"])

    def withdraw(self, rid, reason):
        with self.lock:
            entry = self.shown.get(rid)
            if entry is not None:
                self._cancel(rid, entry[0], entry[1], reason)


class RequestHub:
    """Every open approval, question and masked prompt of this Hermes process on every Deck connection that listed
    sessions, live, and withdrawn everywhere once it is answered, expired or cancelled. Hermes' tui_gateway.server_requests has no
    subscription hook, so the hub reads its registry under the registry's own lock every REQUEST_POLL_SECONDS while
    a Deck is connected, and at once when a request passes through any Deck connection. It never attaches a
    connection to a session, never takes over controls and never replays an answer."""

    def __init__(self, server):
        self.server = server
        self.lock = threading.Lock()
        self.cards = []          # RequestCards of the connected Decks
        self.answering = {}      # request id -> request.answer calls in flight (withdrawn as "answered", not expired)
        self.wake = threading.Event()

    def add(self, cards):
        with self.lock:
            self.cards.append(cards)

    def remove(self, cards):
        with self.lock:
            if cards in self.cards:
                self.cards.remove(cards)

    def settling(self, rid):
        with self.lock:
            return rid in self.answering

    @contextmanager
    def answer(self, rid):
        """Around a request.answer: the sweep does not call that request expired while its answer settles."""
        if not isinstance(rid, str):
            yield
            return
        with self.lock:
            self.answering[rid] = self.answering.get(rid, 0) + 1
        try:
            yield
        finally:
            with self.lock:
                left = self.answering.pop(rid, 1) - 1
                if left > 0:
                    self.answering[rid] = left

    def answered(self, rid):
        """A request.answer settled `rid`: withdraw it (reason answered) from every connection that shows it."""
        with self.lock:
            cards = list(self.cards)
        for card in cards:
            try:
                card.withdraw(rid, "answered")
            except OSError:
                pass  # that connection is gone; its reader ends it

    def sweep(self, only=None):
        requests = getattr(self.server, "_server_requests", None)
        if requests is None:
            return  # older engines have no native request registry
        with self.lock:
            cards = [only] if only is not None else list(self.cards)
        if not cards:
            return
        with requests._lock:
            fresh = [(req, req.frame()) for req in requests._open.values()
                     if req.method in REQUEST_KINDS][-REQUEST_CARDS_MAX:]
        for card in cards:
            try:
                card.sync(fresh, self.settling)
            except OSError:
                pass

    def run(self, stop):
        while not stop.is_set():
            self.wake.wait(REQUEST_POLL_SECONDS)
            self.wake.clear()
            if stop.is_set():
                return
            try:
                self.sweep()
            except Exception:
                logger.debug("Hermes Deck bridge: open-request sweep failed", exc_info=True)


class OneInFlight:
    """At most one request of a kind in flight per control connection. acquire() returns a ticket, or None
    while another one runs; a ticket older than `stale` seconds no longer blocks (its reply never came)."""

    def __init__(self, stale=AVATAR_STALE_SECONDS, clock=time.monotonic):
        self.stale, self.clock, self.lock = stale, clock, threading.Lock()
        self.ticket, self.since = None, 0.0

    def acquire(self):
        with self.lock:
            if self.ticket is not None and self.clock() - self.since < self.stale:
                return None
            self.ticket, self.since = object(), self.clock()
            return self.ticket

    def release(self, ticket):
        with self.lock:
            if self.ticket is ticket:           # a stale ticket's late reply never frees a newer request
                self.ticket = None


class AvatarReply:
    """The transport one profiles.get_asset is dispatched with, instead of the connection's FanoutTransport.

    Hermes answers profiles.get_asset from its RPC pool and writes the reply through the transport bound to the
    request. Through FanoutTransport the reply would be queued for every attached peer, and a few ~1.3 MB avatars
    at once overflow its 4 MiB per-peer backlog: Hermes then closes the Deck's control connection. Here the reply
    goes to the asking connection only, written on its own thread (a slow peer never holds a pool worker), after
    guard_avatar_reply. `done` runs once that reply is written; any other frame goes to `fallback`.
    """

    def __init__(self, peer, fallback, request_id, done):
        self.peer, self.fallback, self.request_id, self.done = peer, fallback, request_id, done
        self.lock, self.sent = threading.Lock(), False

    def write(self, obj):
        is_reply = (isinstance(obj, dict) and "method" not in obj and obj.get("id") == self.request_id
                    and ("result" in obj or "error" in obj))
        if not is_reply:
            return self.fallback.write(obj)
        with self.lock:
            if self.sent:
                return False
            self.sent = True
        threading.Thread(target=self._send, args=(guard_avatar_reply(obj),), name="hermes-deck-avatar", daemon=True).start()
        return True

    def _send(self, obj):
        try:
            self.peer.write(obj)
        finally:
            self.done()

    def close(self):
        pass


# --- activity: the Run and Plan tabs and the sub-agent detail on the direct connection -------------------------
# Per live session the observer keeps, in memory, its last ACTIVITY_TOOLS tool calls (call id, tool, args preview,
# duration, status, error, result preview: the 300-character redacted previews the events part writes) and its latest
# plan (events.parse_plan). Both are written, only when they changed, to <pid>.activity next to the snapshot file
# (never into the snapshot itself, which must stay small); stream.py forwards them as `deck.tools` / `deck.plan` events.
# subagent.list / subagent.tail replies are completed from the same memory (enrich_subagent_reply).
ACTIVITY_TOOLS = 20
ACTIVITY_SESSIONS = 64
ACTIVITY_MAX_BYTES = 4 * 1024 * 1024
ACTIVITY_SUFFIX = ".activity"
SUBAGENT_GOAL_MAX = 4000
SUBAGENT_TAIL_MAX = 16384
SUBAGENT_READS = ("subagent.list", "subagent.tail")
SUBAGENT_METHODS = {"subagent.list": {"session_id"}, "subagent.tail": {"session_id", "subagent_id"},
                    "subagent.interrupt": {"session_id", "subagent_id"},
                    "subagent.steer": {"session_id", "subagent_id", "text"}}
PLAN_METHOD = "deck.plan"
_EVENTS_KEY = "_hermes_deck_plugin_events"      # the name __init__._sibling loads events.py under


def events_part():
    """This plugin's events.py (its redaction and plan parser), the one copy per process; None when it cannot load."""
    mod = sys.modules.get(_EVENTS_KEY)
    if mod is not None:
        return mod
    try:
        spec = importlib.util.spec_from_file_location(_EVENTS_KEY, Path(__file__).resolve().parent / "events.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[_EVENTS_KEY] = mod
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        sys.modules.pop(_EVENTS_KEY, None)
        logger.warning("Hermes Deck bridge: events part unavailable for activity previews", exc_info=True)
        return None


def _preview(value, limit=None):
    """A redacted preview (events._clip: 300 characters), or None."""
    ev = events_part()
    if ev is None or value is None:
        return None
    try:
        if limit is None:
            return ev._clip(value)
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        text = ev._redact(text)
        return text if len(text) <= limit else text[:limit] + "…"
    except Exception:
        return None


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def subagent_params_ok(method, params):
    """Shape check for the subagent.* gateway methods (Hermes checks authority itself)."""
    keys = SUBAGENT_METHODS.get(method)
    if keys is None:
        return True
    if not keys <= set(params) or set(params) - keys - {"profile"} or not _sid_ok(params.get("session_id")):
        return False
    if "subagent_id" in keys and not (isinstance(params["subagent_id"], str) and re.fullmatch(r"[\x21-\x7e]{1,128}", params["subagent_id"])):
        return False
    if "text" in keys and not (isinstance(params["text"], str) and params["text"].strip() and len(params["text"]) <= 32000):
        return False
    return _profile_ok(params)


def _subagent_record(subagent_id):
    try:
        from tools.delegate_tool_registry import _active_subagents, _active_subagents_lock
        with _active_subagents_lock:
            record = _active_subagents.get(subagent_id)
            return dict(record) if isinstance(record, dict) else None
    except Exception:
        return None


def subagent_detail(observer, subagent_id, row=None, now=None):
    """What the Deck's sub-agent detail view needs about one live child, beyond Hermes' own roster row: its session id,
    reasoning effort, state, elapsed seconds, token counts and cost when Hermes has them, and its recent tool calls.
    Bounded and redacted; {} when the child is not in this process."""
    now = time.time() if now is None else now
    record = _subagent_record(subagent_id) or {}
    agent = record.get("agent")
    out = {}
    row = row if isinstance(row, dict) else {}
    goal = row.get("goal") if row.get("goal") is not None else record.get("goal")
    if isinstance(goal, str):
        out["goal"] = _preview(goal, SUBAGENT_GOAL_MAX)
    if isinstance(row.get("last_tool"), str):
        out["last_tool"] = _preview(row["last_tool"], 200)
    started = _number(row.get("started_at")) or _number(record.get("started_at"))
    if started:
        out["elapsed_s"] = round(max(0.0, now - started), 1)
    if agent is None:
        return out
    sid = str(getattr(agent, "session_id", "") or "")[:512]
    if sid:
        out["child_session_id"] = sid
    out["model"] = str(row.get("model") or getattr(agent, "model", "") or "")[:160]
    provider = str(getattr(agent, "provider", "") or "")[:160]
    if provider:
        out["provider"] = provider
    effort = reasoning_effort_of(agent)
    if effort:
        out["reasoning_effort"] = effort
    out["fast_mode"] = fast_mode_of(agent)
    tokens = {}
    for key, attr in (("input", "session_input_tokens"), ("output", "session_output_tokens"),
                      ("cache_read", "session_cache_read_tokens"), ("cache_write", "session_cache_write_tokens"),
                      ("reasoning", "session_reasoning_tokens"), ("api_calls", "session_api_calls")):
        value = _number(getattr(agent, attr, None))
        if value:
            tokens[key] = int(value)
    if tokens:
        out["tokens"] = tokens
    cost = _number(getattr(agent, "session_estimated_cost_usd", None))
    if cost is not None and cost > 0:
        out["cost_usd"] = round(cost, 6)
        status = str(getattr(agent, "session_cost_status", "") or "")[:32]
        if status:
            out["cost_status"] = status
    if sid and observer is not None:
        with observer.lock:
            node = observer.nodes.get(sid)
            if node is not None:
                out["state"] = node["state"]
                for key in ("context_used", "context_max", "context_percent"):
                    if key in node:
                        out[key] = node[key]
            activity = observer.activity.get(sid)
            out["tools"] = [dict(t) for t in activity["tools"]] if activity else []
    return out


def enrich_subagent_reply(method, response, observer, now=None):
    """subagent.list / subagent.tail replies completed with subagent_detail. Only rows Hermes itself returned (its own
    owner check) are completed, and a tail only when Hermes found the child's transcript (available). The tail text is
    redacted. Never raises: on any failure the reply goes out as Hermes wrote it."""
    try:
        result = response.get("result") if isinstance(response, dict) else None
        if not isinstance(result, dict):
            return response
        result = dict(result)
        if method == "subagent.list" and isinstance(result.get("subagents"), list):
            rows = []
            for row in result["subagents"][:64]:
                if isinstance(row, dict) and isinstance(row.get("subagent_id"), str):
                    row = {**row, **subagent_detail(observer, row["subagent_id"], row, now)}
                rows.append(row)
            result["subagents"] = rows
            delegations = []
            for row in result.get("delegations") or []:
                if isinstance(row, dict):
                    row = dict(row)
                    for key, limit in (("goal", SUBAGENT_GOAL_MAX), ("error", 600)):
                        if isinstance(row.get(key), str):
                            row[key] = _preview(row[key], limit)
                delegations.append(row)
            if isinstance(result.get("delegations"), list):
                result["delegations"] = delegations[:64]
        elif method == "subagent.tail":
            if isinstance(result.get("text"), str):
                text = result["text"][-SUBAGENT_TAIL_MAX:]
                result["text"] = _preview(text, SUBAGENT_TAIL_MAX + 1) or ""
            if result.get("available") is True and isinstance(result.get("subagent_id"), str):
                result.update({k: v for k, v in subagent_detail(observer, result["subagent_id"], None, now).items()
                               if k not in result})
        else:
            return response
        return {**response, "result": result}
    except Exception:
        logger.warning("Hermes Deck bridge: sub-agent reply left as is", exc_info=True)
        return response


_STORED_PLAN_TOOLS = ("todo_list", "todo", "omh_todo")
_STORED_PLAN_SQL = ("SELECT tool_name, content FROM messages WHERE session_id = ? AND role = 'tool'"
                    " AND tool_name IN ('todo_list', 'todo', 'omh_todo'){active} ORDER BY id DESC LIMIT 5")


def stored_plan(params, with_db=None):
    """deck.plan: the latest plan a stored session published, rebuilt from its newest todo_list / todo / omh_todo tool
    result in state.db (read-only handle; a compression continuation also looks at the sessions it continues).
    params: session_id, profile. -> {session_id, plan} (plan None when the session never published one)."""
    with_db = with_db or _profile_db
    if not isinstance(params, dict) or set(params) - {"session_id", "profile"} or not _profile_ok(params):
        raise ValueError("Unsupported plan parameter")
    sid, profile = params.get("session_id"), params.get("profile", "default")
    if not _sid_ok(sid):
        raise ValueError("A persisted session ID is required")
    ev = events_part()

    def read(db):
        row = db.get_session(sid)
        if row is None:
            raise ValueError("Persisted session not found")
        reader = getattr(db, "_read_all", None)
        if reader is None and callable(getattr(db, "tool_results", None)):  # a storage interface handle
            reader = lambda _sql, args: db.tool_results(args[0], _STORED_PLAN_TOOLS)
        if reader is None or ev is None:
            return None
        current, seen = row, set()
        for _ in range(6):                          # this session, then up to five sessions it continues
            cid = str(current.get("id") or sid) if isinstance(current, dict) else sid
            if cid in seen:
                break
            seen.add(cid)
            for active in (" AND COALESCE(active, 1) = 1", ""):
                try:
                    rows = reader(_STORED_PLAN_SQL.format(active=active), (cid,))
                except Exception:
                    continue
                for name, content in ((r[0], r[1]) for r in rows):
                    plan = ev.parse_plan(name, content)
                    if plan is not None:
                        return plan
                break
            parent = current.get("parent_session_id") if isinstance(current, dict) else None
            if not parent or (isinstance(current, dict) and current.get("source") == "subagent"):
                break
            current = db.get_session(parent)
            if current is None:
                break
        return None

    plan = with_db(profile, read, True)
    return {"session_id": sid, "plan": plan}


def safe_title(value):
    if not isinstance(value, str) or not value.strip():
        return ""
    title = value.splitlines()[0][:4096]
    title = re.sub(r"(?i)\bBearer\s+[^\s,;]+", "Bearer [redacted]", title)
    title = re.sub(r"(?i)\b(api[ _-]?key|access[ _-]?token|client[ _-]?secret|token|password|secret|authorization)\b[\"']?\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)", r"\1=[redacted]", title)
    title = re.sub(r"\b(?:sk-[A-Za-z0-9_-]{10,}|ghp_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9_-]{10,}|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)", "[redacted]", title)
    title = re.sub(r"(https?://)[^/\s:@]+:[^/\s@]+@", r"\1[redacted]@", title)
    return re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", " ", title)).strip()[:80]


class Observer:
    def __init__(self, directory, clock=time.time):
        self.directory = Path(directory)
        self.clock = clock
        self.nodes, self.routes, self.agents = {}, {}, {}
        self.dispatch_routes, self.pending_children = {}, {}
        self.lineage = {}  # subagent session id -> parent/identity, outlives the node (see _node)
        self.lease_seen = set()  # session ids whose agent held a durable turn lease when its turn started
        self.api_errors = {}     # session id -> turn id of the last api_request_error (turn-end verdict hint)
        self.quiet = {}          # session id -> (turn id, first time "no turn is running" was observed)
        self.lost = set()        # session ids whose agent object was garbage-collected while the node was live
        self.control_replies = OrderedDict()
        self.control_socket = ""
        self.lock = threading.RLock()
        self.sequence = 0
        self.pid = os.getpid()
        # session id -> {"tools": [recent tool calls], "plan": latest plan or None}; see ACTIVITY_* above
        self.activity = OrderedDict()
        self.activity_dirty = False
        self.retired = False     # set at exit: the record is removed and must not be written again
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        self._persist()

    def retire(self):
        """This process stops serving: remove its record, activity file and control socket, so no stream reader
        keeps reading (or connecting to) them after it is gone. Never raises."""
        with self.lock:
            self.retired = True
            names = [f"{self.pid}{suffix}" for suffix in (".json", ".tmp", ACTIVITY_SUFFIX, f"{ACTIVITY_SUFFIX}.tmp")]
            paths = [self.directory / name for name in names]
            if self.control_socket:
                paths.append(Path(self.control_socket))
            for path in paths:
                try:
                    path.unlink()
                except OSError:
                    pass

    def _activity(self, node):
        """The activity record of a live node (created on first use; the least recently used one goes past the cap)."""
        sid = node["session_id"]
        entry = self.activity.get(sid)
        if entry is None:
            entry = self.activity[sid] = {"tools": [], "plan": None}
        self.activity.move_to_end(sid)
        while len(self.activity) > ACTIVITY_SESSIONS:
            self.activity.popitem(last=False)
        self.activity_dirty = True
        return entry

    def _tool_started(self, node, tool_name, call_id, args):
        if node is None:
            return
        try:
            tools = self._activity(node)["tools"]
            tools.append({"call": str(call_id or "")[:128], "tool": str(tool_name or "")[:96], "args": _preview(args),
                          "ts": round(self.clock(), 3), "status": "running"})
            del tools[:-ACTIVITY_TOOLS]
        except Exception:   # a display record must never break the hook
            logger.warning("Hermes Deck bridge: tool activity not recorded", exc_info=True)

    def _tool_finished(self, node, *args):
        if node is None:
            return
        try:
            self._tool_record_end(node, *args)
        except Exception:
            logger.warning("Hermes Deck bridge: tool activity not recorded", exc_info=True)

    def _tool_record_end(self, node, tool_name, call_id, result, duration_ms, status, error_type, error_message):
        entry = self._activity(node)
        call = str(call_id or "")[:128]
        tool = next((t for t in reversed(entry["tools"]) if call and t["call"] == call), None)
        if tool is None:
            tool = {"call": call, "tool": str(tool_name or "")[:96], "args": None, "ts": round(self.clock(), 3)}
            entry["tools"].append(tool)
            del entry["tools"][:-ACTIVITY_TOOLS]
        failed = status in {"error", "failed", "blocked"} or bool(error_type)
        tool["status"] = str(status or ("error" if failed else "ok"))[:32]
        tool["ms"] = _number(duration_ms)
        tool["result"] = _preview(result)
        tool["err"] = (_preview(f"{error_type}: {error_message or ''}") if error_type
                       else _preview(error_message) if failed and error_message else None)
        ev = events_part()
        plan = ev.parse_plan(tool_name, result) if ev is not None and tool_name in getattr(ev, "PLAN_TOOLS", ()) and not failed else None
        if plan is not None:
            entry["plan"] = dict(plan, ts=round(self.clock(), 3))

    def activity_snapshot(self):
        """The activity of the live nodes, as written to <pid>.activity."""
        with self.lock:
            sessions = {}
            for sid, entry in self.activity.items():
                node = self.nodes.get(sid)
                if node is None:
                    continue
                sessions[sid] = {"profile_name": node.get("profile_name") or "default",
                                 "tools": [dict(t) for t in entry["tools"]], "plan": entry["plan"]}
            return json.loads(json.dumps({"schema": SCHEMA, "pid": self.pid, "updated_at": self.clock(),
                                          "sessions": sessions}, default=str))

    def _persist_activity(self):
        for sid in [s for s in self.activity if s not in self.nodes]:
            self.activity.pop(sid, None)
            self.activity_dirty = True
        if not self.activity_dirty:
            return
        self.activity_dirty = False
        try:
            data = json.dumps(self.activity_snapshot(), ensure_ascii=True)
            if len(data) > ACTIVITY_MAX_BYTES:
                return
            target = self.directory / f"{self.pid}{ACTIVITY_SUFFIX}"
            tmp = self.directory / f"{self.pid}{ACTIVITY_SUFFIX}.tmp"
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(data)
            os.replace(tmp, target)
        except OSError:
            logger.warning("Hermes Deck bridge: activity snapshot unavailable", exc_info=True)

    def _node(self, session_id):
        sid = str(session_id or "")[:512]
        if not sid:
            return None
        node = self.nodes.get(sid)
        if node is None:
            node = self.nodes[sid] = dict(
                session_id=sid, parent_session_id="", subagent_id="", role="main",
                model="", provider="", profile_name="default", source="", title="", observation_source="native_hook",
                active=False, platform="", name="Hermes", origin="native", state="idle", turn_id="",
                steps=[], updated_at=self.clock(), terminal_at=None, control_available=False,
            )
            # A subagent whose node was pruned (120 s after it ended) and is then seen again (a retry turn)
            # keeps its identity: it must never come back as a standalone top-level session.
            node.update(self.lineage.get(sid, {}))
        return node

    def _late(self, session_id):
        """The node a late hook (post_tool_call, on_session_end) reports on, never a resurrected one: a
        subagent already pruned after it ended is not rebuilt from a stray trailing hook."""
        sid = str(session_id or "")[:512]
        if sid not in self.nodes and sid in self.lineage:
            return None
        return self._node(sid)

    def _remember(self, node):
        """Remember which session a subagent belongs to (bounded), see _node."""
        if node["parent_session_id"]:
            self.lineage[node["session_id"]] = {k: node[k] for k in ("parent_session_id", "subagent_id", "role", "origin", "title", "name")}
            while len(self.lineage) > LINEAGE_MAX:
                self.lineage.pop(next(iter(self.lineage)))

    @staticmethod
    def _active_agent():
        try:
            from agent.subagent_lifecycle import get_active_subagent_parent
            return get_active_subagent_parent()
        except ImportError:
            return None

    @staticmethod
    def _is_spawn(tool_name, args):
        return tool_name == "delegate_task" and str((args or {}).get("action") or "spawn").strip().lower() == "spawn"

    def _step(self, node, text):
        if node is not None:
            node["steps"] = (node["steps"] + [str(text)[:96]])[-20:]
            node["updated_at"] = self.clock()

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(dict(schema=SCHEMA, pid=self.pid,
                sequence=self.sequence, updated_at=self.clock(), control_socket=self.control_socket,
                features=list(FEATURES), download_max=download_max(), nodes=self.nodes)))

    @staticmethod
    def _gateway_running(agent):
        """The TUI gateway's own `running` flag of the session that owns `agent` (cleared in its turn thread's
        finally, whatever way the turn ended); None when this agent is not a gateway session or no gateway is here."""
        try:
            from tui_gateway import server
            with server._sessions_lock:
                sessions = list(server._sessions.values())
        except Exception:
            return None
        for session in sessions:
            if isinstance(session, dict) and session.get("agent") is agent:
                return bool(session.get("running"))
        return None

    def _turn_running(self, sid, agent):
        """True/False when a real signal says whether a turn is executing on `agent`, None when nothing can tell.
        Never based on elapsed time: a long tool call keeps the gateway flag and the turn lease set."""
        running = self._gateway_running(agent)
        if running is not None:
            return running
        if sid in self.lease_seen:  # the durable turn lease is released in run_conversation's finally
            return getattr(agent, "_active_session_turn_lease_holder", None) is not None
        return None

    def _demote_stalled(self, now):
        """Backstop for a turn that ended without any terminal hook: after TURN_GRACE seconds of a continuous
        "no turn is running" signal (or of the agent object being gone) the node becomes error (an API error was
        seen during that turn) or idle, with terminal_at, so the Deck stops showing it as thinking."""
        for sid, node in self.nodes.items():
            if node["terminal_at"] is not None or node["state"] not in {"thinking", "working"}:
                self.quiet.pop(sid, None)
                continue
            ref = self.agents.get(sid)
            agent = ref() if ref else None
            over = sid in self.lost if agent is None else self._turn_running(sid, agent) is False
            if not over:
                self.quiet.pop(sid, None)
                continue
            turn, since = self.quiet.setdefault(sid, (node["turn_id"], now))
            if turn != node["turn_id"]:  # a new turn started since: measure again
                turn, since = self.quiet[sid] = (node["turn_id"], now)
            if now - since >= TURN_GRACE:
                node["state"] = "error" if self.api_errors.get(sid) == node["turn_id"] else "idle"
                node["terminal_at"] = now
                self._step(node, "Turn ended")
                self.quiet.pop(sid, None)

    def _persist(self):
        now = self.clock()
        self.nodes = {sid:n for sid,n in self.nodes.items()
                      if n["terminal_at"] is None or now - n["terminal_at"] < 120}
        self.lost.update(sid for sid, ref in self.agents.items() if ref() is None)
        self._demote_stalled(now)
        self.agents = {sid:ref for sid,ref in self.agents.items()
                       if sid in self.nodes and self.nodes[sid]["terminal_at"] is None and ref() is not None}
        for table in (self.lease_seen, self.api_errors, self.quiet, self.lost):
            for sid in [s for s in table if s not in self.nodes]:
                table.discard(sid) if isinstance(table, set) else table.pop(sid, None)
        for sid, node in self.nodes.items():
            node["control_available"] = sid in self.agents
            node["active"] = node["terminal_at"] is None and node["state"] in {"thinking","working"}
            agent = self.agents[sid]() if sid in self.agents else None
            if agent is not None:
                node["model"] = str(getattr(agent, "model", "") or node["model"])[:160]
                node["provider"] = str(getattr(agent, "provider", "") or node["provider"])[:160]
                effort = reasoning_effort_of(agent)
                if effort:
                    node["reasoning_effort"] = effort
                else:
                    node.pop("reasoning_effort", None)
                node["fast_mode"] = fast_mode_of(agent)
                compressor = getattr(agent, "context_compressor", None)
                used, maximum = getattr(compressor, "last_prompt_tokens", 0) or 0, getattr(compressor, "context_length", 0) or 0
                if isinstance(used, (int,float)) and isinstance(maximum, (int,float)) and used > 0 and maximum > 0:
                    used = min(used, maximum)
                    real = getattr(compressor, "last_real_prompt_tokens", None)
                    estimated = isinstance(real, (int,float)) and used != real
                    node.update(context_used=used, context_max=maximum, context_percent=round(used/maximum*100),
                                context_estimated=estimated, context_source="local_estimate" if estimated else "provider_usage")
        self.pending_children = {sid:entry for sid,entry in self.pending_children.items()
                                 if now-entry["observed_at"] < 120}
        self.sequence += 1
        if self.retired:
            return
        try:
            target = self.directory / f"{self.pid}.json"
            tmp = self.directory / f"{self.pid}.tmp"
            tmp.write_text(json.dumps(self.snapshot(), ensure_ascii=True), encoding="utf-8")
            tmp.chmod(0o600)
            os.replace(tmp, target)
        except OSError:
            # Display failures must never prevent a tool or agent from executing.
            logger.warning("Hermes Deck bridge: observer snapshot unavailable", exc_info=True)
        self._persist_activity()

    def pre_llm_call(self, session_id="", turn_id="", parent_session_id="", model="", platform="", **_):
        with self.lock:
            node = self._node(session_id)
            if node is None:
                return None
            node.update(model=str(model)[:160], platform=str(platform)[:32], state="thinking", terminal_at=None, turn_id=str(turn_id))
            node["source"] = str(platform or "")[:32]
            try:
                from hermes_constants import get_hermes_home, profile_name_for_home
                node["profile_name"] = profile_name_for_home(get_hermes_home()) or "default"
            except ImportError:
                pass
            agent = self._active_agent()
            if agent is not None and str(getattr(agent, "session_id", "") or "") == str(session_id):
                subagent_id = str(getattr(agent, "_subagent_id", "") or "")
                pending = self.pending_children.pop(subagent_id, None)
                if pending is not None:
                    self.subagent_start(child_session_id=session_id, child_subagent_id=subagent_id,
                                        **{k:v for k,v in pending.items() if k != "observed_at"})
                if subagent_id:
                    node["subagent_id"] = subagent_id[:512]
                    node["role"] = str(getattr(agent, "_delegate_role", "leaf") or "leaf")[:32]
                    parent_session_id = parent_session_id or getattr(agent, "_parent_session_id", "") or ""
                try:
                    self.agents[str(session_id)] = weakref.ref(agent)
                except TypeError:
                    pass
                if getattr(agent, "_active_session_turn_lease_holder", None) is not None:
                    self.lease_seen.add(str(session_id))
                else:
                    self.lease_seen.discard(str(session_id))
            self.quiet.pop(str(session_id), None)
            self.lost.discard(str(session_id))
            parent_session_id = parent_session_id or node["parent_session_id"]  # a retry turn keeps its parent
            if parent_session_id:
                node["parent_session_id"] = str(parent_session_id)[:512]
                if node["role"] == "main":
                    node["role"] = "leaf"
                label = node["title"] or f"{node['role']} {str(node['subagent_id'] or session_id)[-4:]}"
                node["name"] = f"{'OMH' if node['origin'] == 'omh' else 'Hermes'} · {label}"
            else:
                node["name"] = "Hermes · " + (str(platform or "CLI").capitalize())
            self.routes = {k:v for k,v in self.routes.items() if k[0] != str(session_id)}
            self.dispatch_routes = {k:v for k,v in self.dispatch_routes.items() if k[0] != str(session_id)}
            self._step(node, "Thinking")
            self._remember(node)
            self._persist()
            return None

    def pre_tool_call(self, tool_name="", session_id="", turn_id="", args=None, tool_call_id=None, **_):
        with self.lock:
            node = self._node(session_id)
            key = (str(session_id), str(turn_id))
            # Observe one route per dispatch for labels only; never gate native delegation.
            if self._is_spawn(tool_name, args) and key in self.routes:
                self.dispatch_routes[key] = self.routes.pop(key)
            if tool_name == "omh_delegate_route" and (args or {}).get("action", "set") in {"set", "fallback", "clear"}:
                self.routes.pop(key, None)
            if node is not None:
                node["state"] = "working"
                self._step(node, tool_name)
                self._tool_started(node, tool_name, tool_call_id, args)
            self._persist()
        return None

    def post_tool_call(self, tool_name="", session_id="", turn_id="", args=None, result=None, status="",
                       tool_call_id=None, duration_ms=None, error_type=None, error_message=None, **_):
        with self.lock:
            self._tool_finished(self._late(session_id), tool_name, tool_call_id, result, duration_ms, status,
                                error_type, error_message)
            key = (str(session_id), str(turn_id))
            if tool_name == "omh_delegate_route" and (args or {}).get("action", "set") in {"set", "fallback"}:
                try:
                    output = json.loads(result) if isinstance(result, str) else result
                    if status not in {"error", "blocked", "failed"} and isinstance(output, dict) and output.get("status") == "routed":
                        self.routes[key] = str(output.get("category", ""))[:64]
                except (ValueError, TypeError):
                    pass
            if self._is_spawn(tool_name, args):
                self.routes.pop(key, None)
            self._step(self._late(session_id), tool_name + (" · failed" if status in {"error", "failed"} else " · done"))
            self._persist()

    def subagent_start(self, parent_session_id="", parent_turn_id="", child_session_id="", child_subagent_id="", child_role="leaf", child_goal="", title="", origin="", **_):
        with self.lock:
            # Native identity comes from the host, never a name synthesized from a goal.
            parent = self._node(parent_session_id)
            key = (str(parent_session_id), str(parent_turn_id))
            routed = key in self.routes or key in self.dispatch_routes
            origin = origin or ("omh" if routed or (parent and parent["origin"] == "omh") else "native")
            title = safe_title(title or child_goal)
            if not child_session_id and child_subagent_id:
                agent = self._active_agent()
                if agent is not None and str(getattr(agent, "session_id", "") or "") == str(parent_session_id):
                    with getattr(agent, "_active_children_lock", None) or nullcontext():
                        child = next((c for c in getattr(agent, "_active_children", ())
                                      if getattr(c, "_subagent_id", None) == child_subagent_id), None)
                    child_session_id = getattr(child, "session_id", "") or ""
                if not child_session_id:
                    # A later pre_llm_call resolves the real persisted ID from this exact native child.
                    self.pending_children[str(child_subagent_id)] = dict(
                        parent_session_id=parent_session_id, parent_turn_id=parent_turn_id,
                        child_role=child_role, title=title, origin=origin, observed_at=self.clock())
                    return
            node = self._node(child_session_id)
            if node is None:
                return
            node.update(parent_session_id=str(parent_session_id), subagent_id=str(child_subagent_id),
                        role=str(child_role or "leaf"), origin=origin, state="thinking", terminal_at=None,
                        title=title,
                        name=f"{'OMH' if origin == 'omh' else 'Hermes'} · {title or str(child_role or 'leaf')+' '+str(child_subagent_id or child_session_id)[-4:]}")
            self._step(node, "Native subagent started")
            self._remember(node)
            self._persist()

    def subagent_stop(self, child_session_id="", child_status="", **_):
        with self.lock:
            node = self._late(child_session_id)
            if node is not None:
                node["state"] = "finished" if child_status == "completed" else ("idle" if child_status in {"interrupted", "cancelled"} else "error")
                node["terminal_at"] = self.clock()
                self._step(node, "Native subagent " + str(child_status))
            self._persist()

    def on_session_end(self, session_id="", turn_id="", completed=None, failed=False, interrupted=False, **_):
        with self.lock:
            node = self._late(session_id)
            if node is not None:
                if turn_id and node["turn_id"] and str(turn_id) != node["turn_id"]:
                    return
                if completed is None and not failed and not interrupted and node["terminal_at"] is not None:
                    return
                node["state"] = "error" if failed or (completed is False and not interrupted) else ("finished" if completed else "idle")
                node["terminal_at"] = self.clock()
                self._step(node, "Turn ended")
            self.routes = {k:v for k,v in self.routes.items() if k[0] != str(session_id)}
            self.dispatch_routes = {k:v for k,v in self.dispatch_routes.items() if k[0] != str(session_id)}
            self._persist()

    def pre_transcription(self, **kwargs):
        return pre_transcription_hint(**kwargs)

    def api_request_error(self, session_id="", turn_id="", **_):
        """One failed provider attempt (retried or not). Not a turn end by itself: it only remembers that this turn
        saw an API error, so a turn that then ends without any terminal hook is reported as error, not idle."""
        with self.lock:
            sid = str(session_id or "")[:512]
            if sid in self.nodes and turn_id:
                self.api_errors[sid] = str(turn_id)
                self._step(self.nodes[sid], "API error")
                self._persist()

    def control(self, method, params, request_id=None):
        # Exact JSON-RPC retries are bounded and idempotent; command text is never retained.
        with self.lock:
            key = (type(request_id).__name__, str(request_id)) if request_id is not None else None
            digest = hashlib.sha256(json.dumps([method, params], sort_keys=True).encode()).digest()
            previous = self.control_replies.get(key) if key is not None else None
            if previous is not None:
                return dict(previous[1]) if previous[0] == digest else {"status": "duplicate_id_conflict"}
            result = self._control(method, params)
            if key is not None:
                self.control_replies[key] = (digest, dict(result))
                if len(self.control_replies) > 256:
                    self.control_replies.popitem(last=False)
            return result

    def _control(self, method, params):
        sid = str(params.get("session_id", ""))
        with self.lock:
            node = self.nodes.get(sid)
            ref = self.agents.get(sid)
            agent = ref() if ref else None
            if node is None or agent is None or node["terminal_at"] is not None:
                return {"status":"not_running"}
            if not params.get("turn_id") or params["turn_id"] != node["turn_id"]:
                return {"status":"stale"}
            if getattr(agent, "_current_turn_id", node["turn_id"]) != node["turn_id"]:
                return {"status":"stale"}
            if method == "native.interrupt":
                from agent.interrupt_compat import request_hard_interrupt
                accepted = request_hard_interrupt(agent, "Stopped from Hermes Deck", tool_reason="user_interrupt")
                return {"status":"interrupted" if accepted else "unsupported"}
            if method not in {"native.steer", "native.redirect"}:
                return {"status":"unsupported"}
            text = params.get("text")
            if not isinstance(text, str) or not text.strip() or len(text)>32000:
                return {"status":"invalid_text"}
            verb = "steer" if method=="native.steer" else "redirect"
            callback = getattr(agent, verb, None)
            if not callable(callback):
                return {"status":"unsupported"}
            accepted = callback(text)
            return {"status":("queued" if verb=="steer" else "redirected") if accepted else "rejected"}

    def messages(self, params):
        """Bounded persisted history through Hermes' existing read-only display path."""
        if set(params) - {"session_id","profile","limit","offset","order","inline_images"}:
            raise ValueError("Unsupported history parameter")
        sid, profile = params.get("session_id"), params.get("profile", "default")
        limit, offset = params.get("limit", 40), params.get("offset", 0)
        if not isinstance(sid, str) or not sid.strip() or len(sid)>512:
            raise ValueError("A persisted session ID is required")
        if not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", profile):
            raise ValueError("A logical Hermes profile name is required")
        if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
            raise ValueError("Invalid history pagination")
        if params.get("order", "latest") != "latest" or params.get("inline_images", False) is not False:
            raise ValueError("History requires latest order and inline_images=false")
        if profile != "default":
            from hermes_constants import get_default_hermes_root
            if not (Path(get_default_hermes_root())/"profiles"/profile).is_dir():
                raise ValueError("Unknown Hermes profile")
        from hermes_cli.web_routers import sessions
        # The native endpoint also accepts title/prefix searches. This private
        # client selects exact IDs; prove existence before invoking that resolver.
        found = _with_store(profile, lambda db: db.get_session(sid) is not None, True)
        if not found:
            raise ValueError("Persisted session not found")
        return asyncio.run(sessions.get_session_messages(
            session_id=sid, profile=profile, limit=limit, offset=offset, order="latest",
            include_compacted=False, inline_images=False))

    def start_control(self, stop):
        # This is a private local socket inside the existing Hermes process. SSH is
        # the remote authentication boundary; no TCP listener or token is added.
        from tui_gateway import server
        from tui_gateway.transport import FanoutTransport, bind_transport, reset_transport
        fanout = FanoutTransport()
        file_reader = FileReader()  # deck.file_read grants, shared by every connection of this process
        server.register_live_transport(fanout)
        path = self.directory.parent / f"control-{self.pid}-{uuid.uuid4().hex[:8]}.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(path))
        path.chmod(0o600)
        listener.listen(8)
        listener.settimeout(.5)
        self.control_socket = str(path)
        with self.lock: self._persist()

        # Open approvals/questions reach every Deck connection that listed sessions, not only the session's own
        # (possibly gone) one, and leave every one of them again (RequestHub).
        hub = RequestHub(server)
        threading.Thread(target=hub.run, args=(stop,), name="hermes-deck-requests", daemon=True).start()

        class Peer:
            def __init__(self, conn):
                self.conn, self.lock = conn, threading.Lock()
                self.closed = threading.Event()
                self.cards = RequestCards(self._send, self.lock, server)
            def _send(self, obj):
                # self.lock held
                try:
                    self.conn.sendall(json.dumps(obj, ensure_ascii=True).encode() + b"\n")
                except OSError:
                    self.close()
                    raise
            def write(self, obj):
                try:
                    obj = launch_profile_reply(obj, getattr(server, "_launch_home", None))
                    obj = request_arrival_reply(obj, server)
                    with self.lock:
                        # one arrival and one withdrawal per request, whichever path delivers it first
                        send, arrived = self.cards.admit(obj)
                        if send: self.conn.sendall(json.dumps(obj,ensure_ascii=True).encode()+b"\n")
                    if arrived: hub.wake.set()  # the other Decks get it now, not at the next sweep
                    return True
                except OSError: return False
            def replay_requests(self):
                # Restore pending decisions, never answers or session ownership, and from now on receive every new
                # one live. Runs on the reader thread before the session.list reply, serialized with live writes, so
                # a cancellation cannot overtake it and leave a stale card on reconnect.
                self.cards.subscribed = True
                try:
                    hub.sweep(only=self.cards)
                except OSError:
                    pass

            def close(self):
                self.closed.set()
                hub.remove(self.cards)
                # FanoutTransport calls this when it drops the peer (backlog overflow). close() alone does not
                # release the socket while serve() still reads through conn.makefile(): the client would never
                # see EOF and keep a connection that no pooled reply or event reaches any more. shutdown() ends
                # it for real, so stream.py fails what was pending and reconnects on the next request.
                try: self.conn.shutdown(socket.SHUT_RDWR)
                except OSError: pass
                try: self.conn.close()
                except OSError: pass

        def serve(conn):
            conn.settimeout(None)
            peer = Peer(conn)
            # One event owner per caller, not the process-wide observation bus.
            connection_fanout = FanoutTransport()
            connection_fanout.attach(peer)
            fanout.attach(peer)
            hub.add(peer.cards)
            created = OrderedDict()  # runtime ids a Bot Chat session.create returned on this connection (session.title)
            avatars = OneInFlight()  # one profiles.get_asset at a time on this connection
            files, budget = file_reader, ReadBudget()  # deck.file_read: the shared reader and this connection's budget
            requests_replayed = False
            # History reads and inline gateway dispatches run here, in arrival order per session, so one slow read
            # never holds up this connection's other requests (request.answer and native.* stay on the reader).
            pool = OrderedPool()
            created_lock = threading.Lock()

            def pooled(request, work, deadline_running=False, abandon=None):
                rid = request.get("id")
                context = contextvars.copy_context()
                params = request.get("params") or {}
                task = ControlTask(lambda task: context.run(work, task), lambda: peer.write(busy_reply(rid)),
                                   abandon=abandon, deadline_running=deadline_running)
                if not pool.submit(params.get("session_id"), task) and task.settle():
                    if abandon: abandon()

            def history(task, request=None):
                params = request.get("params", {})
                try:
                    response = {"jsonrpc":"2.0","id":request.get("id"),"result":self.messages(params)}
                except ValueError as exc:
                    response = {"jsonrpc":"2.0","id":request.get("id"),"error":{"code":4000,"message":str(exc)}}
                except Exception:
                    logger.warning("Hermes Deck bridge: native history read unavailable", exc_info=True)
                    response = {"jsonrpc":"2.0","id":request.get("id"),"error":{"code":5000,"message":"Native Hermes history unavailable"}}
                if task.settle(): peer.write(response)

            def gateway(task, request=None, transport=None):
                method, params = request.get("method"), request.get("params", {})
                if not task.settle():
                    if isinstance(transport, AvatarReply): transport.done()
                    return
                token = bind_transport(transport)
                try:
                    response = server.dispatch(request, transport=transport)
                    if method in SUBAGENT_READS:
                        # the sub-agent detail view: Hermes' own reply, completed (and redacted) here
                        response = enrich_subagent_reply(method, response, self)
                    # session.create answers inline (not a long handler); a pooled reply is not seen here, which
                    # only means session.title stays refused (Hermes then titles the chat after its first turn).
                    # Only a Bot Chat create (title "Bot Chat", hidden) is recorded, before its reply leaves, so a
                    # session.title that follows the reply finds it: a plain session may never be titled "Bot Chat".
                    result = response.get("result") if creates_bot_chat(method, params) and isinstance(response, dict) else None
                    if isinstance(result, dict) and isinstance(result.get("session_id"), str):
                        with created_lock:
                            created[result["session_id"]] = True
                            while len(created) > 256: created.popitem(last=False)
                    if response is not None: transport.write(response)
                except Exception:
                    if isinstance(transport, AvatarReply): transport.done()  # nothing was queued
                    logger.warning("Hermes Deck bridge: control request failed", exc_info=True)
                    peer.write({"jsonrpc":"2.0","id":request.get("id"),"error":{"code":-32603,"message":"Hermes Deck control failed"}})
                finally: reset_transport(token)
            try:
                with conn.makefile("rb") as incoming:
                    for line in incoming:
                        # Only deck.attach_submit / deck.transcribe may exceed 2 MiB (the method name is the first
                        # thing on the line), and each has its own ceiling (request_limit).
                        if line_refused(len(line), line[:300]): break
                        request = json.loads(line)
                        method,params = request.get("method"),request.get("params",{})
                        if not isinstance(params,dict): raise ValueError("Invalid params")
                        if len(line) > request_limit(method): raise ValueError("Request too large")
                        if method == TRANSCRIBE_METHOD:
                            start_transcription(request, peer.write)
                        elif method == FILE_METHOD:
                            peer.write(file_reply(request, files, budget))
                        elif method == FILE_GRANT_METHOD:
                            # the same authorization as deck.file_read; writes one ticket the relay streams from
                            peer.write(file_grant_reply(request, files, budget))
                        elif method in {"deck.appshot", ATTACH_METHOD}:
                            token = bind_transport(connection_fanout)
                            try: peer.write((submit_appshot if method == "deck.appshot" else submit_attachments)(request, server.dispatch, connection_fanout))
                            finally: reset_transport(token)
                        elif method == STAGED_METHOD:
                            # files the relay staged on this host's disk: moved, never read whole; off the reader thread
                            context = contextvars.copy_context()
                            threading.Thread(target=context.run, args=(staged_reply, request, connection_fanout, peer.write, server),
                                             name="hermes-deck-staged", daemon=True).start()
                        elif method in DRAFT_METHODS:
                            context = contextvars.copy_context()
                            handler = lambda p, _db=None, m=method: draft_operation(m, p)
                            threading.Thread(target=context.run,
                                             args=(lambda r=request, f=handler: peer.write(session_reply(r, f)),),
                                             daemon=True).start()
                        elif method in {INDEX_METHOD, UPDATE_METHOD, PLAN_METHOD}:
                            # a store read can take seconds on a big state.db: off the connection's reader thread
                            handler = (session_index if method == INDEX_METHOD else session_update if method == UPDATE_METHOD
                                       else stored_plan)
                            threading.Thread(target=lambda r=request, f=handler: peer.write(session_reply(r, f)),
                                             daemon=True).start()
                        elif method == TAKEOVER_METHOD:
                            context = contextvars.copy_context()
                            threading.Thread(target=context.run,
                                             args=(takeover_reply, request, connection_fanout, peer.write, server),
                                             daemon=True).start()
                        elif method == REASONING_METHOD:
                            peer.write(reasoning_reply(request, connection_fanout))
                        elif method in {"native.steer","native.redirect","native.interrupt"}:
                            peer.write({"jsonrpc":"2.0","id":request.get("id"),"result":self.control(method,params,request_id=request.get("id"))})
                        elif method == "session.messages":
                            pooled(request, lambda task, r=request: history(task, r), deadline_running=True)
                        elif allowed_request(method, params, created):
                            if method == "session.list" and not requests_replayed:
                                peer.replay_requests()
                                requests_replayed = True
                            refusal = avatar_refusal(params) if method == "profiles.get_asset" else None
                            if refusal:
                                peer.write({"jsonrpc":"2.0","id":request.get("id"),"error":{"code":4071,"message":refusal}})
                                continue
                            transport = connection_fanout
                            if method == "profiles.get_asset":
                                # Each avatar reply is up to ~1.3 MB; several queued at once overflow Hermes'
                                # 4 MiB per-peer FanoutTransport backlog, which then closes this connection.
                                # So one at a time, answered to this connection only (AvatarReply).
                                ticket = avatars.acquire()
                                if ticket is None:
                                    peer.write({"jsonrpc":"2.0","id":request.get("id"),"error":{"code":4072,
                                                "message":"Another avatar request is in flight on this Hermes Deck connection"}})
                                    continue
                                transport = AvatarReply(peer, connection_fanout, request.get("id"),
                                                        lambda ticket=ticket: avatars.release(ticket))
                            if method != "request.answer":
                                abandon = transport.done if isinstance(transport, AvatarReply) else None
                                pooled(request, lambda task, r=request, t=transport: gateway(task, r, t), abandon=abandon)
                                continue
                            opened = open_request(server, params.get("id"))
                            token = bind_transport(transport)
                            try:
                                # any connection may answer a card it shows; Hermes' request.answer is not owner-bound.
                                # It stays on the reader: an answer must never be overtaken by later frames.
                                with hub.answer(params.get("id") if opened else None):
                                    response = server.dispatch(request, transport=transport)
                                    withdraw_answered(server, params.get("id"), opened, response)
                                    settled = response.get("result") if isinstance(response, dict) else None
                                    if opened and isinstance(settled, dict) and settled.get("status") == "ok":
                                        hub.answered(params.get("id"))
                                if response is not None: transport.write(response)
                            finally: reset_transport(token)
                        else:
                            peer.write({"jsonrpc":"2.0","id":request.get("id"),"error":{"code":-32601,"message":"Unsupported Hermes Deck control"}})
            except (OSError,ValueError,TypeError):
                pass
            finally:
                pool.close()
                connection_fanout.detach(peer)
                fanout.detach(peer)
                peer.close()

        try:
            while not stop.is_set():
                try:
                    conn,_ = listener.accept()
                    context = contextvars.copy_context()
                    threading.Thread(target=context.run,args=(serve,conn),daemon=True).start()
                except socket.timeout: continue
                except OSError: break
        finally:
            listener.close()
            server.unregister_live_transport(fanout)
            try:
                path.unlink()
            except OSError:
                pass


CONTROL_WORKERS = 4          # per control connection: requests that may block run here, never on its reader thread
CONTROL_DEADLINE = 10.0      # seconds: a request that has not started (or a history read still running) answers busy
BUSY_CODE = -32002


class ControlTask:
    """One request handed to an OrderedPool. ``settle()`` is True exactly once: whoever answers first (the work
    itself, or the pool's deadline with a busy error) owns the reply, so a request never gets two."""
    __slots__ = ("run", "busy", "abandon", "deadline_running", "queued", "started", "_done", "_lock")

    def __init__(self, run, busy, abandon=None, deadline_running=False):
        self.run, self.busy, self.abandon, self.deadline_running = run, busy, abandon, deadline_running
        self.queued, self.started, self._done, self._lock = time.monotonic(), None, False, threading.Lock()

    def settle(self):
        with self._lock:
            if self._done:
                return False
            self._done = True
            return True


class OrderedPool:
    """At most ``size`` requests of one control connection run at once, off its reader thread, in arrival order
    per key (a session id; requests without one share the key None). A request that waits longer than ``deadline``
    seconds, or a read-only one (``deadline_running``) that runs longer, is answered busy instead of staying
    silent; one that never started never runs. Nothing here raises into the caller."""

    def __init__(self, size=None, deadline=None, name="hermes-deck-control"):
        self.size = CONTROL_WORKERS if size is None else size
        self.deadline = CONTROL_DEADLINE if deadline is None else deadline
        self.name = name
        self.lock = threading.Lock()
        self.queues = {}          # key -> deque of ControlTask; the head runs or waits for a worker
        self.ready = deque()      # keys whose head may start now
        self.running = {}         # task -> key, while it runs
        self.workers = 0
        self.watching = False
        self.closed = False

    def submit(self, key, task):
        try:
            hash(key)
        except TypeError:
            key = repr(key)
        with self.lock:
            if self.closed:
                return False
            queue = self.queues.get(key)
            if queue is None:
                self.queues[key] = deque([task])
                self.ready.append(key)
            else:
                queue.append(task)
            while self.ready and self.workers < self.size:
                self.workers += 1
                threading.Thread(target=self._work, name=self.name, daemon=True).start()
            if not self.watching:
                self.watching = True
                threading.Thread(target=self._watch, name=f"{self.name}-deadline", daemon=True).start()
        return True

    def close(self):
        """The connection is gone: requests that have not started are dropped (their caller saw the connection end)."""
        with self.lock:
            self.closed = True
            dropped = [t for key, q in self.queues.items() for t in q if t not in self.running]
            for key in list(self.queues):
                self.queues[key] = deque(t for t in self.queues[key] if t in self.running)
                if not self.queues[key]:
                    del self.queues[key]
            self.ready.clear()
        for task in dropped:
            if task.settle():
                self._abandon(task)

    def _abandon(self, task):
        try:
            if task.abandon:
                task.abandon()
        except Exception:
            logger.debug("Hermes Deck bridge: abandon failed", exc_info=True)

    def _work(self):
        while True:
            with self.lock:
                if not self.ready or self.closed:
                    self.workers -= 1
                    return
                key = self.ready.popleft()
                task = self.queues[key][0]
                task.started = time.monotonic()
                self.running[task] = key
            try:
                task.run(task)
            except BaseException:
                logger.warning("Hermes Deck bridge: a pooled control request failed", exc_info=True)
            with self.lock:
                self.running.pop(task, None)
                queue = self.queues.get(key)
                if queue and queue[0] is task:
                    queue.popleft()
                if queue:
                    if not self.closed:
                        self.ready.append(key)
                elif key in self.queues:
                    del self.queues[key]

    def _watch(self):
        while True:
            time.sleep(min(.5, self.deadline / 4))
            late, now = [], time.monotonic()
            with self.lock:
                for key in list(self.queues):
                    queue = self.queues[key]
                    for task in list(queue):
                        if task in self.running:
                            if task.deadline_running and now - task.started > self.deadline:
                                late.append((task, False))
                        elif now - task.queued > self.deadline:
                            queue.remove(task)
                            late.append((task, True))
                    if not queue:
                        del self.queues[key]
                        if key in self.ready:
                            self.ready.remove(key)
                idle = not self.queues
                if idle:
                    self.watching = False
            for task, never_ran in late:
                if task.settle():
                    try:
                        task.busy()
                    except Exception:
                        pass
                    if never_ran:
                        self._abandon(task)
            if idle:
                return


def busy_reply(request_id):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": BUSY_CODE, "message": "Hermes Deck bridge busy; retry",
                                                         "data": {"retry": True}}}


_RECORD_RE = re.compile(r"^([0-9]{1,10})(?:\.json|\.tmp|\.activity|\.activity\.tmp)$")
_SOCKET_RE = re.compile(r"^control-([0-9]{1,10})-[0-9a-f]{8}\.sock$")
RECORD_ABANDONED_S = 3600   # a record this old belongs to no running observer (they rewrite it every 10 s)


def _pid_alive(pid):
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True             # exists, owned by someone else


def sweep_dead(directory, alive=None, now=None):
    """Remove what dead processes left in one observer base (`directory` = <HERMES_HOME>/hermes-deck): process
    records and activity files of dead pids (or untouched for an hour: a reused pid) and control sockets of dead
    pids. Only this base, only names this plugin writes; a live process's socket is never touched. Returns the
    number of files removed; never raises."""
    alive = alive or _pid_alive
    now = time.time() if now is None else now
    removed = 0
    for folder, pattern in ((Path(directory) / "processes", _RECORD_RE), (Path(directory), _SOCKET_RE)):
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            try:
                match = pattern.match(entry.name)
                if not match:
                    continue
                mode = entry.stat(follow_symlinks=False).st_mode
                if not (statmod.S_ISREG(mode) or statmod.S_ISSOCK(mode)):
                    continue
                pid = int(match.group(1))
                if pid == os.getpid():
                    continue
                dead = not alive(pid)
                if not dead and pattern is _RECORD_RE:
                    dead = now - entry.stat(follow_symlinks=False).st_mtime > RECORD_ABANDONED_S
                if dead:
                    os.unlink(entry.path)
                    removed += 1
            except (OSError, ValueError):
                continue
    return removed


def start(directory, on_unload=None):
    """Start observing (snapshots every 10 s) and serving the control socket. Returns the Observer whose
    hook methods (HOOKS) the plugin registers. `directory` is <HERMES_HOME>/hermes-deck."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    try:
        swept = sweep_dead(directory)
        if swept:
            logger.info("Hermes Deck bridge: removed %d files of exited processes", swept)
    except Exception:
        logger.debug("Hermes Deck bridge: sweep failed", exc_info=True)
    instance = Observer(directory / "processes")
    stop = threading.Event()

    def heartbeat():
        while not stop.wait(10):
            with instance.lock:
                instance._persist()

    def control():
        try:
            instance.start_control(stop)
        except Exception:
            # Snapshots still work without it: the Deck shows sessions, only live controls are unavailable.
            logger.warning("Hermes Deck bridge: control socket unavailable", exc_info=True)

    threading.Thread(target=heartbeat, name="hermes-deck-bridge-snap", daemon=True).start()
    context = contextvars.copy_context()
    threading.Thread(target=context.run, args=(control,), name="hermes-deck-bridge-control", daemon=True).start()
    def retire():
        stop.set()
        instance.retire()

    if callable(on_unload):
        on_unload(retire)
    try:
        import atexit
        atexit.register(instance.retire)
    except Exception:
        pass
    instance.stop = stop
    return instance
