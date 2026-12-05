"""Host settings, quota-exhausted detection, reset-time countdown parser, and persistence."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from agentctl.core.store import global_plugin_dir
from agentctl.models import utc_now_iso

DEFAULT_HOST_SETTINGS: dict[str, Any] = {
    "autopilot_enabled": True,
    "quota_policy": "ask",  # "ask" | "wait" | "switch"
    "probe_interval_sec": 300,
    "compact_sidebar": True,
    "approval_mode": "complex",  # "complex" | "always" | "never"
}

_QUOTA_ERROR_RE = re.compile(
    r"usage limit|rate.?limit|quota|resource_exhausted|\b429\b|credits|billing|too many requests|hit your .*limit",
    re.IGNORECASE,
)

_MONTH_MAP: dict[str, int] = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}


def host_settings_path() -> Path:
    return global_plugin_dir() / "host_settings.json"


def quota_state_path() -> Path:
    return global_plugin_dir() / "quota_state.json"


def is_quota_error(err: str | None) -> bool:
    return bool(err and _QUOTA_ERROR_RE.search(err))


def load_host_settings() -> dict[str, Any]:
    settings = dict(DEFAULT_HOST_SETTINGS)
    path = host_settings_path()
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if isinstance(data.get("autopilot_enabled"), bool):
                    settings["autopilot_enabled"] = data["autopilot_enabled"]
                if data.get("quota_policy") in ("ask", "wait", "switch"):
                    settings["quota_policy"] = data["quota_policy"]
                if isinstance(data.get("probe_interval_sec"), (int, float)) and data["probe_interval_sec"] >= 15:
                    settings["probe_interval_sec"] = int(data["probe_interval_sec"])
                if isinstance(data.get("compact_sidebar"), bool):
                    settings["compact_sidebar"] = data["compact_sidebar"]
                if data.get("approval_mode") in ("complex", "always", "never"):
                    settings["approval_mode"] = data["approval_mode"]
        except Exception:
            pass
    return settings


def save_host_settings(patch: dict[str, Any]) -> dict[str, Any]:
    current = load_host_settings()
    if "autopilot_enabled" in patch and isinstance(patch["autopilot_enabled"], bool):
        current["autopilot_enabled"] = patch["autopilot_enabled"]
    if patch.get("quota_policy") in ("ask", "wait", "switch"):
        current["quota_policy"] = patch["quota_policy"]
    if isinstance(patch.get("probe_interval_sec"), (int, float)) and patch["probe_interval_sec"] >= 15:
        current["probe_interval_sec"] = int(patch["probe_interval_sec"])
    if "compact_sidebar" in patch and isinstance(patch["compact_sidebar"], bool):
        current["compact_sidebar"] = patch["compact_sidebar"]
    if patch.get("approval_mode") in ("complex", "always", "never"):
        current["approval_mode"] = patch["approval_mode"]

    path = host_settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return current


def _local_tz():
    return datetime.now().astimezone().tzinfo or timezone.utc


def parse_quota_reset_info(error_text: str | None, *, now: datetime | None = None) -> dict[str, Any]:
    """Parse quota reset timestamp / remaining duration from CLI error output.

    Supports formats such as:
      - Codex: "try again at Dec 5th, 2026 12:11 AM"
      - Date/time: "resets at Dec 5, 2026 3:30 PM", "try again at 2026-12-05 00:11"
      - ISO 8601: "2026-12-05T00:11:00Z"
      - Time-only: "try again at 4:30 PM" / "resets at 18:00"
      - Relative durations: "in 2 days 3 hours 15 minutes", "retry after 45s", "3小时20分后"
    """
    text = str(error_text or "").strip()
    ref_now = (now or datetime.now(_local_tz())).astimezone(_local_tz())
    result: dict[str, Any] = {
        "has_exact_time": False,
        "resume_at": None,
        "resume_at_epoch": None,
        "remaining_sec": None,
        "source_hint": None,
    }
    if not text:
        return result

    # 1. Explicit English Month Day[, Year] [HH:MM [AM/PM]] [UTC/GMT]
    # e.g. "Dec 5th, 2026 12:11 AM" or "December 5, 2026, 3:45 PM UTC"
    m_date = re.search(
        r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
        r"Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+"
        r"(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(\d{4}))?"
        r"(?:[,\s]+(?:at\s+)?(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)?)?"
        r"(?:\s*(UTC|GMT|Z))?",
        text,
        re.IGNORECASE,
    )
    if m_date:
        mon_str, day_str, year_str, hh_str, mm_str, ss_str, ampm, tz_tag = m_date.groups()
        month = _MONTH_MAP.get(mon_str.lower(), 1)
        day = int(day_str)
        year = int(year_str) if year_str else ref_now.year
        hour = int(hh_str) if hh_str else 0
        minute = int(mm_str) if mm_str else 0
        second = int(ss_str) if ss_str else 0
        if ampm:
            ap = ampm.upper()
            if ap == "PM" and hour < 12:
                hour += 12
            elif ap == "AM" and hour == 12:
                hour = 0
        tz = timezone.utc if tz_tag else ref_now.tzinfo
        try:
            dt = datetime(year, month, day, hour, minute, second, tzinfo=tz)
            if not year_str and dt < ref_now - timedelta(minutes=5):
                dt = datetime(year + 1, month, day, hour, minute, second, tzinfo=tz)
            dt_local = dt.astimezone(ref_now.tzinfo)
            rem = max(0, int((dt_local - ref_now).total_seconds()))
            result.update(
                has_exact_time=True,
                resume_at=dt_local.isoformat(),
                resume_at_epoch=dt_local.timestamp(),
                remaining_sec=rem,
                source_hint=m_date.group(0).strip(),
            )
            return result
        except ValueError:
            pass

    # 2. ISO 8601 timestamp (e.g. 2026-12-05T00:11:00Z or 2026-12-05 00:11:00)
    m_iso = re.search(
        r"\b(\d{4}-\d{2}-\d{2})[T\s](\d{2}:\d{2}(?::\d{2})?)(Z|[+-]\d{2}:?\d{2})?\b",
        text,
    )
    if m_iso:
        date_part, time_part, tz_part = m_iso.groups()
        iso_str = f"{date_part}T{time_part}"
        if tz_part:
            iso_str += "+00:00" if tz_part == "Z" else tz_part
        try:
            dt = datetime.fromisoformat(iso_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ref_now.tzinfo)
            dt_local = dt.astimezone(ref_now.tzinfo)
            rem = max(0, int((dt_local - ref_now).total_seconds()))
            result.update(
                has_exact_time=True,
                resume_at=dt_local.isoformat(),
                resume_at_epoch=dt_local.timestamp(),
                remaining_sec=rem,
                source_hint=m_iso.group(0).strip(),
            )
            return result
        except ValueError:
            pass

    # 3. Relative duration in English or Chinese (e.g. "in 2 hours 15 minutes", "retry after 45s", "3小时20分钟后")
    rel_window = re.search(
        r"(?:try again|retry|resets?|available|wait|cooldown|恢复|重试|等待|冷却)\s*(?:in|after)?\s*([^\n.;,。；，]{2,50})",
        text,
        re.IGNORECASE,
    )
    dur_target = rel_window.group(1) if rel_window else text
    total_sec = 0
    matched_units = False
    for pat, mult in (
        (r"(\d+)\s*(?:days?|d\b|天)", 86400),
        (r"(\d+)\s*(?:hours?|hrs?|h\b|小时)", 3600),
        (r"(\d+)\s*(?:minutes?|mins?|m\b|分钟|分)", 60),
        (r"(\d+)\s*(?:seconds?|secs?|s\b|秒)", 1),
    ):
        m_u = re.search(pat, dur_target, re.IGNORECASE)
        if m_u:
            total_sec += int(m_u.group(1)) * mult
            matched_units = True
    if matched_units and total_sec > 0:
        dt_local = ref_now + timedelta(seconds=total_sec)
        result.update(
            has_exact_time=True,
            resume_at=dt_local.isoformat(),
            resume_at_epoch=dt_local.timestamp(),
            remaining_sec=total_sec,
            source_hint=dur_target.strip()[:48],
        )
        return result

    # 4. Time-of-day only ("try again at 12:11 AM" / "at 18:30")
    m_tod = re.search(
        r"(?:try again|resets?|available|until|at)\s+(?:at\s+)?(\d{1,2}):(\d{2})\s*(AM|PM)?(?:\s*(UTC|GMT))?",
        text,
        re.IGNORECASE,
    )
    if m_tod:
        hh_str, mm_str, ampm, tz_tag = m_tod.groups()
        hour = int(hh_str)
        minute = int(mm_str)
        if ampm:
            ap = ampm.upper()
            if ap == "PM" and hour < 12:
                hour += 12
            elif ap == "AM" and hour == 12:
                hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            tz = timezone.utc if tz_tag else ref_now.tzinfo
            base_now = ref_now.astimezone(tz)
            dt = base_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if dt <= base_now:
                # If the reset clock time just passed (within 10 min), the backend
                # window is rolling over now; retry shortly instead of rolling +24h.
                if (base_now - dt) <= timedelta(minutes=10):
                    dt = base_now + timedelta(seconds=60)
                else:
                    dt += timedelta(days=1)
            dt_local = dt.astimezone(ref_now.tzinfo)
            rem = max(0, int((dt_local - ref_now).total_seconds()))
            result.update(
                has_exact_time=True,
                resume_at=dt_local.isoformat(),
                resume_at_epoch=dt_local.timestamp(),
                remaining_sec=rem,
                source_hint=m_tod.group(0).strip(),
            )
            return result

    return result


def format_countdown_zh(remaining_sec: int | float | None) -> str:
    if remaining_sec is None:
        return "未返回精确恢复时间（将定时自动检测）"
    sec = max(0, int(remaining_sec))
    if sec == 0:
        return "即将恢复 / 已到恢复时间"
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    if days > 0:
        return f"{days} 天 {hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _read_quota_map() -> dict[str, dict[str, Any]]:
    path = quota_state_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                str(k).lower(): v
                for k, v in data.items()
                if isinstance(v, dict)
            }
    except Exception:
        pass
    return {}


def _write_quota_map(data: dict[str, dict[str, Any]]) -> None:
    path = quota_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def record_quota_exhausted(
    agent: str,
    error_text: str | None,
    *,
    workflow_id: str | None = None,
    step_id: str | None = None,
    task_id: str | None = None,
    mode: str = "awaiting_decision",  # awaiting_decision | waiting | exhausted
) -> dict[str, Any]:
    key = agent.strip().lower()
    parsed = parse_quota_reset_info(error_text)
    entry: dict[str, Any] = {
        "agent": key,
        "exhausted": True,
        "mode": mode,
        "detected_at": utc_now_iso(),
        "has_exact_time": parsed["has_exact_time"],
        "resume_at": parsed["resume_at"],
        "resume_at_epoch": parsed["resume_at_epoch"],
        "source_hint": parsed["source_hint"],
        "raw_error": str(error_text or "")[:400],
        "workflow_id": workflow_id,
        "step_id": step_id,
        "task_id": task_id,
    }
    qmap = _read_quota_map()
    qmap[key] = entry
    _write_quota_map(qmap)
    return entry


def update_quota_mode(agent: str, mode: str, *, workflow_id: str | None = None) -> dict[str, Any] | None:
    key = agent.strip().lower()
    qmap = _read_quota_map()
    entry = qmap.get(key)
    if not entry:
        return None
    entry["mode"] = mode
    if workflow_id is not None:
        entry["workflow_id"] = workflow_id
    entry["updated_at"] = utc_now_iso()
    qmap[key] = entry
    _write_quota_map(qmap)
    return entry


def clear_quota_state(agent: str | None = None) -> list[str]:
    qmap = _read_quota_map()
    if agent is None or agent == "all":
        cleared = list(qmap.keys())
        _write_quota_map({})
        return cleared
    key = agent.strip().lower()
    if key in qmap:
        del qmap[key]
        _write_quota_map(qmap)
        return [key]
    return []


def load_quota_states() -> dict[str, dict[str, Any]]:
    now_ts = datetime.now(timezone.utc).timestamp()
    qmap = _read_quota_map()
    items: list[tuple[str, dict[str, Any]]] = []
    for key, entry in qmap.items():
        item = dict(entry)
        item.setdefault("agent", key)
        epoch = item.get("resume_at_epoch")
        if isinstance(epoch, (int, float)):
            rem = max(0, int(epoch - now_ts))
            item["remaining_sec"] = rem
            item["expired"] = rem == 0
            item["countdown_zh"] = format_countdown_zh(rem)
        else:
            item["remaining_sec"] = None
            item["expired"] = False
            item["countdown_zh"] = format_countdown_zh(None)
        items.append((key, item))
    items.sort(key=lambda pair: str(pair[1].get("detected_at") or ""), reverse=True)
    return dict(items)


def find_gemini_desktop_exe() -> Path | None:
    local_app = os.environ.get("LOCALAPPDATA")
    candidates = [
        Path(local_app) / "Google" / "Gemini" / "Gemini.exe" if local_app else None,
        Path.home() / "AppData" / "Local" / "Google" / "Gemini" / "Gemini.exe",
    ]
    for p in candidates:
        if p and p.is_file():
            return p
    return None


def _format_window_telemetry(raw_win: dict[str, Any] | None, now_ts: float) -> dict[str, Any] | None:
    if not isinstance(raw_win, dict):
        return None
    used = float(raw_win.get("used_percent") or 0.0)
    used = max(0.0, min(100.0, used))
    win_min = int(raw_win.get("window_minutes") or 0)
    resets_at = raw_win.get("resets_at")
    reset_epoch = float(resets_at) if isinstance(resets_at, (int, float)) else None
    expired = bool(reset_epoch is not None and now_ts >= reset_epoch)
    rem_sec = max(0, int(reset_epoch - now_ts)) if reset_epoch is not None else None
    remaining_pct = 100.0 if expired else round(max(0.0, 100.0 - used), 1)
    label = f"{win_min // 1440}天" if win_min >= 1440 else (f"{win_min // 60}小时" if win_min >= 60 else f"{win_min}分")
    reset_iso = (
        datetime.fromtimestamp(reset_epoch, tz=_local_tz()).isoformat(timespec="seconds")
        if reset_epoch is not None
        else None
    )
    return {
        "label": label,
        "window_minutes": win_min,
        "used_percent": round(0.0 if expired else used, 1),
        "remaining_percent": remaining_pct,
        "resets_at_epoch": reset_epoch,
        "resets_at": reset_iso,
        "remaining_sec": rem_sec,
        "countdown_zh": "已重置" if expired else format_countdown_zh(rem_sec),
        "expired": expired,
    }


def read_codex_live_quota(*, codex_home: Path | None = None) -> dict[str, Any]:
    """Read Codex CLI local session telemetry (`rate_limits`) for real 5h / 7d remaining quota."""
    base = codex_home or (Path.home() / ".codex")
    sessions_dir = base / "sessions"
    now_ts = datetime.now(timezone.utc).timestamp()
    out: dict[str, Any] = {
        "agent": "codex",
        "has_telemetry": False,
        "plan_type": None,
        "primary": None,
        "secondary": None,
        "observed_at": None,
    }
    if not sessions_dir.is_dir():
        return out

    try:
        files = sorted(
            sessions_dir.rglob("*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:12]
    except Exception:
        return out

    best_any: tuple[str, dict[str, Any]] | None = None
    best_codex: tuple[str, dict[str, Any]] | None = None
    for fpath in files:
        try:
            with fpath.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if '"rate_limits"' not in line or '"used_percent"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    payload = obj.get("payload")
                    if not isinstance(payload, dict):
                        continue
                    rl = payload.get("rate_limits")
                    if not isinstance(rl, dict) or not (rl.get("primary") or rl.get("secondary")):
                        continue
                    ts = str(obj.get("timestamp") or "")
                    if rl.get("limit_id") == "codex":
                        best_codex = (ts, rl)
                    else:
                        best_any = (ts, rl)
        except Exception:
            continue
        if best_codex:
            break

    chosen = best_codex or best_any
    if not chosen:
        return out
    obs_ts, rl = chosen
    out["has_telemetry"] = True
    out["plan_type"] = rl.get("plan_type")
    out["primary"] = _format_window_telemetry(rl.get("primary"), now_ts)
    out["secondary"] = _format_window_telemetry(rl.get("secondary"), now_ts)
    out["observed_at"] = obs_ts
    return out


def read_kimi_live_usage(*, kimi_home: Path | None = None) -> dict[str, Any]:
    """Read Kimi Code local session wire log for latest session token usage."""
    base = kimi_home or (Path.home() / ".kimi-code")
    sessions_dir = base / "sessions"
    out: dict[str, Any] = {
        "agent": "kimi",
        "has_telemetry": False,
        "latest_session_tokens": None,
        "observed_at": None,
    }
    if not sessions_dir.is_dir():
        return out
    try:
        wires = sorted(
            sessions_dir.rglob("wire.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:4]
    except Exception:
        return out
    for wpath in wires:
        try:
            lines = wpath.read_text(encoding="utf-8", errors="replace").splitlines()[-60:]
            for ln in reversed(lines):
                if '"token_counting.turn_recorded"' in ln:
                    obj = json.loads(ln)
                    tok = obj.get("tokens")
                    if isinstance(tok, (int, float)):
                        out["has_telemetry"] = True
                        out["latest_session_tokens"] = int(tok)
                        t_ms = obj.get("time")
                        if isinstance(t_ms, (int, float)):
                            out["observed_at"] = datetime.fromtimestamp(
                                t_ms / 1000.0, tz=_local_tz()
                            ).isoformat(timespec="seconds")
                        return out
        except Exception:
            continue
    return out


def collect_live_quotas() -> dict[str, Any]:
    """Aggregate live quota telemetry and active exhaustion countdowns across all agents."""
    exhausted_map = load_quota_states()
    codex_q = read_codex_live_quota()
    kimi_q = read_kimi_live_usage()
    gemini_app_exe = find_gemini_desktop_exe()

    def _merge(agent: str, base: dict[str, Any]) -> dict[str, Any]:
        ex = exhausted_map.get(agent)
        if ex:
            base["exhausted"] = True
            base["exhausted_mode"] = ex.get("mode")
            base["resume_at"] = ex.get("resume_at")
            base["resume_at_epoch"] = ex.get("resume_at_epoch")
            base["remaining_sec"] = ex.get("remaining_sec")
            base["countdown_zh"] = ex.get("countdown_zh")
            base["workflow_id"] = ex.get("workflow_id")
        else:
            base["exhausted"] = False
        return base

    codex_entry = _merge("codex", codex_q)
    # Also mark codex exhausted if live 5h primary telemetry shows 0% remaining & not yet reset
    p_win = codex_entry.get("primary")
    if p_win and not p_win.get("expired") and float(p_win.get("remaining_percent", 100)) <= 0.0:
        if not codex_entry.get("exhausted"):
            codex_entry["exhausted"] = True
            codex_entry["exhausted_mode"] = "telemetry_limit"
            codex_entry["resume_at"] = p_win.get("resets_at")
            codex_entry["resume_at_epoch"] = p_win.get("resets_at_epoch")
            codex_entry["remaining_sec"] = p_win.get("remaining_sec")
            codex_entry["countdown_zh"] = p_win.get("countdown_zh")

    return {
        "codex": codex_entry,
        "gemini": _merge("gemini", {"agent": "gemini", "has_telemetry": False, "note": "CLI 按需调用"}),
        "gemini_app": _merge(
            "gemini_app",
            {
                "agent": "gemini_app",
                "available": gemini_app_exe is not None,
                "executable": str(gemini_app_exe) if gemini_app_exe else None,
                "mode": "background_handoff",
                "note": "Task 远程电脑编程与验证（后台交接）",
            },
        ),
        "kimi": _merge("kimi", kimi_q),
        "cursor": _merge("cursor", {"agent": "cursor", "has_telemetry": False, "note": "CLI 按需调用"}),
    }
