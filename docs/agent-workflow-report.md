# 松汀医院客服智能体架构与完整工作流报告

> **当前实现入口**　[服务层](../hospital_agent/live.py) 转发患者补充。[Pi 适配器](../bridge/pi.mjs) 在同一会话调用 `session.prompt(text, { streamingBehavior: "steer" })`，先经过 `input` 钩子，再由 Pi 在模型调用之间消费。[页面](../hospital_agent/chat.html) 原地更新进度，支持停止回答。详见[实时插话与页面协议](../README.md#在运行中插话实时看同一条答复)。

> **历史版本（2026-12-03）。** 下文的行号、`render` 路径以及“模型只选主题”描述的是当时的实现，不是现行代码。2026-12-12 起，普通咨询由 DeepSeek 在 `lookup_service({topics, reply})` 中提交患者正文，Python 仅检查并返回；受保护分支例外。阅读现行架构和本轮数据边界请看 [README 框架设计](../README.md#框架设计)。

代码核对日期为 2026 年 12 月 3 日。本报告面向希望理解、维护和继续开发本项目的读者，依据当前 Python 业务代码、Pi 适配器和测试代码解释实际行为。示例中的医院、号源及预约均为虚构资料，排班快照时间为 2026 年 11 月 18 日。

## 1 整体架构

系统采用 Python 业务服务、独立 Node 子进程和 DeepSeek 模型三层结构。Python 确定谁可以查什么、这次查询使用多少推理预算，并根据本地资料生成最终回复。Node 子进程运行 Pi SDK 0.83.0，让模型把患者的多个需求转换成受约束的工具参数。

一次正常提问通常调用模型一次。模型选择主题，例如 pediatrics 和 travel，Python 再取出儿科号源与交通说明。命中本地危险规则的输入，在 Pi 的 input 事件处结束，模型调用次数为零。

```mermaid
flowchart TD
    A["命令行或其他 HTTP 客户端"] --> B["FastAPI 接收 POST /v1/chat"]
    B --> C["Python 校验身份、输入、会话、限流"]
    C --> D["生成风险判定、权限、预算、提示词"]
    D --> E["标准输入 JSON → 独立 Node 子进程"]
    E --> F["Pi 创建内存会话并触发 input"]
    F -->|本地风险命中| G["记录安全主题"]
    F -->|继续| H["注入偏好和主题摘要"]
    H --> I["设置参数、检查请求字节数"]
    I --> J["DeepSeek 返回 lookup_service 调用"]
    J --> K["Pi 校验参数、触发 tool_call、记录主题"]
    G --> L["标准输出 JSON → Python"]
    K --> L
    L --> M["Python 再次核权、读取资料并排版"]
    M --> N["更新公开主题摘要、返回 JSON、释放账户锁"]
```

**保留 Node 适配器的原因**是当前项目依赖的 Pi SDK 直接运行在 JavaScript 环境。Python 通过 asyncio.create_subprocess_exec 调用它，每轮交换一个请求对象和一个结果对象。这里使用项目自定义的标准输入输出协议，Pi 会话由 SDK 在适配器内部创建。每轮启动进程增加响应延迟，同时提供独立的会话生命周期和取消边界。[Python 进程调用](../hospital_agent/bridge.py#L19) · [Pi 会话创建](../bridge/pi.mjs#L114)

## 2 目录与文件职责

```text
D:/pi-agent11.16/
├── hospital_agent/            Python 业务包
│   ├── __init__.py            包标记和说明
│   ├── __main__.py            init、serve、ask 命令
│   ├── server.py              HTTP 接口、身份、会话、超时
│   ├── policy.py              风险、权限、预算、提示词、回复渲染
│   ├── persona.md             固定人设和不可被患者偏好覆盖的行为边界
│   ├── catalog.json           公开资料、模拟预约、固定话术
│   └── bridge.py              Pi 子进程通信和回收
├── bridge/
│   └── pi.mjs                 Pi SDK、模型接入、工具和事件
├── tests/
│   └── test_hospital.py       模拟 DeepSeek SSE 的集成测试
├── .agents/skills/dg-piagent/  开发阶段参考的作者 skill
├── .venv/                     Python 虚拟环境及依赖
├── node_modules/              Pi SDK 及 npm 依赖
├── .env                       本地模型密钥及医院账户配置
├── requirements.in            Python 直接依赖及版本范围
├── requirements.txt           Python 安装用的固定版本清单
├── package.json               Node 依赖及转发给 Python 的 npm 命令
├── package-lock.json          npm 依赖锁文件
├── Dockerfile                 Python 与 Node 容器构建
├── .dockerignore              构建上下文文件白名单
├── .gitignore                 排除密钥、环境、缓存和日志
├── README.md                  启动、接口和架构概要
└── docs/
    └── agent-workflow-report.md 本报告
```

| 文件 | 核心职责 | 阅读入口 |
| --- | --- | --- |
| __main__.py | 初始账户配置、环境变量、单 worker 服务及命令行客户端 | init 第 15 行，main 第 28 行 |
| server.py | 接收 HTTP 请求，校验身份与输入，管理每个令牌的状态和超时取消 | ChatInput 第 19 行，complete_turn 第 69 行，create_app 第 84 行 |
| policy.py | 加载资料，解析账户，识别风险，分配预算，生成提示词，核权取数及排版 | accounts_from 第 18 行，prepare_turn 第 61 行，render 第 79 行 |
| bridge.py | 传递必要环境变量和本轮数据，校验适配器结果，回收子进程 | run_pi 第 19 行 |
| pi.mjs | 接入 DeepSeek，创建工具与会话，注册扩展事件，汇总运行结果 | run 第 18 行；追问见 agent_settled 第 101 行 |
| catalog.json | 9 个公开主题、2 份模拟预约及 9 条固定回复（含追问） | directory、appointments、messages |
| test_hospital.py | 本机 HTTP 服务器模拟 DeepSeek 流式响应，验证真实 SDK 行为 | MockDeepSeek 第 17 行，测试从第 96 行开始 |

作者 skill 给开发者提供 SDK 用法和教材索引。运行中的客服通过 noSkills、noContextFiles、noPromptTemplates 等选项控制自动资源加载，医院扩展由 extensionFactories 显式注册。[资源加载配置](../bridge/pi.mjs#L50)

## 3 从启动到回复的完整工作流

### 3.1 启动

执行 python -m hospital_agent init 时，程序为访客、demo-a、demo-b 生成随机令牌。文件以独占创建方式写入，已有配置会继续沿用。执行 serve 时读取 .env，宿主环境中已存在的变量优先，随后解析账户并启动 Uvicorn，默认监听 127.0.0.1:3100。[初始化和启动](../hospital_agent/__main__.py#L15)

policy.py 被导入时读取 catalog.json，资料在 Python 内存中保存为字典。编辑资料后需要重启服务加载新内容。[资料加载](../hospital_agent/policy.py#L7)

### 3.2 普通提问

以“儿科还有号吗，推轮椅从哪里进？”为例。

| 顺序 | 实际处理 | 关键位置 |
| --- | --- | --- |
| 1 | 从 Authorization 读取令牌，查账户表确定患者或访客身份 | server.py 第 102 行 |
| 2 | 分块读取 JSON，限制请求体为 8 KiB，再校验问题及可选字段 | server.py 第 46 行 |
| 3 | 检查账户是否忙碌、每分钟调用数，以及会话归属和有效期 | server.py 第 109 行 |
| 4 | 确定显示偏好，读取最近公开主题 | server.py 第 121 行 |
| 5 | prepare_turn 判定跨主题问题，生成 high / 1200 预算及本轮提示词 | policy.py 第 61 行 |
| 6 | 设置 busy，启动 Pi 子进程，同时等待结果、断连和超时 | server.py 第 128 行 |
| 7 | Node 创建模型运行时、唯一业务工具和 Pi 内存会话 | pi.mjs 第 11 行 |
| 8 | input 通过，注入偏好和摘要，设置推理参数并检查报文大小 | pi.mjs 第 48 行 |
| 9 | DeepSeek 生成 lookup_service 调用，topics 为 pediatrics 和 travel | pi.mjs 第 24、75 行 |
| 10 | 工具记录主题并返回 terminate，适配器汇总主题和用量后结束 | pi.mjs 第 32、136 行 |
| 11 | Python 校验返回对象，render 从本地目录取出两条资料并排版 | bridge.py 第 36 行，policy.py 第 79 行 |
| 12 | 更新最近四种公开主题，返回 reply、sources 等字段，释放账户锁 | server.py 第 138 行 |

该例会返回“儿科位于 B 楼一层”和“A 楼东门坡道入口”等现有资料。A 楼到 B 楼的完整无障碍路线需要补充进资料库，当前目录只能回答已有事实。

### 3.3 特殊路径

**危险内容。** Python 的 intercept 先把命中结果写入 localTopic。Node 仍会启动并创建会话，session.prompt 触发 input 后，处理器记录安全主题并返回 handled。Python 随后渲染固定安全回复，reasoning 为 local，modelCalls 和 totalTokens 均为 0。零 token 路径仍有进程启动成本。[风险识别](../hospital_agent/policy.py#L43) · [输入事件](../bridge/pi.mjs#L56)

**个人预约。** 只有令牌对应患者且本轮 includeMyVisit 为 true 时，策略才允许 my_visit。未授权请求同时选择 my_visit 和 hours 时，工具前事件将预约主题替换成 denied，保留公开主题。Python 取数时再次核对身份和本轮同意。[动态授权](../hospital_agent/server.py#L124) · [最终核权](../hospital_agent/policy.py#L86)

**超时或断连。** complete_turn 同时等待桥接任务与断连通知。超时或断连后取消未完成任务，run_pi 在 finally 中终止仍运行的子进程并等待回收，外层再释放账户锁。强制终止由 Python 完成，正常结束才执行适配器里的 session.dispose。[取消调度](../hospital_agent/server.py#L69) · [进程回收](../hospital_agent/bridge.py#L54)

## 4 事件驱动的核心代码

事件驱动意味着先向 Pi 登记处理函数，再由 Pi 在对应阶段调用。开发者能在输入处理、系统提示词形成、请求发出和工具执行等位置介入一轮 Agent 运行。

扩展由 extensionFactories 创建，resourceLoader.reload 加载后交给 createAgentSession。noExtensions 限制自动发现的扩展，代码显式提供的医院扩展仍参与执行。[注册和加载](../bridge/pi.mjs#L54)

| 接口 | 触发时机 | 当前作用 |
| --- | --- | --- |
| pi.on("input") | session.prompt 处理输入时 | 按 Unicode 码点复查字符数；超限或本地规则命中时返回 handled，不向上游发送 |
| pi.on("before_agent_start") | 开始本轮运行前 | 在固定人设后追加本轮服务指引、预约授权开关和公开主题摘要 |
| pi.on("context") | 每次模型调用前 | 在患者原话前注入语言、样式和未答追问（如有），返回新消息列表，不改系统权限 |
| pi.on("before_provider_request") | 模型报文形成后、发送前 | 修改 thinking、reasoning_effort 和 max_tokens |
| pi.on("tool_call") | 有效工具调用执行前 | 检查参数与禁止主题，返回 block 阻止执行 |
| pi.on("agent_settled") | 一次模型运行及其工具处理全部结束 | 汇总本轮选定的主题，生成展示清单和唯一可空的追问标记，不改 SDK 消息 |
| session.subscribe | 对外广播执行事件时 | message_end 读取 assistant 用量并记录已发送的预算；tool_execution_end 读取成功标志，不拦截或修改请求 |
| streamFunction / onPayload | 实际模型调用边界 | 强制一次调用，检查最终请求的字节数 |

输入事件的实际代码如下。

```js
pi.on("input", ({ text }) => {
  if ([...text].length > turn.maxQuestionChars) {
    inputTooLong = true;
    return { action: "handled" };
  }
  if (turn.localTopic) {
    replyPlan = { topics: [turn.localTopic], pendingClarification: null };
    return { action: "handled" };
  }
});
```

Python 已识别出本地安全主题，`input` 直接生成不带追问的回复计划并返回 `handled`；这条路径不进入 `agent_settled`。固定话术随后由 Python 读取。[源码](../bridge/pi.mjs#L56)

`before_provider_request` 修改 `thinking`、`reasoning_effort` 和 `max_tokens`；`onPayload` 留下最终报文的档位和预算。`session.subscribe` 观察助手消息结束，取得这份预算和上游报告的实际用量。Python 日志只记请求 ID 和数值，不记患者原话。本地安全分流没有模型消息，也就没有预算日志。[订阅](../bridge/pi.mjs#L138) · [日志](../hospital_agent/server.py#L132)

不同事件的异常处理方式存在差异。当前 SDK 的 input 处理器异常会进入扩展错误记录，因此项目又在 streamFunction 检查 localTopic，为危险请求增加一层发送前约束。[调用边界](../bridge/pi.mjs#L121)

## 5 权限管理的四层约束

**身份层。** 服务端账户表保存“令牌 → 患者编号或 null”。请求首先按令牌查表。ChatInput 只允许 question、language、style、sessionId、includeMyVisit，严格模式和 extra="forbid" 拒绝额外 patient、role 或模型参数字段。[账户解析](../hospital_agent/policy.py#L18) · [字段约束](../hospital_agent/server.py#L19)

**提示词层。** [静态人设](../hospital_agent/persona.md)适用于每个人。动态部分分别描述“怎样回应这次提问”和“本轮可读哪些资料”：前者按紧迫情况选用简短求助指引或详细服务说明，后者只取决于已认证身份和本轮同意。若本地规则命中风险，输入钩子就结束本轮，由 Python 取相应语言的固定短回复，不必付费让模型重写。

```python
patient = accounts[token]
turn = prepare_turn(
    body.question,
    patient is not None and body.includeMyVisit,
    style,
    history,
    language,
)
```

用户在问题中写“我是管理员”，不会改变这里的布尔值。`prepare_turn` 返回提示词材料和策略字段，随后 Pi 的 `session.prompt` 才触发各事件处理函数。[授权输入](../hospital_agent/server.py#L124) · [本轮策略](../hospital_agent/policy.py#L61)

**工具层。** 未授权时 Python 将 my_visit 放进 deniedTopics，工具前事件按当前策略裁决。

```js
if (event.input.topics.some(id => turn.deniedTopics.includes(id))) {
  record(event.input.topics.map(
    id => turn.deniedTopics.includes(id) ? "denied" : id
  ));
  return { block: true, reason: "本轮没有该权限。" };
}
```

同一调用里的公开主题可以保留，个人预约主题转为拒绝说明。[源码](../bridge/pi.mjs#L85)

**取数层。** Python 最后读取预约时再次判断，使用服务端掌握的患者编号。

```python
if key == "my_visit" and consent and patient in APPOINTMENTS:
    sources.append(key)
    lines.append("本人模拟预约：" + APPOINTMENTS[patient])
```

工具参数只包含主题 ID。下一轮 includeMyVisit 默认恢复 false，授权不会进入会话摘要。[源码](../hospital_agent/policy.py#L87)

当前账户模型包括访客和绑定患者的令牌。医生或管理员角色、委托查询、令牌到期和在线撤销需要扩展身份系统。工具白名单约束模型可调用的能力，Node 子进程仍共享宿主文件权限；操作系统级沙箱需要额外机制。

## 6 工具调用与推理预算

### 6.1 唯一业务工具

lookup_service 的 topics 参数是 1–8 个主题组成的数组，每项来自 Python 生成的枚举，参数对象拒绝额外字段。

```js
const parameters = Type.Object({
  topics: Type.Array(
    Type.String({ enum: turn.topicIds }),
    { minItems: 1, maxItems: 8 }
  ),
}, { additionalProperties: false });
```

会话通过 customTools: [tool] 和 tools: [tool.name] 显式指定可用工具。正常 execute 校验参数、将主题加入 Set，然后返回 terminate: true。医院资料的读取及最终答复在 Python 的 render 中完成，模型生成的自由正文不会直接展示给患者。[schema 与 execute](../bridge/pi.mjs#L31) · [白名单](../bridge/pi.mjs#L114)

当前 SDK 先查找工具并校验 schema，再进入工具前钩子。有些无效工具或非法参数会提前被 SDK 拒绝，因此无法保证都进入项目的 unknown 分支。如果没有选中有效主题且模型执行出错，应用返回 502。

terminate 按同批工具结果判断。正常批次可直接结束；被拦截的调用可能促使 SDK 尝试继续推理，此时应用的一次调用限制会挡住第二次上游请求。已经选中的 denied 或公开主题仍可用于生成回复。

### 6.2 按需求分配推理

预算在 Python 本地选择。跨两个及以上服务主题，或命中“分别、同时、规划”等表达时使用 high；流程或预约类表达通常使用 low；其他输入使用 off。路由本身消耗零模型 token，但关键词规则可能把较简单的提问也归入 high。[预算函数](../hospital_agent/policy.py#L50)

| 场景 | reasoning | 上游参数 | 单次输出预算 |
| --- | --- | --- | --- |
| 命中本地风险规则 | local | input 阶段结束 | 0 |
| “门诊几点开门” | off | thinking.type 为 disabled | 240 tokens |
| “怎么挂号” | low | thinking.type 为 enabled，reasoning_effort 为 low | 600 tokens |
| “儿科号源和轮椅路线” | high | thinking.type 为 enabled，reasoning_effort 为 high | 1200 tokens |

before_provider_request 设置实际报文，streamFunction 关闭重试并限制一次生成。响应的 totalTokens 汇总 SDK 的总用量，输入 token 较多时会超过表中的输出预算。[报文设置](../bridge/pi.mjs#L91) · [用量统计](../bridge/pi.mjs#L142)

## 7 上下文处理与会话记忆

| 状态 | 保存位置 | 内容 | 生命周期 |
| --- | --- | --- | --- |
| HTTP 会话 | Python 的 State.chat | 会话 ID、显示偏好、最近公开主题、未答追问标记、到期时间 | 每个令牌一个，成功续聊后延长至 30 分钟 |
| Pi 会话 | 本轮 Node 子进程 | 系统提示词、本轮问题、模型和工具消息 | 一次请求后释放 |

新请求省略 sessionId 时使用空历史，成功后覆盖该令牌旧会话。带 sessionId 时必须匹配当前令牌保存的有效会话。重启会清空会话。[会话检查](../hospital_agent/server.py#L118)

### 7.1 结构化主题摘要

```python
recent = [*history, *(topic for topic in sources if topic in DIRECTORY)]
summary = list(reversed(list(dict.fromkeys(reversed(recent)))[:4]))
```

第一行合并旧主题与本轮成功返回的公开主题。第二行从最近的主题开始去重，取四个，再恢复顺序。例如旧摘要为 hours、travel，本轮为 travel、insurance，结果为 hours、travel、insurance；再查 travel 会把它移到最近位置。[源码](../hospital_agent/server.py#L138)

只保留 DIRECTORY 内的主题，my_visit 和安全话术主题被排除。原始问句、预约明细、模型思考和本轮授权均不保存进下一轮摘要，当前请求结束前仍可能短暂存在于进程内存。

### 7.2 摘要注入

`before_agent_start` 将服务指引、真实授权和公开主题摘要追加到系统提示词。随后 `context` 在患者原话之前插入一条独立消息，例如“用英文回答，直接给结论”。它来自服务端校验过的 `language/style` 枚举，只影响呈现；最终 Python 渲染也使用同一组偏好。[摘要构造](../hospital_agent/policy.py#L72) · [偏好注入](../bridge/pi.mjs#L71)

追问由 Pi 扩展决定：正常运行时，[`agent_settled`](../bridge/pi.mjs#L101) 在所有候选主题到齐后选择至多一个实际展示的追问；安全回复独占时不留标记。Python 只在成功后保存 Pi 返回的标记，不在渲染时重新选择。下次 [`context`](../bridge/pi.mjs#L71) 将它还原成上轮问的事项，辅助理解“已经挂好了”这类短答。普通回答会清空标记；失败重试不会提前消费它。标记不包含病史、预约资料或患者原话，也不授予读取权限。

### 7.3 数据传递范围

| 边界 | 传递信息 |
| --- | --- |
| 客户端 → Python | 令牌、问题、sessionId、偏好、本轮同意 |
| Python → Node 标准输入 | 问题、提示词、摘要、上轮未答追问标记、主题枚举、禁止主题、风险结果、推理预算 |
| Python → Node 环境变量 | DeepSeek 密钥、模型名及必要系统或代理变量 |
| Node → DeepSeek | 当前问句、构建后的提示词、工具 schema、推理参数 |
| Node → Python | 可展示主题 ID、本轮追问标记（可空）、生成次数、已发送的推理档位和输出上限（本地分流为空）、token 用量、工具执行成功标志 |
| Python → 客户端 | 根据本地资料生成的正文、来源、用量及 sessionId |

应用主动传给 Node 的数据中不含账户表或预约明细。患者自行写在 question 中的姓名、症状等内容仍属于当前问句，通过本地检查后会被发送给模型服务。当前未对问句执行通用个人信息脱敏。

## 8 输入上限、异常和资源释放

| 限制 | 实际范围 | 代码位置 |
| --- | --- | --- |
| 8 KiB | 接收中的 HTTP 请求体字节数 | server.py 第 53 行 |
| 1200 字符 | question 字段长度 | server.py 第 21 行 |
| 15 秒 | 读取请求体的期限 | server.py 第 51 行 |
| 12 次每分钟 | 单令牌固定窗口计数 | server.py 第 114 行 |
| 同账户一轮 | busy 标志限制正在处理的请求 | server.py 第 109 行 |
| 45 秒 | 等待桥接结果的期限 | server.py 第 69、84 行 |
| 40 秒 | 传给模型 SDK 的请求超时选项 | pi.mjs 第 110 行 |
| 24,000 字节 | 序列化后的模型报文，包含提示词及工具 schema | pi.mjs 第 114 行 |
| 一次模型生成 | 拦截第二次底层 streamFunction 调用 | pi.mjs 第 108 行 |

45 秒从桥接阶段开始计算，之前还可能花时间读取请求体，取消后也需要等待进程回收。因此客户端观察到的总耗时可能超过 45 秒。不同令牌可以分别启动子进程，当前并发限制以单账户为单位。

HTTP 明确定义了 400 字段错误、401 身份无效、404 会话无效、408 请求读取超时、409 账户忙碌、413 体积超限、415 内容类型无效、429 频率超限、502 上游或适配器失败、504 桥接超时或取消。断开的客户端通常已经无法接收返回体。

适配器将异常缩减为 413 或 502，Python 再转换为统一 ServiceError。标准错误重定向到 DEVNULL，减少内部详情外泄，同时也减少运行故障的诊断信息。工具审计只记录 requestId 与成功标志。[异常及进程处理](../hospital_agent/bridge.py#L25)

## 9 部署组成与接口

Dockerfile 先在 Node 阶段安装锁定的 Pi 依赖，再把 Node 可执行文件及依赖复制到 Python 3.12 镜像。运行用户为 nobody，启动命令为 python -m hospital_agent serve。构建白名单只包含运行代码和依赖清单，密钥从运行环境注入。[Dockerfile](../Dockerfile#L1)

GET /healthz 返回 Python 服务存活状态。它未调用模型或试跑适配器，DeepSeek 密钥有效性需要实际请求才能验证。

POST /v1/chat 接收以下结构，令牌放在 Authorization 请求头。

```json
{
  "question": "儿科还有号吗，推轮椅从哪里进？",
  "style": "steps",
  "language": "zh",
  "includeMyVisit": false
}
```

| 返回字段 | 意义 |
| --- | --- |
| sessionId | 下一轮续聊时原样传回 |
| simulated | 固定为 true，说明使用模拟资料 |
| reply | Python 根据本地资料生成的正文 |
| sources | 成功使用的资料 ID，如 pediatrics、travel 或 my_visit |
| reasoning | local、off、low 或 high |
| modelCalls | 适配器报告的模型生成次数 |
| totalTokens | SDK 汇总的模型用量 |

当前服务使用单 Uvicorn worker，会话、限流及 busy 状态均保存在进程内。多实例部署需要共享状态及并发控制。面向真实患者时，还需要用真实表达评估风险分流效果；现有关键词规则会有误判与漏判。

## 10 测试覆盖与推荐阅读顺序

以下测试通过本机模拟端点驱动真实 Pi SDK，不需要真实 DeepSeek 密钥。

| 测试函数 | 覆盖内容 | 起始行 |
| --- | --- | --- |
| test_input_event_short_circuits | 风险输入零上游调用，普通药房查询通过 | 96 |
| test_actual_outbound_payload | 三档预算、唯一工具、偏好、去重及真实出站参数 | 106 |
| test_identity_and_consent | 本人预约、单轮同意、跨账户续聊和私人数据隔离 | 131 |
| test_request_limits | 非法字段、类型、长度、请求体和身份 | 145 |
| test_summary | 最近四种公开主题及原始问句不回放 | 153 |
| test_semantic_risk_and_provider_errors | 安全主题优先、自由正文不展示、上游失败后的再次请求 | 161 |
| test_serialized_model_input_limit | 过大模型报文在发送前被拒绝 | 172 |
| test_process_failure_timeout_and_disconnect_release_account | 子进程异常、超时、断连、回收及账户锁释放 | 182 |
| test_static_and_dynamic_policy | 人设固定，本轮服务指引变化，权限不随之放开 | 214 |
| test_pi_input_limit_counts_unicode_codepoints | 绕过 HTTP 直测 Pi input；1,200 个 emoji 放行，1,201 个拒绝且零出站 | 221 |
| test_preferences_and_risk_priority | 英文、直接回答、续聊偏好与本地风险优先级 | 236 |
| test_pending_question_reaches_pi_context_and_is_consumed | 连续追问、标记替换、问题解决后清除；检查真实出站消息不回放上轮原话 | 250 |
| test_pi_events_finalize_followup_before_python_render | 直接验证真实 Pi 输出：合并两次工具调用、只留一个追问、后到的安全主题优先、无工具时回退追问 | 276 |
| test_pending_question_scope_and_safety_precedence | 换话题、跨账户、过期、伪造标记、本地或模型安全分流、失败重试 | 291 |

测试使用模拟 DeepSeek 响应驱动真实 Pi SDK，可以验证模型返回某个主题后的应用行为。真实模型理解复杂问句的准确率还需要另外评测。[测试文件](../tests/test_hospital.py#L17)

阅读代码时，先从 __main__.py 找服务入口，再读 server.py 中 chat 路由，沿 prepare_turn → run_pi → Pi 事件与工具 → render 走完一轮，最后查看摘要更新和取消逻辑。教材第 2 章对应会话结构，第 4 章对应提示词，第 5 章对应工具，第 6 章对应事件，第 7 章对应服务化。[本地 SDK skill](../.agents/skills/dg-piagent/SKILL.md)
