"""Skip a broadcast handler task that already succeeded under the same task id.

With ``task_acks_late`` a message is redelivered when its worker dies before acking,
and a redelivered dispatcher re-sends its handler tasks under the same deterministic
``{message_id}:{handler_id}`` ids. A "done" marker written only after the handler
succeeds lets the redelivery skip finished work while still re-running work that was
cut off. There is deliberately no "running" claim: a stale one would make a
redelivery skip a task that never finished, losing it.

Markers live in the Celery result backend, so this needs a key-value backend
(Redis, memcached, ...). Without one, or if the backend errors, handlers run as
before: a duplicate run is preferable to a dropped one.
"""

from typing import Any

from celery.backends.base import BaseKeyValueStoreBackend

from celery_salt.logging.handlers import get_logger

logger = get_logger(__name__)

DEDUPE_TTL_SETTING = "salt_dedupe_ttl"
DEFAULT_DEDUPE_TTL_SECONDS = 24 * 60 * 60
_KEY_PREFIX = "celery_salt:done:"


def _marker_target(task: Any) -> tuple[BaseKeyValueStoreBackend, str, int] | None:
    task_id = getattr(getattr(task, "request", None), "id", None)
    app = getattr(task, "app", None)
    if not task_id or app is None:
        return None
    ttl = int(app.conf.get(DEDUPE_TTL_SETTING, DEFAULT_DEDUPE_TTL_SECONDS) or 0)
    if ttl <= 0:
        return None
    backend = app.backend
    if not isinstance(backend, BaseKeyValueStoreBackend):
        return None
    return backend, f"{_KEY_PREFIX}{task_id}", ttl


def already_handled(task: Any) -> bool:
    target = _marker_target(task)
    if target is None:
        return False
    backend, key, _ = target
    try:
        return backend.get(key) is not None
    except Exception as e:
        logger.warning("Dedupe check failed for %s, running handler: %s", key, e)
        return False


def mark_handled(task: Any) -> None:
    target = _marker_target(task)
    if target is None:
        return
    backend, key, ttl = target
    try:
        backend.set(key, "1")
        backend.expire(key, ttl)
    except Exception as e:
        logger.warning("Failed to write dedupe marker %s: %s", key, e)
