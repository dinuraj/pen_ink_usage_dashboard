"""Shared security utilities: per-IP sliding-window rate limiting, bounded TTL cache, and safe upload readers."""

from __future__ import annotations

from collections import deque
import threading
import time
from typing import Any

from fastapi import HTTPException, Request, UploadFile, status


def get_client_ip(request: Request) -> str:
    """Extract client IP safely behind reverse proxies (Render / Cloudflare)."""
    cf_ip = request.headers.get("cf-connecting-ip")
    if cf_ip:
        return cf_ip.strip()
    xff = request.headers.get("x-forwarded-for")
    if xff:
        # Leftmost IP is original client behind trusted edge proxy
        return xff.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


class SlidingWindowRateLimiter:
    """Thread-safe in-memory per-key sliding-window rate limiter."""

    def __init__(self, max_keys: int = 4096) -> None:
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._max_keys = max_keys

    def _prune(self, bucket: deque[float], cutoff: float) -> None:
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def is_limited(self, key: str, max_events: int, window_seconds: int) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            bucket = self._events.get(key)
            if not bucket:
                return False, 0
            self._prune(bucket, cutoff)
            if len(bucket) >= max_events:
                retry_after = max(1, int(window_seconds - (now - bucket[0])))
                return True, retry_after
            return False, 0

    def record(self, key: str, window_seconds: int) -> None:
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            if len(self._events) >= self._max_keys and key not in self._events:
                # Evict oldest key when bounded map fills up
                oldest_key = next(iter(self._events))
                self._events.pop(oldest_key, None)
            bucket = self._events.setdefault(key, deque())
            self._prune(bucket, cutoff)
            bucket.append(now)

    def check_and_record(
        self,
        key: str,
        max_events: int,
        window_seconds: int,
        detail: str = "Too many requests. Please try again shortly.",
    ) -> None:
        limited, retry_after = self.is_limited(key, max_events, window_seconds)
        if limited:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=detail,
                headers={"Retry-After": str(retry_after)},
            )
        self.record(key, window_seconds)


class TTLCache:
    """Simple thread-safe bounded TTL cache for expensive read/AI responses."""

    def __init__(self, max_entries: int = 256) -> None:
        self._store: dict[Any, tuple[float, Any]] = {}
        self._lock = threading.Lock()
        self._max_entries = max_entries

    def get(self, key: Any) -> Any | None:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if not entry:
                return None
            expires_at, value = entry
            if now >= expires_at:
                self._store.pop(key, None)
                return None
            return value

    def set(self, key: Any, value: Any, ttl_seconds: int) -> None:
        now = time.monotonic()
        with self._lock:
            if len(self._store) >= self._max_entries and key not in self._store:
                oldest_key = next(iter(self._store))
                self._store.pop(oldest_key, None)
            self._store[key] = (now + ttl_seconds, value)


def _matches_kind(header: bytes, kind: str) -> bool:
    if kind == "pdf":
        return header.startswith(b"%PDF-")
    if kind == "image":
        if header.startswith(b"\x89PNG\r\n\x1a\n"):
            return True
        if header.startswith(b"\xff\xd8\xff"):
            return True
        if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
            return True
        if header.startswith((b"GIF87a", b"GIF89a", b"BM")):
            return True
    return False


async def read_bounded_upload(
    file: UploadFile,
    max_bytes: int,
    allowed_kinds: tuple[str, ...] = ("image",),
) -> bytes:
    """Read an UploadFile in bounded chunks and verify magic-byte file signature."""
    chunks: list[bytes] = []
    total = 0
    chunk_size = 64 * 1024

    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            limit_mb = max_bytes // (1024 * 1024)
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"Uploaded file exceeds maximum allowed size ({limit_mb} MB).",
            )
        chunks.append(chunk)

    data = b"".join(chunks)
    if not data:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Uploaded file is empty.")

    header = data[:16]
    if not any(_matches_kind(header, k) for k in allowed_kinds):
        allowed_label = " or ".join(k.upper() for k in allowed_kinds)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported or invalid file format (expected {allowed_label}).",
        )
    return data
