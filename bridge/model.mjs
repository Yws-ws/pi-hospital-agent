import { InMemoryCredentialStore } from "@earendil-works/pi-ai";
import { DEEPSEEK_MODELS } from "@earendil-works/pi-ai/providers/deepseek.models";
import { ModelRuntime } from "@earendil-works/pi-coding-agent";

// 每个进程独立持有凭据和模型，不加载本机的 models.json。测试地址只允许本机模拟服务。
export async function hospitalModel(testEndpoint) {
  const modelRuntime = await ModelRuntime.create({ credentials: new InMemoryCredentialStore(), modelsPath: null });
  await modelRuntime.setRuntimeApiKey("deepseek", process.env.DEEPSEEK_API_KEY, { allowNetwork: false });
  const id = process.env.DEEPSEEK_MODEL || "deepseek-flash";
  const model = { ...(DEEPSEEK_MODELS[id] ?? DEEPSEEK_MODELS["deepseek-v4-flash"]), id };
  if (testEndpoint) {
    if (new URL(testEndpoint).hostname !== "127.0.0.1" || process.env.DEEPSEEK_API_KEY !== "test-only")
      throw Error("Invalid test transport");
    model.baseUrl = testEndpoint;
  }
  return { modelRuntime, model };
}
