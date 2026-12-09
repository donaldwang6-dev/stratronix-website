# 加速回话 + 任务处理（STA-100 Harness V2.1）

> 引擎：`lib/fastpath.py`（纯 python3 标准库，**0 模型调用、0 网络请求**）
> 命令入口：`hctl fastpath probe | ack | route | watchdog | status`
> 配置：`conf/harness.conf` 的 `FASTPATH_*` 段（全部有默认值，默认**不改变现有行为**）

## 0. 一句话

把「用户发了消息却等不到回应」这件事从**体感不可解释**变成**有据可查、有方案可执行**：
探针判定每个会话当前是 空闲 / 在忙 / 待回 / 卡死（每个判定都带证据行）→ 秒回文案先给确认（带冷却防刷屏，默认只落盘不发送）→ 超过 3 分钟的活给出外迁方案（只出方案，不代替派发）→ watchdog 在撞上限前预警、连续超时降级、同一判据两次无新增结论就熔断。

## 1. 四态判定线（判定依据全部来自本地文件，零模型）

| 状态 | 判定条件 | 含义 |
|---|---|---|
| `IDLE` | 无待回消息，且无在飞长活（或均未超阈值） | 正常 |
| `WAITING_REPLY` | 用户最后一条消息之后无 assistant 回复，且已超 `FASTPATH_WAIT_REPLY_SEC`（默认 90s） | 该回没回 |
| `BUSY_LONG` | 存在在飞运行（`stopReason=toolUse`）且已超 `FASTPATH_BUSY_LONG_SEC`（默认 180s） | 活得久，主会话被占 |
| `STALLED` | 命中卡死特征（最后一轮 `aborted`/`error`、用户明确报障、harness 台账记有运行失败） | 卡死 |

判定优先级：`STALLED > BUSY_LONG > WAITING_REPLY > IDLE`。
同时输出两个正交标记：`pending_user`（有未被回复的用户消息）、`inflight`（有在飞运行）——「在忙 + 待回」同时成立是最需要秒回的组合。

### 证据行（禁只给结论）

每条判定都带 `evidence` 列表，元素为 `{file, line, field, value}`：

```
证据 /…/sessions/2a86e186….jsonl:100 last_assistant_stop=2026-12-08T23:25:18Z / stopReason=toolUse（距今 3s）
证据 /…/state/harness_escalation_state.json:0 harness_run_failed=2026-12-08T23:20:45Z（agent_run_failed，与本会话活动区间重叠）
```

证据来源（全部只读本地文件）：
1. `~/.openclaw/agents/*/sessions/*.jsonl`（会话 transcript，排除 `*.trajectory.jsonl`）
2. `~/.openclaw/state/harness_escalation_state.json`（全局：运行失败 / lane 超时疑似）
3. `~/.openclaw/state/session_rotate_pending.json`（全局：超限已轮转的会话）

## 2. 命令

### 2.1 `hctl fastpath probe` —— 状态探针（只读，不写盘）

```bash
hctl fastpath probe            # 人读格式（分布 + 每会话判定 + 证据行）
hctl fastpath probe --json     # 机器格式
hctl fastpath probe --agents-root <dir> --now <epoch>   # 离线夹具 / 固定时间（自测用）
```

### 2.2 `hctl fastpath ack` —— 秒回文案

```bash
# 默认行为：只落盘到 ack_queue.jsonl，不发送
hctl fastpath ack --session <会话id>

# 只看不写（dry-run）
hctl fastpath ack --session <会话id> --dry-run

# 真发（需两个条件同时满足：--send 且 FASTPATH_ACK_SEND=true）
FASTPATH_ACK_SEND=true hctl fastpath ack --session <会话id> --target <chat_id> --send
```

文案规则：≤ `FASTPATH_ACK_MAX_CHARS`（默认 40）字，且**必须**含四要素：`收到` / `处理` / `预计` / `完成后回`。
示例：`收到，处理中，预计 10 分钟，完成后回。`

冷却去重：同一会话在 `FASTPATH_ACK_COOLDOWN_SEC`（默认 300s）内只发一次，超出则跳过并明确说明。

**出站通道**：复用本机 OpenClaw 既有 CLI，**不自建飞书 HTTP 客户端**：
- 目标可解析性校验：`openclaw channels resolve --channel <ch> --kind auto --json <target>`
- 发送：`openclaw message send --channel <ch> --target <target> --message <text> --json`

`--send` 分支的失败处理：命令输出回写流水（`fastpath.ndjson`），失败**只记流水、不抛栈**，退出码非 0 表示未送达。
外部进程调用有 argv 白名单：只有 `openclaw` 允许执行（静态自检强制）。

### 2.3 `hctl fastpath route` —— 长活外迁方案器（只出方案）

对 `BUSY_LONG` / `WAITING_REPLY` 的会话输出迁移方案：

```json
{
  "action": "spawn_isolated_subagent",
  "context": "isolated",
  "lightContext": true,
  "timeoutSeconds": 1500,
  "runTimeoutSeconds": 1500,
  "artifact_path": "<ARTIFACT_DIR>/<会话id>/<时间戳>.md",
  "main_session_reply": "只回摘要 + 产物路径，不在主会话内跑长活"
}
```

**本模块绝不派生子会话**（禁嵌套派生 + 禁 fork），实际派发由上层会话决定。

### 2.4 `hctl fastpath watchdog` —— 加固

1. **撞上限前预警**：在飞运行 ≥ `FASTPATH_LANE_LIMIT_SEC - FASTPATH_WARN_BEFORE_SEC`（默认 1800−300 = 1500s）即告警。
2. **连续超时降级**：同一会话累计 lane 超时 ≥ `FASTPATH_LANE_TIMEOUT_FAILS`（默认 2）→ 标记该会话**后续长活只允许外迁**。
3. **熔断**：同一判据连续 `FASTPATH_CIRCUIT_FAILS`（默认 2）次**无新增结论** → 停手，只记流水、不再上报。

### 2.5 `hctl fastpath status` —— 汇总

开关状态 / 四态分布 / 需秒回会话 / 降级会话 / 熔断态 / ack 队列统计。

## 3. 落点

| 内容 | 路径 |
|---|---|
| 状态 | `~/.local/state/sta100-harness/fastpath/state.json` |
| 流水 | `~/.local/state/sta100-harness/fastpath/fastpath.ndjson` |
| ack 待发队列 | `~/.local/state/sta100-harness/fastpath/ack_queue.jsonl` |

`FASTPATH_STATE_DIR` 环境变量可覆盖（离线自测用）。

## 4. 开关（怎么开 / 怎么关）

| 开关 | 默认 | 作用 |
|---|---|---|
| `FASTPATH_ENABLED` | `true` | 总开关；关闭后所有子命令只打印提示、不写盘 |
| `FASTPATH_ACK_SEND` | **`false`** | 秒回真发开关；默认只落盘 |
| `FASTPATH_ACK_COOLDOWN_SEC` | `300` | 同会话秒回冷却 |
| `FASTPATH_ACK_MAX_CHARS` | `40` | 秒回文案字数上限 |
| `FASTPATH_ACK_ETA_MIN` | `10` | 秒回文案里的「预计多久」 |
| `FASTPATH_WAIT_REPLY_SEC` | `90` | 待回判定线 |
| `FASTPATH_BUSY_LONG_SEC` | `180` | 在忙长活判定线 |
| `FASTPATH_WARN_BEFORE_SEC` | `300` | 撞上限前预警提前量 |
| `FASTPATH_LANE_TIMEOUT_FAILS` | `2` | 连续超时降级阈值 |
| `FASTPATH_MAX_PARALLEL_HINT` | `3` | 同时在飞长活建议上限 |
| `FASTPATH_CIRCUIT_FAILS` | `2` | 熔断阈值 |
| `FASTPATH_SCAN_WINDOW_HOURS` | `12` | 探针扫描窗口 |
| `FASTPATH_STALL_WINDOW_SEC` | `1800` | 卡死特征回溯窗口 |
| `FASTPATH_LANE_LIMIT_SEC` | `1800` | lane 硬上限（与会话上限对齐） |
| `FASTPATH_SUBAGENT_TIMEOUT_SEC` | `1500` | 外迁子会话超时上限（硬上限 1500） |

## 5. 与既有机制的关系（禁平行台账）

- 本模块**只做探针 / 方案 / 预警**，不复制已有台账：健康结论仍在 `health.json` / `health.ndjson`，运行失败台账仍在 `harness_escalation_state.json`，自愈仍在 `lib/repair.py`，经验正文仍在 `workspace/ERROR_PREVENTION.md`。
- 秒回文案**不入经验层**，只进 `ack_queue.jsonl`（出站队列）。
- 探针结论与 watchdog 流水进 `fastpath.ndjson`（本机制自己的流水），与 `guard.ndjson` / `health.ndjson` 不混用。

## 6. 已知边界（明说，不吹）

1. **判定线是启发式**，不是因果判定：`BUSY_LONG` 只说明「跑得久」，不保证「用户真的在等」；`WAITING_REPLY` 只说明「超过阈值没回」。
2. **全局信号会误挂**：harness 台账里的运行失败按「时间区间与本会话活动重叠」关联到会话，同时在跑多个会话时可能挂错，故关联窗口收紧到 ±60s 且排除在飞会话。
3. **卡死特征靠文本匹配**：只认明确表述（`aborted`/`error`/用户明确报障/harness 台账失败），工具调用失败本身**不算**卡死（失败后重试是常态）。
4. **不读历史全量**：只读会话文件尾部 512KB（`TAIL_BYTES`），更早的事件不参与判定。
5. **ack 不保证送达**：`--send` 只负责调 CLI 并回写结果，投递确认不在本模块。
6. **秒回是兜底不是方案**：真正减少等待时间靠「长活外迁」，本模块只提供判定与方案。
7. **默认关闭出站**：`FASTPATH_ACK_SEND=false` 时，`ack` 只落盘，不会向任何真实用户发消息。
