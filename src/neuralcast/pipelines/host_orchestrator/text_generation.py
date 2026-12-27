"""Gemini text-generation boundary for AI host scripts."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from neuralcast.services.ai_client import get_gemini_client

from .config import LOGGER

DEFAULT_HOST_THINKING_LEVEL = "LOW"
DEFAULT_HOST_GEMINI_TEXT_MODEL = "gemini-helium"
LIGHTWEIGHT_HOST_GEMINI_TEXT_MODEL = "gemini-3.5-flash-lite"
SPONTANEITY_GEMINI_TEXT_MODEL = DEFAULT_HOST_GEMINI_TEXT_MODEL
FALLBACK_GEMINI_TEXT_MODEL = DEFAULT_HOST_GEMINI_TEXT_MODEL
HOST_GEMINI_TIMEOUT_MS = 60_000
_FALLBACK_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_FALLBACK_STATUS_NAMES = frozenset(
    {"DEADLINE_EXCEEDED", "UNAVAILABLE", "INTERNAL", "RESOURCE_EXHAUSTED"}
)


def _should_fallback_model(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code in _FALLBACK_STATUS_CODES
    status = str(getattr(exc, "status", "") or "").upper()
    if status in _FALLBACK_STATUS_NAMES:
        return True
    name = type(exc).__name__.lower()
    return "timeout" in name or name == "servererror"


def _build_generate_content_config(
    types: Any,
    *,
    model: str,
    system_prompt: str,
    temperature: float,
    top_p: float,
    with_search: bool,
    thinking_level: Optional[str],
    timeout_ms: Optional[int],
) -> Any:
    config_kwargs: Dict[str, Any] = {
        "system_instruction": system_prompt,
        # Google Search is server-side grounding, not a Python callable tool.
        "automatic_function_calling": types.AutomaticFunctionCallingConfig(
            disable=True
        ),
    }
    if timeout_ms is not None:
        config_kwargs["http_options"] = types.HttpOptions(timeout=timeout_ms)
    is_modern_gemini = model.removeprefix("models/").startswith(
        ("gemini-3.5-", "gemini-3.8-", "gemini-4-", "gemini-helium")
    )
    if not is_modern_gemini:
        config_kwargs["temperature"] = temperature
        config_kwargs["top_p"] = top_p
    elif thinking_level:
        config_kwargs["thinking_config"] = types.ThinkingConfig(
            thinking_level=thinking_level
        )
    if with_search:
        # Explicit Google Search grounding for research-backed generations.
        grounding_tool = types.Tool(google_search=types.GoogleSearch())
        config_kwargs["tools"] = [grounding_tool]
    return types.GenerateContentConfig(**config_kwargs)


def gemini_generate_text(
    prompt: str,
    system_prompt: str,
    temperature: float,
    top_p: float,
    with_search: bool,
    model: str = DEFAULT_HOST_GEMINI_TEXT_MODEL,
    thinking_level: Optional[str] = DEFAULT_HOST_THINKING_LEVEL,
    timeout_ms: Optional[int] = HOST_GEMINI_TIMEOUT_MS,
    fallback_model: Optional[str] = FALLBACK_GEMINI_TEXT_MODEL,
) -> str:
    client = get_gemini_client()
    try:
        from google.genai import types
    except ImportError as exc:  # pragma: no cover - environment guard
        raise RuntimeError(
            "Gemini client is not installed. Install with: pip install google-genai"
        ) from exc

    def _call_model(target_model: str) -> Any:
        return client.models.generate_content(
            model=target_model,
            contents=prompt,
            config=_build_generate_content_config(
                types,
                model=target_model,
                system_prompt=system_prompt,
                temperature=temperature,
                top_p=top_p,
                with_search=with_search,
                thinking_level=thinking_level,
                timeout_ms=timeout_ms,
            ),
        )

    try:
        response = _call_model(model)
    except Exception as exc:  # noqa: BLE001
        resolved_fallback = (fallback_model or "").strip()
        same_model = resolved_fallback.removeprefix("models/") == model.removeprefix(
            "models/"
        )
        if not resolved_fallback or same_model or not _should_fallback_model(exc):
            raise
        LOGGER.warning(
            "[gemini] Primary model %s failed (%s: %s); falling back to %s.",
            model,
            type(exc).__name__,
            exc,
            resolved_fallback,
        )
        response = _call_model(resolved_fallback)
    text = (response.text or "").strip()
    if with_search and text == "NO_SCRIPT":
        try:
            candidates = getattr(response, "candidates", None) or []
            finish_reason = None
            grounding_titles: List[str] = []
            grounding_chunk_count = 0
            if candidates:
                candidate0 = candidates[0]
                finish = getattr(candidate0, "finish_reason", None)
                finish_reason = str(finish) if finish is not None else None
                grounding = getattr(candidate0, "grounding_metadata", None)
                chunks = getattr(grounding, "grounding_chunks", None) or []
                grounding_chunk_count = len(chunks)
                for chunk in chunks[:5]:
                    web = getattr(chunk, "web", None)
                    title = (getattr(web, "title", None) or "").strip() if web else ""
                    if title:
                        grounding_titles.append(title)
            usage = getattr(response, "usage_metadata", None)
            total_tokens = getattr(usage, "total_token_count", None)
            LOGGER.warning(
                "[gemini/search] NO_SCRIPT response_id=%s finish=%s grounding_chunks=%s grounding_titles=%s total_tokens=%s",
                getattr(response, "response_id", None),
                finish_reason,
                grounding_chunk_count,
                grounding_titles,
                total_tokens,
            )
        except Exception:  # noqa: BLE001
            LOGGER.debug("[gemini/search] Failed to summarize grounding metadata for NO_SCRIPT.")
    if not text:
        raise RuntimeError("Gemini returned an empty text response.")
    return text


__all__ = [
    "DEFAULT_HOST_GEMINI_TEXT_MODEL",
    "DEFAULT_HOST_THINKING_LEVEL",
    "FALLBACK_GEMINI_TEXT_MODEL",
    "HOST_GEMINI_TIMEOUT_MS",
    "LIGHTWEIGHT_HOST_GEMINI_TEXT_MODEL",
    "SPONTANEITY_GEMINI_TEXT_MODEL",
    "gemini_generate_text",
]
