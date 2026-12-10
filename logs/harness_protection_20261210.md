# 🛡️ 机器保护日报 · 2026-12-10（以 HARNESS 实践为准）

生成时间：2026-12-10 09:15 CST｜真源：STA-100 Harness V2.3.1（commit a331744，tag v2.3.1）
运行目录：`~/.local/share/sta100-harness`｜状态目录：`~/.local/state/sta100-harness`｜零模型调用

## 一、四条自动防线（全部实测 active）

| 防线 | 调度源 | 周期 | 判据 | 触发动作 |
|---|---|---|---|---|
| 元看门狗 selfcheck | `sta100-selfcheck.timer`（Persistent） | 10 min | 10 个关键 timer 活性 / 体检流水断流 / gateway 真实探活(127.0.0.1:18789) / 磁盘 / journal / 日志体积+截断 / suspend 痕迹 / cron+systemd 双跑 | critical → 写 selfcheck.ndjson → 交给 escalate；warn → 只入本地日志 |
| 停手上报 escalate | `sta100-escalate.timer`（Persistent，cron 那路 12-09 已删） | 5 min | health.ndjson + guard.ndjson 运行失败 + selfcheck.ndjson 异常 + gateway lane 超时 | **只报 critical** → 写停手标记 `jerry_stop_pending.json` + outbox 告警卡；warn 不打扰 |
| 健康巡检 healthcheck | `sta100-healthcheck.timer` | 15 min | 磁盘/内存/服务/错误流 | 写 health.ndjson + 必要时自修（白名单内） |
| 加速回话 fastpath | `sta100-fastpath.timer` | 15 min | 配额/环路熔断 | fastpath.ndjson；**fastpath 自身会话不再二次外迁**（防自我放大，12-09 熔断） |

外部补充（非 harness）：`sta100-guard` 插件（enabled，随 12-09 22:20 网关重启已加载）→ **子任务 spawn 预算闸 max 1500s / 硬上限 1700s**，工具连续失败熔断、空回复恢复、大工具输出归档。

## 二、当日实测（09:00 前后）

- `hctl check` → **FAIL=0 WARN=0**（PREFLIGHT PASS）；`hctl status` → ok，errors=0 empty=0 timeouts=0
- 元看门狗 20 项 **0 异常**（磁盘 101GB 可用 / 内存 5.5GB / journal 120MB）
- `agent_run_state.json`：main / agent / studio 三条 lane 全 ONLINE，fail_streak=0
- 运行失败史（guard.ndjson，kind=agent_end success=false）：12-06 **2** / 12-07 **5** / 12-08 **10** / 12-09 **9** / **12-10 至今 0**
  - 历史失败 durationMs 全落在 1,497,8xx–1,800,3xx = **撞 lane 预算被杀**（非服务故障、非崩溃）
- 停手标记：01:42 CST 曾为 pending critical（昨晚 01:17–01:37 的 1210 长活撞 1500s）→ 09:05 已 ack 解除（pending=false）

## 三、今日修掉的两个真问题（均已进 git）

1. **工作区 ↔ HARNESS 双份实现** → 工作区 4 个文件改薄壳（真源唯一）；顺带修掉工作区版 `verify_feishu_route.sh` **把 token 响应体写进日志**的凭据泄露风险；契约写入 `docs/WORKSPACE-INTEGRATION.md`。改薄壳后**不需要重启网关**（drop-in 路径不变）。
2. **元看门狗 T8 双跑检测误报** → 原逻辑全文匹配 crontab，把「cron 已移除」的**注释行**当调度；改为只扫生效行，生产复测 = ok（单一调度源）。HARNESS 全量 selftest **PASS=66 FAIL=0**。

## 四、已知缺口（待决策，不自行处理）

1. **私有库 `donaldwang6-dev/sta100-harness` 仍未建** → 过渡托管在主站仓分支 `jerry/sta100-harness`（a331744 + tag v2.3.1）。建库需 GitHub 账号页面操作或换发有效 PAT（本机 PAT 401 已失效，https 推送不可用，SSH 正常）。
2. **长活预算闸是「约定 + 插件」双保险**：插件只拦 spawn 工具调用的 timeout 参数，**主会话自己跑的长活**仍会撞 1800s lane 上限被 kill → 仍要求：> 3 分钟的活一律派子会话（`context:"isolated"` + lightContext，`timeoutSeconds/runTimeoutSeconds ≤ 1500`），且**落盘先于回报**。
3. **journal 120MB / 日志体积**：元看门狗会截断日志，但 journal 无自动轮转策略（>500MB 才 warn）。
4. **其他主机**：Friday/Ahmad/Felix/Hans/Leonardo/NANCY 未在本机 harness 覆盖范围内（无 SSH 别名），需 COOK 用同一口径逐台核。

## 五、今日实践动作记录（时间线）

- 08:58 接管理层指令（12-10 继续打法 / 昨晚改的并入 harness / harness git 到最新版本 / 以 harness 实践保护机器）
- 09:00 开工读停手标记 → 发现 pending critical → 先报现象/结论/卡点
- 09:01 工作区 4 文件薄壳化 → 薄壳链路 4 项实测通过
- 09:05 `harness_escalate.py --ack` 解除停手标记（pending=false）
- 09:05 T8 误报修复 → harness selftest PASS=66 FAIL=0
- 09:07 提交 a331744 + tag v2.3.1 → 推 `jerry/sta100-harness`，`git ls-remote` 双向校验
- 09:10 工作区记录提交 25ad9091 → 推 `jerry/workspace-reports`（https 推送失效，已改 SSH）
- 09:15 本日报落盘
