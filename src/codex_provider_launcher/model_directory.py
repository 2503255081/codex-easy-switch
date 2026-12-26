"""Bounded model-list transfers and per-profile copies verified by the local CLI."""
from __future__ import annotations

import gzip
import hashlib
import hmac
import http.client
import io
import json
import socket
import ssl
import time
import urllib.error
import urllib.request
import zlib

from .config import atomic_write
from .diagnostics import logger
from .network import build_api_opener
from .profiles import Profile, data_dir

MAX_BYTES = 4 * 1024 * 1024
MAX_AGE = 24 * 60 * 60


class VerifiedDirectory:
    """Keep one native model list per profile, bound to its endpoint, key and CLI."""

    def __init__(self, profile: Profile, key: str, version: str):
        name = hashlib.sha256(profile.id.encode()).hexdigest()
        self.path = data_dir() / "model-cache" / (name + ".json")
        scope = json.dumps([profile.id, profile.base_url, version]).encode()
        self._signing_key = hmac.digest(key.encode(), scope, "sha256")

    def _signature(self, timestamp: int, models: list) -> str:
        raw = json.dumps([timestamp, models], ensure_ascii=False, separators=(",", ":")).encode()
        return hmac.new(self._signing_key, raw, "sha256").hexdigest()

    def read(self) -> list[dict] | None:
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                return None
            doc = json.loads(raw)
            timestamp, models, signature = doc["time"], doc["models"], doc["signature"]
            if not isinstance(timestamp, int) or not 0 <= time.time() - timestamp < MAX_AGE:
                return None
            if not isinstance(models, list) or not isinstance(signature, str):
                return None
            if hmac.compare_digest(signature, self._signature(timestamp, models)):
                return models
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            pass
        return None

    def save(self, models: list[dict]) -> None:
        timestamp = int(time.time())
        doc = {"time": timestamp, "models": models, "signature": self._signature(timestamp, models)}
        raw = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode()
        try:
            if len(raw) <= MAX_BYTES:
                atomic_write(self.path, raw)
        except OSError as exc:
            logger().warning("verified model cache write failed type=%s", type(exc).__name__)

    def discard(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError as exc:
            logger().warning("verified model cache removal failed type=%s", type(exc).__name__)


def _read_body(response, deadline: float) -> bytes:
    """Bound both the compressed wire representation and the decoded document."""
    declared = response.headers.get("Content-Length")
    if declared is not None and not 0 <= int(declared) <= MAX_BYTES:
        raise ValueError("model list exceeds size limit")
    buf = bytearray()
    while len(buf) <= MAX_BYTES:
        if time.monotonic() >= deadline:
            raise TimeoutError("model download timed out")
        chunk = response.read1(min(65536, MAX_BYTES + 1 - len(buf)))
        if not chunk:
            break
        buf.extend(chunk)
        if declared is not None and len(buf) == int(declared):
            break
    if len(buf) > MAX_BYTES:
        raise ValueError("model list exceeds size limit")
    if declared is not None and len(buf) != int(declared):
        raise http.client.IncompleteRead(b"")
    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    if encoding == "gzip":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(buf)) as stream:
                raw = stream.read(MAX_BYTES + 1)
        except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
            raise ValueError("invalid gzip model list") from exc
        if len(raw) > MAX_BYTES:
            raise ValueError("decoded model list exceeds size limit")
        return raw
    if encoding != "identity":
        raise ValueError("unsupported model list encoding")
    return bytes(buf)


def read_models(url: str, headers: dict[str, str], cache: VerifiedDirectory | None) -> tuple[dict, bool]:
    """Only retry idempotent discovery on transport failures. Never replay a turn."""
    saved = cache.read() if cache else None
    started = time.monotonic()
    deadline = started + (10 if saved else 90)
    for attempt in range(2):
        req = urllib.request.Request(url, headers={**headers, "Accept-Encoding": "gzip"})
        try:
            with build_api_opener().open(req, timeout=8 if saved else 20) as response:
                raw = _read_body(response, deadline)
            document = json.loads(raw)
            logger().info("model list downloaded bytes=%d elapsed=%.2fs", len(raw), time.monotonic() - started)
            return document, False
        except urllib.error.HTTPError as exc:
            exc.close()
            if cache and saved and exc.code in (401, 403, 404, 410):
                cache.discard()
            raise
        except (OSError, http.client.IncompleteRead) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if not isinstance(reason, (TimeoutError, ConnectionError, socket.gaierror,
                                       ssl.SSLEOFError, http.client.IncompleteRead)):
                raise
            logger().warning("model list transport failure type=%s attempt=%d elapsed=%.2fs",
                             type(reason).__name__, attempt + 1, time.monotonic() - started)
            if saved:
                return {"models": saved}, True
            if attempt or time.monotonic() >= deadline:
                raise
            time.sleep(0.35)
