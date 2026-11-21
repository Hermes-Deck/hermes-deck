"""deck.file_read / deck.file_grant for a link the profile's link map lists (deck-links.json): the link an agent
wrote for another chat frontend stands for a file on this host. No Hermes, no network; the transcript store and the
Hermes homes are fakes.

Run with any Python 3.10+:  python test_file_links.py
"""
import base64
import json
import tempfile
import unittest
from pathlib import Path

import observer
from testsupport import unittest_main

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
LINK = "/api/v1/files/0f0e0d0c-1111-2222-3333-444455556666/content"


class LinkBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "hermes-home"
        self.home.mkdir()
        self.store = self.root / "frontend" / "uploads"
        self.store.mkdir(parents=True)
        self.png = self.store / "0f0e0d0c_generated.png"
        self.png.write_bytes(PNG)
        self.map = self.home / observer.LINKS_FILE
        self.transcript = []
        self.reader = observer.FileReader(load_messages=self.load, roots=[self.home], spool=self.root / "spool",
                                          links=lambda profile, link: observer.link_target(profile, link, home=self.home))

    def load(self, profile, sid, limit, offset):
        return self.transcript[::-1][offset:offset + limit]

    def say(self, text, role="assistant"):
        self.transcript = [{"id": 1, "role": role, "content": text}]

    def list_links(self, links):
        self.map.write_text(json.dumps(links))
        observer._links_cache.clear()

    def read(self, path=LINK, offset=0, length=1024):
        return self.reader.read({"session_id": "s-1", "path": str(path), "offset": offset, "length": length})

    def refused(self, code, path=LINK):
        with self.assertRaises(observer.FileError) as caught:
            self.read(path)
        self.assertEqual(caught.exception.code, code, caught.exception.message)


class LinkReadTests(LinkBase):
    def test_a_listed_link_in_a_reply_serves_its_file_under_the_listed_name(self):
        self.list_links({LINK: {"path": str(self.png), "name": "generated.png"}})
        self.say(f"Done:\n\n![image]({LINK})\n\nAnything else?")
        result = self.read()
        self.assertEqual(base64.b64decode(result["data"]), PNG)
        self.assertEqual(result["name"], "generated.png")
        self.assertNotIn(str(self.root), json.dumps(result), "the reply never carries a host path")

    def test_a_bare_string_entry_is_the_path_and_keeps_the_files_own_name(self):
        self.list_links({LINK: str(self.png)})
        self.say(f"[clip.mp4]({LINK})")
        self.assertEqual(self.read()["name"], "0f0e0d0c_generated.png")

    def test_the_link_must_still_stand_in_an_assistant_message_of_the_session(self):
        self.list_links({LINK: str(self.png)})
        self.say("nothing offered here")
        self.refused(4081)
        self.say(f"![image]({LINK})", role="tool")
        self.refused(4081)
        self.say(f"@file:{LINK}", role="user")  # the narrow user grant: the file is outside the attachment folders
        self.refused(4080)

    def test_an_unlisted_link_names_no_file(self):
        self.say(f"![image]({LINK})")
        self.refused(4082)
        self.list_links({LINK + "x": str(self.png)})
        self.refused(4082)

    def test_a_listed_file_passes_the_same_checks_as_an_offered_path(self):
        secret = self.home / ".env"
        secret.write_text("TOKEN=x")
        key = self.store / "id_rsa"
        key.write_text("k")
        link = self.store / "link.png"
        link.symlink_to(self.png)
        self.say(f"![image]({LINK})")
        for target in (secret, key, link):
            self.list_links({LINK: str(target)})
            self.refused(4080)
        self.list_links({LINK: str(self.store)})
        self.refused(4082)

    def test_a_grant_ticket_holds_the_listed_file_and_answers_with_the_listed_name(self):
        self.list_links({LINK: {"path": str(self.png), "name": "generated.png"}})
        self.say(f"![image]({LINK})")
        reply = self.reader.grant({"session_id": "s-1", "path": LINK})
        self.assertEqual((reply["name"], reply["size"]), ("generated.png", len(PNG)))
        ticket = json.loads((self.root / "spool" / "downloads" / f"{reply['id']}.json").read_text())
        self.assertEqual(ticket["path"], str(self.png))

    def test_an_ordinary_offered_path_is_untouched_by_the_map(self):
        self.list_links({LINK: str(self.png)})
        self.say(f"MEDIA:{self.png}")
        self.assertEqual(self.read(self.png)["name"], "0f0e0d0c_generated.png")


class LinkMapTests(LinkBase):
    def test_bad_shapes_list_nothing(self):
        for raw in ("not json", "[]", json.dumps({"relative": str(self.png)}), json.dumps({LINK: "relative.png"}),
                    json.dumps({LINK: {"path": 7}}), json.dumps({LINK: None})):
            self.map.write_text(raw)
            observer._links_cache.clear()
            self.assertIsNone(observer.link_target("default", LINK, home=self.home), raw)

    def test_a_missing_or_oversized_map_lists_nothing(self):
        self.assertIsNone(observer.link_target("default", LINK, home=self.home))
        self.map.write_text(json.dumps({LINK: str(self.png)}) + " " * (observer.LINKS_MAX_BYTES + 1))
        observer._links_cache.clear()
        self.assertIsNone(observer.link_target("default", LINK, home=self.home))

    def test_the_name_is_one_plain_file_name(self):
        for given, shown in (("a.png", "a.png"), ("dir/b.png", "b.png"), ("..", None), ("x\ny.png", None), (7, None)):
            self.list_links({LINK: {"path": str(self.png), "name": given}})
            self.assertEqual(observer.link_target("default", LINK, home=self.home), (str(self.png), shown), given)

    def test_a_changed_map_is_read_again(self):
        self.list_links({LINK: str(self.png)})
        self.assertEqual(observer.link_target("default", LINK, home=self.home)[0], str(self.png))
        other = self.store / "other.png"
        other.write_bytes(PNG)
        self.map.write_text(json.dumps({LINK: str(other)}))  # another size: the cached copy is stale
        self.assertEqual(observer.link_target("default", LINK, home=self.home)[0], str(other))


if __name__ == "__main__":
    unittest_main()
