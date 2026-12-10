#!/usr/bin/env python3
"""test_controller_bundle.py — gen_controller_bundle.py 的 prompt 尺寸硬门单测。

覆盖：硬上限常量口径（12*1024 UTF-8 字节）、95% 预警、默认 detect fixture 可构建且不误伤、
边界 12288B 放行 / 12289B 拒绝（报错含实际字节数且 build 不返回 → main 不落盘）、
尺寸口径只量 prompt 块（os_env/guardrails/tools 不计入）。
不读真实凭证：det 为内存 dict，不经 detect() / 网络 / CLI。
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def _load():
    """按路径加载仓库根目录的脚本模块（scripts 非包，走 importlib）。"""
    spec = importlib.util.spec_from_file_location(
        "gen_controller_bundle", ROOT / "gen_controller_bundle.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gcb = _load()

# 轻量 det：只有 kimi 可用（brain 显式 "kimi"），不触发任何 CLI/凭证嗅探
DET = {
    "has_claude": False,
    "claude_vendor": None,
    "has_codex": False,
    "has_pi": False,
    "has_kimi": True,
    "has_grok": False,
    "has_codebuddy": False,
    "has_agy": False,
    "agy_path": None,
    "has_hermes": False,
    "hermes_model": None,
    "hermes_provider": None,
    "hermes_plan_model": None,
    "cooldowns": {},
    "pi_providers": [],
}


class PromptSizeGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_tmpl = gcb.CONTROLLER_PROMPT_TMPL

    def tearDown(self) -> None:
        gcb.CONTROLLER_PROMPT_TMPL = self._orig_tmpl

    def _pad(self, target: int) -> None:
        """把 prompt 补到指定字节数：基准构建一次，按差值在模板尾部补 x。"""
        files, *_ = gcb.build(dict(DET), "kimi")
        base = gcb.prompt_block_bytes(files["config.yaml"])
        gcb.CONTROLLER_PROMPT_TMPL = self._orig_tmpl + "x" * (target - base)

    def test_limit_constant(self):
        self.assertEqual(gcb.PROMPT_SIZE_LIMIT_BYTES, 12 * 1024)
        self.assertEqual(gcb.PROMPT_WARNING_THRESHOLD_BYTES, int(12 * 1024 * 0.95))

    def test_no_warning_at_threshold(self):
        self._pad(gcb.PROMPT_WARNING_THRESHOLD_BYTES)
        files, *_ = gcb.build(dict(DET), "kimi")
        self.assertIsNone(gcb.prompt_size_warning(files["config.yaml"]))

    def test_warning_above_threshold(self):
        self._pad(gcb.PROMPT_WARNING_THRESHOLD_BYTES + 1)
        files, *_ = gcb.build(dict(DET), "kimi")
        warning = gcb.prompt_size_warning(files["config.yaml"])
        self.assertIsNotNone(warning)
        self.assertIn(str(gcb.PROMPT_WARNING_THRESHOLD_BYTES + 1), warning)
        self.assertIn("95%", warning)

    def test_default_build_under_limit(self):
        files, workers, brain, _notes = gcb.build(dict(DET), "kimi")
        self.assertEqual(brain, "kimi")
        self.assertIn("config.yaml", files)
        self.assertIn("agents/exec_moonshot/config.yaml", files)
        size = gcb.prompt_block_bytes(files["config.yaml"])
        self.assertLessEqual(size, gcb.PROMPT_SIZE_LIMIT_BYTES)

    def test_boundary_12288_passes(self):
        self._pad(12 * 1024)
        files, *_ = gcb.build(dict(DET), "kimi")
        self.assertEqual(
            gcb.prompt_block_bytes(files["config.yaml"]), gcb.PROMPT_SIZE_LIMIT_BYTES
        )

    def test_boundary_12289_rejected(self):
        self._pad(12 * 1024 + 1)
        with self.assertRaises(SystemExit) as cm:
            gcb.build(dict(DET), "kimi")
        msg = str(cm.exception)
        self.assertIn(str(12 * 1024 + 1), msg)  # 报错带实际字节数
        self.assertIn(str(12 * 1024), msg)  # 报错带上限

    def test_oversize_blocks_return(self):
        # build() 不返回 → main() 拿不到 files → 写盘循环不会执行（阻止写文件）
        self._pad(12 * 1024 + 64)
        with self.assertRaises(SystemExit):
            gcb.build(dict(DET), "kimi")

    def test_size_covers_prompt_block_only(self):
        files, *_ = gcb.build(dict(DET), "kimi")
        yaml_text = files["config.yaml"]
        self.assertIn("prompt: |", yaml_text)
        self.assertLess(
            gcb.prompt_block_bytes(yaml_text),
            len(yaml_text.encode("utf-8")),
        )


def _det(**overrides):
    d = dict(DET)
    d.update(overrides)
    return d


CODEX_DET = _det(has_kimi=False, has_codex=True)
CLAUDE_DET = _det(has_kimi=False, has_claude=True, claude_vendor="anthropic")
PI_DET = _det(has_kimi=False, has_pi=True, pi_providers=[("deepseek", "deepseek-flash", "deepseek")])
AGY_DET = _det(has_kimi=False, has_agy=True, agy_path="/tmp/agy")
CB_DET = _det(has_codebuddy=True, codebuddy_model="deepseek-v4.1-flash")


class BrainSelectionTest(unittest.TestCase):
    def test_default_prefers_kimi_over_codex(self):
        files, _workers, brain, _notes = gcb.build(_det(has_codex=True), None)
        self.assertEqual(brain, "kimi")
        self.assertIn("harness: kimi-native", files["config.yaml"])

    def test_default_falls_back_to_codex(self):
        files, _workers, brain, _notes = gcb.build(dict(CODEX_DET), None)
        self.assertEqual(brain, "codex")
        self.assertIn("harness: codex", files["config.yaml"])

    def test_default_falls_back_to_true_anthropic_claude(self):
        files, _workers, brain, _notes = gcb.build(dict(CLAUDE_DET), None)
        self.assertEqual(brain, "claude-sdk")
        self.assertIn("harness: claude-sdk", files["config.yaml"])

    def test_default_falls_back_to_pi(self):
        files, _workers, brain, _notes = gcb.build(dict(PI_DET), None)
        self.assertEqual(brain, "pi")
        self.assertIn("harness: pi", files["config.yaml"])

    def test_explicit_claude_sdk_with_true_anthropic(self):
        files, _workers, brain, _notes = gcb.build(dict(CLAUDE_DET), "claude-sdk")
        self.assertEqual(brain, "claude-sdk")
        self.assertIn("harness: claude-sdk", files["config.yaml"])

    def test_explicit_codex_ignores_no_codex(self):
        files, workers, brain, _notes = gcb.build(dict(CODEX_DET), "codex", no_codex=True)
        self.assertEqual(brain, "codex")
        self.assertIn("harness: codex", files["config.yaml"])
        self.assertNotIn("exec_openai", workers)
        self.assertNotIn("agents/exec_openai/config.yaml", files)

    def test_explicit_codex_requires_cli(self):
        with self.assertRaises(SystemExit) as cm:
            gcb.build(dict(DET), "codex")
        self.assertIn("codex", str(cm.exception))

    def test_explicit_agy_maps_to_antigravity_acp(self):
        files, workers, brain, _notes = gcb.build(dict(AGY_DET), "agy")
        self.assertEqual(brain, "agy")
        self.assertIn("harness: acp:antigravity-acp", files["config.yaml"])
        self.assertIn(f"  model: {gcb.GOOGLE_WORKER_MODEL}\n", files["config.yaml"])
        self.assertIn("exec_google", workers)

    def test_explicit_agy_requires_cli(self):
        with self.assertRaises(SystemExit) as cm:
            gcb.build(dict(DET), "agy")
        self.assertIn("agy", str(cm.exception))


class AgyDetectionTest(unittest.TestCase):
    def test_find_agy_prefers_path(self):
        with mock.patch.object(gcb.shutil, "which", return_value="/fake/agy"):
            self.assertEqual(gcb.find_agy(), "/fake/agy")

    def test_find_agy_falls_back_to_local_bin(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            bin_dir = home / ".local/bin"
            bin_dir.mkdir(parents=True)
            agy = bin_dir / "agy"
            agy.write_text("#!/bin/sh\n")
            agy.chmod(0o755)
            with mock.patch.object(gcb.shutil, "which", return_value=None), mock.patch.object(
                gcb.Path, "home", classmethod(lambda cls: home)
            ):
                self.assertEqual(gcb.find_agy(), str(agy))


class AgyWorkerTest(unittest.TestCase):
    def test_exec_google_worker_yaml_and_pool_row(self):
        files, workers, _brain, _notes = gcb.build(dict(AGY_DET), "agy")
        self.assertIn("exec_google", workers)
        worker = files["agents/exec_google/config.yaml"]
        self.assertIn(f"  model: {gcb.GOOGLE_WORKER_MODEL}\n", worker)
        self.assertIn("harness: acp:antigravity-acp", worker)
        self.assertIn("| exec_google | acp:antigravity-acp | google |", files["config.yaml"])
        self.assertIn(f"model={gcb.GOOGLE_WORKER_MODEL}", files["config.yaml"])
        # 工人底稿精简（消除 Executor+Reviewer 重复双份注入的 token 浪费）
        self.assertLess(len(gcb.WORKER_PROMPT.encode("utf-8")), 1500)


class CodeBuddyPinTest(unittest.TestCase):
    def test_mm_glm_and_hy4_pins_updated_everywhere(self):
        files, workers, brain, _notes = gcb.build(dict(CB_DET), None)
        self.assertEqual(brain, "kimi")
        self.assertIn("exec_codebuddy_glm", workers)
        self.assertNotIn("exec_codebuddy_mimo", workers)
        mm = files["agents/exec_codebuddy_mm/config.yaml"]
        glm = files["agents/exec_codebuddy_glm/config.yaml"]
        hy4 = files["agents/exec_codebuddy_hy4/config.yaml"]
        self.assertIn("minimax-m4", mm)
        self.assertNotIn("minimax-m3.1-flash", mm)
        self.assertIn("glm-5.4", glm)
        self.assertIn("harness: acp:codebuddy-glm", glm)
        self.assertIn("hy4flash-free", hy4)
        self.assertNotIn("hy4-preview", hy4)
        acp = dict(gcb.ACP_AGENT_ENTRIES)
        self.assertIn("--model minimax-m4 ", acp["CodeBuddy MM"])
        self.assertIn("--model glm-5.4 ", acp["CodeBuddy GLM"])
        self.assertNotIn("CodeBuddy MiMo", acp)
        self.assertIn("--model hy4flash-free ", acp["CodeBuddy HY4"])
        controller = files["config.yaml"]
        self.assertIn("minimax-m4", controller)
        self.assertIn("glm-5.4", controller)
        self.assertIn("hy4flash-free", controller)
        self.assertNotIn("mimo-v2.6-pro", controller)
        self.assertNotIn("minimax-m3.1-flash", controller)
        self.assertNotIn("hy4-preview", controller)


BLOCK_ACP = """# top
acp:
  agents:
  - command: grok agent stdio
    name: Grok Build
  - command: agy acp --stdio --dangerously-skip-permissions
    name: Antigravity ACP
  - command: codebuddy --acp --permission-mode bypassPermissions
    name: CodeBuddy
  - command: codebuddy --acp --permission-mode bypassPermissions --model deepseek-v4.1-flash --effort max --autocompact auto
    name: CodeBuddy DS
  - command: codebuddy --acp --permission-mode bypassPermissions --model minimax-m3.1-flash --effort max --autocompact auto
    name: CodeBuddy MM
  - command: codebuddy --acp --permission-mode bypassPermissions --model mimo-v2.6-pro --effort max --autocompact auto
    name: CodeBuddy MiMo
  - command: codebuddy --acp --permission-mode bypassPermissions --model hy4-preview --effort max --autocompact auto
    name: CodeBuddy HY4
host:
  port: 6767
"""

FLOW_ACP = """acp:
  agents:
  - {name: Grok Build, command: grok agent stdio}
  - {name: CodeBuddy MM, command: codebuddy --acp --model minimax-m3.1-flash}
other: keep-me
"""

INLINE_ACP = """acp:
  agents: [{name: CodeBuddy MM, command: old-command}]
other: keep-me
"""


def _run_acp(content: str, tmpdir: str, dry_run: bool = False):
    path = Path(tmpdir) / "config.yaml"
    path.write_text(content, encoding="utf-8")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        gcb.ensure_acp_config(dry_run=dry_run, cfg=path)
    return path, out.getvalue()


class AcpReconcileTest(unittest.TestCase):
    def test_block_updates_same_name_prunes_mimo_and_preserves_rest(self):
        with tempfile.TemporaryDirectory() as d:
            path, out = _run_acp(BLOCK_ACP, d)
            text = path.read_text(encoding="utf-8")
            self.assertIn("更新: ['CodeBuddy DS', 'CodeBuddy MM', 'CodeBuddy HY4']", out)
            self.assertIn("追加: ['CodeBuddy GLM']", out)
            self.assertIn("移除: ['CodeBuddy MiMo']", out)
            self.assertNotIn("CodeBuddy MiMo", text)
            self.assertNotIn("mimo-v2.6-pro", text)
            self.assertNotIn("minimax-m3.1-flash", text)
            self.assertNotIn("hy4-preview", text)
            self.assertIn("--model deepseek-v4.1-flash --context-window 1m --effort max --autocompact auto", text)
            self.assertIn("--model minimax-m4 --context-window 1m --effort max --autocompact auto", text)
            self.assertIn("--model glm-5.4 --context-window 1m --effort max --autocompact auto", text)
            self.assertIn(
                "--model hy4flash-free --context-window 960k --effort high --autocompact auto",
                text,
            )
            self.assertIn("# top\n", text)
            self.assertIn("  - command: grok agent stdio\n    name: Grok Build\n", text)
            self.assertIn("host:\n  port: 6767\n", text)

    def test_flow_items_updated_and_missing_appended(self):
        with tempfile.TemporaryDirectory() as d:
            path, out = _run_acp(FLOW_ACP, d)
            text = path.read_text(encoding="utf-8")
            self.assertIn("更新: ['CodeBuddy MM']", out)
            self.assertIn("--model minimax-m4 ", text)
            self.assertIn("  - {name: Grok Build, command: grok agent stdio}\n", text)
            self.assertIn('{name: CodeBuddy DS, command:', text)
            self.assertIn('{name: CodeBuddy HY4, command:', text)
            self.assertIn("other: keep-me\n", text)

    def test_inline_sequence_updated(self):
        with tempfile.TemporaryDirectory() as d:
            path, out = _run_acp(INLINE_ACP, d)
            text = path.read_text(encoding="utf-8")
            self.assertIn("更新: ['CodeBuddy MM']", out)
            self.assertIn("--model minimax-m4 ", text)
            self.assertIn('{name: CodeBuddy DS, command:', text)
            self.assertIn("other: keep-me\n", text)

    def test_dry_run_never_writes(self):
        with tempfile.TemporaryDirectory() as d:
            path, out = _run_acp(BLOCK_ACP, d, dry_run=True)
            self.assertIn("[dry]", out)
            self.assertEqual(path.read_text(encoding="utf-8"), BLOCK_ACP)

    def test_missing_acp_block_appended(self):
        with tempfile.TemporaryDirectory() as d:
            path, _out = _run_acp("host:\n  port: 6767\n", d)
            text = path.read_text(encoding="utf-8")
            self.assertIn("acp:\n  agents:\n", text)
            for name, command in gcb.ACP_AGENT_ENTRIES:
                self.assertIn(f"name: {name}", text)
                self.assertIn(command, text)

    def test_idempotent_second_run(self):
        with tempfile.TemporaryDirectory() as d:
            path, _out = _run_acp(BLOCK_ACP, d)
            first = path.read_text(encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                gcb.ensure_acp_config(cfg=path)
            self.assertEqual(path.read_text(encoding="utf-8"), first)
            self.assertIn("已是最新", out.getvalue())


class UnknownClaudeVendorTest(unittest.TestCase):
    """Claude 壳 vendor 无法确认时不得生成 unknown 工人或带网址的路径。"""

    def _assert_skipped(self, vendor: str) -> None:
        files, workers, brain, notes = gcb.build(
            _det(has_claude=True, claude_vendor=vendor), "kimi"
        )
        self.assertEqual(brain, "kimi")
        names = list(workers)
        self.assertFalse([n for n in names if n.startswith("exec_unknown")], names)
        for rel in files:
            lowered = rel.lower()
            self.assertNotIn("unknown", lowered)
            self.assertNotIn("http", lowered)
        self.assertTrue(any("无法确认 vendor" in n for n in notes), notes)

    def test_exact_unknown_skips_worker(self):
        self._assert_skipped("unknown")

    def test_unknown_url_skips_worker(self):
        self._assert_skipped("unknown(https://token.funsreel.com)")

    def test_confirmed_vendor_still_generates_worker(self):
        files, workers, *_ = gcb.build(
            _det(has_claude=True, claude_vendor="anthropic"), "kimi"
        )
        self.assertIn("exec_anthropic", workers)
        self.assertIn("agents/exec_anthropic/config.yaml", files)


class ClaudeNativeBrainTest(unittest.TestCase):
    """显式 --brain claude-native：不要求真 anthropic，未知 vendor 也不产 unknown 工人。"""

    UNKNOWN_DET = _det(
        has_kimi=True, has_claude=True, claude_vendor="unknown(https://token.funsreel.com)"
    )

    def test_native_harness_and_no_unknown_worker(self):
        files, workers, brain, notes = gcb.build(dict(self.UNKNOWN_DET), "claude-native")
        self.assertEqual(brain, "claude-native")
        self.assertIn("    harness: claude-native\n", files["config.yaml"])
        # 未知 vendor 只标未确认，不当官方 Anthropic
        self.assertIn("未确认", files["config.yaml"])
        self.assertNotIn("token.funsreel.com", files["config.yaml"])
        self.assertFalse([n for n in workers if n.startswith("exec_unknown")], workers)
        self.assertFalse([r for r in files if "unknown" in r.lower() or "http" in r.lower()])
        self.assertIn("跳过（无法确认 vendor", " ".join(notes))

    def test_native_harness_with_confirmed_vendor(self):
        det = _det(has_kimi=True, has_claude=True, claude_vendor="anthropic")
        files, _workers, brain, _notes = gcb.build(det, "claude-native")
        self.assertEqual(brain, "claude-native")
        self.assertIn("    harness: claude-native\n", files["config.yaml"])
        self.assertIn("anthropic", files["config.yaml"])

    def test_moonshot_vendor_rejected(self):
        det = _det(has_kimi=True, has_claude=True, claude_vendor="moonshot")
        with self.assertRaises(SystemExit) as cm:
            gcb.build(det, "claude-native")
        self.assertIn("moonshot", str(cm.exception))

    def test_missing_cli_rejected(self):
        det = _det(has_kimi=True, has_claude=False, claude_vendor=None)
        with self.assertRaises(SystemExit) as cm:
            gcb.build(det, "claude-native")
        self.assertIn("claude CLI", str(cm.exception))

    def test_default_brain_stays_kimi(self):
        files, _workers, brain, _notes = gcb.build(dict(self.UNKNOWN_DET), None)
        self.assertEqual(brain, "kimi")
        self.assertIn("    harness: kimi-native\n", files["config.yaml"])


if __name__ == "__main__":
    unittest.main()
