// 离线演示：真实 Pi 会话和队列，只有模型回复是模拟的。没有 HTTP、工具或预约权限。
import assert from "node:assert/strict";
import { fauxProvider, fauxAssistantMessage, InMemoryCredentialStore, InMemoryModelsStore } from "@earendil-works/pi-ai";
import { createAgentSession, DefaultResourceLoader, ModelRuntime, SessionManager, SettingsManager } from "@earendil-works/pi-coding-agent";

const model = fauxProvider();
const runtime = await ModelRuntime.create({ modelsPath: null, modelsStore: new InMemoryModelsStore(),
  credentials: new InMemoryCredentialStore(), allowModelNetwork: false });
runtime.registerNativeProvider(model.provider);
const settingsManager = SettingsManager.inMemory();
const observedInputs = [];
const blocked = "测试拦截";
const resourceLoader = new DefaultResourceLoader({ cwd: process.cwd(), agentDir: process.cwd(), settingsManager,
  noExtensions: true, noSkills: true, noContextFiles: true, noThemes: true, noPromptTemplates: true,
  systemPromptOverride: () => "你是虚构医院的问路客服。", appendSystemPromptOverride: () => [],
  extensionFactories: [pi => pi.on("input", ({ text }) => {
    observedInputs.push(text);
    if (text === blocked) return { action: "handled" };
  })] });
await resourceLoader.reload();
const { session } = await createAgentSession({ model: model.getModel(), modelRuntime: runtime,
  sessionManager: SessionManager.inMemory(), settingsManager, resourceLoader, tools: [] });

const first = "门诊从哪里进？";
const extra = "我推轮椅，请告诉我坡道在哪里。";
const questions = ctx => ctx.messages.filter(m => m.role === "user").map(m =>
  typeof m.content === "string" ? m.content : m.content.map(block => block.text).join(""));

// 模拟模型第一遍尚未返回时，患者在页面按下「补充」；放在此处是为了不靠定时器猜时机。
model.setResponses([
  async ctx => {
    // 同一运行中对照两个入口：prompt 会先派发 input，handled 结束这次投递。
    await session.prompt(blocked, { streamingBehavior: "steer", expandPromptTemplates: false });
    await session.steer(extra);                       // 入队；不会改写正在处理的 ctx。
    assert.deepEqual(questions(ctx), [first]);
    console.log("第一遍看到：", questions(ctx));
    return fauxAssistantMessage("从松汀路东门进入 A 楼。");
  },
  ctx => {
    assert.deepEqual(questions(ctx), [first, extra]); // Pi 内核在两遍之间取出 pending。
    console.log("第二遍看到：", questions(ctx));
    return fauxAssistantMessage("从松汀路东门进 A 楼，入口右侧有无障碍坡道。");
  },
]);

try {
  await session.prompt(first);                        // 整个例子只启动一个 Agent 循环。
  assert.equal(model.state.callCount, 2);
  assert.deepEqual(observedInputs, [first, blocked]); // 直接 steer 的 extra 绕过 input。
  console.log("input 钩子收到：", observedInputs);
  console.log("模拟客服最终答复：", session.state.messages.at(-1).content[0].text);
} finally {
  session.dispose();
}
