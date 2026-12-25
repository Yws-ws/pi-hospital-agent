import asyncio
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .bridge import ServiceError, run_pi
from .history import first_subject, fold_history, public_exchange, returns_to_first
from .live import LiveRun
from .memory import PublicMemory
from .retrieval import REVISIT, named_goals
from .policy import DIRECTORY, LOCAL_TOPICS, MAX_QUESTION_CHARS, local_reply, prepare_turn, public_reply_allowed, resolve_reply_style

log = logging.getLogger("uvicorn.error")


class Supplement(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS, pattern=r"\S")


class ChatInput(Supplement):
    style: Literal["brief", "steps", "detail"] = "detail"
    language: Literal["zh", "en"] = "zh"
    sessionId: str = Field(default="", pattern=r"(?i)^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    includeMyVisit: bool = False


@dataclass
class Chat:
    id: str
    style: str
    language: str
    archive: dict
    exchanges: list[dict]
    until: float
    memory: PublicMemory
    first_public: dict | None = None
    pending_clarification: str | None = None  # 只记客服问了哪一项，不记患者回答、病情或预约明细。


@dataclass
class State:
    busy: bool = False
    live: LiveRun | None = None
    count: int = 0
    reset: float = 0
    chat: Chat | None = None


async def read_input(request, schema=ChatInput):
    if request.headers.get("content-type", "").split(";")[0].lower() != "application/json":
        raise ServiceError(415, "请使用 application/json。")
    data = bytearray()
    try:
        async with asyncio.timeout(15):
            async for chunk in request.stream():
                if len(data) + len(chunk) > 8192:
                    raise ServiceError(413, "请求体超过 8 KiB。")
                data.extend(chunk)
    except TimeoutError:
        raise ServiceError(408, "接收请求超时。") from None
    try:
        return schema.model_validate_json(data)
    except ValidationError:
        raise ServiceError(400, "请求字段、长度或取值无效。") from None


async def wait_for_disconnect(request):
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def complete_turn(request, bridge_call, deadline):
    worker = asyncio.create_task(bridge_call)
    disconnect = asyncio.create_task(wait_for_disconnect(request))
    try:
        done, _ = await asyncio.wait((worker, disconnect), timeout=deadline, return_when=asyncio.FIRST_COMPLETED)
        if disconnect in done or worker not in done:
            raise ServiceError(504, "请求超时或已取消。")
        return worker.result()
    finally:
        for task in (worker, disconnect):
            if not task.done():
                task.cancel()
        await asyncio.gather(worker, disconnect, return_exceptions=True)


def create_app(accounts, key, model="deepseek-flash", *, bridge=run_pi, deadline=45, memory_model=None, search=None):
    if not key or not key.strip():
        raise ValueError("请配置 DEEPSEEK_API_KEY。")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    states = {token: State() for token in accounts}

    @app.exception_handler(ServiceError)
    async def service_error(request, exc):
        return JSONResponse({"error": str(exc), "requestId": request.state.request_id},
                            status_code=exc.status, headers={"Cache-Control": "no-store"})

    @app.get("/healthz")
    async def health():
        return {"status": "ok"}

    @app.get("/")
    async def page():
        return FileResponse(Path(__file__).with_name("chat.html"), media_type="text/html",
                            headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                     "Referrer-Policy": "no-referrer"})

    def authenticate(request):
        request.state.request_id = str(uuid4())
        match = re.fullmatch(r"Bearer ([\w-]{32,128})", request.headers.get("authorization", ""), re.ASCII)
        if not match or match[1] not in accounts:
            raise ServiceError(401, "访问令牌无效。")
        return match[1]

    def charge(state):
        now = time.monotonic()
        if now >= state.reset:
            state.count, state.reset = 0, now + 60
        state.count += 1
        if state.count > 12:
            raise ServiceError(429, "每个账户每分钟最多 12 次查询。")
        return now

    @app.post("/v1/chat/runs/{run_id}/messages", status_code=202)
    async def supplement(run_id: str, request: Request):
        state = states[authenticate(request)]
        body = await read_input(request, Supplement)
        if not state.live or state.live.id != run_id:
            raise ServiceError(404, "运行不存在或已结束。")
        charge(state)
        await state.live.offer(body.question)
        return {"accepted": True}

    @app.post("/v1/chat/runs/{run_id}/cancel", status_code=202)
    async def cancel_run(run_id: str, request: Request):
        live = states[authenticate(request)].live
        if not live or live.id != run_id:
            raise ServiceError(404, "运行不存在或已结束。")
        # 停止操作不消耗查询额度，达到限流阈值时仍可取消。
        live.cancel()
        return {"accepted": True}

    @app.post("/v1/chat/stream")
    @app.post("/v1/chat")
    async def chat(request: Request):
        token = authenticate(request)
        body = await read_input(request)
        state = states[token]
        if state.busy:
            raise ServiceError(409, "该账户有正在进行的查询。")
        now = charge(state)
        if state.chat and now >= state.chat.until:
            if state.chat.memory.task:
                state.chat.memory.task.cancel()
            state.chat = None
        previous = state.chat if body.sessionId else None
        if body.sessionId and (not previous or previous.id != body.sessionId):
            raise ServiceError(404, "会话无效或已过期。")
        style = previous.style if previous and "style" not in body.model_fields_set else body.style
        language = previous.language if previous and "language" not in body.model_fields_set else body.language
        older = previous.archive if previous else {}
        exchanges = previous.exchanges if previous else []
        history = fold_history(older, exchanges)
        first = previous.first_public if previous else None
        memory = previous.memory if previous else PublicMemory()
        patient = accounts[token]

        revisit = returns_to_first(body.question)
        returning = REVISIT.search(body.question)

        def prepare(question, revised=False):
            # 分支只在 HTTP 首问进入时选一次。运行中的补充仍由原 Pi 会话消费。
            turn = prepare_turn(question, patient is not None and body.includeMyVisit and not revised, style,
                                target["topics"] if target else history["answeredPublicTopics"], language,
                                returning=bool(target), supplement=revised)
            if target and not turn["localTopic"]:
                turn["returnTo"] = target
                turn["returnLabel"] = "首次公开咨询" if revisit else "此前公开咨询"
                focus = target["focus"] or target["topics"] or [target["askedAbout"]]
                turn["dynamicPrompt"] += f"\n患者要回到{turn['returnLabel']}。当前关注：" + "、".join(focus) + "。分支摘要仅供背景。"
            elif revisit and not first:
                turn["dynamicPrompt"] += "\n本会话没有可回顾的公开问题，请患者再说明想问的事项。"
            elif not turn["localTopic"] and not returning:
                named = named_goals(question)
                turn["memory"] = [n for n in memory.recent if set(n["topics"]).intersection(turn["prefetched"])
                                  and (not named or named.intersection(n["focus"]))][-2:]
            turn["pendingClarification"] = previous.pending_clarification if previous and not (revisit or target) else None
            turn["exchanges"] = exchanges if not turn["localTopic"] else []
            turn["archive"] = older
            if older.get("askedAbout") and not target:
                turn["dynamicPrompt"] += "\n已归档的历史追问事项（仅作背景）：" + "、".join(older["askedAbout"])
            return turn

        async def invoke(turn, progress=None, steering=None):
            options = {"on_progress": progress, "steering": steering} if steering is not None else {}
            result = await bridge(turn, key, model, **options)
            for ok in result["audit"]:
                log.info("tool_execution_end requestId=%s ok=%s", request.state.request_id, ok)
            if result["budget"] is not None:
                log.info("model_budget requestId=%s level=%s max_tokens=%s total_tokens=%s", request.state.request_id,
                         result["budget"]["level"], result["budget"]["maxTokens"], result["totalTokens"])
            return result

        def finish(turn, result, revised=False):
            topics = result["topics"]
            reply_style, saved_style = None, style
            if topics[0] in LOCAL_TOPICS:  # 桥接协议保证受保护主题独占本轮；预约在这里按令牌绑定身份再次核权。
                reply, sources, mode = local_reply(topics[0], patient, body.includeMyVisit and not revised, language)
            else:
                reply = result["reply"]  # DeepSeek 实际生成的工具参数，Python 不重写正文。
                if not public_reply_allowed(reply, topics, language):
                    raise ServiceError(502, "本轮生成的内容未通过安全检查，请联系人工服务台。")
                sources, mode = [topic for topic in topics if topic in DIRECTORY], "model"
                # 患者原话优先于请求字段和会话默认；只对成功的普通回答采纳风格，不改授权、预算或安全话术。
                reply_style, saved_style = resolve_reply_style(turn["question"], style, result.get("styleRequest"))
            # 只提交已核验的一轮。Pi 压缩过的旧问答只保留公开主题；失败或断线不会提前丢弃它们。
            archive = result.get("compactedHistory") if mode == "model" else None
            compacted = archive is not None
            count = result.get("compactedCount", 0) if mode == "model" else 0
            if (type(count) is not int or not 0 <= count <= len(exchanges) or compacted != bool(count)
                    or compacted and archive != fold_history(older, exchanges[:count])):
                raise ServiceError(502, "历史摘要校验失败。")
            archive = archive if compacted else older
            recent = exchanges[count:]
            retiring = exchanges[:count]
            subject = first
            batch = []
            if mode == "model" and (sources or result["pendingClarification"]):
                if turn.get("returnTo"):
                    # 新分支只续写本轮；离开的问答退为有界的公开主题，不能继承授权和待答状态。
                    archive, recent = history, []
                    retiring = exchanges[:]
                if subject is None:
                    subject = first_subject(turn["question"], sources, result["pendingClarification"])
                exchange = public_exchange(turn["question"], reply, sources, language, result["pendingClarification"])
                recent.append(exchange)
                retiring.extend(recent[:-2])
                archive = fold_history(archive, recent[:-2])
                recent = recent[-2:]
                if first is None:
                    batch = [exchange]
            # 公开问答退出回放窗口时合并处理同一窗口中尚未提交的记录，最多两条。
            if any(e["topics"] and not e.get("submitted") for e in retiring):
                batch = exchanges
            if not previous and state.chat and state.chat.memory.task:
                state.chat.memory.task.cancel()
            state.chat = Chat(previous.id if previous else str(uuid4()), saved_style, language, archive, recent,
                              time.monotonic() + 1800, memory, first_public=subject, pending_clarification=result["pendingClarification"])
            memory_status = memory.schedule(batch, first is None, memory_model, key, model, request.state.request_id)
            return dict(sessionId=state.chat.id, simulated=True, replyMode=mode, replyStyle=reply_style, reply=reply, sources=sources,
                        memoryStatus=memory_status,
                        reasoning="local" if turn["localTopic"] else turn["level"],
                        modelCalls=result["modelCalls"], totalTokens=result["totalTokens"], historyCompacted=compacted)

        def release():
            state.live = None
            state.busy = False

        state.busy = True
        try:
            target = (memory.first or first) if revisit else None
            if returning and not revisit:
                # 本地编码不能阻塞 FastAPI 事件循环或其他患者的插话。
                target = await asyncio.to_thread(memory.recall, body.question, search)
            turn = prepare(body.question)
            if request.url.path.endswith("/stream"):
                state.live = LiveRun(turn, prepare, invoke, finish, release, deadline)
                return state.live
            result = await complete_turn(request, invoke(turn), deadline)
            return JSONResponse(finish(turn, result), headers={"Cache-Control": "no-store"})
        finally:
            if state.live is None:
                release()

    return app
