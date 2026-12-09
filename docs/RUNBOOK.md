# STA-100 运行手册（RUNBOOK）

给现场工程师用。目标：**5 分钟内判断故障层，10 分钟内做出第一个正确动作。**

---

## 1. 六十秒分诊

```bash
sudo hctl status      # 结论：ok / degraded / critical
sudo hctl health      # 立刻再测一次
sudo hctl logs 50     # 主服务最近日志
```

看三个地方就能定层：

| 看到什么 | 故障层 | 去哪一节 |
|---|---|---|
| `service_not_active` | 进程/服务 | §2 |
| `errors_5min` 高，日志里有 Traceback | 代码/工具 | §3 |
| `empty_reply_5min` 高，日志有 `without visible content` | 输出层 | §4 |
| `timeouts_5min` 高 | 网络/上游 | §5 |
| `disk_low` / `mem_low` | 资源 | §6 |
| `hctl check` 报基线 FAIL | 基线被改 | §7 |

判断口诀：**进程死 → 服务；有异常 → 工具；有流程没答案 → 输出；等不到就断 → 网络；算不动 → 资源；行为变了 → 基线。**

---

## 2. 服务不活 / 起不来

```bash
systemctl status openclaw --no-pager -l
journalctl -u openclaw -n 100 --no-pager
sudo /opt/sta100-harness/bin/preflight.sh
```

三种常见原因：

1. **预检拦截**（`PREFLIGHT BLOCKED`）→ 说明基线或配置或资源不过关，按提示修，不要绕过。
2. **端口占用 / 依赖未启** → `ss -lntp | grep <端口>`，检查依赖服务。
3. **配置改坏** → `python3 -c "import json;json.load(open('/opt/openclaw/openclaw.json'))"` 验证。

> 禁止：`systemctl start` 硬拉、注释掉 ExecStartPre、删预检脚本。带病上线比宕机更贵。

---

## 3. 工具报错 / 一直重试

```bash
sudo hctl logs 100 | grep -iE 'error|exception|timeout'
grep -c "attempt" /var/log/sta100-harness/healthcheck.out
```

判断错误类型：

- `401 / 403 / invalid api key` → **永久错误**，改配置，不要重试。
- `timeout / 429 / 502-504` → **临时错误**，可等冷却后重试一次。
- `invalid argument / not found` → 参数问题，改调用，重试无意义。

处置：修配置 → 重启 → 观察 10 分钟 `hctl report` 的 `errors_5min` 是否回落。

熔断已打开时（`circuit_open`），工具会在冷却期内快速失败，这是**预期行为**，不要当成新故障。

---

## 4. 有流程、没答案（空回复）

典型日志：`This reply completed without visible content`、`NO_REPLY`、只有工具调用没有正文。

```bash
# 1) 确认是不是输出层
sudo hctl logs 100 | grep -iE 'without visible|NO_REPLY|empty'

# 2) 用真实文本复现兜底逻辑
echo "" | python3 /opt/sta100-harness/lib/empty_reply_guard.py --lang zh

# 3) 看上下文是否已顶满
grep -o '"empty_reply_5min": [0-9]*' /var/lib/sta100-harness/health.json
```

处置顺序：
1. 降到 `compactAtContextRatio: 0.7`（默认已设），减少上下文顶满。
2. 降低单任务工具上限（`maxToolCallsPerTask` 6 → 4），避免跑完工具没预算写答案。
3. 若同一问题必现：把该问题加入回归用例，改 `AGENTS.md` 第 1 章，不要改 SOUL。

---

## 5. 超时 / 限流 / 网络

```bash
journalctl -u openclaw --since "-10min" | grep -iE 'timeout|429|503'
curl -sS -o /dev/null -w '%{http_code} %{time_total}\n' https://<上游域名>
ping -c 3 <上游域名>
```

处置：
- `toolTimeoutMs` 从 30000 提到 45000（只对跨境链路，本地不要提）。
- 配好模型 fallback，不要单模型裸奔。
- 确认出口 IP 未被限流、账号未欠费。
- 若是客户侧网络问题，出具诊断包说明，不要承诺"我们保证不断"。

---

## 6. 资源不足

```bash
df -h /; free -m; du -sh /var/log/sta100-harness /var/log/journal
```

处置：
- 清 `bundles/` 里旧诊断包（脚本只留 20 个，手工再清一次）。
- `journalctl --vacuum-size=200M`。
- 长期不足：加盘或调 `MIN_DISK_MB`（调阈值是掩盖，不是修复，需报备）。

---

## 7. 基线被改 / 不同设备表现不一致

> **2026-12-08 起本节作废**：harness 自带的基线锁（`baseline/` + `lib/baseline_check.py`）已退役并删除，
> 不再阻断启动。漂移改由 workspace 的 `scripts/baseline_drift_guard.py` 记录
> （`~/.openclaw/state/jerry_baseline_hashes.json` + `logs/baseline_drift.log` + `~/.openclaw/state/jerry_drift_pending.json`）。
> 处置：人工确认变更是否预期，预期则 `python3 ~/.openclaw/workspace/scripts/baseline_drift_guard.py --init` 重登基线。

```bash
sudo hctl check
python3 ~/.openclaw/workspace/scripts/baseline_drift_guard.py --dry-run
```

两种情形：

- **意外篡改**：从上游包恢复文件，不要重登基线。
- **确实要改**：改完 → 人工确认 → 重登基线 → 更新变更记录。

**红线**：为了单个客户临时放开某条规则，之后再 reseal——这会让你所有设备的"标准"失效。正确做法是客户定制版单独出一套基线包。

---

## 8. 何时回滚

出现以下任一情况，立即回滚到上一版基线，而不是继续调：

1. 同一问题在 3 台以上设备同时出现；
2. 修改后 `errors_5min` 反而上升；
3. 预检开始拦截原本能启动的服务；
4. 客户投诉集中在"答复变差"而不是"报错变多"。

回滚步骤：覆盖旧 `baseline/` → `hctl reseal` → 重启 → `hctl check` → `hctl report` 观察 30 分钟。

---

## 9. 日志与字段

| 文件 | 内容 | 用途 |
|---|---|---|
| `/var/lib/sta100-harness/health.json` | 最近一次结论 | 给客户/售后看现状 |
| `/var/log/sta100-harness/health.ndjson` | 每 15 分钟一条 | 趋势分析，`hctl report` 数据源 |
| `/var/log/sta100-harness/healthcheck.out` | 动作流水（重启/跳过） | 排查自愈是否误触发 |
| `/var/log/sta100-harness/bundles/` | 诊断包 | 远程支持取证 |

字段含义：`status`（ok/degraded/critical）、`reasons`（诱因列表）、`metrics`（15 分钟窗口计数与资源，字段名沿用 `5min` 后缀做兼容）、`action`（是否重启及原因）、`repair`（自动修理白名单命中结果）。

---

## 10. 升级前检查清单

- [ ] 新包 `hctl selftest` 在本机 FAIL=0
- [ ] 新包基线哈希与现网一致（除确需变更项）
- [ ] 备份现有 `baseline/` 与 `conf/harness.conf`
- [ ] 低峰时段执行
- [ ] 升级后 30 分钟内看一次 `hctl report`
