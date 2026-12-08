"""A redelivered broadcast handler task (same task id) runs its handler once.

With acks_late a message is redelivered when a worker dies before acking, or when a
redelivered dispatcher re-fans-out handler tasks under their deterministic
``{message_id}:{handler_id}`` ids. A handler that already succeeded for that id must
not run again; one that never finished must.
"""

import uuid
from collections.abc import Iterator

import pytest
from celery import Celery
from celery.backends.base import BaseKeyValueStoreBackend

from celery_salt.core.decorators import subscribe
from celery_salt.core.registry import InMemorySchemaRegistry, set_schema_registry
from celery_salt.integrations import registry as handler_registry_module
from celery_salt.integrations.dispatcher import create_topic_dispatcher
from celery_salt.integrations.registry import HandlerRegistry

TOPICS = (
    "dedupe.redelivered",
    "dedupe.distinct",
    "dedupe.failing",
    "dedupe.rpc",
    "dedupe.direct",
    "dedupe.backend_down",
    "dedupe.disabled",
    "dedupe.no_backend",
    "dedupe.redis_like",
    "dedupe.dispatched",
)
SCHEMA = {"type": "object", "properties": {"order_id": {"type": "string"}}}


@pytest.fixture(autouse=True)
def celery_app() -> Iterator[Celery]:
    schema_registry = InMemorySchemaRegistry()
    for topic in TOPICS:
        schema_registry.register_schema(
            topic=topic,
            version="v1",
            schema=SCHEMA,
            publisher_module="tests",
            publisher_class="DedupeEvent",
        )
    set_schema_registry(schema_registry)
    handler_registry_module._global_handler_registry = HandlerRegistry()
    app = Celery("dedupe_tests", broker="memory://", backend="cache+memory://")
    app.set_current()
    yield app


class RedisLikeBackend(BaseKeyValueStoreBackend):
    """Shaped like Celery's RedisBackend: a key-value backend that is not a
    KeyValueStoreBackend (that subclass is sync-only)."""

    store: dict[str, str] = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value):
        self.store[key] = value

    def expire(self, key, value):
        pass


def _task_id() -> str:
    return f"{uuid.uuid4()}:handler-1"


class TestHandlerDedupe:
    def test_redelivered_task_runs_handler_once(self) -> None:
        calls: list[str] = []

        @subscribe("dedupe.redelivered")
        def dedupe_redelivered_handler(data):
            calls.append(data.order_id)

        task_id = _task_id()
        dedupe_redelivered_handler.apply(args=[{"order_id": "o-1"}], task_id=task_id)
        dedupe_redelivered_handler.apply(args=[{"order_id": "o-1"}], task_id=task_id)

        assert calls == ["o-1"]

    def test_distinct_task_ids_each_run(self) -> None:
        calls: list[str] = []

        @subscribe("dedupe.distinct")
        def dedupe_distinct_handler(data):
            calls.append(data.order_id)

        dedupe_distinct_handler.apply(args=[{"order_id": "o-1"}], task_id=_task_id())
        dedupe_distinct_handler.apply(args=[{"order_id": "o-1"}], task_id=_task_id())

        assert calls == ["o-1", "o-1"]

    def test_failed_run_is_not_marked_so_redelivery_runs_again(self) -> None:
        calls: list[int] = []

        @subscribe("dedupe.failing")
        def dedupe_failing_handler(data):
            calls.append(1)
            if len(calls) == 1:
                raise ConnectionError("worker lost mid-task")

        task_id = _task_id()
        dedupe_failing_handler.apply(args=[{}], task_id=task_id)
        dedupe_failing_handler.apply(args=[{}], task_id=task_id)
        dedupe_failing_handler.apply(args=[{}], task_id=task_id)

        assert len(calls) == 2

    def test_rpc_calls_are_never_deduped(self) -> None:
        calls: list[int] = []

        @subscribe("dedupe.rpc")
        def dedupe_rpc_handler(data):
            calls.append(1)
            return {"ok": True}

        task_id = _task_id()
        payload = {"_tchu_meta": {"is_rpc": True}}
        dedupe_rpc_handler.apply(args=[payload], task_id=task_id)
        dedupe_rpc_handler.apply(args=[payload], task_id=task_id)

        assert len(calls) == 2

    def test_direct_call_without_task_id_always_runs(self) -> None:
        calls: list[int] = []

        @subscribe("dedupe.direct")
        def dedupe_direct_handler(data):
            calls.append(1)

        dedupe_direct_handler.run({})
        dedupe_direct_handler.run({})

        assert len(calls) == 2

    def test_unreachable_backend_fails_open(
        self, celery_app: Celery, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[int] = []

        @subscribe("dedupe.backend_down")
        def dedupe_backend_down_handler(data):
            calls.append(1)

        def unreachable(*args, **kwargs):
            raise ConnectionError("redis down")

        monkeypatch.setattr(celery_app.backend, "get", unreachable)
        monkeypatch.setattr(celery_app.backend, "set", unreachable)

        task_id = _task_id()
        result = dedupe_backend_down_handler.apply(args=[{}], task_id=task_id)
        dedupe_backend_down_handler.apply(args=[{}], task_id=task_id)

        assert result.successful()
        assert len(calls) == 2

    def test_zero_ttl_disables_dedupe(self, celery_app: Celery) -> None:
        celery_app.conf.salt_dedupe_ttl = 0
        calls: list[int] = []

        @subscribe("dedupe.disabled")
        def dedupe_disabled_handler(data):
            calls.append(1)

        task_id = _task_id()
        dedupe_disabled_handler.apply(args=[{}], task_id=task_id)
        dedupe_disabled_handler.apply(args=[{}], task_id=task_id)

        assert len(calls) == 2

    def test_app_without_key_value_backend_runs_every_time(self) -> None:
        Celery("no_backend_tests", broker="memory://").set_current()
        calls: list[int] = []

        @subscribe("dedupe.no_backend")
        def dedupe_no_backend_handler(data):
            calls.append(1)

        task_id = _task_id()
        dedupe_no_backend_handler.apply(args=[{}], task_id=task_id)
        dedupe_no_backend_handler.apply(args=[{}], task_id=task_id)

        assert len(calls) == 2

    def test_redis_shaped_backend_dedupes(self) -> None:
        Celery(
            "redis_like_tests",
            broker="memory://",
            backend="tests.test_handler_dedupe:RedisLikeBackend",
        ).set_current()
        calls: list[int] = []

        @subscribe("dedupe.redis_like")
        def dedupe_redis_like_handler(data):
            calls.append(1)

        task_id = _task_id()
        dedupe_redis_like_handler.apply(args=[{}], task_id=task_id)
        dedupe_redis_like_handler.apply(args=[{}], task_id=task_id)

        assert len(calls) == 1

    def test_redelivered_dispatcher_message_runs_each_handler_once(
        self, celery_app: Celery
    ) -> None:
        celery_app.conf.task_always_eager = True
        dispatch = create_topic_dispatcher(celery_app, task_name="dedupe.test_dispatch")
        calls: list[int] = []

        @subscribe("dedupe.dispatched")
        def dedupe_dispatched_handler(data):
            calls.append(1)

        body = '{"order_id": "o-1", "_tchu_meta": {"is_rpc": false}}'
        message_id = str(uuid.uuid4())
        for _ in range(2):
            dispatch.apply(
                args=[body],
                kwargs={"routing_key": "dedupe.dispatched"},
                task_id=message_id,
            )

        assert len(calls) == 1
