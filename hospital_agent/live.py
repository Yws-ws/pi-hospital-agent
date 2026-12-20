"""Authenticated HTTP/SSE lifecycle around one native Pi session."""
import asyncio
import json
from uuid import uuid4

from fastapi.responses import Response

from .bridge import PiInput, ServiceError
from .policy import MAX_QUESTION_CHARS, intercept


class LiveRun(Response):
    media_type = "text/event-stream"

    def __init__(self, turn, prepare, invoke, finish, release, deadline):
        super().__init__(headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        del self.headers["content-length"]
        self.id = str(uuid4())
        self.input = PiInput(turn)
        self.prepare = prepare
        self.lock = asyncio.Lock()
        self.accepting = not turn["localTopic"]
        self.invoke, self.finish, self.release = invoke, finish, release
        self.deadline = deadline
        self.worker = None
        self.events = asyncio.Queue()
        self.events.put_nowait(("start", {}))

    def cancel(self):
        if not self.accepting or self.input.closed:
            raise ServiceError(409, "本次答复已封口。")
        self.accepting = False
        self.input.close()
        # run_pi 在取消清理时通知同一 Pi 会话，最终不走 finish，不写入历史。
        if self.worker:
            self.worker.cancel()
        self.events.put_nowait(("cancelled", {}))

    async def offer(self, text):
        if not self.accepting or self.input.closed:
            raise ServiceError(409, "本次答复已封口，请另起一轮。")
        # 单独命中的风险不用等待管道回执，也不把风险原话交给模型。
        if intercept(text):
            self.stop_for_risk(self.prepare(text, True))
            return
        async with self.lock:
            if not self.accepting or self.input.closed:
                raise ServiceError(409, "本次答复已封口，请另起一轮。")
            question = self.input.turns[-1]["question"] + "\n" + text
            if intercept(question):
                self.stop_for_risk(self.prepare(question, True))
                return
            if len(self.input.turns) > 3:
                raise ServiceError(429, "每次运行最多接收三条普通补充。")
            if len(question) > MAX_QUESTION_CHARS:
                raise ServiceError(413, "原问题和补充合计超过字符上限。")
            # 合并文本仅供 Python 重算预算、核权、校验风格；只把新增原话作为 steer 发给 Pi。
            await self.input.steer(text, self.prepare(question, True))

    def stop_for_risk(self, turn):
        self.accepting = False
        self.input.close()
        if self.worker:
            self.worker.cancel()
        result = dict(topics=[turn["localTopic"]], modelCalls=0, totalTokens=0, pendingClarification=None)
        self.done(self.finish(turn, result, True), complete=False)

    def done(self, final, complete):
        final["runUsage"] = dict(reportedCalls=self.input.calls, reportedTokens=self.input.tokens, complete=complete)
        self.events.put_nowait(("done", final))

    def progress(self, stage):
        if stage in ("model", "draft", "check", "revised"):
            self.events.put_nowait(("progress", {"stage": stage}))

    async def run(self):
        try:
            async with asyncio.timeout(self.deadline):
                result = await self.invoke(self.input.turns[0], self.progress, self.input)
                self.accepting = False
                final = self.finish(self.input.turns[result["revision"]], result, len(self.input.turns) > 1)
                self.done(final, complete=True)
        except (ServiceError, TimeoutError) as exc:
            self.events.put_nowait(("error", {"status": getattr(exc, "status", 504),
                                              "message": str(exc) or "本次运行超时。"}))
        except Exception:
            self.events.put_nowait(("error", {"status": 502, "message": "服务暂不可用。"}))
        finally:
            self.accepting = False
            self.input.close()

    async def __call__(self, scope, receive, send):
        async def stream():
            await send({"type": "http.response.start", "status": 200, "headers": self.raw_headers})
            if not self.input.closed:
                self.worker = asyncio.create_task(self.run())
            try:
                while True:
                    event, data = await self.events.get()
                    if event == "cancelled":
                        if self.worker:
                            await asyncio.gather(self.worker, return_exceptions=True)
                        data["runUsage"] = dict(reportedCalls=self.input.calls, reportedTokens=self.input.tokens,
                                                complete=False)
                    frame = f"event: {event}\ndata: {json.dumps(dict(data, runId=self.id), ensure_ascii=False)}\n\n"
                    last = event in ("done", "error", "cancelled")
                    await send({"type": "http.response.body", "body": frame.encode(), "more_body": not last})
                    if last:
                        return
            finally:
                if self.worker:
                    if not self.worker.cancelling():
                        self.worker.cancel()
                    await asyncio.gather(self.worker, return_exceptions=True)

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
            self.input.close()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.release()
