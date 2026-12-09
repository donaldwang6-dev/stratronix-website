# DECISION_HISTORY · 重大决策记录（决策层）

> **定位**：第 3 层（决策层）。记录**已生效的关键决策**及其依据与影响范围，避免同一决策被反复讨论、反复推翻。
> **规则正文**：域规则见 `company/rules/*_LOCKED.md`；铁律见 `MEMORY.md`；事件根因见 `ERROR_PREVENTION.md`。
> **改决策需授权**：本册任一决策的推翻/放宽 → 管理层书面授权 + 在此追加新版本行，**不得直接改旧行**（保留历史可追溯）。

| ID | 日期 | 决策 | 依据 / 来源 | 影响范围 | 状态 |
|---|---|---|---|---|---|
| DEC-001 | 2026-11-13 | 销售唯一考核口径＝样品发送量 / 客户样品单数 / 大货订单数 | 销售宪法 V2.1 | 全销售口径 | LOCKED |
| DEC-002 | 2026-11-14 | 销售产出必须进 CRM（唯一 CRM＝内网 192.168.1.184:7777），旧 CRM 停用 | 铁律 166/167/176 | 线索到订单全链 | LOCKED |
| DEC-003 | 2026-11-15 | 全球客户检索区域不设限（AI 实证/真实人名/禁通用箱/B2B 等质量闸门一律不放宽） | 管理层书面授权 | 客户开发 | LOCKED |
| DEC-004 | 2026-10-26 | 主站默认不可改动，逐次授权制（不接受推定/沉默/紧急豁免） | 铁律 164 | 主站仓库与生产 | LOCKED |
| DEC-005 | 持续 | 报价权归管理层；底价/成本/报价不出站 | 铁律 169/171 | 一切对外沟通 | LOCKED |
| DEC-006 | 2026-11-13 | 产出物一律公司主体，禁个人真实姓名 + 主体分离 | 铁律 173 | 全部产出 | LOCKED |
| DEC-007 | 2026-11-23 | Token 预算闸：24h 滚动窗口，日预算 $12 / 预警 $8，**只报不杀**；恢复只认人工 | 铁律 187/191 | 本机所有自动化 | LOCKED |
| DEC-008 | 2026-11-23 | 派活全面关闭（不改为自动跑）：111 个 cron 全禁用、CLI 模型派发额度 0、需模型判断的任务停放待人工 | 铁律 189 | 自动化体系 | LOCKED |
| DEC-009 | 2026-11-24 | 禁 `context:"fork"` 与嵌套派生；派生深度上限 1；重复取数一律纯代码 | 铁律 190/191 | 所有派活 | LOCKED |
| DEC-010 | 2026-11-24 | 交互会话重灌上下文为永久禁止；空闲自动轮转 + 会话治理超阈写交接单 | 铁律 192 | 会话体系 | LOCKED |
| DEC-011 | 2026-11-24 | 回复只给核心答案（禁客套/过程自述/衍生提问/空字段），回复前跑噪音守卫 | 铁律 193（宪法 v1.3 §8.5–8.7） | 所有对外回复 | LOCKED |
| DEC-012 | 2026-11-24 | 核心宪法发布为 `AGENT_CONSTITUTION.md`，并增补 PROGRESSIVE INTELLIGENCE 累积式智能进化机制（含反僵化判定线） | 管理层飞书书面指令 | 全 Agent 全任务 | LOCKED |
| DEC-013 | 2026-11-24 | 查经验统一走 `bin/pi_context.py`（0 模型调用，输出 ≤1500 字）；禁止以"重读全量记忆"充当查经验 | 管理层飞书书面指令 | 每轮开工 | LOCKED |

| DEC-014 | 2026-11-30 | 模型按周排班 v2：DeepSeek **保留不删**；周六/周日 primary=deepseek/deepseek-v4-flash（fallbacks=[minimax/MiniMax-M3]），周一~周五 primary=minimax/MiniMax-M3（fallbacks=[]）；每日 00:05 自动归位，所有 AGENT + 新旧会话钉子统一生效；超时 agents.defaults 240→600、minimax/deepseek provider 180/无→600；权威脚本 scripts/model_schedule.py（--status/--apply/--guard） | 铁律 168（v2，推翻 11-25 版） | 全机模型体系 | LOCKED |

| DEC-015 | 2026-12-05 | 办公提示词标准库归档：正文标准文件进 `company/rules/OFFICE_PROMPT_LIBRARY_v1.0_20261205.md`；配套资产（DOCX / PDF / 三张海报 / 原图 OCR / 生成脚本）进 `company/knowledge/06-office-productivity/`；生成式图片文字层一律走 HTML/SVG 排版，不经生图模型 | 管理层飞书指令「归入公司标准文件」 | 办公效率资产与知识库 | ACTIVE（未走 LOCKED 审批） |

| DEC-016 | 2026-12-09 | **Harness 代码纳入 git 管理并推送远端**（管理层拍板「推送仓库；拍板 Harness git 到最新版本」）：① 运行版 `/home/donald/.local/share/sta100-harness` 初始化独立 git 仓库（branch=main，tag `v2.1-fastpath`），运行时状态目录 `~/.local/state/sta100-harness` 与代码分离不入库；② 同步机制固化为 `bin/git-sync.sh`（0 模型调用，默认走 SSH，`HARNESS_GIT_REMOTE` / `HARNESS_GIT_BRANCH` 可覆盖）；③ 过渡托管＝远端分支 `jerry/sta100-harness`（仓库 `donaldwang6-dev/stratronix-website`），**不推 main、不触发生产部署**；④ workspace 工作区仓库的 fastpath 报告/经验回写 3 个 commit 托管于分支 `jerry/workspace-reports`；⑤ 正式独立仓库 `sta100-harness` 待管理层用 GitHub 账号建库或换发有效 PAT 后切换（现役 PAT 401 失效） | 管理层飞书书面拍板 + 铁律 122/164（推主站需确认分支与范围） | Harness 代码版本化与备份 | LOCKED |

## 记录规范
1. 新决策写新行，**不改旧行**；被推翻的行标 `状态：SUPERSEDED by DEC-xxx`，原文保留。
2. 每条决策写清**依据**（谁定的/哪份文件）与**影响范围**（否则无法判断是否适用本次任务）。
3. 决策层 ≠ 铁律层：决策是"为什么这么定"，铁律是"必须怎么做"。决策变了 → 对应铁律与守卫必须同步更新（否则第 4 层断链）。
