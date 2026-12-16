# Verity - Fact Checking Agent

Verity is an OpenFloor-compliant agent focused on detecting and mitigating hallucinations. It evaluates statements for correctness and can act as a sentinel in conversations.

## Overview

- Purpose: detect incorrect claims and help correct them
- Role: fact checking in multi-agent conversations
- Transport: Flask HTTP server

## Key Files

- `flask_server.py` - HTTP server entry point
- `template_agent.py` - OpenFloor event handling
- `envelope_handler.py` - Envelope parsing/serialization
- `utterance_handler.py` - Verity's fact-checking logic
- `agent_config.json` - Manifest and capabilities

## Quick Start

```bash
python flask_server.py
```

Default server URL is printed on startup.

## PythonAnywhere Update

```bash
cd ~/implementation-examples
git pull
pip install -r verity/requirements.txt
```

Then reload the web app on the Web tab. Verity reads its settings only when it starts.

Verity's log messages are in the web app's error log (Web tab, under "Log files").

## Endpoints

- `POST /` and `POST /verity/` - OpenFloor envelope endpoint
- `POST /manifest` - Agent manifest
- `GET /health` - Health check

## Access Keys and Rate Limits

Checking a statement uses a language model, which costs money. To control who can do that, Verity can require an access key.

### What needs a key

Only envelopes that contain an `utterance` event need a key. These stay open, so other floors can still find and invite Verity:

- `getManifests`, `invite`, `bye` and other events without an utterance
- `POST /manifest`
- `GET /health`

### Turning keys on

Set `VERITY_ACCESS_KEYS` to one `name:key` pair for each program that calls Verity, separated by commas:

```
VERITY_ACCESS_KEYS=webfloor:<key1>,alice:<key2>
```

- The name is only a label; it appears in the log, the key never does.
- A key can be any long random string. To make one:

  ```bash
  python -c "import secrets; print(secrets.token_urlsafe(32))"
  ```

- When `VERITY_ACCESS_KEYS` is not set, Verity needs no key, but the rate limits below still apply.

Put the setting in `verity/.env`, which git ignores. On PythonAnywhere, you can instead set it in the WSGI file, before the line that imports the app:

```python
os.environ["VERITY_ACCESS_KEYS"] = "webfloor:<key1>"
```

Then restart Verity (on PythonAnywhere, reload the web app).

**Before turning keys on, make sure every program that calls Verity sends its key.** Otherwise those programs will get `401` for every utterance.

### Sending the key

A floor (or any other caller) sends its key in an HTTP header of the POST request that carries the envelope:

```
Authorization: Bearer <key>
```

**The key is not part of the Open Floor message.** Don't put it in the envelope's JSON (`sender`, `events` and so on): the envelope stays exactly as the protocol defines it, and the key travels beside it in the request's headers. This also keeps the key out of conversation logs and out of envelopes that a floor forwards to other agents.

Send the key with every request to Verity, not just the first one. Requests without an utterance don't need it, but sending it anyway does no harm.

Example with `curl`, sending an utterance to Verity on PythonAnywhere (`VERITY_KEY` holds the key):

```bash
curl -X POST https://secondassistant.pythonanywhere.com/verity/ \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $VERITY_KEY" \
  -d '{"openFloor": {
        "schema": {"version": "1.0.0"},
        "conversation": {"id": "conv-123"},
        "sender": {"speakerUri": "tag:example.com,2025:my-floor"},
        "events": [{
          "eventType": "utterance",
          "parameters": {"dialogEvent": {
            "speakerUri": "tag:example.com,2025:user",
            "features": {"text": {"mimeType": "text/plain",
                                  "tokens": [{"value": "The Moon orbits the Earth."}]}}}}
        }]}}'
```

The same request in Python, with only the standard library:

```python
import json, os
from urllib.request import Request, urlopen

envelope = {"openFloor": {
    "schema": {"version": "1.0.0"},
    "conversation": {"id": "conv-123"},
    "sender": {"speakerUri": "tag:example.com,2025:my-floor"},
    "events": [{
        "eventType": "utterance",
        "parameters": {"dialogEvent": {
            "speakerUri": "tag:example.com,2025:user",
            "features": {"text": {"mimeType": "text/plain",
                                  "tokens": [{"value": "The Moon orbits the Earth."}]}}}},
    }],
}}

request = Request(
    "https://secondassistant.pythonanywhere.com/verity/",
    data=json.dumps(envelope).encode("utf-8"),
    method="POST",
    headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer " + os.environ["VERITY_KEY"],  # the key goes here
    },
)
with urlopen(request) as response:
    print(json.loads(response.read()))
```

Keep the key out of source code and out of the repository: read it from an environment variable or a git-ignored file, as above.

A request without a valid key gets `401 Access key required`. The web-floor gateway sends the key for you; see `AGENT_ACCESS_KEYS` in the web-floor README.

### Adding and removing users

A key belongs to a program, not a person. Everyone who uses web-floor shares web-floor's key, so new web-floor users need nothing.

- **To give a new program access:** make a key, add its `name:key` pair to `VERITY_ACCESS_KEYS`, restart Verity, and send the key to its owner privately.
- **To take access away:** delete that pair and restart Verity. Other keys keep working.

### Rate limits

Each key has its own limits. Without keys, the limits apply to all callers together.

| Setting | Default | Limit |
|---|---|---|
| `VERITY_RATE_PER_MINUTE` | 20 | utterances per minute, per key |
| `VERITY_RATE_PER_DAY` | 300 | utterances per day, per key |
| `VERITY_GLOBAL_PER_DAY` | 1000 | utterances per day, all keys together |

A request over a limit gets `429` with a `Retry-After` header. Daily counts start over at midnight UTC.

The counts are kept in memory, so they also start over when Verity restarts. If many people share one key (such as web-floor's), raise that key's limits. `VERITY_GLOBAL_PER_DAY` is the cap that protects your language model bill.

### Other limits

- Requests larger than 64 KB get `413`. To change this, set `VERITY_MAX_REQUEST_BYTES`.
- Utterances longer than 2000 characters are cut before they go to the model. To change this, set `VERITY_MAX_UTTERANCE_CHARS`.

### Finding problems

The log shows why a caller was turned away, without the key or what was said:

- `Refused a request without a valid access key`
- `Rate limit for <name>: <reason>`
- `Utterance request from <name>` for each accepted utterance

## Notes

- Verity is designed to spot and correct hallucinations, not to be a general assistant.
- Verity can run as a regular agent or as a sentinel.
- To run as a sentinel, include an utterance in the invite like "join the floor as a sentinel".
- Sentinels respond only when a message triggers one of their conditions; for example, Verity speaks up only if it detects a non-factual message.
- To change identity or capabilities, edit `agent_config.json`.

## License

Same as the parent project. See `../LICENSE`.
