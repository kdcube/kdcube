import asyncio
from types import SimpleNamespace

from kdcube_ai_app.apps.chat.sdk.storage import ai_bundle_storage


def test_closing_artifact_stream_awaits_backend_finalizer(monkeypatch):
    async def exercise():
        closed = []

        class Backend:
            async def iter_bytes_a(self, key, *, chunk_size):
                assert key == "cb/tenants/demo/projects/test/ai-bundle-storage/fixture/data.bin"
                assert chunk_size == 4
                try:
                    yield b"data"
                    yield b"more"
                finally:
                    await asyncio.sleep(0)
                    closed.append(True)

        monkeypatch.setattr(ai_bundle_storage, "get_settings", lambda: SimpleNamespace())
        monkeypatch.setattr(ai_bundle_storage, "create_storage_backend", lambda uri: Backend())
        storage = ai_bundle_storage.BundleArtifactStorage(
            tenant="demo", project="test", bundle_id="fixture", storage_uri="s3://synthetic",
        )
        stream = storage.iter_bytes("data.bin", chunk_size=4)
        assert await anext(stream) == b"data"
        assert closed == []
        await stream.aclose()
        assert closed == [True]

    asyncio.run(exercise())
