# STA-100 售后与客户沟通口径

给销售、售后、现场工程师统一用。原则：**说清楚做了什么、不做什么，不承诺绝对稳定。**

---

## 一、一句话定位（中英各一句）

中文：
> STA-100 自带一层运行时护栏：所有策略、基线、日志、巡检都在设备本地，出问题时能自己止血、能留下证据、能远程定位。

English:
> STA-100 ships with a runtime guardrail layer: policies, baseline, logs and checks all run locally on the device, so a failure is contained, recorded and diagnosable.

---

## 二、为什么需要这层（客户最常问）

中文：
> 大模型只负责推理，不负责"稳定交付"。平台型 SaaS 之所以稳，是平台在底层做了上下文管理、超时重试、熔断降级、基线统一。我们把这套机制做进 STA-100 本地，所以私有化部署也能有同样的确定性。

English:
> A model provides reasoning, not delivery reliability. SaaS platforms appear stable because they wrap the model with context management, retries, circuit breaking and a fixed baseline. STA-100 brings that same layer on-device, so a self-hosted deployment gets the same predictability.

---

## 三、发生问题时的标准回复（三条，不许多说）

**场景 1：客户反馈"又报错了"**

中文：
> 这次是<工具超时／上游返回异常／上下文接近上限>导致的，属于运行时问题，不是设备故障。设备已自动记录并在 <时间> 做过一次处置。请您把当时的问题再发一次，我这边同时拉一份诊断包定位根因。

English:
> This was a runtime issue — <tool timeout / upstream error / context near limit> — not a device failure. The device logged it and took one corrective action at <time>. Please resend the request; I am pulling a diagnostic bundle in parallel to find the root cause.

**场景 2：客户反馈"没有答案 / 白屏"**

中文：
> 这一轮模型跑完了流程，但没有产出可见答复，护栏已经拦下并替换成可读提示，不会再出现空白或"请新开会话"。我们正在按这个问题做回归，修好后同类问题不会再出现。

English:
> The workflow completed without producing a visible answer. The guardrail caught it and replaced it with a readable message, so you will not see a blank reply or "start a new conversation" again. We are adding this case to regression so it does not recur.

**场景 3：客户要求"能不能保证永远不出问题"**

中文：
> 不能，也不该有人这样承诺。模型服务、网络、带宽属于外部依赖。我们能保证的是：出问题时行为可预期、故障可定位、状态可恢复，并且有记录可查。

English:
> No — and no vendor should promise that. Model services, networks and bandwidth are external dependencies. What we do guarantee is predictability: bounded behaviour, diagnosable failures, recoverable state, and an audit trail.

---

## 四、能力边界（交付文档原样引用）

✓ 在范围内：文字、数据、文档、网页层面的分析与生成；清洗比对、差异分析、要点提炼；结构化写作；信息检索整理；本地文件读写、排期与待办。
✗ 超出边界：专业软件图形渲染与像素级排版；媒体渲染（视频、复杂动效）；桌面外设驱动与常驻大型应用；通用计算环境；对外发送、公开发布、金额与合同动作（保留人工确认）。

一句话判断：**主要发生在文字、数据、文档、网页层面 → 在范围内；需要图形渲染、外设驱动、常驻大型应用 → 超出边界。**

English:
✓ In scope: text, data, document and web analysis and generation; cleansing, comparison, diff analysis, summarization; structured writing; retrieval and comparison lists; local file operations, scheduling and to-dos.
✗ Out of scope: graphic rendering and pixel-perfect layout; media rendering (video, complex motion); peripheral drivers and persistent large applications; general-purpose computing; external sending, public publishing, monetary or contractual actions (human confirmation required).

Rule of thumb: **text / data / document / web → in scope; graphic rendering, drivers, persistent heavy apps → out of scope.**

---

## 五、诊断包怎么用（售后内部）

1. 客户执行 `sudo hctl collect`，得到 `sta100-diag-*.tar.gz`。
2. 内部看四个文件即可定位：
   - `baseline.check.txt`：基线是否被改
   - `health.json`：当时结论与诱因
   - `service.journal.2h.txt`：真实报错原文
   - `env.txt`：磁盘/内存/系统版本
3. 判定层：进程 / 工具 / 输出 / 网络 / 资源 / 基线（见 RUNBOOK §1）。

---

## 六、不要说的话（红线）

- ❌ "我们保证 100% 稳定"、"绝对不会报错"
- ❌ "这是模型的问题，跟我们没关系"
- ❌ "你重装一下试试"
- ❌ "这个我们做不到"（应改为：这件事超出本机执行范围，我能做的是……）
- ❌ 承诺时间点而不留余地："明天一定修好"

替代说法：
> 我先定位到具体层，再给你一个确定的时间点。现在能确认的是……，不能确认的是……。

---

## 七、常见问答

**Q：装了这层会不会变慢？**
A：预检只在启动时跑一次（秒级），体检每 15 分钟一次（毫秒级），上下文压缩在阈值触发，正常对话感知不到。变慢通常来自上游模型或网络，不是护栏。

**Q：会不会误重启？**
A：只在 `critical` 时重启，冷却 10 分钟、每小时最多 3 次，且服务名不存在时不会动。重启记录在 `healthcheck.out`，可追溯。

**Q：能不能只装一部分？**
A：可以只装文件不接 systemd（`--no-systemd`），但那样只有工具没有闸门，不建议对客户交付。

**Q：客户自己改了基线怎么办？**
A：`hctl check` 会 FAIL，服务启动被拦；需要改必须走 `hctl reseal` 并留变更记录，售后可从诊断包看到哈希不一致。
