# SPDX-License-Identifier: MIT
"""Short links to one stored attachment: one entry in Redis, the same answer for the same attachment, a fetch limit."""

import asyncio
import unittest

from kdcube_ai_app.apps.chat.sdk.solutions.conversation import attachment_links as al

TENANT, PROJECT, OWNER = "t", "p", "user-1"
NAME = "a" * 43
OTHER = "b" * 43
PATH = f"cb/tenants/{TENANT}/projects/{PROJECT}/attachments/{OWNER}/conv-1/turn-1/note.txt"


class FakeRedis:
    """Only the calls attachment_links makes. Expiry is not simulated: the tests pass ``now`` themselves."""

    def __init__(self):
        self.data = {}

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def get(self, key):
        return self.data.get(key)

    async def incr(self, key):
        self.data[key] = str(int(self.data.get(key, 0)) + 1)
        return int(self.data[key])

    async def expire(self, key, seconds):
        return True

    def pipeline(self, transaction=True):
        return _Pipe(self)


class _Pipe:
    def __init__(self, redis):
        self.redis, self.queued = redis, []

    def incr(self, key):
        self.queued.append(("incr", key))

    def expire(self, key, seconds):
        self.queued.append(("expire", key, seconds))

    async def execute(self):
        out = []
        for op in self.queued:
            if op[0] == "incr":
                out.append(await self.redis.incr(op[1]))
            else:
                out.append(await self.redis.expire(op[1], op[2]))
        return out


def _run(coro):
    return asyncio.run(coro)


class AttachmentLinksTest(unittest.TestCase):
    def setUp(self):
        self.redis = FakeRedis()

    def _share(self, name=NAME, path=PATH, now=1000.0, owner=OWNER, ttl=900):
        return _run(al.share_attachment(
            self.redis, tenant=TENANT, project=PROJECT, link_name=name, attachment_path=path,
            file_name="note.txt", media_type="text/plain", size=12, owner=owner, ttl_seconds=ttl, now=now,
        ))

    def test_share_gives_the_route_and_the_end(self):
        answer = self._share()
        self.assertEqual(answer, {"path": f"/api/cb/resources/file/get/{NAME}", "expires_at": 1900})
        self.assertIsInstance(answer["expires_at"], int)

    def test_the_same_attachment_again_gives_the_same_answer_and_no_more_time(self):
        first = self._share(now=1000.0)
        again = self._share(now=1500.0)
        self.assertEqual(first, again)

    def test_the_same_name_for_another_attachment_is_refused(self):
        self._share()
        with self.assertRaises(al.LinkNameTaken):
            self._share(path=PATH.replace("note.txt", "other.txt"))

    def test_an_invalid_name_is_refused(self):
        for bad in ("short", "a" * 44, "a" * 42 + "/", ""):
            with self.assertRaises(al.LinkNameInvalid):
                self._share(name=bad)

    def test_a_path_outside_the_tenant_and_project_is_refused(self):
        with self.assertRaises(al.LinkRefused):
            self._share(path="cb/tenants/other/projects/p/attachments/x")
        with self.assertRaises(al.LinkRefused):
            self._share(path=f"cb/tenants/{TENANT}/projects/{PROJECT}/attachments/../../secret")

    def test_a_path_of_another_owner_or_a_sibling_folder_is_refused(self):
        base = f"cb/tenants/{TENANT}/projects/{PROJECT}/attachments/"
        for bad in (
            f"{base}user-2/conv-1/turn-1/note.txt",
            f"{base}user-10/conv-1/turn-1/note.txt",
            f"{base}{OWNER}//conv-1/note.txt",
            f"{base}{OWNER}/../user-2/note.txt",
            f"{base}{OWNER}/./note.txt",
            f"{base}{OWNER}",
        ):
            with self.assertRaises(al.LinkRefused, msg=bad):
                self._share(path=bad)

    def test_a_role_folder_of_the_owner_is_allowed(self):
        path = f"cb/tenants/{TENANT}/projects/{PROJECT}/attachments/registered/{OWNER}/conv-1/turn-1/note.txt"
        self.assertEqual(self._share(path=path)["expires_at"], 1900)

    def test_a_role_name_or_a_slash_as_owner_is_refused(self):
        path = f"cb/tenants/{TENANT}/projects/{PROJECT}/attachments/registered/conv-1/turn-1/note.txt"
        for owner in ("registered", "paid", "a/b", ""):
            with self.assertRaises(al.LinkRefused, msg=owner):
                _run(al.share_attachment(
                    self.redis, tenant=TENANT, project=PROJECT, link_name=NAME, attachment_path=path,
                    file_name="note.txt", media_type="text/plain", size=12, owner=owner, now=1000.0))

    def test_the_name_is_never_a_key(self):
        self._share()
        for key in self.redis.data:
            self.assertNotIn(NAME, key)

    def test_a_fetch_within_the_time_reads_the_entry_and_counts(self):
        self._share(now=1000.0)
        rec = _run(al.read_link(self.redis, tenant=TENANT, project=PROJECT, link_name=NAME, now=1100.0))
        self.assertEqual(rec["rel_path"], PATH)
        self.assertEqual(rec["owner"], OWNER)

    def test_a_head_reads_without_counting(self):
        self._share(now=1000.0)
        _run(al.read_link(self.redis, tenant=TENANT, project=PROJECT, link_name=NAME, count=False, now=1100.0))
        self.assertFalse(any(key.endswith(":fetches") for key in self.redis.data))

    def test_after_the_time_nothing_is_served(self):
        self._share(now=1000.0)
        with self.assertRaises(al.LinkRefused):
            _run(al.read_link(self.redis, tenant=TENANT, project=PROJECT, link_name=NAME, now=1900.0))

    def test_an_unknown_name_is_refused(self):
        with self.assertRaises(al.LinkRefused):
            _run(al.read_link(self.redis, tenant=TENANT, project=PROJECT, link_name=OTHER, now=1000.0))

    def test_twenty_fetches_then_no_more(self):
        self._share(now=1000.0)
        for _ in range(al.MAX_FETCHES):
            _run(al.read_link(self.redis, tenant=TENANT, project=PROJECT, link_name=NAME, now=1001.0))
        with self.assertRaises(al.LinkRefused):
            _run(al.read_link(self.redis, tenant=TENANT, project=PROJECT, link_name=NAME, now=1001.0))

    def test_the_disposition_follows_the_list_of_what_a_page_shows(self):
        self.assertEqual(al.disposition("image/png"), "inline")
        self.assertEqual(al.disposition("application/pdf"), "inline")
        self.assertEqual(al.disposition("text/plain"), "attachment")
        self.assertEqual(al.disposition("application/zip"), "attachment")


if __name__ == "__main__":
    unittest.main()
