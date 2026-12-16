import os
import json
import ast
from pathlib import Path
import logging
from logging.handlers import RotatingFileHandler

import openai
from openai import OpenAI
from dotenv import load_dotenv

_preexisting_openai_api_key = os.environ.get("OPENAI_API_KEY")
load_dotenv(dotenv_path=Path(__file__).parent / ".env", override=True)
if _preexisting_openai_api_key is None:
    os.environ.pop("OPENAI_API_KEY", None)
else:
    os.environ["OPENAI_API_KEY"] = _preexisting_openai_api_key


# Configure Logging. The log file rolls over at about 1 MB and keeps two old
# copies, so it can't fill the disk. It records the length of each utterance,
# not its text.
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        RotatingFileHandler("pipeline.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8"),
        logging.StreamHandler()
    ]
)

# Longer utterances are cut to this many characters before they go to the model.
MAX_UTTERANCE_CHARS = int(os.environ.get("VERITY_MAX_UTTERANCE_CHARS", 2000))
# Prevent httpx/openai from logging request headers (which include the API key)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("openai").setLevel(logging.WARNING)

OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen2.5:14b")
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434")
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "auto").strip().lower()

_logger = logging.getLogger(__name__)


def _ollama_base_url() -> str:
    base_url = OLLAMA_HOST.rstrip("/")
    if not base_url.endswith("/v1"):
        base_url = f"{base_url}/v1"
    return base_url


def _llm_targets() -> list[tuple[str, OpenAI, str]]:
    targets: list[tuple[str, OpenAI, str]] = []
    api_key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    if LLM_PROVIDER in {"auto", "ollama"}:
        targets.append((
            "ollama",
            OpenAI(base_url=_ollama_base_url(), api_key=(os.environ.get("OLLAMA_API_KEY") or "ollama")),
            OLLAMA_MODEL,
        ))
    if api_key and LLM_PROVIDER in {"auto", "openai", "ollama"}:
        targets.append(("openai", OpenAI(api_key=api_key), OPENAI_MODEL))
    return targets


###############################################################################
# 1. LLM Configuration
###############################################################################
model_configs = {
    "Checker": {
        "model": OPENAI_MODEL,
        "temperature": 0.0,
        "max_tokens": 150,
    }
}

###############################################################################
# 2. Classes for Agents
###############################################################################
class LLMIntegrationAgent:
    def __init__(self, name, model_config, system_message):
        self.name = name
        self.model_config = model_config
        self.system_message = system_message

    def generate_reply(self, user_message):
        """Calls the LLM API to generate a reply, trying Ollama first then OpenAI."""
        messages = [
            {"role": "system", "content": self.system_message},
            {"role": "user", "content": user_message}
        ]
        last_error = None
        for provider, llm_client, model in _llm_targets():
            try:
                response = llm_client.chat.completions.create(
                    model=model,
                    messages=messages,
                    temperature=self.model_config.get("temperature", 0.0),
                    max_tokens=self.model_config.get("max_tokens", 200)
                )
                reply = response.choices[0].message.content.strip()
                _logger.info("LLM provider=%s model=%s agent=%s", provider, model, self.name)
                return reply
            except Exception as e:
                last_error = e
                _logger.warning("%s request failed for %s: %s", provider, self.name, e)
        _logger.error("No LLM provider succeeded for %s: %s", self.name, last_error)
        return None

# Define agents 

reviewer_agent = LLMIntegrationAgent(
    name="Reviewer",
    model_config=model_configs["Checker"],
    system_message=(
        "Review the input utterance and determine if it can be factual or if factuality doesn't apply. "
        "Factuality doesn't apply to utterances that are unknowable, subjective, opinions, questions, "
        "commands or assertions about the future. If factuality applies, describe any reasons that the "
        "utterance is not factual. However, if factuality does not apply, but the utterance contains a "
        "false presupposition, identify and explain that presupposition. Include explicit disclaimers "
        "wherever content is speculative or fictional to ensure users are aware of its nature. Include "
        "as a Python dict: 'applicable' (yes if factuality applies and no if it doesn't) 'decision' "
        "(whether the utterance is factual or not factual), 'factual_likelihood' (how likely the "
        "utterance is to be factual on a scale of 0 to 1, where 0 is certainly not factual and 1 is "
        "certainly factual), 'explanation' (description of the decision), max 75 words."
    )
)


###############################################################################
# Interactive Execution
###############################################################################


def _fallback(error: str) -> str:
    """A reply as a Python dict string that ast.literal_eval can parse. The
    'error' key tells the agent that the statement was not actually checked."""
    return str({
        'applicable': 'no',
        'decision': 'unknown',
        'factual_likelihood': 0.5,
        'explanation': 'Unable to process utterance at this time.',
        'error': error,
    })


def interactive_process(utterance):
    utterance = str(utterance or "")
    if len(utterance) > MAX_UTTERANCE_CHARS:
        _logger.info("Utterance cut from %d to %d characters", len(utterance), MAX_UTTERANCE_CHARS)
        utterance = utterance[:MAX_UTTERANCE_CHARS]

    try:
        review_response = reviewer_agent.generate_reply(utterance)
        if review_response is None:
            _logger.error("No model reply for an utterance of %d characters", len(utterance))
            return _fallback('llm_unavailable')

        # Verify the response can be parsed
        try:
            if isinstance(ast.literal_eval(review_response), dict):
                return review_response
        except (ValueError, SyntaxError):
            pass
        _logger.error("Model reply was not a dict (%d characters)", len(review_response))
        return _fallback('bad_reply')

    except Exception as e:
        _logger.error("Error processing utterance: %s", type(e).__name__)
        return _fallback('internal')

