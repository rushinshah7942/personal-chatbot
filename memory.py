import json
import logging
import os
import time
from datetime import date
from typing import Optional

logger = logging.getLogger(__name__)

MAX_CONTEXT_TOKENS  = int(os.getenv("MAX_CONTEXT_TOKENS",  "4000"))
MIN_MESSAGES_TO_KEEP = int(os.getenv("MIN_MESSAGES_TO_KEEP", "2"))
DAILY_BUDGET_TOKENS = int(os.getenv("DAILY_BUDGET_TOKENS", "100000"))


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


class MemoryManager:
    def __init__(self):
        self.redis_client: Optional[object] = None
        self.json_file       = os.getenv("JSON_HISTORY_FILE", "conversation_history.json")
        self.meta_file       = os.getenv("JSON_META_FILE",    "sessions_meta.json")
        self.backend         = "json"
        self._budget_cache:  dict[str, int]  = {}
        self._init_redis()

    def _init_redis(self):
        try:
            import redis
            url    = os.getenv("REDIS_URL", "redis://localhost:6379")
            client = redis.from_url(url, decode_responses=True, socket_connect_timeout=2)
            client.ping()
            self.redis_client = client
            self.backend = "redis"
            logger.info("Memory backend: Redis at %s", url)
        except Exception as exc:
            logger.warning("Redis unavailable (%s) — falling back to JSON", exc)
            self.redis_client = None
            self.backend = "json"

    # ── Conversation messages ────────────────────────────────────────────────

    def get_messages(self, session_id: str) -> list[dict]:
        if self.redis_client:
            raw = self.redis_client.get(f"chat:{session_id}")
            return json.loads(raw) if raw else []
        return self._json_get(session_id)

    def add_message(
        self,
        session_id:    str,
        role:          str,
        content:       str,
        actual_tokens: int | None = None,
    ) -> list[dict]:
        messages = self.get_messages(session_id)
        messages.append({
            "role":      role,
            "content":   content,
            "timestamp": time.time(),
            "tokens":    actual_tokens if actual_tokens is not None else estimate_tokens(content),
        })
        messages = self._evict(messages)
        self._save_messages(session_id, messages)
        return messages

    def clear_messages(self, session_id: str):
        if self.redis_client:
            self.redis_client.delete(f"chat:{session_id}")
        else:
            self._json_set(session_id, [])

    def stats(self, session_id: str) -> dict:
        messages = self.get_messages(session_id)
        total    = sum(m["tokens"] for m in messages)
        return {
            "message_count": len(messages),
            "total_tokens":  total,
            "token_limit":   MAX_CONTEXT_TOKENS,
            "backend":       self.backend,
        }

    # ── Session metadata ──────────────────────────────────────────────────────

    def ensure_session(self, session_id: str, first_message: str = ""):
        """Create session metadata if it doesn't exist; update default title on first message."""
        meta = self.get_session_meta(session_id)
        if meta:
            # Upgrade the placeholder title if the user has now sent their first message
            if first_message and meta.get("title", "New Chat") == "New Chat":
                self.set_session_title(session_id, _make_title(first_message))
            self.touch_session(session_id)
            return
        title = _make_title(first_message) if first_message else "New Chat"
        self._create_session(session_id, title)

    def _create_session(self, session_id: str, title: str = "New Chat"):
        now  = time.time()
        meta = {"title": title, "created_at": str(now), "last_active": str(now)}
        if self.redis_client:
            self.redis_client.hset(f"session:{session_id}:meta", mapping=meta)
            self.redis_client.zadd("sessions:index", {session_id: now})
        else:
            data = self._meta_load()
            data[session_id] = {"title": title, "created_at": now, "last_active": now}
            self._meta_save(data)

    def new_session(self) -> str:
        """Create a brand-new blank session and return its ID."""
        import uuid
        sid = str(uuid.uuid4())
        self._create_session(sid, "New Chat")
        return sid

    def touch_session(self, session_id: str):
        now = time.time()
        if self.redis_client:
            self.redis_client.hset(f"session:{session_id}:meta", "last_active", str(now))
            self.redis_client.zadd("sessions:index", {session_id: now})
        else:
            data = self._meta_load()
            if session_id in data:
                data[session_id]["last_active"] = now
                self._meta_save(data)

    def set_session_title(self, session_id: str, title: str):
        if self.redis_client:
            self.redis_client.hset(f"session:{session_id}:meta", "title", title)
        else:
            data = self._meta_load()
            if session_id in data:
                data[session_id]["title"] = title
                self._meta_save(data)

    def get_session_meta(self, session_id: str) -> dict | None:
        if self.redis_client:
            raw = self.redis_client.hgetall(f"session:{session_id}:meta")
            return raw if raw else None
        data = self._meta_load()
        return data.get(session_id)

    def get_all_sessions(self) -> list[dict]:
        """Return all sessions sorted by last_active descending (most recent first)."""
        if self.redis_client:
            ids = self.redis_client.zrevrange("sessions:index", 0, 99)
            result = []
            for sid in ids:
                meta = self.redis_client.hgetall(f"session:{sid}:meta")
                if meta:
                    result.append({
                        "id":          sid,
                        "title":       meta.get("title", "Untitled"),
                        "created_at":  float(meta.get("created_at",  0)),
                        "last_active": float(meta.get("last_active", 0)),
                    })
            return result
        else:
            data = self._meta_load()
            rows = [{"id": k, **v} for k, v in data.items()]
            return sorted(rows, key=lambda r: r.get("last_active", 0), reverse=True)

    def delete_session(self, session_id: str):
        self.clear_messages(session_id)
        if self.redis_client:
            self.redis_client.delete(f"session:{session_id}:meta")
            self.redis_client.zrem("sessions:index", session_id)
        else:
            data = self._meta_load()
            data.pop(session_id, None)
            self._meta_save(data)

    # ── Daily budget tracking ─────────────────────────────────────────────────

    def _budget_key(self, key: str) -> str:
        return f"budget:{key}:{date.today().isoformat()}"

    def add_budget_usage(self, key: str, tokens: int):
        if self.redis_client:
            rkey = self._budget_key(key)
            self.redis_client.incrby(rkey, tokens)
            self.redis_client.expire(rkey, 90000)
        else:
            bkey = self._budget_key(key)
            self._budget_cache[bkey] = self._budget_cache.get(bkey, 0) + tokens

    def get_budget_usage(self, key: str) -> int:
        if self.redis_client:
            val = self.redis_client.get(self._budget_key(key))
            return int(val) if val else 0
        return self._budget_cache.get(self._budget_key(key), 0)

    def check_budget(self, key: str) -> tuple[bool, int]:
        used = self.get_budget_usage(key)
        return used < DAILY_BUDGET_TOKENS, used

    # ── Eviction ──────────────────────────────────────────────────────────────

    def _evict(self, messages: list[dict]) -> list[dict]:
        total = sum(m["tokens"] for m in messages)
        while total > MAX_CONTEXT_TOKENS and len(messages) > MIN_MESSAGES_TO_KEEP:
            evicted = messages.pop(0)
            total  -= evicted["tokens"]
            logger.debug("Evicted oldest msg (%d tok). Now: %d tok / %d msgs",
                         evicted["tokens"], total, len(messages))
        return messages

    # ── Storage helpers ───────────────────────────────────────────────────────

    def _save_messages(self, session_id: str, messages: list[dict]):
        if self.redis_client:
            self.redis_client.set(f"chat:{session_id}", json.dumps(messages))
        else:
            self._json_set(session_id, messages)

    def _json_get(self, session_id: str) -> list[dict]:
        if not os.path.exists(self.json_file):
            return []
        with open(self.json_file) as f:
            return json.load(f).get(session_id, [])

    def _json_set(self, session_id: str, messages: list[dict]):
        data: dict = {}
        if os.path.exists(self.json_file):
            with open(self.json_file) as f:
                data = json.load(f)
        data[session_id] = messages
        with open(self.json_file, "w") as f:
            json.dump(data, f, indent=2)

    def _meta_load(self) -> dict:
        if not os.path.exists(self.meta_file):
            return {}
        with open(self.meta_file) as f:
            return json.load(f)

    def _meta_save(self, data: dict):
        with open(self.meta_file, "w") as f:
            json.dump(data, f, indent=2)


def _make_title(text: str, max_len: int = 38) -> str:
    text = text.strip().replace("\n", " ")
    return text[:max_len] + "…" if len(text) > max_len else text
