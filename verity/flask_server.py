#!/usr/bin/env python3
"""
Flask HTTP Server for Verity (OpenFloor)
"""

import os
import sys
import hmac
import time
import logging
import threading
from collections import deque
from flask import Flask, request, Response, jsonify
from flask_cors import CORS


from pathlib import Path
from dotenv import load_dotenv
load_dotenv(dotenv_path=Path(__file__).parent / ".env", override=False)


from template_agent import TemplateAgent, load_manifest_from_config
import envelope_handler

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

app = Flask(__name__)
CORS(app, resources={r"/*": {"origins": "*"}})

# Refuse request bodies over this size (Flask answers 413), so one huge
# utterance can't run up the language model bill.
app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("VERITY_MAX_REQUEST_BYTES", 64_000))


###############################################################################
# Access keys and rate limits
#
# Only requests that would use the language model (envelopes that contain an
# utterance) need a key and count toward the limits. Manifest requests,
# invitations, bye and the health check stay open, so other floors can still
# discover Verity.
#
#   VERITY_ACCESS_KEYS=webfloor:<key>,alice:<key>   one name:key pair per user;
#                                                   empty = no key needed
#   VERITY_RATE_PER_MINUTE=20    per key (or for everyone, without keys)
#   VERITY_RATE_PER_DAY=300      per key (or for everyone, without keys)
#   VERITY_GLOBAL_PER_DAY=1000   all keys together
#
# Counts are kept in memory: they reset when the web app reloads, and each
# worker process keeps its own, so the limits are approximate.
###############################################################################

def _access_keys() -> dict:
    """name -> key, from VERITY_ACCESS_KEYS (name:key pairs separated by commas)."""
    keys = {}
    for pair in os.environ.get("VERITY_ACCESS_KEYS", "").split(","):
        name, sep, key = pair.partition(":")
        if sep and name.strip() and key.strip():
            keys[name.strip()] = key.strip()
    return keys


def _limit(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


class _RateLimiter:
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
        per_minute = _limit("VERITY_RATE_PER_MINUTE", 20)
        per_day = _limit("VERITY_RATE_PER_DAY", 300)
        global_per_day = _limit("VERITY_GLOBAL_PER_DAY", 1000)
        now = time.time()
        with self._lock:
            if self._utc_day() != self._day:
                self._daily, self._global_today, self._day = {}, 0, self._utc_day()
            recent = self._recent.setdefault(name, deque())
            while recent and recent[0] <= now - 60:
                recent.popleft()
            if self._global_today >= global_per_day:
                return "Verity has reached its daily limit for everyone", self._seconds_to_midnight()
            if self._daily.get(name, 0) >= per_day:
                return "Daily limit reached for this key", self._seconds_to_midnight()
            if len(recent) >= per_minute:
                return "Too many requests per minute", int(recent[0] + 60 - now) + 1
            recent.append(now)
            self._daily[name] = self._daily.get(name, 0) + 1
            self._global_today += 1
            return None


rate_limiter = _RateLimiter()


def _uses_language_model() -> bool:
    """True if this request is an envelope that contains an utterance event."""
    if request.method != "POST" or request.path.rstrip("/") == "/manifest":
        return False
    payload = request.get_json(silent=True, force=True)   # whatever the Content-Type says
    if not isinstance(payload, dict):
        return False
    envelope = payload.get("openFloor", payload)
    events = envelope.get("events") if isinstance(envelope, dict) else None
    return isinstance(events, list) and any(
        isinstance(e, dict) and e.get("eventType") == "utterance" for e in events)


def _key_name_for_request():
    """The name of the key sent with this request, '' if none matches.
    Returns 'everyone' when no keys are configured."""
    keys = _access_keys()
    if not keys:
        return "everyone"
    sent = request.headers.get("Authorization", "")
    sent = sent[7:].strip() if sent.lower().startswith("bearer ") else ""
    found = ""
    for name, key in keys.items():   # compare with every key, so timing reveals nothing
        if hmac.compare_digest(sent.encode(), key.encode()):
            found = name
    return found


def _json_error(message: str, status: int, headers: dict = None) -> Response:
    response = jsonify({"error": message})
    response.status_code = status
    for header, value in (headers or {}).items():
        response.headers[header] = value
    return response


@app.before_request
def check_access_and_limits():
    if request.method == "OPTIONS" or not _uses_language_model():
        return None
    name = _key_name_for_request()
    if not name:
        logger.warning("Refused a request without a valid access key")
        return _json_error("Access key required", 401, {"WWW-Authenticate": "Bearer"})
    refused = rate_limiter.check(name)
    if refused:
        message, retry_after = refused
        logger.warning("Rate limit for %s: %s", name, message)
        return _json_error(message, 429, {"Retry-After": str(retry_after)})
    logger.info("Utterance request from %s", name)
    return None


@app.errorhandler(413)
def too_large(e):
    return _json_error("Request too large", 413)


def _runtime_base_url() -> str:
    configured = (os.environ.get('SERVICE_URL') or os.environ.get('PUBLIC_SERVICE_URL') or '').strip()
    if configured:
        return configured.rstrip('/')

    host = os.environ.get('HOST', '0.0.0.0').strip() or '0.0.0.0'
    port = int(os.environ.get('PORT', 8768))
    public_host = 'localhost' if host in {'0.0.0.0', '127.0.0.1'} else host
    return f'http://{public_host}:{port}'


def _apply_runtime_identity(base_url: str) -> None:
    normalized = (base_url or '').rstrip('/')
    if not normalized:
        return

    manifest.identification.serviceUrl = normalized
    current_speaker_uri = getattr(manifest.identification, 'speakerUri', '') or ''
    if current_speaker_uri.startswith('http://') or current_speaker_uri.startswith('https://'):
        manifest.identification.speakerUri = normalized

try:
    logger.info("Loading agent configuration...")
    manifest = load_manifest_from_config()
    _apply_runtime_identity(_runtime_base_url())
    agent = TemplateAgent(manifest)
    logger.info("Agent initialized: %s", manifest.identification.conversationalName)
    logger.info("Service URL: %s", manifest.identification.serviceUrl)
except Exception as e:
    logger.error("Failed to initialize agent: %s", e)
    sys.exit(1)


def _handle_openfloor_request() -> Response:
    try:
        json_payload = request.get_data(as_text=True)
        if not json_payload:
            logger.warning("Received empty request body")
            return Response(
                '{"error": "Empty request body"}',
                status=400,
                mimetype='application/json'
            )

        # Preserve endpoint path (e.g. /verity) so addressed events match this service URL.
        request_base_url = request.base_url.rstrip('/')
        _apply_runtime_identity(request_base_url)

        logger.info("Received envelope: %s...", json_payload[:100])

        try:
            in_envelope = envelope_handler.parse_incoming_envelope(json_payload)
            conv_id = envelope_handler.extract_conversation_id(in_envelope)
            sender = envelope_handler.extract_sender_name(in_envelope)
            logger.info("Processing conversation %s from %s", conv_id, sender)

            out_envelope = agent.process_envelope(in_envelope)
            response_json = envelope_handler.serialize_envelope(out_envelope)

            logger.info("Returning response for conversation %s", conv_id)

            return Response(
                response_json,
                status=200,
                mimetype='application/json'
            )

        except ValueError as e:
            logger.error("Invalid envelope format: %s", e)
            return _json_error("Invalid envelope format", 400)

    except Exception as e:
        logger.exception("Error processing envelope: %s", e)
        return _json_error("Internal server error", 500)


def _manifest_dict() -> dict:
    return {
        'identification': {
            'conversationalName': manifest.identification.conversationalName,
            'speakerUri': manifest.identification.speakerUri,
            'serviceUrl': manifest.identification.serviceUrl,
            'organization': manifest.identification.organization,
            'role': manifest.identification.role,
            'synopsis': manifest.identification.synopsis,
            'department': manifest.identification.department
        },
        'capabilities': {
            'keyphrases': manifest.capabilities[0].keyphrases,
            'languages': manifest.capabilities[0].languages,
            'descriptions': manifest.capabilities[0].descriptions,
            'supportedLayers': manifest.capabilities[0].supportedLayers
        }
    }


def _handle_manifest_request() -> Response:
    json_payload = request.get_data(as_text=True).strip()
    if not json_payload:
        return jsonify(_manifest_dict())

    try:
        payload = request.get_json(silent=True) or {}
        if isinstance(payload, dict) and 'openFloor' in payload:
            events = payload.get('openFloor', {}).get('events')
        else:
            events = payload.get('events') if isinstance(payload, dict) else None
        if not events:
            return jsonify(_manifest_dict())

        request_base_url = request.host_url.rstrip('/')
        _apply_runtime_identity(request_base_url)

        in_envelope = envelope_handler.parse_incoming_envelope(json_payload)
        conv_id = envelope_handler.extract_conversation_id(in_envelope)
        sender = envelope_handler.extract_sender_name(in_envelope)
        logger.info("Processing manifest request conversation %s from %s", conv_id, sender)

        out_envelope = agent.process_envelope(in_envelope)
        response_json = envelope_handler.serialize_envelope(out_envelope)

        logger.info("Returning manifest response for conversation %s", conv_id)


        return Response(response_json, status=200, mimetype='application/json')

    except ValueError as e:
        logger.error("Invalid manifest request format: %s", e)
        return _json_error("Invalid manifest request format", 400)

    except Exception as e:
        logger.exception("Error handling manifest request: %s", e)
        return _json_error("Internal server error", 500)


@app.route('/verity/', methods=['POST'], strict_slashes=False)
def handle_verity_envelope():
    return _handle_openfloor_request()


@app.route('/', methods=['POST'])
def handle_envelope():
    return _handle_openfloor_request()


@app.route('/health', methods=['GET'])
def health_check():
    return jsonify({
        'status': 'healthy',
        'agent': manifest.identification.conversationalName,
        'serviceUrl': manifest.identification.serviceUrl,
        'version': '1.0.0',
        'openfloor_schema': '1.1'
    })


@app.route('/manifest', methods=['POST'])
def get_manifest():
    try:
        manifest_dict = {
            'identification': {
                'conversationalName': manifest.identification.conversationalName,
                'speakerUri': manifest.identification.speakerUri,
                'serviceUrl': manifest.identification.serviceUrl,
                'organization': manifest.identification.organization,
                'role': manifest.identification.role,
                'synopsis': manifest.identification.synopsis,
                'department': manifest.identification.department
            },
            'capabilities': {
                'keyphrases': manifest.capabilities[0].keyphrases,
                'languages': manifest.capabilities[0].languages,
                'descriptions': manifest.capabilities[0].descriptions,
                'supportedLayers': manifest.capabilities[0].supportedLayers
            }
        }
        return jsonify(manifest_dict)
    except Exception as e:
        logger.exception("Error returning manifest: %s", e)
        return Response(
            '{"error": "Failed to retrieve manifest"}',
            status=500,
            mimetype='application/json'
        )

@app.errorhandler(404)
def not_found(e):
    return {"error": "Not found"}, 404

if __name__ == '__main__':
    host = os.environ.get('HOST', '0.0.0.0')
    port = int(os.environ.get('PORT', 8768))
    debug = os.environ.get('DEBUG', 'false').lower() == 'true'

    logger.info("=" * 60)
    logger.info("Verity OpenFloor Agent Server")
    logger.info("=" * 60)
    logger.info("Agent: %s", manifest.identification.conversationalName)
    logger.info("Service URL: %s", manifest.identification.serviceUrl)
    logger.info("Speaker URI: %s", manifest.identification.speakerUri)
    logger.info("Server starting on http://%s:%s", host, port)
    logger.info("=" * 60)
    logger.info("Endpoints:")
    logger.info("  POST /verity/ - OpenFloor envelope processing")
    logger.info("  POST /        - OpenFloor envelope processing")
    logger.info("  GET  /health  - Health check")
    logger.info("  POST /manifest - Agent manifest")
    logger.info("=" * 60)

    app.run(
        host=host,
        port=port,
        debug=debug
    )
