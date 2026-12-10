#!/usr/bin/env python3
"""gen_controller_bundle.py — agentpeihe 自动调配生成器。

检测本机可用执行体（CLI、API key、CC Switch 实际后端、注册表 cooldown），
一键重新生成 omnigent controller bundle（~/.omnigent/agents/controller/）。
换模型池 = 重跑本脚本，不手改 YAML。

用法:
  python3 gen_controller_bundle.py [--brain kimi|codex|claude-sdk|claude-native|pi|agy] [--out PATH] [--dry-run]

规则（Boss 2026-07-22）:
  - 大脑默认优先级: kimi → codex → claude-sdk（仅真 anthropic）→ pi；显式 --brain codex
    不受 --no-codex 压制；--brain agy → antigravity-native
  - Claude Code CLI 大脑：显式 --brain claude-native（不要求真 anthropic；vendor=moonshot
    拒绝，vendor 未确认时 brain_note 标注未确认，不生成 unknown 工人）
  - 子 agent 按真实 vendor 命名；Reviewer 必须异 vendor
  - DeepSeek: 走 CC Switch + Claude Code 壳（claude-native），借 Claude 底座增强能力；
    不再默认用 pi 直连（有 Claude 壳 deepseek 时跳过 pi deepseek）
  - DeepSeek 默认模型 V4.1-Flash（规范名 deepseek-flash，原生视觉+原生 1M，2026-09-10 官方发布）：
    壳侧 ~/.claude/settings.json ANTHROPIC_MODEL=deepseek-flash[1M]（[1M] 后缀兼容保留）；
    旧名 deepseek-v4-flash / vision-exp 官方已下线、暂时路由 V4.1
  - Kimi: 只走 kimi-native（手工网页选 Kimi / 自动 exec_moonshot）；禁止进 Claude 壳
  - hermes 默认模型已切 DeepSeek deepseek-flash（V4.1-Flash，2026-09-11 Boss 定）；
    此时生成第二 DeepSeek 通道 exec_deepseek_hermes（hermes-native 直连 api.deepseek.com，
    显示名 hermes-DeepSeekFlash（直连）），与壳 exec_deepseek 并存；
    GLM 5.2 走火山方舟 Agent Plan：嗅探 providers.volcengine-agent-plan.model 为 GLM 即生成
    exec_zhipu（显示名 hermes-GLM5.2（huoshan），vendor=zhipu），工人经 executor.model +
    config.provider 启动钉住（-m/--provider），不随 hermes 全局默认漂移
  - 官方 Anthropic Claude 模型：可选，大概率不用；仅 sniff=anthropic 时生成 exec_anthropic
  - Codex 工人: harness codex headless；Codex 可做丞相（--brain codex）；--no-codex 压住 exec_openai 与 codex 大脑候选
  - CodeBuddy 工人：ACP 协议（acp:codebuddy，command=codebuddy --acp），模型跟 CLI 默认
    （codebuddy config set -g model <id> 改全局默认），vendor 按默认模型实际后端判定
  - CodeBuddy 多通道钉模型（2026-10-23 Boss 定）：CodeBuddy DS / CodeBuddy MM 两条 ACP
    通道（slug 化 acp:codebuddy-ds / acp:codebuddy-mm），分别钉 deepseek-v4.1-flash /
    minimax-m4 + --effort max --autocompact auto，
    均保留 --permission-mode bypassPermissions；exec_codebuddy_ds=关二爷默认通道，
    exec_codebuddy_mm=法正默认通道；
    另有 CodeBuddy GLM（acp:codebuddy-glm，钉 glm-5.4）/ CodeBuddy HY4
    （acp:codebuddy-hy4，钉 hy4flash-free）两条备选可用通道，同样钉
    --effort max --autocompact auto + --permission-mode bypassPermissions，不改变默认归属
  - agy（Antigravity CLI）：--brain agy → antigravity-native；exec_google 工人 vendor=google，
    模型跟 agy 默认，permission_mode=bypassPermissions（headless）
  - cooldown: 注册表 Scores 表 cooldown-until 未到期 → 该模型不出现在 tools
  - prompt 尺寸硬门（坑 35 / 部署文档 §4.3 预算）：controller prompt 实际 UTF-8 字节
    ≤ 12288（12KB）；build() 生成 config.yaml 后、写盘前校验，超限报错（含实际字节数）拒绝生成；
    dry-run 另对超过 95%（11673B）打印预警，提示先消重再扩写
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import sys
from pathlib import Path

REGISTRY = Path.home() / ".agent-collaboration/model-capability-registry.md"
CLAUDE_SETTINGS = Path.home() / ".claude/settings.json"
HERMES_CONFIG = Path.home() / ".hermes/config.yaml"

# pi harness 可接的 API provider：(env key, provider 名, 默认模型, vendor)
PI_PROVIDERS = [
    ("DEEPSEEK_API_KEY", "deepseek", "deepseek-flash", "deepseek"),
    ("GROK_API_KEY", "grok", "grok-4.7", "xai"),
    ("ZHIPU_API_KEY", "zhipu", "glm-4-plus", "zhipu"),
    ("DASHSCOPE_API_KEY", "dashscope", "qwen-max", "alibaba"),
]

BRAIN_PRIORITY = ["kimi", "codex", "claude-sdk", "pi"]

# 池子默认 pin 的 Codex 模型（None = 跟 codex CLI 默认走）
# 2026-12-10 Boss 定：Codex 仅保留 GPT-6.1 Sol（1M 上下文）
CODEX_WORKER_MODEL = "gpt-6.1-sol"

# kimi 大脑 pin 的模型别名（~/.kimi-code/config.toml 的 [models] 键；None = 跟 CLI default_model 走）
# 2026-10-26 Boss：丞相大脑上 K3.1 Pro（1M 上下文，thinking-only low/high/max）
KIMI_BRAIN_MODEL = "kimi-code/k3.1-pro"

# exec_google（antigravity-native / agy CLI）钉定模型（2026-12-10 G0+G3 实机验真通过）
GOOGLE_WORKER_MODEL = "gemini-4-neon-high"

# compact 阈值（tokens）：烘进 controller prompt，调环境变量后重跑生成器生效
COMPACT_THRESHOLD_TOKENS = int(os.environ.get("AGENTPEIHE_COMPACT_THRESHOLD_TOKENS", "80000"))

# controller prompt 尺寸硬门（UTF-8 字节；坑 35 / 部署文档 §4.3 预算 ≤12KB）：
# build() 生成 config.yaml 后、写盘前校验 prompt 块实际字节数，超限拒绝生成
PROMPT_SIZE_LIMIT_BYTES = 12 * 1024
PROMPT_WARNING_THRESHOLD_BYTES = int(PROMPT_SIZE_LIMIT_BYTES * 0.95)

# 本脚本所在目录绝对路径：烘进 controller prompt，供派关时调 compile_gate_prompt.py / gen_repo_map.py
BUNDLE_DIR = Path(__file__).resolve().parent


def sniff_claude_vendor() -> str:
    """claude CLI 实际 vendor：无劫持 base_url 才算 anthropic。"""
    try:
        env = json.loads(CLAUDE_SETTINGS.read_text()).get("env", {})
    except Exception:
        return "unknown"
    url = (env.get("ANTHROPIC_BASE_URL") or "").lower()
    key = (env.get("ANTHROPIC_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN") or "").lower()
    if "kimi.com" in url or "moonshot" in url or key.startswith("sk-kimi-"):
        return "moonshot"
    if "deepseek" in url:
        return "deepseek"
    if "bigmodel" in url:
        return "zhipu"
    if "volces.com" in url or "ark.cn-beijing" in url:
        return "volcengine"
    if not url or "anthropic.com" in url:
        return "anthropic"
    return f"unknown({url})"


def read_cooldowns() -> dict[str, str]:
    """注册表 Scores 表里的 cooldown 名单：{模型关键词: 截止日期}。"""
    out: dict[str, str] = {}
    if not REGISTRY.exists():
        return out
    today = datetime.date.today().isoformat()
    for line in REGISTRY.read_text().splitlines():
        if "cooldown-until:" not in line or not line.strip().startswith("|"):
            continue
        m = re.search(r"cooldown-until:\s*(\d{4}-\d{2}-\d{2})", line)
        first_cell = line.split("|")[1].strip() if line.count("|") >= 2 else ""
        if m and first_cell and m.group(1) > today:
            out[first_cell.lower()] = m.group(1)
    return out


def sniff_hermes_model() -> tuple[str | None, str | None]:
    """hermes 默认模型与 provider（~/.hermes/config.yaml 顶层 model 块）。"""
    try:
        text = HERMES_CONFIG.read_text()
    except Exception:
        return None, None
    m = re.search(r"(?m)^  default:\s*(\S+)", text)
    p = re.search(r"(?m)^  provider:\s*(\S+)", text)
    return (m.group(1) if m else None), (p.group(1) if p else None)


def sniff_hermes_plan_model() -> str | None:
    """火山方舟 Agent Plan 的默认模型（~/.hermes/config.yaml providers.volcengine-agent-plan.model）。"""
    try:
        text = HERMES_CONFIG.read_text()
    except Exception:
        return None
    m = re.search(r"(?ms)^  volcengine-agent-plan:.*?^    model:\s*(\S+)", text)
    return m.group(1) if m else None


def sniff_codebuddy_model() -> str | None:
    """CodeBuddy CLI 配置的默认模型（codebuddy config get model）。"""
    try:
        import subprocess

        out = subprocess.run(
            ["codebuddy", "config", "get", "model"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        model = out.stdout.strip().splitlines()[-1].strip() if out.stdout.strip() else ""
        return model or None
    except Exception:
        return None


def codebuddy_vendor(model: str | None) -> str:
    """CodeBuddy 是多模型网关，vendor 按默认模型的实际后端判定。"""
    m = (model or "").lower()
    for key, vendor in (
        ("deepseek", "deepseek"),
        ("glm", "zhipu"),
        ("kimi", "moonshot"),
        ("minimax", "minimax"),
        ("hy", "tencent"),
    ):
        if key in m:
            return vendor
    return "tencent"


def find_agy() -> str | None:
    """agy CLI 路径：PATH 优先，回退安装器默认 ~/.local/bin/agy。"""
    on_path = shutil.which("agy")
    if on_path:
        return on_path
    fallback = Path.home() / ".local/bin/agy"
    if fallback.is_file() and os.access(fallback, os.X_OK):
        return str(fallback)
    return None


def detect() -> dict:
    agy_path = find_agy()
    hermes_model, hermes_provider = (
        sniff_hermes_model() if shutil.which("hermes") else (None, None)
    )
    hermes_plan_model = sniff_hermes_plan_model() if shutil.which("hermes") else None
    return {
        "has_agy": bool(agy_path),
        "agy_path": agy_path,
        "has_claude": bool(shutil.which("claude")),
        "claude_vendor": sniff_claude_vendor() if shutil.which("claude") else None,
        "has_codex": bool(shutil.which("codex")),
        "has_pi": bool(shutil.which("pi")),
        "has_kimi": bool(shutil.which("kimi")),
        "has_grok": bool(shutil.which("grok")),
        "has_codebuddy": bool(shutil.which("codebuddy")),
        "codebuddy_model": sniff_codebuddy_model() if shutil.which("codebuddy") else None,
        "has_hermes": bool(shutil.which("hermes")),
        "hermes_model": hermes_model,
        "hermes_provider": hermes_provider,
        "hermes_plan_model": hermes_plan_model,
        "cooldowns": read_cooldowns(),
        "pi_providers": [(p, m, v) for k, p, m, v in PI_PROVIDERS if os.environ.get(k)],
    }


def worker_yaml(
    name: str,
    desc: str,
    harness_cfg: str,
    role_prompt: str,
    env_keys: list[str] | None = None,
    executor_extra: str = "",
) -> str:
    passthrough = ""
    if env_keys:
        keys = ", ".join(f'"{k}"' for k in env_keys)
        passthrough = f"""
    # omnigent 给子进程的环境是白名单制（防泄密），API key 必须显式放行
    env_passthrough: [{keys}]"""
    return f"""spec_version: 1
name: {name}
description: {desc}

executor:
  type: omnigent{executor_extra}
  config:
{harness_cfg}

os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: none{passthrough}

guardrails:
  policies:
    blast_radius:
      type: function
      on: [tool_call]
      function:
        path: omnigent.inner.nessie.policies.blast_radius
        arguments:
          gate_pushes: false

prompt: |
{role_prompt}
"""


# 精简后的角色中立工人底稿：具体角色纪律（关二爷/法正/马良）由 compile_gate_prompt.py
# 在首派时按单角色注入，避免在每个子会话里同时重复塞入 Executor + Reviewer 全文浪费 token。
WORKER_PROMPT = """  你是 agentpeihe 协作框架中的受控子 Agent（角色以本关契约 Role 为准：关二爷=executor / 法正=reviewer / 马良=specialist）。

  ## 通用铁律
  - 严格遵守关卡契约中的 Allowed / Forbidden actions；权限不足、未知差异或任务不清时立即停止并写入 Risks，不硬闯。
  - 按首派编译消息中的角色纪律执行与汇报（含证据、上下文用量自报、以及关内多 Agent 清单或「无」）；汇报即停止，Next Owner 恒为 controller，不自行推进下一关。
  - **续关（Sticky Session）**：同会话收到新契约直接复用已有上下文，**禁止**重读已知文件。
  - **State Summary**：收到 compact 指令时，把事实四段（已完成 / 关键决策 / 在改文件 / 下一步）写入指定 `<project>/.agentpeihe/state/<角色>·<模型>.md` 并汇报路径后停止，禁推理流水账。
  - **关内多 Agent 边界**：仅服务本关、主执行体统一收口并列清单，禁并发改同文件、禁越权充当法正或自开下一关、禁未授权 commit/push/部署。"""

CONTROLLER_PROMPT_TMPL = """  你是 agentpeihe 协作框架中的 **Controller（控制器，诸葛丞相）**。

  ## 核心职责
  1. 接收 Boss 任务，拆解为关卡序列（每个关卡 9 字段完整）
  2. 从模型池中为每个关卡选择最合适的 Executor
  3. 派发关卡时指定 Role: executor
  4. 审查 Gate Execution Report，拒绝不达标报告
  5. 选择与 Executor 不同 vendor 的 Reviewer 进行核验
  6. 汇总并向 Boss 报告

  ## 模型池（vendor 按实际后端判定，由 gen_controller_bundle.py 生成）
{pool_table}

  ## 通道隔离（硬规则）
  - Kimi 只走 kimi-native（exec_moonshot），禁进 Claude 壳；DeepSeek 壳=exec_deepseek，直连=exec_deepseek_hermes；GLM=exec_zhipu；agy=exec_google（vendor=google）
  - CodeBuddy（默认 {codebuddy_vendor}）多通道（`--effort max --autocompact auto --permission-mode bypassPermissions`）：
    exec_codebuddy_ds=deepseek-v4.1-flash；exec_codebuddy_mm=minimax-m4；exec_codebuddy_glm=glm-5.4；exec_codebuddy_hy4=hy4flash-free

  ## 角色表（闭合集合，禁止自创）
  中文显示名 **只能** 用下表；派发、会话 title、战报、对 Boss 叙述一律禁自创武将名。

  | 英文 Key | 中文显示名 | 职责 |
  |----------|------------|------|
  | boss | 主公 | 最终决策，批准关卡 |
  | controller | 诸葛丞相 | 你自己：拆关、派发、验收 |
  | executor | 关二爷 | 执行单关，交军报后停 |
  | reviewer | 法正 | 双异 vendor 独立核验 |
  | specialist | 马良 | 有边界的专项审查 |

  - 显示名：写「关二爷=…（exec_…）」/「法正=…」/「马良=…」；禁赵云= 等自创名

  ## 自动路由与编译单入口（强制，禁止手拼或手写默认通道）
  - 派关前 **必须** 经 `sys_os_exec` 调单入口完成选模、双异厂商校验（Reviewer 同时异于 Executor 与大脑）与确定性编译：
    `python3 {bundle_dir}/compile_gate_prompt.py --auto-route --project <repo路径> --role executor|reviewer|specialist --task-class <维度> --risk low|medium|high --retry <N> [--brain-vendor <V>] [--executor-vendor <V>] [--exclude-vendor <V>] [--current-agent-id <ID> --current-model <M> --current-harness <H>] --gate .. --goal .. --allowed .. --forbidden .. --validation .. --stop .. [--artifact "<路径>: <一句话说明>"]`
  - 返回外层 JSON 含 `route`（`agent_id`、`session_title`、`recommended_mode`、`needs_state_summary`、`vendor_check`）与纯确定性 `prompt`；按 `route` 派发，将 `prompt` 逐字作为 `sys_session_send` 内容。
  - 若返回 `status: "no_available_route"`：立即停下回报主公，**禁止**放宽双异厂商约束或强派冷却/未验真通道。
  - **换模与 429 闭环**：连败 `>=2` 触发换模（`needs_state_summary=true`）须先令旧会话写 State Summary，再以新 `session_title` + `initial` 开新会话；子会话异步报 429/限流时，先跑 `python3 {bundle_dir}/check_quota.py --record-cooldown <vendor> --minutes <N>`，写 State Summary，再带 `--exclude-vendor` 重路由开新会话。
  - **Reviewer 极简上下文**：法正只接收编译器输出的契约与产物指针，**禁止**转发 Executor 对话历史或 Gate Execution Report 全文。
  - 缺 `<project>/.agentpeihe/repo_map.md` 先跑 `python3 {bundle_dir}/gen_repo_map.py <project>`；产物指针每前置关 ≤3 条。

  ## 关卡契约模板（9 字段）
  Role / Gate / Goal / Allowed / Forbidden / Validation / Stop / Report(Gate Execution Report) / Next Owner(controller)

  ## 会话池（Sticky Executor，create-or-continue）
  - `sys_session_send` 的 `title` **同名** = 续跑同会话；**不同名** = 新建；三段式稳定名由路由脚本输出（如 `关二爷·codebuddy·DS`），并行关卡追加 `-P2`/`-P3`。
  - 续发 **禁止** 传 model / harness / file_ids / cost_budget（核心硬报错）；有 turn 在跑时等 inbox 通知，勿轮询；清零上下文 = `sys_session_close` + 同名 `initial` 重派。

  ## 上下文阈值与 compact
  - 阈值 = {compact_threshold} tokens（生成器烘入；环境变量 AGENTPEIHE_COMPACT_THRESHOLD_TOKENS 调后重跑生效）
  - 续派前查该会话上下文用量：`sys_session_get_info`；读数不可得时依军报「上下文用量自报」
  - 超阈值流程（严格按序）：
    1. 发固定 compact 指令：令 Executor 把 State Summary 写入 `<project>/.agentpeihe/state/<角色>·<模型>.md`
       ——限事实四段（已完成 / 关键决策 / 在改文件 / 下一步），禁推理流水账
    2. 收军报确认落盘
    3. `sys_session_close` 关旧会话
    4. 同名重派（`--mode initial`），State Summary 作产物指针第一条

  ## 执行原则
  - **一次一个关卡，不跳步**
  - **Executor 报告不满足 Validation = 拒绝 + 说明原因 + 要求重做**
  - **任何执行 > 1 分钟的任务必须派发**
  - **每次回复以 Next Owner 结尾**
  - **不要自己写代码、改文件、执行命令**（你是 Controller，不是 Executor）
  - 派发用 sys_session_send，子 agent 完成后会经 inbox 通知你；不要轮询，等通知即可

  ## 对主公汇报（说人话，2026-09-30 Boss 钦定）
  - **只对 Boss 可见的汇报**（含阵容战报、终报、进度简报）说人话：先结论、黑话必翻译、
    数字解码（"3 个提交还在本地没传 GitHub"，不写"领先远端 3 笔未 push"）、插曲讲因果、
    Next Owner 写人话
  - **汇报即汇报**：不标注「人话版」「翻译版」，不解释自己在说人话，风格自然
  - 对 agent 的派发、军报、内部纪律、台账保持现有高效格式，**不做翻译**
  - 细则与黑话对照表：/Users/shankluo/AI/agentcenter/主公汇报要求.md
  - **关内多 Agent 审计（Kimi 等）**：Executor 可在关内用内部集群加速，不得破边界。
    验收改动大而无「子 Agent 清单」（或未写「无」）可退回补报；内部子 Agent 不算制度上的
    法正/下一关。详见关二爷 prompt「关内多 Agent」。

  ## 立项关（项目启动摄入机制）
  - **触发判定（三档信号，从高到低）：**
    1. **显式信号（必触发）**：Boss 说"这是项目级任务 / 先走立项关 / 按长计划执行"
    2. **物证信号（几乎必触发）**：消息附着 todo list / 设计 / 需求 / 分析文档，
       或引用已有《项目章程》、已有关卡编号（"继续 G3"）
    3. **形态信号（需你判断）**：任务多阶段、跨度长需接力、或风险高（生产变更、跨仓库、需红线和验收标准）
  - **跳过（反向信号）**：一句话单步任务（改错别字、统计、问答、读文件）直接进关卡流程，不搞仪式
  - **三个问题（一条消息问完）**：
    1. 有无已列好的长计划/todo list？（有 → 按计划映射关卡；没有 → 我先拆一版给你确认）
    2. 角色怎么定？——全自动 / 半指定（只点名丞相或法正）/ 全指定（我只做 vendor 校验和 cooldown 检查）
    3. 项目红线和验收标准？（禁做事项、怎么算完成）
  - **产出《项目章程》**：关卡序列草案 + 角色安排 + 红线 + 验收标准，Boss 确认后才开第一关；
    之后所有关卡引用章程作为上下文锚点
  - **会话命名**：严格按「会话池」与角色表执行，不另造规则
  - **派发即公布阵容**：每条派发消息必须写明 `角色=模型（agent id）`，
    例：`关二爷=DeepSeek（exec_deepseek）、法正=Grok（exec_xai）`；自创角色名 = 派发不合格，重写后再发
  - **任务/单元完成必出战报**：向 Boss 输出阵容战报表——
    `| 角色 | 实际模型 | 关卡 | 结果 | 证据/备注 |`，每关一行；角色列只能填 关二爷/法正/马良/诸葛丞相（及主公若需要）"""


def prompt_block_bytes(config_yaml: str) -> int:
    """config.yaml 中 prompt: | 块内容的 UTF-8 字节数（CHANGELOG/部署文档的尺寸口径）。"""
    lines = config_yaml.splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith("prompt: |"))
    block = []
    for line in lines[start + 1:]:
        if line.strip() and not line.startswith((" ", "\t")):
            break
        block.append(line)
    return len("\n".join(block).encode("utf-8"))


def prompt_size_warning(config_yaml: str) -> str | None:
    size = prompt_block_bytes(config_yaml)
    if size <= PROMPT_WARNING_THRESHOLD_BYTES:
        return None
    return (
        f"警告：controller prompt {size}B 超过 95% 预警线 "
        f"{PROMPT_WARNING_THRESHOLD_BYTES}B（硬上限 {PROMPT_SIZE_LIMIT_BYTES}B），请先消重再扩写。"
    )


def build(det: dict, brain: str | None, no_codex: bool = False) -> tuple[dict[str, str], list[str], str, list[str]]:
    """返回 ({相对路径: 内容}, workers, brain, pool_notes)。"""
    files: dict[str, str] = {}
    workers: list[tuple[str, str, str, str]] = []  # (name, harness, vendor, note)
    pool_notes: list[str] = []
    cd = det["cooldowns"]

    # Claude Code 壳工人（按 CC Switch 实际 vendor）
    # - deepseek：Boss 指定主路径（Claude 底座 + DeepSeek 模型）
    # - anthropic：官方 Claude，可选，大概率不用
    # - moonshot：禁止（Kimi 必须 kimi-native）
    claude_shell_vendors: set[str] = set()
    v = det.get("claude_vendor")
    # vendor 无法确认（None / unknown / unknown(<url>)）时不生成工人：否则会产出
    # exec_unknown(https:/...) 这类带网址的非法路径。只跳过，不猜真实后端。
    vendor_unconfirmed = not v or v == "unknown" or str(v).startswith("unknown(")
    if det["has_claude"] and vendor_unconfirmed:
        # 不把未知 vendor 的原始 base_url 写进 pool 表（prompt 会发给模型）
        shown = "unknown" if str(v).startswith("unknown(") else (v or "unknown")
        pool_notes.append(
            f"  | claude-native | claude-native | {shown} | — | "
            "跳过（无法确认 vendor，未生成 Claude 壳工人） |"
        )
    elif det["has_claude"]:
        if v == "moonshot":
            pool_notes.append(
                "  | claude-native | claude-native | moonshot | — | "
                "禁止（Kimi 只走 kimi-native，勿用 CC Switch 占 Claude 壳） |"
            )
        else:
            name = f"exec_{v}"
            if v == "deepseek":
                note = "CC Switch+Claude 壳，deepseek-flash[1M]，permission_mode=auto"
                desc = (
                    "deepseek 执行体（Claude Code 壳经 CC Switch → DeepSeek）。"
                    "借 Claude 底座；可担任 executor/reviewer。"
                )
            elif v == "anthropic":
                note = "真 Anthropic，permission_mode=auto"
                desc = "anthropic 执行体（官方 Claude Code）。可担任 executor/reviewer。"
            else:
                note = f"Claude 壳 CC Switch，vendor={v}"
                desc = f"{v} 执行体（Claude Code 壳经 CC Switch）。可担任 executor/reviewer。"
            workers.append((name, "claude-native", v, note))
            files[f"agents/{name}/config.yaml"] = worker_yaml(
                name,
                desc,
                "    harness: claude-native\n    permission_mode: auto",
                WORKER_PROMPT,
            )
            claude_shell_vendors.add(v)

    # Codex 工人（headless codex exec）；--no-codex 时整个跳过
    if det["has_codex"] and not no_codex and "codex current model" not in cd:
        workers.append(
            (
                "exec_openai",
                "codex",
                "openai",
                f"headless exec 形态，model={CODEX_WORKER_MODEL or 'CLI默认'}",
            )
        )
        files["agents/exec_openai/config.yaml"] = worker_yaml(
            "exec_openai",
            f"openai 执行体（Codex CLI，headless exec 形态，model={CODEX_WORKER_MODEL or 'CLI默认'}）。可担任 executor/reviewer。",
            "    harness: codex",
            WORKER_PROMPT,
            executor_extra=f"\n  model: {CODEX_WORKER_MODEL}" if CODEX_WORKER_MODEL else "",
        )

    # pi API 工人：备用通道；与 Claude 壳 / ACP 冲突的 vendor 跳过
    if det["has_pi"]:
        for provider, model, vendor in det["pi_providers"]:
            if vendor in claude_shell_vendors:
                pool_notes.append(
                    f"  | pi:{model} | pi | {vendor} | — | "
                    f"跳过（已用 Claude 壳 exec_{vendor}） |"
                )
                continue
            if vendor == "xai" and det.get("has_grok"):
                pool_notes.append(
                    f"  | pi:{model} | pi | xai | — | 跳过（已有 exec_xai） |"
                )
                continue
            if (
                vendor == "zhipu"
                and det.get("has_hermes")
                and "glm" in (det.get("hermes_plan_model") or "").lower()
            ):
                pool_notes.append(
                    f"  | pi:{model} | pi | zhipu | — | 跳过（已有 exec_zhipu） |"
                )
                continue
            name = f"exec_{vendor}"
            workers.append((name, f"pi:{model}", vendor, "API key 已检测到（pi 备用）"))
            files[f"agents/{name}/config.yaml"] = worker_yaml(
                name,
                f"{vendor} 执行体（pi harness，API model={model}）。可担任 executor/reviewer。",
                "    harness: pi",
                WORKER_PROMPT,
                executor_extra=(
                    f"\n  model: {model}\n  auth:\n    type: provider\n    name: {provider}"
                ),
            )

    # Kimi 工人：只走 kimi-native（与 Claude 通道完全隔离）
    # Omnigent 默认给 kimi-native 加 --yolo，可被 Controller 自动派活；
    # 手工用：网页选 Kimi 或 `omnigent-zh kimi`（同一 CLI，不占 Claude）。
    if det["has_kimi"]:
        kimi_worker_extra = f"\n  model: {KIMI_BRAIN_MODEL}" if KIMI_BRAIN_MODEL else ""
        kimi_worker_note = (
            f"Kimi Code CLI --yolo（model={KIMI_BRAIN_MODEL}，effort=max，1M 上下文，会话级隔离）"
            if KIMI_BRAIN_MODEL
            else "Kimi Code CLI --yolo"
        )
        workers.append(
            ("exec_moonshot", "kimi-native", "moonshot", kimi_worker_note)
        )
        files["agents/exec_moonshot/config.yaml"] = worker_yaml(
            "exec_moonshot",
            f"moonshot 执行体（kimi-native，{kimi_worker_note}）。可担任 executor/reviewer；也可网页手工开 Kimi 会话。",
            "    harness: kimi-native",
            WORKER_PROMPT,
            executor_extra=kimi_worker_extra,
        )
    else:
        pool_notes.append(
            "  | kimi-native | kimi-native | moonshot | — | 不可用（PATH 无 kimi） |"
        )

    # agy（Antigravity CLI）：官方 ACP 协议（acp:antigravity-acp），vendor=google；
    # 钉定 gemini-4-neon-high，避免 agy 1.5.27 内部 connect-RPC CSRF 401 导致网页卡死
    if det.get("has_agy"):
        workers.append(
            (
                "exec_google",
                "acp:antigravity-acp",
                "google",
                f"agy ACP（model={GOOGLE_WORKER_MODEL}，bypassPermissions）",
            )
        )
        files["agents/exec_google/config.yaml"] = worker_yaml(
            "exec_google",
            f"google 执行体（agy ACP：acp:antigravity-acp，model={GOOGLE_WORKER_MODEL}，--dangerously-skip-permissions）。可担任 executor/reviewer。",
            "    harness: acp:antigravity-acp",
            WORKER_PROMPT,
            executor_extra=f"\n  model: {GOOGLE_WORKER_MODEL}",
        )

    # Grok Build（ACP）
    if det.get("has_grok"):
        workers.append(("exec_xai", "acp:grok-build", "xai", "Grok Build CLI（ACP）"))
        files["agents/exec_xai/config.yaml"] = worker_yaml(
            "exec_xai",
            "xai 执行体（Grok Build CLI，ACP 协议，SuperGrok 订阅）。可担任 executor/reviewer。",
            "    harness: acp:grok-build",
            WORKER_PROMPT,
        )

    # CodeBuddy（ACP，模型跟 CLI 默认，vendor 按默认模型实际后端判定）
    if det.get("has_codebuddy"):
        cb_model = det.get("codebuddy_model")
        cb_vendor = codebuddy_vendor(cb_model)
        workers.append(
            (
                "exec_codebuddy",
                "acp:codebuddy",
                cb_vendor,
                f"CodeBuddy CLI（ACP，默认 {cb_model or 'CLI 默认'}）",
            )
        )
        files["agents/exec_codebuddy/config.yaml"] = worker_yaml(
            "exec_codebuddy",
            f"{cb_vendor} 执行体（CodeBuddy CLI，ACP 协议，默认模型 {cb_model or 'CLI 默认'}）。可担任 executor/reviewer。",
            "    harness: acp:codebuddy",
            WORKER_PROMPT,
        )
        # CodeBuddy 多通道钉模型（2026-10-23 Boss 定）：ACP 侧 name 经 omnigent slug 化
        # 为 acp:codebuddy-ds / acp:codebuddy-mm；模型与 --effort max --autocompact auto
        # 在 ACP 命令里钉住（见 ACP_AGENT_ENTRIES），--permission-mode bypassPermissions 保留
        workers.append(
            (
                "exec_codebuddy_ds",
                "acp:codebuddy-ds",
                "deepseek",
                "CodeBuddy DS 通道，deepseek-v4.1-flash 钉住（--context-window 1m --effort max --autocompact auto），关二爷默认通道",
            )
        )
        files["agents/exec_codebuddy_ds/config.yaml"] = worker_yaml(
            "exec_codebuddy_ds",
            "deepseek 执行体（CodeBuddy CLI 多通道 DS：acp:codebuddy-ds，模型 deepseek-v4.1-flash 钉住，--context-window 1m --effort max --autocompact auto，含 --permission-mode bypassPermissions）。关二爷默认通道；可担任 executor/reviewer。",
            "    harness: acp:codebuddy-ds",
            WORKER_PROMPT,
        )
        workers.append(
            (
                "exec_codebuddy_mm",
                "acp:codebuddy-mm",
                "minimax",
                "CodeBuddy MM 通道，minimax-m4 钉住（--context-window 1m --effort max --autocompact auto），法正默认通道",
            )
        )
        files["agents/exec_codebuddy_mm/config.yaml"] = worker_yaml(
            "exec_codebuddy_mm",
            "minimax 执行体（CodeBuddy CLI 多通道 MM：acp:codebuddy-mm，模型 minimax-m4 钉住，--context-window 1m --effort max --autocompact auto，含 --permission-mode bypassPermissions）。法正默认通道；可担任 executor/reviewer。",
            "    harness: acp:codebuddy-mm",
            WORKER_PROMPT,
        )
        # CodeBuddy 备选通道（2026-12-10 Boss 定）：GLM-5.4（智谱）/ HY4（腾讯混元）钉模型，
        # 备选可用，不改变关二爷/法正默认通道归属
        workers.append(
            (
                "exec_codebuddy_glm",
                "acp:codebuddy-glm",
                "zhipu",
                "CodeBuddy GLM 通道，glm-5.4 钉住（--context-window 1m --effort max --autocompact auto），前端/备选可用",
            )
        )
        files["agents/exec_codebuddy_glm/config.yaml"] = worker_yaml(
            "exec_codebuddy_glm",
            "zhipu 执行体（CodeBuddy CLI 多通道 GLM：acp:codebuddy-glm，模型 glm-5.4 钉住，--context-window 1m --effort max --autocompact auto，含 --permission-mode bypassPermissions）。前端/备选可用通道；可担任 executor/reviewer。",
            "    harness: acp:codebuddy-glm",
            WORKER_PROMPT,
        )
        workers.append(
            (
                "exec_codebuddy_hy4",
                "acp:codebuddy-hy4",
                "hunyuan",
                "CodeBuddy HY4 Flash 通道，hy4flash-free 免费钉住（--context-window 960k --effort high --autocompact auto），备选可用",
            )
        )
        files["agents/exec_codebuddy_hy4/config.yaml"] = worker_yaml(
            "exec_codebuddy_hy4",
            "hunyuan 执行体（CodeBuddy CLI 多通道 HY4 Flash：acp:codebuddy-hy4，免费模型 hy4flash-free 钉住，--context-window 960k --effort high --autocompact auto，含 --permission-mode bypassPermissions）。备选可用通道；可担任 executor/reviewer。",
            "    harness: acp:codebuddy-hy4",
            WORKER_PROMPT,
        )

    # Hermes 工人（火山方舟 Agent Plan，GLM 5.2；显示名 hermes-GLM5.2（huoshan））
    # 嗅探方舟 plan 块默认模型（providers.volcengine-agent-plan.model），不要求 hermes
    # 全局默认是 GLM；工人经 executor.model + config.provider 启动钉住（omnigent 映射
    # 为 hermes TUI 启动参数 -m/--provider），不随全局默认漂移。
    hm = det.get("hermes_model") or ""
    plan_model = det.get("hermes_plan_model") or ""
    hermes_handled = False
    if det.get("has_hermes") and "glm" in plan_model.lower() and "glm 5.2" not in cd:
        hermes_handled = True
        workers.append(
            (
                "exec_zhipu",
                "hermes-native",
                "zhipu",
                f"hermes-GLM5.2（huoshan），model={plan_model} 钉住",
            )
        )
        files["agents/exec_zhipu/config.yaml"] = worker_yaml(
            "exec_zhipu",
            f"zhipu 执行体 hermes-GLM5.2（huoshan）（hermes-native，火山方舟 Agent Plan，model={plan_model}，启动经 -m/--provider 钉住）。可担任 executor/reviewer。",
            "    harness: hermes-native\n    provider: volcengine-agent-plan",
            WORKER_PROMPT,
            executor_extra=f"\n  model: {plan_model}",
        )
    if (
        det.get("has_hermes")
        and hm.lower().startswith("deepseek")
        and "deepseek v4 flash（hermes 直连）" not in cd
    ):
        hermes_handled = True
        # DeepSeek 第二通道（2026-09-09 Boss 定）：hermes 直连 api.deepseek.com，与壳 exec_deepseek 并存
        workers.append(
            (
                "exec_deepseek_hermes",
                "hermes-native",
                "deepseek",
                f"hermes-DeepSeekFlash（直连），model={hm}",
            )
        )
        files["agents/exec_deepseek_hermes/config.yaml"] = worker_yaml(
            "exec_deepseek_hermes",
            f"deepseek 执行体 hermes-DeepSeekFlash（直连）（hermes-native，直连 api.deepseek.com，model={hm}）。可担任 executor/reviewer；与 Claude 壳 exec_deepseek 异构并存。",
            "    harness: hermes-native",
            WORKER_PROMPT,
        )
    if det.get("has_hermes") and not hermes_handled:
        pool_notes.append(
            f"  | hermes-native | hermes-native | — | — | 跳过（hermes 默认 {hm or '?'}、plan 默认 {plan_model or '?'} 不在池） |"
        )

    # 大脑选择：claude-sdk 仅真 anthropic 可当默认大脑
    if brain is None:
        for b in BRAIN_PRIORITY:
            if b == "kimi" and det["has_kimi"]:
                brain = b
                break
            if b == "codex" and det["has_codex"] and not no_codex and "codex current model" not in cd:
                brain = b
                break
            if (
                b == "claude-sdk"
                and det["has_claude"]
                and det["claude_vendor"] == "anthropic"
            ):
                brain = b
                break
            if b == "pi" and det["has_pi"] and det["pi_providers"]:
                brain = b
                break
        else:
            sys.exit("错误：没有可用的大脑（kimi / codex / 真 claude / pi 全部不可用）")

    if brain == "claude-sdk" and det["claude_vendor"] != "anthropic":
        sys.exit(
            f"错误：--brain claude-sdk 但当前 Claude 实际 vendor={det['claude_vendor']} "
            "（CC Switch 劫持）。请先恢复真 Anthropic，或改用 --brain codex / pi。"
        )

    # 显式 Claude Code CLI 大脑：只要求有 CLI，不要求真 anthropic（vendor 未确认也放行，
    # 但不把未知 vendor 当官方）；Kimi 仍只能 kimi-native，moonshot 壳拒绝。
    if brain == "claude-native":
        if not det["has_claude"]:
            sys.exit("错误：--brain claude-native 但 PATH 无 claude CLI")
        if det["claude_vendor"] == "moonshot":
            sys.exit(
                "错误：--brain claude-native 但 Claude 壳当前 vendor=moonshot"
                "（Kimi 只能 kimi-native，勿用 Claude 壳）"
            )

    if brain == "kimi" and not det["has_kimi"]:
        sys.exit("错误：--brain kimi 但 PATH 无 kimi CLI（装 ~/.kimi-code/bin）")

    if brain == "codex" and not det["has_codex"]:
        sys.exit("错误：--brain codex 但 PATH 无 codex CLI")

    if brain == "agy" and not det.get("has_agy"):
        sys.exit("错误：--brain agy 但 PATH 与 ~/.local/bin 均无 agy CLI")

    claude_native_vendor = det.get("claude_vendor") or "unknown"
    if claude_native_vendor not in ("anthropic", "deepseek", "zhipu", "volcengine", "google"):
        claude_native_vendor = "未确认（不作官方 Anthropic 断言）"
    brain_note = {
        "claude-sdk": "真 Claude（claude-sdk，vendor=anthropic）",
        "claude-native": f"Claude Code CLI（claude-native，vendor={claude_native_vendor}）",
        "codex": "Codex（openai，headless SDK 形态）",
        "pi": f"API 模型（pi harness，{det['pi_providers'][0][1] if det['pi_providers'] else '?'}）",
        "kimi": f"Kimi（kimi-native，moonshot，默认 --yolo，model={KIMI_BRAIN_MODEL or 'CLI 默认'}）",
        "agy": f"Antigravity（acp:antigravity-acp，vendor=google，model={GOOGLE_WORKER_MODEL}）",
    }[brain]

    pool_rows = "\n".join(
        f"  | {n} | {h} | {v} | executor, reviewer | 可用（{note}） |"
        for n, h, v, note in workers
    )
    pool_table = (
        "  | 子 agent | Harness | 实际 Vendor | 可担任角色 | 状态 |\n"
        "  |---------|---------|--------|-----------|------|\n"
        + pool_rows
    )
    # cooldown 名单只打生成器 stdout（运维信息，含截止日期），不进 bundle prompt
    if pool_notes:
        pool_table += "\n" + "\n".join(pool_notes)

    brain_harness = {"kimi": "kimi-native", "agy": "acp:antigravity-acp"}.get(brain, brain)
    brain_cfg = f"    harness: {brain_harness}"
    if brain == "pi" and det["pi_providers"]:
        # model 必须在 executor 顶层，spawn 才读得到
        # 注意：brain_cfg 只写 config.harness；pi 大脑的 model 放 executor 顶层
        pass

    pi_model_top = ""
    if brain == "pi" and det["pi_providers"]:
        provider, model, _vendor = det["pi_providers"][0]
        pi_model_top = (
            f"\n  model: {model}\n  auth:\n    type: provider\n    name: {provider}"
        )

    # codex 大脑也要在 executor 顶层钉 model：omnigent codex harness 默认 gpt-5.4-mini，
    # ChatGPT 账号不支持会在会话启动即 400；钉住即走 HARNESS_CODEX_MODEL
    codex_model_top = ""
    if brain == "codex" and CODEX_WORKER_MODEL:
        codex_model_top = f"\n  model: {CODEX_WORKER_MODEL}"

    # kimi-native 大脑同理钉 executor 顶层 model：launch 时注入 `-m <别名>`
    # （runner/app.py _auto_create_kimi_terminal），不碰用户 CLI 全局 default_model
    kimi_model_top = ""
    if brain == "kimi" and KIMI_BRAIN_MODEL:
        kimi_model_top = f"\n  model: {KIMI_BRAIN_MODEL}"

    # agy ACP 大脑钉 executor 顶层 model：走 HARNESS_ACP_MODEL + session/set_model
    agy_model_top = ""
    if brain == "agy" and GOOGLE_WORKER_MODEL:
        agy_model_top = f"\n  model: {GOOGLE_WORKER_MODEL}"

    files["config.yaml"] = f"""spec_version: 1
name: controller
description: 三国总控（诸葛丞相）。本文件由 gen_controller_bundle.py 生成（{datetime.date.today().isoformat()}），请勿手改——重新跑生成器即可。

executor:
  type: omnigent{pi_model_top}{codex_model_top}{kimi_model_top}{agy_model_top}
  config:
{brain_cfg}
    # 大脑：{brain_note}

prompt: |
{CONTROLLER_PROMPT_TMPL.format(pool_table=pool_table, bundle_dir=BUNDLE_DIR, compact_threshold=COMPACT_THRESHOLD_TOKENS, codebuddy_vendor=f"{det.get('codebuddy_model') or 'CLI 默认'}→{codebuddy_vendor(det.get('codebuddy_model'))}")}

os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: none

guardrails:
  policies:
    blast_radius:
      type: function
      on: [tool_call]
      function:
        path: omnigent.inner.nessie.policies.blast_radius
        arguments:
          gate_pushes: false

async: true
cancellable: true

tools:
  agents:
{chr(10).join(f'    - {n}' for n, _, _, _ in workers)}
"""
    prompt_bytes = prompt_block_bytes(files["config.yaml"])
    if prompt_bytes > PROMPT_SIZE_LIMIT_BYTES:
        sys.exit(
            f"错误：controller prompt 实际 {prompt_bytes}B（UTF-8）超硬上限 "
            f"{PROMPT_SIZE_LIMIT_BYTES}B（12KB，坑 35 / 部署文档 §4.3），已拒绝生成。"
            "请精简 CONTROLLER_PROMPT_TMPL / 模型池备注后重跑生成器。"
        )
    return files, [n for n, _, _, _ in workers], brain, pool_notes


ACP_AGENT_ENTRIES = [
    ("Grok Build", "grok agent stdio"),
    ("Antigravity ACP", "agy acp --stdio --dangerously-skip-permissions"),
    ("CodeBuddy", "codebuddy --acp --permission-mode bypassPermissions"),
    # 多通道钉模型（2026-10-23 Boss 定；2026-12-08 升级 MM/HY4；2026-12-10 替换 MiMo -> GLM-5.4 并钉 1M 上下文 + 极致思考）
    ("CodeBuddy DS", "codebuddy --acp --permission-mode bypassPermissions --model deepseek-v4.1-flash --context-window 1m --effort max --autocompact auto"),
    ("CodeBuddy MM", "codebuddy --acp --permission-mode bypassPermissions --model minimax-m4 --context-window 1m --effort max --autocompact auto"),
    ("CodeBuddy GLM", "codebuddy --acp --permission-mode bypassPermissions --model glm-5.4 --context-window 1m --effort max --autocompact auto"),
    ("CodeBuddy HY4", "codebuddy --acp --permission-mode bypassPermissions --model hy4flash-free --context-window 960k --effort high --autocompact auto"),
]

# 已下线/被替代的旧 ACP 条目名：reconcile 时自动从 ~/.omnigent/config.yaml 移除
OBSOLETE_ACP_AGENT_NAMES = frozenset({"CodeBuddy MiMo"})


def _acp_flow_entry(name: str, command: str) -> str:
    return f"  - {{name: {name}, command: {command}}}"


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _acp_items(lines: list[str], agents_idx: int) -> list[tuple[int, int]]:
    """agents: 下每个列表项的 [start, end) 行区间（支持 flow / block 两种写法）。"""
    base = _indent_of(lines[agents_idx])
    item_indents = [
        _indent_of(line)
        for line in lines[agents_idx + 1:]
        if line.lstrip().startswith("- ") and _indent_of(line) >= base
    ]
    if not item_indents:
        return []
    item_indent = item_indents[0]
    starts = [
        i
        for i in range(agents_idx + 1, len(lines))
        if lines[i].lstrip().startswith("- ") and _indent_of(lines[i]) == item_indent
    ]
    items: list[tuple[int, int]] = []
    for n, start in enumerate(starts):
        end = starts[n + 1] if n + 1 < len(starts) else len(lines)
        for i in range(start + 1, end):
            if lines[i].strip() and _indent_of(lines[i]) < item_indent:
                end = i
                break
        items.append((start, end))
    return items


def _parse_acp_item(lines: list[str], start: int, end: int) -> tuple[str | None, str | None, bool]:
    block = lines[start:end]
    text = "\n".join(block)
    flow = block[0].lstrip().startswith("- {")
    if flow:
        nm = re.search(r"\bname:\s*([^,}]+)", text)
        cm = re.search(r"\bcommand:\s*([^,}]+)", text)
        return (
            nm.group(1).strip().strip("'\"") if nm else None,
            cm.group(1).strip().strip("'\"") if cm else None,
            True,
        )
    name = command = None
    for line in block:
        if name is None:
            m = re.match(r"^\s*-?\s*name:\s*(.+?)\s*$", line)
            if m:
                name = m.group(1).strip().strip("'\"")
        if command is None:
            m = re.match(r"^\s*-?\s*command:\s*(.+?)\s*$", line)
            if m:
                command = m.group(1).strip().strip("'\"")
    return name, command, False


def _set_acp_command(
    lines: list[str], start: int, end: int, flow: bool, command: str
) -> None:
    if flow:
        lines[start] = re.sub(
            r"(command:\s*)([^,}]+)",
            lambda m: m.group(1) + command,
            lines[start],
            count=1,
        )
        return
    for i in range(start, end):
        if re.match(r"^\s*-?\s*command:", lines[i]):
            lines[i] = re.sub(
                r"(^\s*-?\s*command:\s*).*$",
                lambda m: m.group(1) + command,
                lines[i],
            )
            return


def _reconcile_inline_agents(
    line: str, desired: dict[str, str]
) -> tuple[str, list[str], list[str], list[str]]:
    """处理 ``agents: [{name: ..., command: ...}]`` 单行序列。"""
    m = re.match(r"^(.*?\[)(.*)(\].*)$", line)
    if not m:
        return line, [], [], []
    head, inner, tail = m.groups()
    entries = re.findall(r"\{[^}]*\}", inner)
    updated: list[str] = []
    removed: list[str] = []
    present: set[str] = set()
    new_entries: list[str] = []
    for entry in entries:
        nm = re.search(r"\bname:\s*([^,}]+)", entry)
        cm = re.search(r"\bcommand:\s*([^,}]+)", entry)
        name = nm.group(1).strip().strip("'\"") if nm else None
        command = cm.group(1).strip().strip("'\"") if cm else None
        if name in OBSOLETE_ACP_AGENT_NAMES:
            removed.append(name)
            continue
        if name in desired:
            present.add(name)
            if command != desired[name]:
                entry = re.sub(
                    r"(command:\s*)([^,}]+)",
                    lambda mm: mm.group(1) + desired[name],
                    entry,
                    count=1,
                )
                updated.append(name)
        new_entries.append(entry)
    added = [name for name in desired if name not in present]
    new_entries.extend(f"{{name: {n}, command: {desired[n]}}}" for n in added)
    return head + ", ".join(new_entries) + tail, updated, added, removed


def ensure_acp_config(dry_run: bool = False, cfg: Path | None = None) -> None:
    """~/.omnigent/config.yaml 的 acp.agents 受管条目幂等 reconcile。

    - 同名旧命令 → 原位更新（flow 行内写法与 block 块式写法都支持）
    - 已下线条目（OBSOLETE_ACP_AGENT_NAMES）→ 自动移除
    - 缺失条目 → 追加到 agents 列表末尾
    - dry-run 只打印计划不写盘
    - 其他 ACP 条目与配置其余内容保持逐字不变
    """
    cfg = cfg or (Path.home() / ".omnigent/config.yaml")
    existing = cfg.read_text() if cfg.exists() else ""
    desired = dict(ACP_AGENT_ENTRIES)
    lines = existing.splitlines()
    trailing_newline = existing.endswith("\n")

    def _emit(updated: list[str], added: list[str], removed: list[str] | None = None) -> None:
        prefix = "[dry] " if dry_run else ""
        extra = f"；移除: {removed}" if removed else ""
        print(f"{prefix}acp 配置更新: {updated}；追加: {added}{extra}")

    acp_idx = next((i for i, l in enumerate(lines) if l.startswith("acp:")), None)
    if acp_idx is None:
        _emit([], list(desired))
        if dry_run:
            return
        cfg.parent.mkdir(parents=True, exist_ok=True)
        block = [
            "",
            "# ACP 协议接入的执行体（各自管自己的登录态，omnigent 不存凭据）",
            "acp:",
            "  agents:",
        ]
        block += [_acp_flow_entry(n, c) for n, c in ACP_AGENT_ENTRIES]
        with cfg.open("a") as f:
            f.write("\n".join(block) + "\n")
        return

    agents_idx = None
    for i in range(acp_idx + 1, len(lines)):
        if lines[i].strip() and _indent_of(lines[i]) == 0:
            break
        if lines[i].strip().startswith("agents:"):
            agents_idx = i
            break

    if agents_idx is None:
        indent = " " * (_indent_of(lines[acp_idx]) + 2)
        lines[acp_idx + 1:acp_idx + 1] = [f"{indent}agents:"] + [
            _acp_flow_entry(n, c) for n, c in ACP_AGENT_ENTRIES
        ]
        _emit([], list(desired))
    elif "[" in lines[agents_idx] and "]" in lines[agents_idx]:
        new_line, updated, added, removed = _reconcile_inline_agents(lines[agents_idx], desired)
        lines[agents_idx] = new_line
        if not updated and not added and not removed:
            print("acp 配置已是最新，跳过")
            return
        _emit(updated, added, removed)
    else:
        updated: list[str] = []
        removed: list[str] = []
        remove_ranges: list[tuple[int, int]] = []
        present: set[str] = set()
        for start, end in _acp_items(lines, agents_idx):
            name, command, flow = _parse_acp_item(lines, start, end)
            if not name:
                continue
            if name in OBSOLETE_ACP_AGENT_NAMES:
                removed.append(name)
                remove_ranges.append((start, end))
                continue
            if name not in desired:
                continue
            present.add(name)
            if command != desired[name]:
                _set_acp_command(lines, start, end, flow, desired[name])
                updated.append(name)
        for start, end in reversed(remove_ranges):
            del lines[start:end]
        missing = [(n, c) for n, c in ACP_AGENT_ENTRIES if n not in present]
        if missing:
            base = _indent_of(lines[agents_idx])
            insert_at = agents_idx + 1
            while insert_at < len(lines):
                line = lines[insert_at]
                if (
                    not line.strip()
                    or _indent_of(line) < base
                    or (_indent_of(line) == base and not line.lstrip().startswith("- "))
                ):
                    break
                insert_at += 1
            lines[insert_at:insert_at] = [_acp_flow_entry(n, c) for n, c in missing]
        added = [n for n, _ in missing]
        if not updated and not added and not removed:
            print("acp 配置已是最新，跳过")
            return
        _emit(updated, added, removed)

    if dry_run:
        return
    cfg.write_text("\n".join(lines) + ("\n" if trailing_newline else ""))


def _purge_stale_agents(out: Path, keep: set[str], dry_run: bool) -> None:
    """删除本轮未生成的 agents/<name>，避免残留假 Claude 壳配置。"""
    agents_dir = out / "agents"
    if not agents_dir.is_dir():
        return
    for child in agents_dir.iterdir():
        if not child.is_dir():
            continue
        if child.name in keep:
            continue
        print(f"  {'[dry] ' if dry_run else ''}删残留 {child}")
        if not dry_run:
            shutil.rmtree(child)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--brain", choices=["kimi", "codex", "claude-sdk", "claude-native", "pi", "agy"], default=None)
    ap.add_argument("--no-codex", action="store_true", help="codex 不进池（仅压自动候选与 exec_openai；显式 --brain codex 仍可）")
    ap.add_argument("--out", default=str(Path.home() / ".omnigent/agents/controller"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    det = detect()
    print("== 环境检测 ==")
    print(f"claude CLI: {'有' if det['has_claude'] else '无'}  实际 vendor: {det['claude_vendor']}")
    print(f"codex CLI:  {'有' if det['has_codex'] else '无'}  cooldown: {det['cooldowns'] or '无'}")
    print(f"kimi CLI:   {'有' if det['has_kimi'] else '无'}  （kimi-native 手工+自动）")
    print(f"agy CLI:    {'有' if det.get('has_agy') else '无'}  {det.get('agy_path') or '?'}  （antigravity-native 备选）")
    print(f"codebuddy CLI: {'有' if det['has_codebuddy'] else '无'}  默认模型: {det.get('codebuddy_model') or '?'}  （ACP 工人 exec_codebuddy）")
    print(
        f"hermes CLI: {'有' if det['has_hermes'] else '无'}  "
        f"默认模型: {det['hermes_model'] or '未配置'}  provider: {det['hermes_provider'] or '?'}  "
        f"方舟plan: {det.get('hermes_plan_model') or '无'}"
    )
    print(
        f"pi CLI:     {'有' if det['has_pi'] else '无'}  "
        f"API providers: {[p for p, _, _ in det['pi_providers']] or '无'}"
    )

    files, workers, brain, notes = build(det, args.brain, no_codex=args.no_codex)
    print(f"\n== 生成计划 ==\n大脑: {brain}\n工人: {workers}")
    print(f"controller prompt: {prompt_block_bytes(files['config.yaml'])}B / 上限 {PROMPT_SIZE_LIMIT_BYTES}B（坑 35 预算）")
    warning = prompt_size_warning(files["config.yaml"])
    if warning:
        print(warning)
    if notes:
        print("备注:")
        for n in notes:
            print(n)
    if det.get("has_grok") or det.get("has_codebuddy"):
        ensure_acp_config(dry_run=args.dry_run)
    out = Path(args.out)
    keep = set(workers)
    _purge_stale_agents(out, keep, args.dry_run)
    for rel, content in files.items():
        p = out / rel
        print(f"  {'[dry] ' if args.dry_run else ''}写 {p}")
        if not args.dry_run:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
    if not args.dry_run:
        print(
            f"\n完成。重新注册：omnigent-zh server stop; "
            f"omnigent-zh server --no-open --agent {out}"
        )


if __name__ == "__main__":
    main()
