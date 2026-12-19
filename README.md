# 松汀医院客服智能体

一个由 Python 3.12 / FastAPI 提供 HTTP 接口、通过 Pi SDK 0.83.0 调用 DeepSeek 的中英双语医院客服。普通咨询的正文由真实模型根据公开资料生成。响应中的 `simulated: true` 仅指医院、地址、费用、排班和预约是虚构样本，不指模型。`replyMode: "model"` 才表示患者看到的是本轮模型写的正文。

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

例如，患者问“儿科还有号吗，推轮椅从哪里进？”Python 把本轮语言的公开资料和快照时间给 DeepSeek。模型在一次工具调用里选出 `pediatrics`、`travel`，并针对这两个需求写好 `reply`。Python 将通过检查的模型原文返回，不用目录模板替换它。命中误服等本地风险规则时则优先给出安全提示，不调用模型。

```mermaid
flowchart TD
    A[POST /v1/chat] --> B[令牌识别、输入校验、会话隔离]
    B --> C[Python 计算风险与本轮权限，启动独立 Node 子进程]
    C --> D{input 风险检查}
    D -->|命中| E[本地安全回复]
    D -->|通过| F[注入静态权限、本轮授权、偏好和主题摘要]
    F --> G[按诉求设置 DeepSeek 思考与输出预算]
    G --> H[模型依据公开资料提交 topics 和患者正文 reply]
    H --> I[tool_call 核权、lookup_service 校验参数]
    I --> J[普通咨询校验模型正文；受保护分支丢弃草稿并在本地处理]
    J --> K[返回回复与来源、保留公开主题]
```

**什么是“本轮数据”？** 它不是原样转发的 HTTP 请求体，而是 Python 交给 Pi 子进程的一轮内部任务 `turn`。`question` 来自请求；`language/style` 是校验后结合会话决定的有效偏好；`includeMyVisit` 要与已认证身份一起换算为权限；`sessionId` 只用于服务端找回上下文。Python 再加上静态人设、动态指引（含单语公开资料及近期公开主题）、追问标记、禁止主题、风险类别与推理预算。`bridge.py` 把它编码为一行 UTF-8 JSON 写入 Node 的 stdin。Pi 通过 `session.prompt` 和事件钩子组装**另一份**发给模型的报文；不是把 `turn` 原封不动发给 DeepSeek。账户令牌、患者编号和预约表不进入 `turn`。普通提问的原文会发给模型，因此不要在问题里填写真实病历或个人标识。

**为什么保留 Node？** Pi SDK 的 `createAgentSession`、`defineTool` 和 `pi.on` 在这里运行。子进程把主题、模型正文或本地分支标记、用量和审计结果写回 stdout；FastAPI 决定 HTTP 响应。超时或断连时 Python 回收子进程。[Pi SDK 文档](https://docs.pi.dev/latest/sdk)

### 从原提示词到 Pi

抖音分享指向《医院智能客服_提示词全集.docx》。原稿描述的是 19 节点 Chatflow，含 7 个大模型节点和 1 个参数提取器。这里保留“急症优先、多诉求分流、按资料回答”，把公开咨询的意图识别和写作合为一次推理。[原提示词文档](https://pcn30s6iodkh.feishu.cn/wiki/BryvwdLQoi98KukyFU9cvBsgnjz)

| 原稿环节 | 本项目的实现和取舍 |
| --- | --- |
| 诉求解析、参数提取 | 一次选择 `topics[]`。Pi 工具 schema 约束字段和枚举，最多 8 个主题。原文中的历史指代由最近的公开查询主题支持。 |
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
| [hospital_agent/live.py](hospital_agent/live.py) · [chat.html](hospital_agent/chat.html) | 接收同一账户的插话，检查风险和权限，发送给当前 Pi 会话；用 SSE 更新同一条助手消息 | 第 3 章 §4.3/4.4，网页投递与进度展示 |
| [hospital_agent/policy.py](hospital_agent/policy.py) | 风险识别、推理分档、静态和动态权限、偏好、近期主题、查权取数及排版 | 第 4–6 章，为 `systemPromptOverride`、`input`、`tool_call` 提供策略 |
| [hospital_agent/history.py](hospital_agent/history.py) · [bridge/history.mjs](bridge/history.mjs) | 筛选最近两轮的公开问答片段，恢复至当前 Pi 会话，在预算紧张时生成结构化摘要 | `appendCustomMessageEntry`、`session.compact()`、`pi.on("session_before_compact")`，见 skill G02 |
| [hospital_agent/persona.md](hospital_agent/persona.md) | 固定的人设、工具边界、危机优先级，服务启动时读取 | 第 4 章 §4.3，`systemPromptOverride` 的静态底稿 |
| [hospital_agent/catalog.json](hospital_agent/catalog.json) | 公开目录供模型写答复；预约记录和安全话术只由 Python 读取 | 第 5 章，医院工具使用的本地资料 |
| [hospital_agent/bridge.py](hospital_agent/bridge.py) | 每次运行创建一个 Node 子进程，流式接口保持 stdin 开放以传送补充，逐行读取回执和结果，最终回收进程 | 第 2、7 章，Python 和 Pi 的调用边界 |
| [bridge/pi.mjs](bridge/pi.mjs) | 建立 Pi 内存会话，用原生队列接收患者插话，调用 DeepSeek 和医院工具，回传进度与答复 | 第 2–6 章，`createAgentSession`、`SessionManager.inMemory`、`defineTool`、`session.prompt/steer/subscribe/dispose` |
| [tests/test_hospital.py](tests/test_hospital.py) | 在本机模拟 DeepSeek SSE，验证真实 SDK 出站报文、行为和进程回收 | 第 3–7 章，离线验收 |
| [Dockerfile](Dockerfile)、[.dockerignore](.dockerignore) | 构建 Python + Node 镜像，配置普通用户和健康检查 | 第 7 章，容器部署 |
| [requirements.in](requirements.in)、[requirements.txt](requirements.txt)、[package-lock.json](package-lock.json) | Python 直接依赖及锁定版本、Pi 适配器的 npm 锁文件 | 复现本地与容器的依赖安装 |

### 在 VS Code 里跟读一轮请求

用 `Ctrl+Shift+F` 搜 **`Pi 导读｜`**，可以跳到源码旁的备注。下面的章节链接指向与项目 skill 相同的教材提交，适配器使用 Pi SDK **0.83.0**。

1. **从一个普通问题开始。** 以“怎么挂号”为例，从 [服务入口](hospital_agent/server.py) 的 `chat` 跟进 [策略](hospital_agent/policy.py) 的 `prepare_turn`：Python 选择 `low / 600`，写入静态禁区和本轮授权。[桥接层](hospital_agent/bridge.py) 的 `run_pi` 传出这轮 JSON；直到 [适配器](bridge/pi.mjs) 的 `createAgentSession` 才真正进入 Pi。对照[第 2 章：会话与运行时][pi-ch2]、[第 3 章：模型接入][pi-ch3]、[第 4 章：系统提示词][pi-ch4]。
2. **比较两条事件路径。** 本地风险：`input → handled`，直接返回简短安全话术。普通咨询：`before_agent_start` 添加指引与公开资料 → `context` 注入偏好 → `before_provider_request` 落实预算 → 模型写出 `topics` 和 `reply` → `tool_call` 核权 → `execute` 接收正文并终止本轮。只接受工具提交的模型答复，不展示思考过程或工具外文本。对照[第 5 章][pi-ch5]、[第 6 章 §4–5][pi-ch6]。
3. **区分修改和观察。** `session.subscribe` 的 `message_end` 对照已发送的预算和上游报告的用量，`tool_execution_end` 记录成功标志。实验分支跨轮保留筛选后的两轮公开问答、归档事项、显示偏好和至多一个未答追问标记。见[离线测试](tests/test_hospital.py)和[第 7 章][pi-ch7]。

**要读追问代码，在 VS Code 搜 `Pi 追问｜`。** 对照[第 6 章 §3.2：事件菜单](https://dg-ai-notes.pages.dev/modules/pr06-events/#32-事件菜单速查)，从 [Pi 事件实现](bridge/pi.mjs) 跟下面这个例子：

- **这一轮实际问什么：** 模型写一个追问，并提交对应标记。`pi.on("agent_settled")` 收束本轮；普通答复有多个草稿或多个追问标记会被拒绝，避免下轮记错问题。若选中急症则只返回安全话术，并清空追问标记。
- **下一轮怎样听懂短答：** 患者回答“已经挂好了”时，`pi.on("context")` 把上一轮实际问的事项放在短答之前，模型据此可选“预约的是哪个科室”。这里不追加一轮模型调用，也不把“已经挂好了”当成查询本人预约的授权。
- **哪条路径不会触发结束事件：** 已在本地识别出风险时，`pi.on("input")` 直接返回 `handled`，模型循环根本不启动，所以在这个入口就把追问标记置空。Python 只核权、按计划渲染，并在成功后按账户与会话保存标记；失败不会消费旧标记。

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
| Pi 收到输入 | `pi.on("input")` | 按 Unicode 码点复查 1,200 字符上限，再检查风险。超长或命中本地风险时返回 `handled`，不上游；直接调用桥接层时超长返回 413。HTTP 通常更早拒绝。 |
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

每次模型调用前，服务按已纳入的患者需求选档。普通首问最多调用模型一次；运行中每消费一批补充，最多再调用一次。输出预算包含模型思考和工具参数。`totalTokens` 含最终一次调用的输入和输出，SSE 的 `runUsage` 汇总本次运行。默认模型为 `deepseek-flash`，可通过部署环境的 `DEEPSEEK_MODEL` 指定兼容模型。[DeepSeek 思考模式](https://api-docs.deepseek.com/guides/thinking_mode/)

### 实验分支的两轮问答与压缩

本地分支 `experiment/two-turn-compaction` 实现第二种方案。每个账户在 30 分钟有效会话中保留最近两次成功的公开目录咨询或办理追问。下一次携带同一 `sessionId` 时，这些问答作为 Pi 的 `custom` 消息恢复。历史片段只帮助理解“那边”“接下来呢”等指代，工具继续按当前请求核权。

例如患者问“轮椅在哪里？我的标记是 PRIVATE”，客服回答“无障碍坡道在东门右侧”。下轮可以看到“问：轮椅在哪里；答：无障碍坡道在东门右侧”。[筛选代码](hospital_agent/history.py) 只复制完全由公开服务词组成的问句分句，以及与所引目录逐句相符的答复片段。自由表述会降为公开主题，客服的办理追问会记为固定事项。个人预约、医疗安全分流、思考、工具参数和失败草稿都不写入问答历史。

| 时机 | 实验分支的行为 |
| --- | --- |
| 第三次公开咨询完成 | 保留最新两次的片段，更早的事项折入归档。摘要最多保留四个公开主题及三种办理追问标记。真正待答的最后一个问题仍由 `pending_clarification` 单独记录。 |
| 下次普通请求开始 | 构造历史片段，估算它们及请求主要字段的 UTF-8 字节数。历史回放预算为 1,024 字节，整份请求硬上限为 24,000 字节。任一预算预计已使用至少 80% 且有片段时，在首问前执行 `await session.compact()`。这两个数是实验的应用预算，与 DeepSeek 公布的模型 token 窗口单位不同。 |
| Pi 派发 `session_before_compact` | [注册的处理函数](bridge/history.mjs) 用公开主题和历史追问生成 `{answeredPublicTopics, askedAbout}`，沿用 Pi 算出的切点。SDK 将摘要写入本次内存会话，后续模型请求只携带摘要和当前问题等必要上下文。摘要在本地生成，模型调用数不增加。 |
| 最终答复通过校验 | Python 核对并保存归档，替换已压缩的片段；HTTP JSON 或 SSE 的 `done.historyCompacted` 为 `true` 表示这次提交了压缩结果。失败重试仍使用上次成功的历史。插话期间继续执行实际出站报文的硬上限。 |

运行以下离线用例可分别看到两轮回放和真实 SDK 压缩路径。它们使用本机模拟的 DeepSeek 接口。[集成测试](tests/test_hospital.py)

```powershell
.\.venv\Scripts\python -m unittest discover -s tests -k two_filtered -v
.\.venv\Scripts\python -m unittest discover -s tests -k native_history_compaction -v
```

## HTTP 接口与部署

### 在运行中插话、实时看同一条答复

网页和[离线问路例子](examples/native-steering.mjs)都使用原生 Pi steering。每次运行只对首问调用一次 `session.prompt()`。患者中途说“我坐轮椅”时，[Pi 适配器的 `receiveSteering()`](bridge/pi.mjs) 在同一会话执行 `await session.steer(text)`。[HTTP 集成测试](tests/test_live_run.py)检查第二次模型请求实际收到的独立用户消息、预算和预约权限。单看 SDK 的用法可运行 `node examples/native-steering.mjs`。

运行 `python -m hospital_agent serve` 后，用浏览器打开 [本地客服页](http://127.0.0.1:3100/)，输入医院的**账户令牌**（不是 DeepSeek 密钥）。例如先发“怎么到门诊？”，趁按钮显示“补充本次提问”再发“我推轮椅，从哪边进？”。浏览器里的令牌不进 URL、不存浏览器持久存储。原有 JSON 客户端继续使用 `/v1/chat`。

| 什么时候 | 项目实际执行什么 |
| --- | --- |
| 首问进入 | `POST /v1/chat/stream` 使用与普通接口相同的鉴权和输入模型，返回 SSE。首帧 `start` 给出临时 `runId`；页面为这次运行创建一条助手消息。 |
| 模型运行时补充 | 同一账户向 `POST /v1/chat/runs/{runId}/messages` 发送 `{"question":"补充内容"}`。普通补充在 Pi 确认入队后返回 202。其他账户或已释放的运行返回 404，已封口的运行返回 409。 |
| 到达下一次模型调用的边界 | `steeringMode: "all"` 让 Pi 把已到达的一批补充按顺序作为独立 user 消息送给下一次模型调用。Python 按首问和补充计算新预算，收回首问的一次性预约授权。Pi 的 `context` 钩子在消息实际进入上下文时切换策略，丢弃上一遍的候选答复。 |
| 命中风险 | 原生 `steer` 不触发 `input` 钩子。Python 检查每条补充以及它与前文的组合；命中本地规则就直接取消在途工作并返回固定话术。模型工具识别出安全主题时，适配器用 `session.clearQueue()` 清空普通补充，保留安全结果。 |
| 更新页面 | [Pi 适配器](bridge/pi.mjs) 从 `session.subscribe` 观察助手的 `message_start`、首次文本/工具参数增量和工具开始事件；仅发送固定阶段码。[Python 桥接](hospital_agent/bridge.py) 逐行转交；[页面](hospital_agent/chat.html) 用 `textContent` 原地更新同一个气泡。只有 `done` 带最终正文，`error` 不带草稿。 |

**对照教材读代码。** [源码学习第 3 章 §4.3–4.4](https://dg-ai-notes.pages.dev/modules/ch03-agent-loop/) 与 [skill 场景 F05](.agents/skills/dg-piagent/references/scenarios/F05-steer-session.md) 对应同一个时机：已发出的模型请求继续完成，Pi 在调用之间消费 steering 队列。查询工具的 `terminate: true` 结束该次工具处理；队列里有补充时，Pi 仍会开始下一遍。整个运行只创建一个 Pi 会话。`pendingClarification` 另用于跨 HTTP 轮次记住客服上次问的是哪件事。

**为什么插话也要检查？** Pi 0.83.0 的 `session.prompt(text)` 会派发扩展的 `input` 事件。在会话流式运行时调用 `session.prompt(text, { streamingBehavior: "steer" })` 同样先走这个钩子，通过后才入队；返回 `handled` 会结束这次投递。直接调用 `session.steer(text)` 则进入 `_queueSteer`，其职责是安排下一次模型调用读取这条消息。在医院网页里，[LiveRun.offer](hospital_agent/live.py) 在投递前检查新增原话和合并文本，风险分支也负责取消原来正在生成的答复。`handled` 本身只处理本次输入。在[离线示例](examples/native-steering.mjs)中可以看到两个入口实际产生的事件。

截图中的“先放空壳、再原地替换”在页面上对应 **一条助手气泡**，而不是每个 token 新增一条消息。本项目的患者正文是工具参数里的 `reply`，不是可直接展示的自由文本。因此流式展示的是**真实进度，不是未经核验的逐字医疗正文**。工具参数、思考、模型草稿都不进入进度帧；公开正文通过服务端检查或受保护分支本地核权后才整体替换。这些检查不是临床或事实准确性的保证。

**运行边界。** 每个账户仍只允许一个活动运行；一次运行最多三条普通补充，合并后的提问最多 1,200 个 Unicode 码点，整次处理共用 45 秒期限。仅最终采纳的结果写入跨轮会话。SSE 的 `done.modelCalls/totalTokens` 描述最终一遍，`done.runUsage` 汇总收到完整结果的各遍调用和用量；取消或失败的调用没有可靠用量时 `complete=false`，不能当成零费用。断开页面会取消任务并丢弃队列，不自动重连或重播患者消息。反向代理须允许 SSE、关闭响应缓冲并使读取超时大于运行期限；进程内队列仅适用于当前单 worker 部署。

`GET /healthz` 返回进程健康状态。`POST /v1/chat` 使用 `Authorization: Bearer <账户令牌>` 和 `Content-Type: application/json`。除 `question` 外，其余字段均可省略。

```json
{"question":"轮椅从哪里进？","language":"en","style":"brief","includeMyVisit":false}
```

`language` 为 `zh`（默认）或 `en`。普通咨询的风格优先级为：**患者最新原话中的明确要求 > 本次显式传入的 `style` > 同一会话已保存的风格 > 新会话默认 `detail`**。`pi.on("context")` 注入的是备用风格；DeepSeek 在同一次生成里负责理解患者原话并按要求写正文。Python 核对模型返回的风格枚举、作用范围和引文是否出自本次提问，只保存风格值，不保存引文。风格不是授权，不改变风险分流、预算或本轮预约读取权限。

例如，直接发送“门诊几点开门？一句话告诉我”即可，无须填 `style`。普通回答成功后，`replyStyle` 表示本轮采用的风格（`brief/detail/steps`），同一 `sessionId` 下一次只问“周六呢？”会沿用 `brief`。再说“只这次分步讲”则本轮为 `steps`，下一轮仍为 `brief`；说“以后详细说”则切换会话偏好。跨会话不继承。受保护的本地回复不做模型偏好识别，`replyStyle` 为 null。此字段不是对实际句数的校验。

成功响应包含 `reply`、`replyMode`（`model` / `local_safety` / `local_policy` / `local_private`）、`sources`（资料 ID）、`reasoning`、`modelCalls`、`totalTokens`、`simulated` 和 `sessionId`。`modelCalls` 统计是否请过模型，即使模型选中了敏感主题，最终正文也可能是本地回复。每个账户每分钟最多 12 个请求，同时只处理一轮；桥接任务默认最多等 45 秒。无有效模型正文不会退回目录拼接，失败返回错误。用新的密钥启动 `serve` 后，执行上面的 `ask visitor` 命令即可验真：普通公开咨询预期 `replyMode=model`、`modelCalls=1`，可结合 `totalTokens` 和服务商用量记录核对；`GET /healthz` 不能证明模型连通。

```sh
python -m unittest discover -s tests -v
docker build -t songting-hospital-agent .
docker run -d --name songting-hospital --restart unless-stopped --env-file .env -p 127.0.0.1:3100:3100 songting-hospital-agent
curl -fsS http://127.0.0.1:3100/healthz
```

**只验真实模型，不运行模拟测试：** 先用已轮换的 DeepSeek 密钥启动 `serve`，再在另一个 PowerShell 执行以下两行。此检查连续提交四次公开咨询，验证一句话正文、优先级、跨轮沿用及仅本轮覆盖，最多产生四次正常 API 用量；不读取患者预约，也不启用模拟传输。

```powershell
$env:HOSPITAL_LIVE_CHECK = "1"
.\.venv\Scripts\python -m unittest discover -s tests -p test_live_deepseek.py -v
```

本地 Python 服务与容器选一种启动即可，避免占用同一端口。生产环境可通过平台密钥管理注入 `DEEPSEEK_API_KEY` 与 `HOSPITAL_ACCOUNTS_JSON`，在容器前使用 HTTPS 网关。当前适合**单实例、单 Uvicorn worker** 部署，重启会清空会话与限流计数。公开运行演示时，应让每个调用者使用独立令牌。用于真实医院前，需要换成医院核验的数据、患者身份系统和本地急救及人工转接流程，并由院方评估风险分流效果。

2026-11-22 迁移后的 `npm audit --omit=dev` 仍报告 8 个 Node 依赖问题（3 高、3 中、2 低）。Pi 适配器沿用教材的 0.83.0，部分传递依赖由 SDK 的 shrinkwrap 固定。公网部署前应评估这些公告的可达性，并在升级 Pi 后重新验证事件、权限和出站参数。
