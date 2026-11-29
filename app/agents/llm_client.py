"""Unified async LLM client supporting Groq, xAI Grok, OpenAI/Azure, Ollama, and Offline fallback."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from app.config import settings
from app.core.telemetry import Timer, telemetry


@dataclass
class LLMResponse:
    """Normalized LLM completion response."""

    content: str
    provider: str
    model: str
    tokens_estimated: int
    used_fallback: bool = False


class UnifiedLLMClient:
    """Async OpenAI-compatible client with automatic offline deterministic fallback."""

    def _resolve_endpoint(self, model_override: str | None = None) -> tuple[str, str, str]:
        provider = settings.llm_provider
        if provider == "xai":
            base = settings.llm_base_url if "x.ai" in settings.llm_base_url else "https://api.x.ai/v1"
            model = model_override or settings.llm_model or "grok-2-latest"
        elif provider == "ollama":
            base = settings.llm_base_url if "11434" in settings.llm_base_url else "http://localhost:11434/v1"
            model = model_override or settings.llm_model or "llama3.2"
        elif provider == "openai":
            base = settings.llm_base_url if "openai.com" in settings.llm_base_url else "https://api.openai.com/v1"
            model = model_override or settings.llm_model or "gpt-4o-mini"
        else:
            base = settings.llm_base_url or "https://api.groq.com/openai/v1"
            model = model_override or settings.llm_model or "llama-3.3-70b-versatile"
        return provider, base.rstrip("/"), model

    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        fallback_summary: str,
        temperature: float = 0.2,
        max_tokens: int = 320,
        model_override: str | None = None,
    ) -> LLMResponse:
        """Call configured LLM endpoint or return deterministic grounded fallback."""
        provider, base_url, model = self._resolve_endpoint(model_override=model_override)
        if not settings.is_live_llm_enabled:
            tokens = max(1, (len(system_prompt) + len(user_prompt) + len(fallback_summary)) // 4)
            return LLMResponse(
                content=fallback_summary,
                provider="offline-deterministic",
                model="polaris-rule-synth-v1",
                tokens_estimated=tokens,
                used_fallback=True,
            )

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if settings.llm_api_key:
            headers["Authorization"] = f"Bearer {settings.llm_api_key}"

        payload: dict[str, Any] = {
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }

        with Timer() as timer:
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    resp = await client.post(f"{base_url}/chat/completions", headers=headers, json=payload)
                    resp.raise_for_status()
                    data = resp.json()
                text = data["choices"][0]["message"]["content"].strip()
                usage = data.get("usage", {})
                tokens = int(usage.get("total_tokens") or (len(text) // 4))
                telemetry.record_tool(f"llm:{provider}", timer.elapsed_ms)
                return LLMResponse(
                    content=text,
                    provider=provider,
                    model=model,
                    tokens_estimated=tokens,
                    used_fallback=False,
                )
            except Exception:
                telemetry.record_tool(f"llm:{provider}", timer.elapsed_ms, status="fallback")
                tokens = max(1, len(fallback_summary) // 4)
                return LLMResponse(
                    content=fallback_summary,
                    provider=f"{provider}-fallback",
                    model=model,
                    tokens_estimated=tokens,
                    used_fallback=True,
                )


llm_client = UnifiedLLMClient()
