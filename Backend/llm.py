"""Gemini wrapper: retry with backoff + jitter, timeouts, token and cost tracking, and model fallback.
Uses the official `google-genai` SDK (package: google-genai, import: from google import genai)."""
import random
import time
from typing import Iterator

from backend import config
from backend.utils import get_logger

log = get_logger("llm")
_client = None
_WORKING: dict[str, str] = {}  # remembers which model name worked, so we do not retry dead names


class LLMError(Exception):
    """Friendly error that is safe to show in the UI. `code` is the HTTP status when known."""

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


try:
    import httpx
    _NET = (httpx.TimeoutException, httpx.TransportError)
except ImportError:  # httpx comes with google-genai, but be safe
    _NET = ()
_clients: dict[int, object] = {}
_COOL: dict[str, float] = {}  # model name -> time (monotonic) until which we skip it


def get_client(timeout_ms: int | None = None):
    """Create a Gemini client (one per timeout value). The key comes only from the environment."""
    if not config.GEMINI_API_KEY:
        raise LLMError("GEMINI_API_KEY is missing. Add it in Render > Environment and redeploy.")
    ms = timeout_ms or config.LLM_TIMEOUT_MS
    if ms not in _clients:
        from google import genai
        from google.genai import types
        _clients[ms] = genai.Client(api_key=config.GEMINI_API_KEY, http_options=types.HttpOptions(timeout=ms))
    return _clients[ms]


def estimate_cost(tokens_in: int, tokens_out: int) -> float:
    """Estimated USD cost. Prices in config are approximate: verify them."""
    return tokens_in / 1e6 * config.PRICE_IN_PER_M + tokens_out / 1e6 * config.PRICE_OUT_PER_M


def _is_retryable(exc: Exception) -> bool:
    return getattr(exc, "code", None) in (429, 500, 503, 504) or isinstance(exc, TimeoutError)


def _friendly(exc: Exception) -> LLMError:
    code = getattr(exc, "code", None)
    log.error("Gemini error: code=%s type=%s", code, type(exc).__name__)
    if code in (401, 403):
        return LLMError("The API key was rejected. Check GEMINI_API_KEY.", code)
    if code == 404:
        return LLMError("The AI model name is not available any more. Set CHAT_MODEL in Render > Environment.", 404)
    if code == 429:
        return LLMError("Free-tier rate limit reached. Wait a minute and try again.", 429)
    if code in (500, 503, 504) or isinstance(exc, (TimeoutError, *_NET)):
        return LLMError("The AI service is busy right now. Please try again in a minute.", code or 503)
    return LLMError("The AI service had a problem. Please try again.", code)


def _call_with_retry(fn):
    """Run fn(); retry rate-limit/server errors with exponential backoff and jitter."""
    from google.genai import errors
    for attempt in range(config.LLM_RETRIES + 1):
        try:
            return fn()
        except (errors.APIError, TimeoutError) as exc:
            if attempt == config.LLM_RETRIES or not _is_retryable(exc):
                raise _friendly(exc) from exc
            wait = min(30, 2 ** attempt) + random.random()
            log.info("LLM retry %d in %.1fs", attempt + 1, wait)
            time.sleep(wait)


def _cfg(system: str | None, json_mode: bool):
    from google.genai import types
    kw = {"system_instruction": system} if system else {}
    if json_mode:
        kw["response_mime_type"] = "application/json"
    return types.GenerateContentConfig(temperature=0.2, **kw)


def _switchable(exc: Exception) -> bool:
    """Errors where trying a different model can help (missing model, quota, overload, timeout)."""
    return getattr(exc, "code", None) in (404, 429, 500, 503, 504) or isinstance(exc, (TimeoutError, *_NET))


def _cool(name: str, exc: Exception) -> None:
    """Skip a failing model for a while so the next requests do not wait on it again."""
    _COOL[name] = time.monotonic() + (3600 if getattr(exc, "code", None) == 404 else 120)


def _chain(model: str | None) -> list[str]:
    """Model names to try, best first. Models that failed recently go to the end."""
    want = model or config.CHAT_MODEL
    names = list(dict.fromkeys([_WORKING.get(want, want), want, *config.MODEL_FALLBACKS]))
    now = time.monotonic()
    ok = [n for n in names if _COOL.get(n, 0) <= now]
    return ok + [n for n in names if n not in ok]


def generate(prompt: str, system: str | None = None, model: str | None = None,
             json_mode: bool = False, timeout_ms: int | None = None) -> tuple[str, int, int]:
    """One-shot call. Returns (text, tokens_in, tokens_out). Moves to the next model on overload/timeout/404/429."""
    from google.genai import errors
    client, start, last = get_client(timeout_ms), time.monotonic(), None
    for name in _chain(model):
        if last and time.monotonic() - start > config.LLM_BUDGET_S:
            break
        try:
            res = client.models.generate_content(model=name, contents=prompt, config=_cfg(system, json_mode))
        except (errors.APIError, TimeoutError, *_NET) as exc:
            if _switchable(exc):
                last = _friendly(exc)
                _cool(name, exc)
                continue
            raise _friendly(exc) from exc
        _WORKING[model or config.CHAT_MODEL] = name
        u = res.usage_metadata
        return (res.text or ""), int(getattr(u, "prompt_token_count", 0) or 0), int(getattr(u, "candidates_token_count", 0) or 0)
    raise last or LLMError("No AI model is available.")


def stream(prompt: str, usage: dict, system: str | None = None, model: str | None = None) -> Iterator[str]:
    """Yield text pieces. Fills `usage` when finished. If a model fails BEFORE the first piece arrives,
    we switch to the next model; after text has started we cannot switch, so we report the error."""
    from google.genai import errors
    client, start, last = get_client(), time.monotonic(), None
    for name in _chain(model):
        if last and time.monotonic() - start > config.LLM_BUDGET_S:
            break
        started = False
        try:
            for part in client.models.generate_content_stream(model=name, contents=prompt, config=_cfg(system, False)):
                started = True
                if part.text:
                    yield part.text
                u = part.usage_metadata
                if u:
                    usage["tokens_in"] = int(getattr(u, "prompt_token_count", 0) or 0)
                    usage["tokens_out"] = int(getattr(u, "candidates_token_count", 0) or 0)
            _WORKING[model or config.CHAT_MODEL] = name
            return
        except (errors.APIError, TimeoutError, *_NET) as exc:
            if not started and _switchable(exc):
                last = _friendly(exc)
                _cool(name, exc)
                continue
            raise _friendly(exc) from exc
    raise last or LLMError("No AI model is available.")
