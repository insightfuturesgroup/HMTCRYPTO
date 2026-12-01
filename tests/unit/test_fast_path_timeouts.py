import sys
from types import ModuleType
from unittest.mock import Mock

from hmt_crypto.fast_path import redis_client


def test_idle_subscription_has_no_command_read_timeout(monkeypatch):
    create = Mock()
    module = ModuleType("redis.asyncio")
    module.Redis = Mock(from_url=create)
    monkeypatch.setitem(sys.modules, "redis.asyncio", module)
    redis_client(subscription=True)
    assert create.call_args.kwargs["socket_timeout"] is None
    assert create.call_args.kwargs["socket_connect_timeout"] == 1
    redis_client()
    assert create.call_args.kwargs["socket_timeout"] == 2
