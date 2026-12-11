# Agent 配合（agentpeihe）

多 Agent 协作的关卡（Gate）制度 + omnigent 自动化编排部署 —— 支持按风险分级推进（低风险可自动连推、命中白名单强制升级审批），内置确定性智能路由与额度护栏；模型池、角色、vendor 全部由环境检测自动调配，不手改配置。

## 这个仓库有什么

| 文件 | 内容 |
|------|------|
| `SKILL.md` | agentpeihe 协作协议（关卡契约、报告契约、风险分级与审批白名单、决策记忆、多维度评分规则） |
| `gen_controller_bundle.py` | **自动调配生成器**：检测本机 CLI / ACP / API key / CC Switch 实际后端 / 注册表 cooldown，一键生成 omnigent controller bundle（内建 12KiB prompt 硬门与 95% 预警） |
| `check_controller_bundle.py` | **部署对账工具**：只读比对生成计划与已部署 `~/.omnigent/agents/controller` 的文件与内容漂移 |
| `check_quota.py` | **只读额度与冷却探针**：查询 Kimi / Antigravity (`agy`) 额度，支持 CodeBuddy 官方 CLI 适配环境变量（`AGENTPEIHE_CODEBUDDY_QUOTA_CMD`）与 TTL 保护手动快照（`--set-codebuddy-credits`），并发文件锁 + 429 冷却记录 |
| `route_gate.py` | **确定性按关路由器**：按角色、任务类型、风险/重试次数、额度与双异厂商（同时异于 Executor 与丞相）规则选模，输出 Sticky Session 判定 |
| `compile_gate_prompt.py` | **关卡 Prompt 编译器**：支持 `--auto-route` 单入口输出 `{"route", "prompt"}`，保证子 Agent Prompt 正文逐字节确定性（命中 Prompt Cache） |
| `docs/omnigent-agentpeihe-deploy.md` | 双机部署指南（macOS + Windows WSL2），含通道隔离表、proxy/NO_PROXY 国内外混用、日常操作卡与 8 项验收 |
| `docs/SMART_ROUTING_AND_QUOTA_PROPOSAL.md` | 智能路由与额度感知改造方案（已落地） |
| `docs/PROMPT_COMPILER_SESSION_POOL.md` | Prompt 编译器与 Sticky Session 会话池规范 |
| `docs/PITFALLS.md` | **踩坑实录**：38 个真机实测坑，按「坑→为什么→怎么解→同类怎么避免」组织，部署前必读 |
| `tests/` | 完整单元测试（113 项：bundle 生成/对账、Prompt 确定性、额度探针、双异厂商路由与 429 闭环） |

## 快速开始（omnigent 自动化，Mac 示例）

> 目标：从 Web UI / CLI 发任务，Controller 自动拆关卡 → 派 Executor → 异 vendor Reviewer 核验 → 汇总，全程无人工复制粘贴。

```bash
# 1. 装 omnigent（需 Python 3.12+ / Node 22+ / uv / tmux）
uv tool install --force --python 3.12 "git+https://github.com/shankinchina-dotcom/omnigent-zh-cn.git"

# 2. 准备执行体（按需，至少有 2 个不同 vendor）
#    - 订阅 CLI：`claude` / `codex` / `kimi` 登录即可，不要 API key
#    - API 模型：export DEEPSEEK_API_KEY=...（pi harness 用，需 npm i -g @earendil-works/pi-coding-agent）
#    - 国内外混用代理：export HTTPS_PROXY=http://127.0.0.1:1082
#      export NO_PROXY=api.deepseek.com,api.moonshot.cn,localhost,127.0.0.1
#    - gateway provider 的 key 要进 runner：
export OMNIGENT_RUNNER_ENV_PASSTHROUGH="DEEPSEEK_API_KEY"

# 3. 配置 provider（API 模型才需要）：~/.omnigent/config.yaml，示例见部署文档第三步

# 4. 生成 controller bundle（自动检测环境，不手改 YAML）
python3 gen_controller_bundle.py --brain kimi --no-codex
#    输出：~/.omnigent/agents/controller/（大脑 + 可用工人池 + 自动路由指令）

# 5. 注册并启动（两进程；改 bundle 后重启必须带 --agent）
omnigent-zh server --no-open --agent ~/.omnigent/agents/controller
# 另开终端保持 Host 常驻
omnigent-zh host

# 6. 浏览器打开 http://127.0.0.1:6767，"智能体"区选 丞相 发任务

# 常用路由/额度自检命令
python3 check_quota.py --refresh
python3 route_gate.py --role executor --task-class backend-integration --risk low --retry 0
python3 -m unittest discover -s tests
```

**别踩坑**：上面每一步都对应 `docs/PITFALLS.md` 里一个实测过的坑（agent 不注册不显示、native 大脑不显示名字、headless 审批死锁、model 放错层级、runner 拿不到 key、国内外代理互掐……）。装之前读一遍，省三小时。

## 角色

| 角色 | 中文名 | 职责 |
|------|--------|------|
| Boss | 主公 | 批准每个关卡，解决规则冲突 |
| Controller | 诸葛丞相 | 制定计划、审查证据、分配模型、维护评分 |
| Executor | 关二爷 | 执行单个关卡，汇报后停止 |
| Reviewer | 法正 | 独立核验，必须与 Executor 不同 vendor |
| Specialist | 马良 | 有边界的领域任务 |

角色与模型**解耦**，由 `route_gate.py` 按当前额度与风险确定性派发（2026-12-10 现行默认）：
- **诸葛丞相（大脑）**：`kimi-native`（会话级隔离锁定 `kimi-code/k3.1-pro`，1M，`effort=max`）
- **关二爷（执行）**：低风险首轮常规开发 → 免费 `exec_codebuddy_hy4`（`hy4flash-free`，960K/high，0 积分）；返工或中风险 → `exec_codebuddy_ds`（`deepseek-v4.1-flash`）；高风险或两次返工 → `exec_codebuddy_mm`（`minimax-m4`）；前端 UI → `exec_codebuddy_glm`（`glm-5.4`）
- **法正（复核）**：`exec_google`（`acp:antigravity-acp`，`gemini-4-neon-high`），硬性要求同时异于 Executor 和丞相
- **马良（专项）**：文档/检索/台账 → 免费 `exec_codebuddy_hy4`；安全/数据核查 → `exec_google`

## 多维度模型评分

不信公开榜单（2026 年主流 benchmark 已被证明可刷分），只信实战关卡证据。注册表（`~/.agent-collaboration/model-capability-registry.md`）按 **7 个维度独立记分**（0–100）：

前端 / 后端实现 / Agent 协同 / 修 bug / 架构 / 检索格式化 / 安全数据

规则：0 分维度只能接校准关（过了得 60 基准分）；同维度过关 +5、被拒 −10；30 天无证据过期复证；额度耗尽不扣分记 cooldown；证据未闭环标"暂记"。新模型必给机会，老模型定期复证。详见 `SKILL.md` "Score Calibration and Renewal"。

## 核心流程

```
Boss 提出任务
    ↓
Controller 读项目规则，定义关卡（9 字段契约）
    ↓
Boss 批准关卡
    ↓
Executor 执行 → 提交 Gate Execution Report
    ↓
Controller 审查差异和风险（Reviewer 异 vendor 独立核验）
    ↓
指定 Next Owner → 循环或结束
```

**关键原则：一次一个关卡，不跳步，不自动推进。**

## 手动中继模式

Controller 无法直接调用某模型时（只有网页版、只有订阅 UI），走人工中继：Controller 输出推荐模型 + 职责边界 + 资格状态 + `调用方式：人工中继，不声称已实际调用` + 一段自包含可复制提示词，Boss 转贴并带回 `Gate Execution Report` + `Next Handoff Proposal`。缺 API/CLI/路由**不是阻塞**，协议原生支持。详见 `SKILL.md`。

## 适用 / 不适用

适用：跨多 Agent 的复杂任务、指定模型执行、生产级变更部署、跨仓库协作、ownership 不明。
不适用：简单单步任务、纯信息查询、日常单人开发。
