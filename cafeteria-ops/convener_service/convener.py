#!/usr/bin/env python3
"""
Cafeteria Ops Convener — OFP Floor Convener

Routes corporate-cafeteria menu-planning and supply-chain queries across 9
specialist agents using keyword-based intent classification, with an LLM
classifier as the primary path (regex is the fallback -- see
classify_utterance()).

One unified convener covers two conceptual teams (web-floor's floor manager
supports exactly one convener per conversation): Menu Planning and Supply
Chain survive as organizational groupings -- team-scoped invites ("invite
the supply chain team") and aliases -- not as separate convener processes.
"""

import difflib
import functools
import json
import logging
import os
import re
import sys
import threading
import time

from flask import Flask, Response, request, jsonify

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import llm_utils
from agents.base_strategy_agent import load_manifest_from_config
from openfloor.envelope import Envelope, Conversation, Sender, Schema, To, Parameters
from openfloor.events import (
    UtteranceEvent,
    PublishManifestsEvent,
    GrantFloorEvent,
    RevokeFloorEvent,
    InviteEvent,
)
from openfloor.dialog_event import DialogEvent, TextFeature, Token

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(name)s %(levelname)s %(message)s")

# convener makes no outbound HTTP calls of its own -- web-floor's floor
# manager (floor_router.py) owns all conversant/floor state and is the sole
# thing that ever calls a specialist's URL. convener is a pure decision
# function the floor manager calls (see handle_envelope_json's "roundHistory"
# branch and _decide_delegated_utterance below).


def _field(obj, key: str, default=None):
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    if hasattr(obj, "get"):
        try:
            return obj.get(key, default)
        except Exception:
            pass
    return getattr(obj, key, default)


AGENTS = {
    # Menu Planning team
    "menu_designer": {"name": "Menu Designer", "port": 8301, "url": "http://127.0.0.1:8301/", "aliases": ["menu designer", "menu design"]},
    "nutrition": {"name": "Nutrition Specialist", "port": 8302, "url": "http://127.0.0.1:8302/", "aliases": ["nutrition", "nutrition specialist", "nutritionist"]},
    "recipe_portion": {"name": "Recipe & Portion Specialist", "port": 8303, "url": "http://127.0.0.1:8303/", "aliases": ["recipe", "recipe and portion", "recipe & portion", "portion specialist"]},
    "menu_optimization": {"name": "Menu Optimization Specialist", "port": 8304, "url": "http://127.0.0.1:8304/", "aliases": ["menu optimization", "menu optimizer"]},
    # Supply Chain team
    "inventory": {"name": "Inventory Specialist", "port": 8305, "url": "http://127.0.0.1:8305/", "aliases": ["inventory", "inventory specialist"]},
    "procurement": {"name": "Procurement Specialist", "port": 8306, "url": "http://127.0.0.1:8306/", "aliases": ["procurement", "procurement specialist", "purchasing"]},
    "shopping_list": {"name": "Shopping List Specialist", "port": 8310, "url": "http://127.0.0.1:8310/", "aliases": ["shopping list", "shopping list specialist", "grocery list"]},
}

# recipe_portion comes right after menu_designer on purpose: round-robin
# asks agents in this order, and Recipe & Portion Specialist reads Menu
# Designer's proposed menu (broadcast to it and saved via
# on_observed_utterance -- see recipe_portion_agent.py) to work out
# recipes/amounts for the whole week rather than one dish at a time. That
# only works if menu_designer's turn has already happened by the time
# recipe_portion is asked.
MENU_PLANNING_AGENTS = ["menu_designer", "recipe_portion", "nutrition", "menu_optimization"]
SUPPLY_CHAIN_AGENTS = ["inventory", "procurement", "shopping_list"]
FULL_ANALYSIS_SEQUENCE = MENU_PLANNING_AGENTS + SUPPLY_CHAIN_AGENTS

INTENT_PATTERNS = {
    "menu_designer": r"\b(menu design|dish|dishes|lunch|theme|variety|rotation|offering|weekly menu)\b",
    "nutrition": r"\b(nutrition|calories|protein|fat|carbs|sodium|healthy|macros|nutrient|nutritional)\b",
    "recipe_portion": r"\b(recipe|recipes|portion|portions|serving|serving size|ingredients|preparation|batch)\b",
    "menu_optimization": r"\b(optimi[sz]e|optimization|cost|waste|efficiency|ingredient reuse|menu mix|budget)\b",
    "inventory": r"\b(inventory|stock|stockout|par level|overstock|reorder|shelf life|spoilage)\b",
    "procurement": r"\b(procurement|sourcing|purchase|purchasing|commodity|pricing|contract)\b",
    "shopping_list": r"\b(shopping list|grocery list|how much (of|to buy)|ingredients? needed|purchase list)\b",
}

SPECIALIST_SWEEP_PATTERNS = [
    r"\b(check|ask|consult|run)\b.{0,40}\b(specialists|experts|agents)\b",
    r"\b(specialists|experts|agents)\b.{0,40}\b(check|review|evaluate|assess)\b",
    r"\b(evaluate|assess|review|analy[sz]e)\b.{0,40}\b(menu|meal plan|weekly menu|cafeteria plan|lunch plan)\b",
    r"\b(one by one|in turn|round robin|sequentially)\b",
]

INVITE_SPECIALISTS_PATTERNS = [
    r"\b(invite|bring in|add)\b.{0,40}\b(all )?(specialists|experts|agents|team)\b",
    r"\b(invite)\b.{0,60}\b(menu designer|nutrition|recipe|portion|menu optimization|inventory|procurement|shopping|grocery)\b",
]

# When an invite-specialists request also names one of the two teams, invite
# only that team rather than everyone -- this is what makes "invite the
# supply chain team" behave like talking to a sub-team, without any
# multi-convener plumbing (web-floor's floor manager supports exactly one
# convener per conversation).
TEAM_SCOPE_PATTERNS = {
    "supply": (r"\bsupply\s*chain\b|\bsupply\s+team\b", SUPPLY_CHAIN_AGENTS),
    "menu": (r"\bmenu\s*(planning)?\s*(team|specialists|experts|group)\b", MENU_PLANNING_AGENTS),
}

MAX_RESPONSE_WORDS = 50


def detect_addressed_agent(text: str) -> str | None:
    """Detect if the user is DIRECTLY addressing a specific agent.

    Only matches when the agent name/alias appears at the start of the utterance
    (optionally followed by punctuation) OR after clear address phrases like
    "ask the ...", "tell the ...", "hey ...".  Single common words (nutrition,
    inventory, storage …) are intentionally NOT matched mid-sentence to avoid
    false positives from menu descriptions that naturally contain those words.

    Examples that match:
      "Nutrition Specialist, how many calories?" -> "nutrition"
      "Ask the procurement specialist about pricing" -> "procurement"
      "Shopping List Specialist, what do I need to buy?" -> "shopping_list"

    Examples that do NOT match (word appears in context, not as address):
      "what's the ingredient cost for this dish" -> None
      "evaluate this menu for nutrition and cost" -> None
    """
    text_stripped = text.strip()
    text_lower = text_stripped.lower()

    # Pattern 1: alias at the very start, optionally followed by punctuation/space
    for agent_key, agent_info in AGENTS.items():
        for alias in agent_info.get("aliases", []):
            pattern = rf"^{re.escape(alias.lower())}[\s,:.!?]"
            if re.match(pattern, text_lower):
                logger.info(f"Detected addressed agent (start): {agent_key} (alias: {alias})")
                return agent_key

    # Pattern 2: explicit address phrases followed by alias
    address_prefixes = r"(?:ask|tell|hey|@|attention|attn)\s+(?:the\s+)?"
    for agent_key, agent_info in AGENTS.items():
        for alias in agent_info.get("aliases", []):
            pattern = rf"\b{address_prefixes}{re.escape(alias.lower())}\b"
            if re.search(pattern, text_lower):
                logger.info(f"Detected addressed agent (explicit): {agent_key} (alias: {alias})")
                return agent_key

    return None


def _limit_words(text: str, max_words: int = MAX_RESPONSE_WORDS) -> str:
    if not text:
        return ""
    words = re.findall(r"\S+", text.strip())
    if len(words) <= max_words:
        return " ".join(words)
    # Always finish the current sentence rather than cutting mid-sentence.
    result = words[:max_words]
    _sentence_end = re.compile(r'[.!?]["\')]*$')
    if not _sentence_end.search(result[-1]):
        for word in words[max_words:]:
            result.append(word)
            if _sentence_end.search(word):
                break
    return " ".join(result)


def _load_convener_manifest():
    config_path = os.path.join(os.path.dirname(__file__), "agent_config.json")
    manifest = load_manifest_from_config(config_path)
    override_service_url = os.getenv("SERVICE_URL", "").strip()
    override_speaker_uri = os.getenv("SPEAKER_URI", "").strip()
    if override_service_url:
        manifest.identification.serviceUrl = override_service_url
    if override_speaker_uri:
        manifest.identification.speakerUri = override_speaker_uri
    return manifest


CONVENER_MANIFEST = _load_convener_manifest()


def is_specialist_sweep_request(text: str) -> bool:
    """Return True when user explicitly asks the convener to run all specialists in sequence."""
    text_lower = text.lower()
    return any(re.search(pattern, text_lower) for pattern in SPECIALIST_SWEEP_PATTERNS)


def is_invite_specialists_request(text: str) -> bool:
    """Return True when user asks the convener to invite specialists."""
    text_lower = text.lower()
    return any(re.search(pattern, text_lower) for pattern in INVITE_SPECIALISTS_PATTERNS)


def detect_invite_team_scope(text: str) -> list[str] | None:
    """When an invite-specialists request also names a specific team, return
    that team's agent keys so only that team gets invited (e.g. "invite the
    supply chain team"). Returns None for an unscoped "invite everyone" (or
    invite-a-specific-agent) request -- the caller should invite everyone
    not yet invited in that case."""
    text_lower = text.lower()
    for _name, (pattern, keys) in TEAM_SCOPE_PATTERNS.items():
        if re.search(pattern, text_lower):
            return list(keys)
    return None


def detect_invite_specialist_scope(text: str) -> list[str] | None:
    """When an invite-specialists request names exactly one specialist (not
    a team, not "everyone"/"your specialists"), return that specialist's
    own single-key scope so only they get invited (e.g. "invite the menu
    designer" invites just menu_designer, not all 9). Returns None when
    zero or more than one specialist is named -- the caller falls through
    to "invite everyone not yet invited" in that case, same as before this
    existed."""
    text_lower = text.lower()
    matched_keys = set()
    for agent_key, agent_info in AGENTS.items():
        for alias in agent_info.get("aliases", []):
            if re.search(rf"\b{re.escape(alias.lower())}\b", text_lower):
                matched_keys.add(agent_key)
                break
    if len(matched_keys) == 1:
        return list(matched_keys)
    return None


def detect_invite_scope(text: str) -> list[str] | None:
    """Combined invite-scope detection: a named team takes priority (it's
    the more distinctive phrase -- "supply chain team" can't also match a
    single specialist alias), then a single named specialist, else None
    (invite everyone not yet invited)."""
    return detect_invite_team_scope(text) or detect_invite_specialist_scope(text)


def classify_intent(text: str) -> list[str]:
    if is_specialist_sweep_request(text):
        logger.info("Detected specialist sweep intent; routing through full analysis sequence")
        return FULL_ANALYSIS_SEQUENCE

    text_lower = text.lower()
    matched = []
    for agent_key, pattern in INTENT_PATTERNS.items():
        if re.search(pattern, text_lower):
            matched.append(agent_key)

    full_triggers = r"\b(analyze|analysis|evaluate|review|assess|tell me about|help me|menu|cafeteria|lunch|meal)\b"
    if not matched or re.search(full_triggers, text_lower):
        return FULL_ANALYSIS_SEQUENCE

    return matched


# =============================================================================
# LLM-BASED INTENT CLASSIFICATION
#
# Single call replacing is_invite_specialists_request() + detect_addressed_agent()
# + classify_intent()'s "which agents" decision. Regex keyword matching is
# brittle against phrasing it wasn't written for. The functions above are
# kept as-is and used as the fallback when the LLM call fails or returns
# something unusable, so routing never blocks on LLM/API availability.
# =============================================================================

_AGENT_TOPIC_SUMMARY = {
    "menu_designer": "lunch menu concepts: dish selection, weekly variety, theme",
    "nutrition": "nutrition assessment: calories, macros, sodium, using real USDA data",
    "recipe_portion": "recipe ideas and cafeteria-scale portion/serving guidance",
    "menu_optimization": "menu mix optimization: cost, ingredient reuse, waste reduction",
    "inventory": "stock levels, par levels, stockout/overstock risk",
    "procurement": "sourcing and purchasing, grounded in real USDA commodity price data",
    "shopping_list": "consolidating a week's menu into total ingredient quantities and estimated costs, using real per-dish ingredient data",
}


def _build_classifier_system_prompt() -> str:
    roster = "\n".join(
        f'- {key}: {AGENTS[key]["name"]} — {_AGENT_TOPIC_SUMMARY.get(key, "")}'
        for key in FULL_ANALYSIS_SEQUENCE
        if key in AGENTS
    )
    valid_keys = ", ".join(k for k in FULL_ANALYSIS_SEQUENCE if k in AGENTS)
    menu_keys = ", ".join(MENU_PLANNING_AGENTS)
    supply_keys = ", ".join(SUPPLY_CHAIN_AGENTS)
    return f"""You are the routing layer for a corporate cafeteria operations floor with
these specialist agents, organized into two teams -- Menu Planning ({menu_keys})
and Supply Chain ({supply_keys}):
{roster}

Classify the user's message into exactly one action:
- "invite_only": the message is ONLY an instruction to invite/add specialists to the conversation, with no question to analyze (e.g. "invite your specialists", "bring in the supply chain team", "invite the menu designer"). Do not use this if the message also contains a question. If the message names exactly ONE specialist (not a team, not "everyone"/"your specialists"), set agent_keys to just that one specialist's key -- do not invite everyone when only one was asked for. If it specifically names one of the two teams rather than everyone or a single specialist, set agent_keys to that team's keys ({menu_keys} for menu planning, {supply_keys} for supply chain). Otherwise (no specialist or team named) leave agent_keys empty (invite everyone not yet invited).
- "ask_specific_agent": the message is clearly and directly addressed to ONE named specialist (e.g. "Nutrition Specialist, how many calories?", "ask procurement about pricing"). Do not use this for a general question that merely mentions a specialist's topic in passing.
- "ask_agents": anything else — a menu/supply-chain question or request for one or more specialists to weigh in. If the message doesn't clearly call for only specific specialists, include every specialist key (a full analysis sweep) rather than guessing narrowly.

Respond with ONLY a single JSON object and no other text, in this exact shape (field names and action values are literal identifiers -- always in English, regardless of what language the user's message is in):
{{"action": "invite_only", "addressed_agent_key": null, "agent_keys": []}}
or
{{"action": "ask_specific_agent", "addressed_agent_key": "<one of: {valid_keys}>", "agent_keys": []}}
or
{{"action": "ask_agents", "addressed_agent_key": null, "agent_keys": ["<one or more of: {valid_keys}>"]}}
"""


_CLASSIFIER_SYSTEM_PROMPT = _build_classifier_system_prompt()


def _classify_utterance_fallback(user_text: str) -> dict:
    """Regex-based classification (the pre-LLM implementation), used when the
    LLM classifier is unavailable or returns something unusable."""
    if is_invite_specialists_request(user_text):
        scope = detect_invite_scope(user_text)
        return {"action": "invite_only", "addressed_agent_key": None, "agent_keys": scope or []}

    addressed_agent_key = detect_addressed_agent(user_text)
    if addressed_agent_key:
        return {"action": "ask_specific_agent", "addressed_agent_key": addressed_agent_key, "agent_keys": []}

    return {"action": "ask_agents", "addressed_agent_key": None, "agent_keys": classify_intent(user_text)}


def _fast_action_hint(user_text: str) -> dict | None:
    """Cheap regex-only check for the two actions ("invite_only" and
    "ask_specific_agent") that must be able to override a round in progress
    regardless of what's already invited. Runs on every utterance, so it has
    to stay microseconds-fast; unlike _classify_utterance_fallback() it does
    NOT fall through to classify_intent()'s full-sweep guess, since that's
    exactly the ambiguous "which agents" decision the LLM classifier exists
    to make better than regex.

    Returns None when neither regex signal fires -- the caller should then
    either reuse an existing round-robin roster or call the LLM.
    """
    if is_invite_specialists_request(user_text):
        scope = detect_invite_scope(user_text)
        return {"action": "invite_only", "addressed_agent_key": None, "agent_keys": scope or []}

    addressed_agent_key = detect_addressed_agent(user_text)
    if addressed_agent_key:
        return {"action": "ask_specific_agent", "addressed_agent_key": addressed_agent_key, "agent_keys": []}

    return None


# Classification only needs a ~50-token JSON reply, unlike specialist
# analysis calls which can legitimately run long. Keep its timeout short so
# a slow/degraded LLM backend fails over to the regex fallback in seconds,
# not the 60-90s chat_sync default -- that default is sized for the other
# kind of call.
_CLASSIFIER_TIMEOUT_SECONDS = 8

# Thresholds for _looks_like_more_than_an_invite(): a genuine invite-only
# instruction (per the classifier prompt's own rule -- "ONLY an instruction
# to invite... with no question or idea to analyze") is short and single-
# clause, e.g. "invite your specialists" or "bring the team in". Real
# examples that trip these thresholds were multiple sentences and 30+ words.
_INVITE_ONLY_MAX_WORDS = 15
_INVITE_ONLY_MAX_SENTENCES = 1


def _looks_like_more_than_an_invite(text: str) -> bool:
    word_count = len(text.split())
    sentence_count = len(re.findall(r"[.!?]+", text)) or 1
    return word_count > _INVITE_ONLY_MAX_WORDS or sentence_count > _INVITE_ONLY_MAX_SENTENCES


@functools.lru_cache(maxsize=128)
def _classify_via_llm(user_text: str) -> dict:
    """The actual LLM call plus JSON parsing/validation, memoized by exact
    utterance text. Guards against a client retry (or double-submit) paying
    for a second LLM round-trip -- and, since the model isn't perfectly
    deterministic even at temperature=0, against a retry landing on a
    different classification than the first attempt already committed floor
    events for. Raises on any failure; a raised exception is never cached,
    so failures are retried on the next call rather than sticking."""
    raw = llm_utils.chat_sync(
        _CLASSIFIER_SYSTEM_PROMPT,
        user_text,
        temperature=0,
        timeout=_CLASSIFIER_TIMEOUT_SECONDS,
        ollama_model=llm_utils.CLASSIFIER_OLLAMA_MODEL,
        openai_model=llm_utils.CLASSIFIER_LLM_MODEL,
    )
    match = re.search(r"\{[\s\S]*\}", raw)
    if not match:
        raise ValueError(f"no JSON object in classifier response: {raw!r}")
    parsed = json.loads(match.group())

    action = parsed.get("action")
    if action not in ("invite_only", "ask_specific_agent", "ask_agents"):
        raise ValueError(f"invalid action: {action!r}")

    addressed_agent_key = parsed.get("addressed_agent_key")
    if addressed_agent_key not in AGENTS:
        addressed_agent_key = None

    agent_keys = [k for k in (parsed.get("agent_keys") or []) if k in AGENTS]

    if action == "invite_only" and _looks_like_more_than_an_invite(user_text):
        # Sanity check against a hallucinated invite: a small/fast classifier
        # model can misread a message that merely OPENS with a greeting like
        # "Welcome, everyone..." as an instruction to invite everyone, even
        # though the rest is a real, substantive question -- confirmed via
        # live testing. Note this can't be "the regex agrees" (unlike the
        # other sanity checks below): _classify_via_llm only ever runs after
        # _fast_action_hint's identical regex check already returned nothing,
        # so requiring regex agreement here would make the LLM's invite_only
        # path permanently unreachable, breaking genuine invite phrasing the
        # regex doesn't cover (e.g. "let's get the full roster in here").
        # Length/sentence-count is a proxy for the classifier prompt's own
        # invite_only rule ("ONLY an instruction to invite... no question") --
        # a long, multi-sentence message can't plausibly be "only" an invite.
        # Raising routes through the same regex-based fallback used for any
        # other classifier failure, which classifies this correctly.
        raise ValueError(f"classifier returned invite_only for a message too long/complex to plausibly be invite-only: {user_text[:80]!r}")

    if action == "ask_specific_agent" and not addressed_agent_key:
        # Claimed a specific agent but didn't name a valid one -- degrade
        # to asking everyone rather than silently doing nothing.
        action = "ask_agents"
    if action == "ask_agents" and not agent_keys:
        agent_keys = list(FULL_ANALYSIS_SEQUENCE)

    result = {"action": action, "addressed_agent_key": addressed_agent_key, "agent_keys": agent_keys}
    logger.info(f"LLM classification for '{user_text[:60]}' -> {result}")
    return result


def classify_utterance(user_text: str, round_robin_roster: list[str] | None = None) -> dict:
    """LLM-based routing classification for a user utterance.

    Returns a dict:
      {"action": "invite_only" | "ask_specific_agent" | "ask_agents",
       "addressed_agent_key": str | None,
       "agent_keys": list[str]}

    Falls back to _classify_utterance_fallback() (the regex-based
    classifiers) on any failure: LLM/API error, unparseable response, or a
    hallucinated agent key that doesn't exist. Routing must never block on
    LLM availability.

    round_robin_roster: when the caller already knows which agents are
    mid-round (a continuing round-robin turn), pass that roster here. A
    cheap regex pre-check still runs first (an explicit meta-instruction or
    direct address must be able to interrupt a round), but if neither fires,
    the roster is reused directly and the LLM call -- whose "which agents"
    answer would be discarded in favor of the roster anyway -- is skipped
    entirely. This is what keeps continuing round-robin turns fast; a fresh
    conversation (no roster) always goes through the real (memoized) LLM
    call in _classify_via_llm().
    """
    fast = _fast_action_hint(user_text)
    if fast is not None:
        return fast

    if round_robin_roster:
        return {"action": "ask_agents", "addressed_agent_key": None, "agent_keys": round_robin_roster}

    try:
        # Copy (including the agent_keys list) so callers can't mutate the
        # object shared across calls via the lru_cache.
        cached = _classify_via_llm(user_text)
        return {**cached, "agent_keys": list(cached["agent_keys"])}
    except Exception as exc:
        logger.warning(f"LLM classification failed, falling back to regex classifiers: {exc}")
        return _classify_utterance_fallback(user_text)


def build_convener_text_event(text: str) -> UtteranceEvent:
    """Build a single utterance event spoken by the convener itself, e.g. for
    status acknowledgements ("All specialists are already invited.") that
    aren't tied to any specialist's turn."""
    dialog_event = DialogEvent(speakerUri=CONVENER_MANIFEST.identification.speakerUri)
    text_feature = TextFeature()
    text_feature.tokens = [Token(value=text)]
    dialog_event.features = {"text": text_feature}
    return UtteranceEvent(dialogEvent=dialog_event)


app = Flask(__name__)


def _normalize_id(value: str | None) -> str:
    if not value:
        return ""
    normalized = str(value).strip().lower()
    if normalized.startswith("agent:"):
        normalized = normalized[6:]
    return normalized.rstrip("/")


def _conversant_records(conversation) -> list[dict]:
    """[{"speakerUri", "serviceUrl", "floorGranted"}, ...] from the
    conversation.conversants the floor manager supplies -- the stateless
    replacement for an HTTP round-trip to resolve who's actually in the
    conversation. floorGranted is read from the separate
    conversation.floorGranted list of currently-granted speakerUris the
    floor manager also sends (see floor_router.py's delegate_to_convener),
    matching OFP 1.1.1 section 1.6's own definition of floorGranted as "an
    array of speakerURIs" (not serviceUrls -- the two happen to be
    identical for every agent in this project, which is what let a
    serviceUrl-keyed version of this go unnoticed for a while), needed so
    a direct address to ONE agent can revoke floor from every OTHER
    currently-granted agent instead of just hoping they never see the
    question (see _decide_for_human_utterance's "ask_specific_agent"
    branch)."""
    conversants = _field(conversation, "conversants", []) or []
    granted_uris = {_normalize_id(u) for u in (_field(conversation, "floorGranted", []) or [])}
    records = []
    for c in conversants:
        ident = _field(c, "identification", {}) or {}
        speaker_uri = _field(ident, "speakerUri", "") or ""
        records.append({
            "speakerUri": speaker_uri,
            "serviceUrl": _field(ident, "serviceUrl", "") or "",
            "floorGranted": _normalize_id(speaker_uri) in granted_uris,
        })
    return records


def _agent_key_for_service_url(service_url: str) -> str | None:
    normalized = _normalize_id(service_url)
    if not normalized:
        return None
    for key, info in AGENTS.items():
        if _normalize_id(info["url"]) == normalized:
            return key
    return None


def _agent_key_for_speaker_uri(speaker_uri: str, conversant_records: list[dict]) -> str | None:
    normalized_speaker = _normalize_id(speaker_uri)
    if not normalized_speaker:
        return None
    for record in conversant_records:
        if _normalize_id(record["speakerUri"]) == normalized_speaker:
            return _agent_key_for_service_url(record["serviceUrl"])
    return None


def _invited_agent_keys_from_conversants(conversant_records: list[dict]) -> list[str]:
    keys = []
    for record in conversant_records:
        key = _agent_key_for_service_url(record["serviceUrl"])
        if key and key not in keys:
            keys.append(key)
    # Canonical order, matching the old _round_robin_invited_keys() behavior.
    return [k for k in FULL_ANALYSIS_SEQUENCE if k in keys]


def _find_speaker_uri_for_key(agent_key: str, conversant_records: list[dict]) -> str:
    normalized = _normalize_id(AGENTS.get(agent_key, {}).get("url", ""))
    for record in conversant_records:
        if _normalize_id(record["serviceUrl"]) == normalized:
            return record["speakerUri"]
    return ""


def _lookup_target_for_agent(agent_key: str, conversant_records: list[dict]) -> To:
    info = AGENTS.get(agent_key, {})
    configured_url = info.get("url", "")
    normalized = _normalize_id(configured_url)
    for record in conversant_records:
        if _normalize_id(record["serviceUrl"]) == normalized:
            return To(speakerUri=record["speakerUri"] or None, serviceUrl=record["serviceUrl"] or configured_url)
    return To(serviceUrl=configured_url)


def _question_text(text: str, max_words: int) -> str:
    if not max_words or max_words == MAX_RESPONSE_WORDS:
        return text
    # A request that spans multiple days/items/parts (e.g. "a five-day
    # menu with itemized costs") needs its word budget spread across every
    # part. A soft "please cover everything" admonition alone was not
    # enough -- live testing showed the model still spent nearly the whole
    # budget fully detailing only the first day and stopped, using barely
    # a quarter of the words it was given. A concrete structural rule (one
    # compact entry per part, explicitly forbidding full-paragraph depth on
    # only the first) is what actually changes the output shape.
    return (
        text
        + f"\n\n[Write approximately {max_words} words total. If this request covers "
        "multiple days, items, or parts, you MUST address EVERY one of them: give one "
        "compact entry per part (a short phrase or one sentence each), not a full "
        "paragraph on just the first. A short answer that covers every part is better "
        "than a longer one that only covers the first. Never stop after the first "
        "part while parts remain unaddressed.]"
    )


def _turn_events(agent_key: str, conversant_records: list[dict]) -> list:
    """Give one specialist its turn: grant it the floor, and nothing else.

    It already heard the question -- the user's public utterance reaches
    every conversant before the convener decides anything -- so the grant is
    its cue to answer it (OFP's grantFloor: "you may speak now"; see
    base_strategy_agent.py's _handle_grant_floor). The convener used to
    repeat the question with every grant, putting another copy in front of
    every agent at each turn and crowding real replies out of their
    conversation history. A private question is relayed instead (see
    _decide_delegated_utterance), since only its recipient heard it."""
    grant = _grant_only_event(agent_key, conversant_records)
    return [grant] if grant is not None else []


def _user_dialog_event(speaker_uri: str, text: str, max_words: int) -> DialogEvent:
    """The user's question as a dialog event in the USER's voice, for
    relaying it (the delegated copy arrives as plain JSON, which openfloor
    won't put back in an UtteranceEvent). Keeps the word budget, like a
    question the convener asks itself."""
    dialog_event = DialogEvent(speakerUri=speaker_uri)
    text_feature = TextFeature()
    text_feature.tokens = [Token(value=_question_text(text, max_words))]
    dialog_event.features = {"text": text_feature}
    return dialog_event


def _private_specialist_key(event, conversant_records: list[dict]) -> str | None:
    """The specialist a private utterance is addressed to, or None when the
    utterance isn't private or isn't addressed to a specialist."""
    to = _field(event, "to", None)
    if to is None or not _field(to, "private", False):
        return None
    for uri in (_field(to, "serviceUrl", "") or "", _field(to, "speakerUri", "") or ""):
        key = _agent_key_for_service_url(uri) or _agent_key_for_speaker_uri(uri, conversant_records)
        if key:
            return key
    return None


def _revoke_events_for_other_granted_agents(exclude_key: str, conversant_records: list[dict]) -> list:
    """RevokeFloorEvent for every OTHER invited agent currently holding
    the floor, besides exclude_key. Used when a human directly addresses
    ONE agent by name (see _decide_for_human_utterance's
    "ask_specific_agent" branch) so a stale grant left over from an
    earlier full-sweep/round-robin turn can't let an unaddressed agent
    reply too once the (now broadcast, not private) question reaches it
    -- confirmed live for a 2-agent conversation, where floor_router.py
    deliberately leaves both agents granted so a pair can freely converse
    with EACH OTHER, which meant the second agent was still authorized to
    answer even though only the first was addressed by name."""
    exclude_url = _normalize_id(AGENTS.get(exclude_key, {}).get("url", ""))
    events = []
    for record in conversant_records:
        if not record.get("floorGranted"):
            continue
        if _normalize_id(record["serviceUrl"]) == exclude_url:
            continue
        events.append(RevokeFloorEvent(to=To(speakerUri=record["speakerUri"] or None, serviceUrl=record["serviceUrl"])))
    return events


def _revoke_other_granted_specialists(exclude_key: str, conversant_records: list[dict]) -> list:
    """RevokeFloorEvent for every specialist other than exclude_key that
    still holds the floor -- e.g. one that timed out mid-reply and was never
    revoked. A round-robin turn is asked publicly, so a stale grant would let
    that specialist answer out of turn. Guest agents are left alone: they may
    still be answering the human's own request."""
    return [
        event for event in _revoke_events_for_other_granted_agents(exclude_key, conversant_records)
        if _agent_key_for_service_url(event.to.serviceUrl or "") is not None
    ]


def _grant_only_event(agent_key: str, conversant_records: list[dict]):
    if agent_key not in AGENTS:
        return None
    return GrantFloorEvent(to=_lookup_target_for_agent(agent_key, conversant_records))


def _invite_events_for_not_yet_invited(conversant_records: list[dict], scope: list[str] | None = None) -> list:
    """scope: restrict invites to this subset of agent keys (e.g. one team);
    None/empty means the full roster -- everyone not yet invited."""
    target_keys = scope if scope else FULL_ANALYSIS_SEQUENCE
    already = set()
    for record in conversant_records:
        key = _agent_key_for_service_url(record["serviceUrl"])
        if key:
            already.add(key)
    events = []
    for key in target_keys:
        if key in already:
            continue
        events.append(InviteEvent(to=To(serviceUrl=AGENTS[key]["url"])))
    if not events:
        return [build_convener_text_event("Requested specialists are already invited.")]
    return events


def _decide_for_human_utterance(text: str, routing_mode: str, max_words: int, conversant_records: list[dict]) -> list:
    invited_keys = _invited_agent_keys_from_conversants(conversant_records)
    classification = classify_utterance(text, round_robin_roster=invited_keys if routing_mode == "round_robin" else [])

    if classification["action"] == "invite_only":
        logger.info("Detected invite-specialists intent")
        return _invite_events_for_not_yet_invited(conversant_records, scope=classification.get("agent_keys") or None)

    if classification["action"] == "ask_specific_agent":
        agent_key = classification["addressed_agent_key"]
        if not agent_key:
            return []
        logger.info(f"Directly addressed agent for '{text[:60]}' -> {agent_key}")
        # Broadcast (not private) so every invited agent still observes the
        # question and folds it into its own conversation history, but
        # revoke floor from every OTHER currently-granted agent first so
        # only the one actually addressed by name is authorized to reply
        # -- floor-gating (base_strategy_agent.py's _floor_granted check),
        # not addressing, is what ultimately decides who replies, so a
        # stale grant left over from an earlier turn must be closed here
        # rather than relied on to already be closed.
        revoke_events = _revoke_events_for_other_granted_agents(agent_key, conversant_records)
        return [*revoke_events, *_turn_events(agent_key, conversant_records)]

    agent_keys = classification["agent_keys"]
    if not agent_keys:
        return []

    if routing_mode == "round_robin":
        logger.info(f"Round-robin turn order for '{text[:60]}' -> agents: {agent_keys}; starting with {agent_keys[0]}")
        return [*_revoke_other_granted_specialists(agent_keys[0], conversant_records),
                *_turn_events(agent_keys[0], conversant_records)]

    logger.info(f"Full-sweep classification for '{text[:60]}' -> agents: {agent_keys}")
    # Every agent already heard the user's question; each grant is its cue
    # to answer (see _turn_events).
    events = []
    for key in agent_keys:
        grant = _grant_only_event(key, conversant_records)
        if grant is not None:
            events.append(grant)
    return events


# --- Feedback pauses in round-robin --------------------------------------
#
# After each specialist's answer in a round-robin round -- the last one
# included -- the convener stops and asks the user for feedback on it.
# Feedback goes back to that specialist, which revises its answer (and
# the revision gets the same pause); "continue" moves on to the next
# specialist, carrying the feedback so far; "stop" ends the round. The
# user's reply is a new utterance, which makes the floor manager start a
# new round and forget this one -- so the convener keeps the paused round
# itself, per conversation. This is the one piece of state the convener
# holds; everything else still comes from the floor manager on each call.
#
# conv_id -> {"question", "max_words", "remaining": [agent keys still to
# speak, in order], "feedback": [user comments so far], "last_key" /
# "last_answer": the answer the pause is about, "current": key of the
# specialist now holding the floor (None while waiting for the user),
# "awaiting_user": bool, "held_for": {normalized ids of agents whose floor
# requests must be dealt with before the pause's question is asked},
# "updated": time}
#
# The Menu Designer's answer gets a direct question instead ("Would you like
# to make any changes to this menu?"), which the page never answers by
# itself: everything after it builds on the menu. The question comes last --
# an agent that asked for the floor because of the answer (a sentinel) speaks
# first, and an alert it raises is decided first.
_paused_rounds: dict[str, dict] = {}
_paused_rounds_lock = threading.Lock()

# A round left waiting longer than this is over: the user's next message is
# a fresh question, not feedback on it.
PAUSED_ROUND_TTL_S = 30 * 60

# Replies at a pause that mean "carry on" or "stop" without needing the LLM.
# A reply is cut into clauses (at punctuation and "and"/"then"/"so"/"but"),
# and every clause has to be one of the phrases below -- so "ok, looks
# great, thanks!" carries on, but "looks good but less salt" doesn't match
# here and goes to the LLM, which reads it as feedback.
_APPROVAL_CLAUSE_RE = re.compile(
    r"(ok(ay)?|k|kk|alright|all right|right|yes|yeah|yep|yup|yes please|sure|fine|good|great|perfect|nice|cool|"
    r"excellent|awesome|lovely|wonderful|brilliant|fantastic|super|neat|got it|understood|agreed|i agree|"
    r"(that|this|it|everything|all)?\s*('s|s| is| looks| sounds| seems)?\s*(very |really |pretty |so |quite |all )?"
    r"(good|great|fine|ok(ay)?|perfect|excellent|nice|helpful|reasonable|right|correct|solid)"
    r"( to me| by me| enough)?|"
    r"(looks|sounds|seems) (very |really |pretty |so |quite )?(good|great|fine|ok(ay)?|perfect|excellent|nice|"
    r"reasonable|right|solid)( to me)?|"
    r"(i'?m|i am|we'?re|we are) (happy|good|fine|satisfied|ok(ay)?)( with (that|it|this|the answer))?|"
    r"happy with (that|it|this)|(i )?(like|love) (it|that|this)|(good|nice|great) (job|work|answer)|well done|"
    r"no|nope|nah|none|nothing|no (feedback|changes?|comments?|notes|edits|problems|issues|complaints)"
    r"( from me| here)?|nothing (to add|else|further|from me|here)|no thanks|all set)",
    re.IGNORECASE,
)
_CONTINUE_CLAUSE_RE = re.compile(
    r"(let'?s |please |you can |we can )?(continue|go on|go ahead|proceed|keep going|carry on|move on|"
    r"(go|move|on) to the next( one| specialist| agent| person)?|next( one| specialist| agent| person)?|"
    r"(hear from )?the next( one| specialist| agent| person)?|who'?s next)( please)?",
    re.IGNORECASE,
)
_STOP_CLAUSE_RE = re.compile(
    r"(let'?s |please |you can |we can )?(stop|stop here|end( the| this)? round|end (it )?here|"
    r"wrap (it )?up|that'?s (enough|all|it)|enough|(i'?m|we'?re|i am|we are) (all )?(done|finished)|"
    r"done|finished|skip the rest|no more)",
    re.IGNORECASE,
)
_PAUSE_REPLY_SPLIT_RE = re.compile(r"[,.;:!?\n]+|\s+[-–—]+\s+|\b(?:and|then|so|but)\b", re.IGNORECASE)
_PAUSE_REPLY_FILLER_RE = re.compile(r"\b(please|thanks|thank you|thx|ty|now|just|then|oh|well|hmm|um)\b",
                                    re.IGNORECASE)


def _is_continue_typo(clause: str) -> bool:
    """'oontinue', 'contineu', 'coninue' ... -- one mistyped word."""
    word = clause.lower()
    return (" " not in word and 6 <= len(word) <= 10
            and difflib.SequenceMatcher(None, word, "continue").ratio() >= 0.8)


def _quick_pause_reply(text: str) -> str | None:
    """'continue', 'stop', or None when the reply isn't made only of
    approval / carry-on / stop phrases (then the LLM decides)."""
    normalized = (text or "").replace("’", "'").replace("\U0001F44D", ", ok,").replace("\U0001F44C", ", ok,").strip()
    clauses = [c.strip() for c in _PAUSE_REPLY_SPLIT_RE.split(normalized) if c and c.strip()]
    kinds = set()
    for clause in clauses:
        clause = " ".join(_PAUSE_REPLY_FILLER_RE.sub(" ", clause).split())
        if not clause:
            continue
        if _STOP_CLAUSE_RE.fullmatch(clause):
            kinds.add("stop")
        elif (_CONTINUE_CLAUSE_RE.fullmatch(clause) or _APPROVAL_CLAUSE_RE.fullmatch(clause)
              or _is_continue_typo(clause)):
            kinds.add("continue")
        else:
            return None
    if "stop" in kinds:
        return "stop"
    if kinds or clauses:  # all approval -- or only "thanks" / "please"
        return "continue"
    return None


def _get_paused_round(conv_id: str) -> dict | None:
    with _paused_rounds_lock:
        state = _paused_rounds.get(conv_id)
        if state and time.time() - state["updated"] > PAUSED_ROUND_TTL_S:
            _paused_rounds.pop(conv_id, None)
            return None
        return state


def _set_paused_round(conv_id: str, state: dict) -> None:
    state["updated"] = time.time()
    with _paused_rounds_lock:
        _paused_rounds[conv_id] = state


def _clear_paused_round(conv_id: str) -> None:
    with _paused_rounds_lock:
        _paused_rounds.pop(conv_id, None)


def _agent_name(key: str | None) -> str:
    return AGENTS.get(key or "", {}).get("name", key or "the specialist")


# A bare yes to "would you like to make any changes?" -- what to change is
# still to come. Anywhere else at a pause, "yes" is approval.
_WANTS_CHANGES_RE = re.compile(
    r"(yes|yeah|yep|yup|sure|definitely|absolutely|i do|i would|a few|some)"
    r"( (please|i do|i would|we do|we would|definitely|a few|some))*"
    r"( ?(i'?d|i would|we'?d|we would) like( to)?( make)?( a few| some| a)?( changes?)?)?|"
    r"(i'?d|i would|i want|we'?d|we would|we want)( like)?( to)? (make )?(a few |some |a )?changes?",
    re.IGNORECASE,
)
_WHAT_TO_CHANGE_TEXT = "What would you like to change?"


def _wants_changes(text: str) -> bool:
    clean = " ".join(re.sub(r"[,.;:!?]+", " ", (text or "").replace("’", "'")).split())
    return bool(_WANTS_CHANGES_RE.fullmatch(clean))


def _pause_prompt_text(answered_key: str, next_key: str | None) -> str:
    """Kept in sync by hand with cafeteria-ops.html's FEEDBACK_PAUSE_RE and
    MENU_QUESTION_RE."""
    if answered_key == "menu_designer":
        ask = "Would you like to make any changes to this menu? Tell me what to change, or say "
        if next_key:
            return f"{ask}\"continue\" to go on to the {_agent_name(next_key)}, or \"stop\" to end this round."
        return f"{ask}\"continue\" to finish this round."
    ask = f"Any feedback on the {_agent_name(answered_key)}'s answer? I'll ask them to revise it."
    if next_key:
        return (f"{ask} If not, the {_agent_name(next_key)} goes next in a few seconds -- "
                f"say \"continue\" to go now, or \"stop\" to end this round.")
    return f"{ask} That's everyone this round -- if not, the round ends in a few seconds."


# A specialist's previous answer is quoted back to it in a revision request;
# beyond this it's cut (its own conversation history holds it in full).
_MAX_QUOTED_ANSWER_CHARS = 3000


def _handoff_text(question: str, feedback: list[str]) -> str:
    """What the convener tells the next specialist when it gets its turn
    after a pause. Doesn't open with the specialist's name: an utterance
    that does sends it through the agent's scope check."""
    text = f"Your turn. The question for this round: {question}"
    if feedback:
        text += "\n\nFeedback from the user so far this round:\n" + "\n".join(f"- {f}" for f in feedback)
    return text


def _revision_text(question: str, previous_answer: str, feedback: str, earlier_feedback: list[str]) -> str:
    """Asks a specialist to revise the answer it just gave, in light of the
    user's feedback on it."""
    answer = previous_answer.strip()
    if len(answer) > _MAX_QUOTED_ANSWER_CHARS:
        answer = answer[:_MAX_QUOTED_ANSWER_CHARS].rstrip() + " …"
    text = ("Please revise your previous answer, taking the user's feedback into account. "
            "Give the full revised answer, not just the changes.\n\n"
            f"The question for this round: {question}\n\n"
            f"Your previous answer:\n{answer or '(see your last reply above)'}\n\n"
            f"The user's feedback on it: {feedback}")
    if earlier_feedback:
        text += "\n\nEarlier feedback this round (still applies):\n" + "\n".join(f"- {f}" for f in earlier_feedback)
    return text


def _feedback_check_prompt(question: str, answered_name: str) -> str:
    return f"""You help run a cafeteria-planning discussion.
The user asked: "{question}"
The {answered_name} answered, and the user was then asked for feedback on that answer.

Classify the user's reply:
- CONTINUE: the user is happy with the answer and asks for no change -- approval, thanks, \
"move on", "who's next?", "I'm happy with that".
- STOP: the user wants to end this round of answers now.
- FEEDBACK: anything about that answer or the same request -- a correction, complaint, comment, \
question about it, or a change to make (swap a dish, change portions, cost, quantities, diet, days, \
amounts). Even a request phrased as a question ("can you swap X for Y?") is FEEDBACK. A reply that \
approves AND asks for any change ("great, but less salt") is FEEDBACK.
- NEW: a different task or topic that has nothing to do with this request.

Examples (for a lunch-menu request):
"make it vegetarian" -> FEEDBACK
"the portions look too big" -> FEEDBACK
"can you swap the curry for something milder?" -> FEEDBACK
"love it, but add a soup on Friday" -> FEEDBACK
"too expensive" -> FEEDBACK
"I'm really happy with this one, let's hear from the others" -> CONTINUE
"that works for me" -> CONTINUE
"nice job, nothing to change" -> CONTINUE
"I think we've heard enough, let's end it there" -> STOP
"now plan a holiday party for the staff" -> NEW
"what's the weather tomorrow?" -> NEW

If unsure, answer FEEDBACK. Reply with exactly one word: CONTINUE, STOP, FEEDBACK or NEW."""


def _classify_reply_at_pause(text: str, question: str, answered_key: str | None) -> str:
    """What the user's reply at a pause means, when _quick_pause_reply
    couldn't tell: 'continue' (approval -> next specialist), 'stop' (end
    the round), 'feedback' (-> that specialist revises its answer) or 'new'
    (a new request -> drop the round, route it fresh). When the check can't
    be made, it's feedback: the user was just asked for feedback, so that's
    the likelier reading.

    Uses the classifier model tier. It needs a capable one: tried live,
    llama3.2:1b got 5 of 12 sample replies wrong (often answering the
    message instead of classifying it); qwen2.5:7b got all 12 right, and
    all 16 of a later four-way set (approval in other words, "let's call it
    a day", "I like it, though Tuesday needs a vegan option", ...)."""
    try:
        raw = llm_utils.chat_sync(
            _feedback_check_prompt(question, _agent_name(answered_key)),
            text,
            temperature=0,
            timeout=_CLASSIFIER_TIMEOUT_SECONDS,
            ollama_model=llm_utils.CLASSIFIER_OLLAMA_MODEL,
            openai_model=llm_utils.CLASSIFIER_LLM_MODEL,
        )
    except Exception:
        logger.exception("Pause-reply check failed; treating the reply as feedback")
        return "feedback"
    verdict = (raw or "").strip().upper()
    logger.info("Pause-reply check for %r -> %r", text[:60], verdict[:20])
    for label in ("CONTINUE", "STOP", "NEW"):
        if verdict.startswith(label):
            return label.lower()
    return "feedback"


def _handoff_event(agent_key: str, text: str, max_words: int, conversant_records: list[dict]) -> UtteranceEvent:
    """A public utterance in the convener's voice, addressed to the next
    specialist. Public, so its answer is public and the other specialists
    see the handoff; addressed, so only that specialist takes it as its
    question (base_strategy_agent.py keeps it to answer on the grant that
    follows). Carries the round's word budget like the user's own question."""
    event = build_convener_text_event(_question_text(text, max_words))
    if max_words:
        max_words_feature = TextFeature()
        max_words_feature.tokens = [Token(value=str(max_words))]
        event.dialogEvent.features["maxWords"] = max_words_feature
    target = _lookup_target_for_agent(agent_key, conversant_records)
    event.to = To(speakerUri=target.speakerUri, serviceUrl=target.serviceUrl)
    return event


def _pause_events(speaker_uri: str, answer_text: str, conversant_records: list[dict],
                  conv_id: str, state: dict, floor_requests: list[str] = ()) -> list:
    """Close the speaker's turn and every other stale grant, then ask the
    user for feedback on the answer just given -- after the agents in
    floor_requests, who asked for the floor because of it, have been dealt
    with (see _release_held_prompt)."""
    speaker_key = _agent_key_for_speaker_uri(speaker_uri, conversant_records)
    state["last_key"] = speaker_key
    state["last_answer"] = answer_text or ""
    state["current"] = None
    state["awaiting_user"] = True
    state["held_for"] = {_normalize_id(u) for u in floor_requests if u}
    _set_paused_round(conv_id, state)
    next_key = state["remaining"][0] if state["remaining"] else None
    logger.info("Round-robin: pausing for feedback on %s (next: %s)", speaker_key, next_key)
    revoke_event = RevokeFloorEvent(to=To(speakerUri=speaker_uri))
    others = [e for e in _revoke_other_granted_specialists("", conversant_records)
              if _normalize_id(e.to.speakerUri) != _normalize_id(speaker_uri)]
    if state["held_for"]:
        logger.info("Holding the question until %s had the floor", sorted(state["held_for"]))
        return [revoke_event, *others]
    return [revoke_event, *others, build_convener_text_event(_pause_prompt_text(speaker_key, next_key))]


def _release_held_prompt(conv_id: str, target: To) -> list:
    """An agent the pause's question was held for has spoken or been turned
    down: ask the question once nobody else is waiting. Not while an alert is
    open -- deciding on it leads back to the question."""
    state = _get_paused_round(conv_id)
    if not state or not state.get("held_for") or not state.get("awaiting_user"):
        return []
    state["held_for"] = state["held_for"] - _target_ids(target)
    if state["held_for"] or _pending_alerts(conv_id) is not None:
        return []
    next_key = state["remaining"][0] if state["remaining"] else None
    return [build_convener_text_event(_pause_prompt_text(state.get("last_key"), next_key))]


def _give_turn(agent_key: str, text: str, conversant_records: list[dict], conv_id: str, state: dict) -> list:
    """Hand one specialist the floor with `text` as its question."""
    state["current"] = agent_key
    state["awaiting_user"] = False
    _set_paused_round(conv_id, state)
    handoff = _handoff_event(agent_key, text, state["max_words"], conversant_records)
    # The handoff goes BEFORE the grant: the specialist keeps it as its
    # question while it waits, and answers it when the grant arrives. The
    # other way round, it would answer the user's "continue" instead.
    return [*_revoke_other_granted_specialists(agent_key, conversant_records),
            handoff, *_turn_events(agent_key, conversant_records)]


def _decide_for_user_reply_to_pause(text: str, routing_mode: str, conversant_records: list[dict],
                                     conv_id: str, state: dict) -> list | None:
    """The user answered a feedback pause. Returns the events that resume
    (or end) the paused round, or None when the message isn't about the
    paused round -- a direct address to one specialist, an invite, a new
    request, or the round-robin box unticked -- and should be handled as a
    fresh question."""
    if routing_mode != "round_robin" or _fast_action_hint(text) is not None:
        logger.info("User moved on from the paused round; handling as a fresh message")
        _clear_paused_round(conv_id)
        return None

    invited = set(_invited_agent_keys_from_conversants(conversant_records))
    state["remaining"] = [k for k in state["remaining"] if k in invited]

    last_key = state.get("last_key")
    if last_key == "menu_designer" and last_key in invited and _wants_changes(text):
        _set_paused_round(conv_id, state)  # still waiting: for the changes themselves
        return [build_convener_text_event(_WHAT_TO_CHANGE_TEXT)]
    kind = _quick_pause_reply(text) or _classify_reply_at_pause(text, state["question"], last_key)

    if kind == "stop" or (kind == "continue" and not state["remaining"]):
        logger.info("User ended the paused round")
        _clear_paused_round(conv_id)
        return [build_convener_text_event("OK, ending this round." if state["remaining"] else "Round complete.")]

    if kind == "continue":
        next_key = state["remaining"][0]
        logger.info("Round-robin: continuing with %s (feedback so far: %d)", next_key, len(state["feedback"]))
        return _give_turn(next_key, _handoff_text(state["question"], state["feedback"]),
                          conversant_records, conv_id, state)

    if kind == "new" or last_key not in invited:
        logger.info("Reply at the pause is a new request; handling it fresh")
        _clear_paused_round(conv_id)
        return None

    # Feedback on the answer just given: that specialist revises it.
    feedback = text.strip()
    earlier = list(state["feedback"])
    state["feedback"].append(f"{feedback} (on the {_agent_name(last_key)}'s answer)")
    logger.info("Round-robin: asking %s to revise its answer", last_key)
    return _give_turn(last_key, _revision_text(state["question"], state.get("last_answer", ""), feedback, earlier),
                      conversant_records, conv_id, state)


def _decide_for_resumed_round_reply(speaker_uri: str, answer_text: str, conversant_records: list[dict],
                                    conv_id: str, state: dict, floor_requests: list[str] = ()) -> list:
    """A specialist replied in a round that has already paused once. The
    floor manager's own round bookkeeping restarted when the user answered
    the pause, so the convener's saved round decides what comes next: a
    pause for feedback on this answer, whether it's a first answer or a
    revision."""
    revoke_event = RevokeFloorEvent(to=To(speakerUri=speaker_uri))
    speaker_key = _agent_key_for_speaker_uri(speaker_uri, conversant_records)
    if state.get("awaiting_user") or speaker_key != state.get("current"):
        # Not the specialist whose turn it is (e.g. the answer to a private
        # question asked during the pause): close its floor, leave the
        # round as it is.
        return [revoke_event]
    state["remaining"] = [k for k in state["remaining"] if k != speaker_key]
    return _pause_events(speaker_uri, answer_text, conversant_records, conv_id, state, floor_requests)


def _decide_for_specialist_reply(speaker_uri: str, routing_mode: str, question_text: str, max_words: int,
                                  round_turn_order: list[str], conversant_records: list[dict],
                                  conv_id: str = "", answer_text: str = "",
                                  floor_requests: list[str] = ()) -> list:
    revoke_event = RevokeFloorEvent(to=To(speakerUri=speaker_uri))

    paused = _get_paused_round(conv_id) if routing_mode == "round_robin" else None
    if paused is not None:
        return _decide_for_resumed_round_reply(speaker_uri, answer_text, conversant_records, conv_id, paused,
                                               floor_requests)

    if routing_mode != "round_robin" or not question_text:
        # Full-sweep: each agent was already granted+asked up front (see
        # _decide_for_human_utterance). floor_router.py itself now closes a
        # specialist's own floor synchronously -- via a real, immediately
        # delivered revokeFloor -- right before broadcasting that
        # specialist's reply onward to its peers, whenever more than 2
        # non-convener conversants are registered (see floor_router.py's
        # process_envelope UTTERANCE branch). That happens strictly earlier
        # than this courtesy copy can ever be decided, so for that >2 case
        # it's now the authoritative cap on cross-talk; a second "revoke
        # everyone" decision from here on top of it would just be redundant
        # HTTP round-trips (this used to do exactly that, and it measurably
        # added tens of seconds of pure revoke-storm latency with no
        # behavioral benefit -- removed).
        #
        # For exactly 2 (or fewer) specialists, floor_router.py deliberately
        # skips its own auto-revoke so the pair can freely exchange replies
        # -- but this single-speaker revoke must still fire unconditionally
        # here as the only remaining backstop: without it, two agents that
        # each reply to any utterance while granted (see
        # base_strategy_agent.py) would broadcast to each other forever
        # with nothing ever closing either floor -- confirmed via a genuine
        # test hang when this was special-cased away too. This still lets a
        # <=2 pair complete one round of cross-talk (broadcast-before-
        # courtesy-copy ordering) before convener closes the loop, rather
        # than floor_router.py slamming it shut before any reply is even
        # seen.
        return [revoke_event]

    invited_keys = _invited_agent_keys_from_conversants(conversant_records)
    classification = classify_utterance(question_text, round_robin_roster=invited_keys)

    if classification["action"] == "ask_specific_agent":
        # A direct address is a single-agent exchange, not a round to
        # advance through -- the addressed agent has now replied, so
        # there is no "next agent." Without this check, the fallback
        # below (`agent_keys or invited_keys`) kicks in because
        # ask_specific_agent's own agent_keys is always [], silently
        # reusing the FULL invited roster and asking every OTHER invited
        # agent this same direct-address question too, even though only
        # one agent was ever named -- confirmed live for a 2-agent
        # conversation.
        logger.info("Directly addressed agent has replied; not advancing to any other agent")
        return [revoke_event]

    agent_keys = classification["agent_keys"] if classification["agent_keys"] else invited_keys

    logger.info("Reply from %s; this round's turns so far: %s", speaker_uri, round_turn_order)
    already_spoken = {_normalize_id(u) for u in (round_turn_order or [])}
    remaining = [
        key for key in agent_keys
        if _normalize_id(_find_speaker_uri_for_key(key, conversant_records)) not in already_spoken
    ]
    # Pause for the user's feedback on this answer -- also after the last
    # specialist, so every answer can be revised. The round is saved here,
    # since the user's reply restarts the floor manager's own round
    # bookkeeping.
    state = {"question": question_text, "max_words": max_words, "remaining": remaining, "feedback": []}
    return _pause_events(speaker_uri, answer_text, conversant_records, conv_id, state, floor_requests)


def _is_guest_record(record: dict) -> bool:
    """A conversant on the floor that isn't one of the seven cafeteria
    specialists -- e.g. an agent the user added mid-conversation from the
    Planner page (Stella, TimeAgent, Verity...)."""
    return _agent_key_for_service_url(record["serviceUrl"]) is None


def _guest_record_for(uri: str, conversant_records: list[dict]) -> dict | None:
    normalized = _normalize_id(uri)
    if not normalized:
        return None
    for record in conversant_records:
        if normalized in (_normalize_id(record["speakerUri"]), _normalize_id(record["serviceUrl"])):
            return record if _is_guest_record(record) else None
    return None


def _classify_speaker(speaker_uri: str, conversant_records: list[dict]) -> str:
    """"specialist" | "guest" | "human" -- distinguishes a specialist's own
    reply (advance/end the round) from a fresh question (start a round).

    The floor manager never lists the human as a conversant, so a speaker
    that IS on the conversant list but isn't a specialist is a guest agent
    the user invited. Its replies must not be read as a new human question:
    _decide_for_human_utterance would re-route the round's question to every
    specialist all over again."""
    if _agent_key_for_speaker_uri(speaker_uri, conversant_records) is not None:
        return "specialist"
    if _guest_record_for(speaker_uri, conversant_records) is not None:
        return "guest"
    return "human"


def _is_addressed_to_guest(event, conversant_records: list[dict]) -> bool:
    """True when an utterance's `to` names a guest agent (a direct question
    the user sent to one added agent). The specialists have no part in
    that exchange, so there's nothing to route."""
    to = _field(event, "to", None)
    if to is None:
        return False
    for uri in (_field(to, "speakerUri", "") or "", _field(to, "serviceUrl", "") or ""):
        if _guest_record_for(uri, conversant_records) is not None:
            return True
    return False


def _to_for_conversant(uri: str, conversant_records: list[dict]) -> To:
    """A `to` naming a conversant by both identifiers when it's on the
    conversant list, else by the one given."""
    normalized = _normalize_id(uri)
    for record in conversant_records:
        if normalized in (_normalize_id(record["speakerUri"]), _normalize_id(record["serviceUrl"])):
            return To(speakerUri=record["speakerUri"] or None, serviceUrl=record["serviceUrl"] or None)
    return To(speakerUri=uri)


# Reason token a sentinel puts at the start of its requestFloor reason,
# followed by a description: "@issueDetected <what it found>". OFP 1.1.1
# defines special "@" reason tokens for other events (revokeFloor's
# @timedOut/@override..., yieldFloor's @complete...) but none yet for
# requestFloor; this is in the same style, and a candidate to propose.
ISSUE_DETECTED_TOKEN = "@issueDetected"

# Fallback for requests without the token: a plain-prose reason that reports
# a problem is granted; anything else ("more information to add", no reason
# at all) is turned down.
_FLOOR_REQUEST_ISSUE_RE = re.compile(
    r"\b(?:issues?|problems?|alerts?|allerg\w*|recalls?|safety|unsafe|hazards?|risks?|errors?|warnings?|conflicts?)\b",
    re.IGNORECASE,
)


def _reports_an_issue(reason: str) -> bool:
    if reason.startswith(ISSUE_DETECTED_TOKEN):
        # the token alone gives nothing to judge or to show anyone
        return bool(reason[len(ISSUE_DETECTED_TOKEN):].strip())
    return bool(_FLOOR_REQUEST_ISSUE_RE.search(reason))


def _decide_floor_request(event, conversant_records: list[dict], conv_id: str = "") -> list:
    """A delegated requestFloor (OFP 1.1.1 section 1.19: it "should receive a
    grantFloor or revokeFloor event in response"). The request's `to` names
    who wants the floor; its `reason` says why. Grant when the reason reports
    a problem worth interrupting for -- the @issueDetected token with a
    description, or a plain-prose problem report -- otherwise revoke. A
    grant is remembered, so what the agent then says is taken as the issue
    and put to the user (see _sentinel_alert_events)."""
    to = _field(event, "to", None)
    requester = (_field(to, "speakerUri", "") or _field(to, "serviceUrl", "") or "") if to is not None else ""
    if not requester:
        logger.info("Floor request names no requester; nothing to decide")
        return []
    reason = (_field(event, "reason", "") or "").strip()
    target = _to_for_conversant(requester, conversant_records)
    if _reports_an_issue(reason):
        logger.info("Granting floor to %s (reason: %s)", requester, reason)
        _note_issue_grant(conv_id, target)
        return [GrantFloorEvent(to=target, reason=reason)]
    logger.info("Declining floor request from %s (reason: %r)", requester, reason)
    return [RevokeFloorEvent(to=target, reason=f"declined: {reason or 'no reason given'}"),
            *_release_held_prompt(conv_id, target)]


# --- Sentinel alerts: the user decides --------------------------------------
#
# A sentinel (or any agent) granted the floor for an issue explains it in its
# next utterance. That alert goes to the user, who decides: send it to the
# Menu Designer, which revises the menu to fix it, or override it and keep
# the menu as it is. While the decision is open, the user's next message is
# read as the answer (_decide_for_user_reply_to_alert); anything that isn't
# a yes or no to it drops the alert and is handled as usual.
#
# With several alerts open the user can decide each on its own ("override
# the recall alert"): decisions are kept per kind, the user is asked again
# about the ones still open, and nothing is sent to the Menu Designer until
# every alert is decided.
#
# conv_id -> {"granted": {normalized ids of agents granted the floor for an
# issue, not yet heard from}, "alerts": [alert texts awaiting the user],
# "kinds": ["allergy alert", ...] (one per alert), "decisions": {kind:
# "send"|"override"} made so far, "notes": [the user's notes for the fix],
# "question", "max_words", "updated"}
_sentinel_issues: dict[str, dict] = {}
# conv_id -> (time, the Menu Designer's latest answer): quoted back to it
# when it's asked to revise the menu for an alert.
_last_menus: dict[str, tuple[float, str]] = {}
_sentinel_issues_lock = threading.Lock()

_ALERT_KIND_RE = re.compile(r"^\s*([A-Z][\w &/-]{0,30}?) alert:")


def _target_ids(target: To) -> set:
    return {i for i in (_normalize_id(target.speakerUri or ""), _normalize_id(target.serviceUrl or "")) if i}


def _issue_state(conv_id: str) -> dict:
    """Caller holds _sentinel_issues_lock. Expired state is started afresh."""
    state = _sentinel_issues.get(conv_id)
    if state is None or time.time() - state["updated"] > PAUSED_ROUND_TTL_S:
        state = {"granted": set(), "alerts": [], "kinds": [], "decisions": {}, "notes": [],
                 "question": "", "max_words": 0}
        _sentinel_issues[conv_id] = state
    state["updated"] = time.time()
    return state


def _note_issue_grant(conv_id: str, target: To) -> None:
    with _sentinel_issues_lock:
        _issue_state(conv_id)["granted"] |= _target_ids(target)


def _take_issue_grant(conv_id: str, speaker_uri: str, conversant_records: list[dict]) -> bool:
    """Whether this speaker was granted the floor for an issue (and hasn't
    spoken since); forgets the grant."""
    ids = _target_ids(_to_for_conversant(speaker_uri, conversant_records)) | {_normalize_id(speaker_uri)}
    with _sentinel_issues_lock:
        state = _sentinel_issues.get(conv_id)
        if not state or not (state["granted"] & ids):
            return False
        state["granted"] -= ids
        return True


def _pending_alerts(conv_id: str) -> dict | None:
    with _sentinel_issues_lock:
        state = _sentinel_issues.get(conv_id)
        if not state or not state["alerts"] or time.time() - state["updated"] > PAUSED_ROUND_TTL_S:
            return None
        return {k: (list(v) if isinstance(v, (list, set)) else dict(v) if isinstance(v, dict) else v)
                for k, v in state.items()}


def _clear_pending_alerts(conv_id: str) -> None:
    with _sentinel_issues_lock:
        state = _sentinel_issues.get(conv_id)
        if state:
            state["alerts"], state["kinds"], state["decisions"], state["notes"] = [], [], {}, []


def _record_alert_decisions(conv_id: str, decisions: dict, note: str) -> None:
    """Some of the open alerts are decided, others not yet."""
    with _sentinel_issues_lock:
        state = _issue_state(conv_id)
        state["decisions"].update(decisions)
        if note:
            state["notes"].append(note)


def _note_menu(conv_id: str, text: str) -> None:
    if not text:
        return
    now = time.time()
    with _sentinel_issues_lock:
        _last_menus[conv_id] = (now, text)
        for key in [k for k, (t, _) in _last_menus.items() if now - t > PAUSED_ROUND_TTL_S]:
            _last_menus.pop(key, None)


def _last_menu(conv_id: str) -> str:
    with _sentinel_issues_lock:
        entry = _last_menus.get(conv_id)
    return entry[1] if entry and time.time() - entry[0] <= PAUSED_ROUND_TTL_S else ""


def _alert_kind(text: str) -> str:
    match = _ALERT_KIND_RE.match(text or "")
    return f"{match.group(1).lower()} alert" if match else "sentinel alert"


def _alerts_phrase(kinds: list[str]) -> str:
    """'the allergy alert', 'the allergy and food recall alerts'."""
    kinds = list(dict.fromkeys(kinds)) or ["sentinel alert"]
    if len(kinds) == 1:
        return f"the {kinds[0]}"
    return "the " + " and ".join(k.removesuffix(" alert") for k in kinds) + " alerts"


def _alert_prompt_text(kinds: list[str], alert_count: int) -> str:
    """Kept in sync by hand with cafeteria-ops.html's SENTINEL_DECISION_RE."""
    it = "it" if alert_count == 1 else "them"
    text = (f"Send {_alerts_phrase(kinds)} to the {_agent_name('menu_designer')} to revise the menu, "
            f"or override {it} and keep the menu as it is?")
    if len(set(kinds)) > 1:
        text += " You can also decide on each one separately."
    return text


def _sentinel_alert_events(alert_text: str, round_question: str, round_max_words: int,
                           conversant_records: list[dict], conv_id: str) -> list:
    """An agent granted the floor for an issue has explained it: hold the
    alert and ask the user what to do with it. Nothing to ask when the Menu
    Designer isn't on the floor -- the alert just stands, as before."""
    if "menu_designer" not in _invited_agent_keys_from_conversants(conversant_records):
        return []
    paused = _get_paused_round(conv_id)
    with _sentinel_issues_lock:
        state = _issue_state(conv_id)
        state["alerts"].append(alert_text)
        state["kinds"].append(_alert_kind(alert_text))
        state["decisions"].pop(_alert_kind(alert_text), None)  # a fresh alert is asked about afresh
        # The round's own question: in a resumed round-robin round the floor
        # manager's "round question" is the user's reply ("continue").
        state["question"] = (paused or {}).get("question") or round_question
        state["max_words"] = (paused or {}).get("max_words") or round_max_words
        # ask only about the alerts not decided yet
        open_kinds = [k for k in state["kinds"] if k not in state["decisions"]]
        prompt = _alert_prompt_text(open_kinds, len(open_kinds))
    logger.info("Sentinel alert held for the user's decision (%s)", _alert_kind(alert_text))
    return [build_convener_text_event(prompt)]


_ALERT_SEND_RE = re.compile(
    r"(yes|yeah|yep|sure|go ahead|do it|please do|"
    r"(send|forward|pass)( it| them| that| this| both| both of them| them all| all of them)?( the( [\w-]+){0,3} alerts?)?( on| along)?"
    r"( to( the)? menu designer)?( to (fix|revise)( it| them| the menu)?)?|"
    r"(revise|fix|update|change)( it| them| the menu| the dishes)?|"
    r"(let|have|ask) the menu designer (fix|revise|update)( it| them| the menu)?)",
    re.IGNORECASE,
)
_ALERT_OVERRIDE_RE = re.compile(
    r"(no|nope|nah|no thanks|"
    r"(override|ignore|dismiss|skip|drop)( it| them| that| this| both| both of them| them all| all of them)?( the( [\w-]+){0,3} alerts?)?|"
    r"(keep|leave)( it| the menu)?( as it is| as is| unchanged)?|"
    r"(it'?s|that'?s|the menu is) fine( as it is| as is)?|not needed|never ?mind)",
    re.IGNORECASE,
)


def _quick_alert_reply(text: str) -> str | None:
    """'send', 'override', or None (the LLM decides)."""
    t = (text or "").replace("’", "'").lower()
    t = re.sub(r"[.,!?;:]+", " ", t)
    t = re.sub(r"\b(please|thanks|thank you|just)\b", " ", t)
    t = " ".join(t.split())
    t = re.sub(r"^(ok(ay)?|alright)\s+(?=\S)", "", t)
    if not t:
        return None
    if _ALERT_SEND_RE.fullmatch(t):
        return "send"
    if _ALERT_OVERRIDE_RE.fullmatch(t):
        return "override"
    return None


def _alert_reply_prompt(alerts: list[str]) -> str:
    quoted = "\n".join(f"- {a.strip()[:600]}" for a in alerts)
    return f"""You help run a cafeteria-planning discussion.
A sentinel agent flagged a problem with the proposed menu:
{quoted}

The user was asked: send the alert to the Menu Designer so it revises the menu, or override it \
and keep the menu as it is? Classify the user's reply:
- SEND: yes, fix it, revise the menu -- possibly with instructions for the fix ("send it, but keep the \
salmon", "swap the pesto for something nut-free").
- OVERRIDE: no, ignore the alert, keep the menu as it is ("we label allergens on the line anyway", \
"that's not a concern for us"). Any reply that brushes the alert off ("doesn't matter", "not worried \
about it") is OVERRIDE.
- OTHER: something that doesn't answer this question -- a new request, or a comment on something else.

If unsure, answer OTHER. Reply with exactly one word: SEND, OVERRIDE or OTHER."""


def _classify_alert_reply(text: str, alerts: list[str]) -> str:
    """'send' | 'override' | 'other' for a reply _quick_alert_reply can't
    place. When the check can't be made it's 'other': the alert is dropped
    and the message handled as usual, rather than changing the menu on a
    guess."""
    try:
        raw = llm_utils.chat_sync(
            _alert_reply_prompt(alerts),
            text,
            temperature=0,
            timeout=_CLASSIFIER_TIMEOUT_SECONDS,
            ollama_model=llm_utils.CLASSIFIER_OLLAMA_MODEL,
            openai_model=llm_utils.CLASSIFIER_LLM_MODEL,
        )
    except Exception:
        logger.exception("Alert-reply check failed; handling the reply as a new message")
        return "other"
    verdict = (raw or "").strip().upper()
    logger.info("Alert-reply check for %r -> %r", text[:60], verdict[:20])
    for label in ("SEND", "OVERRIDE"):
        if verdict.startswith(label):
            return label.lower()
    return "other"


_ALERT_SEND_WORDS = {"send", "forward", "pass", "fix", "revise"}
_ALERT_OVERRIDE_WORDS = {"override", "ignore", "dismiss", "skip", "drop"}
_ALERT_CLAUSE_FILLER = {"the", "a", "alert", "alerts", "one", "sentinel", "sentinel's", "to", "menu",
                        "designer", "it", "on", "along", "for", "revising", "and", "but", "then"}
_ALERT_CLAUSE_SPLIT_RE = re.compile(r"[,;]+|\b(?:and|but|then)\b")
_ALERT_MENTION_RE = re.compile(r"\bthe ((?:[\w-]+ ){0,3}?)(?:alerts?|sentinel)\b")


def _kind_stems(kind: str) -> set:
    """'food recall alert' -> {'recal'}: what a mention of the kind looks like
    ('recall', 'recalled'). 'allergy' -> {'aller'} also covers 'allergen'."""
    return {w[:5] for w in kind.lower().split() if len(w) >= 5 and w != "alert"}


def _kinds_in(words: list[str], kinds: list[str]) -> list[str]:
    return [k for k in kinds if any(w[:5] in _kind_stems(k) for w in words if len(w) >= 5)]


def _normalize_alert_reply(text: str) -> str:
    t = (text or "").replace("’", "'").lower()
    t = re.sub(r"\b(please|thanks|thank you|just)\b", " ", t)
    return t


def _quick_alert_decisions(text: str, kinds: list[str]) -> dict | None:
    """'override the recall alert', 'send the allergy one and ignore the
    recall alert' -> {kind: 'send'|'override'}. Each clause must name an
    action and an open alert and nothing else; otherwise None."""
    kind_words = {w for k in kinds for w in k.lower().split()}
    decisions = {}
    for clause in _ALERT_CLAUSE_SPLIT_RE.split(_normalize_alert_reply(text)):
        words = re.findall(r"[\w']+", clause)
        if not words:
            continue
        actions = {"send" for w in words if w in _ALERT_SEND_WORDS} | \
                  {"override" for w in words if w in _ALERT_OVERRIDE_WORDS}
        mentioned = _kinds_in(words, kinds)
        if len(actions) != 1 or not mentioned:
            return None
        leftover = [w for w in words
                    if w not in _ALERT_SEND_WORDS | _ALERT_OVERRIDE_WORDS | _ALERT_CLAUSE_FILLER | kind_words
                    and not _kinds_in([w], kinds)]
        if leftover:
            return None
        action = actions.pop()
        for kind in mentioned:
            decisions[kind] = action
    return decisions or None


def _names_other_alert(text: str, kinds: list[str]) -> bool:
    """'override the recall alert' while only the allergy alert is open: the
    reply names an alert that isn't open, so it can't be a yes/no to all."""
    for match in _ALERT_MENTION_RE.finditer(_normalize_alert_reply(text)):
        words = match.group(1).split()
        if words and not _kinds_in(words, kinds) and not set(words) <= {"both", "two", "these", "those"}:
            return True
    return False


# Words in an alert that don't say which dish or ingredient it's about.
_ALERT_GENERIC_WORDS = {
    "alert", "alerts", "these", "this", "that", "items", "item", "contain", "contains", "severe",
    "label", "them", "they", "offer", "swap", "active", "with", "from", "menu", "dish", "dishes",
    "day", "fda", "ingredient", "ingredients", "found", "flagged", "involved", "and", "the", "for",
    "are", "has", "have", "its", "not", "our", "you", "your", "or", "is", "in", "on", "of", "a", "an",
}
_ALL_ALERTS_WORDS = {"both", "all", "either", "neither", "everything", "every", "each"}


def _alert_word(word: str) -> str:
    word = word.lower()
    return word[:-1] if len(word) > 3 and word.endswith("s") else word


def _alert_words_match(a: str, b: str) -> bool:
    return a == b or (len(a) >= 5 and len(b) >= 5 and a[:5] == b[:5])


def _alerts_mentioned(text: str, alerts: list[str], kinds: list[str]) -> set:
    """The open alerts the reply names: by kind ('recall') or by a dish or
    ingredient only that alert flagged ('pesto', 'nut')."""
    vocab = {}
    for kind in dict.fromkeys(kinds):
        body = " ".join(a for a, k in zip(alerts, kinds) if k == kind) + " " + kind
        vocab[kind] = {_alert_word(w) for w in re.findall(r"[a-zA-Z]{3,}", body)} - _ALERT_GENERIC_WORDS
    reply = {_alert_word(w) for w in re.findall(r"[a-zA-Z]{3,}", text or "")} - _ALERT_GENERIC_WORDS
    mentioned = set()
    for kind, words in vocab.items():
        own = {w for w in words
               if not any(_alert_words_match(w, o) for other, ws in vocab.items() if other != kind for o in ws)}
        if any(_alert_words_match(r, w) for r in reply for w in own):
            mentioned.add(kind)
    return mentioned


def _alert_decision_prompt(alerts: list[str], kinds: list[str], kind: str) -> str:
    """Asks about ONE of several open alerts -- a small model keeps them
    apart far better one at a time than asked to label them all at once."""
    this = "\n".join(a.strip()[:600] for a, k in zip(alerts, kinds) if k == kind)
    others = "\n".join(f"- {a.strip()[:300]}" for a, k in zip(alerts, kinds) if k != kind)
    return f"""You help run a cafeteria-planning discussion.
Sentinel agents flagged problems with the proposed menu. The user was asked, for each alert: send it to \
the Menu Designer so it revises the menu, or override it and keep the menu as it is? They may answer \
for all the alerts at once ("fix them", "ignore both") or for each separately.

THE ALERT YOU ARE ASKED ABOUT (the {kind}):
{this}

The other alerts, which you are NOT asked about:
{others}

What does the user's reply say about THE {kind.upper()} only? A dish or ingredient belongs to the alert \
that names it, so a part of the reply about another alert's dishes says nothing about this one.
- SEND: fix this alert -- replace or remove a dish it flagged ("get rid of the ..."), revise the menu \
for it -- possibly with instructions for the fix. Also SEND for "fix them all", "fix both".
- OVERRIDE: ignore this alert, keep a dish it flagged ("keep the ..."), brush it off ("doesn't \
matter", "we label them anyway"), or say the problem doesn't apply to them ("our supplier isn't \
affected", "none of our kids has that allergy"). Also OVERRIDE for "ignore both".
- UNDECIDED: the reply is only about the other alerts, or doesn't say what to do with this one. \
If the reply doesn't mention this alert, a dish or ingredient it flagged, or all the alerts together \
("both", "them all"), it is UNDECIDED -- never SEND or OVERRIDE.
- OTHER: the reply isn't an answer about the alerts at all (a new request, a question, a comment on \
something else).

Reply with exactly one word: SEND, OVERRIDE, UNDECIDED or OTHER."""


def _classify_alert_decisions(text: str, alerts: list[str], kinds: list[str]) -> dict | None:
    """{kind: 'send'|'override'} for the alerts the reply decides, or None
    when it decides none of them (or the check can't be made). One check
    per alert."""
    decisions = {}
    for kind in dict.fromkeys(kinds):
        try:
            raw = llm_utils.chat_sync(
                _alert_decision_prompt(alerts, kinds, kind),
                text,
                temperature=0,
                timeout=_CLASSIFIER_TIMEOUT_SECONDS,
                ollama_model=llm_utils.CLASSIFIER_OLLAMA_MODEL,
                openai_model=llm_utils.CLASSIFIER_LLM_MODEL,
            )
        except Exception:
            logger.exception("Alert-decision check failed; handling the reply as a new message")
            return None
        verdict = (raw or "").strip().upper()
        logger.info("Alert-decision check (%s) for %r -> %r", kind, text[:60], verdict[:20])
        for label in ("SEND", "OVERRIDE"):
            if verdict.startswith(label):
                decisions[kind] = label.lower()
    # A small model tends to carry a decision over to an alert the reply
    # never mentions; when the reply names some alerts and not "both"/"all",
    # only those are decided -- the user is asked again about the rest.
    mentioned = _alerts_mentioned(text, alerts, kinds)
    words = set(re.findall(r"[a-z]+", (text or "").lower()))
    if mentioned and not words & _ALL_ALERTS_WORDS:
        decisions = {k: v for k, v in decisions.items() if k in mentioned}
    return decisions or None


def _alert_decisions(text: str, alerts: list[str], kinds: list[str]) -> tuple[dict, bool] | None:
    """What the reply decides for the open alerts: ({kind: 'send'|'override'},
    whether the LLM decided), or None if it isn't an answer to them."""
    open_kinds = list(dict.fromkeys(kinds))
    # alerts named one by one first: "send the allergy alert" decides only it
    per_kind = _quick_alert_decisions(text, open_kinds)
    if per_kind:
        return per_kind, False
    if not _names_other_alert(text, open_kinds):
        quick = _quick_alert_reply(text)
        if quick:
            return {k: quick for k in open_kinds}, False
    if len(open_kinds) == 1:
        verdict = _classify_alert_reply(text, alerts)
        return None if verdict == "other" else ({open_kinds[0]: verdict}, True)
    decisions = _classify_alert_decisions(text, alerts, kinds)
    return (decisions, True) if decisions else None


def _alert_revision_text(question: str, previous_menu: str, alerts: list[str], note: str) -> str:
    """Asks the Menu Designer to revise its menu for the sentinel alerts the
    user sent it. Doesn't open with its name (the scope check)."""
    menu = previous_menu.strip()
    if len(menu) > _MAX_QUOTED_ANSWER_CHARS:
        menu = menu[:_MAX_QUOTED_ANSWER_CHARS].rstrip() + " …"
    text = ("Please revise your menu to fix the problems below, which a sentinel flagged and the user "
            "asked you to fix. Replace or change only the dishes involved; keep the rest of the menu. "
            "Give the full revised menu, not just the changes.\n\n"
            f"The question for this round: {question}\n\n"
            f"Your previous menu:\n{menu or '(see your last menu above)'}\n\n"
            "The problems flagged:\n" + "\n".join(a.strip() for a in alerts))
    if note:
        text += f"\n\nThe user's note: {note}"
    return text


def _decide_for_user_reply_to_alert(text: str, routing_mode: str, conversant_records: list[dict],
                                    conv_id: str, pending: dict) -> list | None:
    """The user answered a sentinel alert -- or some of several: send each
    to the Menu Designer (-> it revises the menu) or override it. While some
    alerts are still undecided the user is asked again about those; once all
    are decided the ones sent go to the Menu Designer together. None when
    the message isn't an answer: the alerts are dropped and the message
    handled as usual. The acknowledgements are kept in sync by hand with
    cafeteria-ops.html's ALERT_SENT_RE / ALERT_QUEUED_RE /
    ALERT_OVERRIDDEN_RE, which label each alert in the plan."""
    earlier = dict(pending.get("decisions") or {})
    all_kinds = list(dict.fromkeys(pending["kinds"]))
    open_kinds = [k for k in all_kinds if k not in earlier]
    open_alerts = [a for a, k in zip(pending["alerts"], pending["kinds"]) if k in open_kinds]
    open_alert_kinds = [k for k in pending["kinds"] if k in open_kinds]

    result = _alert_decisions(text, open_alerts, open_alert_kinds) if open_kinds else None
    new = {k: v for k, v in (result[0] if result else {}).items() if k in open_kinds}
    if not new:
        _clear_pending_alerts(conv_id)
        logger.info("Reply to the sentinel alert isn't a decision on it; dropping the alert")
        return None
    note = text.strip() if result[1] and "send" in new.values() else ""
    decisions = {**earlier, **new}
    newly_overridden = [k for k in open_kinds if new.get(k) == "override"]
    newly_sent = [k for k in open_kinds if new.get(k) == "send"]
    still_open = [k for k in open_kinds if k not in decisions]
    events = []

    if still_open:
        _record_alert_decisions(conv_id, new, note)
        logger.info("User decided %s; still open: %s", new, still_open)
        if newly_overridden:
            events.append(build_convener_text_event(f"OK, overriding {_alerts_phrase(newly_overridden)}."))
        if newly_sent:
            events.append(build_convener_text_event(
                f"OK, {_alerts_phrase(newly_sent)} will go to the Menu Designer."))
        still_count = sum(1 for k in pending["kinds"] if k in still_open)
        events.append(build_convener_text_event(_alert_prompt_text(still_open, still_count)))
        return events

    _clear_pending_alerts(conv_id)
    notes = [*pending.get("notes", []), *([note] if note else [])]
    sent = [k for k in all_kinds if decisions.get(k) == "send"]
    paused = _get_paused_round(conv_id)

    if not sent:
        phrase = _alerts_phrase(newly_overridden)
        logger.info("User overrode %s", phrase)
        events.append(build_convener_text_event(f"OK, overriding {phrase} -- the menu stays as it is."))
        if paused and paused.get("awaiting_user"):
            # back to the round-robin pause the alert interrupted
            next_key = paused["remaining"][0] if paused["remaining"] else None
            events.append(build_convener_text_event(_pause_prompt_text(paused.get("last_key"), next_key)))
        return events

    if newly_overridden:
        events.append(build_convener_text_event(f"OK, overriding {_alerts_phrase(newly_overridden)}."))
    if "menu_designer" not in _invited_agent_keys_from_conversants(conversant_records):
        return [*events,
                build_convener_text_event("The Menu Designer isn't on the floor, so the menu can't be revised.")]

    phrase = _alerts_phrase(sent)
    logger.info("User sent %s to the Menu Designer", phrase)
    question = pending.get("question") or text
    max_words = pending.get("max_words") or MAX_RESPONSE_WORDS
    sent_alerts = [a for a, k in zip(pending["alerts"], pending["kinds"]) if k in sent]
    revision = _alert_revision_text(question, _last_menu(conv_id), sent_alerts, " ".join(notes))
    events.append(build_convener_text_event(f"Sending {phrase} to the Menu Designer to revise the menu."))
    if routing_mode == "round_robin":
        # The revision is a turn in the round: the Menu Designer's revised
        # menu gets a feedback pause like any answer, then the round goes on.
        state = paused or {"question": question, "max_words": max_words, "remaining": [], "feedback": []}
        state["feedback"].append(f"fix {phrase} (sent to the Menu Designer)")
        return [*events, *_give_turn("menu_designer", revision, conversant_records, conv_id, state)]
    handoff = _handoff_event("menu_designer", revision, max_words, conversant_records)
    return [*events, *_revoke_other_granted_specialists("menu_designer", conversant_records),
            handoff, *_turn_events("menu_designer", conversant_records)]


def _dialog_text(dialog) -> str:
    """The text feature of a dialog event, whether it arrived as openfloor
    objects or plain dicts."""
    features = _field(dialog, "features", {}) or {}
    text_feature = _field(features, "text", None)
    tokens = _field(text_feature, "tokens", []) or []
    return " ".join(str(_field(t, "value", t) if not isinstance(t, str) else t) for t in tokens).strip()


def _decide_delegated_utterance(event, conversation) -> list:
    params = getattr(event, "parameters", None) or {}
    dialog = getattr(event, "dialogEvent", None)
    if dialog is None and hasattr(params, "get"):
        dialog = params.get("dialogEvent")
    speaker_uri = _field(dialog, "speakerUri", "") if dialog else ""

    def _param(key, default):
        return params.get(key, default) if hasattr(params, "get") else default

    round_question = (_param("roundQuestion", "") or "").strip()
    round_routing_mode = (_param("roundRoutingMode", "") or "").strip().lower()
    round_max_words = _param("roundMaxWords", 0) or MAX_RESPONSE_WORDS
    round_turn_order = list(_param("roundTurnOrder", []) or [])

    conversant_records = _conversant_records(conversation)
    speaker_kind = _classify_speaker(speaker_uri, conversant_records)
    conv_id = _field(conversation, "id", "") or ""
    if speaker_kind == "guest":
        # A guest (an added agent, or a sentinel explaining an issue after
        # its floor request was granted) has had its say: nothing to route,
        # and its turn is over, so close its floor. An issue it was granted
        # the floor for goes to the user to decide on.
        logger.info("Utterance from guest agent %s; revoking its floor", speaker_uri)
        speaker = _to_for_conversant(speaker_uri, conversant_records)
        events = [RevokeFloorEvent(to=speaker)]
        alert_text = _dialog_text(dialog)
        if alert_text and _take_issue_grant(conv_id, speaker_uri, conversant_records):
            events += _sentinel_alert_events(alert_text, round_question, round_max_words,
                                             conversant_records, conv_id)
        return [*events, *_release_held_prompt(conv_id, speaker)]

    if not round_question:
        return []
    if _is_addressed_to_guest(event, conversant_records):
        logger.info("Utterance addressed to a guest agent; nothing to route")
        return []
    if speaker_kind == "specialist":
        if _agent_key_for_speaker_uri(speaker_uri, conversant_records) == "menu_designer":
            _note_menu(conv_id, _dialog_text(dialog))
        return _decide_for_specialist_reply(
            speaker_uri, round_routing_mode, round_question, round_max_words, round_turn_order, conversant_records,
            conv_id=conv_id, answer_text=_dialog_text(dialog),
            floor_requests=list(_param("pendingFloorRequests", []) or []),
        )
    private_key = _private_specialist_key(event, conversant_records)
    if private_key:
        # The user chose the recipient and kept the question private: no
        # classification, no re-broadcast. Give that specialist the floor
        # and relay the user's OWN utterance to it privately (it heard it
        # while revoked, so it won't have answered yet). Relaying rather
        # than re-asking in the convener's name keeps the user as the
        # speaker, so the specialist's private answer goes back to the user.
        logger.info("Private question for %s; relaying it privately", private_key)
        target = _lookup_target_for_agent(private_key, conversant_records)
        relayed = _user_dialog_event(speaker_uri, round_question, round_max_words)
        return [*_revoke_other_granted_specialists(private_key, conversant_records),
                GrantFloorEvent(to=target),
                UtteranceEvent(dialogEvent=relayed, to=To(speakerUri=target.speakerUri, serviceUrl=target.serviceUrl, private=True))]
    pending_alerts = _pending_alerts(conv_id)
    if pending_alerts is not None:
        decided = _decide_for_user_reply_to_alert(round_question, round_routing_mode, conversant_records,
                                                  conv_id, pending_alerts)
        if decided is not None:
            return decided
    paused = _get_paused_round(conv_id)
    if paused is not None:
        if paused.get("awaiting_user"):
            resumed = _decide_for_user_reply_to_pause(round_question, round_routing_mode, conversant_records, conv_id, paused)
            if resumed is not None:
                return resumed
        else:
            # The user spoke while a specialist was still answering: a new
            # question, which replaces the paused round.
            _clear_paused_round(conv_id)
    return _decide_for_human_utterance(round_question, round_routing_mode, round_max_words, conversant_records)


def _parse_incoming_envelope(json_payload: str):
    first_error = None
    try:
        return Envelope.from_json(json_payload, as_payload=True)
    except Exception as e:
        first_error = e

    try:
        return Envelope.from_json(json_payload)
    except Exception as e:
        raise ValueError(f"{first_error}; fallback parse failed: {e}")


def handle_envelope_json(json_payload: str) -> str:
    try:
        in_envelope = _parse_incoming_envelope(json_payload)
    except Exception as e:
        return json.dumps({"error": f"Invalid envelope: {e}"})

    conv_id = getattr(getattr(in_envelope, "conversation", None), "id", None) or "default"
    events = getattr(in_envelope, "events", []) or []

    out_envelope = Envelope(
        conversation=Conversation(id=conv_id),
        sender=Sender(
            speakerUri=CONVENER_MANIFEST.identification.speakerUri,
            serviceUrl=CONVENER_MANIFEST.identification.serviceUrl
        ),
        schema=Schema(version="1.1.0", url="https://openvoicenetwork.org/schema"),
        events=[]
    )

    for event in events:
        event_type = getattr(event, "eventType", None)
        event_params = getattr(event, "parameters", None) or {}
        # web-floor's spec-literal floor manager (floor_router.py) always
        # attaches roundHistory/roundTurnOrder to events it delegates or
        # courtesy-copies (OFP spec section 2.2's routing table) -- that
        # marker is how this branch stays fully separate from the plain
        # (non-delegated) control-event handling below.
        if "roundHistory" in event_params:
            # Trivial echo-back for delegated control events (approve as
            # given -- convener has no additional opinion on invite/
            # uninvite/grantFloor/revokeFloor beyond what the floor manager
            # already decided to ask about). A requestFloor is judged on its
            # reason (_decide_floor_request); utterances on content
            # (_decide_delegated_utterance).
            if event_type == "requestFloor":
                conversation = getattr(in_envelope, "conversation", None)
                out_envelope.events = _decide_floor_request(event, _conversant_records(conversation),
                                                            conv_id=_field(conversation, "id", "") or "")
            elif event_type in ("invite", "uninvite", "grantFloor", "revokeFloor"):
                out_envelope.events = [event]
            elif event_type == "utterance":
                out_envelope.events = _decide_delegated_utterance(event, getattr(in_envelope, "conversation", None))
            else:
                out_envelope.events = []
            break
        if event_type == "getManifests":
            publish = PublishManifestsEvent(parameters=Parameters({
                "servicingManifests": [CONVENER_MANIFEST],
                "discoveryManifests": []
            }))
            out_envelope.events = [publish]
            break
        if event_type == "invite":
            from openfloor.events import AcceptInviteEvent
            out_envelope.events = [AcceptInviteEvent()]
            break
        # A plain (non-delegated) utterance with no floor manager in front of
        # it has no meaning anymore -- every utterance convener should act on
        # arrives via the "roundHistory" branch above. Nothing left to do.

    if not getattr(out_envelope, "events", None):
        out_envelope.events = []

    return out_envelope.to_json(as_payload=True)


@app.route("/", methods=["POST"])
def handle():
    payload = request.get_data(as_text=True)
    if not payload:
        return Response('{"error":"empty body"}', status=400, mimetype="application/json")
    logger.info("Convener handling POST request")
    try:
        result = handle_envelope_json(payload)
        logger.info("Convener generated response")
        return Response(result, status=200, mimetype="application/json")
    except Exception as e:
        logger.error(f"Convener error: {e}", exc_info=True)
        return Response(json.dumps({"error": str(e)}), status=500, mimetype="application/json")


@app.route("/health", methods=["GET"])
def health():
    # convener holds no conversant/floor state of its own -- that's
    # web-floor's floor manager's job (GET /api/floor/state on the gateway
    # reports live conversants). This just confirms the service is up.
    return {
        "status": "ok",
        "agent": "Cafeteria Ops Convener",
        "agents": list(AGENTS.keys()),
    }


@app.route("/manifest", methods=["POST"])
def manifest():
    return jsonify(CONVENER_MANIFEST.__json__())


def main() -> None:
    port = int(os.getenv("PORT", "8300"))
    logger.info(f"Starting Cafeteria Ops Convener on port {port}")
    logger.info("Specialist agents expected at ports 8301-8310")
    app.run(host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
