# 松汀医院客服智能体

一个由 Python 3.12 / FastAPI 提供 HTTP 接口、通过 Pi SDK 0.83.0 调用 DeepSeek 的中英双语医院客服。普通咨询的正文由真实模型根据公开资料生成。响应中的 `simulated: true` 仅指医院、地址、费用、排班和预约是虚构样本，不指模型。`replyMode: "model"` 才表示患者看到的是本轮模型写的正文。

**记忆检索实验分支** `codex/hospital-memory-retrieval` 基于 `871363a`。详见[整体架构、十轮操作示例和项目亮点](docs/memory-llm.md)。`serve` 默认开启独立摘要调用，会额外产生模型用量。在启动前设置 `$env:HOSPITAL_MEMORY_LLM="0"` 可只用本地历史策略。

“回到之前的代步设备”可以通过别名找回本会话的“轮椅借用”。[可选的本地向量检索](docs/memory-llm.md#本地向量检索)还能识别“辅助出行的器具”等未列入词表的表达。服务启动时只读本机模型缓存，缺少依赖或权重时保留名称与别名检索。

## 本地运行

需要 Python 3.12 和 Node.js 24.14+。在项目根目录打开 PowerShell。本机的 Python 3.12 由 uv 管理，首次安装可运行：

```powershell
uv venv --python 3.12 .venv
uv pip sync --python .\.venv\Scripts\python.exe requirements.txt
npm ci --omit=dev --ignore-scripts
.\.venv\Scripts\python -m hospital_agent init
# 在 .env 中填入 DEEPSEEK_API_KEY，或由宿主环境注入
.\.venv\Scripts\python -m hospital_agent serve
```

已有标准 Python 3.12 的机器也可用 `python -m venv .venv` 创建环境，再用环境内的 `python -m pip install -r requirements.txt` 安装依赖。Linux 的环境解释器位于 `.venv/bin/python`。初始化只在缺少 `.env` 时生成访客和两名模拟患者的随机令牌。已有配置会继续使用。默认地址为 `127.0.0.1:3100`。

在第二个 PowerShell 终端中试问：

```powershell
.\.venv\Scripts\python -m hospital_agent ask visitor "门诊服务台几点开门？"
.\.venv\Scripts\python -m hospital_agent ask visitor "儿科还有号吗，推轮椅从哪里进？" --style steps
.\.venv\Scripts\python -m hospital_agent ask visitor "轮椅从哪里进？" --language en --style brief
.\.venv\Scripts\python -m hospital_agent ask demo-a "帮我查一下自己的预约" --include-my-visit
```

已激活虚拟环境时可直接使用 `python -m hospital_agent`。旧的 `npm start`、`npm run ask -- …` 等命令也会调用当前 Python 环境。

令牌标识调用者，`includeMyVisit` 表示**仅本轮**允许使用个人预约。访客即使打开该字段，也只能使用公开资料。用上一步返回的 `sessionId` 作为命令的最后一个参数即可追问。

## 框架设计

例如，患者问“儿科还有号吗，推轮椅从哪里进？”Python 选出儿科排班、无障碍路线和入口三条资料。模型用 `lookup_service` 提交本次实际引用的主题及 `reply`。患者能得到从东门坡道、经一层服务台到 B 楼报到台的指引，余号须注明模拟快照日期。资料不够时模型可以用 `read_services` 补查一次。命中误服等本地风险规则时则优先给出安全提示，不调用模型。

```mermaid
flowchart TD
    A[POST /v1/chat] --> B[令牌识别、输入校验、会话隔离]
    B --> C[Python 计算风险与本轮权限，启动独立 Node 子进程]
    C --> D{input 风险检查}
    D -->|命中| E[本地安全回复]
    D -->|通过| F[注入本轮权限、偏好、预取资料和筛选后的历史]
    F --> G[按诉求设置 DeepSeek 思考与输出预算]
    G -->|缺资料且尚未补查| L[read_services 只读公开目录]
    L -->|整条裁剪后回传| G
    G --> H[模型依据公开资料提交 topics 和患者正文 reply]
    H --> I[tool_call 核权、lookup_service 校验参数]
    I --> J[普通咨询校验模型正文；受保护分支丢弃草稿并在本地处理]
    J --> K[返回回复与来源，提交成功状态]
    K -.公开问答经筛选.-> M[后台记忆模型提取目标]
    M --> N[校验目标范围，保留首问和最近四条摘要]
    N -.仅为下一轮提供背景.-> F
```

**什么是“本轮数据”？** 它不是原样转发的 HTTP 请求体，而是 Python 交给 Pi 子进程的一轮内部任务 `turn`。`question` 来自请求；`language/style` 是校验后结合会话决定的有效偏好；`includeMyVisit` 要与已认证身份一起换算为权限；`sessionId` 只用于服务端找回上下文。Python 再加上静态人设、动态指引（含单语公开资料及近期公开主题）、追问标记、禁止主题、风险类别与推理预算。`bridge.py` 把它编码为一行 UTF-8 JSON 写入 Node 的 stdin。Pi 通过 `session.prompt` 和事件钩子组装**另一份**发给模型的报文；不是把 `turn` 原封不动发给 DeepSeek。账户令牌、患者编号和预约表不进入 `turn`。普通提问的原文会发给模型，因此不要在问题里填写真实病历或个人标识。

**为什么保留 Node？** Pi SDK 的 `createAgentSession`、`defineTool` 和 `pi.on` 在这里运行。子进程把主题、模型正文或本地分支标记、用量和审计结果写回 stdout；FastAPI 决定 HTTP 响应。超时或断连时 Python 回收子进程。[Pi SDK 文档](https://docs.pi.dev/latest/sdk)

### 从原提示词到 Pi

抖音分享指向《医院智能客服_提示词全集.docx》。原稿描述的是 19 节点 Chatflow，含 7 个大模型节点和 1 个参数提取器。这里保留“急症优先、多诉求分流、按资料回答”，把公开咨询的意图识别和写作合为一次推理。[原提示词文档](https://pcn30s6iodkh.feishu.cn/wiki/BryvwdLQoi98KukyFU9cvBsgnjz)

| 原稿环节 | 本项目的实现和取舍 |
| --- | --- |
| 诉求解析、参数提取 | Pi 工具 schema 约束字段和枚举，最多提交 8 个主题。通常从最近两轮理解指代，明确要求回到首问时恢复该主题。 |
| 急症分支 | 输入规则先处理明确的自伤、误服或急症信号。语义上有风险但规则未命中的问题，模型还可选安全主题。安全主题与普通主题并列时只发送安全回复。 |
| 咨询与模糊追问 | 流程、费用和交通均有本地条目。资料缺失选 `unknown`，诉求不清选 `clarify`，需要工作人员时选 `human`。 |
| 科室判断、查号、挂号答复 | 支持全科、儿科和口腔科的模拟余号。明确科室可查号，需临床判断时引导至人工。查号结果标明快照时间，零余号显示约满。 |
| 汇总 | 模型通过 `lookup_service({topics, reply, styleRequest})` 同时提交正文、引用和当轮明确表达的风格要求（没有则为 null）。工具以 `terminate: true` 收束，无须再生成一次。未调用工具、普通咨询缺少正文或输出截断都会报错，不用固定话术冒充生成成功。 |

### 目录、代码职责与教材对应

开发使用作者的 `dg-piagent` skill。本项目内副本已与提交 `5f4abd34d3d4d756e016b78bfbfe90d97cd9c7cf` 的上游文件逐项核对。开发时可查场景 A03/A04（提示词、工具）、E01/E05（拦截）和 G02（压缩）。患者运行时仅加载写在代码中的医院扩展。[本地 skill](.agents/skills/dg-piagent/SKILL.md) · [作者原版](https://github.com/buchidonggua/dg-ai-notes/tree/5f4abd34d3d4d756e016b78bfbfe90d97cd9c7cf/skills/dg-piagent)

| 文件或目录 | 负责什么 | 用到的 Pi 方法及教材位置 |
| --- | --- | --- |
| [hospital_agent/__main__.py](hospital_agent/__main__.py) | Python 的 `init / serve / ask` 入口，管理配置、启动 Uvicorn、通过 HTTP 提问 | 第 1、7 章，应用启动和服务化 |
| [hospital_agent/server.py](hospital_agent/server.py) | FastAPI 鉴权，流式读取并限制请求体，检查字段、并发与频率，管理会话摘要和断连取消 | 第 7 章，Web 与 Agent 生命周期 |
| [hospital_agent/live.py](hospital_agent/live.py) · [chat.html](hospital_agent/chat.html) | 转交补充、处理停止和断连，用 SSE 更新同一条助手消息 | 第 3 章 §4.3/4.4，网页投递与进度展示 |
| [hospital_agent/policy.py](hospital_agent/policy.py) | 风险识别、推理分档、静态和动态权限、偏好、近期主题、查权取数及排版 | 第 4–6 章，为 `systemPromptOverride`、`input`、`tool_call` 提供策略 |
| [hospital_agent/history.py](hospital_agent/history.py) · [bridge/history.mjs](bridge/history.mjs) | 筛选公开问答，恢复首问主题，按整轮压缩或切换路径 | 第 8、9 章，`appendMessage`、`appendCustomMessageEntry`、`branchWithSummary`、`session.compact()` 和 skill G02 |
| [hospital_agent/memory.py](hospital_agent/memory.py) · [bridge/memory.mjs](bridge/memory.mjs) · [bridge/model.mjs](bridge/model.mjs) | 首问和旧问答分批提取目标，校验后供后续请求使用。两个进程复用模型配置代码，分别持有运行时 | `ModelRuntime.completeSimple` 生成 JSON，`pi.on("context")` 读取相关记忆，参见 skill G03 |
| [tests/test_memory.py](tests/test_memory.py) | 覆盖十轮回访、分批、隔离、失败回退和流式响应 | 本地模拟上游，实际执行 Pi 摘要请求与树分支 |
| [retrieval.py](hospital_agent/retrieval.py) · [test_retrieval.py](tests/test_retrieval.py) | 匹配目标名称、别名和本地多语言向量，区分同一目录下的不同诉求 | 只将该会话已有的已校验目标交给 Pi 恢复分支 |
| [hospital_agent/persona.md](hospital_agent/persona.md) | 固定的人设、工具边界、危机优先级，服务启动时读取 | 第 4 章 §4.3，`systemPromptOverride` 的静态底稿 |
| [hospital_agent/catalog.json](hospital_agent/catalog.json) | 公开目录供模型写答复；预约记录和安全话术只由 Python 读取 | 第 5 章，医院工具使用的本地资料 |
| [hospital_agent/bridge.py](hospital_agent/bridge.py) | 每次运行启动一个 Node 子进程，通过 stdin 传递服务端规则、补充和取消指令，读取回执并回收进程 | 第 2、7 章，Python 和 Pi 的调用边界 |
| [bridge/pi.mjs](bridge/pi.mjs) | 建立 Pi 内存会话，在输入钩子拦截插话，调用 DeepSeek 和医院工具，回传进度与答复 | 第 2–6 章，`createAgentSession`、`defineTool`、`pi.on("input")`、`session.prompt/subscribe/clearQueue/abort/dispose` |
| [tests/test_hospital.py](tests/test_hospital.py) | 在本机模拟 DeepSeek SSE，验证真实 SDK 出站报文、行为和进程回收 | 第 3–7 章，离线验收 |
| [Dockerfile](Dockerfile)、[.dockerignore](.dockerignore) | 构建 Python + Node 镜像，配置普通用户和健康检查 | 第 7 章，容器部署 |
| [requirements.in](requirements.in)、[requirements.txt](requirements.txt)、[package-lock.json](package-lock.json) | Python 直接依赖及锁定版本、Pi 适配器的 npm 锁文件 | 复现本地与容器的依赖安装 |

### 在 VS Code 里跟读一轮请求

用 `Ctrl+Shift+F` 搜 **`Pi 导读｜`**，可以跳到源码旁的备注。下面的章节链接指向与项目 skill 相同的教材提交，适配器使用 Pi SDK **0.83.0**。

1. **从一个普通问题开始。** 以“怎么挂号”为例，从 [服务入口](hospital_agent/server.py) 的 `chat` 跟进 [策略](hospital_agent/policy.py) 的 `prepare_turn`：Python 选择 `low / 600`，写入静态禁区和本轮授权。[桥接层](hospital_agent/bridge.py) 的 `run_pi` 传出这轮 JSON；直到 [适配器](bridge/pi.mjs) 的 `createAgentSession` 才真正进入 Pi。对照[第 2 章：会话与运行时][pi-ch2]、[第 3 章：模型接入][pi-ch3]、[第 4 章：系统提示词][pi-ch4]。
2. **比较两条事件路径。** 本地风险通过 `input → handled` 返回简短安全话术。普通咨询由 `before_agent_start` 添加指引与预取资料，`context` 注入偏好，`before_provider_request` 落实预算。每次 `tool_call` 都会核权。补查工具将结果送回 Pi 循环，答复工具以 `terminate: true` 收束。对照[第 5 章][pi-ch5]、[第 6 章 §4–5][pi-ch6]。
3. **区分修改和观察。** `session.subscribe` 的 `message_end` 对照已发送的预算和上游报告的用量，`tool_execution_end` 记录成功标志。实验分支跨轮保留筛选后的两轮公开问答、归档事项、显示偏好和至多一个未答追问标记。见[离线测试](tests/test_hospital.py)和[第 7 章][pi-ch7]。

**要读追问代码，在 VS Code 搜 `Pi 追问｜`。** 对照[第 6 章 §3.2：事件菜单](https://dg-ai-notes.pages.dev/modules/pr06-events/#32-事件菜单速查)，从 [Pi 事件实现](bridge/pi.mjs) 跟下面这个例子：

- **这一轮实际问什么：** 模型写一个追问，并提交对应标记。`pi.on("agent_settled")` 收束本轮；普通答复有多个草稿或多个追问标记会被拒绝，避免下轮记错问题。若选中急症则只返回安全话术，并清空追问标记。
- **下一轮怎样听懂短答：** 患者回答“已经挂好了”时，`pi.on("context")` 把上一轮实际问的事项放在短答之前，模型据此可选“预约的是哪个科室”。这里不追加一轮模型调用，也不把“已经挂好了”当成查询本人预约的授权。
- **风险输入如何处理追问标记？** 首问命中本地规则时，`input` 返回 `handled`，模型循环不会启动，也不会触发 `agent_settled`。插话命中规则时，原循环已经启动，适配器会额外调用 `abort()`。两种安全答复都清空追问标记。患者主动停止回答时则保留上次成功的状态。

[pi-ch2]: https://github.com/buchidonggua/dg-ai-notes/blob/5f4abd34d3d4d756e016b78bfbfe90d97cd9c7cf/pi-agent/pi_sdk_learn/docs/第2章-先看全貌-搞懂pi-agent工作机制.md
[pi-ch3]: https://github.com/buchidonggua/dg-ai-notes/blob/5f4abd34d3d4d756e016b78bfbfe90d97cd9c7cf/pi-agent/pi_sdk_learn/docs/第3章-模型配置的关键-判断企业内网能否接入.md
[pi-ch4]: https://github.com/buchidonggua/dg-ai-notes/blob/5f4abd34d3d4d756e016b78bfbfe90d97cd9c7cf/pi-agent/pi_sdk_learn/docs/第4章-系统提示词-必须覆盖默认Agent人设.md
[pi-ch5]: https://github.com/buchidonggua/dg-ai-notes/blob/5f4abd34d3d4d756e016b78bfbfe90d97cd9c7cf/pi-agent/pi_sdk_learn/docs/第5章-定义工具-从功能到交互pi都想到了.md
[pi-ch6]: https://github.com/buchidonggua/dg-ai-notes/blob/5f4abd34d3d4d756e016b78bfbfe90d97cd9c7cf/pi-agent/pi_sdk_learn/docs/第6章-事件监听-实现你的个性化需求.md
[pi-ch7]: https://github.com/buchidonggua/dg-ai-notes/blob/5f4abd34d3d4d756e016b78bfbfe90d97cd9c7cf/pi-agent/pi_sdk_learn/docs/第7章-准备上线-把Agent封装成服务.md

## 权限、事件与输入上限

**静态权限**规定客服可以读服务资料和公开号源，个人预约只读本人。服务没有挂号写入、处方、支付或文件操作工具。**动态权限**由 Bearer 令牌绑定的患者身份与本轮 `includeMyVisit` 共同决定。系统提示词写入该轮开关，工具事件再次检查，最终取数使用服务端患者编号。请求体没有患者编号、模型参数或权限覆盖字段。

**动态服务指引不是授权。** 教材[第 4 章 §4.3：拼装代码](https://dg-ai-notes.pages.dev/modules/pr04-system-prompt/#43-拼装代码)中的“动态”，在这里指根据**这一次提问**调整指引：有迫切自伤或误服风险时只给简短的求助和就医指引；一般剂量咨询转医生或药师；问路则给入口、坡道、停车或借轮椅等已知细节。命中本地规则时不会把该指引送去模型，固定回复直接落实它。即便本地漏判，静态人设也要求模型优先选安全主题。中英文与样式由枚举字段决定，不能把用户自定义文字提升成系统指令。

| 时机 | 方法 | 拦截或注入的内容 |
| --- | --- | --- |
| HTTP 入口 | FastAPI、Pydantic、`request.stream()` | 请求体上限 8 KiB，问题最多 1,200 个字符。额外字段、非枚举偏好、空问题均被拒绝。 |
| Pi 收到输入 | `pi.on("input")` | 首问复查 1,200 码点上限并读取 Python 的风险分类。流式补充由钩子检查原话、合并文本、补充条数和总长度。返回 `handled` 的内容不会入队。 |
| 开始本轮 | `pi.on("before_agent_start")` | 将服务端生成的本轮指引、授权开关和最多四个公开主题追加到静态人设。 |
| 每次模型调用前 | `pi.on("context")` | 在本轮问题前插入语言、样式和上轮未答追问（如有）；不替换患者原话，不修改系统权限。实现对应[第 6 章 §5.3](https://dg-ai-notes.pages.dev/modules/pr06-events/)。 |
| 发送给 DeepSeek 前 | `pi.on("before_provider_request")`、`streamFunction` 的 `onPayload` | 事件设置 `thinking`、`reasoning_effort` 和 `max_tokens`。最终序列化的请求超过 24,000 UTF-8 字节即拒绝发送，字节数包含工具说明和提示词。 |
| 执行查询前 | `pi.on("tool_call")`、`execute` | 拦截不在白名单的操作和未获授权的预约查询。答复工具只接受枚举主题及有长度限制的正文。个人预约明细在本地读取。 |
| 本次 Agent 运行完全结束 | `pi.on("agent_settled")` | 从本轮所有候选主题中确定可展示内容和至多一个追问标记；不改 SDK 消息、不再次请求模型。 |
| 模型消息或工具结束 | `session.subscribe` | `message_end` 汇总用量并记录实际出站的 `level/max_tokens`；`tool_execution_end` 记录工具成功标志。日志不含问句、思考或密钥。本地分流没有模型预算记录。 |

普通模型请求启用 [DeepSeek 的 `safety_check: high`](https://api-docs.deepseek.com/api/create-chat-completion/)。本地另查格式、风险词、剂量、链接和引用资料之外的阿拉伯数字。这些不是逐句事实核验或临床安全保证，尤其不能检出所有编造的文字或数字组合。安全、拒权、本人预约与公开咨询混合时，本轮只显示优先的本地分支；可另行追问公开部分。

## 推理预算与上下文压缩

| 请求例子 | 强度 | 单次最大输出 token |
| --- | --- | ---: |
| 命中自伤、危险用药或急症规则 | 本地直接回复 | 0 |
| “门诊几点开门？” | off，关闭思考 | 240 |
| “怎么挂号？” | low，低推理 | 600 |
| “儿科号源、医保和停车分别怎么安排？” | high，高推理 | 1,200 |

每次客服模型调用前，服务按已纳入的患者需求选档。首问和 Pi 每次消费的一批补充各有一次直接答复机会。只有成功单独补查公开目录后才允许再调用一次模型。输出预算包含模型思考和工具参数。`modelCalls` 和 `totalTokens` 统计最终采纳那一遍的所有调用，SSE 的 `runUsage` 汇总整次客服运行，均不含独立记忆调用。默认模型为 `deepseek-flash`，可通过部署环境的 `DEEPSEEK_MODEL` 指定兼容模型。[DeepSeek 思考模式](https://api-docs.deepseek.com/guides/thinking_mode/)

### 第八章 · 系统提示和工具输出

本分支继承 `codex/hospital-context-v2` 在 `660e9d3` 的输入裁剪和原生插话实现。实现参考[第八章的输入裁剪、动态提示和分支摘要](https://dg-ai-notes.pages.dev/modules/ch08-context-engineering/)，也借鉴了 [OpenAI 开源客服示例](https://github.com/openai/openai-cs-agents-demo) 先区分诉求、按场景提供下一步选择的做法。每次客服运行使用一个 Pi 会话和两个医院工具，摘要进程没有工具。

1. [policy.py](hospital_agent/policy.py) 的 `relevant_services` 根据问句和公开主题选出至多三项单语资料。静态人设包含目录索引，`before_agent_start` 加入本轮授权和所选正文。患者文字留在用户消息里。插话被 Pi 消费后重新选择资料和权限。
2. [pi.mjs](bridge/pi.mjs) 的 `read_services` 只接收公开目录 ID。工具的 `content` 按请求顺序去重，最多返回三条，连同缺项提示最多 512 个 UTF-8 字节。超出预算就停在完整条目的边界。内部 `details.ids` 记录实际返回项。补查后的模型请求只开放答复工具，重复补查、未展示的引用和不完整答复会被拒绝。
3. `lookup_service` 提交患者正文。在 `agent_settled` 钩子里检查引用是否来自本次预取或补查。Python 另行检查数字、风险与权限。这些检查无法证明每句话都正确。网页用通过检查的来源显示相关追问，点击只填入输入框，患者可以编辑后再发送。

例如问“门诊几点开门”，系统只预取 `hours`。用当前中文样本按紧凑 JSON 序列化，整份目录正文为 1,252 字节，这次只需 87 字节。这个对比只计公开资料，不含提示词、工具描述和历史，也不能直接换算成 token 节省比例。

如果问“行动不便可以借助什么设备”，模型可以先用 `read_services` 查 `travel`，读到借用位置，再用 `lookup_service` 写出“轮椅可以在一层服务台借用”。客服路径请求模型两次。Pi 的整轮压缩和分支摘要仍在本地完成。若本轮另行调度记忆模型，后台还会发出一次独立请求。

### 第九章 · 保留完整问答和回到首问

[第九章的切点算法](https://dg-ai-notes.pages.dev/modules/ch09-compaction/)把切点定义为第一条保留的消息。这里的完整轮次是筛选后的公开问题与核实过的答复片段。每个账户只保留一个 30 分钟有效的会话，服务重启会清空它。

- **普通追问**。同一 `sessionId` 恢复最近两轮可公开回放的问答。[history.py](hospital_agent/history.py) 只复制完全匹配服务词表的问句分句，答复只取目录中可以逐句核对的片段，其余用目录标题代替。患者问“轮椅在哪里？我的标记是 PRIVATE”，只会回放“轮椅在哪里”。预约明细、风险原文、思考、工具参数和失败草稿不进入历史。
- **回到旧话题**。首问先保留本地主题和意图词。若独立模型已返回合格摘要，“回到最开始的问题”优先用它。明确点名“再说之前的医保结算”时，也可命中其他已保存的目标。[history.mjs](bridge/history.mjs) 用选中的摘要重建树根，调用 `collectEntriesForBranchSummary` 找到离开路径，按公开主题和追问码归纳后用 `branchWithSummary` 分叉。成功后新路径重新积累两轮。整棵 Pi 树只存在于当次请求中。
- **预算压缩**。历史按 `appendMessage(user)` 和 `appendCustomMessageEntry` 成对恢复。回放预算为 1,024 字节，整份请求预算为 24,000 字节。任一项预计用到 80% 时，普通路径在 `prompt()` 前执行 `session.compact()`。若有两轮且最近一轮与摘要合计低于回放阈值，就用 `estimateTokens` 设置 `keepRecentTokens`，让 Pi 从最后一个历史 `user` 开始保留。否则整轮归档。应用预算使用 UTF-8 字节，Pi 的 token 估算只用于定位切点。
- **校验与提交**。`session_before_compact` 检查切点 ID 和轮数，生成 `{answeredPublicTopics, askedAbout}`，最多四个公开主题和三类追问。Python 用相同的历史前缀核验摘要，只在最终公开答复通过校验后提交。失败重试沿用上次成功状态。`historyCompacted` 只表示执行并提交了压缩。切换分支和插话各自独立，历史消息不消耗插话名额，也不能恢复预约授权。

### 独立记忆模型如何参与

- `finish` 核验公开答复和压缩结果后，首次符合条件的问答单独调度。以后有尚未提交的公开记录要退出窗口时，将旧窗口中尚未提交的问答合成一批，最多两条。每个会话同时最多一个后台任务。预约和风险答复不触发摘要。
- `completeSimple` 单独请求一次同一配置的 DeepSeek，关闭思考，输出上限 240 token，无工具、无重试。Python 核对每条的字段、数量、目标范围和已答子集，推导当时未确认的目标。首问单独保留，最近四条摘要中最多两条与当前预取目录相关的记录进入普通请求的 `context`。记忆不能开启权限、设定预算或替代本轮资料。
- HTTP 返回的 `memoryStatus` 有 `scheduled`（已调度）、`busy`（前一个任务仍在运行，本次跳过）、`idle`（无需处理）、`disabled`（关闭）。后台任务最多等待 10 秒，失败沿用已通过校验的状态。查看服务端 `memory_llm` 日志中的 `status`、`tokens` 了解结果。超时或解析失败时用量可能不可得，账单以服务方记录为准。

在网页依次问“轮椅在哪里”“怎么挂号”“医保怎么用”“几点开门”“口腔科在哪里”“药房在哪里”，再点“回到最开始的问题”。此时轮椅已退出最近四个主题，首问摘要仍能定位到借用服务。换账户或开启新会话后不会恢复它。

以下[离线集成测试](tests/test_hospital.py)通过本机模拟上游检查 Pi 实际发出的请求。

```powershell
.\.venv\Scripts\python -m unittest discover -s tests -k return_to_first -k compaction -k read_services -v
```

## HTTP 接口与部署

### 在运行中插话、实时看同一条答复

网页和[离线问路例子](examples/native-steering.mjs)都使用 Pi 0.83.0 的原生 steering。首问用 `session.prompt(question)` 启动一次运行。患者中途说“我坐轮椅”时，[receiveSteering()](bridge/pi.mjs) 确认同一会话仍在运行，再调用 `await session.prompt(text, { streamingBehavior: "steer", expandPromptTemplates: false })`。Pi 先派发 `input`，放行后由原生队列安排下一次模型调用。已发出的请求保持原样。运行 `node examples/native-steering.mjs` 可以看到首问和两次补充的钩子记录，其中只有放行的那条补充进入第二次请求。

运行 `python -m hospital_agent serve` 后，用浏览器打开 [本地客服页](http://127.0.0.1:3100/)，输入医院的**账户令牌**（不是 DeepSeek 密钥）。例如先发“怎么到门诊？”，趁按钮显示“补充本次提问”再发“我推轮椅，从哪边进？”。浏览器里的令牌不进 URL、不存浏览器持久存储。原有 JSON 客户端继续使用 `/v1/chat`。

| 什么时候 | 项目实际执行什么 |
| --- | --- |
| 首问进入 | `POST /v1/chat/stream` 使用与普通接口相同的鉴权和输入模型，返回 SSE。首帧 `start` 给出临时 `runId`；页面为这次运行创建一条助手消息。 |
| 停止回答 | 网页点“停止回答”，或同一账户调用 `POST /v1/chat/runs/{runId}/cancel`（无需请求体）。202 表示已接收，等待原 SSE 的 `cancelled` 终帧。不扣查询额度。其他账户、未知或已释放的运行返回 404，已封口返回 409。 |
| 模型运行时补充 | 同一账户向 `POST /v1/chat/runs/{runId}/messages` 发送 `{"question":"补充内容"}`。普通补充在 Pi 确认入队后返回 202。其他账户或已释放的运行返回 404，已封口的运行返回 409。 |
| 到达下一次模型调用的边界 | `steeringMode: "all"` 让 Pi 把已到达的一批补充按顺序作为独立 user 消息送给下一次模型调用。Python 按首问和补充计算新预算，收回首问的一次性预约授权。Pi 的 `context` 钩子在消息实际进入上下文时切换策略，丢弃上一遍的候选答复。 |
| 补充命中风险 | `input` 返回 `handled` 拦下这条补充。适配器回传风险类别，调用 `session.clearQueue()` 和 `await session.abort()` 停止原答复。补充接口返回 202，原 SSE 以 `done` 返回本地安全话术，`runUsage.complete=false`。若模型工具先识别出安全主题，则清空普通补充并保留安全结果。 |
| 更新页面 | [Pi 适配器](bridge/pi.mjs) 从 `session.subscribe` 观察助手的 `message_start`、首次文本/工具参数增量和工具开始事件；仅发送固定阶段码。[Python 桥接](hospital_agent/bridge.py) 逐行转交；[页面](hospital_agent/chat.html) 用 `textContent` 原地更新同一个气泡。只有 `done` 带最终正文，`error` 不带草稿。 |

**对照教材读代码。** [源码学习第 3 章 §4.3–4.4](https://dg-ai-notes.pages.dev/modules/ch03-agent-loop/) 与 [skill 场景 F05](.agents/skills/dg-piagent/references/scenarios/F05-steer-session.md) 对应同一个时机：已发出的模型请求继续完成，Pi 在调用之间消费 steering 队列。查询工具的 `terminate: true` 结束该次工具处理；队列里有补充时，Pi 仍会开始下一遍。整个运行只创建一个 Pi 会话。`pendingClarification` 另用于跨 HTTP 轮次记住客服上次问的是哪件事。

**谁决定补充能否入队？** [LiveRun.offer](hospital_agent/live.py) 负责把每次投递和回执配对。[Pi 的 `input` 钩子](bridge/pi.mjs) 识别 `streamingBehavior === "steer"`，使用与首问共享的 [RISK_RULES](hospital_agent/policy.py) 检查新增原话及其与已接受内容的组合。例如分开发送“我已误”和“服药物”也会触发拦截。风险判断优先于三条普通补充的限制。超出条数返回 429，合计超长返回 413，这两种拒绝都保留原答复。参见[HTTP 集成测试](tests/test_live_run.py)。

截图中的“先放空壳、再原地替换”在页面上对应 **一条助手气泡**，而不是每个 token 新增一条消息。本项目的患者正文是工具参数里的 `reply`，不是可直接展示的自由文本。因此流式展示的是**真实进度，不是未经核验的逐字医疗正文**。工具参数、思考、模型草稿都不进入进度帧；公开正文通过服务端检查或受保护分支本地核权后才整体替换。这些检查不是临床或事实准确性的保证。

**运行边界。** Python 控制账户并发、每分钟的查询额度与整次运行的 45 秒期限。Pi 的 `input` 钩子限制一次运行最多三条普通补充，合并提问最多 1,200 个 Unicode 码点。仅最终采纳的结果写入跨轮会话。SSE 的 `done.modelCalls/totalTokens` 描述最终一遍，`done.runUsage` 汇总已报告的调用和用量。主动取消或风险拦截会将 `runUsage.complete` 设为 `false`，此时用量为零也不能推断免费。断开页面会取消任务并丢弃队列，不自动重连或重播患者消息。反向代理须允许 SSE、关闭响应缓冲并使读取超时大于运行期限。当前部署只支持单 worker。

**停止时 Pi 做什么？** [live.py](hospital_agent/live.py) 封住新投递，取消当前桥接任务。[bridge.py](hospital_agent/bridge.py) 通过同一条 stdin 管道写入控制帧 `{"cancel":true}`。[pi.mjs](bridge/pi.mjs) 先 `session.clearQueue()` 清掉排队的插话，再 `await session.abort()` 等本次运行停止，最后解除订阅并 `session.dispose()`。HTTP 断连和超时也会走这条清理路径。子进程未能在 2 秒内退出或管道异常时，Python 才强制回收。参见 [skill F04](.agents/skills/dg-piagent/references/scenarios/F04-abort-session.md)。

取消不提交草稿、偏好或历史，也不取消预约。网页保留上次成功的 `sessionId`。终帧 `cancelled` 只包含 `runId` 和不完整的 `runUsage`，不承诺上游未产生用量。

`GET /healthz` 返回进程健康状态。`POST /v1/chat` 使用 `Authorization: Bearer <账户令牌>` 和 `Content-Type: application/json`。除 `question` 外，其余字段均可省略。

```json
{"question":"轮椅从哪里进？","language":"en","style":"brief","includeMyVisit":false}
```

`language` 为 `zh`（默认）或 `en`。普通咨询的风格优先级为：**患者最新原话中的明确要求 > 本次显式传入的 `style` > 同一会话已保存的风格 > 新会话默认 `detail`**。`pi.on("context")` 注入的是备用风格；DeepSeek 在同一次生成里负责理解患者原话并按要求写正文。Python 核对模型返回的风格枚举、作用范围和引文是否出自本次提问，只保存风格值，不保存引文。风格不是授权，不改变风险分流、预算或本轮预约读取权限。

例如，直接发送“门诊几点开门？一句话告诉我”即可，无须填 `style`。普通回答成功后，`replyStyle` 表示本轮采用的风格（`brief/detail/steps`），同一 `sessionId` 下一次只问“周六呢？”会沿用 `brief`。再说“只这次分步讲”则本轮为 `steps`，下一轮仍为 `brief`；说“以后详细说”则切换会话偏好。跨会话不继承。受保护的本地回复不做模型偏好识别，`replyStyle` 为 null。此字段不是对实际句数的校验。

成功响应包含 `reply`、`replyMode`（`model` / `local_safety` / `local_policy` / `local_private`）、`sources`（资料 ID）、`reasoning`、`modelCalls`、`totalTokens`、`historyCompacted`、`simulated` 和 `sessionId`。普通公开咨询预期 `replyMode=model`，直接答复时 `modelCalls=1`，补查后答复时为 2。输入命中本地规则时为 0。模型识别出敏感主题时也会改用本地回复。每个账户每分钟最多 12 次查询（含补充，取消不计），同时只处理一轮，桥接任务默认最多等 45 秒。无有效模型正文时返回错误。可用 `ask visitor` 命令和服务商用量记录核对，`GET /healthz` 只验证服务存活。

```sh
python -m unittest discover -s tests -v
docker build -t songting-hospital-agent .
docker run -d --name songting-hospital --restart unless-stopped --env-file .env -p 127.0.0.1:3100:3100 songting-hospital-agent
curl -fsS http://127.0.0.1:3100/healthz
```

**只验真实模型，不运行模拟测试。** 若要只测主答复用量，先设置 `$env:HOSPITAL_MEMORY_LLM="0"`，再用已轮换的 DeepSeek 密钥启动 `serve`，再在另一个 PowerShell 执行以下两行。此检查连续提交四次资料已预取的公开咨询，预期各调用一次模型，验证一句话正文、优先级、跨轮沿用及仅本轮覆盖。若模型仍选择补查会产生额外用量并触发该测试的调用次数断言。

```powershell
$env:HOSPITAL_LIVE_CHECK = "1"
.\.venv\Scripts\python -m unittest discover -s tests -p test_live_deepseek.py -v
```

本地 Python 服务与容器选一种启动即可，避免占用同一端口。生产环境可通过平台密钥管理注入 `DEEPSEEK_API_KEY` 与 `HOSPITAL_ACCOUNTS_JSON`，在容器前使用 HTTPS 网关。当前适合**单实例、单 Uvicorn worker** 部署，重启会清空会话与限流计数。公开运行演示时，应让每个调用者使用独立令牌。用于真实医院前，需要换成医院核验的数据、患者身份系统和本地急救及人工转接流程，并由院方评估风险分流效果。

2026-11-22 迁移后的 `npm audit --omit=dev` 仍报告 8 个 Node 依赖问题（3 高、3 中、2 低）。Pi 适配器沿用教材的 0.83.0，部分传递依赖由 SDK 的 shrinkwrap 固定。公网部署前应评估这些公告的可达性，并在升级 Pi 后重新验证事件、权限和出站参数。
