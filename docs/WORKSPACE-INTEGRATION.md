# WORKSPACE-INTEGRATION.md · 工作区与 HARNESS 的分工契约（2026-12-10）

## 一句话
**HARNESS 是唯一事实源（single source of truth）；工作区只保留「薄壳入口」，不承载逻辑。**

## 为什么
2026-12-09 晚（22:14–23:19）在工作区新建的 `scripts/feishu_edge_route.cjs` /
`scripts/verify_feishu_route.sh` / `scripts/test_harness_*.py` 等，与本 HARNESS 内的实现重复，
形成两份实现（禁平行台账 / 禁双份事实源）。其中工作区版 `verify_feishu_route.sh`
还会把飞书 token 响应体前 40 字节写进日志（凭据入日志），HARNESS 版已修掉。

## 现状（2026-12-10 实测）
| 工作区入口（薄壳） | HARNESS 真源 |
|---|---|
| `scripts/harness_escalate.py` | `lib/escalate.py`（停手上报） |
| `scripts/harness_selfcheck.py` | `lib/selfcheck.py`（元看门狗） |
| `scripts/harness_suspend_guard.sh` | `bin/suspend_guard.sh`（防合盖休眠） |
| `scripts/feishu_edge_route.cjs` | `ops/feishu_edge_route.cjs`（飞书出站域名级路由） |
| `scripts/verify_feishu_route.sh` | `ops/verify_feishu_route.sh`（路由自检） |
| `scripts/test_harness_selfcheck.py` | `tests/test_selfcheck.py` |
| `scripts/test_harness_escalate_policy.py` | `tests/test_escalate_policy.py` |

薄壳行为：定位 `$HARNESS_HOME`（默认 `~/.local/share/sta100-harness`）→ 找不到即退出码 3 →
否则 `exec`/`runpy`/`require` 到真源；**零逻辑、零副本**。

## 为什么保留薄壳而不是删掉
- `~/.config/systemd/user/openclaw-gateway.service.d/20-feishu-edge-route.conf` 的
  `NODE_OPTIONS=--require .../scripts/feishu_edge_route.cjs` 指向工作区路径；
  薄壳可让「改真源 = 改实现」而**不改网关启动方式**，无需重启网关。
- AGENTS.md 开工硬闸、systemd 旧单元、人工执行脚本都引用这些历史路径。

## 变更纪律（LOCKED）
1. 任何 HARNESS 能力**先落 HARNESS**（git 化 + 自测），再在工作区挂薄壳。
2. 薄壳**禁止**出现业务判断、阈值、路径硬编码副本；真源缺失必须**直接失败**（exit 3），不得静默 fallback 到副本。
3. 改 HARNESS 实现后，**只跑一次**薄壳自检（4 条：`node --require` / `bash verify` / 2 个 pytest 自测），
   确认薄壳链路仍然通；不重复整批重测。
4. 凭据、token、appSecret 一律**不进日志**（HARNESS 版 verify 已按此实现）。

## 自检命令（0 模型调用）
```bash
node --require ./scripts/feishu_edge_route.cjs -e "require('dns').lookup('open.feishu.cn',(e,a)=>console.log(a))"
bash scripts/verify_feishu_route.sh
python3 scripts/test_harness_selfcheck.py
python3 scripts/test_harness_escalate_policy.py
```
