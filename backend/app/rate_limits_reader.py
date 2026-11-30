import datetime as dt
import glob
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.request

from .process_options import hidden_console_options


def _codex_window(key: str, used, reset) -> dict:
    """One Codex window; a window whose reset time has passed starts over at 0% used."""
    used = max(0, min(100, used))
    if isinstance(reset, (int, float)) and reset > 0 and reset <= time.time():
        used = 0
    try:
        reset_str = dt.datetime.fromtimestamp(reset).strftime("%I:%M %p" if key == "five_hour" else "%I:%M %p on %d %b") if reset else None
    except (ValueError, OSError, OverflowError, TypeError):
        reset_str = None
    return {"label": "5h limit" if key == "five_hour" else "Weekly limit", "used_percent": used,
            "left_percent": 100 - used, "reset_at": reset, "reset_str": reset_str, "is_exhausted": used >= 100}


def _codex_session_rate_limits() -> dict | None:
    """Find the latest Codex subscription snapshot in recent session transcripts."""
    paths = glob.glob(os.path.expanduser("~/.codex/sessions/**/*.jsonl"), recursive=True)
    paths.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    latest = None
    for path in paths[:30]:
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 2_000_000))
                if size > 2_000_000:
                    f.readline()  # discard a potentially partial line
                lines = f.readlines()
            for line in reversed(lines):
                if b'"rate_limits"' not in line:
                    continue
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                payload = event.get("payload") or {}
                rates = payload.get("rate_limits")
                if payload.get("type") != "token_count" or not isinstance(rates, dict) or rates.get("limit_id") not in (None, "codex"):
                    continue
                stamp = event.get("timestamp", "")
                if latest is None or stamp > latest[0]:
                    latest = (stamp, rates)
                break
        except (OSError, ValueError, AttributeError):
            continue
    if not latest:
        return None
    result = {"five_hour": None, "weekly": None, "updated_at": latest[0]}
    for source in ("primary", "secondary"):
        window = latest[1].get(source)
        if not isinstance(window, dict):
            continue
        minutes, used = window.get("window_minutes"), window.get("used_percent")
        if minutes not in (300, 10080) or not isinstance(used, (int, float)):
            continue
        key = "five_hour" if minutes == 300 else "weekly"
        result[key] = _codex_window(key, used, window.get("resets_at"))
    return result if result["five_hour"] or result["weekly"] else None


def _codex_sqlite_rate_limits(db_path: str) -> dict | None:
    """Latest limits from Codex's log database. Windows are assigned by their reported length."""
    if not os.path.exists(db_path):
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        try:
            row = conn.execute("""
                SELECT ts, feedback_log_body FROM logs
                WHERE feedback_log_body LIKE '%x-codex-primary-used-percent%'
                ORDER BY id DESC LIMIT 1
            """).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        ts_log, text = row

        def header(name: str) -> int | None:
            match = re.search(rf'\"x-codex-{name}\":\s*\"(\d+)\"', text)
            return int(match.group(1)) if match else None

        result = {"five_hour": None, "weekly": None, "updated_at": ts_log}
        for source in ("primary", "secondary"):
            used, minutes = header(f"{source}-used-percent"), header(f"{source}-window-minutes")
            if used is None or minutes not in (300, 10080):
                continue
            key = "five_hour" if minutes == 300 else "weekly"
            result[key] = _codex_window(key, used, header(f"{source}-reset-at"))
        return result if result["five_hour"] or result["weekly"] else None
    except Exception:
        return None


def _codex_epoch(value) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def get_codex_rate_limits(custom_path: str | None = None) -> dict | None:
    """Current Codex limits: live from the CLI when possible, else the latest logged snapshot."""
    result = None
    live: dict = {}
    if not custom_path:
        from .codex_usage import live_snapshot
        live = live_snapshot()
        if live.get("fetched_at"):
            result = {"five_hour": None, "weekly": None, "updated_at": live["fetched_at"]}
            for key in ("five_hour", "weekly"):
                if live.get(key):
                    result[key] = _codex_window(key, live[key]["used_percent"], live[key].get("reset_at"))
        else:
            result = _codex_session_rate_limits()
    if result is None:
        result = _codex_sqlite_rate_limits(os.path.expanduser(custom_path or "~/.codex/logs_2.sqlite"))
    if result is None:
        return None
    updated = _codex_epoch(result.get("updated_at"))
    result["is_stale"] = updated is None or time.time() - updated > 300
    result["refreshing"] = bool(live.get("refreshing"))
    result["refresh_error"] = None if live.get("fetched_at") else live.get("refresh_error")
    return result


def get_claude_rate_limits(custom_path: str | None = None) -> dict | None:
    """Read Claude limits and refresh subscription usage in the background."""
    from .claude_usage import usage_snapshot
    claude_json_path = os.path.expanduser(custom_path or "~/.claude.json")
    if os.path.exists(claude_json_path) or not custom_path:
        try:
            cached = usage_snapshot(claude_json_path, refresh=not custom_path)
            u = cached.get("utilization", {})

            if u:
                five_h = u.get("five_hour") or {}
                seven_d = u.get("seven_day") or {}

                five_used = int(round(five_h.get("utilization", 0)))
                five_left = max(0, 100 - five_used)
                five_reset_iso = five_h.get("resets_at")

                seven_used = int(round(seven_d.get("utilization", 0)))
                seven_left = max(0, 100 - seven_used)
                seven_reset_iso = seven_d.get("resets_at")

                def fmt_iso_time(iso_str: str | None) -> str | None:
                    if not iso_str:
                        return None
                    try:
                        dt_obj = dt.datetime.fromisoformat(iso_str)
                        local_dt = dt_obj.astimezone()
                        return local_dt.strftime("%I:%M%p").lower()
                    except Exception:
                        return None

                def fmt_iso_date(iso_str: str | None) -> str | None:
                    if not iso_str:
                        return None
                    try:
                        dt_obj = dt.datetime.fromisoformat(iso_str)
                        local_dt = dt_obj.astimezone()
                        return local_dt.strftime("%b %d at %I:%M%p").lower()
                    except Exception:
                        return None

                limits = u.get("limits") or []
                scoped_item = next((x for x in limits if x.get("kind") == "weekly_scoped"), None)

                scoped_dict = None
                if scoped_item:
                    sc_used = int(round(scoped_item.get("percent", 0)))
                    sc_model = scoped_item.get("scope", {}).get("model", {}).get("display_name", "Model")
                    scoped_dict = {
                        "label": f"Current week ({sc_model})",
                        "model_name": sc_model,
                        "used_percent": sc_used,
                        "left_percent": max(0, 100 - sc_used),
                        "reset_str": fmt_iso_date(scoped_item.get("resets_at")),
                        "is_exhausted": sc_used >= 100,
                    }

                # A snapshot taken before its own 5-hour reset says nothing about the new window:
                # report it as unknown rather than inventing 0% used.
                five_expired = False
                if five_reset_iso and cached.get("fetchedAtMs"):
                    try:
                        reset_ts = dt.datetime.fromisoformat(five_reset_iso).timestamp()
                        five_expired = time.time() >= reset_ts and cached["fetchedAtMs"] / 1000 < reset_ts
                    except Exception:
                        pass

                return {
                    "updated_at": cached.get("fetchedAtMs", 0) / 1000 or None,
                    "is_stale": not cached.get("fetchedAtMs") or time.time() - cached["fetchedAtMs"] / 1000 > 300,
                    "refreshing": cached.get("refreshing", False),
                    "refresh_error": cached.get("refresh_error"),
                    "five_hour": {
                        "label": "Current session",
                        "used_percent": five_used,
                        "left_percent": five_left,
                        "reset_at": None,
                        "reset_str": fmt_iso_time(five_reset_iso),
                        "is_exhausted": five_used >= 100,
                    } if "utilization" in five_h and not five_expired else None,
                    "weekly": {
                        "label": "Current week (all models)",
                        "used_percent": seven_used,
                        "left_percent": seven_left,
                        "reset_at": None,
                        "reset_str": fmt_iso_date(seven_reset_iso),
                        "is_exhausted": seven_used >= 100,
                    } if "utilization" in seven_d else None,
                    "weekly_scoped": scoped_dict,
                }
        except Exception:
            pass

    return None


_AGY_REFRESH_SECONDS = 120
_AGY_ERROR_SECONDS = 300
_agy_refresh_lock = threading.Lock()
_agy_next_attempt = 0.0


def _agy_cache_is_fresh(cache_path: Path, max_age_seconds: int = _AGY_REFRESH_SECONDS) -> bool:
    """Return True when the persisted Antigravity quota cache is newer than `max_age_seconds`."""
    try:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        cached_at = cached.get("cached_at")
        if not cached_at:
            return False
        stamp = dt.datetime.fromisoformat(str(cached_at).replace("Z", "+00:00")).timestamp()
        return (time.time() - stamp) < max_age_seconds
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _refresh_agy_usage(cache_path: Path) -> None:
    """Refresh asynchronously: /usage is a local CLI command, not a model request."""
    global _agy_next_attempt
    delay = _AGY_ERROR_SECONDS
    try:
        binary = shutil.which("agy")
        if not binary:
            return
        env = {name: os.environ[name] for name in ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT", "APPDATA", "LOCALAPPDATA", "USERPROFILE") if name in os.environ}
        result = subprocess.run(
            [binary, "-p", "/usage", "--output-format", "json", "--print-timeout", "20s"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=True, env=env, **hidden_console_options(),
        )
        payload = json.loads(result.stdout)
        if payload.get("status") != "SUCCESS" or payload.get("command", {}).get("name") != "usage":
            return
        groups = payload.get("command", {}).get("data", {}).get("groups")
        if not isinstance(groups, list) or not groups:
            return
        normalized = []
        for group in groups:
            if not isinstance(group, dict):
                continue
            buckets = []
            for bucket in group.get("buckets", []):
                if not isinstance(bucket, dict):
                    continue
                buckets.append({"window": bucket.get("window"), "remainingFraction": bucket.get("remaining_fraction"),
                                "resetTime": bucket.get("reset_time"), "description": bucket.get("description"),
                                "displayName": bucket.get("name")})
            normalized.append({"displayName": group.get("name", ""), "buckets": buckets})
        if not any(isinstance(b.get("remainingFraction"), (int, float)) for g in normalized for b in g["buckets"]):
            return
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        temp = cache_path.with_suffix(".tmp")
        temp.write_text(json.dumps({"quota_data": {"response": {"groups": normalized}},
                                    "plan_name": None, "tier_id": None,
                                    "cached_at": dt.datetime.now(dt.timezone.utc).isoformat()}), encoding="utf-8")
        os.replace(temp, cache_path)
        delay = _AGY_REFRESH_SECONDS
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        pass
    finally:
        _agy_next_attempt = time.monotonic() + delay
        _agy_refresh_lock.release()


def _schedule_agy_refresh(cache_path: Path) -> None:
    global _agy_next_attempt
    now = time.monotonic()
    if now < _agy_next_attempt:
        return
    if _agy_next_attempt == 0.0 and _agy_cache_is_fresh(cache_path):
        _agy_next_attempt = now + _AGY_REFRESH_SECONDS
        return
    if not _agy_refresh_lock.acquire(blocking=False):
        return
    try:
        threading.Thread(target=_refresh_agy_usage, args=(cache_path,), daemon=True).start()
    except Exception:
        _agy_refresh_lock.release()
        raise


def get_antigravity_rate_limits() -> dict | None:
    """Reads real-time 5-hour, weekly, and third-party rate limits from Google Antigravity."""
    from .status_bar_config import load_status_bar_config

    cfg = load_status_bar_config()
    ls_address = cfg.antigravity_ls_address or os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
    csrf_token = cfg.antigravity_csrf_token or os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")

    from .config import get_settings
    cache_dir = get_settings().data_dir
    cache_path = cache_dir / "antigravity_quota_cache.json"

    def fmt_iso_time(iso_str: str | None) -> str | None:
        if not iso_str:
            return None
        try:
            dt_obj = dt.datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
            local_dt = dt_obj.astimezone()
            return local_dt.strftime("%I:%M %p")
        except Exception:
            return None

    def fmt_iso_date(iso_str: str | None) -> str | None:
        if not iso_str:
            return None
        try:
            dt_obj = dt.datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
            local_dt = dt_obj.astimezone()
            return local_dt.strftime("%b %d at %I:%M %p")
        except Exception:
            return None

    def iso_to_epoch(iso_str: str | None) -> int | None:
        if not iso_str:
            return None
        try:
            dt_obj = dt.datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
            return int(dt_obj.timestamp())
        except Exception:
            return None

    fetched = False
    quota_data = None
    plan_name = None
    tier_id = None
    updated_at = None

    if not ls_address:
        _schedule_agy_refresh(cache_path)

    if ls_address:
        try:
            url_quota = f"http://{ls_address}/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"
            req_quota = urllib.request.Request(url_quota, data=b"{}", headers={
                "Content-Type": "application/json",
                "x-codeium-csrf-token": csrf_token
            })
            with urllib.request.urlopen(req_quota, timeout=1.5) as resp:
                quota_data = json.loads(resp.read().decode())
                fetched = True

            try:
                url_tier = f"http://{ls_address}/exa.language_server_pb.LanguageServerService/GetLoadCodeAssist"
                req_tier = urllib.request.Request(url_tier, data=b"{}", headers={
                    "Content-Type": "application/json",
                    "x-codeium-csrf-token": csrf_token
                })
                with urllib.request.urlopen(req_tier, timeout=1.0) as resp:
                    tier_data = json.loads(resp.read().decode())
                    resp_tier = tier_data.get("response", {})
                    paid = resp_tier.get("paidTier", {})
                    if paid.get("name"):
                        plan_name = paid.get("name")
                    tier_id = paid.get("id", tier_id)
            except Exception:
                pass
        except Exception:
            pass

    # Update cache or load from cache
    now = dt.datetime.now(dt.timezone.utc)
    if fetched and quota_data:
        try:
            updated_at = int(now.timestamp())
            cache_dir.mkdir(parents=True, exist_ok=True)
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump({
                    "quota_data": quota_data,
                    "plan_name": plan_name,
                    "tier_id": tier_id,
                    "cached_at": now.isoformat()
                }, f, indent=2)
        except Exception:
            pass
    elif cache_path.exists():
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                cached_obj = json.load(f)
                quota_data = cached_obj.get("quota_data")
                plan_name = cached_obj.get("plan_name", plan_name)
                tier_id = cached_obj.get("tier_id", tier_id)
                updated_at = iso_to_epoch(cached_obj.get("cached_at"))
        except Exception:
            pass

    if not quota_data:
        return {"five_hour": None, "weekly": None, "claude_gpt_5h": None,
                "claude_gpt_weekly": None, "plan_name": None, "tier_id": None,
                "updated_at": None}

    groups = quota_data.get("response", {}).get("groups", [])
    gemini_group = next((g for g in groups if "gemini" in g.get("displayName", "").lower()), {})
    claude_gpt_group = next((g for g in groups if "claude" in g.get("displayName", "").lower() or "gpt" in g.get("displayName", "").lower()), {})

    def parse_bucket(bucket_list: list, window: str, label_fallback: str) -> dict | None:
        b = next((x for x in bucket_list if x.get("window") == window), None)
        if not b or not isinstance(b.get("remainingFraction"), (int, float)):
            return None
        
        rem_frac = float(b.get("remainingFraction", 1.0))
        pct_left = max(0, min(100, int(round(rem_frac * 100))))
        r_iso = b.get("resetTime")

        pct_used = max(0, 100 - pct_left)
        reset_str = fmt_iso_time(r_iso) if window == "5h" else fmt_iso_date(r_iso)
        
        return {
            "label": b.get("displayName", label_fallback),
            "used_percent": pct_used,
            "left_percent": pct_left,
            "reset_at": iso_to_epoch(r_iso),
            "reset_str": reset_str,
            "is_exhausted": pct_left == 0,
            "description": b.get("description"),
        }

    gemini_buckets = gemini_group.get("buckets", [])
    claude_gpt_buckets = claude_gpt_group.get("buckets", [])

    return {
        "five_hour": parse_bucket(gemini_buckets, "5h", "Gemini 5h limit"),
        "weekly": parse_bucket(gemini_buckets, "weekly", "Gemini Weekly limit"),
        "claude_gpt_5h": parse_bucket(claude_gpt_buckets, "5h", "Claude & GPT 5h limit"),
        "claude_gpt_weekly": parse_bucket(claude_gpt_buckets, "weekly", "Claude & GPT Weekly limit"),
        "plan_name": plan_name,
        "tier_id": tier_id,
        "updated_at": updated_at,
    }


def get_all_cli_rate_limits() -> dict:
    from .status_bar_config import load_status_bar_config
    cfg = load_status_bar_config()
    res = {}
    if cfg.enabled_providers.codex:
        res["codex"] = get_codex_rate_limits(cfg.codex_sqlite_path or None)
    if cfg.enabled_providers.claude:
        res["claude"] = get_claude_rate_limits(cfg.claude_json_path or None)
    if cfg.enabled_providers.antigravity:
        res["antigravity"] = get_antigravity_rate_limits()
    return res
