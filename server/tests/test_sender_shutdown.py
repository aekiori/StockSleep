"""Exercise actual FastAPI lifespan and installed SDK close method without a key or an FCM send."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import firebase_admin
from firebase_admin import messaging
import pytest

from stocksleep.app import create_app
from stocksleep.config import Settings
from stocksleep.process_lock import SingleProcessLock
from stocksleep.sender import FirebaseSender


@pytest.mark.parametrize("failure", [None, "catalog", "sender"])
def test_sender_closes_outside_loop_and_unlocks_on_errors(tmp_path, clock, monkeypatch, failure):
    # Only the registry and HTTP client are stand-ins. The installed messaging
    # close implementation really invokes asyncio.run on the worker thread.
    settings = Settings(test_mode=True, database=tmp_path / "close.db", device_id="unit",
                        device_token="synthetic-application-token-with-32-characters")
    closed = []
    sender = FirebaseSender.__new__(FirebaseSender)
    sender.ready = True
    sender._app = object()
    catalog = SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("catalog") if failure == "catalog" else None))

    async def drained():
        await asyncio.sleep(0)
        closed.append("drained")

    def delete(app):
        assert app is sender._app
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        messaging._MessagingService.close(SimpleNamespace(_async_client=SimpleNamespace(aclose=drained)))
        if failure == "sender":
            raise RuntimeError("sender")

    monkeypatch.setattr(firebase_admin, "delete_app", delete)
    app = create_app(settings, clock=clock, sender=sender, catalog=catalog, start_workers=True)

    async def exercise():
        async with app.router.lifespan_context(app):
            assert app.state.store._live is not None and sender.ready

    if failure is None:
        asyncio.run(exercise())
    else:
        with pytest.raises(RuntimeError, match=failure):
            asyncio.run(exercise())
    assert closed == ["drained"] and not sender.ready and app.state.store._live is None
    catalog.close.assert_awaited_once()
    lock = SingleProcessLock(settings.database)
    lock.acquire()
    lock.release()
