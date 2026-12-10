#!/usr/bin/env python3
"""test_route_and_quota.py — check_quota.py / route_gate.py / compile_gate_prompt --auto-route 单元测试。

基于 G0 真实脱敏响应 fixture，覆盖：
  - Kimi / agy / WorkBuddy 三大适配器解析与降级（含 unknown / low / cooldown / pending_membership）
  - 缓存 300s TTL、过期不冒充实时、分钟级 429 冷却与缓存立即失效
  - 多进程并发写缓存与冷却状态（文件锁 + 锁内合并 + 原子替换，不丢更新、不损坏 JSON）
  - 常规 DS、前端 GLM（G0 门禁关/开）、高危/连败升级 MM、免费 HY4
  - Google 未入池与会员验真后入池
  - Reviewer 双异厂商（同时避开 Executor 与丞相）及无第三厂商明确返回 no_available_route
  - Sticky Session 三元组判定（followup vs 换模 initial + State Summary）与 429 重路由闭环
  - compile_gate_prompt.py --auto-route 确定性铁律：不同实时额度/冷却下，子 Agent Prompt 正文逐字节一致
  - gen_controller_bundle.py 全量 10 工人场景 UTF-8 字节数低于 11,673B 预警线
"""
from __future__ import annotations

import dataclasses
import datetime
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPILE = ROOT / "compile_gate_prompt.py"
CHECK_QUOTA = ROOT / "check_quota.py"
ROUTE_GATE = ROOT / "route_gate.py"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


cq = _load("check_quota")
rg = _load("route_gate")
cgp = _load("compile_gate_prompt")
gcb = _load("gen_controller_bundle")

# G0 真实脱敏 Kimi 响应（7d 100% 耗尽且缺 remaining 键；5h 剩余 95%；数字为字符串）
G0_KIMI_EXHAUSTED_7D = {
    "usage": {
        "limit": "100",
        "used": "100",
        "resetTime": "2026-12-10T15:51:41.843653Z",
    },
    "limits": [
        {
            "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
            "detail": {
                "limit": "100",
                "used": "5",
                "remaining": "95",
                "resetTime": "2026-12-10T07:51:41.843653Z",
            },
        }
    ],
    "usages": {
        "limit_5h": {"used_ratio": 0.0535, "reset_time": "2026-12-10T07:51:40Z"},
        "limit_7d": {"used_ratio": 1, "reset_time": "2026-12-10T15:51:41Z"},
    },
}

# Kimi 健康响应，但故意把 usages.*.used_ratio 设为失真的 0（验证不盲信 used_ratio）
KIMI_OK_WITH_BROKEN_RATIO = {
    "usage": {"limit": "100", "used": "90", "resetTime": "2026-12-17T00:00:00Z"},
    "limits": [
        {
            "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
            "detail": {
                "limit": "100",
                "used": "20",
                "remaining": "80",
                "resetTime": "2026-12-10T10:00:00Z",
            },
        }
    ],
    "usages": {
        "limit_5h": {"used_ratio": 0, "reset_time": "2026-12-10T10:00:00Z"},
        "limit_7d": {"used_ratio": 0, "reset_time": "2026-12-17T00:00:00Z"},
    },
}

# G0 真实脱敏 agy usage --json 响应
G0_AGY_USAGE_OK = {
    "status": "SUCCESS",
    "command": {
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "id": "gemini-weekly",
                            "window": "weekly",
                            "remaining_fraction": 0.9895,
                            "reset_time": "2026-12-17T04:44:02Z",
                        },
                        {
                            "id": "gemini-5h",
                            "window": "5h",
                            "remaining_fraction": 0.9878,
                            "reset_time": "2026-12-10T09:44:02Z",
                        },
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1},
                        {"id": "3p-5h", "window": "5h", "remaining_fraction": 1},
                    ],
                },
            ]
        }
    },
}


def _snap(codebuddy="ok", google="ok", moonshot="ok", credits=6500, active_cds=None):
    return {
        "checked_at": "2026-12-10T05:00:00Z",
        "ttl_seconds": 300,
        "pools": {
            "codebuddy": {
                "credits_left": None if codebuddy == "unknown" else credits,
                "checked_at": "2026-12-10T05:00:00Z",
                "source": "workbuddy_ipc",
                "stale": False,
                "status": codebuddy,
            },
            "google": {"status": google, "source": "agy_cli", "checked_at": "2026-12-10T05:00:00Z"},
            "moonshot": {"status": moonshot, "source": "kimi_api", "checked_at": "2026-12-10T05:00:00Z"},
        },
        "active_cooldowns": active_cds or {},
    }


def _channels(**enable):
    chans = rg.default_channels()
    for cid, flag in enable.items():
        chans[cid] = dataclasses.replace(chans[cid], verified=flag)
    return chans


class CheckQuotaAdaptersTest(unittest.TestCase):
    def test_kimi_g0_fixture_exhausted_7d_missing_remaining(self):
        res = cq.parse_kimi_usages_payload(G0_KIMI_EXHAUSTED_7D, "2026-12-10T04:46:00Z")
        self.assertEqual(res["status"], "cooldown")
        self.assertEqual(res["window_7d"]["remaining"], 0)
        self.assertEqual(res["window_7d"]["used_pct"], 100.0)
        self.assertEqual(res["window_5h"]["remaining"], 95)
        self.assertEqual(res["resets_at"], "2026-12-10T15:51:41.843653Z")
        self.assertIsNone(res["monthly"])

    def test_kimi_ignores_distorted_used_ratio(self):
        # 7d 实际已用 90% (>85%)，即使 used_ratio 失真为 0 也必须判为 low
        res = cq.parse_kimi_usages_payload(KIMI_OK_WITH_BROKEN_RATIO, "2026-12-10T05:00:00Z")
        self.assertEqual(res["status"], "low")
        self.assertEqual(res["window_7d"]["remaining"], 10)

    def test_kimi_expired_token_marks_stale_without_refresh(self):
        with tempfile.TemporaryDirectory() as d:
            cred = Path(d) / "kimi-code.json"
            cred.write_text(
                json.dumps(
                    {
                        "access_token": "redacted-token",
                        "refresh_token": "never-touch",
                        "expires_at": 1700000000,
                    }
                ),
                encoding="utf-8",
            )
            called = []
            res = cq.fetch_kimi_quota(
                credentials_path=cred,
                http_get=lambda *a: called.append(a),
                now=datetime.datetime(2026, 12, 10, 5, 0, tzinfo=datetime.timezone.utc),
            )
            self.assertEqual(called, [])
            self.assertEqual(res["status"], "unknown")
            self.assertTrue(res["stale"])
            self.assertEqual(res["reason"], "access_token_expired")
            self.assertNotIn("redacted-token", json.dumps(res))

    def test_agy_g0_fixture_ok_and_optional_reset_time(self):
        res = cq.parse_agy_usage_payload(G0_AGY_USAGE_OK, "2026-12-10T04:46:00Z")
        self.assertEqual(res["status"], "ok")
        self.assertAlmostEqual(res["window_5h"]["left_pct"], 98.78)
        self.assertAlmostEqual(res["window_weekly"]["left_pct"], 98.95)
        # 满额缺少 reset_time 时不报错
        full_payload = {
            "status": "SUCCESS",
            "command": {
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [{"id": "gemini-5h", "window": "5h", "remaining_fraction": 1}],
                        }
                    ]
                }
            },
        }
        full_res = cq.parse_agy_usage_payload(full_payload, "2026-12-10T04:46:00Z")
        self.assertEqual(full_res["status"], "ok")
        self.assertIsNone(full_res["window_5h"]["reset_time"])

    def test_agy_no_gemini_buckets_pending_membership(self):
        empty = {"status": "SUCCESS", "command": {"data": {"groups": []}}}
        res = cq.parse_agy_usage_payload(empty, "2026-12-10T04:46:00Z")
        self.assertEqual(res["status"], "pending_membership")

    def test_workbuddy_default_unknown_exact_five_fields(self):
        res = cq.fetch_codebuddy_quota(now=datetime.datetime(2026, 12, 10, 5, 0, tzinfo=datetime.timezone.utc))
        self.assertEqual(
            set(res.keys()),
            {"credits_left", "checked_at", "source", "stale", "status"},
        )
        self.assertIsNone(res["credits_left"])
        self.assertEqual(res["status"], "unknown")
        self.assertFalse(res["stale"])

    def test_workbuddy_thresholds(self):
        self.assertEqual(cq.fetch_codebuddy_quota(workbuddy_fetcher=lambda: 1500)["status"], "ok")
        self.assertEqual(cq.fetch_codebuddy_quota(workbuddy_fetcher=lambda: 999)["status"], "low")
        self.assertEqual(cq.fetch_codebuddy_quota(workbuddy_fetcher=lambda: 0)["status"], "cooldown")

    def test_cache_ttl_stale_and_cooldown_invalidation(self):
        with tempfile.TemporaryDirectory() as d:
            state_dir = Path(d)
            t0 = datetime.datetime(2026, 12, 10, 5, 0, tzinfo=datetime.timezone.utc)
            calls = {"cb": 0}

            def _cb_ok():
                calls["cb"] += 1
                return cq.fetch_codebuddy_quota(workbuddy_fetcher=lambda: 5000, now=t0)

            s1 = cq.get_quota_snapshot(
                providers=["codebuddy"], state_dir=state_dir, now=t0, codebuddy_fetcher=_cb_ok
            )
            self.assertEqual(s1["pools"]["codebuddy"]["credits_left"], 5000)
            self.assertEqual(calls["cb"], 1)

            # 100s 内命中缓存，不重复拉取
            t1 = t0 + datetime.timedelta(seconds=100)
            s2 = cq.get_quota_snapshot(
                providers=["codebuddy"], state_dir=state_dir, now=t1, codebuddy_fetcher=_cb_ok
            )
            self.assertEqual(calls["cb"], 1)
            self.assertEqual(s2["pools"]["codebuddy"]["credits_left"], 5000)

            # 超过 300s 后接口失效 → 标 stale=True 且 credits_left=None（绝不冒充 5000）
            t2 = t0 + datetime.timedelta(seconds=400)
            s3 = cq.get_quota_snapshot(
                providers=["codebuddy"],
                state_dir=state_dir,
                now=t2,
                codebuddy_fetcher=lambda: cq.fetch_codebuddy_quota(now=t2),
            )
            self.assertEqual(s3["pools"]["codebuddy"]["status"], "unknown")
            self.assertTrue(s3["pools"]["codebuddy"]["stale"])
            self.assertIsNone(s3["pools"]["codebuddy"]["credits_left"])

            # 记录 429 冷却 → 立即失效对应缓存
            cq.record_cooldown("deepseek", minutes=30, state_dir=state_dir, now=t2)
            cache_after = json.loads((state_dir / cq.CACHE_FILENAME).read_text(encoding="utf-8"))
            self.assertNotIn("codebuddy", cache_after.get("pools", {}))
            cds = cq.load_active_cooldowns(state_dir=state_dir, now=t2 + datetime.timedelta(minutes=5))
            self.assertIn("deepseek", cds)
            # 过期后自动清除
            cds_expired = cq.load_active_cooldowns(
                state_dir=state_dir, now=t2 + datetime.timedelta(minutes=31)
            )
            self.assertNotIn("deepseek", cds_expired)

    def test_agy_timeout_reason_and_default_timeout(self):
        import inspect

        sig = inspect.signature(cq.fetch_agy_quota)
        self.assertGreaterEqual(sig.parameters["timeout"].default, 20.0)

        def _raise_timeout(argv, t):
            raise subprocess.TimeoutExpired(argv, t)

        res = cq.fetch_agy_quota(cmd_runner=_raise_timeout)
        self.assertEqual(res["status"], "unknown")
        self.assertEqual(res["reason"], "agy_timeout")

    def test_multi_window_exhausted_picks_latest_reset_time(self):
        kimi_both = {
            "usage": {"limit": "100", "used": "100", "resetTime": "2026-12-17T15:00:00Z"},
            "limits": [
                {
                    "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                    "detail": {
                        "limit": "100",
                        "used": "100",
                        "remaining": "0",
                        "resetTime": "2026-12-10T08:00:00Z",
                    },
                }
            ],
        }
        rk = cq.parse_kimi_usages_payload(kimi_both, "2026-12-10T05:00:00Z")
        self.assertEqual(rk["status"], "cooldown")
        self.assertEqual(rk["resets_at"], "2026-12-17T15:00:00Z")

        agy_both = {
            "status": "SUCCESS",
            "command": {
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "id": "gemini-5h",
                                    "window": "5h",
                                    "remaining_fraction": 0.0,
                                    "reset_time": "2026-12-10T09:00:00Z",
                                },
                                {
                                    "id": "gemini-weekly",
                                    "window": "weekly",
                                    "remaining_fraction": 0.0,
                                    "reset_time": "2026-12-17T04:00:00Z",
                                },
                            ],
                        }
                    ]
                }
            },
        }
        ra = cq.parse_agy_usage_payload(agy_both, "2026-12-10T05:00:00Z")
        self.assertEqual(ra["status"], "cooldown")
        self.assertEqual(ra["resets_at"], "2026-12-17T04:00:00Z")

    def test_codebuddy_repeated_unknown_refresh_keeps_stale_false(self):
        with tempfile.TemporaryDirectory() as d:
            state_dir = Path(d)
            t0 = datetime.datetime(2026, 12, 10, 5, 0, tzinfo=datetime.timezone.utc)
            s1 = cq.get_quota_snapshot(
                providers=["codebuddy"],
                refresh=True,
                state_dir=state_dir,
                now=t0,
                codebuddy_fetcher=lambda: cq.fetch_codebuddy_quota(now=t0),
            )
            self.assertFalse(s1["pools"]["codebuddy"]["stale"])
            t1 = t0 + datetime.timedelta(seconds=10)
            s2 = cq.get_quota_snapshot(
                providers=["codebuddy"],
                refresh=True,
                state_dir=state_dir,
                now=t1,
                codebuddy_fetcher=lambda: cq.fetch_codebuddy_quota(now=t1),
            )
            self.assertEqual(s2["pools"]["codebuddy"]["status"], "unknown")
            self.assertFalse(s2["pools"]["codebuddy"]["stale"])


class ConcurrencyAtomicityTest(unittest.TestCase):
    """AgentSwarm 多进程并发写 quota-state.json：锁内合并 + 原子替换，不丢更新不坏 JSON。"""

    def test_multiprocess_concurrent_record_cooldown(self):
        with tempfile.TemporaryDirectory() as d:
            vendors = [f"vendor_{i}" for i in range(8)]
            procs = [
                subprocess.Popen(
                    [
                        sys.executable,
                        str(CHECK_QUOTA),
                        "--record-cooldown",
                        v,
                        "--minutes",
                        "45",
                        "--state-dir",
                        d,
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for v in vendors
            ]
            for p in procs:
                out, err = p.communicate(timeout=30)
                self.assertEqual(p.returncode, 0, f"stderr={err}, stdout={out}")

            state_path = Path(d) / cq.COOLDOWN_FILENAME
            data = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(set(data["cooldowns"].keys()), set(vendors))


class RouteGateTest(unittest.TestCase):
    def test_low_risk_backend_routes_to_free_hy4_and_escalates_on_medium_or_retry(self):
        # 低风险首轮常规开发 → 免费 HY4 Flash（0 积分），codebuddy=unknown 也可行
        r_low = rg.route_gate(
            role="executor",
            task_class="backend-integration",
            risk="low",
            retry=0,
            quota_snapshot=_snap(codebuddy="unknown"),
            registry_path=None,
        )
        self.assertEqual(r_low["status"], "ok")
        self.assertEqual(r_low["agent_id"], "exec_codebuddy_hy4")
        self.assertEqual(r_low["model"], "hy4flash-free")
        self.assertEqual(r_low["session_title"], "关二爷·codebuddy·HY4")
        self.assertEqual(r_low["recommended_mode"], "initial")
        self.assertFalse(r_low["needs_state_summary"])

        # 返工 (retry=1) → 升级 DS，要求新会话 + State Summary
        r_retry = rg.route_gate(
            role="executor",
            task_class="backend-integration",
            risk="low",
            retry=1,
            current_agent_id="exec_codebuddy_hy4",
            current_model="hy4flash-free",
            current_harness="acp:codebuddy-hy4",
            quota_snapshot=_snap(codebuddy="unknown"),
            registry_path=None,
        )
        self.assertEqual(r_retry["status"], "ok")
        self.assertEqual(r_retry["agent_id"], "exec_codebuddy_ds")
        self.assertEqual(r_retry["session_title"], "关二爷·codebuddy·DS")
        self.assertEqual(r_retry["recommended_mode"], "initial")
        self.assertTrue(r_retry["needs_state_summary"])

        # 中风险首轮 → 直接走 DS（即便 codebuddy=unknown）
        r_med = rg.route_gate(
            role="executor",
            task_class="backend-integration",
            risk="medium",
            retry=0,
            quota_snapshot=_snap(codebuddy="unknown"),
            registry_path=None,
        )
        self.assertEqual(r_med["status"], "ok")
        self.assertEqual(r_med["agent_id"], "exec_codebuddy_ds")
        self.assertEqual(r_med["session_title"], "关二爷·codebuddy·DS")
        self.assertEqual(r_med["recommended_mode"], "initial")
        self.assertFalse(r_med["needs_state_summary"])

        # 低风险且 HY4 不可用/被排除时 → 平滑回退 DS
        r_fallback = rg.route_gate(
            role="executor",
            task_class="backend-integration",
            risk="low",
            retry=0,
            exclude_vendors=["hunyuan"],
            quota_snapshot=_snap(codebuddy="unknown"),
            registry_path=None,
        )
        self.assertEqual(r_fallback["status"], "ok")
        self.assertEqual(r_fallback["agent_id"], "exec_codebuddy_ds")

    def test_frontend_glm_enabled_by_default_and_gated_when_disabled(self):
        # 显式关闭 GLM 验真门禁 → 降级 DS
        r1 = rg.route_gate(
            role="executor",
            task_class="frontend-ui",
            risk="low",
            channels=_channels(exec_codebuddy_glm=False),
            quota_snapshot=_snap(codebuddy="ok"),
            registry_path=None,
        )
        self.assertEqual(r1["agent_id"], "exec_codebuddy_ds")

        # 默认已启用 GLM → 命中 GLM
        r2 = rg.route_gate(
            role="executor",
            task_class="frontend-ui",
            risk="low",
            quota_snapshot=_snap(codebuddy="ok"),
            registry_path=None,
        )
        self.assertEqual(r2["agent_id"], "exec_codebuddy_glm")
        self.assertEqual(r2["session_title"], "关二爷·codebuddy·GLM")

        # codebuddy=low 时非高危前端禁止自动用 GLM → 降级 DS
        r3 = rg.route_gate(
            role="executor",
            task_class="frontend-ui",
            risk="medium",
            quota_snapshot=_snap(codebuddy="low", credits=800),
            registry_path=None,
        )
        self.assertEqual(r3["agent_id"], "exec_codebuddy_ds")

    def test_high_risk_or_retry_upgrades_to_mm_and_blocks_on_unknown(self):
        # 额度明确 ok 时，retry>=2 升级 MM 且提示 State Summary + initial
        r_ok = rg.route_gate(
            role="executor",
            task_class="complex-debugging",
            risk="medium",
            retry=2,
            current_agent_id="exec_codebuddy_ds",
            current_model="deepseek-v4.1-flash",
            current_harness="acp:codebuddy-ds",
            quota_snapshot=_snap(codebuddy="ok"),
            registry_path=None,
        )
        self.assertEqual(r_ok["status"], "ok")
        self.assertEqual(r_ok["agent_id"], "exec_codebuddy_mm")
        self.assertEqual(r_ok["session_title"], "关二爷·codebuddy·MM")
        self.assertEqual(r_ok["recommended_mode"], "initial")
        self.assertTrue(r_ok["needs_state_summary"])

        # 额度 unknown 时，高危升级必须返回 no_available_route
        r_unk = rg.route_gate(
            role="executor",
            task_class="complex-debugging",
            risk="high",
            retry=0,
            quota_snapshot=_snap(codebuddy="unknown"),
            registry_path=None,
        )
        self.assertEqual(r_unk["status"], "no_available_route")
        self.assertEqual(r_unk["reason"], "quota_status_unknown_for_required_tier")

    def test_specialist_free_hy4_and_security_google(self):
        r_doc = rg.route_gate(
            role="specialist",
            task_class="retrieval-formatting",
            risk="low",
            quota_snapshot=_snap(codebuddy="unknown"),
            registry_path=None,
        )
        self.assertEqual(r_doc["status"], "ok")
        self.assertEqual(r_doc["agent_id"], "exec_codebuddy_hy4")
        self.assertEqual(r_doc["session_title"], "马良·codebuddy·HY4")

        # exec_google 默认已验真：安全审计直接优先 Neon
        r_sec = rg.route_gate(
            role="specialist",
            task_class="security-data",
            risk="high",
            quota_snapshot=_snap(google="ok"),
            registry_path=None,
        )
        self.assertEqual(r_sec["status"], "ok")
        self.assertEqual(r_sec["agent_id"], "exec_google")
        self.assertEqual(r_sec["session_title"], "马良·agy·Neon")

    def test_reviewer_dual_heterogeneous_and_no_route_when_missing_third_vendor(self):
        # Google 未入池时：丞相=moonshot, Executor=deepseek → 选 MM（同时异于 deepseek 和 moonshot）
        r1 = rg.route_gate(
            role="reviewer",
            task_class="backend-integration",
            risk="medium",
            brain_vendor="moonshot",
            executor_vendor="deepseek",
            channels=_channels(exec_google=False),
            quota_snapshot=_snap(codebuddy="ok"),
            registry_path=None,
        )
        self.assertEqual(r1["status"], "ok")
        self.assertEqual(r1["agent_id"], "exec_codebuddy_mm")
        self.assertEqual(r1["vendor_check"], "pass")

        # 丞相=moonshot, Executor 已升级 minimax, Google 冷却且无第三厂商 → 必须失败，不放宽双异厂商
        r_deadlock = rg.route_gate(
            role="reviewer",
            task_class="backend-integration",
            risk="high",
            brain_vendor="moonshot",
            executor_vendor="minimax",
            quota_snapshot=_snap(codebuddy="ok", moonshot="ok", google="cooldown"),
            registry_path=None,
        )
        self.assertEqual(r_deadlock["status"], "no_available_route")
        self.assertEqual(r_deadlock["reason"], "no_dual_heterogeneous_reviewer")

        # 默认通道下 exec_google（Neon）已验真入池 → 优先选 exec_google，解除死锁
        r_neon = rg.route_gate(
            role="reviewer",
            task_class="backend-integration",
            risk="high",
            brain_vendor="moonshot",
            executor_vendor="minimax",
            quota_snapshot=_snap(google="ok"),
            registry_path=None,
        )
        self.assertEqual(r_neon["status"], "ok")
        self.assertEqual(r_neon["agent_id"], "exec_google")
        self.assertEqual(r_neon["model"], "gemini-4-neon-high")
        self.assertEqual(r_neon["session_title"], "法正·agy·Neon")

    def test_sticky_session_triplet_followup_vs_initial(self):
        # 三元组完全一致 → followup（中风险默认 DS）
        r_same = rg.route_gate(
            role="executor",
            task_class="backend-integration",
            risk="medium",
            current_agent_id="exec_codebuddy_ds",
            current_model="deepseek-v4.1-flash",
            current_harness="acp:codebuddy-ds",
            quota_snapshot=_snap(codebuddy="unknown"),
            registry_path=None,
        )
        self.assertEqual(r_same["recommended_mode"], "followup")
        self.assertFalse(r_same["needs_state_summary"])

        # 低风险 HY4 三元组完全一致 → 同样 followup
        r_hy4_same = rg.route_gate(
            role="executor",
            task_class="backend-integration",
            risk="low",
            current_agent_id="exec_codebuddy_hy4",
            current_model="hy4flash-free",
            current_harness="acp:codebuddy-hy4",
            quota_snapshot=_snap(codebuddy="unknown"),
            registry_path=None,
        )
        self.assertEqual(r_hy4_same["recommended_mode"], "followup")
        self.assertFalse(r_hy4_same["needs_state_summary"])

        # harness 或 model 任一变化 → initial + needs_state_summary
        r_diff = rg.route_gate(
            role="executor",
            task_class="backend-integration",
            risk="medium",
            current_agent_id="exec_codebuddy_ds",
            current_model="deepseek-v4-old",
            current_harness="acp:codebuddy-ds",
            quota_snapshot=_snap(codebuddy="unknown"),
            registry_path=None,
        )
        self.assertEqual(r_diff["recommended_mode"], "initial")
        self.assertTrue(r_diff["needs_state_summary"])

    def test_429_closed_loop_reroute(self):
        with tempfile.TemporaryDirectory() as d:
            state_dir = Path(d)
            now = datetime.datetime(2026, 12, 10, 6, 0, tzinfo=datetime.timezone.utc)
            # 1. 收到 deepseek 429 → 记录冷却并失效缓存
            cq.record_cooldown("deepseek", minutes=20, state_dir=state_dir, now=now)
            # 2. 重新路由：retry=2 + exclude deepseek → 切到 MM（需新会话 + State Summary）
            res = rg.route_gate(
                role="executor",
                task_class="backend-integration",
                risk="medium",
                retry=2,
                exclude_vendors=["deepseek"],
                current_agent_id="exec_codebuddy_ds",
                current_model="deepseek-v4.1-flash",
                current_harness="acp:codebuddy-ds",
                quota_snapshot=_snap(
                    codebuddy="ok",
                    active_cds=cq.load_active_cooldowns(state_dir=state_dir, now=now),
                ),
                registry_path=None,
                state_dir=state_dir,
                now=now,
            )
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["agent_id"], "exec_codebuddy_mm")
            self.assertEqual(res["session_title"], "关二爷·codebuddy·MM")
            self.assertEqual(res["recommended_mode"], "initial")
            self.assertTrue(res["needs_state_summary"])

    def test_registry_cooldown_and_evidence_gate(self):
        with tempfile.TemporaryDirectory() as d:
            reg = Path(d) / "registry.md"
            reg.write_text(
                "No accepted capability evidence is registered yet.\n"
                "| DeepSeek V4.1 Flash | 60 | cooldown-until: 2099-12-31 |\n",
                encoding="utf-8",
            )
            r_cd = rg.route_gate(
                role="executor",
                task_class="backend-integration",
                risk="medium",
                quota_snapshot=_snap(codebuddy="ok"),
                registry_path=reg,
            )
            self.assertEqual(r_cd["status"], "no_available_route")
            self.assertIn("registry_cooldown_until:2099-12-31", str(r_cd["rejected_candidates"]))

            reg2 = Path(d) / "registry2.md"
            reg2.write_text("No accepted capability evidence is registered yet.\n", encoding="utf-8")
            r_ev = rg.route_gate(
                role="executor",
                task_class="backend-integration",
                risk="medium",
                quota_snapshot=_snap(codebuddy="ok"),
                registry_path=reg2,
                require_registry_evidence=True,
            )
            self.assertEqual(r_ev["status"], "no_available_route")
            self.assertIn("missing_accepted_capability_evidence", str(r_ev["rejected_candidates"]))

    def test_registry_cooldown_does_not_block_sibling_model_same_vendor(self):
        with tempfile.TemporaryDirectory() as d:
            reg = Path(d) / "registry.md"
            reg.write_text(
                "| GLM 5.2 (zhipu) | 60 | cooldown-until: 2099-12-31 |\n",
                encoding="utf-8",
            )
            r = rg.route_gate(
                role="executor",
                task_class="frontend-ui",
                risk="low",
                channels=_channels(exec_codebuddy_glm=True),
                quota_snapshot=_snap(codebuddy="ok"),
                registry_path=reg,
            )
            self.assertEqual(r["status"], "ok")
            self.assertEqual(r["agent_id"], "exec_codebuddy_glm")

    def test_selective_pool_refresh_skips_unrelated_pools(self):
        with tempfile.TemporaryDirectory() as d:
            called_providers = []
            orig = cq.get_quota_snapshot

            def _spy(*, providers=None, **kwargs):
                called_providers.append(providers)
                return _snap(codebuddy="unknown")

            with mock.patch.object(rg.cq, "get_quota_snapshot", side_effect=_spy):
                res = rg.route_gate(
                    role="executor",
                    task_class="backend-integration",
                    risk="low",
                    registry_path=None,
                    state_dir=Path(d),
                )
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["agent_id"], "exec_codebuddy_hy4")
            self.assertEqual(called_providers, [["codebuddy"]])
            self.assertIsNotNone(orig)


class AutoRoutePromptDeterminismTest(unittest.TestCase):
    """核心铁律：不同实时额度或冷却时间戳下，子 Agent Prompt 正文必须逐字节一致。"""

    def test_prompt_byte_identical_across_quota_and_timestamps(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "proj"
            repo.mkdir()
            (repo / "AGENTS.md").write_text("# 规则\n- 保持确定性\n", encoding="utf-8")

            common = dict(
                project=repo,
                role="executor",
                gate="G2",
                goal="实现自动路由",
                allowed="修改 agentpeihe/",
                forbidden="修改 omnigent-zh-cn/",
                validation="全部单测通过",
                stop="遇到未授权变更",
                task_class="backend-integration",
                risk="low",
                retry=0,
                registry_path=None,
            )

            out_ok = cgp.compile_with_auto_route(
                **common,
                quota_snapshot=_snap(codebuddy="ok", credits=8500),
                now=datetime.datetime(2026, 12, 10, 5, 0, tzinfo=datetime.timezone.utc),
            )
            out_low = cgp.compile_with_auto_route(
                **common,
                quota_snapshot=_snap(codebuddy="low", credits=600),
                now=datetime.datetime(2026, 12, 10, 9, 30, tzinfo=datetime.timezone.utc),
            )
            out_unk = cgp.compile_with_auto_route(
                **common,
                quota_snapshot=_snap(codebuddy="unknown"),
                now=datetime.datetime(2026, 12, 11, 14, 15, tzinfo=datetime.timezone.utc),
            )

            # 外层元信息随实时额度变化
            self.assertEqual(out_ok["route"]["quota_status"], "ok")
            self.assertEqual(out_low["route"]["quota_status"], "low")
            self.assertEqual(out_unk["route"]["quota_status"], "unknown")

            # 但子 Agent Prompt 正文必须逐字节完全一致！
            self.assertEqual(out_ok["prompt"], out_low["prompt"])
            self.assertEqual(out_ok["prompt"], out_unk["prompt"])
            self.assertNotIn("8500", out_ok["prompt"])
            self.assertNotIn("2026-12-10", out_ok["prompt"])
            self.assertNotIn("exec_codebuddy_ds", out_ok["prompt"])

    def test_cli_auto_route_no_available_route_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "proj"
            repo.mkdir()
            r = subprocess.run(
                [
                    sys.executable,
                    str(COMPILE),
                    "--auto-route",
                    "--project",
                    str(repo),
                    "--role",
                    "reviewer",
                    "--task-class",
                    "backend-integration",
                    "--risk",
                    "high",
                    "--brain-vendor",
                    "moonshot",
                    "--executor-vendor",
                    "minimax",
                    "--exclude-vendor",
                    "google",
                    "--state-dir",
                    d,
                    "--registry",
                    str(Path(d) / "none.md"),
                    "--gate",
                    "G2",
                    "--goal",
                    "复核",
                    "--allowed",
                    "只读",
                    "--forbidden",
                    "写文件",
                    "--validation",
                    "PASS",
                    "--stop",
                    "完成",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(r.returncode, 2)
            payload = json.loads(r.stdout)
            self.assertEqual(payload["route"]["status"], "no_available_route")
            self.assertIsNone(payload["prompt"])


class ControllerPromptTrimTest(unittest.TestCase):
    """验证 G1 精简后，模拟本机全量 10 工人场景仍远低于 11,673B 预警线。"""

    def test_full_ten_worker_prompt_under_warning_threshold(self):
        full_det = {
            "has_agy": True,
            "agy_path": "/Users/shankluo/.local/bin/agy",
            "has_claude": True,
            "claude_vendor": "deepseek",
            "has_codex": False,
            "has_pi": False,
            "has_kimi": True,
            "has_grok": True,
            "has_codebuddy": True,
            "codebuddy_model": "deepseek-v4.1-flash",
            "has_hermes": True,
            "hermes_model": "deepseek-flash",
            "hermes_provider": "deepseek",
            "hermes_plan_model": None,
            "cooldowns": {},
            "pi_providers": [],
        }
        files, workers, brain, _notes = gcb.build(full_det, "kimi", no_codex=True)
        self.assertEqual(brain, "kimi")
        self.assertEqual(len(workers), 10)
        size = gcb.prompt_block_bytes(files["config.yaml"])
        self.assertLess(size, gcb.PROMPT_WARNING_THRESHOLD_BYTES)
        self.assertIn("--auto-route", files["config.yaml"])
        self.assertIn("--record-cooldown", files["config.yaml"])
        self.assertIn("no_available_route", files["config.yaml"])


class CodeBuddySanctionedAdapterTest(unittest.TestCase):
    """验证 CodeBuddy 命令行适配器与手工确认快照（TTL + 过期不冒充实时）。"""

    def test_cmd_adapter_parses_json_and_plain_number(self):
        t0 = datetime.datetime(2026, 12, 10, 10, 0, tzinfo=datetime.timezone.utc)
        res_json = cq.fetch_codebuddy_quota(
            quota_cmd="cb-quota --json",
            cmd_runner=lambda argv, timeout: (0, '{"credits_left": 820}', ""),
            now=t0,
        )
        self.assertEqual(res_json["credits_left"], 820)
        self.assertEqual(res_json["status"], "low")
        self.assertEqual(res_json["source"], "codebuddy_cmd")
        self.assertFalse(res_json["stale"])

        res_plain = cq.fetch_codebuddy_quota(
            quota_cmd="cb-quota",
            cmd_runner=lambda argv, timeout: (0, "6500\n", ""),
            now=t0,
        )
        self.assertEqual(res_plain["credits_left"], 6500)
        self.assertEqual(res_plain["status"], "ok")

    def test_manual_snapshot_fresh_then_expired_becomes_stale_unknown(self):
        t0 = datetime.datetime(2026, 12, 10, 10, 0, tzinfo=datetime.timezone.utc)
        with tempfile.TemporaryDirectory() as d:
            sd = Path(d)
            cq.record_codebuddy_credits(750, ttl_hours=6.0, state_dir=sd, now=t0)

            fresh = cq.fetch_codebuddy_quota(
                state_dir=sd,
                quota_cmd="",
                now=t0 + datetime.timedelta(hours=2),
            )
            self.assertEqual(fresh["credits_left"], 750)
            self.assertEqual(fresh["status"], "low")
            self.assertEqual(fresh["source"], "manual_snapshot")
            self.assertFalse(fresh["stale"])

            expired = cq.fetch_codebuddy_quota(
                state_dir=sd,
                quota_cmd="",
                now=t0 + datetime.timedelta(hours=7),
            )
            self.assertIsNone(expired["credits_left"])
            self.assertEqual(expired["status"], "unknown")
            self.assertTrue(expired["stale"])

    def test_cli_set_codebuddy_credits_invalidates_cache(self):
        with tempfile.TemporaryDirectory() as d:
            r = subprocess.run(
                [
                    sys.executable,
                    str(CHECK_QUOTA),
                    "--state-dir",
                    d,
                    "--set-codebuddy-credits",
                    "4200",
                    "--ttl-hours",
                    "12",
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=True,
            )
            data = json.loads(r.stdout)
            self.assertEqual(data["status"], "recorded")
            self.assertEqual(data["codebuddy_snapshot"]["credits_left"], 4200)

            r2 = subprocess.run(
                [sys.executable, str(CHECK_QUOTA), "--state-dir", d, "--provider", "codebuddy"],
                capture_output=True,
                text=True,
                timeout=15,
                check=True,
            )
            snap = json.loads(r2.stdout)
            self.assertEqual(snap["pools"]["codebuddy"]["credits_left"], 4200)
            self.assertEqual(snap["pools"]["codebuddy"]["status"], "ok")


if __name__ == "__main__":
    unittest.main()
