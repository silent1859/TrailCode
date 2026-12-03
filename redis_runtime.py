"""Optional Redis acceleration. PostgreSQL remains the authority for execution."""

from collections import defaultdict
from hashlib import sha256
import json
import os
from threading import Condition, Event, Thread
from time import monotonic


MAX_CACHE_BYTES = 262144


class RedisBackend:
    def __init__(self, client, scope):
        self.client = client
        self.prefix = "trailcode:v1:" + sha256(json.dumps(scope, sort_keys=True, default=str).encode()).hexdigest()
        self.failures = 0
        self.retry_after = 0

    def key(self, category, identity):
        return self.prefix + ":" + category + ":" + sha256(json.dumps(identity, sort_keys=True, default=str).encode()).hexdigest()

    def call(self, function, default=None):
        if monotonic() < self.retry_after:
            return default
        try:
            return function()
        except Exception:
            # Redis URLs and exception text can contain credentials. Never log them.
            self.failures += 1
            self.retry_after = monotonic() + 1
            return default

    def get_json(self, category, identity):
        raw = self.call(lambda: self.client.get(self.key(category, identity)))
        if raw is None or len(raw) > MAX_CACHE_BYTES:
            return None
        try:
            return json.loads(raw)
        except (ValueError, TypeError, UnicodeError):
            return None

    def set_json(self, category, identity, value, ttl=3600):
        raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(raw.encode()) > MAX_CACHE_BYTES:
            return False
        return bool(self.call(lambda: self.client.set(self.key(category, identity), raw, ex=ttl), False))

    def delete(self, category, identity):
        self.call(lambda: self.client.delete(self.key(category, identity)))


def configured_backend(scope):
    url = os.environ.get("CODEAGENT_REDIS_URL", "").strip()
    if not url:
        return None
    try:
        from redis import Redis
        from redis.backoff import NoBackoff
        from redis.retry import Retry

        client = Redis.from_url(url, socket_connect_timeout=0.25, socket_timeout=0.25,
                                retry_on_timeout=False, retry=Retry(NoBackoff(), 0), max_connections=32)
        return RedisBackend(client, scope)
    except (ImportError, ValueError):
        return None


class WakeupHub:
    """One subscriber per WebService; local Conditions avoid per-SSE Redis sockets."""
    def __init__(self, backend=None):
        self.backend = backend
        self.condition = Condition()
        self.versions = defaultdict(int)
        self.closed = Event()
        self.subscribed = Event()
        self.thread = None
        if backend is not None:
            self.thread = Thread(target=self.listen, daemon=True, name="redis-wakeup")
            self.thread.start()

    def stamp(self, topic):
        with self.condition:
            return self.versions[topic]

    def bump(self, topic):
        with self.condition:
            if topic not in self.versions and len(self.versions) >= 8192:
                self.versions.clear()
            self.versions[topic] += 1
            self.condition.notify_all()

    def notify(self, topic):
        if self.closed.is_set():
            return
        self.bump(topic)
        if self.backend:
            self.backend.call(lambda: self.backend.client.publish(self.backend.prefix + ":notify", topic))

    def interval(self, fallback):
        # Periodic authoritative reconciliation recovers dropped Pub/Sub messages.
        return 2.0 if self.subscribed.is_set() else fallback

    def wait(self, topic, version, timeout, stop=None):
        deadline = monotonic() + timeout
        with self.condition:
            while self.versions[topic] == version and not self.closed.is_set() and not (stop and stop.is_set()):
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                self.condition.wait(min(remaining, 0.1))

    def listen(self):
        while not self.closed.is_set():
            subscriber = None
            try:
                subscriber = self.backend.client.pubsub()
                subscriber.subscribe(self.backend.prefix + ":notify")
                while not self.closed.is_set():
                    message = subscriber.get_message(timeout=0.2)
                    if message and message["type"] == "subscribe":
                        self.subscribed.set()
                    elif message and message["type"] == "message":
                        topic = message["data"]
                        topic = topic.decode() if isinstance(topic, bytes) else topic
                        if isinstance(topic, str) and len(topic) <= 128:
                            self.bump(topic)
            except Exception:
                self.subscribed.clear()
                self.closed.wait(0.5)
            finally:
                self.subscribed.clear()
                if subscriber:
                    try:
                        subscriber.close()
                    except Exception:
                        pass

    def close(self):
        self.closed.set()
        with self.condition:
            self.condition.notify_all()
        if self.thread:
            self.thread.join(1)
        if self.backend:
            try:
                self.backend.client.close()
            except Exception:
                pass
