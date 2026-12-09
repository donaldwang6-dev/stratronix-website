# STA-100 Harness v2.3

Ubuntu 统一安装的**运行时护栏层**。目标不是让模型变聪明，而是让 STA-100 在任何情况下**都有一个可预期、可解释、可恢复的结果**——不再出现"报错、不能用、没答案、客户体验崩"。

适用：Ubuntu 20.04 / 22.04 / 24.04，systemd 环境，Python ≥ 3.8。全部脚本为 bash + python3，无外部依赖。

> **2026-12-10 变更（V2.3 · 停手上报 + 元看门狗并入本体）**
> 1. **停手上报** `lib/escalate.py` + `hctl escalate`：体检流水 → 发现异常 → 写上报件 + 打「停手标记」。**只报 `critical`**；`degraded`（上游慢/日志噪声）默认只进本地日志，不刷屏；`degraded` 连续 3 次（45 分钟）才升级上报一次，之后每再持续 4 次复报一次（防漏报）。阈值在 `conf/harness.conf` 的 `ESC_*`。
> 2. **元看门狗** `lib/selfcheck.py` + `hctl selfcheck`：**看门狗的看门狗**——体检 HARNESS 自己是否静默失效：timer 停摆 / 流水断流 / 服务假活（HTTP 真实探活）/ 磁盘 / journal 膨胀 / 日志无上限 / 合盖休眠 / cron+systemd 双跑。8 类检测 19 项，阈值在 `conf/harness.conf` 的 `SELFCHECK_*`。
> 3. **调度**：两者均为**用户级** systemd unit（需读用户 journal、写用户 home），与系统级体检单元分开：`bash bin/install-user-timers.sh`（`--dry-run` / `--remove`）。
> 4. **防合盖休眠** `bin/suspend_guard.sh`：笔记本合盖默认 suspend → 所有 user timer 停摆。`sudo bash bin/suspend_guard.sh` 装一次（幂等）；`hctl suspend-check` 看现状。
> 5. **统一配置读取** `lib/hconf.py`：所有模块的阈值走 `conf/harness.conf`，环境变量优先于配置文件；不执行 shell，无注入面。
> 6. **离线自测**扩到第 10 组门禁（16 项），`tests/selftest.sh` 从 PASS=49 增至 PASS=66；另有两套故障注入自测（`tests/test_escalate_policy.py` 6 项、`tests/test_selfcheck.py` 9 项）。
> 7. **飞书边缘路由** `ops/`：本机 /etc/hosts 钉死过期节点导致出站 403 时，把 `open.feishu.cn` 指向实测可用边缘 IP（探测失败自动回落系统解析），仅影响指定进程。
>
> **全部新增内容 0 模型调用**（纯 bash + python3 标准库），不消耗 TOKEN。

---

> **2026-12-08 变更（本机定制）**
> 1. **基线锁已退役**：`baseline/`（SOUL.md / AGENTS.md / openclaw.json 哈希锁）与 `lib/baseline_check.py` 已删除（备份包 `retired-20261208/harness-baseline-removed.tar.gz`）。权威基线改由 workspace 自有 `scripts/baseline_drift_guard.py` 维护，**只记录漂移、绝不阻断启动**。`hctl check` 不再因基线 FAIL。
> 2. **体检周期 5 分钟 → 15 分钟**（`OnUnitActiveSec=900`），观察窗口与阈值同比例放大。**轮询全程 0 模型调用（纯 bash + journalctl），不消耗任何 TOKEN。**
> 3. **新增自动修理** `lib/repair.py`：白名单动作（harness 自身日志、`~/.openclaw/logs` 老日志、用户 journal、`openclaw-gateway` 受控重启）。默认 `--dry-run`；日志 `log/repair.ndjson`；摘要 `~/.openclaw/state/harness_last_repair.json`；health.json 新增 `repair` 字段。
> 4. **新增飞轮学习机制（V2.0 核心）** `lib/flywheel.py` + `hctl flywheel`（record / lookup / promote / stats / capture）：把"同一个错误反复发生"变成"同一个错误最多发生一次"。事件层写 `workspace/memory/flywheel_events.jsonl`，正文层仍写权威册 `workspace/ERROR_PREVENTION.md`（**禁平行台账**）；已自动捕获 guard/repair/health/circuit 四路异常，并在 `bin/healthcheck.sh` 内自动接线。**全程 0 模型调用。** 详见 `docs/FLYWHEEL.md`。

---

## 1. 它到底解决你哪个问题

| 你的现象 | 根因层 | 这套 harness 做什么 |
|---|---|---|
| 弹"任务处理失败，请新开会话" | 运行时 / 上下文 / 工具 | 启动闸门 + 上下文阈值 + 空回复兜底，改成可继续的答复 |
| 没有答案、白屏、空回复 | 输出层 | `empty_reply_guard` 拦截空/静默/纯思考输出，补写一次，仍空则给兜底话术 |
| 老是报错 | 工具 / 网络 | 错误分级 + 最多一次重试 + 熔断，避免越错越打 |
| 越跑越慢、越跑越乱 | 上下文 | 70% 阈值预警 + 大结果落盘，只回摘要和引用 |
| 同一个问题不同设备表现不一样 | 基线不一致 | SHA256 基线清单，所有设备同一套规则，改了就报警 |
| 售后说不清、只能远程猜 | 取证缺失 | `hctl collect` 一键生成诊断包，环境/基线/健康/日志全在里面 |

**它不解决什么**：模型幻觉、上游服务宕机、客户网络断开、带宽不足、账号欠费。这些只能靠基础设施，harness 负责让它"坏得体面、坏得可查"。

---

## 2. 三分钟安装（单机）

```bash
# 解压
unzip sta100-harness-v2.0.zip -d /tmp/sta100
cd /tmp/sta100/sta100-harness-v2.0

# 预演（不改任何东西）
sudo ./install.sh --dry-run

# 正式安装
sudo ./install.sh
```

安装做的事：落文件到 `/opt/sta100-harness` → 生成基线哈希清单 → 注册 systemd（预检 + 每 15 分钟体检）→ 建 `/usr/local/bin/hctl` → 跑一次预检。

---

## 3. 批量统一安装（几十/几百台）

三种方式，任选一种，目标只有一个：**每台设备的基线哈希完全一致**。

**方式 A：内网 HTTP 分发**

```bash
# 一台机器做源站
python3 -m http.server 8080 --directory /srv/sta100

# 其他设备
curl -fsSL http://<内网IP>:8080/sta100-harness-v2.0.zip -o /tmp/h.zip
unzip -q /tmp/h.zip -d /tmp/sta100 && sudo /tmp/sta100/sta100-harness-v2.0/install.sh
```

**方式 B：Ansible**

```yaml
- hosts: sta100_fleet
  become: true
  tasks:
    - copy: { src: sta100-harness-v2.0.zip, dest: /tmp/h.zip }
    - shell: unzip -o /tmp/h.zip -d /tmp/sta100
    - command: /tmp/sta100/sta100-harness-v2.0/install.sh
    - command: /opt/sta100-harness/bin/preflight.sh
```

**方式 C：预装进出厂镜像**

```bash
sudo ./install.sh --no-systemd --prefix /opt/sta100-harness
# 镜像里保留文件，首启时执行：
/opt/sta100-harness/install.sh --no-systemd   # 仅重建哈希与权限
```

**分发后验收（必做）**：

```bash
# 每台跑一次，输出应完全一致
sha256sum /opt/sta100-harness/baseline/SOUL.md \
          /opt/sta100-harness/baseline/AGENTS.md \
          /opt/sta100-harness/baseline/openclaw.json

# 或直接
sudo hctl check | grep -E 'PASS|FAIL'
```

---

## 4. 把闸门接到主服务上（关键一步，不做等于只装了个体检工具）

默认安装**不会**动你的主服务。要让"基线被改就不许启动"，加一个 drop-in：

```bash
SVC=openclaw   # 改成你的服务名
sudo mkdir -p /etc/systemd/system/${SVC}.service.d
sudo tee /etc/systemd/system/${SVC}.service.d/10-sta100-preflight.conf >/dev/null <<'EOF'
[Service]
ExecStartPre=/opt/sta100-harness/bin/preflight.sh
ExecStartPost=-/bin/sh -c '/opt/sta100-harness/bin/healthcheck.sh >/dev/null 2>&1 || true'
EOF
sudo systemctl daemon-reload
sudo systemctl restart ${SVC}
```

效果：基线哈希不对、JSON 损坏、磁盘/内存低于阈值 → 服务**拒绝启动**，而不是带着病对客户服务。

---

## 5. 日常命令

```bash
sudo hctl status     # 最近一次结论：ok / degraded / critical
sudo hctl health     # 立刻体检一次（含有限自愈）
sudo hctl report     # 最近 24 小时健康分布与主要诱因
sudo hctl logs 100   # 主服务最近 100 行
sudo hctl collect    # 生成诊断包，发售后
sudo hctl selftest   # 离线自测，验证护栏本身没坏
sudo hctl reseal     # 基线确实要改时，重新登记哈希（需输入 YES）

# 飞轮学习机制（V2.0 · 0 模型调用）
hctl flywheel lookup "harness 自愈"        # 开工前查经验（≤1500 字精简清单）
hctl flywheel record --from-json ev.json   # 记一条经验（事件层流水）
hctl flywheel stats                        # 复发次数 / 待复盘 / 归档建议
hctl flywheel promote FW-xxxx               # 生成规则层草稿（人工确认后才落盘）
hctl flywheel capture --dry-run             # 自动捕获四路异常（guard/repair/health/circuit）

# 停手上报 + 元看门狗（V2.3 · 0 模型调用）
hctl escalate --dry-run        # 巡检异常（只报 critical；degraded 只入本地日志）
hctl escalate --ack            # 已人工确认 → 解除停手标记
hctl selfcheck --dry-run       # 自检 HARNESS 自身是否静默失效（8 类检测）
hctl selfcheck --json          # 机器可读输出
hctl suspend-check             # 看合盖休眠设置现状（安装：sudo bash bin/suspend_guard.sh）
```

---

## 6. 自愈的边界（必须知道）

- 只在 `critical` 时重启，**冷却 600 秒、每小时最多 3 次**，防止重启风暴。
- 服务名不存在、systemd 未运行时，不重启，只记录。
- 重启不是修复，只是止血。连续触发要看 `hctl report` 的诱因，回到 RUNBOOK 定位根因。

---

## 7. 验收标准

| 项 | 标准 |
|---|---|
| 安装 | `install.sh` 无报错，`hctl version` 正常 |
| 基线 | 基线锁已退役；漂移只记录不阻断（`hctl check` FAIL=0） |
| 自测 | `hctl selftest` FAIL=0 |
| 闸门 | 预检只报不阻断；合法更新不再被哈希锁拦停 |
| 体检 | `hctl health` 生成 health.json，`hctl status` 可读 |
| 飞轮 | `hctl flywheel lookup "<关键词>"` 命中既有条目且 ≤1500 字；`hctl flywheel stats` 可读 |
| 取证 | `hctl collect` 生成 tar.gz，内含 baseline.check.txt |
| 恢复 | 执行 `hctl reseal` 后，服务可正常启动 |

---

## 8. 目录说明

```
sta100-harness-v2.3/
├── install.sh / uninstall.sh     安装与卸载
├── conf/harness.conf             全部阈值与策略（唯一要按客户调的文件）
│   └── git.local.conf            本机 git 远端（gitignore，不随包外发）
├── bin/  preflight.sh healthcheck.sh collect.sh hctl
│        install-user-timers.sh   装用户级单元（escalate / selfcheck）
│        suspend_guard.sh         防合盖休眠（需 sudo 一次）
│        repo-migrate.sh          迁移到独立仓库
├── lib/  context_guard.py tool_gateway.py empty_reply_guard.py repair.py flywheel.py
│        fastpath.py quota_relay.py threshold_evidence.py
│        escalate.py               停手上报（V2.3）
│        selfcheck.py              元看门狗（V2.3）
│        hconf.py                  统一配置读取（V2.3）
├── ops/   飞书边缘路由与验证（按需）
├── systemd/   预检 + 定时体检单元模板（+ escalate / selfcheck 用户级模板）
├── tests/  selftest.sh
│           test_escalate_policy.py / test_selfcheck.py   离线故障注入自测
└── docs/  README.md RUNBOOK.md AFTERSALES.md FLYWHEEL.md FASTPATH.md
```

---

## 9. 版本与升级

- 升级：覆盖文件后 `sudo install.sh`（保留 manifest 与状态），再 `hctl check`。
- 基线要改：改 `baseline/` 里文件 → `sudo hctl reseal` → 重启主服务 → 记录变更原因。
- 回滚：把上一版 `baseline/` 覆盖回去 → `hctl reseal` → 重启。

---

## 10. 边界声明（写进交付文档）

> 本套件为运行时护栏，保障行为可预期、故障可定位、状态可恢复；不承诺模型输出绝对正确，不替代上游模型服务与网络基础设施的稳定性责任。
