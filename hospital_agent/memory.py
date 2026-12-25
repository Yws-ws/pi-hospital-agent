"""Session-local public intent summaries. The model cannot create facts or grant access."""
import asyncio
import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass, field

from .bridge import ADAPTER, model_env
from .policy import SERVICE_HINTS, intercept
from .retrieval import GOALS, REVISIT, named_goals

log = logging.getLogger("uvicorn.error")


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

    def recall(self, question, search=None):
        if not REVISIT.search(question) or intercept(question) or re.search(r"预约|病历|身份证|appointment", question, re.I):
            return None
        notes = [*reversed(self.recent), *([self.first] if self.first else [])]
        if not notes:
            return None
        named = named_goals(question)
        if not named:
            keys = {k for k, pattern in SERVICE_HINTS.items() if re.search(pattern, question, re.I)}
            if len(keys) > 1:
                return None
            query = REVISIT.sub("", question).strip(" ，。！？?!")
            if search and 3 <= len(query) <= 80:
                try:
                    goal = search(query)
                except Exception:
                    log.warning("memory_search mode=labels reason=encoding_failed")
                    goal = None
                if goal:
                    named = {goal}
            if not named and keys:
                key = keys.pop()
                named = {g for g in GOALS[key] if len(GOALS[key]) == 1 or g[:2] in question}
        if not named:
            return None
        # 模型选出的是公开目标。只能找回本会话中实际存在的目标，不能用第二名顶替。
        note = next((n for n in notes if named.issubset(n["focus"])), None)
        if note and len(note["focus"]) > len(named):
            return dict(note, topics=[k for k in note["topics"] if named.intersection(GOALS[k])],
                        **{k: [g for g in note[k] if g in named] for k in ("focus", "answered", "open")})
        return note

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
