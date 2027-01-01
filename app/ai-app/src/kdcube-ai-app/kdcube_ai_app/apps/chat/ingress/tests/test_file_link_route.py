# SPDX-License-Identifier: MIT
"""The short-link route on chat ingress: a valid link serves the stored attachment, a head serves headers only, and every
refusal is the same 404. The store is a stand-in with the async read a remote store has."""

import asyncio
import types
import unittest
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from kdcube_ai_app.apps.chat.ingress.resources import resources as route
from kdcube_ai_app.apps.chat.sdk.solutions.conversation import attachment_links as al
from kdcube_ai_app.apps.chat.sdk.solutions.conversation.tests.test_attachment_links import FakeRedis

TENANT, PROJECT, OWNER = "t", "p", "user-1"
REL = f"cb/tenants/{TENANT}/projects/{PROJECT}/attachments/{OWNER}/conv-1/turn-1/note.txt"
NAME = "c" * 43


class FakeBackend:
    def __init__(self, files):
        self.files = files

    async def read_bytes_a(self, rel):
        if rel not in self.files:
            raise FileNotFoundError(rel)
        return self.files[rel]


class FakeTraffic:
    def __init__(self):
        self.sent = []

    def __call__(self, *args):
        self.sent.append(args)


class FileLinkRouteTest(unittest.TestCase):
    def setUp(self):
        self.files = {REL: b"hello, file"}
        self.redis = FakeRedis()
        self.traffic = FakeTraffic()
        self.store = SimpleNamespace(backend=FakeBackend(self.files))
        self._saved = route.get_settings
        route.get_settings = lambda: types.SimpleNamespace(TENANT=TENANT, PROJECT=PROJECT, STORAGE_PATH="unused")
        self.app = FastAPI()
        self.app.include_router(route.router)
        self.app.state.redis_async = self.redis
        self.app.state.conversation_store = self.store
        self.app.state.person_traffic = SimpleNamespace(sent=self.traffic)
        self.client = TestClient(self.app)
        asyncio.run(al.share_attachment(
            self.redis, tenant=TENANT, project=PROJECT, link_name=NAME, attachment_path=REL,
            file_name="note.txt", media_type="text/plain", size=11, owner=OWNER))

    def tearDown(self):
        route.get_settings = self._saved

    def test_a_fetch_serves_the_bytes_and_a_head_serves_only_headers(self):
        got = self.client.get(f"/file/get/{NAME}")
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.content, b"hello, file")
        self.assertIn("attachment", got.headers["content-disposition"])
        head = self.client.head(f"/file/get/{NAME}")
        self.assertEqual(head.status_code, 200)
        self.assertEqual(head.content, b"")
        self.assertEqual(self.traffic.sent[-1][2], OWNER)

    def test_the_twenty_first_fetch_is_refused_and_twenty_are_counted(self):
        for _ in range(al.MAX_FETCHES):
            self.assertEqual(self.client.get(f"/file/get/{NAME}").status_code, 200)
        self.assertEqual(self.client.get(f"/file/get/{NAME}").status_code, 404)
        self.assertEqual(len(self.traffic.sent), al.MAX_FETCHES)

    def test_unknown_and_malformed_names_are_the_same_404(self):
        self.assertEqual(self.client.get("/file/get/" + "d" * 43).status_code, 404)
        self.assertEqual(self.client.get("/file/get/x").status_code, 404)

    def test_an_attachment_that_is_gone_is_a_404(self):
        self.files.clear()
        self.assertEqual(self.client.get(f"/file/get/{NAME}").status_code, 404)

    def test_no_conversation_store_is_a_404(self):
        self.app.state.conversation_store = None
        self.assertEqual(self.client.get(f"/file/get/{NAME}").status_code, 404)


if __name__ == "__main__":
    unittest.main()
