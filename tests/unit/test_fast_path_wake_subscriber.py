from __future__ import annotations

import json
from typing import Any

import pytest

import hmt_crypto.fast_path as fast_path


class _FakePubSub:
    def __init__(self, messages: list[dict[str, Any] | None]) -> None:
        self.messages = messages
        self.subscribe_calls: list[str] = []
        self.closed = False

    async def subscribe(self, channel: str) -> None:
        self.subscribe_calls.append(channel)

    async def get_message(self, **_: Any) -> dict[str, Any] | None:
        return self.messages.pop(0) if self.messages else None

    async def aclose(self) -> None:
        self.closed = True


class _FakeClient:
    def __init__(self, pubsub: _FakePubSub) -> None:
        self._pubsub = pubsub
        self.closed = False

    def pubsub(self) -> _FakePubSub:
        return self._pubsub

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_wake_subscriber_reuses_one_subscription(monkeypatch: pytest.MonkeyPatch) -> None:
    wake = {"accountId": "10000000-0000-4000-8000-000000000001"}
    pubsub = _FakePubSub(
        [
            {"type": "message", "data": json.dumps(wake)},
            {"type": "message", "data": json.dumps(wake)},
        ]
    )
    client = _FakeClient(pubsub)
    clients: list[_FakeClient] = []

    def fake_redis_client(*, subscription: bool = False) -> _FakeClient:
        assert subscription is True
        clients.append(client)
        return client

    monkeypatch.setattr(fast_path, "redis_client", fake_redis_client)
    subscriber = fast_path.RedisWakeSubscriber(fast_path.ORDER_CHANNEL)

    assert await subscriber.wait(0.25) == wake
    assert await subscriber.wait(0.25) == wake
    assert clients == [client]
    assert pubsub.subscribe_calls == [fast_path.ORDER_CHANNEL]

    await subscriber.aclose()

    assert pubsub.closed is True
    assert client.closed is True


@pytest.mark.asyncio
async def test_wake_subscriber_closes_partial_start_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailingPubSub(_FakePubSub):
        async def subscribe(self, channel: str) -> None:
            await super().subscribe(channel)
            raise ConnectionError("unavailable")

    pubsub = FailingPubSub([])
    client = _FakeClient(pubsub)
    monkeypatch.setattr(
        fast_path,
        "redis_client",
        lambda *, subscription=False: client,
    )
    subscriber = fast_path.RedisWakeSubscriber(fast_path.ORDER_CHANNEL)

    with pytest.raises(ConnectionError, match="unavailable"):
        await subscriber.start()

    assert pubsub.closed is True
    assert client.closed is True
