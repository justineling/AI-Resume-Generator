"""LLM 接入层。

- 走 OpenAI 兼容的 /chat/completions，可指向 DeepSeek / Moonshot / 通义 / OpenAI 等。
- 提供 chat_json()：要求模型输出 JSON，并做容错解析（去掉 ```json 围栏、截取首个
  JSON 片段、修复常见尾逗号）。
- 未配置 api_key 时自动降级为本地 mock，保证项目开箱即可端到端跑通。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import json
import logging
import re
from typing import Any

import httpx
from sqlmodel import Session

from .config import settings
from .db import session_scope
from .models import AppSetting, LLMCache
from .providers import (
    DEFAULT_PROVIDER_ID,
    get_provider,
    is_local_url,
    match_provider_by_base_url,
)

logger = logging.getLogger("app.llm")

#: 进程级 Prompt Cache 统计（DeepSeek prompt_cache_hit_tokens + 本地 L1 缓存命中）
_CACHE_STATS: dict[str, int] = {
    "calls": 0,
    "local_hits": 0,
    "prompt_tokens": 0,
    "cached_tokens": 0,
    "miss_tokens": 0,
    "completion_tokens": 0,
}

#: 复用的 HTTP 连接池（按 (trust_env, AsyncClient 类, 运行事件循环) 分桶）：
#: 在 FastAPI 常驻循环下全局复用长连接，提升 DeepSeek 集群路由亲和性；
#: 并在多次 asyncio.run() 或单测打桩 httpx 时自动隔离，避免跨循环复用或污染桩。
_HTTP_POOLS: dict[tuple[bool, int, int], Any] = {}

#: 并发冷启动防穿透：记录已预热过前缀的 key（LRU 上限 256）及对应锁。
_WARMED_PREFIXES: OrderedDict[str, bool] = OrderedDict()
_PREFIX_LOCKS: dict[str, asyncio.Lock] = {}
_PREFIX_LOCK_MAX = 256


def _get_http_client(base_url: str) -> Any:
    trust_env = not is_local_url(base_url)
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_id = 0
    cls = httpx.AsyncClient
    pool_key = (trust_env, id(cls), loop_id)
    client = _HTTP_POOLS.get(pool_key)
    if client is None or getattr(client, "is_closed", False):
        kwargs: dict[str, Any] = {
            "timeout": settings.llm_timeout,
            "trust_env": trust_env,
        }
        limits_cls = getattr(httpx, "Limits", None)
        if limits_cls is not None:
            kwargs["limits"] = limits_cls(
                max_connections=32, max_keepalive_connections=16, keepalive_expiry=60.0
            )
        client = cls(**kwargs)
        _HTTP_POOLS[pool_key] = client
    return client


async def close_http_clients() -> None:
    """应用关闭时释放复用的 httpx 连接池。"""
    for key in list(_HTTP_POOLS.keys()):
        client = _HTTP_POOLS.pop(key, None)
        if client is not None and not getattr(client, "is_closed", False) and hasattr(client, "aclose"):
            await client.aclose()


def _mark_prefix_warmed(prefix_key: str) -> None:
    if prefix_key in _WARMED_PREFIXES:
        _WARMED_PREFIXES.move_to_end(prefix_key)
    else:
        _WARMED_PREFIXES[prefix_key] = True
        if len(_WARMED_PREFIXES) > _PREFIX_LOCK_MAX:
            evicted, _ = _WARMED_PREFIXES.popitem(last=False)
            _PREFIX_LOCKS.pop(evicted, None)


def _prefix_lock(prefix_key: str) -> asyncio.Lock:
    lock = _PREFIX_LOCKS.get(prefix_key)
    if lock is None:
        lock = asyncio.Lock()
        _PREFIX_LOCKS[prefix_key] = lock
    return lock


def extract_cache_usage(usage: dict[str, Any] | None) -> tuple[int, int, int]:
    """兼容解析各供应商返回的 (prompt_tokens, cached_tokens, completion_tokens)。

    优先识别 DeepSeek 原生字段 ``prompt_cache_hit_tokens`` / ``prompt_cache_miss_tokens``，
    同时兼容 OpenAI（``prompt_tokens_details.cached_tokens``）与 Anthropic。
    """
    u = usage if isinstance(usage, dict) else {}
    prompt_tokens = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
    completion_tokens = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
    details = u.get("prompt_tokens_details")
    cached = u.get("prompt_cache_hit_tokens")
    if cached is None and isinstance(details, dict):
        cached = details.get("cached_tokens")
    if cached is None:
        cached = u.get("cache_read_input_tokens")
    cached_tokens = max(0, int(cached or 0))
    if prompt_tokens == 0 and (cached_tokens or u.get("prompt_cache_miss_tokens")):
        prompt_tokens = cached_tokens + max(0, int(u.get("prompt_cache_miss_tokens") or 0))
    return prompt_tokens, cached_tokens, completion_tokens


def get_cache_stats() -> dict[str, Any]:
    """返回当前进程的 DeepSeek Prompt Cache 与本地 L1 缓存统计。"""
    pt = _CACHE_STATS["prompt_tokens"]
    ct = _CACHE_STATS["cached_tokens"]
    hit_rate = round(ct / pt, 4) if pt > 0 else 0.0
    # DeepSeek 缓存命中部分按 0.1x 计费（节省 90% 输入费用）
    est_savings = round((0.9 * ct) / pt, 4) if pt > 0 else 0.0
    return {
        **_CACHE_STATS,
        "cache_hit_rate": hit_rate,
        "estimated_input_savings_rate": est_savings,
    }


def reset_cache_stats() -> None:
    for k in _CACHE_STATS:
        _CACHE_STATS[k] = 0
    _WARMED_PREFIXES.clear()


# --------------------------------------------------------------------------- #
# L1 本地内容寻址缓存（0 token 消耗，跨对话复用确定性解析/问答结果）
# --------------------------------------------------------------------------- #
def make_cache_key(kind: str, client: "LLMClient | None", *parts: str) -> str:
    base = "|".join([
        kind,
        (client.base_url if client else ""),
        (client.model if client else ""),
        *parts,
    ])
    return hashlib.sha256(base.encode("utf-8")).hexdigest()


def l1_cache_get(kind: str, cache_key: str) -> Any | None:
    """命中本地 L1 缓存时计入 local_hits 并返回解析结果副本，否则返回 None。"""
    try:
        with session_scope() as session:
            row = session.get(LLMCache, cache_key)
            if row and row.kind == kind and isinstance(row.value, dict):
                _CACHE_STATS["local_hits"] += 1
                logger.info("L1 本地缓存命中 kind=%s key=%s（0 token）", kind, cache_key[:12])
                return json.loads(json.dumps(row.value, ensure_ascii=False))
    except Exception:
        return None
    return None


def l1_cache_set(kind: str, cache_key: str, model: str, value: dict[str, Any]) -> None:
    """把真实 LLM 的确定性结果写入 L1 缓存。"""
    if not isinstance(value, dict):
        return
    try:
        with session_scope() as session:
            row = session.get(LLMCache, cache_key)
            if row is None:
                session.add(LLMCache(cache_key=cache_key, kind=kind, model=model, value=value))
            else:
                row.model = model
                row.value = value
    except Exception:
        pass

#: 与供应商强相关的存储键；只要其中任意一个存在，就说明用户保存过配置
_STORED_KEYS = ("llm_provider_id", "llm_base_url", "llm_model")


# --------------------------------------------------------------------------- #
# 运行时配置（DB 覆盖 env）
# --------------------------------------------------------------------------- #
def resolve_provider_id(stored_provider_id: str | None, stored_base_url: str | None) -> str:
    """解析供应商 id。

    优先级：显式存储的 provider_id > 按历史 base_url 反查 > 默认 DeepSeek。
    注意：只对**历史存储**的 base_url 反查，环境变量里的默认地址不参与，
    以保证全新安装时 DeepSeek 默认选中。
    """
    if stored_provider_id and stored_provider_id.strip():
        return stored_provider_id.strip()
    if stored_base_url and stored_base_url.strip():
        return match_provider_by_base_url(stored_base_url) or "custom"
    return DEFAULT_PROVIDER_ID


def get_runtime_config(session: Session) -> dict[str, Any]:
    rows = {s.key: s.value for s in session.query(AppSetting).all()}
    api_key = rows.get("llm_api_key") or settings.llm_api_key
    has_stored = any(k in rows for k in _STORED_KEYS)

    if has_stored:
        provider_id = resolve_provider_id(rows.get("llm_provider_id"), rows.get("llm_base_url"))
        base_url = rows.get("llm_base_url") or settings.llm_base_url
        model = rows.get("llm_model") or settings.llm_model
    elif api_key:
        # 仅通过 .env 配置了 Key：尊重 .env 的 base_url / model
        provider_id = match_provider_by_base_url(settings.llm_base_url) or "custom"
        base_url = settings.llm_base_url
        model = settings.llm_model
    else:
        # 全新安装且未配置 Key：默认使用 DeepSeek 预设，开箱即用
        preset = get_provider(DEFAULT_PROVIDER_ID) or {}
        provider_id = DEFAULT_PROVIDER_ID
        base_url = preset.get("base_url") or settings.llm_base_url
        model = (preset.get("models") or [settings.llm_model])[0]

    stored_mt = rows.get("llm_max_tokens")
    max_tokens = (
        int(stored_mt)
        if stored_mt is not None and str(stored_mt).strip() != ""
        else int(settings.llm_max_tokens)
    )

    return {
        "provider_id": provider_id,
        "base_url": base_url,
        "api_key": api_key,
        "model": model,
        "temperature": float(rows.get("llm_temperature") or settings.llm_temperature),
        "worker_count": int(rows.get("worker_count") or settings.worker_count),
        # 0 是合法值（表示不限制），不能用 `or` 兜底成默认值。
        "max_tokens": max_tokens,
    }


def set_runtime_config(session: Session, **kwargs: Any) -> None:
    for key, value in kwargs.items():
        if value is None:
            continue
        row = session.get(AppSetting, key)
        if row is None:
            row = AppSetting(key=key, value=str(value))
            session.add(row)
        else:
            row.value = str(value)
    session.commit()


# --------------------------------------------------------------------------- #
# JSON 容错解析
# --------------------------------------------------------------------------- #
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)


def extract_json(text: str) -> Any:
    """从模型输出里尽力抽取 JSON 对象/数组。"""
    if not text:
        raise ValueError("empty model output")
    raw_output = text
    text = text.strip()

    # 1) 优先匹配 ```json ... ``` 围栏
    m = _FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()

    # 2) 直接尝试
    for candidate in (text, _slice_braces(text, "{", "}"), _slice_braces(text, "[", "]")):
        if not candidate:
            continue
        for attempt in (candidate, re.sub(r",\s*([}\]])", r"\1", candidate)):
            try:
                return json.loads(attempt)
            except json.JSONDecodeError:
                continue
    raise ValueError(f"无法从模型输出中解析出 JSON；原始输出前 300 字符：{raw_output[:300]!r}")


def _slice_braces(text: str, open_ch: str, close_ch: str) -> str | None:
    start = text.find(open_ch)
    end = text.rfind(close_ch)
    if start == -1 or end == -1 or end <= start:
        return None
    return text[start : end + 1]


# --------------------------------------------------------------------------- #
# 客户端
# --------------------------------------------------------------------------- #
class LLMError(RuntimeError):
    pass


class LLMClient:
    def __init__(self, config: dict[str, Any]):
        self.base_url = config["base_url"].rstrip("/")
        self.api_key = config["api_key"]
        self.model = config["model"]
        self.temperature = float(config.get("temperature", 0.4))
        # 单次生成的最大输出 token；<= 0 表示「不限制」（不发送 max_tokens，由服务端决定）。
        # 缺省回落到全局设置（默认 0 = 不限制）。注意 0 是合法值，不能用 `or` 兜底。
        mt = config.get("max_tokens")
        self.max_tokens = int(mt) if mt is not None else int(settings.llm_max_tokens)

    @property
    def enabled(self) -> bool:
        return bool(self.api_key and self.api_key.strip())

    async def chat(
        self,
        system: str,
        user: str,
        *,
        json_mode: bool = False,
        messages: list[dict[str, str]] | None = None,
        warm_prefix_key: str | None = None,
    ) -> str:
        if not self.enabled:
            raise LLMError("LLM 未配置 api_key")

        msg_list = messages if messages is not None else [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": msg_list,
        }
        # 温度不在此设置：不发送该字段，让模型服务端使用自己的默认值。
        # max_tokens <= 0 表示「不限制」：完全不发送该字段，让服务端用自己的默认/最大值。
        if self.max_tokens > 0:
            payload["max_tokens"] = self.max_tokens
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        async def _post_once() -> dict[str, Any]:
            client = _get_http_client(self.base_url)
            resp = await client.post(
                f"{self.base_url}/chat/completions", json=payload, headers=headers
            )
            if resp.status_code >= 400:
                raise LLMError(f"LLM 返回 {resp.status_code}: {resp.text[:300]}")
            return resp.json()

        # 并发冷启动防穿透：同一基础前缀尚未在 DeepSeek 侧预热时，由首个请求先行预热 KV-cache，
        # 后续同前缀请求待锁释放后直接并发且命中缓存；已预热前缀零等待直接并发。
        if warm_prefix_key and warm_prefix_key not in _WARMED_PREFIXES:
            async with _prefix_lock(warm_prefix_key):
                data = await _post_once()
                _mark_prefix_warmed(warm_prefix_key)
        else:
            data = await _post_once()

        try:
            choice = data["choices"][0]
            content = choice["message"]["content"] or ""
        except (KeyError, IndexError) as exc:  # pragma: no cover
            raise LLMError(f"LLM 响应格式异常: {data}") from exc

        # 记录 finish_reason、token 与 DeepSeek Prompt Cache 命中率。
        finish_reason = choice.get("finish_reason")
        usage = data.get("usage") or {}
        prompt_tokens, cached_tokens, completion_tokens = extract_cache_usage(usage)
        miss_tokens = max(0, prompt_tokens - cached_tokens)
        _CACHE_STATS["calls"] += 1
        _CACHE_STATS["prompt_tokens"] += prompt_tokens
        _CACHE_STATS["cached_tokens"] += cached_tokens
        _CACHE_STATS["miss_tokens"] += miss_tokens
        _CACHE_STATS["completion_tokens"] += completion_tokens
        hit_pct = (cached_tokens / prompt_tokens * 100.0) if prompt_tokens > 0 else 0.0
        logger.info(
            "LLM 响应 model=%s finish_reason=%s prompt=%d cached=%d miss=%d (%.1f%%) completion=%d",
            self.model,
            finish_reason,
            prompt_tokens,
            cached_tokens,
            miss_tokens,
            hit_pct,
            completion_tokens,
        )

        # 关键：输出被 max_tokens 截断时，内容几乎必然是残缺的 JSON，
        # 直接抛出可读错误，避免下游报出难以理解的「无法解析 JSON」。
        # （不限制模式下一般不会触发，此处保留作为防御。）
        if finish_reason == "length":
            if self.max_tokens > 0:
                raise LLMError(
                    f"模型输出被 max_tokens 截断（当前上限 {self.max_tokens}）。"
                    "请在「设置」中调高「最大输出 token」后重试，"
                    "或缩短岗位描述后重试。"
                )
            raise LLMError(
                "模型输出被服务端上限截断。请缩短岗位描述后重试，"
                "或在「设置」中改用支持更大输出上限的模型。"
            )

        return content

    async def chat_json(
        self,
        system: str,
        user: str,
        *,
        messages: list[dict[str, str]] | None = None,
        warm_prefix_key: str | None = None,
    ) -> Any:
        raw = await self.chat(
            system, user, json_mode=True, messages=messages, warm_prefix_key=warm_prefix_key
        )
        return extract_json(raw)

    async def chat_text(self, system: str, user: str) -> str:
        return await self.chat(system, user, json_mode=False)


def build_client(session: Session) -> LLMClient:
    return LLMClient(get_runtime_config(session))
