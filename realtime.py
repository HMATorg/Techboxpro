"""
Realtime Event Bus (SSE Multiplexer) with optional Redis Pub/Sub backend.

When REDIS_URL is configured (recommended on Railway for multi-worker / multi-replica
deployments), events are published to Redis Pub/Sub so every Gunicorn worker fans out
to its connected SSE clients. When REDIS_URL is unset, an in-process thread-safe
pub/sub broker is used seamlessly.
"""

import json
import os
import queue
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Generator, Optional, Set

try:
    import redis as redis_lib
except ImportError:
    redis_lib = None


class RealtimeBroker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: Dict[str, Set[queue.Queue]] = {}
        self._redis_url = (os.environ.get("REDIS_URL") or "").strip()
        self._redis_pub = None
        self._redis_thread_started = False

        if self._redis_url and redis_lib is not None:
            try:
                self._redis_pub = redis_lib.Redis.from_url(
                    self._redis_url, decode_responses=True, socket_connect_timeout=2
                )
                self._redis_pub.ping()
                self._start_redis_listener()
            except Exception:
                self._redis_pub = None

    @property
    def backend_name(self) -> str:
        return "redis" if self._redis_pub is not None else "memory"

    def _start_redis_listener(self) -> None:
        if self._redis_thread_started or self._redis_pub is None:
            return
        self._redis_thread_started = True

        def _listen() -> None:
            try:
                sub_client = redis_lib.Redis.from_url(self._redis_url, decode_responses=True)
                pubsub = sub_client.pubsub(ignore_subscribe_messages=True)
                pubsub.psubscribe("b2m:*")
                for msg in pubsub.listen():
                    if msg.get("type") != "pmessage":
                        continue
                    raw_channel = msg.get("channel", "")
                    channel = raw_channel[4:] if raw_channel.startswith("b2m:") else raw_channel
                    data = msg.get("data")
                    if isinstance(data, str):
                        self._deliver_local(channel, data)
            except Exception:
                pass

        t = threading.Thread(target=_listen, daemon=True, name="b2m-redis-sub")
        t.start()

    def _deliver_local(self, channel: str, serialized_event: str) -> None:
        with self._lock:
            targets = list(self._subscribers.get(channel, ()))
        for q in targets:
            try:
                q.put_nowait(serialized_event)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(serialized_event)
                except Exception:
                    pass

    def publish(self, channel: str, event_type: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        envelope = {
            "event_id": f"evt_{uuid.uuid4().hex[:12]}",
            "event_type": event_type,
            "channel": channel,
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "payload": payload,
        }
        serialized = json.dumps(envelope, default=str)

        if self._redis_pub is not None:
            try:
                self._redis_pub.publish(f"b2m:{channel}", serialized)
                return envelope
            except Exception:
                pass

        self._deliver_local(channel, serialized)
        return envelope

    def subscribe(self, channel: str, heartbeat_seconds: int = 20) -> Generator[str, None, None]:
        q: queue.Queue = queue.Queue(maxsize=100)
        with self._lock:
            self._subscribers.setdefault(channel, set()).add(q)
        try:
            yield f"event: connected\ndata: {json.dumps({'channel': channel, 'backend': self.backend_name})}\n\n"
            while True:
                try:
                    msg = q.get(timeout=heartbeat_seconds)
                    parsed = json.loads(msg)
                    evt_name = parsed.get("event_type", "message")
                    yield f"id: {parsed.get('event_id', '')}\nevent: {evt_name}\ndata: {msg}\n\n"
                except queue.Empty:
                    yield f": heartbeat {datetime.now(timezone.utc).isoformat()}\n\n"
        finally:
            with self._lock:
                subs = self._subscribers.get(channel)
                if subs:
                    subs.discard(q)
                    if not subs:
                        self._subscribers.pop(channel, None)


broker = RealtimeBroker()
