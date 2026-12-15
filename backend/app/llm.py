"""LLM + embedding gateway. Every call goes through FinOpsLedger.

LLM_MODE=live    -> Google Gemini (google-genai) / OpenAI embeddings.
LLM_MODE=fixture -> the caller's deterministic fallback function produces the
                    output; tokens are estimated and logged under "fixture/<model>"
                    so fixture spend is never confused with real spend.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
from typing import Any, Callable

import httpx
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential_jitter

from app.config import get_settings
from app.finops import FinOpsLedger, Usage, estimate_tokens

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _is_quota(exc: BaseException) -> bool:
    return (getattr(exc, "code", None) or getattr(exc, "status_code", None)) == 429


def _retry_wait(retry_state) -> float:
    """Quota errors (429) are per-minute windows: wait for the window to roll over, not 1-20 s."""
    exc = retry_state.outcome.exception() if retry_state.outcome else None
    n = retry_state.attempt_number
    if exc is not None and _is_quota(exc):
        m = re.search(r"retry(?:Delay| in)['\"]?[:\s]*['\"]?(\d+(?:\.\d+)?)s", str(exc))
        return min(90.0, float(m.group(1)) + 2 if m else 20.0 * n)
    return min(20.0, 2.0 ** n)


class _RateLimiter:
    """Sliding-window requests-per-minute cap, shared by all gateways in this process."""
    def __init__(self):
        self.times: list[float] = []
        self.lock = asyncio.Lock()

    async def wait(self, rpm: int) -> None:
        if rpm <= 0:
            return
        async with self.lock:
            while True:
                now = time.monotonic()
                self.times = [t for t in self.times if now - t < 60]
                if len(self.times) < rpm:
                    self.times.append(now)
                    return
                await asyncio.sleep(60 - (now - self.times[0]) + 0.05)


_RATE: dict[int, _RateLimiter] = {}  # per event loop (Celery tasks each run their own loop)


def _limiter() -> _RateLimiter:
    loop = id(asyncio.get_running_loop())
    if loop not in _RATE:
        _RATE.clear()
        _RATE[loop] = _RateLimiter()
    return _RATE[loop]


def _retryable(exc: BaseException) -> bool:
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if isinstance(exc, (httpx.TransportError, httpx.TimeoutException, asyncio.TimeoutError, TimeoutError)):
        return True
    return code in (408, 429, 500, 502, 503, 504)


class LLMGateway:
    def __init__(self, ledger: FinOpsLedger):
        self.s = get_settings()
        self.ledger = ledger
        self.sem = asyncio.Semaphore(self.s.LLM_CONCURRENCY)
        self._client = None
        if self.s.LLM_MODE == "live":
            from google import genai
            from google.genai import types
            # Hard per-request timeout (ms) so a stalled response can't hang a run for an hour;
            # timeouts are retried by the AsyncRetrying loops below.
            self._client = genai.Client(api_key=self.s.GEMINI_API_KEY.get_secret_value(),
                                        http_options=types.HttpOptions(timeout=self.s.LLM_TIMEOUT_S * 1000))

    @property
    def live(self) -> bool:
        return self.s.LLM_MODE == "live"

    # ------------------------------------------------------------ generation
    async def generate_json(self, *, sub_layer: str, model: str, system: str, prompt: str,
                            schema: dict | None, fixture: Callable[[], Any],
                            temperature: float | None = None, thinking: str | None = None,
                            images: list[tuple[bytes, str]] | None = None) -> Any:
        if not self.live:
            out = fixture()
            await self.ledger.log_call(sub_layer, f"fixture/{model}", Usage(
                uncached_in=estimate_tokens(system + prompt), cached_in=0,
                output=estimate_tokens(json.dumps(out)), latency_ms=0))
            return out

        from google.genai import types
        extra: dict[str, Any] = {}
        if model.startswith("gemini-3"):
            # Gemini 3.x: keep temperature at default (Google guidance); control depth with thinking_level.
            level = thinking or (self.s.PRO_THINKING if model == self.s.PRO_MODEL else self.s.FLASH_THINKING)
            extra["thinking_config"] = types.ThinkingConfig(thinking_level=level.upper())
        elif temperature is not None:
            extra["temperature"] = temperature
        cfg = types.GenerateContentConfig(
            system_instruction=system, response_mime_type="application/json",
            **({"response_json_schema": schema} if schema else {}), **extra,
        )
        contents: Any = prompt
        if images:
            contents = [types.Part.from_bytes(data=b, mime_type=mt) for b, mt in images] + [prompt]
        async with self.sem:
            t0 = time.perf_counter()
            async for attempt in AsyncRetrying(stop=stop_after_attempt(6), reraise=True, wait=_retry_wait,
                                               retry=retry_if_exception(_retryable)):
                with attempt:
                    await _limiter().wait(self.s.LLM_RPM)
                    resp = await self._client.aio.models.generate_content(model=model, contents=contents, config=cfg)
            latency = int((time.perf_counter() - t0) * 1000)
        um = resp.usage_metadata
        prompt_tok = (um.prompt_token_count or 0) if um else estimate_tokens(system + prompt)
        cached = (um.cached_content_token_count or 0) if um else 0
        out_tok = ((um.candidates_token_count or 0) + (um.thoughts_token_count or 0)) if um else estimate_tokens(resp.text or "")
        await self.ledger.log_call(sub_layer, model, Usage(prompt_tok - cached, cached, out_tok, latency))
        return json.loads(resp.text)

    # ------------------------------------------------------------ embeddings
    async def embed(self, *, sub_layer: str, texts: list[str]) -> list[list[float]]:
        model, dim = self.s.EMBEDDING_MODEL, self.s.EMBEDDING_DIM
        if not texts:
            return []
        tok = sum(estimate_tokens(t) for t in texts)
        if not self.live:
            await self.ledger.log_call(sub_layer, f"fixture/{model}", Usage(tok, 0, 0, 0))
            return [hashing_embedding(t, dim) for t in texts]

        t0 = time.perf_counter()
        vectors: list[list[float]] = []
        if model.startswith("text-embedding-3"):
            if not self.s.OPENAI_API_KEY:
                raise RuntimeError("EMBEDDING_MODEL=text-embedding-3-* requires OPENAI_API_KEY")
            async with httpx.AsyncClient(timeout=60) as http:
                for i in range(0, len(texts), 100):
                    r = await http.post("https://api.openai.com/v1/embeddings",
                                        headers={"Authorization": f"Bearer {self.s.OPENAI_API_KEY.get_secret_value()}"},
                                        json={"model": model, "input": texts[i:i + 100], "dimensions": dim})
                    r.raise_for_status()
                    body = r.json()
                    vectors += [d["embedding"] for d in body["data"]]
                    tok = body.get("usage", {}).get("prompt_tokens", tok)
        else:
            from google.genai import types
            cfg = types.EmbedContentConfig(output_dimensionality=dim, task_type="SEMANTIC_SIMILARITY")
            async with self.sem:
                for i in range(0, len(texts), 100):
                    async for attempt in AsyncRetrying(stop=stop_after_attempt(4), reraise=True,
                                                       wait=wait_exponential_jitter(1, 20),
                                                       retry=retry_if_exception(_retryable)):
                        with attempt:
                            resp = await self._client.aio.models.embed_content(
                                model=model, contents=texts[i:i + 100], config=cfg)
                    # Truncated (MRL) Gemini embeddings must be re-normalized.
                    vectors += [l2_normalize(list(e.values)) for e in resp.embeddings]
        await self.ledger.log_call(sub_layer, model, Usage(tok, 0, 0, int((time.perf_counter() - t0) * 1000)))
        return vectors


# ---------------------------------------------------------------- utilities
def l2_normalize(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def _stem(tok: str) -> str:
    for suf in ("ers", "ing", "es", "s"):
        if len(tok) > len(suf) + 3 and tok.endswith(suf):
            return tok[: -len(suf)]
    return tok


def hashing_embedding(text_: str, dim: int) -> list[float]:
    """Deterministic bag-of-words + bigram hashing embedding (fixture mode only)."""
    toks = [_stem(t) for t in _TOKEN_RE.findall(text_.lower())]
    feats = toks + [a + "_" + b for a, b in zip(toks, toks[1:])]
    v = [0.0] * dim
    for f in feats:
        h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "big")
        v[h % dim] += 1.0 if (h >> 63) & 1 else -1.0
    return l2_normalize(v)


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))  # inputs are unit vectors
