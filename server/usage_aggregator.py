#!/usr/bin/env python3
"""Read-only local usage & quota aggregator for T3 Code + AI CLI providers.

Covers:
  - Antigravity (Google Gemini / Claude via Antigravity) from ~/.t3/userdata/statev2.sqlite
  - Claude (Claude Code + T3 Claude) from ~/.claude/projects/**/*.jsonl + ~/.t3/caches/claudeAgent.json
  - Codex (OpenAI) from ~/.codex/sessions/**/*.jsonl + ~/.t3/caches/codex.json
  - OpenCode from ~/.local/share/opencode/opencode.db + ~/.t3/caches/opencode.json

Uses official API token rates from ~/.t3/userdata/usage-model-rates.json.
Zero external dependencies (Python 3 stdlib only).
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


SPEC_VERSION = 2
QUOTA_STALE_SECONDS = 3600  # 1 hour without T3 cache refresh -> stale
RANGES = ("today", "7d", "30d", "all")

HOME = Path.home()
DEFAULT_PATHS = {
    "t3_state_db": HOME / ".t3/userdata/statev2.sqlite",
    "t3_rates_json": HOME / ".t3/userdata/usage-model-rates.json",
    "t3_caches_dir": HOME / ".t3/caches",
    "claude_projects_dir": HOME / ".claude/projects",
    "codex_sessions_dir": HOME / ".codex/sessions",
    "opencode_db": HOME / ".local/share/opencode/opencode.db",
    "snapshot_file": HOME / ".cache/ai-usage-widget/snapshot.json",
    "agy_bin": HOME / ".local/bin/agy",
}

PROVIDER_META = {
    "antigravity": {
        "name": "Antigravity",
        "subtitle_default": "Google · Gemini",
        "accent": "#38BDF8",
        "cache_file": "antigravity.json",
    },
    "claude": {
        "name": "Claude",
        "subtitle_default": "Anthropic",
        "accent": "#F59E0B",
        "cache_file": "claudeAgent.json",
    },
    "codex": {
        "name": "Codex",
        "subtitle_default": "OpenAI",
        "accent": "#10B981",
        "cache_file": "codex.json",
    },
    "opencode": {
        "name": "OpenCode",
        "subtitle_default": "OpenCode Go",
        "accent": "#A78BFA",
        "cache_file": "opencode.json",
    },
}

PROVIDER_ORDER = ["antigravity", "claude", "codex", "opencode"]


@dataclass
class UsageEvent:
    ts_ms: int
    provider: str
    model: str
    uncached_input: int = 0
    cached_input: int = 0
    cache_creation: int = 0
    output: int = 0
    reasoning: int = 0
    explicit_cost_usd: float | None = None

    @property
    def total_tokens(self) -> int:
        return self.uncached_input + self.cached_input + self.cache_creation + self.output


@dataclass
class SourceReadResult:
    ok: bool
    events: list[UsageEvent]
    error: str | None = None


def parse_iso_ms(value: str | None) -> int | None:
    if not value:
        return None
    try:
        s = value.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def format_tokens(n: int) -> str:
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        val = n / 1_000_000
        return f"{val:.1f}M" if val < 100 else f"{val:.0f}M"
    if n >= 1_000:
        val = n / 1_000
        return f"{val:.1f}K" if val < 100 else f"{val:.0f}K"
    return str(n)


def format_usd(amount: float) -> str:
    if amount >= 100:
        return f"${amount:,.0f}"
    if amount >= 10:
        return f"${amount:.1f}"
    if amount >= 0.01:
        return f"${amount:.2f}"
    if amount > 0:
        return f"${amount:.3f}"
    return "$0.00"


def format_age_short(age_sec: int) -> str:
    if age_sec < 60:
        return f"{max(1, age_sec)}s"
    if age_sec < 3600:
        return f"{age_sec // 60}m"
    hours = age_sec // 3600
    if hours < 24:
        return f"{hours}h"
    return f"{hours // 24}d"


def short_model_name(model: str) -> str:
    if not model or model == "unknown":
        return "—"
    m = model.split("/")[-1]
    if m.startswith("claude-"):
        m = m[len("claude-"):]
    # Join adjacent single-digit version parts like 5-5 -> 5.5
    m = re.sub(r"(?<=\d)-(?=\d+(?:$|[^0-9]))", ".", m)
    parts = m.split("-")
    out = []
    for p in parts:
        low = p.lower()
        if low == "gpt":
            out.append("GPT")
        elif low == "deepseek":
            out.append("DeepSeek")
        elif low == "gemini":
            out.append("Gemini")
        elif low.startswith("v") and len(low) > 1 and low[1].isdigit():
            out.append("V" + p[1:])
        elif low in (
            "opus",
            "sonnet",
            "haiku",
            "fable",
            "neon",
            "carbon",
            "hydrogen",
            "argon",
            "luna",
            "flash",
            "pro",
            "astra",
            "sol",
            "terra",
        ):
            out.append(low.capitalize())
        else:
            out.append(p)
    res = " ".join(out)
    res = res.replace("GPT ", "GPT-", 1)
    return res


def format_reset_delta(resets_at_iso: str | None, now_ms: int) -> str:
    ts = parse_iso_ms(resets_at_iso)
    if ts is None:
        return ""
    diff_sec = max(0, (ts - now_ms) // 1000)
    if diff_sec == 0:
        return "ahora"
    days = diff_sec // 86400
    hours = (diff_sec % 86400) // 3600
    mins = (diff_sec % 3600) // 60
    if days >= 1:
        return f"{days}d {hours}h" if hours else f"{days}d"
    if hours >= 1:
        return f"{hours}h {mins}m" if mins else f"{hours}h"
    return f"{max(1, mins)}m"


class RateTable:
    """Loads and caches API model token rates from T3 Code's usage-model-rates.json."""

    def __init__(self, rates_path: Path):
        self.rates_path = rates_path
        self._mtime: float = 0.0
        self._doc: dict[str, dict[str, Any]] = {}
        self._lookup_cache: dict[str, dict[str, float] | None] = {}

    def _reload_if_needed(self) -> None:
        if not self.rates_path.exists():
            return
        try:
            st = self.rates_path.stat()
            if st.st_mtime != self._mtime:
                with open(self.rates_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                self._doc = raw.get("document", raw) if isinstance(raw, dict) else {}
                self._mtime = st.st_mtime
                self._lookup_cache.clear()
        except Exception:
            pass

    def get_rate(self, model: str) -> dict[str, float] | None:
        self._reload_if_needed()
        if not model or not self._doc:
            return None
        if model in self._lookup_cache:
            return self._lookup_cache[model]

        base = model.split("/")[-1]
        candidates = [
            model,
            base,
            f"gemini/{base}",
            f"anthropic.{base}",
            f"anthropic/{base}",
            f"openai/{base}",
            f"azure_ai/{base}",
            f"deepseek/{base}",
            f"vertex_ai/{base}",
        ]
        found = None
        for cand in candidates:
            entry = self._doc.get(cand)
            if isinstance(entry, dict) and "input_cost_per_token" in entry:
                found = entry
                break

        if found is None:
            low_base = base.lower()
            for k, entry in self._doc.items():
                if not isinstance(entry, dict) or "input_cost_per_token" not in entry:
                    continue
                k_base = k.split("/")[-1].lower()
                if k_base.startswith("anthropic."):
                    k_base = k_base[len("anthropic."):]
                if k_base == low_base:
                    found = entry
                    break

        rate = None
        if found is not None:
            inp = float(found.get("input_cost_per_token") or 0.0)
            out = float(found.get("output_cost_per_token") or 0.0)
            cache_read = float(found.get("cache_read_input_token_cost") or (inp * 0.1))
            cache_create = float(found.get("cache_creation_input_token_cost") or (inp * 1.25))
            rate = {
                "input": inp,
                "output": out,
                "cache_read": cache_read,
                "cache_creation": cache_create,
            }
        self._lookup_cache[model] = rate
        return rate

    def calc_cost(self, ev: UsageEvent) -> float:
        if ev.explicit_cost_usd is not None and ev.explicit_cost_usd > 0:
            return ev.explicit_cost_usd
        rate = self.get_rate(ev.model)
        if not rate:
            return 0.0
        return (
            ev.uncached_input * rate["input"]
            + ev.cached_input * rate["cache_read"]
            + ev.cache_creation * rate["cache_creation"]
            + ev.output * rate["output"]
        )


class UsageAggregator:
    """Scans local provider stores (read-only) with file mtime caching and per-source health."""

    def __init__(
        self,
        paths: dict[str, Path] | None = None,
        cache_ttl_sec: float = 20.0,
        quota_stale_sec: int = QUOTA_STALE_SECONDS,
        agy_quota_ttl_sec: float = 180.0,
        agy_runner: Any | None = None,
    ):
        self.paths = dict(DEFAULT_PATHS)
        if paths:
            self.paths.update(paths)
        self.rates = RateTable(self.paths["t3_rates_json"])
        self.cache_ttl_sec = cache_ttl_sec
        self.quota_stale_sec = quota_stale_sec
        self.agy_quota_ttl_sec = agy_quota_ttl_sec
        self._agy_runner = agy_runner
        self._lock = threading.Lock()
        self._file_cache: dict[str, tuple[float, int, list[UsageEvent]]] = {}
        self._scan_cache: tuple[float, list[UsageEvent], dict[str, dict[str, Any]]] = (0.0, [], {})
        self._agy_quota_cache: tuple[float, int, list[dict[str, Any]]] | None = None

    # --- Readers ---

    def _read_claude_file(self, fp: str) -> list[UsageEvent]:
        by_key: dict[str, UsageEvent] = {}
        anon_events: list[UsageEvent] = []
        with open(fp, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if '"usage"' not in line or '"assistant"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                msg = obj.get("message")
                if not isinstance(msg, dict) or msg.get("role") != "assistant":
                    continue
                usage = msg.get("usage")
                if not isinstance(usage, dict):
                    continue
                ts = parse_iso_ms(obj.get("timestamp"))
                if ts is None:
                    continue
                model = str(msg.get("model") or "claude-unknown")
                ev = UsageEvent(
                    ts_ms=ts,
                    provider="claude",
                    model=model,
                    uncached_input=int(usage.get("input_tokens") or 0),
                    cached_input=int(usage.get("cache_read_input_tokens") or 0),
                    cache_creation=int(usage.get("cache_creation_input_tokens") or 0),
                    output=int(usage.get("output_tokens") or 0),
                    reasoning=int(((usage.get("output_tokens_details") or {}).get("thinking_tokens")) or 0),
                )
                msg_id = msg.get("id")
                req_id = obj.get("requestId")
                if msg_id or req_id:
                    key = f"{msg_id or ''}:{req_id or ''}"
                    prev = by_key.get(key)
                    if prev is None or ev.output >= prev.output:
                        by_key[key] = ev
                else:
                    anon_events.append(ev)
        return list(by_key.values()) + anon_events

    def _scan_claude(self) -> SourceReadResult:
        base = self.paths["claude_projects_dir"]
        if not base.exists():
            return SourceReadResult(ok=False, events=[], error="Directorio Claude no encontrado")
        events: list[UsageEvent] = []
        try:
            for fp in glob.glob(str(base / "**" / "*.jsonl"), recursive=True):
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                cached = self._file_cache.get(fp)
                if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
                    events.extend(cached[2])
                else:
                    evs = self._read_claude_file(fp)
                    self._file_cache[fp] = (st.st_mtime, st.st_size, evs)
                    events.extend(evs)
        except OSError as exc:
            return SourceReadResult(ok=False, events=[], error=str(exc))
        return SourceReadResult(ok=True, events=events)

    def _read_codex_file(self, fp: str) -> list[UsageEvent]:
        events: list[UsageEvent] = []
        current_model = "codex-unknown"
        prev_total: dict[str, int] | None = None
        with open(fp, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if "turn_context" not in line and "token_count" not in line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                t = obj.get("type")
                payload = obj.get("payload") or {}
                if t == "turn_context":
                    m = payload.get("model")
                    if m:
                        current_model = str(m)
                    continue
                if t == "event_msg" and payload.get("type") == "token_count":
                    info = payload.get("info")
                    if not isinstance(info, dict):
                        continue
                    tot = info.get("total_token_usage")
                    if not isinstance(tot, dict):
                        continue
                    cur_in = int(tot.get("input_tokens") or 0)
                    cur_cached = int(tot.get("cached_input_tokens") or 0)
                    cur_cw = int(tot.get("cache_write_input_tokens") or 0)
                    cur_out = int(tot.get("output_tokens") or 0)
                    cur_reas = int(tot.get("reasoning_output_tokens") or 0)
                    cur_sum = int(tot.get("total_tokens") or (cur_in + cur_out))

                    if prev_total is None:
                        d_in, d_cached, d_cw, d_out, d_reas = cur_in, cur_cached, cur_cw, cur_out, cur_reas
                    else:
                        if cur_sum <= prev_total["sum"]:
                            continue
                        d_in = max(0, cur_in - prev_total["in"])
                        d_cached = max(0, cur_cached - prev_total["cached"])
                        d_cw = max(0, cur_cw - prev_total["cw"])
                        d_out = max(0, cur_out - prev_total["out"])
                        d_reas = max(0, cur_reas - prev_total["reas"])

                    prev_total = {
                        "in": cur_in,
                        "cached": cur_cached,
                        "cw": cur_cw,
                        "out": cur_out,
                        "reas": cur_reas,
                        "sum": cur_sum,
                    }
                    if d_in == 0 and d_out == 0:
                        continue
                    ts = parse_iso_ms(obj.get("timestamp"))
                    if ts is None:
                        continue
                    uncached = max(0, d_in - d_cached - d_cw)
                    events.append(
                        UsageEvent(
                            ts_ms=ts,
                            provider="codex",
                            model=current_model,
                            uncached_input=uncached,
                            cached_input=d_cached,
                            cache_creation=d_cw,
                            output=d_out,
                            reasoning=d_reas,
                        )
                    )
        return events

    def _scan_codex(self) -> SourceReadResult:
        base = self.paths["codex_sessions_dir"]
        if not base.exists():
            return SourceReadResult(ok=False, events=[], error="Directorio Codex no encontrado")
        events: list[UsageEvent] = []
        try:
            for fp in glob.glob(str(base / "**" / "*.jsonl"), recursive=True):
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                cached = self._file_cache.get(fp)
                if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
                    events.extend(cached[2])
                else:
                    evs = self._read_codex_file(fp)
                    self._file_cache[fp] = (st.st_mtime, st.st_size, evs)
                    events.extend(evs)
        except OSError as exc:
            return SourceReadResult(ok=False, events=[], error=str(exc))
        return SourceReadResult(ok=True, events=events)

    def _scan_antigravity_t3(self) -> SourceReadResult:
        db = self.paths["t3_state_db"]
        if not db.exists():
            return SourceReadResult(ok=False, events=[], error="statev2.sqlite no encontrado")
        events: list[UsageEvent] = []
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3.0)
            try:
                cur = con.cursor()
                rows = cur.execute(
                    """
                    SELECT
                        COALESCE(pt.completed_at, pt.started_at),
                        COALESCE(
                            json_extract(pt.payload_json, '$.model'),
                            json_extract(r.payload_json, '$.modelSelection.model'),
                            'gemini-4-neon'
                        ),
                        json_extract(pt.payload_json, '$.turnTokenUsage.inputTokens'),
                        json_extract(pt.payload_json, '$.turnTokenUsage.cachedInputTokens'),
                        json_extract(pt.payload_json, '$.turnTokenUsage.cacheCreationTokens'),
                        json_extract(pt.payload_json, '$.turnTokenUsage.outputTokens'),
                        json_extract(pt.payload_json, '$.turnTokenUsage.reasoningTokens')
                    FROM orchestration_v2_projection_provider_turns pt
                    JOIN orchestration_v2_projection_provider_threads pth
                        ON pt.provider_thread_id = pth.provider_thread_id
                    LEFT JOIN orchestration_v2_projection_run_attempts ra
                        ON pt.run_attempt_id = ra.attempt_id
                    LEFT JOIN orchestration_v2_projection_runs r
                        ON ra.run_id = r.run_id
                    WHERE pth.provider = 'antigravity'
                      AND pt.payload_json LIKE '%turnTokenUsage%'
                    """
                ).fetchall()
                for ts_iso, model, inp, cached, cw, outp, reas in rows:
                    ts = parse_iso_ms(ts_iso)
                    if ts is None:
                        continue
                    inp_i = int(inp or 0)
                    cached_i = int(cached or 0)
                    cw_i = int(cw or 0)
                    outp_i = int(outp or 0)
                    reas_i = int(reas or 0)
                    if inp_i == 0 and outp_i == 0:
                        continue
                    uncached = max(0, inp_i - cached_i - cw_i)
                    events.append(
                        UsageEvent(
                            ts_ms=ts,
                            provider="antigravity",
                            model=str(model or "gemini-4-neon"),
                            uncached_input=uncached,
                            cached_input=cached_i,
                            cache_creation=cw_i,
                            output=outp_i,
                            reasoning=reas_i,
                        )
                    )
            finally:
                con.close()
        except sqlite3.Error as exc:
            return SourceReadResult(ok=False, events=[], error=f"SQLite error: {exc}")
        return SourceReadResult(ok=True, events=events)

    def _scan_opencode(self) -> SourceReadResult:
        db = self.paths["opencode_db"]
        if not db.exists():
            return SourceReadResult(ok=False, events=[], error="opencode.db no encontrado")
        events: list[UsageEvent] = []
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3.0)
            try:
                cur = con.cursor()
                tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                table_name = "session_message" if "session_message" in tables else ("message" if "message" in tables else None)
                if not table_name:
                    return SourceReadResult(ok=False, events=[], error="Tabla OpenCode no encontrada")
                rows = cur.execute(
                    f"""
                    SELECT time_created, data
                    FROM {table_name}
                    WHERE data LIKE '%"tokens"%'
                    """
                ).fetchall()
                for time_created, data_str in rows:
                    try:
                        d = json.loads(data_str)
                    except Exception:
                        continue
                    role = d.get("role")
                    if role is not None and role != "assistant":
                        continue
                    toks = d.get("tokens")
                    if not isinstance(toks, dict):
                        continue
                    inp_i = int(toks.get("input") or 0)
                    outp_raw = int(toks.get("output") or 0)
                    reas_i = int(toks.get("reasoning") or 0)
                    outp_i = outp_raw + reas_i
                    cache = toks.get("cache") if isinstance(toks.get("cache"), dict) else {}
                    cached_i = int(cache.get("read") or 0)
                    cw_i = int(cache.get("write") or 0)
                    if inp_i == 0 and cached_i == 0 and outp_i == 0:
                        continue
                    ts = int(time_created or 0)
                    if ts < 10_000_000_000:
                        ts *= 1000
                    model_obj = d.get("model")
                    if isinstance(model_obj, dict):
                        prov_prefix = model_obj.get("providerID")
                        model_id = str(model_obj.get("id") or "opencode-unknown")
                    else:
                        prov_prefix = d.get("providerID")
                        model_id = str(d.get("modelID") or "opencode-unknown")
                    model = f"{prov_prefix}/{model_id}" if prov_prefix and "/" not in model_id else model_id
                    cost_val = d.get("cost")
                    explicit_cost = float(cost_val) if isinstance(cost_val, (int, float)) and cost_val > 0 else None
                    events.append(
                        UsageEvent(
                            ts_ms=ts,
                            provider="opencode",
                            model=model,
                            uncached_input=inp_i,
                            cached_input=cached_i,
                            cache_creation=cw_i,
                            output=outp_i,
                            reasoning=reas_i,
                            explicit_cost_usd=explicit_cost,
                        )
                    )
            finally:
                con.close()
        except sqlite3.Error as exc:
            return SourceReadResult(ok=False, events=[], error=f"SQLite error: {exc}")
        return SourceReadResult(ok=True, events=events)

    def _run_agy_usage_json(self) -> dict[str, Any] | None:
        if self._agy_runner is not None:
            return self._agy_runner()
        agy_path = self.paths.get("agy_bin")
        exe = str(agy_path) if agy_path and Path(agy_path).exists() else shutil.which("agy")
        if not exe:
            return None
        try:
            proc = subprocess.run(
                [exe, "usage", "--json"],
                capture_output=True,
                text=True,
                timeout=12,
                check=False,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return None
            return json.loads(proc.stdout)
        except Exception:
            return None

    def _read_antigravity_cli_quota(self, now_ms: int, force: bool = False) -> dict[str, Any] | None:
        mono = time.monotonic()
        cached = self._agy_quota_cache
        raw_windows: list[dict[str, Any]] | None = None
        checked_ms: int | None = None

        if not force and cached is not None and (mono - cached[0]) < self.agy_quota_ttl_sec:
            checked_ms = cached[1]
            raw_windows = cached[2]
        else:
            payload = self._run_agy_usage_json()
            if isinstance(payload, dict) and payload.get("status") == "SUCCESS":
                groups = (((payload.get("command") or {}).get("data") or {}).get("groups")) or []
                parsed_windows: list[dict[str, Any]] = []
                for g in groups:
                    g_name = str(g.get("name") or "")
                    g_short = "Gemini" if "gemini" in g_name.lower() else ("3P" if ("claude" in g_name.lower() or "gpt" in g_name.lower()) else g_name)
                    for b in g.get("buckets") or []:
                        rem_frac = b.get("remaining_fraction")
                        if rem_frac is None:
                            continue
                        rem_pct = round(max(0.0, min(100.0, float(rem_frac) * 100.0)), 1)
                        used_pct = round(max(0.0, 100.0 - rem_pct), 1)
                        win_key = str(b.get("window") or "")
                        win_label = "7d" if win_key == "weekly" else ("5h" if win_key == "5h" else win_key)
                        win_mins = 10080 if win_key == "weekly" else (300 if win_key == "5h" else 0)
                        reset_raw = b.get("reset_time")
                        # Ignore unset Unix epoch timestamps (1970-01-01T00:00:00Z)
                        reset_ms = parse_iso_ms(reset_raw)
                        resets_at = reset_raw if (reset_ms is not None and reset_ms > 86_400_000) else None
                        parsed_windows.append(
                            {
                                "id": str(b.get("id") or f"{g_short.lower()}-{win_label}"),
                                "kind": win_key or "window",
                                "label": f"{g_short} · {win_label}",
                                "used_percent": used_pct,
                                "remaining_percent": rem_pct,
                                "resets_at": resets_at,
                                "window_mins": win_mins,
                            }
                        )
                if parsed_windows:
                    checked_ms = now_ms
                    raw_windows = parsed_windows
                    self._agy_quota_cache = (mono, checked_ms, parsed_windows)
            elif cached is not None:
                # Fall back to last known good snapshot on transient CLI/network error
                checked_ms = cached[1]
                raw_windows = cached[2]

        if not raw_windows or checked_ms is None:
            return None

        age_sec = max(0, (now_ms - checked_ms) // 1000)
        is_stale = age_sec > self.quota_stale_sec
        windows_with_delta = []
        for w in raw_windows:
            w_copy = dict(w)
            w_copy["resets_in"] = format_reset_delta(w.get("resets_at"), now_ms)
            windows_with_delta.append(w_copy)

        return {
            "available": True,
            "state": "stale" if is_stale else "fresh",
            "checked_at": datetime.fromtimestamp(checked_ms / 1000.0, tz=timezone.utc).isoformat(),
            "age_sec": age_sec,
            "age_text": format_age_short(age_sec),
            "windows": windows_with_delta,
        }

    def _read_quotas(self, now_ms: int, force: bool = False) -> dict[str, dict[str, Any]]:
        caches_dir = self.paths["t3_caches_dir"]
        result: dict[str, dict[str, Any]] = {}
        for prov, meta in PROVIDER_META.items():
            p = caches_dir / meta["cache_file"]
            entry: dict[str, Any] = {
                "available": False,
                "state": "unavailable",
                "checked_at": None,
                "age_sec": None,
                "age_text": None,
                "windows": [],
            }
            if p.exists():
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        d = json.load(f)
                    ul = d.get("usageLimits")
                    if isinstance(ul, dict) and isinstance(ul.get("windows"), list) and ul["windows"]:
                        checked_at = ul.get("checkedAt")
                        checked_ms = parse_iso_ms(checked_at)
                        age_sec = max(0, (now_ms - checked_ms) // 1000) if checked_ms is not None else None
                        is_stale = age_sec is not None and age_sec > self.quota_stale_sec
                        entry["available"] = True
                        entry["state"] = "stale" if is_stale else "fresh"
                        entry["checked_at"] = checked_at
                        entry["age_sec"] = age_sec
                        entry["age_text"] = format_age_short(age_sec) if age_sec is not None else None
                        for w in ul["windows"]:
                            used = max(0.0, min(100.0, float(w.get("usedPercent") or 0.0)))
                            rem = round(max(0.0, 100.0 - used), 1)
                            resets_at = w.get("resetsAt")
                            entry["windows"].append(
                                {
                                    "id": str(w.get("id") or ""),
                                    "kind": str(w.get("kind") or ""),
                                    "label": str(w.get("label") or w.get("kind") or ""),
                                    "used_percent": round(used, 1),
                                    "remaining_percent": rem,
                                    "resets_at": resets_at,
                                    "resets_in": format_reset_delta(resets_at, now_ms),
                                    "window_mins": int(w.get("windowDurationMins") or 0),
                                }
                            )
                except Exception:
                    pass
            if prov == "antigravity" and not entry["available"]:
                cli_q = self._read_antigravity_cli_quota(now_ms, force=force)
                if cli_q is not None:
                    entry = cli_q
            result[prov] = entry
        return result

    def _load_all_events(self, force: bool = False) -> tuple[list[UsageEvent], dict[str, dict[str, Any]]]:
        now = time.monotonic()
        with self._lock:
            if not force and self._scan_cache[2] and (now - self._scan_cache[0]) < self.cache_ttl_sec:
                return self._scan_cache[1], self._scan_cache[2]
            readers = {
                "antigravity": self._scan_antigravity_t3,
                "claude": self._scan_claude,
                "codex": self._scan_codex,
                "opencode": self._scan_opencode,
            }
            events: list[UsageEvent] = []
            source_status: dict[str, dict[str, Any]] = {}
            for prov, fn in readers.items():
                res = fn()
                source_status[prov] = {"ok": res.ok, "error": res.error}
                if res.ok:
                    events.extend(res.events)
            self._scan_cache = (now, events, source_status)
            return events, source_status

    def _range_cutoff_ms(self, range_key: str, now_dt: datetime) -> int:
        local_midnight = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        if range_key == "today":
            return int(local_midnight.timestamp() * 1000)
        if range_key == "7d":
            return int((local_midnight - timedelta(days=6)).timestamp() * 1000)
        if range_key == "30d":
            return int((local_midnight - timedelta(days=29)).timestamp() * 1000)
        return 0

    def get_snapshot(
        self,
        range_key: str = "7d",
        now_dt: datetime | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        if range_key not in RANGES:
            range_key = "7d"
        if now_dt is None:
            now_dt = datetime.now().astimezone()
        now_ms = int(now_dt.timestamp() * 1000)
        cutoff_ms = self._range_cutoff_ms(range_key, now_dt)

        all_events, source_status = self._load_all_events(force=force)
        quotas = self._read_quotas(now_ms, force=force)
        return self._build_snapshot_from_loaded(range_key, now_dt, now_ms, cutoff_ms, all_events, source_status, quotas)

    def get_all_range_snapshots(
        self,
        now_dt: datetime | None = None,
        force: bool = True,
        force_cli_quota: bool = False,
    ) -> dict[str, dict[str, Any]]:
        if now_dt is None:
            now_dt = datetime.now().astimezone()
        now_ms = int(now_dt.timestamp() * 1000)
        all_events, source_status = self._load_all_events(force=force)
        quotas = self._read_quotas(now_ms, force=force_cli_quota)
        out: dict[str, dict[str, Any]] = {}
        for rk in RANGES:
            cutoff_ms = self._range_cutoff_ms(rk, now_dt)
            out[rk] = self._build_snapshot_from_loaded(rk, now_dt, now_ms, cutoff_ms, all_events, source_status, quotas)
        return out

    def _build_snapshot_from_loaded(
        self,
        range_key: str,
        now_dt: datetime,
        now_ms: int,
        cutoff_ms: int,
        all_events: list[UsageEvent],
        source_status: dict[str, dict[str, Any]],
        quotas: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        filtered = [ev for ev in all_events if ev.ts_ms >= cutoff_ms]

        totals = {
            "cost_usd": 0.0,
            "tokens": 0,
            "uncached_input": 0,
            "cached_input": 0,
            "cache_creation": 0,
            "output": 0,
            "reasoning": 0,
            "turns": 0,
        }

        prov_acc: dict[str, dict[str, Any]] = {}
        for p in PROVIDER_ORDER:
            prov_acc[p] = {
                "id": p,
                "name": PROVIDER_META[p]["name"],
                "accent": PROVIDER_META[p]["accent"],
                "cost_usd": 0.0,
                "tokens": 0,
                "uncached_input": 0,
                "cached_input": 0,
                "cache_creation": 0,
                "output": 0,
                "reasoning": 0,
                "turns": 0,
                "models": defaultdict(lambda: {"tokens": 0, "cost_usd": 0.0, "turns": 0, "input": 0, "cached": 0, "output": 0}),
            }

        daily_acc: dict[str, dict[str, Any]] = defaultdict(
            lambda: {"tokens": 0, "cost_usd": 0.0, "by_provider": defaultdict(float)}
        )

        local_tz = now_dt.tzinfo or timezone.utc
        for ev in filtered:
            cost = self.rates.calc_cost(ev)
            toks = ev.total_tokens

            totals["cost_usd"] += cost
            totals["tokens"] += toks
            totals["uncached_input"] += ev.uncached_input
            totals["cached_input"] += ev.cached_input
            totals["cache_creation"] += ev.cache_creation
            totals["output"] += ev.output
            totals["reasoning"] += ev.reasoning
            totals["turns"] += 1

            pa = prov_acc.get(ev.provider)
            if pa is not None:
                pa["cost_usd"] += cost
                pa["tokens"] += toks
                pa["uncached_input"] += ev.uncached_input
                pa["cached_input"] += ev.cached_input
                pa["cache_creation"] += ev.cache_creation
                pa["output"] += ev.output
                pa["reasoning"] += ev.reasoning
                pa["turns"] += 1
                ma = pa["models"][ev.model]
                ma["tokens"] += toks
                ma["cost_usd"] += cost
                ma["turns"] += 1
                ma["input"] += ev.uncached_input
                ma["cached"] += ev.cached_input + ev.cache_creation
                ma["output"] += ev.output

            day_str = datetime.fromtimestamp(ev.ts_ms / 1000.0, tz=local_tz).strftime("%Y-%m-%d")
            da = daily_acc[day_str]
            da["tokens"] += toks
            da["cost_usd"] += cost
            da["by_provider"][ev.provider] += cost

        providers_out: list[dict[str, Any]] = []
        models_flat: list[dict[str, Any]] = []
        widget_rows: list[dict[str, Any]] = []
        unavailable_sources: list[str] = []

        for p in PROVIDER_ORDER:
            pa = prov_acc[p]
            q = quotas[p]
            src = source_status.get(p, {"ok": True, "error": None})
            src_ok = bool(src["ok"])
            if not src_ok:
                unavailable_sources.append(pa["name"])

            model_list = []
            for m_id, m_stats in sorted(pa["models"].items(), key=lambda kv: (-kv[1]["cost_usd"], -kv[1]["tokens"])):
                row = {
                    "id": m_id,
                    "label": short_model_name(m_id),
                    "provider": p,
                    "provider_name": pa["name"],
                    "accent": pa["accent"],
                    "tokens": m_stats["tokens"],
                    "tokens_text": format_tokens(m_stats["tokens"]),
                    "cost_usd": round(m_stats["cost_usd"], 4),
                    "cost_text": format_usd(m_stats["cost_usd"]),
                    "turns": m_stats["turns"],
                    "input": m_stats["input"],
                    "cached": m_stats["cached"],
                    "output": m_stats["output"],
                }
                model_list.append(row)
                models_flat.append(row)

            top_model_label = model_list[0]["label"] if model_list else PROVIDER_META[p]["subtitle_default"]
            cost_share_pct = (
                round((pa["cost_usd"] / totals["cost_usd"]) * 100.0, 1)
                if totals["cost_usd"] > 0
                else (round((pa["tokens"] / totals["tokens"]) * 100.0, 1) if totals["tokens"] > 0 else 0.0)
            )

            # Determine honest row state: fresh | stale | unavailable
            if not src_ok and not q["available"]:
                row_state = "unavailable"
            elif q["available"] and q["state"] == "stale":
                row_state = "stale"
            elif not src_ok:
                row_state = "stale"
            else:
                row_state = "fresh"

            providers_out.append(
                {
                    "id": p,
                    "name": pa["name"],
                    "accent": pa["accent"],
                    "state": row_state,
                    "source_ok": src_ok,
                    "source_error": src.get("error"),
                    "top_model": top_model_label,
                    "cost_usd": round(pa["cost_usd"], 4) if src_ok else None,
                    "cost_text": format_usd(pa["cost_usd"]) if src_ok else "N/D",
                    "tokens": pa["tokens"] if src_ok else None,
                    "tokens_text": format_tokens(pa["tokens"]) if src_ok else "N/D",
                    "uncached_input": pa["uncached_input"],
                    "cached_input": pa["cached_input"],
                    "cache_creation": pa["cache_creation"],
                    "output": pa["output"],
                    "reasoning": pa["reasoning"],
                    "turns": pa["turns"],
                    "cost_share_percent": cost_share_pct,
                    "quota": q,
                    "models": model_list,
                }
            )

            # Pre-formatted widget row:
            # Rule from micr-usage-widget: ONLY draw a progress bar when a real allowance exists!
            if not src_ok and not q["available"]:
                has_bar = False
                bar_pct = None
                bar_mode = "none"
                quota_text = "No disponible (error al leer fuente local)"
                metric_tokens = "N/D"
                metric_cost = "N/D"
            elif q["available"] and q["windows"]:
                ordered_w = sorted(q["windows"], key=lambda w: (w["remaining_percent"], w["window_mins"]))
                primary_w = ordered_w[0]
                has_bar = True
                bar_pct = max(0, min(100, int(round(primary_w["remaining_percent"]))))
                bar_mode = "quota_remaining"
                parts = []
                for w in ordered_w[:2]:
                    short_lbl = (
                        w["label"]
                        .replace("Go · ", "")
                        .replace("Gemini · ", "")
                        .replace("Session", "5h")
                        .replace("Weekly", "7d")
                        .replace("Monthly", "Mes")
                    )
                    reset_part = f" ({w['resets_in']})" if w["resets_in"] else ""
                    parts.append(f"{int(round(w['remaining_percent']))}% {short_lbl}{reset_part}")
                quota_text = " · ".join(parts)
                if q["state"] == "stale" and q["age_text"]:
                    quota_text = f"⚠ hace {q['age_text']} · {quota_text}"
                metric_tokens = f"{format_tokens(pa['tokens'])} tok" if src_ok else "N/D"
                metric_cost = format_usd(pa["cost_usd"]) if src_ok else "N/D"
            else:
                # No reported quota (e.g. Antigravity): show raw tokens/cost with NO progress bar
                has_bar = False
                bar_pct = None
                bar_mode = "none"
                quota_text = f"Sin cuota local · {int(round(cost_share_pct))}% del gasto API"
                metric_tokens = f"{format_tokens(pa['tokens'])} tok"
                metric_cost = format_usd(pa["cost_usd"])

            widget_rows.append(
                {
                    "id": p,
                    "name": pa["name"],
                    "model": top_model_label,
                    "accent": pa["accent"],
                    "state": row_state,
                    "has_bar": has_bar,
                    "tokens_text": metric_tokens,
                    "cost_text": metric_cost,
                    "bar_percent": bar_pct,
                    "bar_mode": bar_mode,
                    "quota_text": quota_text,
                }
            )

        models_flat.sort(key=lambda m: (-m["cost_usd"], -m["tokens"]))

        daily_out = []
        for day_str in sorted(daily_acc.keys()):
            d = daily_acc[day_str]
            daily_out.append(
                {
                    "date": day_str,
                    "tokens": d["tokens"],
                    "cost_usd": round(d["cost_usd"], 4),
                    "by_provider": {k: round(v, 4) for k, v in d["by_provider"].items()},
                }
            )

        range_labels = {"today": "Hoy", "7d": "7 días", "30d": "30 días", "all": "Total"}
        partial = len(unavailable_sources) > 0

        return {
            "spec_version": SPEC_VERSION,
            "generated_at": now_dt.isoformat(),
            "generated_at_hhmm": now_dt.strftime("%H:%M"),
            "host": os.uname().nodename,
            "range": range_key,
            "range_label": range_labels.get(range_key, range_key),
            "partial": partial,
            "unavailable_sources": unavailable_sources,
            "totals": {
                "label": "Total conocido" if partial else "Coste API equiv.",
                "cost_usd": round(totals["cost_usd"], 4),
                "cost_text": format_usd(totals["cost_usd"]),
                "tokens": totals["tokens"],
                "tokens_text": f"{format_tokens(totals['tokens'])} tok",
                "uncached_input": totals["uncached_input"],
                "cached_input": totals["cached_input"],
                "cache_creation": totals["cache_creation"],
                "output": totals["output"],
                "reasoning": totals["reasoning"],
                "turns": totals["turns"],
            },
            "providers": providers_out,
            "models": models_flat,
            "daily": daily_out,
            "widget_rows": widget_rows,
        }


class SnapshotStore:
    """Background collector writing atomic JSON snapshots so HTTP reads never block on SQLite."""

    def __init__(
        self,
        aggregator: UsageAggregator,
        refresh_interval_sec: float = 60.0,
        snapshot_file: Path | None = None,
    ):
        self.aggregator = aggregator
        self.refresh_interval_sec = refresh_interval_sec
        self.snapshot_file = snapshot_file or aggregator.paths["snapshot_file"]
        self._lock = threading.Lock()
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def refresh_now(self, force_cli_quota: bool = False) -> dict[str, dict[str, Any]]:
        snaps = self.aggregator.get_all_range_snapshots(force=True, force_cli_quota=force_cli_quota)
        with self._lock:
            self._snapshots = snaps
        self._write_atomic(snaps)
        return snaps

    def _write_atomic(self, snaps: dict[str, dict[str, Any]]) -> None:
        try:
            self.snapshot_file.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".snap-", suffix=".json", dir=str(self.snapshot_file.parent))
            try:
                os.chmod(tmp_name, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(snaps, f, ensure_ascii=False)
                os.replace(tmp_name, self.snapshot_file)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        except OSError:
            pass

    def start(self) -> None:
        self.refresh_now()
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="snapshot-collector", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _loop(self) -> None:
        while not self._stop_event.wait(self.refresh_interval_sec):
            try:
                self.refresh_now()
            except Exception:
                pass

    def get(self, range_key: str = "7d", force: bool = False) -> dict[str, Any]:
        if range_key not in RANGES:
            range_key = "7d"
        if force:
            snaps = self.refresh_now(force_cli_quota=True)
            return snaps[range_key]
        with self._lock:
            if range_key in self._snapshots:
                return self._snapshots[range_key]
        snaps = self.refresh_now()
        return snaps[range_key]


if __name__ == "__main__":
    agg = UsageAggregator()
    snap = agg.get_snapshot("7d")
    print(json.dumps({
        "spec_version": snap["spec_version"],
        "totals": snap["totals"],
        "widget_rows": snap["widget_rows"],
    }, indent=2, ensure_ascii=False))
