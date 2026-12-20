import asyncio
import json
import threading
import unittest
from http.server import ThreadingHTTPServer

from hospital_agent.bridge import run_pi
from hospital_agent.history import fold_history, public_exchange
from hospital_agent.memory import PublicMemory, checked_notes, summarize_public
from hospital_agent.policy import DIRECTORY
from hospital_agent.server import create_app
from test_hospital import ACCOUNTS, MockDeepSeek, post


def answer(topic):
    return dict(topics=[topic], reply=DIRECTORY[topic]["text"] if topic in DIRECTORY else None,
                modelCalls=1, totalTokens=61, audit=[True], budget=None, pendingClarification=None, revision=0)


def summary(*goals):
    return {"items": [dict(goals=[g], answered=[g]) for g in goals]}


class MemoryTests(unittest.IsolatedAsyncioTestCase):
    def test_more_specific_goal_takes_precedence_over_generic_hours(self):
        pharmacy = dict(topics=["pharmacy"], focus=["药师服务时间"])
        hours = dict(topics=["hours"], focus=["服务时间"])
        memory = PublicMemory(recent=[pharmacy, hours])
        self.assertEqual(memory.recall("再说之前的药师服务时间"), pharmacy)
        self.assertEqual(memory.recall("回到之前的服务时间"), hours)

    async def test_long_chat_batches_and_revisits_multiple_public_goals(self):
        turns, batches = [], []
        topics = iter(["travel", "hours", "insurance", "registration", "pharmacy", "dental",
                       "travel", "insurance", "hours", "travel"])

        async def main(turn, *_):
            turns.append(turn)
            return answer(next(topics))

        async def generate(records, *_):
            batches.append(records)
            return summary(*(e["choices"][0] for e in records)), 61

        app = create_app(ACCOUNTS, "test-only", bridge=main, memory_model=generate)
        follow, statuses = {}, []
        for question in ("有没有可以代步的设备？我的编号是 PRIVATE", "几点开门", "医保费用", "怎么挂号",
                         "药房在哪里", "口腔科在哪里", "回到最开始的问题", "再说之前的医保结算",
                         "再说之前的服务时间", "再说之前的停车位置"):
            code, body = await post(app, dict(follow, question=question))
            self.assertEqual(code, 200, body)
            follow = {"sessionId": body["sessionId"]}
            statuses.append(body["memoryStatus"])
            await asyncio.sleep(0)
        self.assertEqual(statuses[:6], ["scheduled", "idle", "idle", "scheduled", "idle", "scheduled"])
        self.assertEqual([len(b) for b in batches[:3]], [1, 2, 2])
        self.assertNotIn("PRIVATE", str(batches))
        self.assertEqual(batches[0][0]["question"], "有没有可以代步的设备")
        self.assertEqual(turns[6]["returnTo"]["focus"], ["轮椅借用"])
        self.assertEqual(turns[7]["returnTo"]["answered"], ["医保结算"])
        self.assertEqual(turns[7]["prefetched"][0], "insurance")
        self.assertEqual(turns[7]["deniedTopics"], ["my_visit"])
        self.assertNotIn("returnTo", turns[8])  # 服务时间已退出四条摘要。
        self.assertNotIn("returnTo", turns[9])  # travel 中有轮椅，不能冒充记得停车。
        self.assertEqual((await post(app, follow, who=1))[0], 404)
        self.assertTrue(all(len(t["exchanges"]) <= 2 for t in turns))

    async def test_pending_job_does_not_block_and_is_cancelled_on_new_chat(self):
        started, cancelled = asyncio.Event(), asyncio.Event()
        turns = []

        async def generate(*_):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        async def main(turn, *_):
            turns.append(turn)
            return answer("travel" if len(turns) < 3 else "denied")

        app = create_app(ACCOUNTS, "test-only", bridge=main, memory_model=generate)
        _, first = await asyncio.wait_for(post(app, {"question": "轮椅在哪里"}), 1)
        await asyncio.wait_for(started.wait(), 1)
        await post(app, dict(sessionId=first["sessionId"], question="回到最初的问题"))
        self.assertIn("轮椅", turns[1]["returnTo"]["focus"])
        self.assertNotIn("answered", turns[1]["returnTo"])
        await post(app, {"question": "回到最初的问题"})
        await asyncio.wait_for(cancelled.wait(), 1)
        self.assertNotIn("returnTo", turns[2])
        self.assertEqual((await post(app, dict(sessionId=first["sessionId"])))[0], 404)

    async def test_private_safety_and_failed_answer_never_schedule(self):
        responses = iter([answer("my_visit"), answer("crisis"), answer("medication"),
                          dict(answer("travel"), reply="https://example.invalid")])
        attempts = []

        async def main(*_):
            return next(responses)

        async def generate(*args):
            attempts.append(args)

        app = create_app(ACCOUNTS, "test-only", bridge=main, memory_model=generate)
        for q in ("我的预约", "自残", "危险药品"):
            code, result = await post(app, dict(question=q, includeMyVisit=True), who=1)
            self.assertEqual((code, result["memoryStatus"]), (200, "idle"))
        self.assertEqual((await post(app))[0], 502)
        await asyncio.sleep(0)
        self.assertEqual(attempts, [])

    async def test_stream_reports_separate_budget_and_falls_back_on_invalid_output(self):
        frames, turns = [], []
        done = asyncio.Event()

        async def main(turn, *_, **options):
            turns.append(turn)
            return answer("travel")

        async def generate(*_):
            done.set()
            return summary("my_visit"), 72

        app = create_app(ACCOUNTS, "test-only", bridge=main, memory_model=generate)
        with self.assertLogs("uvicorn.error", "WARNING") as log:
            await post(app, {"question": "轮椅在哪里"}, path="/v1/chat/stream", on_body=frames.append)
            await asyncio.wait_for(done.wait(), 1)
        data = json.loads(frames[-1].decode().split("data: ")[1])
        self.assertEqual((data["memoryStatus"], data["totalTokens"]), ("scheduled", 61))
        self.assertIn("status=fallback tokens=72", str(log.output))
        await post(app, dict(sessionId=data["sessionId"], question="回到第一个问题"))
        self.assertEqual(turns[-1]["returnTo"]["focus"], ["轮椅", "位置"])
        self.assertEqual(turns[-1]["deniedTopics"], ["my_visit"])

    async def test_compaction_triggers_summary_only_after_commit(self):
        calls = []

        async def main(turn, *_):
            if turn["question"] in ("校验失败", "压缩成功"):
                archive = fold_history({}, turn["exchanges"]) if turn["question"] == "压缩成功" else {}
                return dict(answer("hours"), compactedCount=2, compactedHistory=archive)
            return answer("travel")

        async def generate(batch, *_):
            calls.append(batch)
            return summary("轮椅借用"), 61

        app = create_app(ACCOUNTS, "test-only", bridge=main, memory_model=generate)
        _, first = await post(app, {"question": "轮椅在哪里"})
        follow = {"sessionId": first["sessionId"]}
        await post(app, dict(follow, question="东门在哪里"))
        self.assertEqual((await post(app, dict(follow, question="校验失败")))[0], 502)
        self.assertEqual(len(calls), 1)
        _, result = await post(app, dict(follow, question="压缩成功"))
        await asyncio.sleep(0)
        self.assertTrue(result["historyCompacted"])
        self.assertEqual(calls[-1][0]["question"], "东门在哪里")

    async def test_rejects_unsafe_or_partial_batch_and_preserves_good_memory(self):
        rec = dict(choices=["轮椅借用", "医保结算"], topics=["travel", "insurance"], askedAbout=None, answer="答复涉及：交通与无障碍")
        note = checked_notes(summary("轮椅借用"), [rec])[0]
        self.assertEqual(note["topics"], ["travel"])
        self.assertEqual((note["answered"], note["open"]), ([], ["轮椅借用"]))
        for value in (summary("my_visit"), summary("轮椅借用", "PRIVATE"), summary(),
                      {"items": [{"goals": ["轮椅借用"], "answered": ["医保结算"]}]},
                      {"items": [{"goals": [], "answered": [], "includeMyVisit": True}]}):
            with self.assertRaises(ValueError):
                checked_notes(value, [rec])
        mem = PublicMemory(first=note, recent=[note])

        async def fail(*_):
            raise TimeoutError("PRIVATE")

        with self.assertLogs("uvicorn.error", "WARNING") as log:
            mem.schedule([public_exchange("轮椅", "", ["travel"], "zh", None)], False,
                         fail, "test-only", "deepseek-flash", "request")
            await mem.task
        self.assertNotIn("PRIVATE", str(log.output))
        self.assertEqual((mem.first, mem.recent), (note, [note]))

    async def test_pi_memory_transport_and_real_context_hook(self):
        # 本机模拟上游，实际执行两个 Node 入口、Pi 模型适配、上下文钩子和原生树分支。
        server = ThreadingHTTPServer(("127.0.0.1", 0), MockDeepSeek)
        server.payloads = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addAsyncCleanup(asyncio.to_thread, server.shutdown)
        endpoint = f"http://127.0.0.1:{server.server_port}"
        finished = asyncio.Event()

        async def main(turn, key, model, **options):
            server.reply, server.draft = [["travel"]], DIRECTORY["travel"]["text"]
            return await run_pi(dict(turn, testEndpoint=endpoint), key, model, **options)

        async def generate(records, key, model):
            server.reply = json.dumps(summary("轮椅借用"))
            try:
                return await summarize_public(records, key, model, test_endpoint=endpoint)
            finally:
                finished.set()

        app = create_app(ACCOUNTS, "test-only", bridge=main, memory_model=generate)
        _, first = await post(app, {"question": "轮椅在哪里？我的标记是 PRIVATE"})
        self.assertEqual(first["memoryStatus"], "scheduled")
        await asyncio.wait_for(finished.wait(), 12)
        payload = server.payloads[1]
        self.assertEqual(payload["max_tokens"], 240)
        self.assertEqual(payload["thinking"]["type"], "disabled")
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertNotIn("tools", payload)
        self.assertNotRegex(str(payload), "PRIVATE|my_visit|sessionId|DEEPSEEK_API_KEY")
        for question, expected in (("那边呢", "历史目标"), ("回到最开始的问题", "summary of a branch")):
            finished.clear()
            code, result = await post(app, dict(sessionId=first["sessionId"], question=question))
            self.assertEqual(code, 200, result)
            self.assertEqual(result["modelCalls"], 1)
            messages = str(server.payloads[-1]["messages"])
            self.assertIn(expected, messages)
            self.assertIn("轮椅借用", messages)
            self.assertNotIn("PRIVATE", messages)
            if result["memoryStatus"] == "scheduled":
                await asyncio.wait_for(finished.wait(), 12)
