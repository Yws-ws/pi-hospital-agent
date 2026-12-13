"""One authenticated run: a bounded steering inbox and a single patient-visible reply."""
import asyncio
import json
from uuid import uuid4

from fastapi.responses import Response

from .bridge import ServiceError
from .policy import MAX_QUESTION_CHARS, intercept


class LiveRun(Response):
    media_type = "text/event-stream"

    def __init__(self, first, invoke, finish, release, deadline):
        super().__init__(headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        del self.headers["content-length"]
        self.id = str(uuid4())
        self.question = first
        self.pending = []
        self.count = 0
        self.accepting = not intercept(first)
        self.invoke, self.finish, self.release = invoke, finish, release
        self.deadline = deadline
        self.worker = None
        self.events = asyncio.Queue()

    def offer(self, text):
        if not self.accepting:
            raise ServiceError(409, "本次答复已封口，请另起一轮。")
        risk = intercept(text)
        if risk:
            # 安全信号优先：丢弃普通草稿和积压消息，不把此前原话拼进本地分流。
            self.pending[:] = [text]
            self.question = ""
            self.accepting = False
            if self.worker and not self.worker.done():
                self.worker.cancel()
        else:
            if self.count >= 3:
                raise ServiceError(429, "每次运行最多接收三条普通补充。")
            if len("\n".join([self.question, *self.pending, text])) > MAX_QUESTION_CHARS:
                raise ServiceError(413, "原问题和补充合计超过字符上限。")
            self.pending.append(text)
        self.count += 1

    def progress(self, stage):
        if stage in ("model", "draft", "check"):
            self.events.put_nowait(("progress", {"stage": stage}))

    async def loop(self):
        # 只统计已收到上游结果的调用。中断/失败时不能断言服务商没有计费。
        calls = tokens = 0
        usage_complete = True
        try:
            async with asyncio.timeout(self.deadline):
                while True:
                    # 教材 §4.3：在发模型前按到达顺序取走 pending；绝不修改正在发送的请求。
                    if self.pending:
                        self.question = "\n".join(filter(None, [self.question, *self.pending]))
                        self.pending.clear()
                        if intercept(self.question):
                            self.accepting = False
                        self.events.put_nowait(("progress", {"stage": "revised"}))
                    revised = self.count != 0
                    self.worker = asyncio.create_task(self.invoke(self.question, revised, self.progress))
                    try:
                        turn, result = await self.worker
                    except asyncio.CancelledError:
                        if asyncio.current_task().cancelling() or not self.pending:
                            raise
                        usage_complete = False
                        continue
                    except ServiceError:
                        if self.pending:
                            usage_complete = False
                            continue
                        raise
                    calls += result["modelCalls"]
                    tokens += result["totalTokens"]
                    # 模型识别出的安全主题也不能被随后排队的普通咨询盖过。
                    safety = result["topics"][0] in ("urgent", "crisis", "medication")
                    # 此检查与封口/提交之间没有 await：已确认入队的补充不会在退出边界丢失。
                    if not self.pending or (safety and self.question):
                        self.accepting = False
                        final = self.finish(turn, result, revised)
                        final["runUsage"] = {"reportedCalls": calls, "reportedTokens": tokens, "complete": usage_complete}
                        self.events.put_nowait(("done", final))
                        return
        except (ServiceError, TimeoutError) as exc:
            self.events.put_nowait(("error", {"status": getattr(exc, "status", 504),
                                              "message": str(exc) or "本次运行超时。"}))
        except Exception:
            self.events.put_nowait(("error", {"status": 502, "message": "服务暂不可用。"}))
        finally:
            self.accepting = False

    async def __call__(self, scope, receive, send):
        async def stream():
            await send({"type": "http.response.start", "status": 200, "headers": self.raw_headers})
            self.events.put_nowait(("start", {}))
            producer = asyncio.create_task(self.loop())
            try:
                while True:
                    event, data = await self.events.get()
                    frame = f"event: {event}\ndata: {json.dumps(dict(data, runId=self.id), ensure_ascii=False)}\n\n"
                    last = event in ("done", "error")
                    await send({"type": "http.response.body", "body": frame.encode(), "more_body": not last})
                    if last:
                        return
            finally:
                producer.cancel()
                await asyncio.gather(producer, return_exceptions=True)

        async def disconnected():
            while (await receive())["type"] != "http.disconnect":
                pass

        tasks = [asyncio.create_task(stream()), asyncio.create_task(disconnected())]
        try:
            done, _ = await asyncio.wait(tasks, timeout=self.deadline + 5, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            self.accepting = False
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.release()
