"""hermes-deck, bridge part: the session readers over Hermes' storage interface handle (Hermes 0.23.3+).

Run with any Python 3.10+ (no Hermes, no network):  python test_store_view.py

Since the storage split Hermes' sessions._with_db hands its callback a handle with repositories (`sessions`,
`messages`, `lineage`) where it used to hand a SessionDB. These tests drive deck.session_index, deck.session_update,
deck.plan and the stored-history read through a double of that handle, and check that a SessionDB still passes
through untouched.
"""
import importlib.util
import json
import sys
import types
import unittest
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Optional
from unittest.mock import patch

from testsupport import unittest_main

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("hermes_deck_observer_store_view_test", HERE / "observer.py")
observer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(observer)


# --- the slice of Hermes' `persistence.conversation` the plugin imports ------------------------------------------
class SessionOrder(Enum):
    STARTED_AT = "started_at"
    LAST_ACTIVE = "last_active"


@dataclass(frozen=True)
class SessionQuery:
    exclude_sources: tuple = ()
    archived_only: bool = False
    include_pinned: bool = False
    order: SessionOrder = SessionOrder.STARTED_AT


@dataclass(frozen=True)
class SessionWindow:
    limit: Optional[int] = 20
    offset: int = 0


@dataclass(frozen=True)
class TranscriptRead:
    limit: Optional[int] = None
    offset: int = 0
    latest: bool = False
    include_lineage: bool = False


def persistence_modules():
    sessions = types.ModuleType("persistence.conversation.sessions")
    sessions.SessionOrder, sessions.SessionQuery, sessions.SessionWindow = SessionOrder, SessionQuery, SessionWindow
    messages = types.ModuleType("persistence.conversation.messages")
    messages.TranscriptRead = TranscriptRead
    conversation = types.ModuleType("persistence.conversation")
    root = types.ModuleType("persistence")
    return {"persistence": root, "persistence.conversation": conversation,
            "persistence.conversation.sessions": sessions, "persistence.conversation.messages": messages}


@dataclass
class Record:
    row: dict

    def as_session_row(self):
        return dict(self.row)

    def as_list_row(self):
        return dict(self.row)


@dataclass
class Row:
    id: int
    session_id: str
    role: str
    content: Any
    tool_name: Optional[str] = None
    display_kind: Optional[str] = None

    def as_wire_row(self):
        return {"id": self.id, "session_id": self.session_id, "role": self.role, "content": self.content,
                "tool_name": self.tool_name, "display_kind": self.display_kind}


class Sessions:
    def __init__(self, rows):
        self.rows = {r["id"]: dict(r) for r in rows}
        self.listed, self.titled, self.pinned = [], [], []

    def get(self, sid):
        return Record(self.rows[sid]) if sid in self.rows else None

    def list_sessions(self, query, window, compact_rows=False):
        self.listed.append((query, window, compact_rows))
        rows = [r for r in self.rows.values() if bool(r.get("archived")) == query.archived_only
                and r.get("source") not in query.exclude_sources]
        return [Record(r) for r in rows[window.offset:window.offset + window.limit]]

    def set_title(self, sid, title):
        self.titled.append((sid, title))
        self.rows[sid]["title"] = title
        return True

    def set_pinned(self, sid, pinned):
        self.pinned.append((sid, pinned))
        self.rows[sid]["pinned"] = int(pinned)
        return True


class Messages:
    def __init__(self, rows):
        self.rows, self.reads = rows, []

    def read_transcript(self, sid, request=TranscriptRead()):
        self.reads.append((sid, request))
        rows = [r for r in self.rows if r.session_id == sid]
        if request.latest:
            end = len(rows) - request.offset
            return tuple(rows[max(0, end - (request.limit or len(rows))):max(0, end)])
        return tuple(rows[request.offset:request.offset + (request.limit or len(rows))])


class Lineage:
    def __init__(self, tips=None):
        self.tips = tips or {}

    def resolve_resume_target(self, sid):
        return self.tips.get(sid, sid)


class Handle:
    """A storage interface handle: repositories only. Any SessionDB method name raises AttributeError, as the real
    handle does for a name its interface does not declare."""

    def __init__(self, sessions, messages=(), tips=None):
        self.sessions, self.messages, self.lineage = Sessions(sessions), Messages(list(messages)), Lineage(tips)
        self.read_only = True


def with_db(db, seen=None):
    def run(profile, fn, read_only):
        if seen is not None:
            seen.append((profile, read_only))
        return fn(observer.store_view(db))
    return run


ROWS = [
    {"id": "s-a", "title": "First", "preview": "hello", "source": "tui", "started_at": 10, "last_active": 50,
     "message_count": 4, "archived": 0, "pinned": 1, "runtime_revision": 3},
    {"id": "s-b", "title": None, "preview": "p", "source": "webui", "started_at": 20, "last_active": None,
     "message_count": 2, "archived": 0, "pinned": 0, "runtime_revision": 0},
    {"id": "s-old", "title": "Old", "preview": "", "source": "tui", "started_at": 1, "last_active": 2,
     "message_count": 1, "archived": 1, "pinned": 0, "runtime_revision": 0},
]


class StoreViewTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict(sys.modules, persistence_modules())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_session_db_or_a_double_with_its_methods_is_used_as_it_is(self):
        db = types.SimpleNamespace(get_session=lambda sid: None)
        self.assertIs(observer.store_view(db), db)
        other = object()
        self.assertIs(observer.store_view(other), other)
        self.assertIsInstance(observer.store_view(Handle(ROWS)), observer.StoreView)

    def test_index_reads_a_page_through_the_session_repository(self):
        handle, seen = Handle(ROWS), []
        out = observer.session_index({"profile": "bot-a", "limit": 50}, with_db(handle, seen))
        self.assertEqual(seen, [("bot-a", True)])
        self.assertEqual([r["id"] for r in out["sessions"]], ["s-a", "s-b"])
        first, second = out["sessions"]
        self.assertEqual((first["title"], first["last_active"], first["pinned"], first["profile"]), ("First", 50.0, True, "bot-a"))
        self.assertEqual((second["title"], second["last_active"]), ("", 20.0))
        query, window, compact = handle.sessions.listed[0]
        self.assertEqual((window.limit, window.offset, compact), (50, 0, True))
        self.assertEqual((query.order, query.archived_only, query.include_pinned), (SessionOrder.LAST_ACTIVE, False, True))
        self.assertEqual(sorted(query.exclude_sources), ["kanban", "oneshot", "tool"])

    def test_index_pages_the_archived_view(self):
        handle = Handle(ROWS)
        out = observer.session_index({"archived": "only", "limit": 1, "offset": 0}, with_db(handle))
        self.assertEqual([r["id"] for r in out["sessions"]], ["s-old"])
        query, window, _ = handle.sessions.listed[0]
        self.assertEqual((query.archived_only, query.include_pinned, window.limit), (True, False, 1))

    def test_index_shows_the_newest_visible_message_as_last_preview(self):
        handle = Handle(ROWS, [
            Row(1, "s-a", "user", "first question"),
            Row(2, "s-a", "assistant", [{"type": "text", "text": "A **bold** answer"}, {"type": "image"}]),
            Row(3, "s-a", "tool", "{}", tool_name="terminal"),
            Row(4, "s-a", "assistant", "internal note", display_kind="hidden"),
            Row(5, "s-a", "assistant", "   "),
            Row(6, "s-b", "tool", "{}", tool_name="terminal")])
        out = observer.session_index({"limit": 50}, with_db(handle))
        first, second = out["sessions"]
        self.assertEqual((first["last_role"], first["last_preview"], first["preview"]), ("assistant", "A bold answer", "hello"))
        self.assertNotIn("last_preview", second)  # only tool rows: the list keeps the first-message preview
        self.assertTrue(all(req.latest and req.limit == observer._VIEW_TAIL_ROWS for _, req in handle.messages.reads))

    def test_index_survives_a_failing_transcript_read(self):
        handle = Handle(ROWS)
        handle.messages.read_transcript = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("store busy"))
        out = observer.session_index({"limit": 50}, with_db(handle))
        self.assertEqual([r["id"] for r in out["sessions"]], ["s-a", "s-b"])
        self.assertNotIn("last_preview", out["sessions"][0])

    def test_update_renames_and_pins_through_the_session_repository(self):
        handle, seen = Handle(ROWS), []
        out = observer.session_update({"session_id": "s-b", "profile": "bot-a", "title": "  New \n name ", "pinned": True},
                                      with_db(handle, seen))
        self.assertEqual(out, {"ok": True, "title": "New name", "pinned": True})
        self.assertEqual(seen, [("bot-a", False)])
        self.assertEqual((handle.sessions.titled, handle.sessions.pinned), ([("s-b", "New name")], [("s-b", True)]))
        with self.assertRaises(ValueError):
            observer.session_update({"session_id": "missing", "title": "ok"}, with_db(handle))

    def test_plan_comes_from_the_newest_todo_result_and_looks_back_one_continuation(self):
        todo = lambda text: json.dumps({"todos": [{"id": "1", "content": text, "status": "pending"}],
                                        "summary": {"total": 1, "pending": 1, "in_progress": 0, "completed": 0, "cancelled": 0}})
        handle = Handle(
            [{"id": "tip", "parent_session_id": "root"}, {"id": "root"}, {"id": "bare"}],
            [Row(1, "root", "tool", todo("Old"), tool_name="todo_list"),
             Row(2, "root", "tool", "{}", tool_name="terminal"),
             Row(3, "root", "tool", json.loads(todo("New")), tool_name="todo_list")])
        seen = []
        out = observer.stored_plan({"session_id": "tip", "profile": "research"}, with_db(handle, seen))
        self.assertEqual(seen, [("research", True)])
        self.assertEqual(out["plan"]["items"][0]["text"], "New")  # a decoded cell parses like its stored text
        self.assertEqual(observer.stored_plan({"session_id": "bare"}, with_db(handle)), {"session_id": "bare", "plan": None})
        with self.assertRaises(ValueError):
            observer.stored_plan({"session_id": "missing"}, with_db(handle))

    def test_history_page_reads_the_resume_target_with_its_ancestors(self):
        handle = Handle([{"id": "root"}, {"id": "tip"}],
                        [Row(n, "tip", "user" if n % 2 else "assistant", f"m{n}") for n in range(1, 8)],
                        tips={"root": "tip"})
        native = types.ModuleType("hermes_cli.web_routers.sessions")
        calls = []

        def _with_db(profile, fn, read_only):
            calls.append((profile, read_only))
            return fn(handle)
        native._with_db = _with_db
        routers = types.ModuleType("hermes_cli.web_routers")
        routers.sessions = native
        with patch.dict(sys.modules, {"hermes_cli": types.ModuleType("hermes_cli"), "hermes_cli.web_routers": routers,
                                      "hermes_cli.web_routers.sessions": native}):
            page = observer._db_messages("default", "root", 3, 0)
            self.assertIsNone(observer._db_messages("default", "missing", 3, 0))
        self.assertEqual([m["content"] for m in page], ["m5", "m6", "m7"])
        self.assertEqual(calls, [("default", True), ("default", True)])
        sid, request = handle.messages.reads[0]
        self.assertEqual((sid, request.limit, request.latest, request.include_lineage), ("tip", 3, True, True))


if __name__ == "__main__":
    unittest_main()
