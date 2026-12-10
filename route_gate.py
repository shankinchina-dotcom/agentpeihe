#!/usr/bin/env python3
"""route_gate.py — agentpeihe 确定性路由引擎与 Sticky Session 状态机。

纯 Python 标准库，零第三方依赖；可独立运行与单测，生产环境由
`compile_gate_prompt.py --auto-route` 单入口调用。

核心约束（严格对齐 SMART_ROUTING_AND_QUOTA_PROPOSAL.md 与 G0 准入矩阵）：
  1. 先验真再入池：未通过实机验真的通道（Grok）默认禁用；
     exec_google（gemini-4-neon-high）、exec_codebuddy_glm（glm-5.4）与 exec_openai（gpt-6.1-sol）已启用入池。
  2. 硬过滤顺序：未验真 / pending_membership / registry 冷却 / 分钟级冷却 / --exclude-vendor。
  3. 双异厂商 Reviewer：必须同时满足 vendor != executor_vendor 且 vendor != brain_vendor；
     无合法第三厂商时明确返回 status="no_available_route"，绝不放宽约束。
  4. 额度感知策略：
     - low（CodeBuddy <1000 或可靠窗口用量 >85%）：非高危任务禁自动升级高倍率模型，
       检索/文档类强制压到已验真免费通道。
     - unknown（不视为充足，也不伪造为 low）：普通任务只能走已验证的低成本/免费通道；
       高危升级必须目标池状态明确，否则返回 no_available_route。
  5. Sticky Session 三元组判定 (agent_id, model, harness)：
     全一致 -> followup；任一变化 -> 新三段式 session_title + initial + needs_state_summary=True。
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import re
import sys
from pathlib import Path
from typing import Any

# 允许脚本直接运行或作为模块加载
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import check_quota as cq  # noqa: E402

DEFAULT_REGISTRY = Path.home() / ".agent-collaboration" / "model-capability-registry.md"

ROLE_CN = {
    "executor": "关二爷",
    "reviewer": "法正",
    "specialist": "马良",
}

TASK_CLASSES = (
    "frontend-ui",
    "backend-integration",
    "complex-debugging",
    "architecture-final-review",
    "retrieval-formatting",
    "security-data",
)

RISKS = ("low", "medium", "high")


@dataclasses.dataclass(frozen=True)
class ChannelSpec:
    agent_id: str
    model: str
    harness: str
    vendor: str
    pool: str
    tier: str  # "free" | "low_cost" | "standard" | "high_cost"
    title_seg: str  # 三段式后两段，例如 "codebuddy·DS"
    verified: bool = True
    registry_keywords: tuple[str, ...] = ()
    pending_membership: bool = False


def default_channels() -> dict[str, ChannelSpec]:
    """按 G0 实测准入矩阵构建默认通道表（未通过 G0 的通道默认 verified=False）。"""
    return {
        "exec_codebuddy_ds": ChannelSpec(
            agent_id="exec_codebuddy_ds",
            model="deepseek-v4.1-flash",
            harness="acp:codebuddy-ds",
            vendor="deepseek",
            pool="codebuddy",
            tier="low_cost",
            title_seg="codebuddy·DS",
            verified=True,
            registry_keywords=("deepseek v4.1", "deepseek-v4.1-flash", "exec_codebuddy_ds"),
        ),
        "exec_codebuddy_mm": ChannelSpec(
            agent_id="exec_codebuddy_mm",
            model="minimax-m4",
            harness="acp:codebuddy-mm",
            vendor="minimax",
            pool="codebuddy",
            tier="high_cost",
            title_seg="codebuddy·MM",
            verified=True,
            registry_keywords=("minimax m4", "minimax-m4", "exec_codebuddy_mm"),
        ),
        "exec_codebuddy_hy4": ChannelSpec(
            agent_id="exec_codebuddy_hy4",
            model="hy4flash-free",
            harness="acp:codebuddy-hy4",
            vendor="hunyuan",
            pool="codebuddy",
            tier="free",
            title_seg="codebuddy·HY4",
            verified=True,
            registry_keywords=("hy4flash-free", "exec_codebuddy_hy4"),
        ),
        # CodeBuddy GLM-5.4 通道（2026-12-10 Boss 指定替代 MiMo 入池）
        "exec_codebuddy_glm": ChannelSpec(
            agent_id="exec_codebuddy_glm",
            model="glm-5.4",
            harness="acp:codebuddy-glm",
            vendor="zhipu",
            pool="codebuddy",
            tier="high_cost",
            title_seg="codebuddy·GLM",
            verified=True,
            registry_keywords=("glm 5.4", "glm-5.4", "exec_codebuddy_glm"),
        ),
        # G0+G3：agy 会员、usage 探针及 gemini-4-neon-high 实机只读复核会话已验真通过；
        # 走官方 ACP 协议（acp:antigravity-acp），避免 agy 1.5.27 内部 connect-RPC CSRF 401 问题
        "exec_google": ChannelSpec(
            agent_id="exec_google",
            model="gemini-4-neon-high",
            harness="acp:antigravity-acp",
            vendor="google",
            pool="google",
            tier="standard",
            title_seg="agy·Neon",
            verified=True,
            registry_keywords=("gemini-4-neon", "gemini 4 neon", "exec_google"),
        ),
        "exec_moonshot": ChannelSpec(
            agent_id="exec_moonshot",
            model="kimi-code/k3.1-pro",
            harness="kimi-native",
            vendor="moonshot",
            pool="moonshot",
            tier="standard",
            title_seg="kimi·K3.1",
            verified=True,
            registry_keywords=("kimi k3.1", "k3.1-pro", "exec_moonshot"),
        ),
        # G0：not authenticated，无非交互 usage → 默认关闭
        "exec_xai": ChannelSpec(
            agent_id="exec_xai",
            model="grok-4.7",
            harness="acp:grok-build",
            vendor="xai",
            pool="xai",
            tier="standard",
            title_seg="grok·4.7",
            verified=False,
            registry_keywords=("grok 4.7", "grok-4.7", "exec_xai"),
        ),
        # 2026-12-10 Boss 启用：本机 codex-cli 0.175.0 已登录，钉 GPT-6.1 Sol（1M）
        "exec_openai": ChannelSpec(
            agent_id="exec_openai",
            model="gpt-6.1-sol",
            harness="codex",
            vendor="openai",
            pool="openai",
            tier="standard",
            title_seg="codex·6.1",
            verified=True,
            registry_keywords=("codex", "gpt-6.1-sol", "gpt-6.1", "exec_openai"),
        ),
    }


def parse_registry(
    registry_path: Path | None, today: datetime.date | None = None
) -> dict[str, Any]:
    """解析 model-capability-registry.md 的 cooldown-until 与 accepted evidence 状态。"""
    result: dict[str, Any] = {
        "exists": False,
        "has_any_accepted_evidence": False,
        "cooldowns": {},  # {row_key_lower: "YYYY-MM-DD"}
        "accepted_rows": set(),
    }
    if not registry_path or not registry_path.is_file():
        return result
    result["exists"] = True
    text = registry_path.read_text(encoding="utf-8", errors="replace")
    today_iso = (today or datetime.date.today()).isoformat()

    no_evidence_marker = "no accepted capability evidence is registered yet" in text.lower()
    result["has_any_accepted_evidence"] = not no_evidence_marker

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|") or stripped.count("|") < 3:
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        first = cells[0].lower()
        if not first or set(first) <= {"-", ":"} or first in ("model", "模型", "agent"):
            continue
        m = re.search(r"cooldown-until:\s*(\d{4}-\d{2}-\d{2})", stripped)
        if m and m.group(1) > today_iso:
            result["cooldowns"][first] = m.group(1)
        if not no_evidence_marker and any(
            k in stripped.lower() for k in ("accepted", "qualified", "proven")
        ):
            result["accepted_rows"].add(first)
    return result


def _in_registry_cooldown(ch: ChannelSpec, reg_cooldowns: dict[str, str]) -> str | None:
    if not reg_cooldowns:
        return None
    keys = [ch.agent_id.lower(), ch.model.lower(), *ch.registry_keywords]
    for row_key, until in reg_cooldowns.items():
        for k in keys:
            if k and (k in row_key or row_key in k):
                return until
    return None


def _has_registry_evidence(ch: ChannelSpec, reg_info: dict[str, Any]) -> bool:
    if not reg_info.get("has_any_accepted_evidence"):
        return False
    accepted = reg_info.get("accepted_rows") or set()
    keys = [ch.agent_id.lower(), ch.model.lower(), *ch.registry_keywords]
    for row_key in accepted:
        for k in keys:
            if k and (k in row_key or row_key in k):
                return True
    return False


def _candidate_order(
    *,
    role: str,
    task_class: str,
    risk: str,
    retry: int,
    brain_vendor: str,
    swarm_needed: bool,
    swarm_brain_verified: bool,
) -> list[str]:
    if role == "executor":
        order: list[str] = []
        if swarm_needed and brain_vendor != "moonshot" and swarm_brain_verified:
            order.append("exec_moonshot")
        if risk == "high" or retry >= 2:
            order.append("exec_codebuddy_mm")
        elif task_class == "frontend-ui":
            order.extend(["exec_codebuddy_glm", "exec_codebuddy_ds"])
        elif risk == "low" and retry == 0:
            # 2026-12-10 Boss 拍板：HY4 Flash 3 关校准 3/3 一次通过（0 积分），
            # 低风险首轮常规开发默认走免费 HY4 Flash，不可用/返工(retry>=1)/中风险切回 DS。
            order.extend(["exec_codebuddy_hy4", "exec_codebuddy_ds"])
        else:
            order.append("exec_codebuddy_ds")
        return order

    if role == "reviewer":
        # 固定降级顺序，不临时猜测
        return [
            "exec_google",
            "exec_codebuddy_mm",
            "exec_moonshot",
            "exec_xai",
            "exec_openai",
        ]

    if role == "specialist":
        if task_class == "security-data":
            return ["exec_google", "exec_codebuddy_mm", "exec_codebuddy_ds"]
        if task_class == "retrieval-formatting":
            return ["exec_codebuddy_hy4", "exec_codebuddy_ds"]
        return ["exec_codebuddy_hy4", "exec_codebuddy_ds"]

    return []


def route_gate(
    *,
    role: str,
    task_class: str,
    risk: str = "low",
    retry: int = 0,
    brain_vendor: str = "moonshot",
    executor_vendor: str | None = None,
    exclude_vendors: list[str] | set[str] | None = None,
    current_agent_id: str | None = None,
    current_model: str | None = None,
    current_harness: str | None = None,
    swarm_needed: bool = False,
    swarm_brain_verified: bool = False,
    channels: dict[str, ChannelSpec] | None = None,
    quota_snapshot: dict[str, Any] | None = None,
    registry_path: Path | None = DEFAULT_REGISTRY,
    require_registry_evidence: bool = False,
    state_dir: Path = cq.DEFAULT_STATE_DIR,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """执行确定性路由并计算 Sticky Session 状态机结果。"""
    if role not in ROLE_CN:
        raise ValueError(f"未知 role: {role!r}（仅允许 {'/'.join(ROLE_CN)}）")
    if task_class not in TASK_CLASSES:
        raise ValueError(f"未知 task_class: {task_class!r}")
    if risk not in RISKS:
        raise ValueError(f"未知 risk: {risk!r}")
    if retry < 0:
        raise ValueError("retry 不能为负数")

    brain_v = (brain_vendor or "moonshot").strip().lower()
    exec_v = executor_vendor.strip().lower() if executor_vendor else None
    excluded = {v.strip().lower() for v in (exclude_vendors or []) if v and v.strip()}

    if role == "reviewer" and not exec_v:
        return {
            "status": "no_available_route",
            "role": role,
            "task_class": task_class,
            "risk": risk,
            "retry": retry,
            "reason": "missing_executor_vendor_for_reviewer",
            "rejected_candidates": [],
        }

    now_dt = now or cq.utc_now()
    chan_map = channels if channels is not None else default_channels()
    reg_info = parse_registry(registry_path, today=now_dt.date())
    reg_cooldowns = reg_info["cooldowns"]

    candidates = _candidate_order(
        role=role,
        task_class=task_class,
        risk=risk,
        retry=retry,
        brain_vendor=brain_v,
        swarm_needed=swarm_needed,
        swarm_brain_verified=swarm_brain_verified,
    )

    if quota_snapshot is None:
        # 仅按需探测已验真候选实际涉及的额度池，避免普通 DS/HY4 派单被 agy/kimi 探针拖慢
        needed_pools = sorted(
            {
                chan_map[cid].pool
                for cid in candidates
                if cid in chan_map
                and chan_map[cid].verified
                and not chan_map[cid].pending_membership
            }
        )
        quota_snapshot = cq.get_quota_snapshot(
            providers=needed_pools,
            state_dir=state_dir,
            now=now_dt,
        )

    pools_info = quota_snapshot.get("pools") if isinstance(quota_snapshot.get("pools"), dict) else {}
    active_cds = (
        quota_snapshot.get("active_cooldowns")
        if isinstance(quota_snapshot.get("active_cooldowns"), dict)
        else cq.load_active_cooldowns(state_dir=state_dir, now=now_dt)
    )

    is_high_risk_upgrade = role == "executor" and (risk == "high" or retry >= 2)
    rejected: list[dict[str, str]] = []
    chosen: ChannelSpec | None = None
    chosen_pool_status: str = "unknown"

    for cid in candidates:
        ch = chan_map.get(cid)
        if ch is None:
            rejected.append({"agent_id": cid, "reason": "unknown_channel"})
            continue

        # 1. 硬过滤：G0 验真 / pending_membership
        if ch.pending_membership:
            rejected.append({"agent_id": cid, "reason": "pending_membership"})
            continue
        if not ch.verified:
            rejected.append({"agent_id": cid, "reason": "unverified_g0"})
            continue

        # 2. 硬过滤：registry 能力证据（可选门禁）
        if require_registry_evidence and not _has_registry_evidence(ch, reg_info):
            rejected.append({"agent_id": cid, "reason": "missing_accepted_capability_evidence"})
            continue

        # 3. 硬过滤：exclude_vendors
        if ch.vendor in excluded:
            rejected.append({"agent_id": cid, "reason": f"excluded_vendor:{ch.vendor}"})
            continue

        # 4. 硬过滤：Reviewer 双异厂商（同时异于 executor_vendor 和 brain_vendor）
        if role == "reviewer":
            if exec_v and ch.vendor == exec_v:
                rejected.append(
                    {"agent_id": cid, "reason": f"same_vendor_as_executor:{ch.vendor}"}
                )
                continue
            if ch.vendor == brain_v:
                rejected.append({"agent_id": cid, "reason": f"same_vendor_as_brain:{ch.vendor}"})
                continue

        # 5. 硬过滤：registry 按天 cooldown
        reg_cd = _in_registry_cooldown(ch, reg_cooldowns)
        if reg_cd:
            rejected.append({"agent_id": cid, "reason": f"registry_cooldown_until:{reg_cd}"})
            continue

        # 6. 硬过滤：分钟级 cooldown（匹配 vendor 或 pool）
        if ch.vendor in active_cds or ch.pool in active_cds:
            cd_obj = active_cds.get(ch.vendor) or active_cds.get(ch.pool) or {}
            rejected.append(
                {
                    "agent_id": cid,
                    "reason": f"minute_cooldown_until:{cd_obj.get('cooldown_until')}",
                }
            )
            continue

        # 7. 读取 pool 额度状态
        pool_entry = pools_info.get(ch.pool) if isinstance(pools_info.get(ch.pool), dict) else None
        pool_status = (pool_entry or {}).get("status", "unknown")

        if pool_status in ("cooldown", "pending_membership"):
            rejected.append({"agent_id": cid, "reason": f"pool_{pool_status}"})
            continue

        # 8. 额度收紧策略（low / unknown）
        if pool_status == "low":
            if risk != "high" and ch.tier == "high_cost":
                rejected.append({"agent_id": cid, "reason": "low_quota_blocks_high_cost"})
                continue
            if role == "specialist" and task_class == "retrieval-formatting" and ch.tier != "free":
                rejected.append({"agent_id": cid, "reason": "low_quota_forces_free_retrieval"})
                continue

        elif pool_status == "unknown":
            if is_high_risk_upgrade:
                rejected.append({"agent_id": cid, "reason": "unknown_quota_blocks_high_risk_upgrade"})
                continue
            if ch.tier not in ("free", "low_cost"):
                rejected.append({"agent_id": cid, "reason": "unknown_quota_allows_low_cost_only"})
                continue

        chosen = ch
        chosen_pool_status = pool_status
        break

    if chosen is None:
        reason = "no_dual_heterogeneous_reviewer" if role == "reviewer" else "all_candidates_rejected"
        if rejected and all("unknown_quota" in r["reason"] for r in rejected):
            reason = "quota_status_unknown_for_required_tier"
        return {
            "status": "no_available_route",
            "role": role,
            "task_class": task_class,
            "risk": risk,
            "retry": retry,
            "reason": reason,
            "rejected_candidates": rejected,
        }

    # Sticky Session 三元组判定
    has_prev = any(x is not None and str(x).strip() != "" for x in (current_agent_id, current_model, current_harness))
    same_binding = (
        has_prev
        and current_agent_id == chosen.agent_id
        and current_model == chosen.model
        and current_harness == chosen.harness
    )
    if same_binding:
        recommended_mode = "followup"
        needs_state_summary = False
    else:
        recommended_mode = "initial"
        needs_state_summary = has_prev

    session_title = f"{ROLE_CN[role]}·{chosen.title_seg}"

    vendor_check = "pass"
    if role == "reviewer":
        vendor_check_detail = (
            f"Executor vendor = {exec_v}, Brain vendor = {brain_v}, "
            f"Reviewer vendor = {chosen.vendor} (all distinct)"
        )
    else:
        vendor_check_detail = f"Role={role}, vendor={chosen.vendor}, brain_vendor={brain_v}"

    return {
        "status": "ok",
        "role": role,
        "task_class": task_class,
        "risk": risk,
        "retry": retry,
        "agent_id": chosen.agent_id,
        "model": chosen.model,
        "harness": chosen.harness,
        "vendor": chosen.vendor,
        "pool": chosen.pool,
        "quota_status": chosen_pool_status,
        "session_title": session_title,
        "recommended_mode": recommended_mode,
        "needs_state_summary": needs_state_summary,
        "vendor_check": vendor_check,
        "vendor_check_detail": vendor_check_detail,
        "rejected_candidates": rejected,
    }


def _split_vendors(raw: list[str] | None) -> list[str]:
    out: list[str] = []
    for item in raw or []:
        for part in item.split(","):
            s = part.strip().lower()
            if s:
                out.append(s)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="agentpeihe 确定性路由引擎与 Sticky Session 状态机")
    ap.add_argument("--role", required=True, choices=sorted(ROLE_CN))
    ap.add_argument("--task-class", required=True, choices=TASK_CLASSES)
    ap.add_argument("--risk", default="low", choices=RISKS)
    ap.add_argument("--retry", type=int, default=0)
    ap.add_argument("--brain-vendor", default="moonshot")
    ap.add_argument("--executor-vendor", default=None)
    ap.add_argument("--exclude-vendor", action="append", default=[])
    ap.add_argument("--current-agent-id", default=None)
    ap.add_argument("--current-model", default=None)
    ap.add_argument("--current-harness", default=None)
    ap.add_argument("--swarm-needed", action="store_true")
    ap.add_argument("--require-registry-evidence", action="store_true")
    ap.add_argument("--registry", default=str(DEFAULT_REGISTRY))
    ap.add_argument("--state-dir", default=str(cq.DEFAULT_STATE_DIR))
    args = ap.parse_args(argv)

    res = route_gate(
        role=args.role,
        task_class=args.task_class,
        risk=args.risk,
        retry=args.retry,
        brain_vendor=args.brain_vendor,
        executor_vendor=args.executor_vendor,
        exclude_vendors=_split_vendors(args.exclude_vendor),
        current_agent_id=args.current_agent_id,
        current_model=args.current_model,
        current_harness=args.current_harness,
        swarm_needed=args.swarm_needed,
        require_registry_evidence=args.require_registry_evidence,
        registry_path=Path(args.registry).expanduser() if args.registry else None,
        state_dir=Path(args.state_dir).expanduser(),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("status") == "ok" else 2


if __name__ == "__main__":
    sys.exit(main())
