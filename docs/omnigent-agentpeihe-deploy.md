# Omnigent + agentpeihe 双机部署指南（第一期）

> **目标读者：** 实施 Agent。按本文档顺序执行，每完成一步报告结果。
> **交付标准：** macOS 和 Windows 两台电脑各自独立可用。从 Omnigent Web UI 发任务，Controller 自动拆关卡、派发 Executor、审查结果——全程无需人工中继。

---

## 架构概览

```
┌─────────────────────────────────────────────────────┐
│                  Omnigent Web UI                     │
│           http://localhost:6767 (浏览器)              │
├─────────────────────────────────────────────────────┤
│              Omnigent Server (Python)                │
│       ~/.omnigent/config.yaml (provider 配置)         │
├─────────────────────────────────────────────────────┤
│             角色层（灵活分配，不绑定模型）               │
│   Controller ←→ Executor 池 ←→ Reviewer 池            │
│   任一模型可担任任一角色，修改 YAML 即可切换             │
├──────────┬──────────┬──────────┬────────────────────┤
│ Agent A  │ Agent B  │ Agent C  │ Agent D ...        │
│(Claude)  │(Codex)   │(Kimi)    │(DeepSeek/Grok/GLM) │
├──────────┴──────────┴──────────┴────────────────────┤
│                tmux 窗口矩阵                          │
│           (macOS 原生 / Windows WSL2)                 │
└─────────────────────────────────────────────────────┘
```

**角色定义（灵活分配）：**

| 角色 | 职责 | 谁担任 |
|------|------|--------|
| Controller | 拆任务→定关卡→派发→审查报告→决定下一步 | 用户选择：Claude / Codex / DeepSeek 均可（改 YAML 的 `executor.harness`） |
| Executor | 执行单个关卡，输出 Gate Execution Report | Controller 从模型池中按任务特征选择 |
| Reviewer | 复核结论、检查风险、提出反例 | Controller 选与 Executor 不同 vendor 的模型（无代码级强制，靠 Controller 派发时声明双方 vendor 并自检） |

**关键约束：**
- 角色与模型解耦——同一份 instructions，换 `harness`/`model` 即换角色
- Reviewer 必须和 Executor 不同 vendor。注意：omnigent **没有代码级校验**，该约束通过 Controller instructions 中的自检步骤落实（派发 Reviewer 时必须显式声明双方 vendor 并确认不同）
- 一次一个关卡，不跳步，不自动推进
- 任何执行 > 1 分钟的任务必须派发，Controller 不自己做
- 所有模型平等接入：原生 CLI 用 native harness，API 模型用 gateway provider + pi harness

---

## 第一步：macOS M1 部署

### 1.1 前置检查

```bash
python3 --version   # 需要 3.12+
node --version      # 需要 22+（安装期和运行时都必需：web UI 在 wheel 构建时现场 npm build）
npm --version
uv --version
tmux -V
```

缺什么装什么：

```bash
brew install python@3.12 node uv tmux gh
```

### 1.2 安装 Omnigent-zh-cn

```bash
uv tool install --force --python 3.12 "git+https://github.com/professoryu06/omnigent-zh-cn.git"
omnigent-zh platform-info
# 确认输出：native_tmux_supported=true, family=darwin
```

### 1.3 启动验证

```bash
omnigent-zh setup          # 交互式向导：检测本地 CLI、配置 provider、设默认 agent
# 推荐前台 + controller bundle（AgentCenter 默认路径）
omnigent-zh server --no-open --agent ~/.omnigent/agents/controller
# 另开终端：Host 必须常驻（真正起 runner 的是 host，不是 browser）
omnigent-zh host
```

浏览器打开 `http://127.0.0.1:6767`（或 `http://localhost:6767`），确认 Web UI 正常，且本机 Host 为 **online**。

**Host 与 Server 必须同一 URL（硬约束）**

| 项 | 正确示例 |
|----|----------|
| Server 监听 | 默认 **6767** |
| `~/.omnigent/config.yaml` | `server: http://127.0.0.1:6767` |
| Host 连接 | `omnigent-zh host` 读 config；或 `omnigent-zh host --server http://127.0.0.1:6767` |

若 config 仍是旧默认 **`http://localhost:8000`** 而 Server 在 6767：Host 注册到空端口 → UI **Host offline** / 任务中 **`runner_disconnected`**。改端口必须 **config 与 server 双改**。详见 PITFALLS **坑 18**。

自检：

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:6767   # 期望 200
grep '^server:' ~/.omnigent/config.yaml                          # 端口须为 6767
omnigent-zh host status                                          # host/session 概览
```

可选本机助手（非仓库依赖，Boss 机已装示例）：`omni-up`（必要时起 server 再前台 host）、`omni-check`。

> **注意：** 无参 `omnigent-zh` 是 `run` 的别名——首次运行进入 setup 向导，之后启动默认 agent 并附着**终端 REPL**；它不是启动 Web UI 的命令。Web UI = **server + host** + 浏览器。

**验证点：** `omnigent-zh platform-info` + 浏览器 Web UI + Host online。

---

## 第二步：Windows + WSL2 部署

### 2.1 确认 WSL2 状态

在 PowerShell 中：

```powershell
wsl --status
wsl -l -v
```

如果没有 WSL2：

```powershell
wsl --install -d Ubuntu-24.04
```

### 2.2 WSL2 内安装依赖

```bash
sudo apt-get update
sudo apt-get install -y tmux bubblewrap git gh
gh auth login
gh auth setup-git
```

### 2.3 安装 Python/Node/uv

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.profile
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt-get install -y nodejs

# 验证
python3 --version && node --version && npm --version && uv --version
```

### 2.4 安装 Omnigent-zh-cn

```bash
uv tool install --force --python 3.12 "git+https://github.com/professoryu06/omnigent-zh-cn.git"
omnigent-zh platform-info
# 确认输出：native_tmux_supported=true, family=linux, WSL2=yes
```

### 2.5 安装原生 CLI 后端

```bash
cd ~/
git clone https://github.com/professoryu06/omnigent-zh-cn.git omnigent-zh-cn-src
cd omnigent-zh-cn-src
bash ops/cli-integration/install-wsl-cli-backends.sh
exec bash
bash ops/cli-integration/verify-wsl-cli-backends.sh
```

逐个登录 CLI：

```bash
claude        # Claude Code
kimi login    # Kimi Code（OAuth；预期 Logged in to managed:kimi-code）
# 嵌入 TUI「Send /login」≠ 这条 CLI，见 PITFALLS 坑 24
# 无反应见坑 24；Hermes「未接收粘贴」见坑 25
# Hermes、Qwen 等按各自文档登录
```

### 2.6 启动验证

```bash
omnigent-zh setup
omnigent-zh server start
```

在 Windows 浏览器访问 `http://localhost:6767`，确认 Web UI 正常加载。（同 1.3：无参 `omnigent-zh` 是终端 REPL，不是 Web UI 启动命令。）

**Windows 关键注意事项：**
- 仓库必须 clone 到 Linux 文件系统（`~/...`），不能放 `/mnt/c/...`
- 不要把 Windows 凭据复制进 WSL，每个 CLI 在 WSL 内独立认证
- 必须从 WSL2 终端启动 Omnigent，不能在 PowerShell 启动
- Windows 原生只能跑 Web UI 和 SDK harness，不能跑 tmux 原生 CLI

**网络与代理（WSL2 最易踩的坑，交接文档必须覆盖）：**
- macOS 侧方案：Shadowrocket 系统代理 `http://127.0.0.1:1082` + `NO_PROXY=api.deepseek.com,api.moonshot.cn`（国外 API 走代理、国内直连），已实测可用
- Windows+WSL2 侧**不能照搬**：WSL2 默认 NAT 网络下，WSL 里的 `127.0.0.1` 不是 Windows 的 `127.0.0.1`，Windows 上代理软件（Clash Verge / v2rayN 等）的端口从 WSL 里直接访问不到。两个解法任选：
  1. **mirrored 网络模式（推荐）**：在 Windows 用户目录的 `.wslconfig` 写 `[wsl2]\nnetworkingMode=mirrored`，重启 WSL 后 WSL 共享 Windows 的 localhost，`127.0.0.1:<代理端口>` 直接用
  2. **NAT 模式**：WSL 里用 `ip route show default | awk '{print $3}'` 取 Windows 宿主机 IP 作为代理地址，且代理软件必须开"允许局域网连接"
- WSL2 内同样设置 `HTTPS_PROXY` + `NO_PROXY`（国内 API 域名白名单），规则与 macOS 一致
- **本期第二步的执行方式：** 由 Windows 侧 agent 按交接文档执行（主公只负责在两台机器间传递文档和回报输出），交接文档需自带每步的预期输出与失败分支，不假设执行者看过本仓库

**验证点：** `omnigent-zh platform-info` 输出截图 + 浏览器 Web UI 截图。

---

## 第三步：配置 Provider

编辑 `~/.omnigent/config.yaml`（两台机器各自配置）：

```yaml
providers:
  # DeepSeek 官方 API
  deepseek:
    kind: gateway
    openai:
      base_url: https://api.deepseek.com/v1
      api_key: $DEEPSEEK_API_KEY
      models:
        default: deepseek-v4-flash

  # Grok (xAI)
  grok:
    kind: gateway
    openai:
      base_url: https://api.x.ai/v1
      api_key: $GROK_API_KEY
      models:
        default: grok-4.7

  # 千问 API（DashScope）
  dashscope:
    kind: gateway
    openai:
      base_url: https://dashscope.aliyuncs.com/compatible-mode/v1
      api_key: $DASHSCOPE_API_KEY
      models:
        default: qwen-max

  # GLM（智谱）
  zhipu:
    kind: gateway
    openai:
      base_url: https://open.bigmodel.cn/api/paas/v4
      api_key: $ZHIPU_API_KEY
      models:
        default: glm-4-plus
```

环境变量在两台机器的 shell 配置文件中设置（macOS: `~/.zshrc`，WSL2: `~/.bashrc`）：

```bash
export DEEPSEEK_API_KEY="你的 key"
export GROK_API_KEY="你的 key"
export DASHSCOPE_API_KEY="你的 key"
export ZHIPU_API_KEY="你的 key"
```

**密钥管理（可选）：** 除 `$VAR` 环境变量展开外，Omnigent 的 provider 配置还支持 `api_key_ref` / `keychain:` 引用，可避免在 shell 配置文件中明文存放 key。需要时查阅 `omnigent-zh setup` 向导中的 provider 配置项。

**注意：** 已登录的本地 CLI（Claude Code、Codex、Kimi）Omnigent 会自动检测，不需要在 config.yaml 中配置。

**验证点：** `omnigent-zh config list` 能看到所有 provider。（`setup` 没有 `list` 子命令。）

---

## 第四步：创建 Agent 配置（角色灵活分配）

**设计原则：** 所有 agent 使用同一份 agentpeihe 关卡协议 instructions。角色差异仅由 Controller 派发关卡时在消息中指定的 `Role` 字段决定。切换角色只需改 YAML 中的 `harness`/`model`，instructions 不变。

### 4.1 自动调配：跑生成器，不手改 YAML

**设计原则：** 角色与模型解耦，所有工人共用同一份关卡协议 prompt，角色由 Controller 派发时指定。模型池不写死在 YAML 里，而是由 `gen_controller_bundle.py` 按**本机实际环境**生成——换模型、换大脑、换机器，重跑一次脚本即可。

```bash
python3 gen_controller_bundle.py            # 生成 ~/.omnigent/agents/controller/
python3 gen_controller_bundle.py --dry-run  # 只看计划不落盘
python3 gen_controller_bundle.py --brain codex   # 指定大脑（默认自动择优）
```

生成器自动做的事：

- 检测本机 CLI（claude / codex / kimi / pi / grok / hermes / codebuddy）与 API key
- **嗅探 claude CLI 的真实后端**（读 `~/.claude/settings.json` 的 `ANTHROPIC_BASE_URL`，CC Switch 壳按实际 vendor 算，不按 CLI 名）
- 读注册表 `~/.agent-collaboration/model-capability-registry.md` 的 `cooldown-until:`，冷却期模型不出现在工人池
- 按 harness 特性配好工人参数：claude-native 配 `permission_mode: auto`（headless 免确认）、codex-native 配 `yolo: true`、kimi-native 生成 `exec_moonshot`（omnigent 默认 `--yolo` 免审批；角色 prompt 经会话级 AGENTS.md 注入，见 §4.3.2）、pi 工人的 `model`/`auth` 放 `executor` 顶层并显式绑定 provider、grok CLI 生成 `acp:grok-build` 工人并补 `~/.omnigent/config.yaml` 的 acp 配置块（角色 prompt 经 `--agent-profile` 注入，见 §4.3.2）、codebuddy CLI 生成 `acp:codebuddy` 工人（ACP；模型跟 CLI 默认，钉模型在 acp command 加 `--model <id>`，session/new 的 model 字段会被忽略）；2026-10-23 起另生成四条钉模型多通道 `acp:codebuddy-ds` / `acp:codebuddy-mm` / `acp:codebuddy-mimo` / `acp:codebuddy-hy4`（模型 + `--effort max --autocompact auto` 在 acp command 钉死，均含 `--permission-mode bypassPermissions`），name 经 omnigent slug 化对应 harness id
- codex 可用 `--no-codex` 压制（工人与大脑候选都跳过；2026-09-24 Boss 裁：ChatGPT 登录不进池）
- 生成 Controller prompt：可用池表（含实际 vendor）、异 vendor 互审规则、9 字段契约、中文会话命名规则

### 4.2 第一期实测阵型（供对照）

| 组件 | Harness | 实际 Vendor | 说明 |
|------|---------|------------|------|
| 大脑 controller | claude-sdk | moonshot（Kimi K3 经 CC Switch） | 大脑必须非 native harness，否则 Web UI 显示成 harness 名 |
| exec_moonshot | claude-native（permission_mode: auto） | moonshot | executor/reviewer |
| exec_deepseek | pi（model/auth 顶层 + provider 绑定） | deepseek | executor/reviewer |
| exec_xai | acp:grok-build | xai | Grok Build CLI，SuperGrok 订阅，executor/reviewer |
| codex | codex-native | openai | cooldown 至 2026-07-25（额度尽，解封后重跑生成器自动入池） |
| kimi-native | — | — | **排除**：TUI 审批 omnigent 无法代答，headless 死等 |

### 4.3 注册与重载（两个必记动作）

1. **注册**：`omnigent-zh server --no-open --agent ~/.omnigent/agents/controller`（前台模式）。`server start` 后台模式不支持 `--agent`；`~/.omnigent/agents/` 下的文件**不会**被自动注册。
2. **改后必重启**：server 拿的是启动时的 bundle 快照，改了 bundle 或重跑了生成器，必须重启 server 重新注册，否则跑的还是旧配置。
3. **prompt 尺寸硬门 ≤12KiB + 95% 预警**：claude-native 按会话解析后的 spec 把 instructions 注入 `--append-system-prompt`；子会话必须解析为自己的 sub-agent spec，不得回退成 controller 父 prompt。生成器在写盘前拒绝超过 12,288 UTF-8 字节的 controller prompt，超过 11,673B 打印消重预警（坑 35）——改 prompt 后第一发 claude-native 派单仍盯 runner 日志 `command too long`。

**schema 硬约束（手改时必看，生成器已内置）：**
- 大脑 harness：默认 kimi-native；agy 可选 antigravity-native（2026-12-08 入池）；claude-sdk / codex / pi 为 SDK 形态；native 大脑以本名进 Web UI"智能体"区（kimi-native 2026-08-04 起完整可用，见 §4.3.2）
- pi 工人：`model` 和 `auth: {type: provider, name: <provider>}` 必须在 `executor` **顶层**——`executor.config` 是不透明兼容层，spawn 链路不读
- gateway provider 的 key：`export OMNIGENT_RUNNER_ENV_PASSTHROUGH=<KEY名>`，否则 runner 进程拿不到（`env_passthrough` 是另一套，进子进程的，别搞混）
- 子 agent 共用 `guardrails.blast_radius`（headless 无法回答审批，灾难性命令 deny、其余放行）

### 4.3.1 通道隔离（2026-07-22 强制）

| 通道 | 正确接法 | 禁止 |
|------|----------|------|
| 丞相 Controller | 优先级 kimi → codex → claude-sdk → pi；当前实例 `kimi-native`（会话级隔离锁定 `kimi-code/k3.1-pro` 1M + `effort=max`，不改动全局 `~/.kimi-code/config.toml`）；显式 `--brain codex` 不受 `--no-codex` 压制；`--brain agy` → `acp:antigravity-acp`；`--brain claude-native` → Claude Code CLI（显式选择，不要求真 anthropic，vendor=moonshot 拒绝） | 用 CC Switch 把大脑指到 Kimi |
| DeepSeek 工人 | **CC Switch + Claude Code 壳** → `exec_deepseek` + `claude-native`（借 Claude 底座） | 默认 **`deepseek-v4-flash-vision-exp[1M]`**（vision-exp 图片输入 + 1M 上下文，2026-09-09 起；pi 直连备选仍为无后缀稳定版 `deepseek-v4-flash`）；`~/.claude/settings.json` 的 `ANTHROPIC_MODEL` 须带 `[1M]`，否则 TUI 常显示 200k。勿再默认 pi 直连当主路径；勿与 Kimi 共用 Claude 壳 |
| DeepSeek 工人（第二通道） | `exec_deepseek_hermes` + `hermes-native`（hermes CLI 直连 api.deepseek.com，model=`deepseek-v4-flash` 即官方 V4-Flash-0731，显示名 hermes-DeepSeekFlash（直连）） | 2026-09-09 起入池，与壳 exec_deepseek（vision-exp）异构并存；仅在 hermes 默认模型为 DeepSeek 时自动生成 |
| Kimi 手工 | 网页选 Kimi 或 `omnigent-zh kimi` | 占 Claude / CC Switch |
| Kimi 自动 | `exec_moonshot` + `kimi-native`（默认 `--yolo`） | `claude-native` 伪装 moonshot |
| Grok 工人 | `exec_xai` + `acp:grok-build`（`grok agent stdio`，模型/effort 跟 CLI 全局默认：2026-09-28 起 grok-4.7 + xhigh；TUI `/model` 会改写全局 config.toml——实测，派单随之切换，但 vendor 恒为 xai 无需重跑生成器） | 勿用 pi:grok 顶缸（生成器已与 exec_xai 去重）；`grok models` 显示的服务端目录可与 config.toml 钉住不一致（目录滞后，不影响运行） |
| 官方 Anthropic Claude | 可选；大概率不用 | — |
| GLM 5.2 工人 | ~~`exec_zhipu` + `hermes-native`~~ **cooldown-until 2026-12-31（下架中）**：火山方舟 Agent Plan 2026-09-23 到期不续费，注册表冷却条目压住自动入池；恢复时删 cooldown 重跑生成器 | 冷却期勿手工派 exec_zhipu（额度已尽） |
| CodeBuddy 工人 | `exec_codebuddy` + `acp:codebuddy`（`codebuddy --acp`，模型跟 CLI 全局默认——TUI `/model` 与 `codebuddy config set -g model <id>` 都会改写全局默认；切完须重跑生成器 + 重启，池表/vendor 才与实际一致） | 2026-09-24 起入池；vendor 按默认模型实际后端（生成器自动判定）；session/new 传 model 无效——要钉死单工人只能改 acp command 加 `--model <id>`（进程级，优先于全局默认）；2026-10-23 起保留为**手工位**（多通道落地后不再承担默认派发） |
| CodeBuddy 多通道钉模型（2026-12-10 更新） | `exec_codebuddy_ds` + `acp:codebuddy-ds`（钉 `deepseek-v4.1-flash` 1m/max）/ `exec_codebuddy_mm` + `acp:codebuddy-mm`（钉 `minimax-m4` 1m/max）/ `exec_codebuddy_glm` + `acp:codebuddy-glm`（钉 `glm-5.4` 1m/max）/ `exec_codebuddy_hy4` + `acp:codebuddy-hy4`（钉 `hy4flash-free --context-window 960k --effort high --autocompact auto`，0 积分免费通道），acp command 均含 `--permission-mode bypassPermissions`；旧 MiMo 通道已移除；`~/.omnigent/config.yaml` 的 acp.agents 多 name 条目（name 自动 slug 化为 harness） | vendor 分别 deepseek / minimax / zhipu / hunyuan（钉死，无需 sniff）；**2026-12-10 现行默认**：低风险首轮常规开发 & 马良专项 = 免费 HY4 Flash，返工/中风险 = DS，高风险/连败 = MM，前端 UI = GLM-5.4；HY4 Flash 已通过 3 关实战校准（3/3 一次过、30/30 单测、0 积分） |
| agy 工人（2026-12-10 切官方 ACP） | `exec_google` + `acp:antigravity-acp`（`agy acp --stdio --dangerously-skip-permissions`，model=`gemini-4-neon-high`；`~/.omnigent/config.yaml` 注册 `Antigravity ACP` 条目，且 `tui.agy_plan: Google AI Pro` 供 REPL 横幅零子进程显示会员等级） | vendor=google；**法正默认独立复核通道**（与 Kimi 及 CodeBuddy 全系 100% 异厂商）+ 安全审计专项；避免旧 `antigravity-native` 内部 connect-RPC CSRF 401 问题 |

换池：`python3 agentpeihe/gen_controller_bundle.py [--brain kimi|codex|claude-native|agy] [--no-codex]`，然后带 `--agent` 重启 server 重注册。

> CC Switch 的后端由 `~/.claude/settings.json` 的 `ANTHROPIC_BASE_URL` 决定，生成器会嗅探并按真实 vendor 配池。注意 shell 级的 `ANTHROPIC_*` export 会**盖过** settings.json——交互 shell 里残留的 export 必须先 `unset`（或像本机 zshrc 那样只放在函数级 launcher 里）。

### 4.3.2 kimi-native 全功能（2026-08-04 起）

丞相大脑可直接挂 kimi-native（网页：智能体=丞相，执行器=Kimi），与 codex/claude 大脑能力对齐：

- **角色注入**：agent instructions 写入会话级 `$KIMI_CODE_HOME/AGENTS.md`（读全局合并、只写会话 home，全局与 workspace 零污染）。grok 工人走 `--agent-profile`、hermes 工人走 per-session `HERMES_HOME/SOUL.md`，同日接通。
- **会话级配置隔离（2026-12-10 起）**：`build_kimi_session_home` 仅改写每会话独立的 `$KIMI_CODE_HOME/config.toml`，将 Omnigent 启动的 Kimi 会话默认锁定为 `kimi-code/k3.1-pro`（1M 上下文）且 `[thinking] effort = "max"` 与 `models."kimi-code/k3.1-pro".default_effort = "max"`，**绝不修改用户全局 `~/.kimi-code/config.toml`**（避免与其他 IDE 切换 K2.8 互相串改）。
- **调度通道**：spec 含 `tools.agents`/`spawn` 的 kimi 会话在 launch 前自动起 serve-mcp relay，会话级 `mcp.json` 挂 `mcp__omnigent__*` 工具——丞相可 `sys_session_send` 派全部 exec_* 工人（当前：DeepSeek×2 / Grok / Kimi / CodeBuddy×5 含手工位 + ds/mm/hy4/glm 四条钉模型通道 / agy ACP），子会话按阵容可见性命名挂侧栏。relay 失败时兜底自动开 kimi swarm 模式（内置 AgentSwarm，同 vendor）。kimi 原生 Agent/AgentSwarm 子代理流程不受影响。
- **唤醒链**：新增 kimi idle poster（`kimi_native_status`），子代理完成自动唤醒丞相验收；同 workdir 父子会话的 forwarder wire 锁定已修（按 createdAt 就近匹配）。
- **前提**：kimi 侧走 yolo（全局默认或 `--yolo`），MCP 工具免审批实测通过；非 yolo 模式的审批行为未测。

端到端实证（2026-08-04）：丞相(Kimi) 派 关二爷·Grok 执行 G1 + 法正·DeepSeek 异 vendor 核验 PASS，验收呈军报。相关排障沉淀见 PITFALLS 坑 14/15/16。

### 4.3.3 丞相换大脑：界面壳对照 + Codex 档位（2026-08-20 更新）

网页新建会话：智能体选 **丞相**，再在「智能体执行器」里切换大脑 harness。菜单为**全量大脑清单**——headless 系（Claude SDK / Codex / Cursor / Pi / Antigravity / Copilot / Grok Build）加 **Kimi（K3 TUI）**（2026-08-20 起，`BRAIN_HARNESS_LABELS` 一处映射，override 链路经坑 31 修复后真实生效）。各路径**人机界面不同**，编排能力（关卡 / 派 exec_* / 异 vendor）仍是同一套 agentpeihe：

| 网页选择 | harness id | 你看到的界面 | 说明 |
|----------|------------|--------------|------|
| 执行器选 **Kimi（K3 TUI）** | `kimi-native` | **Kimi Code TUI** | native 通道，直接厂商终端，可旁观 |
| 执行器选 **Codex** | `codex` | **Omnigent REPL**（`omnigent attach`） | 大脑 headless/SDK；首启会问 dark/light 主题（仅 REPL 配色，不影响模型） |
| 执行器选 **Pi** | `pi` | 页面聊天（无 TUI） | API 大脑；当前 bundle 默认（Codex 冷却至 2026-09-12，见坑 30） |
| 执行器列表顶层 **Codex** 预设（非「丞相」） | `codex-native` | **真·Codex TUI** | 单兵写码入口，**不是**丞相编排路径 |

**禁止混淆：**

- 「丞相 + 菜单 Codex」≠ 真·Codex TUI。要原汁原味 Codex 皮肤，新建会话走执行器 **Codex** 预设，不要挂在丞相上改 harness。
- 2026-08-10 前存在 labels 不跟 harness 走的 bug：改成 Codex 仍 stamp `kimi-native-ui`、把 gpt-5.6-* 塞进 Kimi（PITFALLS 坑 17，已修）。硬刷新前端后以**新建会话**为准。
- 2026-08-20 前存在 override 只管终端不管 turn 的 bug：TUI 起来了但 turn 被默认大脑接走（坑 31，已修）。**验收换脑必须看 TUI 实况或 runner 日志的 harness 名**，页面有回复不算数（回复可能来自别的大脑）。

**Codex 模型策略（2026-12-10 Boss 确认）**：静态目录仅保留 **`gpt-6.1-sol`（1M 上下文）**，不再恢复旧多模型列表（`gpt-5.6-*` / `gpt-5.5` / `gpt-5.4-*` 均不再列出）。池子默认：`gen_controller_bundle.py` 的 `CODEX_WORKER_MODEL=gpt-6.1-sol`；静态选择器 `codexNativeModels.ts` 仅含 `gpt-6.1-sol`。

**GPT-6.1 Sol 推理档位**（对齐本机 `~/.codex/ushot-model-catalog.json`）：

| 模型 | 可选 effort | 备注 |
|------|-------------|------|
| `gpt-6.1-sol` | low · medium · high · xhigh | 默认 `medium`；仅 `exec_openai` 启用时参与自动调度 |

**验收锚点（Boss 2026-08-10）：** 丞相 + Codex（sol 等）真实任务已跑通——会话 `harness=codex`、终端 `tui:main` = Omnigent REPL、后台 `codex app-server`。

### 4.3.4 关二爷关内多 Agent（Kimi 集群纪律，不 force_swarm）

`exec_moonshot` 等工人 **不会** 被 Omnigent 自动 `/swarm on`。若运行时自带内部多 Agent（如 Kimi AgentSwarm），**允许**在**当前关卡内**使用以加速写码，硬约束写入生成器 `EXECUTOR_PROMPT` 与 `SKILL.md`：

1. 只服务本关；禁止自开下一关、禁止冒充法正/丞相或派其它 `exec_*`
2. 主 Executor 统一整合；禁止多子 Agent 并发改同一文件
3. 军报 Results 含 **子 Agent 清单**（未用写「无」）：分工 / 模型 / 范围 / 测试证据
4. 禁凭据泄露、无关安装升级、commit/push/部署（及关卡 Forbidden）
5. 本关未过验收 → 不进下一关；绿也只交一份 Report，Next Owner=controller
6. 子 Agent 无对外角色；失败写入 Risks，禁止静默成功

换 prompt 后须 **`python3 gen_controller_bundle.py`（或带 `--brain …`）并重启 server**，已存活会话不会自动换 prompt。

### 4.4 角色中英文命名

角色内部用英文 key，显示用中文名（三国主题）。**闭合集合——禁止模型自创**（赵云、马超、张飞等一律不合格；Executor 必须叫「关二爷」）。

| 英文 Key（协议） | 中文显示名 | 角色说明 |
|-----------------|-----------|---------|
| `boss` | 主公 | 最终决策者，批准关卡 |
| `controller` | 诸葛丞相 | 制定计划、调度关卡、分配模型 |
| `executor` | 关二爷 | 执行单个关卡，汇报后停止 |
| `reviewer` | 法正（御史中丞） | 独立核验，检查风险，提出反例 |
| `specialist` | 马良 | 领域专家，专项深度审查 |

关卡契约的 `Role` 字段写英文 key，Web UI 和报告显示中文名。**子代理会话命名必须用中文角色名**（Web UI 子代理图谱直接显示它）：`title` 用稳定名 `<角色中文名>·<模型名>`（无关卡号），例：`关二爷·DeepSeek`、`法正·Grok`——同名续发自动复用同一子会话（会话池），并行关卡才追加 `-P2`/`-P3`；禁止英文 slug、禁止表外中文名（生成器 Controller prompt 已硬写；出现「赵云=」须重写后再派）。机制与设计见 [Prompt 编译器与会话池设计](PROMPT_COMPILER_SESSION_POOL.md)。

### 4.5 模型能力动态评分（多维度）

评分数据存在共享注册表 `~/.agent-collaboration/model-capability-registry.md` 的 `## Scores` 表，**7 个维度独立记分**（0–100）：前端 / 后端实现 / Agent 协同 / 修 bug / 架构 / 检索格式化 / 安全数据（维度参照 2026 权威 agent 评测标准，详见 SKILL.md）。只信实战关卡证据，不信公开榜单。规则（逐维度独立）：

- **某维度 0 分 = 该维度未校准**：只能接校准关（低风险、可自动验证），过了拿 60 基准分
- 同维度过关 +5（上限 95），被拒 −10（归零该维度重新校准）
- **给新模型机会**：低风险关候选列表里至少带一个该维度 60 分以下的模型
- **定期复证**：某维度 30 天无新证据即 stale，排低风险复证关刷新；stale 候选评级 −10
- 没额度/不可用不扣分，标记 `cooldown-until: YYYY-MM-DD`（生成器读它自动摘人），恢复后给低成本关卡复证
- 证据未闭环的分数标 `暂记`，闭环后重判

当收到项目设计文档时，Controller 输出推荐矩阵（候选评分取对应维度的注册表 score）：

```
| 板块 | 推荐 Agent | 模型 | 候选评分 | 评分依据 |
|------|-----------|------|---------|---------|
| 代码实现 | 关二爷 | deepseek-v4-pro | 82 | 后端维度 70，任务契合 |
| 故障诊断 | 关二爷 | grok-4.5 | 85 | 修bug维度 65，最高 |
| 安全审查 | 法正 | 与 executor 异 vendor 中维度最高者 | — | vendor ≠ executor |
```

### 4.6 模型更新触发

老板说"XX 更新了"即可触发模型池更新。流程：

1. 搜索该厂商最新模型信息
2. 确认准确模型名（区分官方名和社区别名）
3. 旧模型标记 `deprecated`，不出现在推荐中
4. 新模型以 `Candidate` 等级加入注册表（0 分，先过校准关）
5. **重跑 `gen_controller_bundle.py` 并重启 server**（不要手改 bundle 里的模型池表）

---

### 4.7 日常操作卡（2026-09-09）

**主路：Web UI 找丞相（90% 场景）**

- 入口固定：丞相主会话（`http://127.0.0.1:6767/c/<丞相 conv_id>`，长期会话=项目记忆，别另开新会话聊同一项目）
- 只跟丞相说话，不直接指挥工人——派单、vendor 自检、验收是它的活
- 项目级任务直接说（走立项关三问）；续关说「继续 G<N>」；想指定模型在三问里答「全指定/半指定」

**异常：先看三个读数，别猜卡死**

| 症状 | 读数 | 判据 |
|---|---|---|
| 会话没动静 | `curl -s .../v1/sessions/<id>` 的 status | running=在跑（等）；failed=看 error code |
| 怀疑发射失败 | labels 的 error code | `native_terminal_start_failed`→坑 35；`runner_failed_to_start`→坑 34 |
| 想看实况 | runner 日志 tail（`~/.omnigent/logs/runner/`） | 有新行=活着 |

- **复位动作只有一个**：卡死/failed 的工人会话 = close + 同名重派（丞相可做，做不了找运维）。不要在原会话上空重试——runner 绑定创建时一次终身（坑 34）

**变更后三条纪律**

1. 重跑生成器/改 bundle → 重启必带 `--agent`（坑 33），验证 `/v1/agents` version +1
2. 改 controller prompt 后 → dry-run 必须低于 12KiB 硬门并留意 95% 消重预警；第一发 claude-native 派单盯 runner 日志 `command too long`，并核对子会话注入的是自己的 spec prompt（坑 35）
3. 模型池变动 → 重跑生成器，不手改 YAML

**常用自检与额度命令（2026-12-10 新增）**

```bash
# 查看各家实时额度（只读，零积分）
python3 agentpeihe/check_quota.py --refresh
# 录入 CodeBuddy 手动积分快照（默认 24h 有效，过期自动回落 unknown）
python3 agentpeihe/check_quota.py --set-codebuddy-credits 8500
# 预览某关路由结果（不发会话）
python3 agentpeihe/route_gate.py --role executor --task-class backend-integration --risk low --retry 0
# 全仓护栏对账（双仓镜像 + CHANGELOG 查重）
python3 scripts/check_project_guardrails.py
```

**备用：API 应急注入（绕过 UI 给丞相发消息）**

```bash
curl -X POST http://127.0.0.1:6767/v1/sessions/<丞相 conv_id>/events \
  -H 'Content-Type: application/json' \
  -d '{"type":"message","data":{"role":"user","content":[{"type":"input_text","text":"你的指令"}]}}'
```

- 信封必须 `data` 包裹、content 必须是 list（纯字符串 400）
- API 直接派子代理必须带 `parent_session_id`（否则 `runner_failed_to_start`，坑 34）

---

## 第五步：核心验收 —— agentpeihe 自动中继测试

### 前置检查（验收前必须全部满足，否则 8 项标准无法判定）

1. `omnigent-zh config list` 确认**至少两个不同 vendor** 的 provider/harness 真实可用（本地 CLI 已登录，或 gateway key 已配）。验收第 6 项要求 Reviewer 与 Executor 不同 vendor，只有一个 vendor 可用时该条必然失败。
2. 在 Omnigent server 的工作目录放置测试用 `data.csv`（含若干数值列，例如 3 列 × 10 行随机数），供 Executor 读取。测试任务引用该文件，文件不存在会导致 Executor 关卡失败。
3. server 必须从 tmux 可用的终端启动（native harness 子 agent 依赖 tmux）。

### 测试任务

在 Web UI 中向 Controller 发送以下测试任务：

> 请帮我写一个 Python 脚本，读取 data.csv 文件，计算每列的平均值和标准差，输出到 result.json。按 agentpeihe 关卡协议执行。

### 验收标准（8 项全部通过才算合格）

1. [ ] Controller **不自己写代码**，而是输出关卡计划
2. [ ] 第一个关卡包含完整的 9 字段关卡契约
3. [ ] Controller 使用 agent 工具（`claude_agent` / `deepseek_agent` 等）将关卡派发给 Executor
4. [ ] Executor 执行后输出 Gate Execution Report（按模板格式）
5. [ ] Controller 审查报告，确认满足 Validation 条件后才推进
6. [ ] Reviewer 审查实现结果（与实现者不同 vendor，以 Controller 派发消息中的 vendor 自检声明为准）
7. [ ] Controller 汇总并向用户报告完成
8. [ ] **全程不需要人工复制粘贴任何内容**

### 扩展验证

- [ ] 连续执行 3 个不同类型任务，Controller 能根据不同任务选择不同 Executor
- [ ] Reviewer 确实和 Executor 不同 vendor
- [ ] 注册表 Scores 表（model-capability-registry.md）有更新

---

## 附录 A：常见问题

### macOS

| 问题 | 解决 |
|------|------|
| `tmux: command not found` | `brew install tmux` |
| `omnigent-zh: command not found` | `uv tool list` 确认安装，检查 `~/.local/bin` 在 PATH |
| Web UI 空白 | 检查 Node 22+ 是否安装，重新 `uv tool install --force`（web UI 在 wheel 构建时现场 npm build，缺 Node 会构建失败或只装出 API） |
| 无参 `omnigent-zh` 占住终端 | 正常——它是终端 REPL，不是 Web UI 启动命令；Web UI 用 `omnigent-zh server start` 后开浏览器 |

### Windows/WSL2

| 问题 | 解决 |
|------|------|
| `native_tmux_supported=false` | 当前在 Windows 原生终端，切换到 WSL2 |
| WSL2 内装完 `omnigent-zh: command not found` | `source ~/.profile` 刷新 PATH |
| Windows 浏览器打不开 localhost:6767 | WSL2 端口转发问题，`wsl --shutdown` 后重启 WSL2 |
| Claude Code 在 WSL2 连不上 CC Switch | 需要 `netsh interface portproxy` 将 WSL IP 转发到 Windows 127.0.0.1:15721 |
| 启动后看不到原生 CLI 选项 | 确认是从 WSL2 终端启动，不是从 PowerShell |

### Provider

| 问题 | 解决 |
|------|------|
| DeepSeek/Grok/GLM 不显示 | 检查 `~/.omnigent/config.yaml` 格式，注意缩进；检查环境变量已 export |
| `api_key: $VAR` 未展开 | Omnigent 使用 `os.path.expandvars` 惰性展开，确认变量在启动 server 的 shell 中已 export |
| 本地 CLI 未被检测到 | 确保在安装 Omnigent 前已完成 CLI 登录，或重新运行 `omnigent-zh setup` |
| 想看已配置 provider 列表 | `omnigent-zh config list`（`setup` 没有 `list` 子命令） |

### 第一期实测踩坑清单（G5 调试实录，全部已实锤）

| # | 坑 | 正解 |
|---|---|---|
| 1 | `~/.omnigent/agents/*.yaml` 不被 server 自动注册，Web UI 看不到自定义 agent | 前台模式 `omnigent-zh server --agent <bundle目录>` 注入；改 bundle 后必须重启重新注册 |
| 2 | 自定义 agent 用 native harness（claude-native 等）会出现在"执行器"区并显示成 harness 名，找不到名字 | 显示名靠前端预设名守卫（controller 即使 kimi-native 仍显示「丞相」）。**人机壳**见 §4.3.3：kimi-native→Kimi TUI，大脑 `codex`→Omnigent REPL，真·Codex TUI 走执行器预设。labels 必须跟 harness 覆盖（坑 17） |
| 3 | headless 子 agent 被 Claude Code 权限弹窗卡死 | 子 agent bundle 配 `executor.config.permission_mode: auto`（polly 同款） |
| 4 | kimi 经 CC Switch 套 claude 壳导致通道混乱；或 kimi-native 被 TUI 审批卡住 | **禁止 Kimi 占 Claude 壳**；Kimi 只走 `kimi-native`（手工 `omnigent-zh kimi` / 自动 `exec_moonshot`）。Omnigent 默认 `--yolo` 可自动派活；Host PATH 须含 `~/.kimi-code/bin` |
| 5 | pi 子 agent 报 "No API key found"：`model` 写在 `executor.config` 里被静默忽略 | `model` 必须在 `executor` 顶层；另需 `executor.auth: {type: provider, name: <config.yaml 里的 provider 名>}` 显式绑定 |
| 6 | 修好 YAML 后 runner 仍报凭证无法解析 | host→runner 只转发凭证白名单（无 DEEPSEEK_API_KEY）：`export OMNIGENT_RUNNER_ENV_PASSTHROUGH=DEEPSEEK_API_KEY` 并重启 host+server |
| 7 | `env_passthrough` 加了 API key 也没用 | 那是进子进程的白名单；gateway 路径 key 走 models.json（AUTH_COMMAND），与 env 透传无关 |
| 8 | claude-native 子会话报 `Native Claude terminal failed to start`，runner 日志 `tmux launch failed (rc=1): command too long` | 注入文本撞 tmux 16KB imsg 硬顶（坑 35）：先核对实际注入的是子 agent 自己的 spec prompt（回归 `test_native_subagent_harness_resolution.py`），再修剪生成器 prompt + 重跑 + 带 `--agent` 重启；部署后活体复派验证 |

---

## 附录 B：Phase 2 方向（本期不实现）

**场景：** Mac 上跑了一半的任务，回到家想用 Windows 继续。

**候选方案：**

| 方案 | 说明 |
|------|------|
| NAS/软路由做 Server | Omnigent Server 部署在常开 NAS，两台电脑只跑 Runner 连接。用户已有 NAS，最自然。 |
| 轻量云服务器 | 低配 VPS 跑 Server，两台电脑都不需要常开。月费约 30-50 元。 |
| Tailscale + 远程 Runner | Omnigent 已有 Tailscale 部署支持（`deploy/tailscale/`）。 |
| Git 同步 + 导入导出 | 项目文件 Git 同步，会话状态手动迁移。最简单但体验差。 |
