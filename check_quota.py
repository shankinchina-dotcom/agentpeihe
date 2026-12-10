#!/usr/bin/env python3
"""check_quota.py — agentpeihe 纯 Python 只读额度探针与分钟级熔断器。

仅使用 Python 标准库，零第三方依赖，不修改 omnigent-zh-cn 核心。
统一缓存至 ~/.agent-collaboration/quota-cache.json（TTL 300s），
分钟级 429 冷却写入 ~/.agent-collaboration/quota-state.json；
所有状态写入均采用文件锁 + 锁内合并 + 原子替换，防止 AgentSwarm 并发写坏。

三大数据源（严格对齐 G0 实测）：
  1. Kimi (moonshot): 只读 ~/.kimi-code/credentials/kimi-code.json 中的 access_token
     请求 https://api.kimi.com/coding/v1/usages；绝不调用 refresh_token。
     顶层 usage 对应 7d 窗口（字符串数字，满额时无 remaining 键需做 limit-used 兜底），
     limits[].detail 对应 5h 窗口（window.duration=300, TIME_UNIT_MINUTE）；
     不盲信可能失真的 usages.*.used_ratio。
  2. Gemini / agy (google): 调 `agy usage --json`，解析 command.data.groups[].buckets[]
     的 Gemini Models 组（gemini-weekly / gemini-5h，满额时 reset_time 可选）。
  3. WorkBuddy / CodeBuddy (codebuddy): G0 确认 auth:getAccountUsage 为 Electron
     进程内私有 IPC，纯 Python 不可直连；常态降级输出 unknown（credits_left=null），
     严禁扫描 ~/.codebuddy/projects/**/*.jsonl 估算余额。

用法:
  python3 check_quota.py [--provider all|moonshot|google|codebuddy] [--refresh] [--state-dir PATH]
  python3 check_quota.py --record-cooldown <vendor> (--minutes <N> | --reset-at <ISO8601>) [--reason TEXT]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

DEFAULT_STATE_DIR = Path.home() / ".agent-collaboration"
CACHE_FILENAME = "quota-cache.json"
COOLDOWN_FILENAME = "quota-state.json"
CODEBUDDY_SNAPSHOT_FILENAME = "codebuddy-credits.json"
CODEBUDDY_QUOTA_CMD_ENV = "AGENTPEIHE_CODEBUDDY_QUOTA_CMD"
DEFAULT_CODEBUDDY_SNAPSHOT_TTL_HOURS = 24.0
DEFAULT_TTL_SECONDS = 300

KIMI_USAGES_URL = "https://api.kimi.com/coding/v1/usages"
CODEBUDDY_LOW_CREDITS_THRESHOLD = 1000
WINDOW_USED_HIGH_PCT = 85.0

# vendor -> 对应缓存 pool 名
VENDOR_TO_POOL = {
    "moonshot": "moonshot",
    "kimi": "moonshot",
    "google": "google",
    "gemini": "google",
    "agy": "google",
    "codebuddy": "codebuddy",
    "deepseek": "codebuddy",
    "minimax": "codebuddy",
    "zhipu": "codebuddy",
    "hunyuan": "codebuddy",
    "xiaomi": "codebuddy",
}


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def iso_now(now: datetime.datetime | None = None) -> str:
    dt = now or utc_now()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def parse_iso_dt(value: str | None) -> datetime.datetime | None:
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _read_json_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        payload = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def locked_update_json(
    path: Path, updater: Callable[[dict[str, Any]], dict[str, Any]]
) -> dict[str, Any]:
    """在排他文件锁内读取最新 JSON、合并更新并原子落盘。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.parent / f".{path.name}.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        try:
            current = _read_json_safe(path)
            updated = updater(current)
            _atomic_write_json(path, updated)
            return updated
        finally:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)


def _to_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(str(val).strip())
    except (ValueError, TypeError):
        return None


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _latest_reset_time(windows: list[dict[str, Any]]) -> str | None:
    """在多个已耗尽窗口中返回最晚的重置时间（真正解封时间）。"""
    best_str: str | None = None
    best_dt: datetime.datetime | None = None
    for w in windows:
        raw = w.get("reset_time")
        if not raw or not isinstance(raw, str):
            continue
        dt = parse_iso_dt(raw)
        if dt is not None:
            if best_dt is None or dt > best_dt:
                best_dt = dt
                best_str = raw
        elif best_dt is None and (best_str is None or raw > best_str):
            best_str = raw
    return best_str


# ---------------------------------------------------------------------------
# 1. Kimi (moonshot) 适配器
# ---------------------------------------------------------------------------


def default_kimi_credentials_path() -> Path:
    base = os.environ.get("KIMI_CODE_HOME")
    root = Path(base).expanduser() if base else (Path.home() / ".kimi-code")
    return root / "credentials" / "kimi-code.json"


def parse_kimi_usages_payload(
    payload: dict[str, Any], checked_at: str
) -> dict[str, Any]:
    """解析 https://api.kimi.com/coding/v1/usages 响应。

    严格按 G0 实测结构：
    - 顶层 usage -> 7d 窗口（数字为字符串；used==limit 时缺 remaining 键）
    - limits[] -> 5h 窗口（window.duration==300, timeUnit=="TIME_UNIT_MINUTE"）
    - 不盲信可能失真的 usages.*.used_ratio
    """
    if not isinstance(payload, dict):
        return {
            "status": "unknown",
            "source": "kimi_api",
            "checked_at": checked_at,
            "stale": False,
            "reason": "invalid_payload",
        }

    def _parse_bucket(obj: Any) -> dict[str, Any] | None:
        if not isinstance(obj, dict):
            return None
        limit = _to_int(obj.get("limit"))
        used = _to_int(obj.get("used"))
        if limit is None or used is None or limit <= 0:
            return None
        rem = _to_int(obj.get("remaining"))
        if rem is None:
            rem = max(0, limit - used)
        used_pct = round(min(100.0, max(0.0, (used / limit) * 100.0)), 2)
        left_pct = round(min(100.0, max(0.0, (rem / limit) * 100.0)), 2)
        return {
            "limit": limit,
            "used": used,
            "remaining": rem,
            "used_pct": used_pct,
            "left_pct": left_pct,
            "reset_time": obj.get("resetTime") or obj.get("reset_time"),
        }

    w7d = _parse_bucket(payload.get("usage"))

    w5h = None
    limits = payload.get("limits")
    if isinstance(limits, list):
        # 优先匹配 duration=300 & TIME_UNIT_MINUTE
        for item in limits:
            if not isinstance(item, dict):
                continue
            win = item.get("window") or {}
            if win.get("duration") == 300 and win.get("timeUnit") == "TIME_UNIT_MINUTE":
                w5h = _parse_bucket(item.get("detail"))
                if w5h is not None:
                    break
        if w5h is None:
            for item in limits:
                if isinstance(item, dict):
                    w5h = _parse_bucket(item.get("detail"))
                    if w5h is not None:
                        break

    if w7d is None and w5h is None:
        return {
            "status": "unknown",
            "source": "kimi_api",
            "checked_at": checked_at,
            "stale": False,
            "reason": "unrecognized_schema",
        }

    windows = [w for w in (w5h, w7d) if w is not None]
    exhausted = [w for w in windows if w["remaining"] <= 0]
    high_used = [w for w in windows if w["used_pct"] > WINDOW_USED_HIGH_PCT]

    resets_at = None
    if exhausted:
        status = "cooldown"
        resets_at = _latest_reset_time(exhausted)
    elif high_used:
        status = "low"
    else:
        status = "ok"

    out: dict[str, Any] = {
        "status": status,
        "source": "kimi_api",
        "checked_at": checked_at,
        "stale": False,
        "window_5h": w5h,
        "window_7d": w7d,
        "monthly": payload.get("monthly") if isinstance(payload.get("monthly"), dict) else None,
        "resets_at": resets_at,
    }
    return out


def fetch_kimi_quota(
    *,
    credentials_path: Path | None = None,
    http_get: Callable[[str, dict[str, str], float], dict[str, Any]] | None = None,
    now: datetime.datetime | None = None,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """只读本机 Kimi access_token 查询 usages；绝不调用 refresh_token。"""
    now_dt = now or utc_now()
    checked_at = iso_now(now_dt)
    cred_path = credentials_path or default_kimi_credentials_path()
    creds = _read_json_safe(cred_path)
    token = creds.get("access_token")
    if not token or not isinstance(token, str):
        return {
            "status": "unknown",
            "source": "kimi_api",
            "checked_at": checked_at,
            "stale": False,
            "reason": "missing_access_token",
        }

    expires_at = _to_int(creds.get("expires_at"))
    if expires_at is not None and expires_at <= int(now_dt.timestamp()):
        return {
            "status": "unknown",
            "source": "kimi_api",
            "checked_at": checked_at,
            "stale": True,
            "reason": "access_token_expired",
        }

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }

    def _default_get(url: str, hdrs: dict[str, str], t: float) -> dict[str, Any]:
        req = urllib.request.Request(url, headers=hdrs, method="GET")
        with urllib.request.urlopen(req, timeout=t) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)

    getter = http_get or _default_get
    try:
        payload = getter(KIMI_USAGES_URL, headers, timeout)
    except urllib.error.HTTPError as e:
        code = getattr(e, "code", None)
        reason = "token_unauthorized" if code in (401, 403) else f"http_{code}"
        return {
            "status": "unknown",
            "source": "kimi_api",
            "checked_at": checked_at,
            "stale": code in (401, 403),
            "reason": reason,
        }
    except Exception:
        return {
            "status": "unknown",
            "source": "kimi_api",
            "checked_at": checked_at,
            "stale": False,
            "reason": "request_failed",
        }

    return parse_kimi_usages_payload(payload, checked_at)


# ---------------------------------------------------------------------------
# 2. Gemini / agy (google) 适配器
# ---------------------------------------------------------------------------


def parse_agy_usage_payload(
    payload: dict[str, Any], checked_at: str
) -> dict[str, Any]:
    """解析 `agy usage --json` 输出（入口 command.data.groups[].buckets[]）。"""
    if not isinstance(payload, dict):
        return {
            "status": "unknown",
            "source": "agy_cli",
            "checked_at": checked_at,
            "stale": False,
            "reason": "invalid_payload",
        }
    if payload.get("status") not in ("SUCCESS", "ok", None):
        return {
            "status": "unknown",
            "source": "agy_cli",
            "checked_at": checked_at,
            "stale": False,
            "reason": f"agy_status_{payload.get('status')}",
        }

    cmd = payload.get("command") if isinstance(payload.get("command"), dict) else payload
    data = cmd.get("data") if isinstance(cmd.get("data"), dict) else {}
    groups = data.get("groups")
    if not isinstance(groups, list):
        return {
            "status": "unknown",
            "source": "agy_cli",
            "checked_at": checked_at,
            "stale": False,
            "reason": "missing_groups",
        }

    gemini_buckets: dict[str, dict[str, Any]] = {}
    for g in groups:
        if not isinstance(g, dict):
            continue
        buckets = g.get("buckets")
        if not isinstance(buckets, list):
            continue
        for b in buckets:
            if not isinstance(b, dict):
                continue
            bid = str(b.get("id") or "")
            if not bid.startswith("gemini-"):
                continue
            rem_frac = _to_float(b.get("remaining_fraction"))
            if rem_frac is None:
                continue
            rem_frac = min(1.0, max(0.0, rem_frac))
            left_pct = round(rem_frac * 100.0, 2)
            used_pct = round((1.0 - rem_frac) * 100.0, 2)
            gemini_buckets[bid] = {
                "id": bid,
                "window": b.get("window"),
                "remaining_fraction": rem_frac,
                "left_pct": left_pct,
                "used_pct": used_pct,
                "reset_time": b.get("reset_time"),  # 满额时可能缺失
            }

    if not gemini_buckets:
        return {
            "status": "pending_membership",
            "source": "agy_cli",
            "checked_at": checked_at,
            "stale": False,
            "reason": "no_gemini_buckets",
        }

    vals = list(gemini_buckets.values())
    exhausted = [b for b in vals if b["remaining_fraction"] <= 0.0]
    high_used = [b for b in vals if b["used_pct"] > WINDOW_USED_HIGH_PCT]

    resets_at = None
    if exhausted:
        status = "cooldown"
        resets_at = _latest_reset_time(exhausted)
    elif high_used:
        status = "low"
    else:
        status = "ok"

    return {
        "status": status,
        "source": "agy_cli",
        "checked_at": checked_at,
        "stale": False,
        "window_5h": gemini_buckets.get("gemini-5h"),
        "window_weekly": gemini_buckets.get("gemini-weekly"),
        "buckets": gemini_buckets,
        "resets_at": resets_at,
    }


def fetch_agy_quota(
    *,
    agy_bin: str | None = None,
    cmd_runner: Callable[[list[str], float], tuple[int, str, str]] | None = None,
    now: datetime.datetime | None = None,
    timeout: float = 25.0,
) -> dict[str, Any]:
    checked_at = iso_now(now)
    binary = agy_bin or shutil.which("agy")
    if not binary:
        fallback = Path.home() / ".local" / "bin" / "agy"
        if fallback.is_file() and os.access(fallback, os.X_OK):
            binary = str(fallback)
    if not binary and cmd_runner is None:
        return {
            "status": "unknown",
            "source": "agy_cli",
            "checked_at": checked_at,
            "stale": False,
            "reason": "agy_cli_missing",
        }

    def _default_run(argv: list[str], t: float) -> tuple[int, str, str]:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=t)
        return p.returncode, p.stdout, p.stderr

    runner = cmd_runner or _default_run
    try:
        rc, stdout, _stderr = runner([binary or "agy", "usage", "--json"], timeout)
    except subprocess.TimeoutExpired:
        return {
            "status": "unknown",
            "source": "agy_cli",
            "checked_at": checked_at,
            "stale": False,
            "reason": "agy_timeout",
        }
    except Exception:
        return {
            "status": "unknown",
            "source": "agy_cli",
            "checked_at": checked_at,
            "stale": False,
            "reason": "agy_exec_failed",
        }

    if rc != 0 or not stdout.strip():
        return {
            "status": "unknown",
            "source": "agy_cli",
            "checked_at": checked_at,
            "stale": False,
            "reason": f"agy_rc_{rc}",
        }

    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        return {
            "status": "unknown",
            "source": "agy_cli",
            "checked_at": checked_at,
            "stale": False,
            "reason": "agy_invalid_json",
        }

    return parse_agy_usage_payload(payload, checked_at)


# ---------------------------------------------------------------------------
# 3. WorkBuddy / CodeBuddy 适配器（严格 5 字段，严禁 JSONL 估算）
# ---------------------------------------------------------------------------


def _parse_codebuddy_credits_output(raw: str) -> float | int | None:
    """Parse a sanctioned CLI/adapter output (plain number or JSON object) into credits."""
    text = (raw or "").strip()
    if not text:
        return None
    direct = _to_float(text)
    if direct is not None and direct >= 0:
        return int(direct) if float(direct).is_integer() else round(direct, 2)
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return None
    if isinstance(obj, dict):
        for key in ("credits_left", "remaining_credits", "credits", "balance", "remaining"):
            num = _to_float(obj.get(key))
            if num is not None and num >= 0:
                return int(num) if float(num).is_integer() else round(num, 2)
    return None


def record_codebuddy_credits(
    credits_left: float,
    *,
    ttl_hours: float = DEFAULT_CODEBUDDY_SNAPSHOT_TTL_HOURS,
    source: str = "manual_snapshot",
    state_dir: Path = DEFAULT_STATE_DIR,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """原子写入一次经过确认的 CodeBuddy/WorkBuddy 账户总余额快照（带 TTL 过期保护）。"""
    num = _to_float(credits_left)
    if num is None or num < 0:
        raise ValueError("credits_left 必须为非负数字")
    if ttl_hours <= 0:
        raise ValueError("ttl_hours 必须为正数")
    now_dt = now or utc_now()
    val: int | float = int(num) if float(num).is_integer() else round(num, 2)
    expires_dt = now_dt + datetime.timedelta(hours=ttl_hours)
    entry = {
        "version": 1,
        "credits_left": val,
        "recorded_at": iso_now(now_dt),
        "expires_at": iso_now(expires_dt),
        "ttl_hours": ttl_hours,
        "source": source,
    }
    snap_path = state_dir / CODEBUDDY_SNAPSHOT_FILENAME
    locked_update_json(snap_path, lambda _cur: entry)

    # 立即失效 codebuddy 缓存，让下一次路由立即可见最新余额
    cache_path = state_dir / CACHE_FILENAME

    def _invalidate_cb(cur: dict[str, Any]) -> dict[str, Any]:
        pools = dict(cur.get("pools") or {})
        pools.pop("codebuddy", None)
        return {"version": 1, "updated_at": iso_now(now_dt), "pools": pools}

    locked_update_json(cache_path, _invalidate_cb)
    return entry


def fetch_codebuddy_quota(
    *,
    workbuddy_fetcher: Callable[[], float | int | None] | None = None,
    state_dir: Path | None = None,
    quota_cmd: str | None = None,
    cmd_runner: Callable[[list[str], float], tuple[int, str, str]] | None = None,
    now: datetime.datetime | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """只读 WorkBuddy/CodeBuddy 账户总剩余积分；不可用或快照过期时严格降级为 unknown。

    优先级（严禁扫描 ~/.codebuddy/projects/**/*.jsonl 估算余额，严禁探测未公开私有 IPC）：
      1. 显式注入的 ``workbuddy_fetcher``（单测或官方适配器）；
      2. 环境变量 ``AGENTPEIHE_CODEBUDDY_QUOTA_CMD`` 指定的官方/合规命令行适配器；
      3. ``<state_dir>/codebuddy-credits.json`` 未过期的手工确认快照（过期标 ``stale=True`` 且降级 ``unknown``）；
      4. 均不可用时严格返回 5 字段 ``unknown``（``credits_left=None``）。
    """
    import shlex

    now_dt = now or utc_now()
    checked_at = iso_now(now_dt)
    credits: float | int | None = None
    source = "workbuddy_ipc"
    stale = False

    if workbuddy_fetcher is not None:
        try:
            raw = workbuddy_fetcher()
            num = _to_float(raw)
            if num is not None and num >= 0:
                credits = int(num) if float(num).is_integer() else round(num, 2)
        except Exception:
            credits = None
    else:
        effective_cmd = (
            quota_cmd if quota_cmd is not None else os.environ.get(CODEBUDDY_QUOTA_CMD_ENV, "")
        ).strip()
        if effective_cmd:
            source = "codebuddy_cmd"
            try:
                argv = shlex.split(effective_cmd)
                if argv:
                    def _default_run(a: list[str], t: float) -> tuple[int, str, str]:
                        p = subprocess.run(a, capture_output=True, text=True, timeout=t)
                        return p.returncode, p.stdout, p.stderr

                    runner = cmd_runner or _default_run
                    rc, stdout, _stderr = runner(argv, timeout)
                    if rc == 0:
                        credits = _parse_codebuddy_credits_output(stdout)
            except Exception:
                credits = None

        if credits is None and state_dir is not None:
            snap = _read_json_safe(state_dir / CODEBUDDY_SNAPSHOT_FILENAME)
            if isinstance(snap, dict) and "credits_left" in snap:
                source = str(snap.get("source") or "manual_snapshot")
                expires_dt = parse_iso_dt(snap.get("expires_at"))
                if expires_dt is not None and expires_dt > now_dt:
                    num = _to_float(snap.get("credits_left"))
                    if num is not None and num >= 0:
                        credits = int(num) if float(num).is_integer() else round(num, 2)
                else:
                    # 过期快照绝不冒充实时数据：降级 unknown 并标 stale=True
                    stale = True

    if credits is None:
        return {
            "credits_left": None,
            "checked_at": checked_at,
            "source": source,
            "stale": stale,
            "status": "unknown",
        }

    if credits <= 0:
        status = "cooldown"
    elif credits < CODEBUDDY_LOW_CREDITS_THRESHOLD:
        status = "low"
    else:
        status = "ok"

    return {
        "credits_left": credits,
        "checked_at": checked_at,
        "source": source,
        "stale": False,
        "status": status,
    }


# ---------------------------------------------------------------------------
# 缓存与分钟级冷却状态管理（文件锁 + 原子写）
# ---------------------------------------------------------------------------


def record_cooldown(
    vendor: str,
    *,
    minutes: int | None = None,
    reset_at: str | None = None,
    reason: str = "rate_limit_429",
    state_dir: Path = DEFAULT_STATE_DIR,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """记录 vendor 分钟级冷却，并立即失效对应缓存。"""
    v = vendor.strip().lower()
    if not v:
        raise ValueError("vendor 不能为空")
    now_dt = now or utc_now()

    if reset_at:
        until_dt = parse_iso_dt(reset_at)
        if until_dt is None:
            raise ValueError(f"非法 reset_at ISO 时间戳: {reset_at!r}")
    elif minutes is not None and minutes > 0:
        until_dt = now_dt + datetime.timedelta(minutes=minutes)
    else:
        raise ValueError("必须提供正数 --minutes 或有效 --reset-at")

    entry = {
        "vendor": v,
        "cooldown_until": iso_now(until_dt),
        "recorded_at": iso_now(now_dt),
        "reason": reason,
    }

    cooldown_path = state_dir / COOLDOWN_FILENAME

    def _merge_cooldown(cur: dict[str, Any]) -> dict[str, Any]:
        cds = dict(cur.get("cooldowns") or {})
        cds[v] = entry
        return {"version": 1, "updated_at": iso_now(now_dt), "cooldowns": cds}

    locked_update_json(cooldown_path, _merge_cooldown)

    # 立即失效对应 pool 的缓存
    pool = VENDOR_TO_POOL.get(v, v)
    cache_path = state_dir / CACHE_FILENAME

    def _invalidate_cache(cur: dict[str, Any]) -> dict[str, Any]:
        pools = dict(cur.get("pools") or {})
        pools.pop(pool, None)
        return {"version": 1, "updated_at": iso_now(now_dt), "pools": pools}

    locked_update_json(cache_path, _invalidate_cache)
    return entry


def load_active_cooldowns(
    *, state_dir: Path = DEFAULT_STATE_DIR, now: datetime.datetime | None = None
) -> dict[str, dict[str, Any]]:
    """读取未过期的分钟级冷却记录。"""
    now_dt = now or utc_now()
    data = _read_json_safe(state_dir / COOLDOWN_FILENAME)
    cds = data.get("cooldowns")
    if not isinstance(cds, dict):
        return {}
    active: dict[str, dict[str, Any]] = {}
    for vendor, info in cds.items():
        if not isinstance(info, dict):
            continue
        until = parse_iso_dt(info.get("cooldown_until"))
        if until is not None and until > now_dt:
            active[vendor.lower()] = info
    return active


def _is_cache_fresh(
    entry: dict[str, Any] | None,
    ttl_seconds: int,
    now_dt: datetime.datetime,
) -> bool:
    if not isinstance(entry, dict):
        return False
    checked = parse_iso_dt(entry.get("checked_at"))
    if checked is None:
        return False
    age = (now_dt - checked).total_seconds()
    return 0 <= age < ttl_seconds


def get_quota_snapshot(
    *,
    providers: list[str] | None = None,
    refresh: bool = False,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    state_dir: Path = DEFAULT_STATE_DIR,
    now: datetime.datetime | None = None,
    kimi_fetcher: Callable[[], dict[str, Any]] | None = None,
    agy_fetcher: Callable[[], dict[str, Any]] | None = None,
    codebuddy_fetcher: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """获取指定或全部 pool 的统一额度快照（带 300s 缓存与锁内原子更新）。"""
    now_dt = now or utc_now()
    target_pools = ["moonshot", "google", "codebuddy"] if providers is None else list(providers)
    cache_path = state_dir / CACHE_FILENAME
    cached_doc = _read_json_safe(cache_path)
    cached_pools = cached_doc.get("pools") if isinstance(cached_doc.get("pools"), dict) else {}

    fetchers: dict[str, Callable[[], dict[str, Any]]] = {
        "moonshot": kimi_fetcher or (lambda: fetch_kimi_quota(now=now_dt)),
        "google": agy_fetcher or (lambda: fetch_agy_quota(now=now_dt)),
        "codebuddy": codebuddy_fetcher or (lambda: fetch_codebuddy_quota(state_dir=state_dir, now=now_dt)),
    }

    fresh_updates: dict[str, dict[str, Any]] = {}
    result_pools: dict[str, dict[str, Any]] = {}
    pools_to_fetch: list[str] = []

    for pool in target_pools:
        if pool not in fetchers:
            continue
        cached_entry = cached_pools.get(pool)
        if not refresh and _is_cache_fresh(cached_entry, ttl_seconds, now_dt):
            result_pools[pool] = dict(cached_entry)
            continue
        pools_to_fetch.append(pool)

    fetched_raw: dict[str, dict[str, Any]] = {}
    if len(pools_to_fetch) == 1:
        p = pools_to_fetch[0]
        fetched_raw[p] = fetchers[p]()
    elif len(pools_to_fetch) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(pools_to_fetch)) as ex:
            futs = {ex.submit(fetchers[p]): p for p in pools_to_fetch}
            for fut, p in futs.items():
                fetched_raw[p] = fut.result()

    for pool in pools_to_fetch:
        cached_entry = cached_pools.get(pool)
        new_entry = fetched_raw[pool]
        # 过期缓存不可冒充实时数据：仅当旧缓存曾有有效状态（非 unknown）且新拉取降级为 unknown 时标 stale=True
        if (
            new_entry.get("status") == "unknown"
            and isinstance(cached_entry, dict)
            and cached_entry.get("status") not in (None, "unknown")
        ):
            new_entry = dict(new_entry)
            new_entry["stale"] = True
            if pool == "codebuddy":
                new_entry["credits_left"] = None
        fresh_updates[pool] = new_entry
        result_pools[pool] = dict(new_entry)

    if fresh_updates:

        def _merge_cache(cur: dict[str, Any]) -> dict[str, Any]:
            pools = dict(cur.get("pools") or {})
            pools.update(fresh_updates)
            return {"version": 1, "updated_at": iso_now(now_dt), "pools": pools}

        locked_update_json(cache_path, _merge_cache)

    active_cds = load_active_cooldowns(state_dir=state_dir, now=now_dt)
    # 若 pool 自身名命中分钟级冷却，叠加 cooldown 态
    for pool, entry in result_pools.items():
        if pool in active_cds:
            entry["status"] = "cooldown"
            entry["cooldown_until"] = active_cds[pool]["cooldown_until"]

    return {
        "checked_at": iso_now(now_dt),
        "ttl_seconds": ttl_seconds,
        "pools": result_pools,
        "active_cooldowns": active_cds,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="agentpeihe 只读 CLI 额度探针与分钟级冷却器")
    ap.add_argument(
        "--provider",
        choices=["all", "moonshot", "google", "codebuddy"],
        default="all",
        help="要查询的额度池（默认 all）",
    )
    ap.add_argument("--refresh", action="store_true", help="跳过 300s 缓存强制刷新")
    ap.add_argument(
        "--state-dir",
        default=str(DEFAULT_STATE_DIR),
        help=f"缓存与冷却文件目录（默认 {DEFAULT_STATE_DIR}）",
    )
    ap.add_argument("--record-cooldown", metavar="VENDOR", help="记录指定厂商的分钟级冷却")
    ap.add_argument("--minutes", type=int, default=None, help="冷却分钟数（配合 --record-cooldown）")
    ap.add_argument("--reset-at", default=None, help="上游返回的精确 ISO8601 解封时间")
    ap.add_argument("--reason", default="rate_limit_429", help="冷却原因说明")
    ap.add_argument(
        "--set-codebuddy-credits",
        type=float,
        default=None,
        metavar="CREDITS",
        help="写入一次经确认的 CodeBuddy/WorkBuddy 账户总剩余积分快照（带 TTL 过期保护）",
    )
    ap.add_argument(
        "--ttl-hours",
        type=float,
        default=DEFAULT_CODEBUDDY_SNAPSHOT_TTL_HOURS,
        help="CodeBuddy 余额快照有效小时数（默认 24h）",
    )
    args = ap.parse_args(argv)

    state_dir = Path(args.state_dir).expanduser()
    if args.set_codebuddy_credits is not None:
        try:
            entry = record_codebuddy_credits(
                args.set_codebuddy_credits,
                ttl_hours=args.ttl_hours,
                state_dir=state_dir,
            )
        except ValueError as e:
            print(f"错误: {e}", file=sys.stderr)
            return 2
        print(json.dumps({"status": "recorded", "codebuddy_snapshot": entry}, ensure_ascii=False, indent=2))
        return 0
    if args.record_cooldown:
        try:
            entry = record_cooldown(
                args.record_cooldown,
                minutes=args.minutes,
                reset_at=args.reset_at,
                reason=args.reason,
                state_dir=state_dir,
            )
        except ValueError as e:
            print(f"错误: {e}", file=sys.stderr)
            return 2
        print(json.dumps({"status": "recorded", "cooldown": entry}, ensure_ascii=False, indent=2))
        return 0

    providers = None if args.provider == "all" else [args.provider]
    snap = get_quota_snapshot(providers=providers, refresh=args.refresh, state_dir=state_dir)
    print(json.dumps(snap, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
