"""Unified OpenAI-compatible Async LLM Gateway, 4-Role Router, Concurrency Semaphores, and Live SSE Event Bus."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import time
from collections import deque
from pathlib import Path
from typing import Any

import httpx
from openai import (
    APIConnectionError,
    AsyncOpenAI,
    AuthenticationError,
    BadRequestError,
    InternalServerError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
)

from backend.config import (
    NON_CHAT_MODEL_RE,
    USD_TO_CNY_RATE,
    infer_vision_capability,
    lookup_model_pricing,
)
from backend.db import (
    aggregate_project_tokens,
    get_project,
    get_settings,
    record_token_usage,
    update_project_fields,
)
from backend.schemas import AppSettings, ProviderConfig, RoleRouteConfig, TelemetrySnapshot

THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
CJK_CHAR_RE = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")


def _strip_reasoning_markup(raw_text: str) -> str:
    """Remove <think> blocks, including orphan open/close tags emitted by some reasoning proxies."""
    text = THINK_TAG_RE.sub("", raw_text or "")
    close_idx = text.lower().rfind("</think>")
    if close_idx != -1:
        # Orphan closing tag: everything before it is chain-of-thought
        text = text[close_idx + len("</think>") :]
    text = re.sub(r"</?think>", "", text, flags=re.IGNORECASE)
    return text.strip()


def _scan_json_objects(text: str, max_starts: int = 400) -> list[tuple[int, dict[str, Any]]]:
    """Return every top-level JSON object decodable from `text` as (span_length, obj)."""
    decoder = json.JSONDecoder()
    found: list[tuple[int, dict[str, Any]]] = []
    pos = 0
    starts = 0
    while starts < max_starts:
        idx = text.find("{", pos)
        if idx == -1:
            break
        starts += 1
        try:
            obj, end = decoder.raw_decode(text, idx)
        except ValueError:
            pos = idx + 1
            continue
        if isinstance(obj, dict):
            found.append((end - idx, obj))
        pos = max(end, idx + 1)
    return found


def extract_json_payload(raw_text: str) -> dict[str, Any]:
    """Robustly parse a JSON object from LLM output, stripping <think> blocks and markdown code fences.

    Strategy: fenced blocks (last first, allowing trailing commas) -> whole text -> largest decodable
    top-level object (tolerating prose before/after and trailing commas).
    """
    cleaned = _strip_reasoning_markup(raw_text)
    fences = [f.strip() for f in reversed(CODE_FENCE_RE.findall(cleaned)) if f.strip()]

    # 1. Prefer the last valid fenced JSON block (often the final answer after illustrative examples)
    for cand in [*fences, cleaned]:
        for variant in (cand, TRAILING_COMMA_RE.sub(r"\1", cand)):
            try:
                parsed = json.loads(variant)
            except Exception:
                continue
            if isinstance(parsed, dict):
                return parsed
            if isinstance(parsed, list):
                return {"items": parsed}

    # 2. Fallback: scan for top-level JSON objects embedded in surrounding prose
    for cand in [*fences, cleaned]:
        for variant in (cand, TRAILING_COMMA_RE.sub(r"\1", cand)):
            objs = _scan_json_objects(variant)
            if objs:
                # The largest object is the actual answer; small ones are usually inline examples
                return max(objs, key=lambda x: x[0])[1]

    raise ValueError(f"大模型返回内容未能解析为有效 JSON: {cleaned[:200]}")


def repair_truncated_json(raw_text: str) -> dict[str, Any] | None:
    """Salvage the longest valid prefix of a JSON object truncated by max_tokens.

    Cuts back to the last complete element boundary (avoiding half-emitted objects inside arrays)
    and closes every still-open container. Returns None when nothing usable can be recovered.
    """
    text = _strip_reasoning_markup(raw_text)
    m_open_fence = re.search(r"```(?:json)?\s*", text, re.IGNORECASE)
    if m_open_fence:
        text = text[m_open_fence.end() :]
    start = text.find("{")
    if start == -1:
        return None
    body = text[start:]

    stack: list[str] = []
    in_str = False
    escape = False
    clean_cuts: list[tuple[int, str]] = []  # boundaries where every array element is complete
    fallback_cuts: list[tuple[int, str]] = []
    for i, ch in enumerate(body):
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if not stack:
                break
            stack.pop()
            if not stack:
                try:
                    obj = json.loads(body[: i + 1])
                    return obj if isinstance(obj, dict) else None
                except ValueError:
                    return None
            cut = (i + 1, "".join(reversed(stack)))
            # Complete object/array closed at top level or directly inside an array
            if "]" not in stack[:-1]:
                clean_cuts.append(cut)
            else:
                fallback_cuts.append(cut)
        elif ch == "," and stack:
            cut = (i, "".join(reversed(stack)))
            # Only treat comma as a clean cut at top-level dict or between elements of a top-level array
            if len(stack) == 1 or (stack[-1] == "]" and "]" not in stack[:-1]):
                clean_cuts.append(cut)
            else:
                fallback_cuts.append(cut)

    for pool in (clean_cuts, fallback_cuts):
        for end_idx, closers in reversed(pool[-80:]):
            snippet = TRAILING_COMMA_RE.sub(r"\1", body[:end_idx] + closers)
            try:
                obj = json.loads(snippet)
            except ValueError:
                continue
            if isinstance(obj, dict) and obj:
                return obj
    return None


def estimate_text_tokens(text: str) -> int:
    """Rough token estimate for providers that omit `usage`: CJK ≈ 0.75 tok/char, other ≈ 0.25 tok/char."""
    if not text:
        return 0
    cjk = len(CJK_CHAR_RE.findall(text))
    return int(cjk * 0.75 + (len(text) - cjk) / 4) + 1


class ProjectEventBus:
    """In-memory pub/sub SSE hub per project + rolling ETA & live active-call counter."""

    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}
        self._active_calls: dict[str, dict[str, int]] = {}
        self._run_start_ts: dict[str, float] = {}
        self._run_base_completed: dict[str, int] = {}
        self._item_durations: dict[str, deque[float]] = {}

    def subscribe(self, project_id: str) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._subscribers.setdefault(project_id, set()).add(q)
        return q

    def unsubscribe(self, project_id: str, q: asyncio.Queue[dict[str, Any]]) -> None:
        subs = self._subscribers.get(project_id)
        if subs and q in subs:
            subs.remove(q)

    async def emit(self, project_id: str, event_type: str, data: dict[str, Any]) -> None:
        subs = list(self._subscribers.get(project_id, ()))
        payload = {"event": event_type, "data": data}
        for q in subs:
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                try:
                    _ = q.get_nowait()
                    q.put_nowait(payload)
                except Exception:
                    pass

    def mark_run_started(self, project_id: str, base_completed: int = 0) -> None:
        self._run_start_ts[project_id] = time.monotonic()
        self._run_base_completed[project_id] = max(0, int(base_completed))
        self._item_durations[project_id] = deque(maxlen=30)

    def record_item_finished(self, project_id: str, duration_sec: float) -> None:
        self._item_durations.setdefault(project_id, deque(maxlen=30)).append(duration_sec)

    def mark_call_delta(self, project_id: str, role: str, delta: int) -> None:
        role_map = self._active_calls.setdefault(project_id, {})
        role_map[role] = max(0, role_map.get(role, 0) + delta)

    def get_active_calls(self, project_id: str) -> dict[str, int]:
        return dict(self._active_calls.get(project_id, {}))

    async def sync_and_broadcast_telemetry(
        self,
        project_id: str,
        stage: str | None = None,
        stage_label: str | None = None,
        completed_items: int | None = None,
        total_items: int | None = None,
        estimated_plan_tokens: int | None = None,
        estimated_plan_cost: float | None = None,
        estimated_plan_seconds: int | None = None,
    ) -> TelemetrySnapshot:
        proj = get_project(project_id)
        cur = proj.telemetry if proj else TelemetrySnapshot(project_id=project_id)

        if stage is not None:
            cur.stage = stage  # type: ignore[assignment]
        if stage_label is not None:
            cur.stage_label = stage_label
        if completed_items is not None:
            cur.completed_items = completed_items
        if total_items is not None:
            cur.total_items = total_items
        if estimated_plan_tokens is not None:
            cur.estimated_plan_tokens = estimated_plan_tokens
        if estimated_plan_cost is not None:
            cur.estimated_plan_cost = estimated_plan_cost
        if estimated_plan_seconds is not None:
            cur.estimated_plan_seconds = estimated_plan_seconds

        if cur.total_items > 0:
            cur.progress_pct = round(min(100.0, (cur.completed_items / cur.total_items) * 100.0), 1)
        elif cur.stage == "completed":
            cur.progress_pct = 100.0

        start_ts = self._run_start_ts.get(project_id)
        if start_ts and cur.stage in ("planning", "inspecting", "assembling_report"):
            elapsed = max(0.1, time.monotonic() - start_ts)
            cur.elapsed_seconds = round(elapsed, 1)
            if cur.stage == "planning":
                cur.eta_seconds = None
            else:
                remaining = max(0, cur.total_items - cur.completed_items)
                base_done = self._run_base_completed.get(project_id, 0)
                run_done = max(0, cur.completed_items - base_done)
                if run_done >= 1 and remaining > 0:
                    rate = run_done / elapsed  # items per second for THIS run (accurate on recheck!)
                    cur.eta_seconds = max(2, int(remaining / max(rate, 0.02)))
                elif remaining > 0 and cur.estimated_plan_seconds > 0:
                    cur.eta_seconds = max(3, int(cur.estimated_plan_seconds - elapsed))
                else:
                    cur.eta_seconds = 2 if cur.stage == "assembling_report" else 0
        elif cur.stage == "completed":
            cur.eta_seconds = 0

        p_tok, c_tok, total_cost, active_models = aggregate_project_tokens(
            project_id, self.get_active_calls(project_id)
        )
        cur.prompt_tokens = p_tok
        cur.completion_tokens = c_tok
        cur.total_tokens = p_tok + c_tok
        cur.estimated_cost = total_cost
        cur.active_models = active_models

        update_fields: dict[str, Any] = {"telemetry_json": cur.model_dump_json()}
        if stage is not None:
            update_fields["stage"] = stage
        update_project_fields(project_id, **update_fields)
        await self.emit(project_id, "telemetry", cur.model_dump())
        return cur


EVENT_BUS = ProjectEventBus()


class NonRetryableLLMError(RuntimeError):
    """Deterministic LLM failure (truncation / invalid parameter) that must not be retried blindly."""


class LLMGateway:
    """Unified multi-provider OpenAI-compatible client with 4-role routing, concurrency limiting & retries."""

    _MODELS_CACHE_TTL = 300.0
    # Backoff (seconds) before attempt #2, #3 for transient errors (rate limit / timeout / 5xx / bad JSON)
    _RETRY_DELAYS: tuple[float, ...] = (1.2, 3.5)
    _MAX_RETRY_AFTER = 20.0

    @staticmethod
    def _retry_after_seconds(exc: Exception) -> float | None:
        resp = getattr(exc, "response", None)
        headers = getattr(resp, "headers", None)
        if not headers:
            return None
        try:
            val = headers.get("retry-after")
            return float(val) if val is not None else None
        except (TypeError, ValueError):
            return None

    def __init__(self) -> None:
        self._semaphores: dict[tuple[str, int], asyncio.Semaphore] = {}
        self._models_cache: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}
        self._model_caps: dict[str, dict[str, Any]] = {}

    def _get_semaphore(self, role: str, limit: int) -> asyncio.Semaphore:
        eff_limit = max(1, min(32, limit))
        key = (role, eff_limit)
        if key not in self._semaphores:
            self._semaphores[key] = asyncio.Semaphore(eff_limit)
        return self._semaphores[key]

    def resolve_role(
        self, role: str, settings: AppSettings | None = None
    ) -> tuple[ProviderConfig, RoleRouteConfig]:
        cfg = settings or get_settings()
        route = cfg.routes.get(role)
        if not route or not route.enabled:
            raise RuntimeError(f"角色「{role}」未启用（⌘,）")
        if not route.model.strip():
            raise RuntimeError(f"角色「{role}」尚未选择模型（⌘,）")
        prov_map = {p.id: p for p in cfg.providers}
        provider = prov_map.get(route.provider_id)
        if not provider or not provider.enabled:
            raise RuntimeError(f"未找到可用供应商：{route.provider_id}")
        if not provider.base_url.strip():
            raise RuntimeError(f"请先配置「{provider.name}」Base URL（⌘,）")
        if not provider.api_key.strip():
            raise RuntimeError(f"请先配置「{provider.name}」API Key（⌘,）")
        return provider, route

    def has_configured_key(self, role: str = "master") -> bool:
        try:
            self.resolve_role(role)
            return True
        except Exception:
            return False

    async def chat_json(
        self,
        project_id: str,
        role: str,
        system_prompt: str,
        user_prompt: str,
        image_paths: list[Path] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        reasoning_effort: str | None = "low",
        response_json: bool = True,
        required_keys: tuple[str, ...] | None = None,
    ) -> tuple[dict[str, Any], str, int]:
        """Invoke the configured role model and parse JSON output. Returns (parsed_dict, model_name, duration_ms)."""
        provider, route = self.resolve_role(role)
        sem = self._get_semaphore(role, route.concurrency)

        # Build OpenAI messages (multimodal if image_paths provided)
        if image_paths:
            content_parts: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
            for img_path in image_paths[:6]:
                if img_path and img_path.exists():
                    b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
                    content_parts.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                        }
                    )
            messages: list[dict[str, Any]] = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": content_parts},
            ]
        else:
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ]

        model_id = route.model.strip()
        m_lower = model_id.lower()

        # Long structured outputs (planner, 16k tokens) need more wall-clock than short worker verdicts
        call_timeout = float(min(600, max(180, max_tokens // 40)))
        max_attempts = len(self._RETRY_DELAYS) + 1

        async with sem:
            EVENT_BUS.mark_call_delta(project_id, role, +1)
            await EVENT_BUS.sync_and_broadcast_telemetry(project_id)
            last_err: Exception | None = None
            base_messages = messages
            client: Any = None
            try:
                client = AsyncOpenAI(
                    api_key=provider.api_key.strip(),
                    base_url=provider.base_url.strip(),
                    timeout=call_timeout,
                    max_retries=0,
                )
                current_max_tokens = max_tokens
                length_escalated = False
                attempt = 0
                while attempt < max_attempts:
                    raw_content = ""
                    try:
                        caps = self._model_caps.get(model_id, {})
                        eff_max_tokens = current_max_tokens
                        cap_max_out = caps.get("max_output_tokens")
                        if isinstance(cap_max_out, int) and cap_max_out > 0:
                            eff_max_tokens = min(current_max_tokens, cap_max_out)

                        kwargs: dict[str, Any] = {
                            "model": model_id,
                            "messages": messages,
                            "max_tokens": eff_max_tokens,
                        }
                        # Legacy reasoning models reject temperature and response_format
                        is_legacy_reasoning = any(tag in m_lower for tag in ("reasoner", "r1", "o1", "o3", "qwq"))
                        if not is_legacy_reasoning and not caps.get("rejects_temperature"):
                            kwargs["temperature"] = temperature

                        supports_effort = bool(caps.get("supports_effort")) or bool(
                            re.search(r"(deepseek-v4|deepseek-flash|\bo3\b|\bo4-mini\b)", m_lower)
                        )
                        if reasoning_effort and supports_effort and not caps.get("rejects_effort"):
                            kwargs["reasoning_effort"] = reasoning_effort

                        if (
                            response_json
                            and not caps.get("rejects_json_format")
                            and not any(tag in m_lower for tag in ("reasoner", "r1", "qwq"))
                        ):
                            kwargs["response_format"] = {"type": "json_object"}

                        resp = None
                        t0 = time.perf_counter()
                        for _br_try in range(4):
                            t0 = time.perf_counter()
                            try:
                                resp = await client.chat.completions.create(**kwargs)
                                break
                            except BadRequestError as br_exc:
                                err_low = str(br_exc).lower()
                                model_cap_entry = self._model_caps.setdefault(model_id, {})
                                if "reasoning_effort" in kwargs and (
                                    "reasoning_effort" in err_low
                                    or "effort" in err_low
                                    or "unknown" in err_low
                                    or "unsupported" in err_low
                                    or "extra" in err_low
                                ):
                                    kwargs.pop("reasoning_effort", None)
                                    model_cap_entry["rejects_effort"] = True
                                    continue
                                if "response_format" in kwargs and (
                                    "response_format" in err_low
                                    or "json_object" in err_low
                                    or "json" in err_low
                                ):
                                    kwargs.pop("response_format", None)
                                    model_cap_entry["rejects_json_format"] = True
                                    continue
                                if "temperature" in kwargs and "temperature" in err_low:
                                    kwargs.pop("temperature", None)
                                    model_cap_entry["rejects_temperature"] = True
                                    continue
                                if (
                                    "max_tokens" in kwargs
                                    and kwargs["max_tokens"] > 4096
                                    and (
                                        "max_tokens" in err_low
                                        or "range" in err_low
                                        or "limit" in err_low
                                        or "exceed" in err_low
                                    )
                                ):
                                    kwargs["max_tokens"] = 8192 if kwargs["max_tokens"] > 8192 else 4096
                                    model_cap_entry["max_output_tokens"] = kwargs["max_tokens"]
                                    continue
                                # Generic 400 fallback: progressively strip optional kwargs before failing
                                if "reasoning_effort" in kwargs:
                                    kwargs.pop("reasoning_effort", None)
                                    model_cap_entry["rejects_effort"] = True
                                    continue
                                if "response_format" in kwargs:
                                    kwargs.pop("response_format", None)
                                    model_cap_entry["rejects_json_format"] = True
                                    continue
                                if "temperature" in kwargs:
                                    kwargs.pop("temperature", None)
                                    model_cap_entry["rejects_temperature"] = True
                                    continue
                                raise NonRetryableLLMError(
                                    f"模型接口参数错误：{str(br_exc)[:180]}"
                                ) from br_exc

                        assert resp is not None
                        duration_ms = int((time.perf_counter() - t0) * 1000)

                        choices = getattr(resp, "choices", None) or []
                        if not choices:
                            raise ValueError("模型接口返回空的 choices 列表")
                        choice = choices[0]
                        msg_obj = getattr(choice, "message", None)
                        raw_content = (getattr(msg_obj, "content", None) or "") if msg_obj is not None else ""
                        finish_reason = getattr(choice, "finish_reason", None)
                        usage = getattr(resp, "usage", None)
                        p_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
                        c_tok = int(getattr(usage, "completion_tokens", 0) or 0)

                        cached_tok = 0
                        reasoning_tok = 0
                        if usage is not None:
                            raw_hit = getattr(usage, "prompt_cache_hit_tokens", None)
                            if raw_hit is None:
                                details = getattr(usage, "prompt_tokens_details", None)
                                if isinstance(details, dict):
                                    raw_hit = details.get("cached_tokens")
                                elif details is not None:
                                    raw_hit = getattr(details, "cached_tokens", None)
                            if raw_hit is not None:
                                try:
                                    cached_tok = max(0, min(p_tok, int(raw_hit)))
                                except (TypeError, ValueError):
                                    cached_tok = 0

                            cdet = getattr(usage, "completion_tokens_details", None)
                            raw_rt = (
                                cdet.get("reasoning_tokens")
                                if isinstance(cdet, dict)
                                else getattr(cdet, "reasoning_tokens", None)
                            )
                            if raw_rt is not None:
                                try:
                                    reasoning_tok = max(0, int(raw_rt))
                                except (TypeError, ValueError):
                                    reasoning_tok = 0

                        # Fallback token estimation when proxy omits either prompt_tokens or completion_tokens
                        if p_tok == 0:
                            p_tok = max(
                                100,
                                estimate_text_tokens(system_prompt + user_prompt)
                                + (len(image_paths or []) * 750),
                            )
                            if cached_tok > p_tok:
                                cached_tok = 0
                        if c_tok == 0 and (raw_content.strip() or reasoning_tok > 0):
                            c_tok = max(30, reasoning_tok + estimate_text_tokens(raw_content))

                        direct_cost = None
                        if usage is not None:
                            direct_cost = getattr(usage, "cost", None)
                            if direct_cost is None:
                                extra = getattr(usage, "model_extra", None)
                                if isinstance(extra, dict):
                                    direct_cost = extra.get("cost")

                        cost: float | None = None
                        if direct_cost is not None:
                            try:
                                parsed_cost = float(direct_cost)
                                if parsed_cost >= 0:
                                    if provider.id == "openrouter" or provider.currency.upper() == "USD":
                                        cost = parsed_cost * USD_TO_CNY_RATE
                                    else:
                                        cost = parsed_cost
                            except (TypeError, ValueError):
                                cost = None

                        if cost is None:
                            uncached_tok = max(0, p_tok - cached_tok)
                            cost = (
                                (uncached_tok * route.input_price_per_m)
                                + (cached_tok * route.input_price_per_m * 0.2)
                                + (c_tok * route.output_price_per_m)
                            ) / 1_000_000.0
                        record_token_usage(
                            project_id=project_id,
                            agent_role=role,
                            provider_id=provider.id,
                            model=route.model,
                            prompt_tokens=p_tok,
                            completion_tokens=c_tok,
                            cost=cost,
                            duration_ms=duration_ms,
                        )
                        await EVENT_BUS.sync_and_broadcast_telemetry(project_id)

                        if finish_reason == "length":
                            actual_max_sent = int(kwargs.get("max_tokens", eff_max_tokens))
                            cap_lim = self._model_caps.get(model_id, {}).get("max_output_tokens")
                            next_max = min(8192, actual_max_sent * 2)
                            if isinstance(cap_lim, int) and cap_lim > 0:
                                next_max = min(next_max, cap_lim)
                            can_escalate_length = (
                                not length_escalated
                                and actual_max_sent <= 4096
                                and next_max > actual_max_sent
                            )

                            if not raw_content.strip():
                                if can_escalate_length:
                                    length_escalated = True
                                    current_max_tokens = next_max
                                    continue
                                raise NonRetryableLLMError(
                                    f"模型输出达到上限被截断（{model_id} 思考消耗 {reasoning_tok or c_tok} tokens，正文输出 0 字符）"
                                )
                            # Only accept as non-truncated if the entire cleaned payload parses intact
                            cleaned_trunc = _strip_reasoning_markup(raw_content)
                            m_f = CODE_FENCE_RE.search(cleaned_trunc)
                            strict_cand = m_f.group(1).strip() if m_f else cleaned_trunc
                            parsed_whole: dict[str, Any] | None = None
                            try:
                                maybe = json.loads(TRAILING_COMMA_RE.sub(r"\1", strict_cand))
                                if isinstance(maybe, dict):
                                    parsed_whole = maybe
                            except Exception:
                                parsed_whole = None

                            if parsed_whole is not None:
                                parsed = parsed_whole
                            else:
                                # Salvage every fully-emitted element (e.g. first 38 of 45 planner items)
                                salvaged = repair_truncated_json(raw_content)
                                is_usable = bool(salvaged) and (
                                    (isinstance(salvaged.get("items"), list) and len(salvaged["items"]) > 0)
                                    or len(salvaged) >= 2
                                )
                                if not is_usable or salvaged is None:
                                    if can_escalate_length:
                                        length_escalated = True
                                        current_max_tokens = next_max
                                        continue
                                    raise NonRetryableLLMError(
                                        f"模型输出达到上限被截断（{model_id} 思考消耗 {reasoning_tok or c_tok} tokens，正文输出 {len(raw_content.strip())} 字符未闭合）"
                                    )
                                parsed = salvaged
                                parsed["_truncated"] = True
                            if required_keys and any(k not in parsed for k in required_keys):
                                missing_ks = [k for k in required_keys if k not in parsed]
                                raise NonRetryableLLMError(
                                    f"模型输出达到上限被截断，缺少关键字段：{', '.join(missing_ks)}"
                                )
                        else:
                            parse_source = raw_content
                            if not parse_source.strip() and msg_obj is not None:
                                rc = getattr(msg_obj, "reasoning_content", None) or (
                                    (getattr(msg_obj, "model_extra", None) or {}).get("reasoning_content")
                                )
                                if isinstance(rc, str) and rc.strip():
                                    parse_source = rc
                            parsed = extract_json_payload(parse_source)
                            if required_keys:
                                missing_ks = [k for k in required_keys if k not in parsed]
                                if missing_ks:
                                    raise ValueError(f"JSON 缺少必填字段: {', '.join(missing_ks)}")
                        return parsed, route.model, duration_ms
                    except (NonRetryableLLMError, asyncio.CancelledError):
                        raise
                    except (AuthenticationError, PermissionDeniedError, NotFoundError) as fatal_exc:
                        # Wrong key / no access / unknown model: retrying cannot succeed
                        raise NonRetryableLLMError(
                            f"模型接口拒绝请求（{type(fatal_exc).__name__}）：{str(fatal_exc)[:160]}"
                        ) from fatal_exc
                    except ValueError as parse_exc:
                        # Malformed JSON: re-ask once with the bad output and an explicit repair instruction
                        last_err = parse_exc
                        if raw_content.strip():
                            messages = [
                                *base_messages,
                                {"role": "assistant", "content": raw_content[:6000]},
                                {
                                    "role": "user",
                                    "content": "上一条回复不是合法的 JSON 对象。请严格按系统提示要求的字段，仅输出一个完整、可被 json.loads 解析的 JSON 对象，不要输出任何解释或代码围栏。",
                                },
                            ]
                        if attempt < max_attempts - 1:
                            await asyncio.sleep(min(self._RETRY_DELAYS[attempt], 1.2))
                        attempt += 1
                    except Exception as exc:
                        last_err = exc
                        if attempt < max_attempts - 1:
                            delay = self._RETRY_DELAYS[attempt]
                            if isinstance(exc, RateLimitError):
                                ra = self._retry_after_seconds(exc)
                                delay = min(self._MAX_RETRY_AFTER, max(delay * 2, ra or 0.0))
                            elif not isinstance(exc, (APIConnectionError, InternalServerError)):
                                delay = min(delay, 1.2)
                            await asyncio.sleep(delay)
                        attempt += 1
                raise last_err or RuntimeError("LLM 调用失败")
            finally:
                if client is not None:
                    close_fn = getattr(client, "close", None)
                    if callable(close_fn):
                        try:
                            res = close_fn()
                            if asyncio.iscoroutine(res):
                                await res
                        except Exception:
                            pass
                EVENT_BUS.mark_call_delta(project_id, role, -1)
                await EVENT_BUS.sync_and_broadcast_telemetry(project_id)

    async def list_models(
        self, base_url: str, api_key: str, force_refresh: bool = False
    ) -> list[dict[str, Any]]:
        """Fetch live model inventory from provider's OpenAI-compatible /models endpoint."""
        clean_base = base_url.strip().rstrip("/")
        clean_key = api_key.strip()
        if not clean_base or not clean_key:
            raise ValueError("请先配置 Base URL 与 API Key")

        key_hash = hashlib.sha256(clean_key.encode("utf-8")).hexdigest()[:16]
        cache_key = (clean_base, key_hash)
        now_ts = time.monotonic()
        if not force_refresh and cache_key in self._models_cache:
            cached_ts, cached_list = self._models_cache[cache_key]
            if now_ts - cached_ts < self._MODELS_CACHE_TTL:
                return cached_list

        url = f"{clean_base}/models"
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(
                url,
                headers={
                    "Authorization": f"Bearer {clean_key}",
                    "Accept": "application/json",
                },
            )

        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:160]}")

        try:
            payload = resp.json()
        except Exception as exc:
            raise RuntimeError(f"模型列表接口返回非 JSON 内容：{str(exc)[:100]}") from exc

        if isinstance(payload, dict):
            raw_list = payload.get("data")
            if raw_list is None:
                raw_list = payload.get("models")
        elif isinstance(payload, list):
            raw_list = payload
        else:
            raw_list = None

        if not isinstance(raw_list, list):
            raise RuntimeError("模型列表接口返回结构异常（缺少 data 列表）")

        is_google_endpoint = "generativelanguage.googleapis.com" in clean_base.lower()

        def _parse_entry(item: Any) -> dict[str, Any] | None:
            raw_id = ""
            raw_dict: dict[str, Any] | None = None
            if isinstance(item, dict):
                raw_dict = item
                raw_id = str(item.get("id") or item.get("name") or "").strip()
            elif isinstance(item, str):
                raw_id = item.strip()
            if not raw_id:
                return None

            model_id = raw_id[len("models/") :] if (is_google_endpoint and raw_id.startswith("models/")) else raw_id

            in_price: float | None = None
            out_price: float | None = None
            price_source = "manual"

            if raw_dict and isinstance(raw_dict.get("pricing"), dict):
                pricing = raw_dict["pricing"]
                try:
                    p_in = float(pricing.get("prompt"))
                    p_out = float(pricing.get("completion"))
                    if 0.0 <= p_in < 0.05 and 0.0 <= p_out < 0.05:
                        in_price = round(p_in * 1_000_000 * USD_TO_CNY_RATE, 4)
                        out_price = round(p_out * 1_000_000 * USD_TO_CNY_RATE, 4)
                        price_source = "api"
                except (TypeError, ValueError):
                    pass

            if price_source == "manual":
                ref_price = lookup_model_pricing(model_id)
                if ref_price is not None:
                    in_price, out_price = ref_price
                    price_source = "catalog"

            if raw_dict:
                caps = self._model_caps.setdefault(model_id, {})
                effort_obj = raw_dict.get("effort")
                if isinstance(effort_obj, dict):
                    levels = effort_obj.get("supported_levels")
                    if isinstance(levels, list) and "low" in [str(x).lower() for x in levels]:
                        caps["supports_effort"] = True
                max_out = raw_dict.get("max_output_tokens") or raw_dict.get("max_completion_tokens")
                if isinstance(max_out, int) and max_out > 0:
                    caps["max_output_tokens"] = max_out

            return {
                "id": model_id,
                "vision": infer_vision_capability(model_id, raw_dict),
                "input_price": in_price,
                "output_price": out_price,
                "price_source": price_source,
            }

        all_parsed: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for entry in raw_list:
            parsed_entry = _parse_entry(entry)
            if parsed_entry and parsed_entry["id"] not in seen_ids:
                seen_ids.add(parsed_entry["id"])
                all_parsed.append(parsed_entry)

        filtered = [m for m in all_parsed if not NON_CHAT_MODEL_RE.search(m["id"])]
        final_models = filtered if filtered else all_parsed
        final_models.sort(key=lambda m: m["id"].lower())

        self._models_cache[cache_key] = (now_ts, final_models)
        return final_models

    async def test_connection(self, base_url: str, api_key: str, model: str) -> dict[str, Any]:
        """Lightweight live connectivity test for Settings modal."""
        clean_model = model.strip()
        caps = self._model_caps.get(clean_model, {})
        m_lower = clean_model.lower()
        supports_effort = bool(caps.get("supports_effort")) or bool(
            re.search(r"(deepseek-v4|deepseek-flash|\bo3\b|\bo4-mini\b)", m_lower)
        )
        t0 = time.perf_counter()
        client = AsyncOpenAI(
            api_key=api_key.strip(), base_url=base_url.strip(), timeout=25.0, max_retries=0
        )
        kwargs: dict[str, Any] = {
            "model": clean_model,
            "messages": [{"role": "user", "content": "请仅回复 OK"}],
            "max_tokens": 256,
        }
        if supports_effort and not caps.get("rejects_effort"):
            kwargs["reasoning_effort"] = "low"
        try:
            resp = await client.chat.completions.create(**kwargs)
        except BadRequestError:
            kwargs.pop("reasoning_effort", None)
            resp = await client.chat.completions.create(**kwargs)
        ms = int((time.perf_counter() - t0) * 1000)
        msg = resp.choices[0].message
        reply = (msg.content or "").strip()
        if not reply:
            rc = getattr(msg, "reasoning_content", None) or (
                (getattr(msg, "model_extra", None) or {}).get("reasoning_content")
            )
            if rc:
                reply = f"(思考中:{str(rc).strip()[:36]})"
        return {"ok": True, "latency_ms": ms, "reply": reply[:60], "model": resp.model}


LLM_GATEWAY = LLMGateway()
