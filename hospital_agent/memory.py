"""Session-local public intent summaries. The model cannot create facts or grant access."""
import asyncio
import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass, field

from .bridge import ADAPTER, model_env
from .policy import DIRECTORY, SERVICE_HINTS

log = logging.getLogger("uvicorn.error")

# 允许同一目录下有多种目标。模型负责挑选、排序和判断哪些已回答，不能自由写入病人信息。
GOALS = {
    **{k: [entry["title"]] for k, entry in DIRECTORY.items()},
    "travel": ["轮椅借用", "无障碍坡道", "停车位置", "医院入口"],
    "registration": ["挂号流程", "报到流程"],
    "insurance": ["医保结算", "挂号费用"],
    "pharmacy": ["药房位置", "药师服务时间"],
    **{k: [DIRECTORY[k]["title"], name + "位置"]
       for k, name in (("pediatrics", "儿科"), ("dental", "口腔科"), ("general", "全科"))},
}


async def summarize_public(records, key, model, *, test_endpoint=None):
    data = json.dumps(dict(records=records, testEndpoint=test_endpoint), ensure_ascii=False).encode()
    proc = await asyncio.create_subprocess_exec(
        "node", str(ADAPTER.with_name("memory.mjs")), cwd=ADAPTER.parent.parent, env=model_env(key, model),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    try:
        output, _ = await proc.communicate(data)
        if proc.returncode or len(output) > 4096:
            raise ValueError("Invalid memory response")
        result = json.loads(output)
        return result["summary"], result["tokens"]
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


def checked_notes(summary, records):
    """Validate the entire batch before changing memory. Never copy model text outside choices."""
    if not isinstance(summary, dict) or set(summary) != {"items"} or not isinstance(summary["items"], list):
        raise ValueError("Invalid summary")
    notes = []
    for item, record in zip(summary["items"], records, strict=True):
        if not isinstance(item, dict) or set(item) != {"goals", "answered"}:
            raise ValueError("Invalid memory fields")
        goals, answered = item["goals"], item["answered"]
        for values, allowed in ((goals, record["choices"]), (answered, goals)):
            if (not isinstance(values, list) or len(values) > 3 or any(v not in allowed for v in values)
                    or len(set(values)) != len(values)):
                raise ValueError("Invalid memory values")
        if goals:
            if record["answer"].startswith("答复涉及："):
                answered = []  # 只剩目录标题时没有足够的答复证据。
            topics = [k for k in record["topics"] if set(goals).intersection(GOALS[k])]
            notes.append(dict(topics=topics, focus=goals, answered=answered,
                              open=[g for g in goals if g not in answered], askedAbout=record["askedAbout"]))
    return notes


@dataclass
class PublicMemory:
    first: dict | None = None
    recent: list[dict] = field(default_factory=list)
    task: asyncio.Task | None = None

    def recall(self, question):
        if not re.search(r"回到|再说|继续说|再讲|之前的|回头说|\bback to\b|\brevisit\b", question, re.I):
            return None
        # 点名时才分叉。轮椅和停车虽然同属 travel，也不能用其中一个目标替代另一个。
        notes = [*reversed(self.recent), *([self.first] if self.first else [])]
        named = {goal for choices in GOALS.values() for goal in choices if goal in question}
        if named:
            # “药师服务时间”包含“服务时间”，只取更具体的名称。
            named = {g for g in named if not any(g != other and g in other for other in named)}
            return next((n for n in notes if named.issubset(n["focus"])), None)
        keys = {k for k, pattern in SERVICE_HINTS.items() if re.search(pattern, question, re.I)}
        if len(keys) == 1:
            key = keys.pop()
            return next((n for n in notes if key in n["topics"] and
                         (len(GOALS[key]) == 1 or any(g[:2] in question for g in n["focus"]))), None)

    def schedule(self, records, first, generate, key, model, request_id):
        if not generate:
            return "disabled"
        pending = [e for e in records if e["topics"] and not e.get("submitted")]
        if not pending:
            return "idle"
        if self.task and not self.task.done():
            return "busy"
        batch = []
        for e in pending:
            choices = [g for topic in e["topics"] for g in GOALS[topic]]
            batch.append(dict(question=e["question"], answer=e["answer"], topics=e["topics"],
                              askedAbout=e["askedAbout"], choices=choices))
            e["submitted"] = True
        self.task = asyncio.create_task(self._update(batch, first, generate, key, model, request_id))
        return "scheduled"

    async def _update(self, batch, first, generate, key, model, request_id):
        tokens = 0
        try:
            async with asyncio.timeout(10):
                summary, usage = await generate(batch, key, model)
            if type(usage) is not int or usage < 0:
                raise ValueError("Invalid memory usage")
            tokens = usage
            notes = checked_notes(summary, batch)
        except Exception:
            # 摘要服务失败不撤回患者答复，也不记录原始模型输出或异常正文。
            log.warning("memory_llm requestId=%s status=fallback tokens=%d", request_id, tokens)
            return
        if first and notes:
            self.first = notes[0]
        self.recent = (self.recent + notes)[-4:]
        log.info("memory_llm requestId=%s status=ok tokens=%d notes=%d", request_id, tokens, len(notes))
