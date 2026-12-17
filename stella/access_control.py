"""
Access keys and rate limits for Stella's web servers (api/index.py on Vercel
and flask_server.py locally). Works the same way as Verity's.

Only requests that would use the language model (envelopes that contain an
utterance) need a key and count toward the limits. Manifest requests,
invitations, bye and the health check stay open, so floors can still
discover Stella.

  STELLA_ACCESS_KEYS=webfloor:<key>,alice:<key>   one name:key pair per user;
                                                  empty = no key needed
  STELLA_RATE_PER_MINUTE=20    per key (or for everyone, without keys)
  STELLA_RATE_PER_DAY=300      per key (or for everyone, without keys)
  STELLA_GLOBAL_PER_DAY=1000   all keys together
  STELLA_MAX_REQUEST_BYTES=64000

A floor sends the key in the HTTP header "Authorization: Bearer <key>".

Counts are kept in memory: they reset when the server restarts, and each
worker process (or Vercel instance) keeps its own, so the limits are
approximate.
"""

import hmac
import logging
import os
import threading
import time
from collections import deque

from flask import Flask, Response, jsonify, request

logger = logging.getLogger(__name__)


def access_keys() -> dict:
    """name -> key, from STELLA_ACCESS_KEYS (name:key pairs separated by commas)."""
    keys = {}
    for pair in os.environ.get("STELLA_ACCESS_KEYS", "").split(","):
        name, sep, key = pair.partition(":")
        if sep and name.strip() and key.strip():
            keys[name.strip()] = key.strip()
    return keys


def _limit(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


class RateLimiter:
    def __init__(self):
        self._lock = threading.Lock()
        self.reset()

    def reset(self):
        with self._lock:
            self._recent = {}          # name -> deque of request times in the last minute
            self._daily = {}           # name -> requests today (UTC)
            self._global_today = 0
            self._day = self._utc_day()

    @staticmethod
    def _utc_day() -> int:
        return int(time.time() // 86400)

    @staticmethod
    def _seconds_to_midnight() -> int:
        return int(86400 - time.time() % 86400) + 1

    def check(self, name: str):
        """Count one request for `name`. Returns None if allowed, else (message, retry_after_seconds)."""
        per_minute = _limit("STELLA_RATE_PER_MINUTE", 20)
        per_day = _limit("STELLA_RATE_PER_DAY", 300)
        global_per_day = _limit("STELLA_GLOBAL_PER_DAY", 1000)
        now = time.time()
        with self._lock:
            if self._utc_day() != self._day:
                self._daily, self._global_today, self._day = {}, 0, self._utc_day()
            recent = self._recent.setdefault(name, deque())
            while recent and recent[0] <= now - 60:
                recent.popleft()
            if self._global_today >= global_per_day:
                return "Stella has reached its daily limit for everyone", self._seconds_to_midnight()
            if self._daily.get(name, 0) >= per_day:
                return "Daily limit reached for this key", self._seconds_to_midnight()
            if len(recent) >= per_minute:
                return "Too many requests per minute", int(recent[0] + 60 - now) + 1
            recent.append(now)
            self._daily[name] = self._daily.get(name, 0) + 1
            self._global_today += 1
            return None


rate_limiter = RateLimiter()


def uses_language_model() -> bool:
    """True if this request is an envelope that contains an utterance event."""
    if request.method != "POST":
        return False
    payload = request.get_json(silent=True, force=True)
    if not isinstance(payload, dict):
        return False
    envelope = payload.get("openFloor", payload)
    events = envelope.get("events") if isinstance(envelope, dict) else None
    return isinstance(events, list) and any(
        isinstance(e, dict) and e.get("eventType") == "utterance" for e in events)


def key_name_for_request() -> str:
    """The name of the key sent with this request, '' if none matches.
    Returns 'everyone' when no keys are configured."""
    keys = access_keys()
    if not keys:
        return "everyone"
    sent = request.headers.get("Authorization", "")
    sent = sent[7:].strip() if sent.lower().startswith("bearer ") else ""
    found = ""
    for name, key in keys.items():   # compare with every key, so timing reveals nothing
        if hmac.compare_digest(sent.encode(), key.encode()):
            found = name
    return found


def json_error(message: str, status: int, headers: dict = None) -> Response:
    response = jsonify({"error": message})
    response.status_code = status
    for header, value in (headers or {}).items():
        response.headers[header] = value
    return response


def check_access_and_limits():
    if request.method == "OPTIONS" or not uses_language_model():
        return None
    name = key_name_for_request()
    if not name:
        logger.warning("Refused a request without a valid access key")
        return json_error("Access key required", 401, {"WWW-Authenticate": "Bearer"})
    refused = rate_limiter.check(name)
    if refused:
        message, retry_after = refused
        logger.warning("Rate limit for %s: %s", name, message)
        return json_error(message, 429, {"Retry-After": str(retry_after)})
    logger.info("Utterance request from %s", name)
    return None


def install(app: Flask) -> None:
    """Add the size limit, the key check and the rate limits to a Flask app."""
    app.config["MAX_CONTENT_LENGTH"] = _limit("STELLA_MAX_REQUEST_BYTES", 64_000)
    app.before_request(check_access_and_limits)

    @app.errorhandler(413)
    def too_large(e):
        return json_error("Request too large", 413)
