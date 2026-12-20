// stdin 首帧建立会话，后续每行投递补充或取消指令。stdout 回传回执、进度、用量和最终结果。
import { createInterface } from "node:readline";
import { InMemoryCredentialStore } from "@earendil-works/pi-ai";
import { DEEPSEEK_MODELS } from "@earendil-works/pi-ai/providers/deepseek.models";
import {
  createAgentSession, DefaultResourceLoader, defineTool, ModelRuntime, SessionManager, SettingsManager,
} from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { Value } from "typebox/value";
import { compactPublicHistory, MAX_INPUT_BYTES, restoreHistory } from "./history.mjs";

// Pi 追问｜同一份映射用于本轮选追问和下一轮还原上下文；只允许固定事项，不存患者原话。
const clarificationPrompts = new Map([
  ["clarify", "想了解号源、本人预约还是来院流程"],
  ["department_or_location", "想了解怎么挂号，还是已经挂号、想找报到地点"],
  ["booked_department", "已经预约的是哪个科室"],
]);

const writeFrame = frame => process.stdout.write(JSON.stringify(frame) + "\n");
const safetyTopics = ["urgent", "crisis", "medication"];

// 第 8 章 §三：限制条数和 UTF-8 字节，按完整目录条目取舍，不能截断日期、楼层或余号。
function readServices(facts, topics) {
  const lines = [], ids = [];
  const notice = "部分条目未返回，请说明资料不足。";
  for (const id of new Set(topics)) {
    if (!Object.hasOwn(facts, id)) throw Error("只能查公开目录。");
    const line = id + "=" + facts[id];
    if (ids.length === 3 || Buffer.byteLength([...lines, line, notice].join("\n")) > 512) {
      lines.push(notice);
      break;
    }
    ids.push(id);
    lines.push(line);
  }
  return { content: [{ type: "text", text: lines.join("\n") }], details: { ids } };
}

async function run(turn, commands, input) {
  // 这里缓存的是服务端预算和权限。患者消息的排队、消费和顺序由 Pi 管理。
  const policies = [turn];
  let revision = 0;
  let active = turn;
  let accepting = !turn.localTopic;
  let cancelled = false;
  // 与首问共用 policy.py 的规则。只在当前进程检查补充，不把规则写进模型报文。
  const riskRules = turn.riskRules.map(([topic, pattern]) => [topic, new RegExp(pattern, "u")]);
  function riskOf(text) {
    const normalized = text.normalize("NFKC").toLowerCase().replace(/[\p{White_Space}\p{Cf}\p{P}\u001c-\u001f]/gu, "");
    return riskRules.find(([, rule]) => rule.test(normalized))?.[0];
  }
  let acceptedText = turn.question;
  let inputResult;
  const cwd = process.cwd();
  // Pi 导读｜第 2、3 章：用内存凭据和服务端指定的模型名，不从开发机的 models.json 选模型。
  const modelRuntime = await ModelRuntime.create({ credentials: new InMemoryCredentialStore(), modelsPath: null });
  await modelRuntime.setRuntimeApiKey("deepseek", process.env.DEEPSEEK_API_KEY, { allowNetwork: false });
  const id = process.env.DEEPSEEK_MODEL || "deepseek-flash";
  const model = { ...(DEEPSEEK_MODELS[id] ?? DEEPSEEK_MODELS["deepseek-v4-flash"]), id };
  // Loopback transport is supplied by integration tests, never by the HTTP request.
  if (turn.testEndpoint) {
    if (new URL(turn.testEndpoint).hostname !== "127.0.0.1" || process.env.DEEPSEEK_API_KEY !== "test-only")
      throw Error("Invalid test transport");
    model.baseUrl = turn.testEndpoint;
  }
  const parameters = Type.Object({
    topics: Type.Array(Type.String({ enum: turn.topicIds }), { minItems: 1, maxItems: 8 }),
    reply: Type.String({ maxLength: 2000, description: "你依据所引公开条目撰写的患者正文；受保护主题填空字符串。" }),
    styleRequest: Type.Union([Type.Null(), Type.Object({
      style: Type.String({ enum: ["brief", "detail", "steps"] }),
      scope: Type.String({ enum: ["session", "turn"] }),
      quote: Type.String({ minLength: 1, maxLength: 120 }),
    }, { additionalProperties: false })], { description: "最新患者原话中的明确风格要求；无则 null。" }),
  }, { additionalProperties: false });
  const selected = new Set();
  const drafts = [];
  let readIds = null;
  let replyPlan; // 只由 Pi 的 input 或 agent_settled 事件生成，本次请求独享。
  const record = topics => {
    topics.forEach(topic => selected.add(topic));
    if (topics.some(id => safetyTopics.includes(id))) {
      accepting = false;
      session.clearQueue(); // 模型发现安全信号时，保留该次结果，普通插话不能覆盖它。
    }
  };
  const directory = defineTool({
    name: "read_services", label: "查阅公开就医资料",
    description: "仅在本轮资料缺少必要条目时单独调用一次，按优先级补查最多三项。不能查个人信息。",
    parameters: Type.Object({
      topics: Type.Array(Type.String({ enum: Object.keys(turn.publicFacts) }), { minItems: 1, maxItems: 8 }),
    }, { additionalProperties: false }),
    async execute(_id, args) {
      if (readIds) throw Error("已补查过公开目录。");
      const result = readServices(turn.publicFacts, args.topics);
      readIds = result.details.ids;
      return result; // 不设置 terminate，让 Pi 把工具结果交给下一次模型调用。
    },
  });
  const tool = defineTool({
    name: "lookup_service", label: "医院客服查询", parameters,
    description: "提交最终答复和引用主题。公开事实只取本轮提供或补查成功的条目。",
    async execute(_id, args) {
      if (!Value.Check(parameters, args) || args.topics.some(id => !turn.topicIds.includes(id))) throw Error("答复参数无效。");
      record(args.topics);
      drafts.push({ reply: args.reply.trim(), styleRequest: args.styleRequest });
      // Pi 导读｜第 5 章：模型在这一次推理中已写好 reply；terminate 省掉重复生成，不是模板渲染。
      return { content: [{ type: "text", text: "已接收本轮答复。" }], details: {}, terminate: true };
    },
  });
  const sessionManager = SessionManager.inMemory(cwd);
  const plan = restoreHistory(sessionManager, turn, [parameters, directory.parameters]);
  let replayedUsers = 0;
  let compactedHistory = null;
  const settingsManager = SettingsManager.inMemory({ steeringMode: "all", retry: { enabled: false },
    compaction: { enabled: false, keepRecentTokens: plan?.keepRecentTokens ?? 1 } });
  let inputTooLong = false;
  // Pi 导读｜第 4 章：替换默认编码助手人设，并关闭文件资源发现；开发用的 skill 不进入患者会话。
  const resourceLoader = new DefaultResourceLoader({
    cwd, agentDir: cwd, settingsManager, noSkills: true, noThemes: true, noExtensions: true,
    noContextFiles: true, noPromptTemplates: true,
    systemPromptOverride: () => turn.systemPrompt, appendSystemPromptOverride: () => [],
    extensionFactories: [pi => {
      // G02：session.compact() 派发真实扩展事件；返回 compaction 后 SDK 写入会话树，省去摘要推理。
      pi.on("session_before_compact", event => compactPublicHistory(event, turn.archive, plan));
      // 第 6 章：首问与流式补充共用 input。handled 只拦下本次输入，停止原答复要另调 abort。
      pi.on("input", ({ text, streamingBehavior }) => {
        if (streamingBehavior === "steer") {
          const combined = acceptedText + "\n" + text;
          // 先查新增原话和跨消息拆开的风险，再限普通补充。被拒绝的文本不进入下次检查。
          const intercepted = riskOf(text) ?? riskOf(combined);
          if (intercepted) inputResult = { intercepted };
          else if (policies.length > 3) inputResult = { inputStatus: 429 };
          else if ([...combined].length > turn.maxQuestionChars) inputResult = { inputStatus: 413 };
          else {
            acceptedText = combined;
            inputResult = { inputStatus: 202 };
            return { action: "continue" };
          }
          return { action: "handled" };
        }
        // 与 Python 相同，按 Unicode 码点而非 UTF-16 长度计数。handled 终止本轮，随后由桥接层报告 413。
        if ([...text].length > turn.maxQuestionChars) {
          inputTooLong = true;
          return { action: "handled" };
        }
        if (turn.localTopic) {
          // Pi 追问｜input → handled 不启动模型循环，也不会触发 agent_settled；本地安全回复不留追问。
          replyPlan = { topics: [turn.localTopic], pendingClarification: null, reply: null };
          return { action: "handled" };
        }
      });
      // Pi 导读｜第 4 章 §4.3：静态人设由 loader 提供；每轮追加服务指引、真实授权、公开主题，不拼患者原话。
      // 只传医院静态规则和本轮指引，排除 SDK 为编程场景自动附加的工作目录。
      pi.on("before_agent_start", () => ({ systemPrompt: turn.systemPrompt + "\n" + turn.dynamicPrompt }));
      // Pi 导读｜第 6 章 §5.3：context 注入偏好。最新消息可能是患者插话，也可能是目录补查结果。
      pi.on("context", ({ messages }) => {
        // Pi 已将消费的 steer 作为独立 user 消息加入上下文。只在这个边界切换预算、
        // 清除上一遍候选答复；刚到管道但尚未消费的补充不能改变在途请求。
        // 压缩后保留的历史 user 和本次首问都不能算作患者插话。
        const delivered = messages.filter(m => m.role === "user").length - replayedUsers - 1;
        if (delivered > revision) {
          revision = delivered;
          active = policies[revision];
          selected.clear();
          readIds = null;
          modelCalls = totalTokens = 0;
          drafts.length = audit.length = 0;
          if (turn.progress) writeFrame({ stage: "revised" });
        }
        const style = { brief: "直接给结论，尽量用一句话，不展开无关细节", steps: "分步说明", detail: "给出实用细节" }[turn.style];
        let note = `显示偏好（不授权）：用${turn.language === "en" ? "英文" : "中文"}回答，${style}。此风格仅为默认；若患者在最新消息中明确要求其他风格，以患者的要求为准。`;
        // Pi 追问｜context 把上轮实际选定的追问放在患者短答之前；不猜答案，不继承授权。
        const lastQuestion = clarificationPrompts.get(active.pendingClarification);
        if (lastQuestion) note += `\n上一轮客服问的是：${lastQuestion}？这只是对话背景，不是预约凭证。`;
        return { messages: [{ role: "user", content: note, timestamp: Date.now() }, ...messages] };
      });
      // Pi 导读｜第 6 章：tool_call 能在 execute 前返回 block。不能把这次核权移到只读的 subscribe。
      pi.on("tool_call", event => {
        if (event.toolName === directory.name) {
          if (readIds || !Value.Check(directory.parameters, event.input)
              || event.input.topics.some(id => !Object.hasOwn(turn.publicFacts, id)))
            return { block: true, reason: "不可查询该资料。" };
          return;
        }
        if (event.toolName !== tool.name || !Value.Check(parameters, event.input)) {
          return { block: true, reason: "工具或参数无效。" };
        }
        const denied = policies.at(-1).deniedTopics; // 一旦患者补充，立即收回首问的个人预约授权。
        if (event.input.topics.some(id => denied.includes(id))) {
          record(event.input.topics.map(id => denied.includes(id) ? "denied" : id));
          return { block: true, reason: "本轮没有该权限。" };
        }
      });
      // Pi 导读｜第 3、6 章：thinkingLevel 是 Pi 档位；此处把它和输出预算写进 DeepSeek 的实际报文。
      pi.on("before_provider_request", ({ payload }) => {
        const enabled = active.level !== "off";
        const body = { ...payload, max_tokens: active.maxTokens, thinking: { type: enabled ? "enabled" : "disabled" },
          safety_check: { level: "high" } };
        // 本项目不使用联网工具；DeepSeek 的 high 风控要求 auto 或 none。缺少有效工具答复时由应用拒绝。
        body.tool_choice = "auto";
        if (readIds) body.tools = body.tools.filter(t => t.function.name === tool.name);
        delete body.max_completion_tokens;
        if (enabled) body.reasoning_effort = active.level;
        else delete body.reasoning_effort;
        return body;
      });
      // Pi 追问｜agent_settled：等本次运行的工具调用全部结束，再决定回复及跨轮标记。
      // 这个事件不改 SDK 消息；它生成项目自己的回复计划。Python 不再二次挑选追问。
      pi.on("agent_settled", () => {
        if (cancelled) return;
        const local = ["urgent", "crisis", "medication", "restricted", "denied", "my_visit"].find(id => selected.has(id));
        if (local) {
          replyPlan = { topics: [local], pendingClarification: null, reply: null };
          return;
        }
        const topics = [...selected];
        const available = new Set([...active.prefetched, ...(readIds ?? [])]);
        if (topics.some(id => Object.hasOwn(turn.publicFacts, id) && !available.has(id))) return;
        const followups = topics.filter(id => clarificationPrompts.has(id));
        if (topics.length && drafts.length === 1 && drafts[0].reply && followups.length <= 1)
          replyPlan = { topics, pendingClarification: followups[0] ?? null, ...drafts[0] };
      });
    }],
  });
  // Pi 导读｜skill A06：自带 loader 需要显式 reload，才会加载上面的扩展工厂。
  await resourceLoader.reload();
  if (resourceLoader.getExtensions().errors.length) throw Error("Pi 扩展加载失败");
  // Pi 导读｜第 2、5、7 章：只开放公开目录补查和答复提交。
  const { session } = await createAgentSession({ modelRuntime, model, cwd, resourceLoader, settingsManager,
    sessionManager, thinkingLevel: turn.level, customTools: [tool, directory], tools: [tool.name, directory.name] });
  let modelCalls = 0;
  let oversized = false;
  let sentBudget = null, observedBudget = null, totalTokens = 0;
  const audit = [];
  const awaitingAnswer = () => modelCalls === 1 && readIds !== null && !selected.size && audit.length === 1 && audit[0];
  const stream = session.agent.streamFunction;
  session.agent.streamFunction = (model, context, options) => {
    if (plan && !compactedHistory) throw Error("历史压缩必须由本地钩子完成。");
    if (cancelled || (modelCalls && !awaitingAnswer()) || turn.localTopic || inputTooLong) throw Error("本轮禁止继续调用模型。");
    modelCalls++;
    // before_agent_start 对一次 prompt 只触发一次；steer 后在这次出站快照换上重新核权的提示词。
    if (revision) context = { ...context, systemPrompt: turn.systemPrompt + "\n" + active.dynamicPrompt };
    return stream(model, context, { ...options, maxRetries: 0, timeoutMs: 40000, maxTokens: active.maxTokens,
      async onPayload(payload, info) {
        // Pi 导读｜项目约束：先执行 Pi 的报文钩子，再量最终 JSON 的 UTF-8 字节数；这不是输出 token 上限。
        const body = (await options?.onPayload?.(payload, info)) ?? payload;
        if (Buffer.byteLength(JSON.stringify(body)) > MAX_INPUT_BYTES) {
          oversized = true;
          throw Error("模型输入超限。");
        }
        sentBudget = { level: body.thinking.type === "disabled" ? "off" : body.reasoning_effort, maxTokens: body.max_tokens };
        return body;
      },
    });
  };
  // Pi 导读｜第 6 章 §4：subscribe 观察预算与实际用量，不能修改已经发送的 level / max_tokens，也收不到 input/context。
  // 第 3 章 §4.4：患者页面只看阶段变化。绝不跨进程传 partial、delta、args 或 thinking。
  const emitted = new Set();
  let reader, inputError;
  const unsubscribe = session.subscribe(event => {
    // 只在首问真正启动后消费管道，防止启动期间的补充另开一个 Agent 循环。
    if (event.type === "agent_start" && !reader) {
      reader = receiveSteering().catch(error => {
        inputError = error;
        return stop();
      });
    }
    // 最后一个 turn 即将退出时封口。已退出的 Pi 循环不会主动消费新 steer。
    if (event.type === "turn_end" && revision === policies.length - 1 && !awaitingAnswer()) accepting = false;
    if (turn.progress && !cancelled) {
      const stage = event.type === "message_start" && event.message.role === "assistant" ? "model"
        : event.type === "message_update" && ["text_delta", "toolcall_delta"].includes(event.assistantMessageEvent?.type) ? "draft"
        : event.type === "tool_execution_start" ? "check" : null;
      if (stage && !emitted.has(stage)) {
        emitted.add(stage);
        process.stdout.write(JSON.stringify({ stage }) + "\n");
      }
    }
    if (event.type === "tool_execution_end") audit.push(!event.isError);
    if (event.type === "message_end" && event.message.role === "assistant") {
      observedBudget = sentBudget;
      if (!["error", "aborted"].includes(event.message.stopReason)) {
        const used = event.message.usage?.totalTokens ?? 0;
        totalTokens += used;
        if (turn.steering) writeFrame({ used });
      }
    }
  });
  async function stop() {
    accepting = false;
    cancelled = true;
    // Pi F04：清掉待消费的补充，再打断在途模型调用并等待会话空闲。
    session.clearQueue();
    await session.abort();
  }

  async function receiveSteering() {
    for await (const line of commands) {
      const command = JSON.parse(line);
      if (command.cancel === true) return stop();
      if (!accepting || !session.isStreaming) { writeFrame({ inputStatus: 409 }); continue; }
      const { text, policy } = command;
      // F05 的原生 steering 队列。通过 prompt 触发 input，只有放行的补充才会入队。
      inputResult = undefined;
      await session.prompt(text, { streamingBehavior: "steer", expandPromptTemplates: false });
      if (!inputResult) throw Error("未收到 Pi 输入钩子的裁决。");
      if (inputResult.inputStatus === 202) {
        policies.push(policy);
        session.setThinkingLevel(policy.level);
      }
      writeFrame(inputResult);
      if (inputResult.intercepted) return stop();
    }
  }
  try {
    // compact() 会先 abort 当前运行，所以先恢复和压缩，再开放 steer 并 prompt 首问。
    if (plan) {
      compactedHistory = (await session.compact()).details;
    }
    replayedUsers = session.state.messages.filter(m => m.role === "user").length;
    await session.prompt(turn.question, { expandPromptTemplates: false });
    accepting = false;
    if (inputError) throw inputError;
    if (cancelled) return { cancelled: true };
    if (inputTooLong) throw Object.assign(Error("提问超长。"), { status: 413, limit: "question" });
    const last = session.state.messages.at(-1);
    if (!selected.size && ["error", "aborted"].includes(last?.stopReason)) throw Error("模型调用失败。");
    if (!replyPlan || (replyPlan.reply !== null && (audit.length !== modelCalls || !audit.every(Boolean) ||
        session.state.messages.findLast(m => m.role === "assistant")?.stopReason !== "toolUse")))
      throw Error("未收到完整且有效的模型工具答复。");
    return { ...replyPlan, compactedHistory, compactedCount: plan?.count ?? 0,
      revision, modelCalls, totalTokens, budget: observedBudget, audit };
  } finally {
    accepting = false;
    input.close();
    process.stdin.destroy();
    await reader;
    unsubscribe();
    session.dispose();
    if (oversized) throw Object.assign(Error("模型输入超限。"), { status: 413 });
  }
}

try {
  const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
  const lines = input[Symbol.asyncIterator]();
  const first = await lines.next();
  const result = await run(JSON.parse(first.value), lines, input);
  process.stdout.write(JSON.stringify(result) + "\n");
} catch (error) {
  process.stdin.destroy();
  process.stdout.write(JSON.stringify({ error: error.status === 413 ? 413 : 502, limit: error.limit }) + "\n");
}
