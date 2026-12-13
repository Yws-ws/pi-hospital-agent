"""ASGI stream + concurrent authenticated POSTs, no real model or patient credentials."""
import asyncio
import json
import unittest

from hospital_agent.live import LiveRun
from hospital_agent.bridge import ServiceError
from hospital_agent.server import create_app
from test_hospital import ACCOUNTS, MESSAGES, post


class RunTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.started, self.resume, self.stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.frames, self.turns = [], []
        self.draft = "已收到补充。"

        async def bridge(turn, key, model, *, on_progress=None):
            self.turns.append(turn)
            if len(self.turns) == 1:
                if on_progress:
                    on_progress("model")
                self.started.set()
                try:
                    await self.resume.wait()
                finally:
                    self.stopped.set()
            local = turn["localTopic"]
            return {"topics": [local or "hours"], "reply": None if local else (
                        "不可显示的旧草稿" if len(self.turns) == 1 else self.draft),
                    "modelCalls": int(not local), "totalTokens": 0, "budget": None, "audit": [],
                    "pendingClarification": None}

        self.app = create_app(ACCOUNTS, "test-only", bridge=bridge)

    async def start(self):
        self.disconnect = asyncio.Event()
        def capture(raw):
            typ, data = raw.decode().strip().split("\n")
            self.frames.append((typ.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
        self.task = asyncio.create_task(post(self.app, {"question": "几点开门", "includeMyVisit": True}, who=1,
                                            path="/v1/chat/stream", on_body=capture, disconnect=self.disconnect))
        self.addAsyncCleanup(self.close)
        await asyncio.wait_for(self.started.wait(), 3)
        self.path = "/v1/chat/runs/" + self.frames[0][1]["runId"] + "/messages"

    async def close(self):
        self.disconnect.set()
        await asyncio.wait_for(self.task, 3)

    async def offer(self, text, who=1):
        return (await post(self.app, {"question": text}, who=who, path=self.path))[0]

    async def test_fifo_and_authorization(self):
        await self.start()
        self.assertEqual(await self.offer("其他账户", 2), 404)
        self.assertEqual(await self.offer("那周六呢"), 202)
        self.assertEqual(await self.offer("只说重点"), 202)
        self.resume.set()
        await asyncio.wait_for(self.task, 3)
        self.assertEqual([x["question"] for x in self.turns], ["几点开门", "几点开门\n那周六呢\n只说重点"])
        self.assertEqual(self.turns[-1]["deniedTopics"], ["my_visit"])
        self.assertEqual(self.frames[-1][1]["reply"], self.draft)
        self.assertEqual(self.frames[-1][1]["runUsage"]["reportedCalls"], 2)
        self.assertNotIn("不可显示的旧草稿", str(self.frames))
        self.assertEqual(sum(t == "done" for t,_ in self.frames), 1)
        self.assertEqual(await self.offer("迟到的消息"), 404)

    async def test_risk_preempts_without_waiting(self):
        await self.start()
        self.assertEqual(await self.offer("先说停车"), 202)
        self.assertEqual(await self.offer("我已误服药物"), 202)
        await asyncio.wait_for(self.task, 3)
        self.assertTrue(self.stopped.is_set())
        self.assertEqual(self.turns[-1]["question"], "我已误服药物")
        self.assertEqual(self.frames[-1][1]["reply"], MESSAGES["urgent"])
        self.assertEqual(self.frames[-1][1]["modelCalls"], 0)
        self.assertFalse(self.frames[-1][1]["runUsage"]["complete"])

    async def test_disconnect_releases_account(self):
        await self.start()
        self.assertEqual(await self.offer("停车"), 202)
        await self.close()
        self.assertTrue(self.stopped.is_set())
        self.assertEqual(len(self.turns), 1)
        self.assertEqual(await self.offer("过期"), 404)
        self.assertEqual((await post(self.app, who=1))[0], 200)

    async def test_unsafe_final_is_not_a_partial(self):
        await self.start()
        self.draft = "https://example.invalid"
        self.assertEqual(await self.offer("停车"), 202)
        self.resume.set()
        await asyncio.wait_for(self.task, 3)
        self.assertEqual(self.frames[-1][0], "error")
        self.assertNotIn(self.draft, str(self.frames))

    def test_inbox_bounds(self):
        run = LiveRun("问题", None, None, None, 10)
        with self.assertRaises(ServiceError) as e:
            run.offer("字" * 1200)
        self.assertEqual(e.exception.status, 413)
        for i in range(3):
            run.offer(str(i))
        with self.assertRaises(ServiceError) as e:
            run.offer("第四条")
        self.assertEqual(e.exception.status, 429)
