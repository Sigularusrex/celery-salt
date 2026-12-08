# CelerySalt

A schema-driven event API on top of Celery: publish/subscribe (broadcast) and RPC with
Pydantic validation and a schema registry.

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)

## Features

- **Pydantic schemas**: type-checked event payloads with validation.
- **Broadcast**: fire-and-forget pub/sub (one event to many subscribers).
- **RPC**: request/response with response and error schema validation.
- **Schema registry**: schema registration and lookup by topic/version.
- **Versioning**: topic stays stable; versions are metadata.
- **Django integration**: optional helpers for wiring queues and module discovery.
- **Protocol compatibility**: interoperates with `tchu-tchu` (`tchu_events` exchange and `_tchu_meta`).

## Quick Start

### Installation

```bash
pip install celery-salt
```

### Broadcast Example

```python
from celery_salt import event, subscribe

# Define event schema
@event("user.signup.completed")
class UserSignupCompleted:
    user_id: int
    email: str
    company_id: int
    signup_source: str = "web"

# Publish event
UserSignupCompleted.publish(
    user_id=123,
    email="alice@example.com",
    company_id=1,
    signup_source="web"
)

# Subscribe to event
@subscribe("user.signup.completed")
def send_welcome_email(data: UserSignupCompleted):
    print(f"Sending welcome email to {data.email}")
```

### RPC Example

```python
from celery_salt import event, subscribe, RPCError

# Define RPC request/response schemas
@event("rpc.calculator.add", mode="rpc")
class CalculatorAddRequest:
    a: float
    b: float

@event.response("rpc.calculator.add")
class CalculatorAddResponse:
    result: float
    operation: str = "add"

@event.error("rpc.calculator.add")
class CalculatorAddError:
    error_code: str
    error_message: str

# Handler
@subscribe("rpc.calculator.add")
def handle_add(data: CalculatorAddRequest) -> CalculatorAddResponse:
    return CalculatorAddResponse(result=data.a + data.b, operation="add")

# Client call (returns SaltResponse: .event, .data, .payload, attribute access)
response = CalculatorAddRequest.call(a=10, b=5, timeout=10)
print(f"Result: {response.result}")  # 15.0
# For DRF/JsonResponse: use response.payload (JSON-serializable dict/list)
```

## Architecture

```
Publisher → RabbitMQ Exchange (tchu_events) → Subscribers
```

- **Exchange**: `tchu_events` (topic exchange, protocol compatible)
- **Routing**: Topic-based with wildcard support (`user.*`, `#`)
- **Serialization**: JSON with Pydantic validation; `datetime`, `UUID`, `Decimal`, etc. are normalized to JSON-safe types automatically
- **Result Backend**: Redis (required for RPC)

## Documentation

- **Examples**: [./examples/](./examples/)
- **Docs**: [./docs/](./docs/)
- **Unified API (SaltEvent / SaltResponse)**: [./docs/EVENT_CLASS_UNIFIED_API.md](./docs/EVENT_CLASS_UNIFIED_API.md)
- **Typing subscriber payloads**: [./docs/TYPING_SUBSCRIBER_EVENTS.md](./docs/TYPING_SUBSCRIBER_EVENTS.md)
- **Celery config (Django)**: [./docs/CELERY_CONFIG_TEMPLATE.md](./docs/CELERY_CONFIG_TEMPLATE.md)

## Requirements

- Python 3.10+
- Celery 5.3+
- RabbitMQ (message broker)
- Redis (optional, required for RPC)

**Django is optional.** The core library is Celery + Pydantic; events and validation do not require Django. Install with `pip install celery-salt[django]` only if you use the optional Django helpers below.

### Django (optional)

If you use Django:

1. **Wire the Celery app**  
   Add `'celery_salt.django'` to `INSTALLED_APPS` and set `CELERY_APP = "myproject.celery:app"` in settings. Then `.publish()` and `.call()` work from views with no extra code.

2. **Configure the worker**  
   In your `celery.py`, call `setup_salt_queue(app, queue_name="my_queue")`. If your app uses `Celery(..., include=[...])`, that same list is used for subscriber modules; otherwise pass `subscriber_modules=[...]`.

3. **Optional: auto-publish on model save/delete**  
   Use the `@auto_publish` decorator on a Django model to publish events on create/update/delete.

## Examples

See the [examples](./examples/) directory for complete working examples:

- [Basic Broadcast](./examples/basic_broadcast/) - Pub/sub messaging
- [Basic RPC](./examples/basic_rpc/) - Request/response pattern

Run examples with Docker Compose:

```bash
cd examples
docker-compose up -d  # Starts RabbitMQ and Redis
```

## Key Concepts

### Event Schemas

Schemas are defined using Pydantic models and registered at import time:

```python
@event("user.created")
class UserCreated:
    user_id: int
    email: str
    created_at: datetime
```

### Publishing Events

```python
# Broadcast (fire-and-forget)
UserCreated.publish(user_id=123, email="user@example.com", created_at=datetime.now())

# RPC (synchronous)
response = CalculatorAddRequest.call(a=10, b=5, timeout=10)
```

### Subscribing to Events

Handlers can use Celery task options (priority, retries, time limits, etc.) via `**celery_options`:

```python
@subscribe("user.created", priority=5, autoretry_for=(Exception,), max_retries=3)
def handle_user_created(data: UserCreated):
    # Process event
    pass
```

For **SaltEvent** class-based handlers, subscribe with the event class to receive a full event instance and use `event.respond()` for RPC:

```python
@subscribe(MyRpcEvent)
def handle_my_rpc(evt: MyRpcEvent):
    # evt is MyRpcEvent; return validated response via event.respond()
    return evt.respond(serializer.data)  # or evt.respond(key=value, ...)
```

### Redelivery and `acks_late`

With `task_acks_late=True` (recommended, so a worker killed mid-task, e.g. on scale-in or deploy, has its task redelivered instead of lost), a message can arrive more than once. Broadcast handlers are deduplicated by task id: after a handler **succeeds**, celery-salt writes `celery_salt:done:<task id>` to the Celery result backend, and a redelivery with that id is skipped. Handler task ids are `{message_id}:{handler_id}`, so this also covers a redelivered dispatcher re-sending its handler tasks.

- A failed or retried run writes no marker, so redelivery and retries still run.
- RPC handlers are never deduplicated (the caller needs a result).
- Needs a key-value result backend (Redis, memcached). Without one, or if it errors, handlers run as before.
- A handler can still run twice if its worker dies after the side effects but before the marker is written, so keep side effects idempotent where it matters.
- Markers expire after `salt_dedupe_ttl` seconds (default 86400; Django: `CELERY_SALT_DEDUPE_TTL`). `0` disables deduplication.

### RPC Response Validation

```python
@event.response("rpc.calculator.add")
class CalculatorAddResponse:
    result: float

@event.error("rpc.calculator.add")
class CalculatorAddError:
    error_code: str
    error_message: str
```

## Protocol Compatibility

CelerySalt maintains protocol compatibility with `tchu-tchu`:
- Same exchange name: `tchu_events`
- Same message format: `_tchu_meta` field
- Same routing key conventions

This allows gradual migration: apps using `celery-salt` can communicate with apps still using `tchu-tchu`.

## Development

```bash
git clone https://github.com/sigularusrex/celery-salt.git
cd celery-salt

# tests
python -m pytest
```

## License

MIT License - see [LICENSE](./LICENSE) file for details.

## Contributing

Please open an issue or pull request on GitHub.

## Links

- **GitHub**: `https://github.com/sigularusrex/celery-salt`
- **Issues**: `https://github.com/sigularusrex/celery-salt/issues`
