# 飞轮学习机制（STA-100 Harness V2.0）

> 规格依据：`company/rules/FLYWHEEL_MECHANISM_v1.0_SPEC.md`
> 引擎：`lib/flywheel.py`（纯 python3 标准库，**0 模型调用、0 网络请求**）
> 命令入口：`hctl flywheel record | lookup | promote | stats | capture`

## 0. 一句话

把「同一个错误反复发生」变成「同一个错误最多发生一次」：
错误发生 → 自动捕获 → 归因 → 最小修正 → 预防规则（带适用条件）→ 回写权威经验层 → 下次开工前先查 → 命中即复用已验证方案 / 禁止重犯。

## 1. 分层（禁平行台账）

| 层 | 落点 | 谁写 |
|---|---|---|
| 经验层（条目正文） | `workspace/ERROR_PREVENTION.md` | 人 / 模型（人工归因后回写） |
| 事件层（原始流水） | `workspace/memory/flywheel_events.jsonl` | 飞轮引擎（自动捕获 + 手工 record） |
| 规则层（已升级条款） | `workspace/company/rules/*_LOCKED.md` | **管理层锁定**（`promote` 只出草稿，人工确认后才落） |
| 决策 / 流程层 | `workspace/DECISION_HISTORY.md`、`workspace/VERIFIED_WORKFLOWS.md` | 人工 |
| 引擎（代码） | harness `lib/flywheel.py` + `hctl flywheel` | V2.0 新增 |

> harness 侧**只做引擎与自动捕获**，不另立经验台账。
> 已有 `workspace/bin/pi_context.py`（开工前查经验）是本机制的上游组件，**复用不重写**。

## 2. 条目十要素（缺一不可）

```
ts, task_type, env, symptom, root_cause, minimal_fix,
prevention_rule, scope_conditions, anti_rigidity, verification_status
```

- `verification_status` ∈ `未验证 / 已验证 / 已升级为铁律 / 已归档`
- `anti_rigidity` = 该规则**不适用**的场景（防僵化，防一次错误被升级成永久全量禁令）
- 自动捕获条目：`verification_status=未验证`，`root_cause` 留空待补（未归因不算闭环）

## 3. 三要素判定线（沿用累积式智能硬闸）

**任务类型 + 环境条件 + 失败机制**三要素全同 = 重复错误 → **禁止重犯**，必须先跑既有 guard；
任一不同 = 合理新尝试 → 允许做，但必须在完工回写里写明与前例的**差异点**。

一次错误**不得**升级为永久全量禁令，除非已升级为铁律 + 落地守卫，并在条目里写明适用条件。

## 4. 命令

### 4.1 `hctl flywheel record` —— 记一条经验

```bash
# 手工记一条（十要素）
hctl flywheel record \
  --task-type "上游调用（模型/工具）" \
  --env "本机 OpenClaw 网关" \
  --symptom "一次上游调用挂到 30 分钟超时，单轮累计注入约 919 万 token" \
  --root-cause "超时窗口过长 + 失败后整份重灌上下文" \
  --minimal-fix "开工先跑 python3 scripts/guard_token_burn.py；失败一律降级续跑" \
  --prevention-rule "上游慢/挂起/超时类任务开工前必跑 burn guard；超阈即停手上报" \
  --scope-conditions "任务类型＝上游调用｜环境＝本机网关｜失败机制＝超时挂起 + 上下文重灌" \
  --anti-rigidity "不是永久禁止长任务：确需长跑改脚本化 + 分段落盘" \
  --verification-status "已验证"

# 供自动捕获 / 批量回填调用（JSON 文件或 stdin）
hctl flywheel record --from-json /tmp/events.json
echo '{"task_type":"...","symptom":"..."}' | hctl flywheel record --from-json -

# 只看会写什么，不落盘
hctl flywheel record --dry-run --from-json /tmp/events.json
```

- 事件层落 `workspace/memory/flywheel_events.jsonl`（每行一条 JSON）。
- 同内容重复记录 → `recurrence` 自动累加（= 复发次数）。
- **正文仍需人工回写 `ERROR_PREVENTION.md`**（引擎不自动改权威册）。

### 4.2 `hctl flywheel lookup "<关键词>"` —— 开工前查经验

```bash
hctl flywheel lookup "harness 自愈"
```

- 检索**权威经验层** `ERROR_PREVENTION.md` + **事件层** `flywheel_events.jsonl`；
- 只输出相关条目（不重读全量记忆）；
- 每条只给六要素：**事件 / 根因 / 最小修正 / 预防规则 / 适用条件 / 验证状态**；
- 硬上限 **≤1500 字**（`--max-chars` 可调，但 SPEC 上限 1500）。

### 4.3 `hctl flywheel promote <id>` —— 升级为规则层（**人工确认后才落盘**）

```bash
hctl flywheel promote FW-20261208-cb643e95
```

- 只生成 `*_LOCKED.md` **草稿**到暂存目录 `~/.local/state/sta100-harness/flywheel_drafts/`；
- **引擎绝不自动写 `workspace/company/rules/`**；
- 人工复核后再手动 `mv` 落盘（草稿里已写好落盘命令）。

### 4.4 `hctl flywheel stats` —— 复发 / 待复盘 / 归档建议

```bash
hctl flywheel stats
```

- 复发次数：按「任务类型 + 抹掉数字后的事件现象」分组统计；
- 待复盘：`未验证` 且已满 **7 天** 的条目；
- 归档建议：已验证且连续 **90 天**未复现（**只建议，不自动删、不自动归档**）。

### 4.5 `hctl flywheel capture` —— 自动捕获（无需人工）

```bash
hctl flywheel capture            # 真实写入事件层
hctl flywheel capture --dry-run  # 只打印将写入什么
```

四个来源（只读，绝不修改源文件）：

| 来源 | 触发条件 | 生成的条目 |
|---|---|---|
| `log/guard.ndjson` | `success=false` | harness 守卫事件失败 |
| `log/repair.ndjson` | 结果含 FAIL / ERROR / DEFER / TIMEOUT | 自动修理未成功（含 deferred） |
| `log/health.ndjson` | `status ∈ {degraded, critical}` | 健康异常窗口 |
| `circuit.json` | `fail_count ≥ 3` 或已开闸 | 工具熔断触发 |

- 去重键：**ts + 事件指纹**（同一事件绝不重复入库）。
- 自动条目一律 `verification_status=未验证`，`root_cause` 留空 → **需人工归因才算闭环**。
- 已在 `bin/healthcheck.sh` 内自动接线（每 15 分钟一次，零模型调用）。

## 5. 与 `pi_context.py` 的接线（双向）

1. **飞轮 → pi_context**：`workspace/bin/pi_context.py` 的检索源已加入
   `workspace/memory/flywheel_events.jsonl`，飞轮事件可被开工前检索直接命中。
2. **pi_context → 飞轮**：`pi_context.py` 每次检索会**追加一段** `[pi_context · 飞轮经验]`，
   内容来自 `hctl flywheel lookup`（0 模型调用）；原有输出结构不变，只是多一段。
3. 飞轮引擎路径可用环境变量 `FLYWHEEL_LIB` 覆盖（默认取运行版 harness 的 `lib/flywheel.py`）。

## 6. 怎么写一条**好**条目

1. **先查再写**：开工前 `python3 bin/pi_context.py "<关键词>"` + `hctl flywheel lookup "<关键词>"`；
   有同条件前科 → 直接复用已验证方案；无 → 允许试，但完工必须回写。
2. **事件写事实，不写情绪**：时间 + 现象 + 可核对的数字/路径，不写「很严重」。
3. **根因要能落到机制**：写「哪个判断错了 / 哪个闸没设 / 哪段代码没写」，不写「粗心」。
4. **最小修正**：不重建架构的最小改动；能靠脚本化解决的，不靠人盯。
5. **预防规则要可判定**：必须写清「**在哪执行**」「**什么条件触发**」，能落成纯代码守卫的优先落守卫。
6. **适用条件写三要素**：任务类型 + 环境条件 + 失败机制（便于下次做「同条件」判定）。
7. **反僵化说明**：写明什么情况下本条**不适用**（防止一次错误升级成永久全量禁令）。
8. **验证状态如实写**：没实测就写「未验证」，禁冒充已保存的永久规则。
9. **已有条目不重写**：同根因已存在 → 追加「复发次数 + 新证据」或引用既有条目。
10. **不写敏感数据**：禁在飞轮条目里写入底价 / 成本 / 客户敏感数据（沿用财务资料禁入库规则）。

## 7. 禁止事项

- 禁把未归因的错误直接写成「永久禁令」。
- 禁在 harness 里另建第二份经验台账。
- 禁 `lookup` 输出超过 1500 字。
- 禁 `promote` 自动落 `company/rules/`（必须人工确认）。
- 禁在条目里出现个人真实姓名；决策方一律写「管理层」。

## 8. 边界声明

本机制是**运行时护栏 + 经验闭环**，不承诺模型输出绝对正确；它只保证：
同一个错误能被记录、能被检索、能在下次开工前被看见。规则正文仍由管理层锁定。
