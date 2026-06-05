"""Provider-agnostic LLM client.

The codebase never imports a vendor SDK directly. All vendor-specific code
lives behind the :class:`LLMClient` Protocol, which exposes two methods:
``generate(prompt, *, temperature, max_tokens)`` and ``classify(prompt, labels)``.
Concrete adapters wrap specific SDKs (Gemini, Claude, OpenAI, Stub). Each
adapter imports its SDK **lazily inside __init__** so installing only one
provider's SDK doesn't break startup.

The factory :func:`get_client` reads the ``LLM_PROVIDER`` env var and returns
the right adapter. If ``LLM_PROVIDER=auto`` (the default), the factory tries
each provider in turn and picks the first one whose API key is set; if none
are set it falls back to :class:`StubAdapter`. This makes ``git clone &&
pip install && python engine.py`` work with zero credentials.

Provider extension
------------------
Adding a new provider is a 15-line adapter — see ``README.md`` for the worked
GrokAdapter example (also reachable via :class:`OpenAIAdapter` by setting
``OPENAI_BASE_URL=https://api.x.ai/v1``).
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Callable, Protocol

from modules.exceptions import GenerationError

logger = logging.getLogger(__name__)


# ---------- Protocol ----------

class LLMClient(Protocol):
    """Provider-agnostic LLM interface. All adapters implement this."""

    name: str

    def generate(
        self,
        prompt: str,
        *,
        temperature: float = 0.7,
        max_tokens: int = 150,
    ) -> str:
        """Generate text from ``prompt``. Returns stripped completion."""
        ...

    def classify(self, prompt: str, labels: list[str]) -> str:
        """Classify ``prompt`` into one of ``labels``. Returns the chosen label."""
        ...


# ---------- shared utilities ----------

def _retry_with_backoff(
    fn: Callable[[], str],
    *,
    retries: int = 3,
    base_delay: float = 1.0,
) -> str:
    """Exponential backoff for transient LLM errors.

    Re-raises wrapped as :class:`GenerationError` if all attempts fail.
    """
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 — vendor errors are heterogeneous
            last_exc = e
            if attempt == retries - 1:
                break
            delay = base_delay * (2 ** attempt)
            logger.warning(
                "LLM call failed (attempt %d/%d): %s. Retrying in %.1fs",
                attempt + 1,
                retries,
                e,
                delay,
            )
            time.sleep(delay)
    raise GenerationError(
        f"LLM call failed after {retries} attempts: {last_exc}"
    ) from last_exc


def _classify_via_generate(
    client: "LLMClient",
    prompt: str,
    labels: list[str],
) -> str:
    """Shared classify-via-generate pattern: ask the model to emit a label only."""
    instruction = (
        f"{prompt}\n\n"
        "Respond with exactly one of these labels — no punctuation, no extra words: "
        f"{', '.join(labels)}"
    )
    result = client.generate(instruction, temperature=0.0, max_tokens=20)
    cleaned = result.strip().lower().rstrip(".")
    for label in labels:
        if cleaned == label.lower() or label.lower() in cleaned:
            return label
    return labels[0]  # safe default if the model emitted something unexpected


# ---------- Gemini ----------

class GeminiAdapter:
    """Google Gemini via google-generativeai."""

    name = "gemini"

    def __init__(self) -> None:
        try:
            import google.generativeai as genai
        except ImportError as e:
            raise GenerationError(
                "google-generativeai is not installed. Run: pip install -r requirements.txt"
            ) from e
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            raise GenerationError("GEMINI_API_KEY is not set.")
        genai.configure(api_key=api_key)
        model_name = os.getenv("GEMINI_MODEL", "gemini-1.5-flash").strip()
        self._model = genai.GenerativeModel(model_name)
        self._model_name = model_name
        logger.info("GeminiAdapter active — model=%s", model_name)

    def generate(self, prompt, *, temperature=0.7, max_tokens=150):
        import google.generativeai as genai

        def call() -> str:
            response = self._model.generate_content(
                prompt,
                generation_config=genai.GenerationConfig(
                    temperature=temperature,
                    max_output_tokens=max_tokens,
                ),
            )
            return (response.text or "").strip()

        return _retry_with_backoff(call)

    def classify(self, prompt, labels):
        return _classify_via_generate(self, prompt, labels)


# ---------- Claude ----------

class ClaudeAdapter:
    """Anthropic Claude via the anthropic SDK."""

    name = "claude"

    def __init__(self) -> None:
        try:
            from anthropic import Anthropic
        except ImportError as e:
            raise GenerationError(
                "anthropic is not installed. Run: pip install -r requirements.txt"
            ) from e
        api_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
        if not api_key:
            raise GenerationError("ANTHROPIC_API_KEY is not set.")
        self._client = Anthropic(api_key=api_key)
        self._model = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6").strip()
        logger.info("ClaudeAdapter active — model=%s", self._model)

    def generate(self, prompt, *, temperature=0.7, max_tokens=150):
        def call() -> str:
            response = self._client.messages.create(
                model=self._model,
                max_tokens=max_tokens,
                temperature=temperature,
                messages=[{"role": "user", "content": prompt}],
            )
            if not response.content:
                return ""
            return response.content[0].text.strip()

        return _retry_with_backoff(call)

    def classify(self, prompt, labels):
        return _classify_via_generate(self, prompt, labels)


# ---------- OpenAI (and OpenAI-compatible: Grok, DeepSeek, Together, local Ollama) ----------

class OpenAIAdapter:
    """OpenAI via the openai SDK.

    Honors ``OPENAI_BASE_URL`` and ``OPENAI_MODEL`` env vars so the same adapter
    transparently works against any OpenAI-compatible endpoint — xAI/Grok
    (``https://api.x.ai/v1``), DeepSeek (``https://api.deepseek.com/v1``),
    Together, Mistral's compat endpoint, or a local Ollama instance at
    ``http://localhost:11434/v1``.
    """

    name = "openai"

    def __init__(self) -> None:
        try:
            from openai import OpenAI
        except ImportError as e:
            raise GenerationError(
                "openai is not installed. Run: pip install -r requirements.txt"
            ) from e
        api_key = os.getenv("OPENAI_API_KEY", "").strip()
        if not api_key:
            raise GenerationError(
                "OPENAI_API_KEY is not set. "
                "(For xAI/Grok, DeepSeek, etc., set OPENAI_API_KEY to that provider's key.)"
            )
        base_url = os.getenv("OPENAI_BASE_URL", "").strip() or None
        if base_url:
            self._client = OpenAI(api_key=api_key, base_url=base_url)
        else:
            self._client = OpenAI(api_key=api_key)
        self._model = os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip()
        self._base_url = base_url
        logger.info(
            "OpenAIAdapter active — model=%s base_url=%s",
            self._model,
            base_url or "api.openai.com (default)",
        )

    def generate(self, prompt, *, temperature=0.7, max_tokens=150):
        def call() -> str:
            response = self._client.chat.completions.create(
                model=self._model,
                messages=[{"role": "user", "content": prompt}],
                temperature=temperature,
                max_tokens=max_tokens,
            )
            content = response.choices[0].message.content
            return (content or "").strip()

        return _retry_with_backoff(call)

    def classify(self, prompt, labels):
        return _classify_via_generate(self, prompt, labels)


# ---------- Stub (offline fallback, no credentials needed) ----------

class StubAdapter:
    """Deterministic offline responder. No network, no SDK required.

    Used when ``LLM_PROVIDER=stub`` or when ``LLM_PROVIDER=auto`` and no
    provider API key is set. Generates plausible coordinator responses based on
    keywords in the prompt so the demo flows end-to-end with zero credentials.
    Every response is prefixed with ``[STUB MODE]`` so it's obvious which path
    is active.
    """

    name = "stub"

    def __init__(self) -> None:
        logger.warning(
            "[STUB MODE] StubAdapter active — no LLM provider configured. "
            "Set GEMINI_API_KEY, ANTHROPIC_API_KEY, or OPENAI_API_KEY for real generation."
        )

    def generate(self, prompt, *, temperature=0.7, max_tokens=150):
        """Return a deterministic plausible coordinator response."""
        p = prompt.lower()

        # Heuristic: match on common lead question patterns
        if any(k in p for k in ("cost", "fee", "price", "how much", "kitna", "kitne", "shulk")):
            return (
                "[STUB MODE] Great question! Our coordinator will share the full details "
                "when they call — they can tailor the right option for you. 🙏"
            )
        if any(k in p for k in ("time", "schedule", "when", "kab", "session", "timing")):
            return (
                "[STUB MODE] Our coordinator will go over the schedule and answer all "
                "timing questions during the call. They'll be in touch soon!"
            )
        if any(k in p for k in ("online", "in-person", "in person", "offline", "venue", "where")):
            return (
                "[STUB MODE] We have both online and in-person options — the coordinator "
                "will explain what fits you best when they call."
            )
        if any(k in p for k in ("happiness", "sky", "sahaj", "program")):
            return (
                "[STUB MODE] So glad you're interested! Our coordinator will share "
                "everything about the program when they reach out shortly."
            )
        # Default warm acknowledgement
        return (
            "[STUB MODE] Thank you for asking! Our coordinator will reach out shortly "
            "to walk you through everything. Looking forward to connecting!"
        )

    def classify(self, prompt, labels):
        """Deterministic default — pick the first label."""
        return labels[0]


# ---------- Factory ----------

_PROVIDER_ADAPTERS: dict[str, type] = {
    "gemini": GeminiAdapter,
    "claude": ClaudeAdapter,
    "openai": OpenAIAdapter,
    "stub": StubAdapter,
}

# Order in which `auto` mode tries providers (first with a key wins).
_AUTO_ORDER: tuple[str, ...] = ("gemini", "claude", "openai")

_client_cache: dict[str, Any] = {"client": None, "provider": None}


def _try_create(provider: str) -> LLMClient | None:
    """Try to instantiate an adapter; return None if its key/SDK is missing."""
    adapter_cls = _PROVIDER_ADAPTERS.get(provider)
    if adapter_cls is None:
        return None
    try:
        return adapter_cls()
    except GenerationError as e:
        logger.debug("Skipping provider %s during auto-detect: %s", provider, e)
        return None


def get_client() -> LLMClient:
    """Return the active LLM client. Memoized per process.

    Resolution order:
      - If ``LLM_PROVIDER=auto`` (default): try gemini → claude → openai; first
        with an API key wins. If none, fall back to StubAdapter.
      - Otherwise: instantiate the named provider directly. Raises
        :class:`GenerationError` if that provider's SDK or key is missing.
    """
    from config import get_llm_provider

    if _client_cache["client"] is not None:
        return _client_cache["client"]

    provider = get_llm_provider()

    if provider == "auto":
        for candidate in _AUTO_ORDER:
            client = _try_create(candidate)
            if client is not None:
                logger.info("LLM_PROVIDER=auto resolved to: %s", candidate)
                _client_cache["client"] = client
                _client_cache["provider"] = candidate
                return client
        # All API keys absent — fall back to stub for zero-credential demo runs.
        stub = StubAdapter()
        _client_cache["client"] = stub
        _client_cache["provider"] = "stub"
        return stub

    adapter_cls = _PROVIDER_ADAPTERS.get(provider)
    if adapter_cls is None:
        raise GenerationError(f"Unknown LLM_PROVIDER: {provider!r}")
    client = adapter_cls()
    _client_cache["client"] = client
    _client_cache["provider"] = provider
    return client


def active_provider() -> str | None:
    """Name of the currently-cached provider, or None if get_client() hasn't run."""
    return _client_cache.get("provider")


def reset_client() -> None:
    """Drop the cached client. Next get_client() call will re-instantiate."""
    _client_cache["client"] = None
    _client_cache["provider"] = None
