# agentpeihe 智能模型路由与 CLI 额度感知改造方案

> **文档状态**：**已落地并验收上线（2026-12-10）**。`check_quota.py`、`route_gate.py`、`compile_gate_prompt.py --auto-route` 及 `gen_controller_bundle.py` 均已实现并通过 113 项单测；`exec_google` 已验真切官方 `acp:antigravity-acp`（`gemini-4-neon-high`）；HY4 Flash（`hy4flash-free`，960K/high，0 积分）于 2026-12-10 通过 3 关编码校准（3/3 一次过、30/30 单测）并获批成为低风险首轮常规开发默认通道；CodeBuddy 余额按合规原则提供 `AGENTPEIHE_CODEBUDDY_QUOTA_CMD` 与 `--set-codebuddy-credits` 手动快照（默认安全降级 `unknown`）。下文保留原始设计定稿供架构追溯。
> **目标**：在不修改 `omnigent-zh-cn` 核心代码的前提下，仅改造 `agentpeihe/` 工具链，实现确定性按关选模、额度感知降级、异厂商独立复核，以及失败／限流后的安全重路由。
> **本轮收敛**：CodeBuddy 只读取 WorkBuddy 账户总剩余积分；Gemini 等会员开通后验收；路由由 `compile_gate_prompt.py --auto-route` 单入口调用，动态路由结果与确定性 Prompt 正文严格分离。

---

## 一、背景、历史依据与目标阵型

### 1.1 历史账单只用于成本权重，不用于余额推算

上月 `~/Downloads/request-usage-2026-12-09.xlsx` 及历史会话样本表明，不同通道的积分消耗差异明显：

1. **Kimi Allegro**：历史样本中，Kimi 经 CodeBuddy／WorkBuddy 消耗 `5,359.57` 积分，因此业务目标是 Kimi 只走 `kimi-native`，不再进入 CodeBuddy／WorkBuddy 或 Claude 壳。
2. **CodeBuddy 9,000 积分月池**：历史单次均耗样本为 DS `2.83`、MiniMax M4 `26.32`、GLM-5.4 `107` 积分；`hy4flash-free` 抽样 102 条原生 Credit 记录均为 0。上述数据只作为历史成本权重和路由升级依据，**不得用于计算当前账户余额**。
3. **WorkBuddy 的职责**：只作为 CodeBuddy 账户总积分的权威余额来源，不用于执行编码任务。禁止再通过扫描本地 JSONL、逐模型均耗或 `9,000 − 本地消耗` 推算余额。
4. **Google／Gemini**：Neon 的能力定位和成本收益属于原始评审输入，不是本机可用性证据。会员开通后必须重新核验模型 ID、额度、真实会话和评审质量。

### 1.2 目标角色阵型与当前准入门禁

| 角色 | 目标模型／职责 | 目标 `agent_id` | Vendor | 当前状态 |
|---|---|---|---|---|
| 诸葛丞相（总调度，不写代码） | Kimi K3.1 Pro 标准版 | 大脑 `kimi-native` | `moonshot` | 现有主通道；额度响应字段待 G0 实测 |
| 关二爷（常规执行） | DeepSeek V4.1 Flash | `exec_codebuddy_ds` | `deepseek` | 现有通道；生产路由前补 registry 校准证据 |
| 关二爷（高危／连败升级） | MiniMax M4 | `exec_codebuddy_mm` | `minimax` | 现有通道；生产路由前补 registry 校准证据 |
| 关二爷（前端／UI／动效） | GLM-5.4 | `exec_codebuddy_glm` | `zhipu` | 模型列表已声明支持，真实 ACP 会话待验 |
| 法正（独立复核） | Gemini Neon，具体 ID 以会员后 `agy models` 为准 | `exec_google` | `google` | `pending_membership`，暂不进入生产默认路由 |
| 马良（文档／检索／台账） | 已验真的免费 HY4 | `exec_codebuddy_hy4`／后续候选 | `hunyuan` | 现有 `hy4flash-free` 保留；其他 ID 与免费属性待验 |
| 法正过渡期备选 | Grok 或 Codex | `exec_xai`／`exec_openai` | `xai`／`openai` | 仅候选，部署、认证、额度和评审能力均待 G0 |

大型跨模块重构的 AgentSwarm 备选阵型仍可研究 `--brain agy + exec_moonshot + exec_codebuddy_mm`，但 `agy` 的活体编排链尚未验证，不得标记为已就绪。

---

## 二、本机核查事实与必须纠正的旧假设

1. **agy**：本机版本 `1.5.27`；核查时 `agy models` 只有 `gemini-4-hydrogen-high/xhigh/medium/low`，没有 Neon。`agy usage --json` 可用，结构入口为 `command.data.groups[].buckets[]`；当时余量接近耗尽。会员开通后这些结果可能变化，必须重新采样。
2. **CodeBuddy**：本机版本 `2.190.0`；模型列表声明支持 `glm-5.4`，但真实 ACP 会话未启动。支持列表没有 `hy4-free`；`hy4std` 只是候选，没有真实调用及免费证据。为避免非授权积分消耗，尚未进行 GLM／HY4 活体调用。
3. **Kimi**：本机版本 `2.9.1`，未设置 `KIMI_CODE_HOME`；凭据文件为 `~/.kimi-code/credentials/kimi-code.json`。只确认 `access_token`／`refresh_token` 键存在，未读取或记录令牌值。官方 CLI 没有非交互 usage 子命令。
4. **Kimi 响应兼容性**：不能盲信 `usages.*.used_ratio`；Tokei 与官方 issue 均显示其可能归零或失真。当前账户原始 usages 响应尚未实测。
5. **registry**：核查时 `registryRevision: 44`、`updatedAt: 2026-09-20`，缺少 Neon、GLM-5.4、HY4、MiniMax M4 等新身份，并标明尚无 accepted capability evidence。直接生成生产路由前必须补身份与校准证据。
6. **Prompt 字节门**：当前 dry-run 命令 `python3 gen_controller_bundle.py --brain kimi --no-codex --dry-run` 的结果为 `11,274B`；硬上限 `12,288B`，距 95% 预警线 `11,673B` 仅 `399B`。
7. **Google 通道**：`exec_google` 部署配置存在但未钉模型；`omnigent/antigravity_native_launch.py` 已支持 `--model` 透传。源码中存在 agy 的 `sys_*` MCP 中继，但 `--brain agy` 的活体编排未验证。

---

## 三、不可破坏的工程约束

1. **实现范围**：代码全部收口在 `agentpeihe/`，使用纯 Python 标准库，不引入 Rust／Node 二进制或第三方包，不修改 `omnigent-zh-cn` 核心。运行时只读写既有 `~/.agent-collaboration/` 状态及经授权的厂商配置。
2. **先验真再入池**：模型列表中出现 ID 不等于 ACP 会话可用；免费历史样本不等于当前免费；源码存在不等于活体链路就绪。未通过 G0 的通道不得进入生产路由表。
3. **余额未知就是未知**：任何接口失效、桌面端不在线、鉴权失败或字段变更，都输出 `unknown` 和空余额。不得用旧缓存冒充新数据，也不得回退到 JSONL 估算。
4. **Prompt 编译确定性**：遵守 `compile_gate_prompt.py` 的「同输入逐字节同输出」铁律。`agent_id`、`session_title`、`recommended_mode`、额度、冷却时间和路由说明等动态结果只放在外层 JSON／元信息中，**不得注入子 Agent Prompt 正文**。
5. **并发安全**：AgentSwarm 下，多个进程可能同时刷新额度或记录 429。缓存和冷却状态必须加文件锁，在锁内合并最新状态后原子替换，避免缓存写坏和后写覆盖先写。
6. **Reviewer 双异厂商**：本方案新增明确策略——Reviewer 必须同时异于 `executor_vendor` 和 `brain_vendor`，避免同一模型体系自审。该要求不能靠 Prompt 自觉，必须由路由脚本硬校验。

---

## 四、总体调用架构：逻辑独立，调用合并

```text
诸葛丞相（Controller）
   │
   ├─ 1. 调 compile_gate_prompt.py --auto-route
   │       ├─ 内部调用 route_gate.py 的纯路由逻辑
   │       │    ├─ 调 check_quota.py（300 秒 TTL 缓存）
   │       │    ├─ 读 quota-state.json（分钟级冷却）
   │       │    └─ 读 model-capability-registry.md（身份、能力证据、按天冷却）
   │       ├─ 外层返回路由元信息：agent_id / model / harness / vendor
   │       │                  session_title / recommended_mode / vendor_check
   │       └─ 按现有规则编译确定性 Prompt 与产物指针
   │
   └─ 2. 按外层路由元信息调 sys_session_send
           └─ 若异步返回 429／限流：记录冷却 → 失效缓存 → State Summary
              → 排除故障厂商重路由 → 新标题 + initial 派发
```

`route_gate.py` 保持独立，便于单测和复用；丞相不直接串联两个脚本，只调用 `compile_gate_prompt.py --auto-route`。实时路由状态不得混入 Prompt 自产文本，避免破坏前缀缓存和现有 `test_prompt_compiler.py` 的确定性约束。

---

## 五、三个核心模块改造

### 模块 1：`gen_controller_bundle.py`——通道验真与 Prompt 精简

1. **只生成验真通过的固定通道**：
   - GLM 只有在真实 ACP 会话通过后才新增 `exec_codebuddy_glm`，目标模型为 `glm-5.4`，`vendor=zhipu`。
   - HY4 新通道使用 G0 实际验证的模型 ID；不得直接写入不存在的 `hy4-free`，也不得把 `hy4std` 当作免费模型。
   - CodeBuddy 命令统一保留 `--permission-mode bypassPermissions --effort max --autocompact auto`。
2. **Google 模型延后钉定**：会员开通并完成 `agy models`、usage 与真实会话验收后，才把返回的精确模型 ID 写入 `exec_google`；在此之前保持 `pending_membership`，不进入默认生产路由。
3. **精简 Controller Prompt**：删除手写的默认通道、手工 vendor 自检和长篇路由说明，只保留三类硬指令：派关前调用 `compile_gate_prompt.py --auto-route`；连败升级必须先写 State Summary 再开新会话；429 必须记录冷却并重路由。
4. **字节验收**：按 UTF-8 字节数而不是字符数检查。硬上限 `12,288B`，`11,673B` 预警，精简目标约 `11,000B`，以 dry-run 实测为准。

### 模块 2：`check_quota.py`——只读探针、总积分与分钟级熔断

仅使用 Python 标准库。缓存写入 `~/.agent-collaboration/quota-cache.json`，默认 TTL 300 秒；冷却写入 `~/.agent-collaboration/quota-state.json`。支持 `--refresh` 强制刷新，单厂商刷新或 429 事件必须使对应缓存立即失效。

#### 1. WorkBuddy／CodeBuddy：只取账户总剩余积分

- 首选验证桌面端私有只读通道 `auth:getAccountUsage`，但它是版本相关的 Electron 内部 IPC，不是公开稳定 API。
- G0 必须验证纯 Python 能否独立调用、所需鉴权、返回字段，以及桌面端未运行时是否可达。不得为了探测自行关闭或抢占用户正在使用的 WorkBuddy。
- 如果调用必须依赖桌面端存活，则把它视为**可选适配器**，不把它当作持续可用的强依赖；不得自动启动桌面端来凑余额数据。
- 官方「个人中心－用量」可作为人工核对来源，但不假定存在公开稳定的 headless API。
- 不可用时输出 `status:"unknown"`、`credits_left:null`；过期缓存必须设置 `stale:true`，不能作为实时余额。
- **禁止**扫描 `~/.codebuddy/projects/**/*.jsonl` 汇总 usage／credit，禁止按模型均耗估算总余额。

CodeBuddy 对外只暴露以下字段：

```json
{
  "credits_left": 6520,
  "checked_at": "2026-12-10T10:00:00+08:00",
  "source": "workbuddy_ipc",
  "stale": false,
  "status": "ok"
}
```

以上数值仅演示结构。状态规则固定为：余额 `<1000` 为 `low`；余额为 0 或明确限流为 `cooldown`；无法取得可信余额为 `unknown`。

#### 2. Kimi：只读 access token，不代刷登录态

- 只读 `~/.kimi-code/credentials/kimi-code.json` 中的 access token；不调用 refresh token，不干扰正在运行的 Kimi CLI。
- 请求 `https://api.kimi.com/coding/v1/usages`，优先兼容 `limits[].detail` 和顶层 `usage`，不盲信 `used_ratio`。
- 提取可信的 5 小时、7 天窗口余量及重置时间；月度字段按可选处理。
- access token 过期或响应结构变化时标记 `unknown`／`stale`，不得自动续期；日志和 fixture 必须脱敏。

#### 3. Gemini／agy：会员后重新验收

- 会员开通后同时执行 `agy models` 与 `agy usage --json`，以当时结果确定模型 ID 和额度。
- usage 解析 `command.data.groups[].buckets[]`，保留对应窗口余量和重置时间。
- 会员未开通、命令失败或字段不兼容时，标记 `pending_membership` 或 `unknown`；本地 429 冷却仍可独立生效。

#### 4. 分钟级冷却

```bash
python3 check_quota.py --record-cooldown <vendor> --minutes <N>
```

记录精确 `cooldown_until` 并失效对应缓存。若上游错误携带可信 reset 时间，优先使用上游时间；否则使用明确传入的分钟数，不伪造解封时间。

### 模块 3：`route_gate.py`——确定性路由与 Sticky Session

#### 1. 输入契约

```bash
python3 route_gate.py \
  --role executor|reviewer|specialist \
  --task-class frontend-ui|backend-integration|complex-debugging|architecture-final-review|retrieval-formatting|security-data \
  --risk low|medium|high \
  --retry 0 \
  [--brain-vendor moonshot|google|xai|openai] \
  [--executor-vendor deepseek|zhipu|minimax|moonshot|google|xai|openai] \
  [--exclude-vendor v1,v2] \
  [--current-agent-id exec_codebuddy_ds] \
  [--current-model deepseek-v4.1-flash] \
  [--current-harness acp:codebuddy-ds] \
  [--swarm-needed]
```

生产调用由 `compile_gate_prompt.py --auto-route` 转发上述业务参数。要判断已有会话能否 `followup`，必须取得旧会话的 `(agent_id, model, harness)`；没有旧绑定时一律视为新会话。

#### 2. 固定决策顺序

1. **能力与可用性硬过滤**：剔除没有 accepted capability evidence、registry 冷却、分钟级冷却、`pending_membership` 和 `--exclude-vendor` 命中的通道。
2. **Executor**：
   - `--swarm-needed` 且 `brain_vendor != moonshot`，优先 `exec_moonshot`，但仅限该组合已通过活体编排验收。
   - `risk == high` 或 `retry >= 2`，优先升级 `exec_codebuddy_mm`。
   - 非高危 `frontend-ui` 使用验真后的 `exec_codebuddy_glm`。
   - 其余常规后端、脚本和修 Bug 使用 `exec_codebuddy_ds`。
3. **Reviewer**：
   - 首选已验真的 `exec_google`。
   - 每个候选都必须同时满足 `vendor != executor_vendor` 和 `vendor != brain_vendor`。
   - Google 未入池时，可从 MM、Moonshot、`exec_xai`、`exec_openai` 中选择满足双异厂商且已验真的通道；G0 后根据证据写死降级顺序，运行时不临时猜测。
   - 例如丞相为 Moonshot、Executor 已升级为 MiniMax 时，MM 与 Moonshot 都不能复核；若没有已验真的 Google、Grok 或 Codex，必须明确返回 `no_available_route`，不得放宽双异厂商约束。
4. **Specialist**：文档、检索、台账使用已验真的免费 HY4；安全审计优先已验真的 Google。
5. **低额度与未知状态**：
   - CodeBuddy `credits_left < 1000` 时，非高危任务禁止自动升级 GLM／MM，检索类压到已验真的免费 HY4。
   - 其他可靠窗口用量 `>85%` 时执行同等收紧。
   - `unknown` 不视为额度充足，也不伪造为 `low`：普通任务只能走已验证的低成本通道；高危升级必须目标池状态明确，否则返回 `no_available_route`。
6. **明确失败态**：所有降级均按固定顺序执行。无合法通道时返回结构化失败，不静默选择冷却中、未验真或同厂商 Reviewer。

#### 3. Sticky Session 与 429 闭环

- 旧、新 `(agent_id, model, harness)` 完全一致：`recommended_mode="followup"`，`needs_state_summary=false`。
- 任一字段变化：生成新的三段式 `session_title`，例如 `关二爷·codebuddy·DS` → `关二爷·codebuddy·MM`，并返回 `recommended_mode="initial"`、`needs_state_summary=true`。
- 新会话派发前必须先写 State Summary；同名会话不得尝试修改模型或 harness。
- 429 是异步执行后事件，不由一次同步路由调用假装处理完成。完整闭环为：接收错误事件 → 记录分钟级冷却 → 失效缓存 → 写 State Summary → 增加 retry 并排除故障厂商 → 重新路由 → 新标题 `initial` 派发。

成功输出至少包含：

```json
{
  "status": "ok",
  "agent_id": "exec_codebuddy_ds",
  "model": "deepseek-v4.1-flash",
  "harness": "acp:codebuddy-ds",
  "vendor": "deepseek",
  "session_title": "关二爷·codebuddy·DS",
  "recommended_mode": "followup",
  "needs_state_summary": false,
  "vendor_check": "pass"
}
```

失败输出使用 `status:"no_available_route"` 和机器可读原因，不返回伪候选。

---

## 六、G0–G3 实施关卡与验证

### G0：接口、模型与证据验真

1. 验证 WorkBuddy `auth:getAccountUsage` 的纯 Python 可达性、鉴权与字段；桌面端关闭场景只能在不打断用户工作的受控条件下测试。不可达即确认 `unknown` 常态降级路径。
2. 验证 CodeBuddy GLM／HY4 的真实 ACP 调用和免费属性；可能产生积分的活体调用必须单独授权。
3. 实测 Kimi usages 响应并保存脱敏结构样例，不输出令牌；确认 5 小时、7 天和可选月度字段。
4. 只读核查 `exec_xai`、`exec_openai` 的部署配置、认证、额度和评审证据，以解决 Reviewer 双异厂商下的过渡期空池问题。
5. 核验 registry 新身份和校准证据；同时确认 `--brain agy` 的活体 `sys_*` 编排是否可用。
6. Gemini 在会员后补做 `agy models`、usage 和真实评审验收。Google 验真只阻塞 Google 通道，不阻塞其他已验证模块。

`[建议强度：中；只读核对、协议适配与证据整理] -> 验证：形成脱敏响应样例、支持矩阵和准入结论；未通过项保持禁用。`

### G1：生成器与已验证通道改造

只启用 G0 通过的通道，精简 Controller Prompt，接入 `compile_gate_prompt.py --auto-route`，并保持现有编译产物格式。

`[建议强度：高；修改现有生成器和调用入口] -> 验证：dry-run 成功、UTF-8 字节数低于预警线、现有生成器与 Prompt 测试通过；相同输入的 Prompt 逐字节一致。`

### G2：探针、路由及自动化测试

实现三个只读适配器、原子状态写入、完整降级顺序、双异厂商校验和 Sticky Session 状态机。测试至少覆盖：

- 常规 DS、前端 GLM、高危／连败升级 MM、免费 HY4。
- Google 未入池及会员后入池。
- Reviewer 同时避开 Executor 与丞相；无第三厂商时明确失败。
- `low`、`unknown`、`cooldown`、缓存过期和 `--exclude-vendor`。
- 同会话 `followup`、换模新标题 `initial`、State Summary 要求。
- 429 错误事件后的完整重路由闭环。
- 多进程同时写缓存／冷却时不丢更新、不损坏 JSON。
- **相同业务输入、不同实时额度或冷却时间戳时，子 Agent Prompt 正文逐字节一致；只有外层路由元信息允许变化。**

`[建议强度：高；核心状态机、协议兼容与并发写入] -> 验证：使用脱敏 fixture 跑项目现有测试及新增路由测试，全部通过后才允许部署。`

### G3：受控部署与真实派发验收

部署、写 Controller bundle、重启服务必须另行明确授权。使用真实 `sys_session_send` 验证：

1. 同模型会话续用，不发生同名换模。
2. DS 升级 MM 时先生成 State Summary，再以新标题 `initial` 开新会话。
3. Reviewer 同时异于 Executor 与丞相。
4. 通过受控模拟 429 错误事件验证冷却、缓存失效和重路由，再执行真实任务确认闭环，不必故意打爆真实额度。
5. WorkBuddy 不可用时保持 `unknown`，路由行为符合约定且不出现本地估算余额。

`[建议强度：高，并由独立高强度模型复核；真实调度链路] -> 验证：真实任务完成、会话绑定正确、元信息与派发一致、无未授权付费调用。`

当前只有 `kimi-code/kimi-for-coding` 可用，无法按关卡实际切换不同子 Agent 模型；以上强度作为执行与复核要求，由主控逐关验收。

---

## 七、最终验收标准与非目标

### 验收标准

- CodeBuddy 余额只来自 WorkBuddy 可信返回；不可用时为 `unknown`，不存在 JSONL 余额推算路径。
- Gemini 未通过会员后验真前不进入生产默认路由；GLM／HY4 未通过 ACP 验真前不进入路由表。
- 路由结果可重复、降级顺序固定、Reviewer 双异厂商、无路由时明确失败。
- 动态额度和路由结果不进入子 Agent Prompt，现有确定性测试保持通过。
- 换模、429、并发状态写入均有自动化验证；最终通过真实 `sys_session_send` 闭环，而不是只验证脚本可导入。

### 非目标

- 不做分模型 CodeBuddy 额度报表，不做本地月度消耗账本。
- 不自动刷新 Kimi 登录态，不记录令牌值。
- 不把私有 WorkBuddy IPC 当作稳定公开 API，不自动启动或关闭桌面端。
- 不在 G0 前写死 Neon／`hy4-free`，不通过放宽 vendor 约束来掩盖无可用 Reviewer。
- 不在本方案评审阶段改代码、写生产配置、重启服务或部署。
