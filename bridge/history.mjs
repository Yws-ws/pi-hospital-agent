import { collectEntriesForBranchSummary, estimateTokens } from "@earendil-works/pi-coding-agent";

export const MAX_INPUT_BYTES = 24_000;
const HISTORY_BYTES = 1024;
const exchangeType = "hospital-public-answer";
const bytes = value => Buffer.byteLength(JSON.stringify(value), "utf8");

function summarize(archive, answers) {
  const topics = [...(archive?.answeredPublicTopics ?? []), ...answers.flatMap(a => a.topics)];
  const asked = [...(archive?.askedAbout ?? []), ...answers.map(a => a.askedAbout).filter(Boolean)];
  return { answeredPublicTopics: [...new Set(topics.reverse())].slice(0, 4).reverse(), askedAbout: [...new Set(asked)] };
}

export function restoreHistory(manager, turn, toolParameters) {
  const records = turn.exchanges ?? [];
  // 资料缺项等答复不会生成可回放的问答。即使两轮都已归档，首问仍可作为分支起点。
  if (turn.localTopic || (!records.length && !turn.returnTo)) return null;
  // 第 8 章 §六：用已校验的首问或点名的旧目标作为本次内存树的根。
  const root = turn.returnTo && manager.appendCustomMessageEntry("hospital-public-subject",
    (turn.returnLabel ?? "首次公开咨询") + "：" + JSON.stringify(turn.returnTo), false);
  const texts = records.map(({ question, answer }) => ["历史公开问答\n问：" + question, "已核实的历史答复：" + answer]);
  const starts = records.map(({ topics, askedAbout }, i) => {
    const id = manager.appendMessage({ role: "user", content: [{ type: "text", text: texts[i][0] }], timestamp: Date.now() });
    manager.appendCustomMessageEntry(exchangeType, texts[i][1], false, { topics, askedAbout });
    return id;
  });
  if (root) {
    const { entries } = collectEntriesForBranchSummary(manager, manager.getLeafId(), root);
    const answers = entries.filter(e => e.type === "custom_message" && e.customType === exchangeType);
    const details = summarize(turn.archive, answers.map(e => e.details));
    manager.branchWithSummary(root, JSON.stringify(details), details);
    return null; // 旧路径已退出模型上下文，无需再次生成压缩摘要。
  }

  const requestBytes = bytes([turn.systemPrompt, turn.dynamicPrompt, turn.question, toolParameters, texts, turn.memory]);
  if (requestBytes < 0.8 * MAX_INPUT_BYTES && bytes(texts) < 0.8 * HISTORY_BYTES) return null;

  // 第 9 章 §三：Pi 从尾部反向累计 token。多保留答复之前的一个 token，
  // 使 SDK 的 firstKeptEntryId 正好落在最近的 user 上，整对保留。
  const withSummary = [summarize(turn.archive, records.slice(0, -1)), texts.at(-1)];
  if (records.length > 1 && bytes(withSummary) < 0.8 * HISTORY_BYTES) {
    const answer = manager.buildSessionContext().messages.at(-1);
    return { count: records.length - 1, firstKept: starts.at(-1), keepRecentTokens: estimateTokens(answer) + 1 };
  }
  // 只有一轮或最后一轮本身过大时整轮归档。当前首问随后才通过 prompt 写入。
  const firstKept = manager.appendCustomMessageEntry("hospital-history-boundary", "历史仅供参考，本轮以当前提问和授权为准。", false);
  return { count: records.length, firstKept, keepRecentTokens: 1 };
}

export function compactPublicHistory({ preparation }, archive, plan) {
  const answers = preparation.messagesToSummarize.filter(m => m.role === "custom" && m.customType === exchangeType);
  if (!plan || preparation.isSplitTurn || preparation.firstKeptEntryId !== plan.firstKept || answers.length !== plan.count)
    return { cancel: true };
  const details = summarize(archive, answers.map(m => m.details));
  return { compaction: {
    summary: JSON.stringify(details), details,
    firstKeptEntryId: preparation.firstKeptEntryId,
    tokensBefore: preparation.tokensBefore,
  } };
}
