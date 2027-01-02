"""Lightweight buffered telemetry reporter for ZeroRepeats free-tier API quotas.

Zero-crash by design: silently skips when WORKER_URL/INTERNAL_API_SECRET are unset
(e.g. during unit tests) and never raises into generation, rendering, or publishing.
"""
from __future__ import annotations

import atexit
import datetime as dt
import os
import re
import threading
from typing import Any

import requests

try:
    from zoneinfo import ZoneInfo
    _PT_TZ = ZoneInfo("America/Los_Angeles")
except Exception:
    _PT_TZ = dt.timezone(dt.timedelta(hours=-8))

_LOCK = threading.Lock()
_BUFFER: dict[tuple[str, str], dict[str, Any]] = {}
_TAVILY_KEY: str | None = None
_ELEVENLABS_KEY: str | None = None
_ATEXIT_REGISTERED = False


def _now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _bucket_key(bucket: str) -> str:
    now = _now_utc()
    if bucket == "daily_pt":
        return now.astimezone(_PT_TZ).strftime("%Y-%m-%d")
    if bucket == "daily_utc":
        return now.strftime("%Y-%m-%d")
    if bucket == "monthly":
        return now.strftime("%Y-%m")
    if bucket == "lifetime":
        return "lifetime"
    if bucket == "rolling_60s":
        return now.strftime("%Y-%m-%d")
    return now.strftime("%Y-%m-%d")


def _parse_duration_to_iso(raw: str | None) -> str | None:
    """Parse Groq-style duration strings like '2m59.56s', '7.66s', '450ms', '1h2m' into ISO UTC."""
    if not raw:
        return None
    s = str(raw).strip().lower()
    if not s:
        return None
    # Numeric seconds or unix epoch
    try:
        val = float(s)
        if val > 1_000_000_000:
            return dt.datetime.fromtimestamp(val, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")
        return (_now_utc() + dt.timedelta(seconds=max(0.0, val))).isoformat().replace("+00:00", "Z")
    except ValueError:
        pass
    total_s = 0.0
    matched = False
    for num_s, unit in re.findall(r"(\d+(?:\.\d+)?)(ms|h|m|s)", s):
        matched = True
        num = float(num_s)
        if unit == "ms":
            total_s += num / 1000.0
        elif unit == "s":
            total_s += num
        elif unit == "m":
            total_s += num * 60.0
        elif unit == "h":
            total_s += num * 3600.0
    if not matched:
        return None
    return (_now_utc() + dt.timedelta(seconds=total_s)).isoformat().replace("+00:00", "Z")


def _header_get(headers: Any, name: str) -> str | None:
    if not headers:
        return None
    low = name.lower()
    try:
        for k, v in headers.items():
            if str(k).lower() == low:
                return str(v).strip()
    except Exception:
        return None
    return None


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _ensure_atexit() -> None:
    global _ATEXIT_REGISTERED
    if not _ATEXIT_REGISTERED:
        atexit.register(flush)
        _ATEXIT_REGISTERED = True


def _record(
    provider: str,
    bucket: str,
    increments: dict[str, float] | None = None,
    status: int | None = None,
    error: str | None = None,
    snapshot: dict[str, Any] | None = None,
) -> None:
    if not (os.getenv("WORKER_URL", "").strip() and os.getenv("INTERNAL_API_SECRET", "").strip()):
        return
    _ensure_atexit()
    bkey = _bucket_key(bucket)
    with _LOCK:
        entry = _BUFFER.setdefault(
            (provider, bkey),
            {"provider": provider, "bucket_key": bkey, "increments": {}, "snapshot": {}, "meta": {}},
        )
        if increments:
            for k, v in increments.items():
                fv = _to_float(v)
                if fv is not None and fv != 0:
                    entry["increments"][k] = round(entry["increments"].get(k, 0.0) + fv, 4)
        if status is not None:
            entry["status"] = int(status)
        if error:
            entry["error"] = str(error)[:220]
        if snapshot:
            meta = snapshot.get("meta")
            if isinstance(meta, dict):
                entry["meta"].update({k: v for k, v in meta.items() if v is not None})
            for field in ("limit_value", "remaining_value", "used_value", "reset_at"):
                if snapshot.get(field) is not None:
                    entry["snapshot"][field] = snapshot[field]


def record_gemini(model: str, status: int, usage_meta: dict[str, Any] | None = None, error: str | None = None) -> None:
    um = usage_meta or {}
    in_tok = _to_float(um.get("promptTokenCount")) or 0.0
    out_tok = _to_float(um.get("candidatesTokenCount")) or 0.0
    tot_tok = _to_float(um.get("totalTokenCount")) or (in_tok + out_tok)
    safe_model = re.sub(r"[^a-zA-Z0-9._\-]", "_", str(model or "unknown"))[:32]
    inc: dict[str, float] = {"requests": 1.0}
    if in_tok:
        inc["tokens_in"] = in_tok
    if out_tok:
        inc["tokens_out"] = out_tok
    if tot_tok:
        inc["tokens_total"] = tot_tok
    if status == 429:
        inc["errors_429"] = 1.0
    else:
        inc[f"model:{safe_model}:req"] = 1.0
    _record("gemini", "daily_pt", inc, status=status, error=error, snapshot={"meta": {"last_model": model}})


def record_groq(model: str, status: int, headers: Any = None, usage: dict[str, Any] | None = None, error: str | None = None) -> None:
    u = usage or {}
    lim_req = _to_float(_header_get(headers, "x-ratelimit-limit-requests"))
    rem_req = _to_float(_header_get(headers, "x-ratelimit-remaining-requests"))
    rst_req = _parse_duration_to_iso(_header_get(headers, "x-ratelimit-reset-requests"))
    lim_tok = _to_float(_header_get(headers, "x-ratelimit-limit-tokens"))
    rem_tok = _to_float(_header_get(headers, "x-ratelimit-remaining-tokens"))
    rst_tok = _parse_duration_to_iso(_header_get(headers, "x-ratelimit-reset-tokens"))
    inc: dict[str, float] = {"requests": 1.0}
    if u.get("prompt_tokens"):
        inc["tokens_in"] = float(u["prompt_tokens"])
    if u.get("completion_tokens"):
        inc["tokens_out"] = float(u["completion_tokens"])
    if status == 429:
        inc["errors_429"] = 1.0
    meta = {
        "last_model": model,
        "tokens_limit": lim_tok,
        "tokens_remaining": rem_tok,
        "tokens_reset_at": rst_tok,
    }
    snap = {
        "limit_value": lim_req,
        "remaining_value": rem_req,
        "used_value": (lim_req - rem_req) if (lim_req is not None and rem_req is not None) else None,
        "reset_at": rst_req,
        "meta": meta,
    }
    _record("groq", "daily_utc", inc, status=status, error=error, snapshot=snap)


def record_tavily(api_key: str, credits: float = 1.0, status: int = 200, error: str | None = None) -> None:
    global _TAVILY_KEY
    if api_key:
        _TAVILY_KEY = api_key.strip()
    inc: dict[str, float] = {"requests": 1.0, "credits": max(0.0, float(credits))}
    if status == 429:
        inc["errors_429"] = 1.0
    _record("tavily", "monthly", inc, status=status, error=error)


def record_jina(chars: int, status: int = 200, error: str | None = None) -> None:
    inc: dict[str, float] = {"requests": 1.0}
    if status < 400 and chars > 0:
        inc["tokens_est"] = float(max(1, chars // 4))
    if status == 402:
        inc["errors_402"] = 1.0
    elif status == 429:
        inc["errors_429"] = 1.0
    _record("jina", "lifetime", inc, status=status, error=error)


def record_youtube(endpoint: str, units: float = 0.0, is_insert: bool = False, status: int = 200, error: str | None = None) -> None:
    safe_ep = re.sub(r"[^a-zA-Z0-9._\-]", "_", str(endpoint))[:32]
    inc: dict[str, float] = {"requests": 1.0, f"ep:{safe_ep}": 1.0}
    if units > 0:
        inc["units"] = float(units)
    if is_insert:
        inc["videos_insert"] = 1.0
    _record("youtube_data", "daily_pt", inc, status=status, error=error)


def record_pixabay(headers: Any = None, status: int = 200, error: str | None = None) -> None:
    lim = _to_float(_header_get(headers, "x-ratelimit-limit"))
    rem = _to_float(_header_get(headers, "x-ratelimit-remaining"))
    rst = _parse_duration_to_iso(_header_get(headers, "x-ratelimit-reset"))
    inc: dict[str, float] = {"requests": 1.0}
    if status == 429:
        inc["errors_429"] = 1.0
    snap = {
        "limit_value": lim,
        "remaining_value": rem,
        "used_value": (lim - rem) if (lim is not None and rem is not None) else None,
        "reset_at": rst,
    }
    _record("pixabay", "rolling_60s", inc, status=status, error=error, snapshot=snap)


def record_elevenlabs(api_key: str, chars: int = 0, status: int = 200, error: str | None = None) -> None:
    global _ELEVENLABS_KEY
    if api_key:
        _ELEVENLABS_KEY = api_key.strip()
    inc: dict[str, float] = {"requests": 1.0}
    if chars > 0:
        inc["chars"] = float(chars)
    _record("elevenlabs", "monthly", inc, status=status, error=error)


def record_cloudflare_ai(neurons_est: float = 65.0, status: int = 200, error: str | None = None) -> None:
    inc: dict[str, float] = {"requests": 1.0, "neurons_est": float(neurons_est)}
    _record("cloudflare_ai", "daily_utc", inc, status=status, error=error)


def record_edge_tts(ok: bool = True, fallback_voice: str | None = None, is_1006: bool = False, error: str | None = None) -> None:
    inc: dict[str, float] = {}
    meta: dict[str, Any] = {}
    if ok:
        inc["calls"] = 1.0
    if fallback_voice:
        inc["fallbacks"] = 1.0
        meta["last_fallback_voice"] = fallback_voice
    if is_1006:
        inc["tts_1006"] = 1.0
        meta["last_1006_at"] = _now_utc().isoformat().replace("+00:00", "Z")
    _record(
        "edge_tts",
        "daily_utc",
        inc,
        status=200 if ok else (1006 if is_1006 else 500),
        error=error,
        snapshot={"meta": meta} if meta else None,
    )


def _poll_tavily_live() -> None:
    if not _TAVILY_KEY:
        return
    try:
        res = requests.get(
            "https://api.tavily.com/usage",
            headers={"Authorization": f"Bearer {_TAVILY_KEY}"},
            timeout=10,
        )
        if not res.ok:
            return
        data = res.json() if isinstance(res.json(), dict) else {}
        acct = data.get("account") or {}
        key_d = data.get("key") or {}
        used = _to_float(acct.get("plan_usage"))
        if used is None:
            used = _to_float(key_d.get("usage"))
        limit = _to_float(acct.get("plan_limit"))
        if limit is None:
            limit = _to_float(key_d.get("limit"))
        rem = max(0.0, limit - used) if (limit is not None and used is not None) else None
        meta = {"plan": acct.get("current_plan"), "search_usage": key_d.get("search_usage")}
        _record(
            "tavily",
            "monthly",
            status=200,
            snapshot={"limit_value": limit, "used_value": used, "remaining_value": rem, "meta": meta},
        )
    except Exception as exc:
        print(f"[usage] Tavily live check skipped: {exc}")


def _poll_elevenlabs_live() -> None:
    if not _ELEVENLABS_KEY:
        return
    try:
        res = requests.get(
            "https://api.elevenlabs.io/v1/user/subscription",
            headers={"xi-api-key": _ELEVENLABS_KEY},
            timeout=10,
        )
        if not res.ok:
            return
        data = res.json() if isinstance(res.json(), dict) else {}
        used = _to_float(data.get("character_count"))
        limit = _to_float(data.get("character_limit"))
        rst_unix = _to_float(data.get("next_character_count_reset_unix"))
        rst_iso = (
            dt.datetime.fromtimestamp(rst_unix, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")
            if rst_unix
            else None
        )
        rem = max(0.0, limit - used) if (limit is not None and used is not None) else None
        _record(
            "elevenlabs",
            "monthly",
            status=200,
            snapshot={
                "limit_value": limit,
                "used_value": used,
                "remaining_value": rem,
                "reset_at": rst_iso,
                "meta": {"tier": data.get("tier")},
            },
        )
    except Exception as exc:
        print(f"[usage] ElevenLabs live check skipped: {exc}")


def flush(source: str = "pipeline") -> None:
    worker_url = os.getenv("WORKER_URL", "").strip().rstrip("/")
    secret = os.getenv("INTERNAL_API_SECRET", "").strip()
    if not (worker_url and secret):
        return
    # Grab live balances at exit before draining buffer
    _poll_tavily_live()
    _poll_elevenlabs_live()
    with _LOCK:
        if not _BUFFER:
            return
        events = []
        for entry in _BUFFER.values():
            snap = dict(entry["snapshot"])
            if entry["meta"]:
                snap["meta"] = entry["meta"]
            events.append({
                "provider": entry["provider"],
                "bucket_key": entry["bucket_key"],
                "increments": entry["increments"],
                "status": entry.get("status"),
                "error": entry.get("error"),
                "snapshot": snap,
            })
        _BUFFER.clear()
    try:
        res = requests.post(
            f"{worker_url}/api/usage/report",
            headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
            json={"source": source, "events": events},
            timeout=10,
        )
        if not res.ok:
            print(f"[usage] Report HTTP {res.status_code}: {res.text[:140]}")
    except Exception as exc:
        print(f"[usage] Flush skipped: {exc}")
