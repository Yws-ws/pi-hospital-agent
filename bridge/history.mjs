export const MAX_INPUT_BYTES = 24_000;
const HISTORY_BYTES = 1024;
const exchangeType = "hospital-public-exchange";
const bytes = value => Buffer.byteLength(JSON.stringify(value), "utf8");

export function restoreHistory(manager, turn, toolParameters) {
  const records = turn.exchanges ?? [];
  if (turn.localTopic || !records.length) return false;
  const texts = records.map(({ question, answer }) => "历史公开问答\n问：" + question + "\n答：" + answer);
  records.forEach(({ topics, askedAbout }, index) => {
    manager.appendCustomMessageEntry(exchangeType, texts[index], false, { topics, askedAbout });
  });
  // 应用按 UTF-8 字节预估首问的压力。预检留出余量，真正出站报文仍执行 24,000 字节硬上限。
  const requestBytes = bytes([turn.systemPrompt, turn.dynamicPrompt, turn.question, toolParameters, texts]);
  if (bytes(texts) < 0.8 * HISTORY_BYTES && requestBytes < 0.8 * MAX_INPUT_BYTES) return false;
  // Pi 必须保留一个有效的切点。keepRecentTokens=1 让它保留这条边界，
  // 把前面的问答整对交给 session_before_compact，当前患者问题尚未加入会话。
  manager.appendCustomMessageEntry("hospital-history-boundary", "历史仅供参考，本轮以当前提问和授权为准。", false);
  return true;
}

export function compactPublicHistory({ preparation }, archive) {
  const exchanges = preparation.messagesToSummarize
    .filter(message => message.role === "custom" && message.customType === exchangeType);
  if (!exchanges.length) return { cancel: true };
  const topics = [...(archive?.answeredPublicTopics ?? []), ...exchanges.flatMap(m => m.details.topics)];
  const asked = [...(archive?.askedAbout ?? []), ...exchanges.map(m => m.details.askedAbout).filter(Boolean)];
  const answeredPublicTopics = [...new Set(topics.reverse())].slice(0, 4).reverse();
  const details = { answeredPublicTopics, askedAbout: [...new Set(asked)] };
  return { compaction: {
    summary: JSON.stringify(details), details,
    firstKeptEntryId: preparation.firstKeptEntryId,
    tokensBefore: preparation.tokensBefore,
  } };
}
