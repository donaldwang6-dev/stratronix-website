# STA-100 Harness V2.1 · 加速回话 + 任务处理（fastpath）落地报告

- 日期：2026-12-09 07:20–07:40（Asia/Shanghai）
- 落点：`/home/donald/.local/share/sta100-harness`（**运行版**，非素材副本）
- 约束遵守：0 模型调用 / 0 网络请求（唯一出站通道 `openclaw message send` 默认关闭）、未改 `openclaw.json`、未改模型/预算/cron、未重启 gateway、未向任何真实用户发消息、未出现个人真实姓名

## 1. 结论一句话

Harness 层新增了 `lib/fastpath.py`（零模型、零网络）+ `hctl fastpath probe|ack|route|watchdog|status`：把「用户等不到回应」从体感不可解释变成**有证据行可查、有秒回文案可发、有外迁方案可执行、有预警降级熔断可加固**，默认全部只读/只落盘，不改变现有行为；离线自测 **PASS=43 FAIL=0**（其中新增段 22 条断言），真机实跑五类命令均正常出结论。

## 2. 变更清单

| 文件 | 动作 | 一句话说明 |
|---|---|---|
| `lib/fastpath.py` | 新增（964 行 / 37.9 KB） | 四态探针 + 秒回 + 外迁方案 + 加固 + 汇总 + 静态自检，纯 python3 标准库 |
| `bin/hctl` | 改 | 新增 `fastpath <子命令>` 分发（与 `flywheel` 同风格）+ `--help` 同步 |
| `conf/harness.conf` | 改 | 新增 `FASTPATH_*` 配置段 16 项，全部有默认值，默认不改变现有行为 |
| `tests/selftest.sh` | 改 | 新增第 9 段共 22 条断言（离线 fixture 驱动的四态判定、证据行、ack 门禁、route 上限、watchdog 预警/降级/熔断、幂等、零姓名） |
| `docs/FASTPATH.md` | 新增 | 机制说明 / 判定线 / 命令用法 / 开关表 / 与既有机制的关系 / **已知边界 7 条** |
| `retired-20261209-fastpath/{hctl,harness.conf,selftest.sh}` | 新增备份 | 改前原件备份，可回滚 |
| `workspace/ERROR_PREVENTION.md` | 追加 | 新增一条十要素齐全的经验条目（**前 480 行 diff IDENTICAL，md5 一致**） |
| `workspace/logs/harness_v2.1_fastpath_report.md` | 新增 | 本报告 |

### 机制要点

- **四态判定**：`IDLE` / `WAITING_REPLY`（待回超 90s）/ `BUSY_LONG`（在飞超 180s）/ `STALLED`（最后一轮 aborted/error、用户明确报障、harness 台账记有运行失败）；优先级 `STALLED > BUSY_LONG > WAITING_REPLY > IDLE`；另出两个正交标记 `pending_user` / `inflight`（「在忙 + 待回」= 最该秒回的组合）。
- **证据强制**：每条判定都带 `{file, line, field, value}`，来源＝会话 transcript（只读尾部 512KB）+ `harness_escalation_state.json` + `session_rotate_pending.json`。
- **秒回门禁**：≤40 字且必含「收到 / 处理 / 预计 / 完成后回」四要素；同会话 300s 冷却 + 指纹去重；**默认只落 `ack_queue.jsonl`**；真发需「`--send` + `FASTPATH_ACK_SEND=true`」双重门；出站复用本机 `openclaw channels resolve`（校验目标）+ `openclaw message send`（发送），**未自建 HTTP 客户端**；外部进程调用 argv 白名单（只有 `openclaw` 可执行）；失败只记流水不抛栈。
- **route 只出方案**：isolated + lightContext + `timeoutSeconds/runTimeoutSeconds ≤ 1500` + 产物落盘路径 + 主会话只回摘要 + 并发长活建议 ≤3；**绝不自行派生子会话**。
- **watchdog 加固**：在飞 ≥（lane 上限 1800 − 预警提前 300）= 1500s 即预警；同一会话窗口内**不同事件行**计数的 lane 超时 ≥2 次即降级（后续长活只允许外迁）；同一判据连续 2 次无新增结论即熔断（只记流水不上报），判据消失后再出现重新计数。

## 3. 验证结果

### 3.1 编译与语法

```
python3 -m py_compile lib/fastpath.py      → OK
bash -n bin/hctl                            → OK
bash -n tests/selftest.sh                   → OK
python3 lib/fastpath.py selfcheck           → [fastpath] selfcheck: PASS
```

### 3.2 离线自测（`tests/selftest.sh`）

```
== 自测结果：PASS=43 FAIL=0 ==
```

新增段（22 条）全部 PASS，含：四态判定正确、每个判定都带证据行、ack 文案 ≤40 字且含四要素、`ack --dry-run` 不写盘、ack 默认落盘 `status=queued`、冷却去重、`--send` 开关关闭时拒绝且不落队列、出站 argv 白名单（`curl` 等非白名单命令返回 rc=126 被拦）、route 方案 `timeout ≤1500` + isolated + 产物路径、watchdog 预警 + 降级 + 熔断、状态/流水文件生成、probe 幂等、`hctl fastpath status` 可用、零个人真实姓名。

### 3.3 真机实跑（只读/只落盘，无真实发送）

**`hctl fastpath probe`（真实输出）**

```
[fastpath] 探针 2026-12-08T23:28:41Z（窗口 12h）
  分布: IDLE=3
  - 2a86e186-c3f [IDLE] 无待回消息，且无在飞长活
      证据 /home/donald/.openclaw/agents/main/sessions/2a86e186-c3f3-4fa0-a3f3-fdd74c6178c9.jsonl:27 last_user_ts=2026-12-08T23:20:47Z（距今 474s）
      证据 /home/donald/.openclaw/agents/main/sessions/2a86e186-c3f3-4fa0-a3f3-fdd74c6178c9.jsonl:136 last_assistant_stop=2026-12-08T23:28:34Z / stopReason=toolUse（距今 7s）
  - 017631ea-442 [IDLE] 无待回消息，且无在飞长活
  - 204e4020-2b9 [IDLE] 无待回消息，且无在飞长活
```

**`hctl fastpath status`（真实输出）**

```
[fastpath] 状态（2026-12-08T23:28:41Z）
  开关      : enabled=True ack_send=False
  会话分布  : IDLE=3（合计 3）
  待回需秒回: 无
  降级会话  : 无
  熔断      : 无
  ack 队列  : {}
```

**`hctl fastpath ack --dry-run`（真实输出，节选）**

```json
{
  "session_id": "2a86e186-c3f3-4fa0-a3f3-fdd74c6178c9",
  "state": "IDLE",
  "channel": "feishu",
  "text": "收到，正在处理，预计 10 分钟内完成，完成后回你结果。",
  "chars": 28,
  "max_chars": 40,
  "elements_ok": true,
  "fingerprint": "3af41b3fe2d9",
  "cooldown_sec": 300,
  "action": "dry-run：未写盘、未发送"
}
```

不带 `--session` 的 `ack --dry-run` 实跑输出：`[fastpath] 当前无「待回且超阈值」的私聊会话，无需秒回（未写盘）`（当前确实没有待回未复的私聊，判定正确）。

**`hctl fastpath route`（真实输出）**：`[fastpath] 长活外迁方案 0 条（只出方案，不派生子会话）`（当前无 BUSY_LONG/WAITING_REPLY 会话）。

**`hctl fastpath watchdog`（真实输出）**：`[fastpath] watchdog：预警 0 条 / 降级 0 条 / 熔断 无`，并按设计在 `~/.local/state/sta100-harness/fastpath/` 生成 `state.json` + `fastpath.ndjson`。

**离线夹具下的四态与加固**（夹具跑，供复核）：`IDLE / WAITING_REPLY / BUSY_LONG / STALLED` 四态判定全对；watchdog 第 1 轮输出 `! sess_warn 在飞 1600s，距上限 1800s 仅剩 200s`，第 2 轮输出 `↓ sess_lane 连续 lane 超时 2 次 ≥ FASTPATH_LANE_TIMEOUT_FAILS=2，该会话后续长活只允许外迁` + `⛔ 同一判据连续 2 次无新增结论 → 已熔断：只记流水，不再上报`。

## 4. 缺口与未做项（明说）

1. **真实出站发送未验证**：`FASTPATH_ACK_SEND` 默认 false，且禁止向真实用户发测试消息，因此真发只在离线自测里用假 runner 验证了**命令构造与失败不抛栈**，**未做过一次真实送达验证**。开开关前需人工确认目标 chat id 与文案口径。
2. **判定线是启发式不是因果**：`BUSY_LONG` 只说明「跑得久」，不等于「用户真的在等」；`WAITING_REPLY` 只说明「超过阈值没回」。阈值全在配置里，实测可调。
3. **全局信号可能挂错会话**：harness 运行失败台账是全局的，本模块按「时间区间与本会话活动重叠（±60s）且该会话不在飞」关联，多会话并发时仍存在误挂可能。
4. **卡死特征靠文本匹配**：只认明确表述（最后一轮 `aborted`/`error`、用户明确报障文本、台账失败），**工具调用失败本身不算卡死**（失败后重试是常态）；正文里引用过错误文案的会话不会因此被误判（已按 role 区分）。
5. **只读会话尾部 512KB**：更早的历史事件不参与判定；超大 transcript 更早的卡死痕迹看不到。
6. **群聊不秒回**：ack 默认只对私聊会话生效，群会话只探测不给秒回（避免群内刷屏），需要时得单独拍板口径。
7. **不解决「模型慢 / 配额满」**：本次实测真正的慢源是上游套餐额度被打满（当天仍 429、24h 额度 0% 剩余），本模块只解决「体感无回应」这一层，**不替代配额与兜底线路的处理**。
8. **harness 目录不是 git 仓库**：本次未在 harness 目录初始化 git（避免擅自改变部署形态），改前原件已备份到 `retired-20261209-fastpath/`；工作区两个文件（报告 + ERROR_PREVENTION.md 条目）已做本地提交，未推送远端、未打 tag。
9. **未接入定时器**：`watchdog` 目前靠人工/上层调用，未挂 systemd timer 或 cron（挂定时器属于改部署形态，需拍板）。

## 5. 待管理层拍板（可勾选清单）

- [ ] 是否允许秒回**真发**（`FASTPATH_ACK_SEND=true`）？允许的话还需定：发送频率上限、是否只对私聊、文案口径（当前模板：「收到，正在处理，预计 N 分钟内完成，完成后回你结果。」）
- [ ] 是否把 `watchdog` / `probe` 挂成定时任务（建议 15 分钟一次，零模型零网络）？
- [ ] 是否把 `route` 方案接进实际派发流程（当前只出方案，由上层会话决定是否派 isolated 子会话）？
- [ ] 判定阈值是否按体感调整（当前：待回 90s / 在忙 180s / 预警提前 300s / 降级 2 次 / 熔断 2 次 / 扫描窗口 12h）？
- [ ] 是否把「配额打满 → 自动接力」这条（真正影响响应速度的主因）与本机制配套上线？
- [ ] harness 运行版是否纳入 git 管理（当前非 git 仓库，仅有手工备份）？
