# 松汀医院客服智能体 · 记忆模型实验

本分支 `codex/hospital-memory-retrieval` 从记忆模型版本 `871363a` 建立。所有医院资料和预约都是模拟数据。适合演示导诊、服务查询与多轮交互，尚未接入医院生产系统。

## 一分钟项目介绍

患者问“有没有可以代步的设备”，得到轮椅借用指引。接着咨询挂号、医保和药房，最后说“回到最开始的问题”。即使最初的问答已退出短期窗口，客服仍可根据保留的首问目标，重新查阅本轮公开资料。患者若在回答过程中补充要求，Pi 会在下一次模型调用时把补充作为独立消息处理。

项目用 Python 和 FastAPI 负责会话、权限和最终校验，用 Node.js 运行 Pi SDK 0.83.0。两个模型节点共享 DeepSeek 配置，各自使用独立进程和调用预算。客服节点可读公开目录并生成正文。记忆节点在后台提取服务目标，只看筛选后的公开问答，没有工具，也不能修改患者可见的答复。

## 一、整体架构

```mermaid
flowchart TD
    UI[网页 SSE 或 CLI] --> API[FastAPI 验证身份与会话]
    API --> P[按本轮问题计算权限、风险、预算和目录预取]
    P --> T[Pi 内存会话重建公开历史]
    T --> IN{input 检查}
    IN -->|命中风险| SAFE[本地短回复]
    IN -->|放行| CTX[提示词、相关记忆、偏好和追问]
    CTX --> A[客服模型]
    A -->|缺资料| R[read_services 只读补查一次]
    R --> A
    A --> L[lookup_service 提交答复与引用]
    L --> V{Python 最终检查}
    V -->|私有或受保护| LOCAL[本地核权与受保护回复]
    V -->|失败| ERR[保留上次成功状态]
    V -->|通过| OK[提交本轮公开问答]
    OK --> OUT[HTTP 或 SSE 最终结果]
    SAFE --> OUT
    LOCAL --> OUT
    OK -.首问或旧记录即将移出.-> FILTER[仅允许的问句和目录原句]
    FILTER --> B[记忆模型 无工具]
    B --> CHECK[按记录校验目标和已答子集]
    CHECK --> STORE[首问另存与最近四条目标摘要]
    STORE -.后续请求.-> P
    UI -->|答复期间补充| S[同一个 Pi 会话的流式 prompt]
    S --> IN
```

### 顺着一轮请求读代码

| 阶段 | 入口 | 关键动作 |
| --- | --- | --- |
| 1. 接收 | [server.py](../hospital_agent/server.py) 的 `chat` | 鉴权、限流、验证 `sessionId`。每个账户一个会话，连续 30 分钟未更新后失效。 |
| 2. 决策 | [policy.py](../hospital_agent/policy.py) 的 `prepare_turn` 和 `budget` | 区分风险和普通咨询，选取最多三个预取目录项。静态边界取自 [persona.md](../hospital_agent/persona.md)，个人预约读取还要满足本人身份和当轮授权。 |
| 3. 重建历史 | [history.mjs](../bridge/history.mjs) 的 `restoreHistory` | 按成对的 user 和 custom 消息恢复最近两轮公开内容。普通路径按预算触发整轮压缩；点名旧话题时先选择树根并分叉。 |
| 4. 组织请求 | [pi.mjs](../bridge/pi.mjs) | `before_agent_start` 拼系统提示，`context` 加语言、偏好、追问和相关摘要。`before_provider_request` 把 Python 选好的档位写进实际模型请求。`session.subscribe` 观察用量和工具执行结果。 |
| 5. 查资料与答复 | [pi.mjs](../bridge/pi.mjs) 的两个 `defineTool` | `read_services` 最多补三项，返回完整条目，总预算 512 字节。`tool_call` 核权，`lookup_service` 提交引用、正文、风格。`agent_settled` 形成最终候选。 |
| 6. 展示 | [live.py](../hospital_agent/live.py) 与 [chat.html](../hospital_agent/chat.html) | 网页在同一个气泡展示进度，收到 `done` 后展示校验过的正文。停止会清理队列和当前运行。失败或取消不写本轮记忆。 |
| 7. 提取记忆 | [server.py](../hospital_agent/server.py) 的 `finish` → [history.py](../hospital_agent/history.py) → [memory.py](../hospital_agent/memory.py) | 核验答复和归档，再筛选公开片段。主请求不等待记忆模型。每个会话同时只运行一个摘要任务。 |
| 8. 再次使用 | [memory.mjs](../bridge/memory.mjs) 与 [memory.py](../hospital_agent/memory.py) | `ModelRuntime.completeSimple` 单次生成 JSON。Python 整批校验后写入内存。下一次普通提问最多取两条相关摘要，显式回访可把一条摘要作为树根。 |

### 一条摘要怎样产生

患者输入“有没有可以代步的设备？我的编号是 PRIVATE”。假设客服引用 `travel` 并答“轮椅可在一层服务台借用”。[筛选器](../hospital_agent/history.py) 仅保留词表内的完整问句和可在目录中逐句匹配的答复。以下为记忆模型接收的一批示例数据。

```json
[{
  "question": "有没有可以代步的设备",
  "answer": "轮椅可在一层服务台借用",
  "topics": ["travel"],
  "askedAbout": null,
  "choices": ["轮椅借用", "无障碍坡道", "停车位置", "医院入口"]
}]
```

模型结合问题与答复选择目标，判断哪些已覆盖。即便同一目录还介绍了停车和坡道，也不应把它们全算作患者的诉求。一个合格的候选结果如下。

```json
{"items":[{"goals":["轮椅借用"],"answered":["轮椅借用"]}]}
```

Python 验证条数和字段，要求每条至多三个目标，且 `answered` 必须属于 `goals`。目录 ID 和追问码由服务端提供。只有标题、没有可核实答复片段时，服务端将 `answered` 清空。保存结果如下。

```json
{"topics":["travel"],"focus":["轮椅借用"],"answered":["轮椅借用"],"open":[],"askedAbout":null}
```

`open` 表示当时未确认答复覆盖的目标。它不能启动工具，也不会自动变成下次追问。若模型写入 `my_visit`、额外指令、跨目录目标或无效格式，整批拒绝。即使符合格式，模型也可能选错同一目录下的目标，实际回答仍须查本轮资料。普通客服模型会收到患者当轮原话，演示请使用虚构信息。

## 二、一次可复现的实践

### 启动和观察

1. 在本分支目录按 [README 的本地运行步骤](../README.md#本地运行) 安装依赖，初始化本目录的 `.env`。使用新的服务端密钥，不把模型密钥填到网页。
2. 运行 `python -m hospital_agent serve`，在浏览器打开 `http://127.0.0.1:3100/`，填入模拟访客的服务访问令牌。也可以在另一个已激活虚拟环境的终端执行下列命令。

```powershell
$first = python -m hospital_agent ask visitor "有没有可以代步的设备？" | ConvertFrom-Json
$first | Select-Object reply, sources, sessionId, memoryStatus, modelCalls, totalTokens
python -m hospital_agent ask visitor "几点开门？" $first.sessionId
python -m hospital_agent ask visitor "回到最开始的问题，在哪里借？" $first.sessionId
```

3. 首轮响应的 `memoryStatus=scheduled` 说明任务已提交。等服务日志出现 `memory_llm` 且 `status=ok`、`notes` 大于零，再演示回访。若任务尚未完成，下一轮直接使用已有状态。直接调用 `create_app` 的测试或嵌入方需显式传入 `memory_model=summarize_public`。CLI 的 `serve` 默认传入该函数。
4. 另开会话做对照。启动服务前设置 `$env:HOSPITAL_MEMORY_LLM="0"` 可关闭后台模型，设为 `"1"` 再重启可开启。两种模式都保留原有整轮压缩、首问本地摘要、授权检查和 Pi 插话。

### 十轮回访演示

以下对应 [test_long_chat_batches_and_revisits_multiple_public_goals](../tests/test_memory.py) 的受控输入。测试固定了主题和摘要返回值，按顺序等后台任务完成。真实模型可能选择不同的合格目标，也可能返回空摘要。

| 轮次 | 患者说 | 系统状态和观察点 |
| --- | --- | --- |
| 1 | 有没有可以代步的设备？我的编号是 PRIVATE | 预取不足时可以补查交通条目。首问生成“轮椅借用”，标记 PRIVATE 从摘要输入移除。 |
| 2 | 几点开门 | 短期窗口保留第 1、2 轮，不增加摘要调用。 |
| 3 | 医保费用 | 第 1 轮已提交过，退出窗口时跳过重复摘要。 |
| 4 | 怎么挂号 | 第 2 轮即将移出，将旧窗口的第 2、3 轮合成一批，得到服务时间和医保目标。 |
| 5 | 药房在哪里 | 第 3 轮已提交过，跳过。 |
| 6 | 口腔科在哪里 | 第 4、5 轮合批。第 1 轮已退出最近四条摘要，首问单独保留。 |
| 7 | 回到最开始的问题 | 以“轮椅借用”重建树根。原分支只保留公开主题和追问码。第 6 轮进入摘要，服务时间退出最近四条。 |
| 8 | 再说之前的医保结算 | 命中仍在窗口内的目标并分叉，优先预取医保条目。 |
| 9 | 再说之前的服务时间 | 相应摘要已退出，不恢复旧分支。可按新问题重新查目录。 |
| 10 | 再说之前的停车位置 | 不能用同属 `travel` 的轮椅目标冒充停车咨询。重新查公开资料。 |

**第 3、5 轮为什么没有新摘要任务？** 触发条件是旧窗口中有未提交的公开问答即将移出。第 3 轮移出的第 1 轮在首问时已经提交。第 5 轮移出的第 3 轮在第 4 轮已经与第 2 轮合批提交。第 3、5 轮本身仍被保留，在本例中分别于第 4、6 轮送去摘要。压缩或分叉可能改变这个节奏。`submitted` 表示已调度，实际结果以后台日志为准。

### 本地向量检索

1. [server.py](../hospital_agent/server.py) 在每次 HTTP 首问时选择分支。“回到最开始的问题”优先用单独保留的首问，同一运行中的插话仍由 Pi 原生 steering 处理。
2. [memory.py](../hospital_agent/memory.py) 的 `recall` 只为有明确回指的请求检索。先用目标名称与别名，例如“代步设备”匹配“轮椅借用”。若同一条记忆还有其他目标，选中分支时只带回匹配部分。未命中时，不把同一目录下的其他摘要注入本次回访。
3. 对尚未识别的简短回访，[retrieval.py](../hospital_agent/retrieval.py) 可调用本地多语言 MiniLM 编码。启动时只缓存公开目标和较长别名向量，患者问题的向量只用于当次计算。按目标取最高余弦相似度，第一名至少 0.70 且领先第二个不同目标至少 0.10 才采纳。阈值是本项目的实验参数，仍可能误判。
4. 检索比较整个公开目录，随后检查当前会话是否实际保留了该目标。例如只问过轮椅，却要求“再说把汽车放在哪”，即使识别出停车目标，也不会用轮椅候选替代。未命中可以作为新咨询重新查目录。向量检索不调用 DeepSeek，不改变授权。

在完成 README 的基础依赖安装后，可选用下列 PowerShell 命令准备向量检索。仅准备权重时需要访问模型仓库。标准安装和默认 Docker 镜像都可以只用名称与别名。服务端启动不下载权重，模型不可用时会回退。

```powershell
uv pip install --python .\.venv\Scripts\python.exe -r requirements-embeddings.txt
.\.venv\Scripts\python.exe -c "from huggingface_hub import snapshot_download; from hospital_agent.retrieval import MODEL_ID; snapshot_download(MODEL_ID, allow_patterns=['*.json','model.safetensors','*.model','*.txt'])"
$env:HF_HUB_OFFLINE="1"
$env:OMP_NUM_THREADS="2"
$env:HOSPITAL_EMBEDDING_CHECK="1"
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_retrieval.py -v
```

[检索测试](../tests/test_retrieval.py) 会用本地模型验证词表之外的“辅助出行的器具”“把汽车放在哪”“到哪里领药”，并检查含糊表达、相近得分、不可用模型和跨账户请求。记忆摘要本身仍由前述独立模型生成，仅保存在当前有效会话内。

### 运行中补充和个人信息

在网页提交“门诊怎么走”，等助手进入运行状态后追加“我坐轮椅”。服务把补充送到同一会话的 `session.prompt(text, { streamingBehavior: "steer" })`，先通过 `input`，再由 Pi 在下一次模型调用时消费。界面会刷新进度，只有最终成功的一遍可以写入历史。输入命中风险时运行中止，改用本地安全提示。

用模拟患者身份运行 `python -m hospital_agent ask demo-a "我的预约" --include-my-visit`。再次查询时即使带有相同的 `sessionId`，也必须重新提供本轮授权。个人预约明细不会送给记忆模型。不要把真实患者信息用于此演示。

## 三、项目亮点和验证方法

- **两个模型节点各有职责。** 客服根据问法选择关闭思考、低推理或高推理，最大输出分别为 240、600、1,200 token。记忆模型关闭思考，最多输出 240 token，无工具、无重试，服务端总等待上限 10 秒。记忆节点失败时患者可继续咨询。
- **将压缩与回访分开。** [G02](../.agents/skills/dg-piagent/references/scenarios/G02-custom-compaction.md) 对应 Pi 的 `session.compact()` 和 `session_before_compact`。触发线是 1,024 字节历史或 24,000 字节请求预算的 80%，尽量在历史 user 消息处切分。两者均为应用的 UTF-8 字节预算。[G03](../.agents/skills/dg-piagent/references/scenarios/G03-auto-summarize.md) 启发了独立提取目标的做法，本项目在服务端验收后才调度。回访用 `collectEntriesForBranchSummary` 与 `branchWithSummary`，分支摘要仍由本地代码产生。
- **把隐私边界做成测试。** 先按公开词表和原句筛选，再限制摘要允许写入的值。用伪造标记、越权输出、中断和跨账户场景检查历史污染。公开白名单会丢掉未覆盖的说法。这是召回率与数据最小化之间的取舍。
- **能单独核对成本。** `modelCalls` 和 `totalTokens` 只描述最终采纳的客服推理，SSE `runUsage` 描述整次客服运行。后台摘要另看 `memory_llm` 日志。十轮测试中前六轮产生三批摘要，不代表整体 token 或费用减少一半。应对同一批问题比较总用量、回访命中率和用户等待时间。

### 可用于简历或项目答辩的表述

> 基于 FastAPI、Pi SDK 和 DeepSeek 开发双语医院客服原型，支持公开导诊、模拟预约核权和流式插话。通过 Pi 事件钩子控制推理预算与工具权限，结合两轮公开问答、整轮压缩及后台模型摘要，实现首问回访和近期目标检索。搭建本地模拟模型服务，验证真实 SDK 报文、会话隔离、越权摘要拒绝及故障回退。

在安装好依赖的项目根目录执行以下离线验证。真实模型检查需按 README 单独启用，可能产生费用。

```powershell
python -m unittest discover -s tests -p test_memory.py -v
python -m unittest discover -s tests -q
```

演示环境使用单个 worker，记忆只存在服务进程内。正式接入前还需真实机构的目录和身份系统、数据处理审批、人工转接流程与上线评测。当前材料不主张临床有效性或生产性能。
