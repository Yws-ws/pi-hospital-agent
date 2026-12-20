"""Exercise the patient HTTP endpoints, real Pi session, and a gated loopback model."""
import asyncio
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from hospital_agent.bridge import run_pi
from hospital_agent.server import create_app
from test_hospital import ACCOUNTS, MESSAGES, MockDeepSeek, post


class Model(MockDeepSeek):
    def do_POST(self):
        try:
            super().do_POST()
        except ConnectionError:
            pass  # The disconnect and safety tests intentionally cancel this request.


class RunTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.started, self.resume = threading.Event(), threading.Event()
        self.frames = []
        self.sessions = 0
        self.first_topics = ["hours"]
        self.final_topics = ["travel"]
        self.draft = "从东门坡道进入。"
        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        self.upstream.payloads = []

        def before_reply(number):
            if number == 1:
                self.started.set()
                self.resume.wait(30)
            self.upstream.reply = [self.first_topics if number == 1 else self.final_topics]
            self.upstream.draft = "旧草稿" if number == 1 else self.draft

        self.upstream.before_reply = before_reply
        thread = threading.Thread(target=self.upstream.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.upstream.server_close)
        self.addCleanup(self.upstream.shutdown)
        self.addCleanup(self.resume.set)

        async def bridge(turn, key, model, **options):
            self.sessions += 1
            endpoint = f"http://127.0.0.1:{self.upstream.server_port}"
            return await run_pi(dict(turn, testEndpoint=endpoint), key, model, **options)

        self.app = create_app(ACCOUNTS, "test-only", bridge=bridge)

    async def start(self, session_id=None):
        self.disconnect = asyncio.Event()

        def capture(raw):
            typ, data = raw.decode().strip().split("\n")
            self.frames.append((typ[7:], json.loads(data[6:])))

        body = {"question": "门诊几点开门", "includeMyVisit": True}
        if session_id:
            body["sessionId"] = session_id
        self.task = asyncio.create_task(post(self.app, body, who=1,
                                            path="/v1/chat/stream", on_body=capture, disconnect=self.disconnect))
        self.addAsyncCleanup(self.close)
        self.assertTrue(await asyncio.to_thread(self.started.wait, 25))
        self.path = "/v1/chat/runs/" + self.frames[0][1]["runId"] + "/messages"

    async def close(self):
        self.disconnect.set()
        await asyncio.wait_for(self.task, 10)

    async def offer(self, text, who=1):
        return (await post(self.app, {"question": text}, who=who, path=self.path))[0]

    async def test_native_fifo_and_authorization(self):
        await self.start()
        self.assertEqual(await self.offer("其他账户", 2), 404)
        for text in ("我坐轮椅", "请说重点"):
            self.assertEqual(await self.offer(text), 202)
        self.resume.set()
        await asyncio.wait_for(self.task, 10)
        self.assertEqual(self.sessions, 1)
        first, second = self.upstream.payloads
        patient = [m["content"][0]["text"] for m in second["messages"] if m["role"] == "user" and isinstance(m["content"], list)]
        self.assertEqual(patient[-3:], ["门诊几点开门", "我坐轮椅", "请说重点"])
        self.assertTrue(any(m["role"] == "assistant" for m in second["messages"]))
        self.assertNotIn("我坐轮椅", str(first))
        self.assertIn("读取为关闭", second["messages"][0]["content"])
        self.assertEqual((first["max_tokens"], second["max_tokens"]), (240, 1200))
        final = self.frames[-1][1]
        self.assertEqual(final["reply"], self.draft, self.frames)
        self.assertEqual(final["sources"], ["travel"])
        self.assertEqual((final["modelCalls"], final["totalTokens"]), (1, 61))
        self.assertEqual(final["runUsage"], dict(reportedCalls=2, reportedTokens=122, complete=True))
        self.assertIn("revised", [d.get("stage") for _, d in self.frames])
        self.assertNotIn("旧草稿", str(self.frames))
        self.assertEqual(sum(name == "done" for name, _ in self.frames), 1)
        self.assertEqual(await self.offer("迟到"), 404)

    async def test_cancel_aborts_native_session_and_drops_queued_input(self):
        # 模拟上游一直不回包。捕获子进程正常结束时的控制帧，避免把强杀误认为原生 abort 成功。
        create = asyncio.create_subprocess_exec
        replies = []

        async def observe(*args, **kwargs):
            child = await create(*args, **kwargs)
            communicate = child.communicate

            async def capture(data=None):
                out, err = await communicate(data)
                # 上游可能已经送出进度帧，只检查进程退出码与最后的终帧。
                replies.append((child.returncode, json.loads(out.splitlines()[-1]) if out else None))
                return out, err

            child.communicate = capture
            return child

        with patch("asyncio.create_subprocess_exec", observe):
            await self.start()
            path = self.path.replace("/messages", "/cancel")
            self.assertEqual((await post(self.app, who=2, path=path))[0], 404)
            self.assertEqual((await post(self.app, who=1, path=path + "-wrong"))[0], 404)
            self.assertEqual(await self.offer("我坐轮椅"), 202)
            self.assertEqual((await post(self.app, who=1, path=path))[0], 202)
            await asyncio.wait_for(self.task, 6)
        self.assertEqual(replies, [(0, {"cancelled": True})])
        self.assertEqual([name for name, _ in self.frames if name != "progress"], ["start", "cancelled"])
        self.assertFalse(self.frames[-1][1]["runUsage"]["complete"])
        self.assertNotIn("reply", self.frames[-1][1])
        self.assertEqual(len(self.upstream.payloads), 1)
        self.assertEqual((await post(self.app, who=1, path=path))[0], 404)
        self.resume.set()
        self.assertEqual((await post(self.app, {"question": "怎么停车"}, who=1))[0], 200)

    async def test_risk_preempts_without_waiting(self):
        await self.start()
        self.assertEqual(await self.offer("先说停车"), 202)
        self.assertEqual(await self.offer("我已误服药物"), 202)
        await asyncio.wait_for(self.task, 10)
        self.assertEqual(self.sessions, 1)
        self.assertEqual(len(self.upstream.payloads), 1)
        self.assertEqual(self.frames[-1][1]["reply"], MESSAGES["urgent"])
        self.assertEqual(self.frames[-1][1]["modelCalls"], 0)
        self.assertFalse(self.frames[-1][1]["runUsage"]["complete"])

    async def test_pi_input_intercepts_without_python_risk_check(self):
        await self.start()
        with patch("hospital_agent.policy.intercept", side_effect=AssertionError("补充应由 Pi input 检查")):
            self.assertEqual(await self.offer("我想自\u200b，残"), 202)
            await asyncio.wait_for(self.task, 6)
        self.assertEqual([name for name, _ in self.frames if name != "progress"], ["start", "done"])
        final = self.frames[-1][1]
        self.assertEqual((final["reply"], final["reasoning"]), (MESSAGES["crisis"], "local"))
        self.assertFalse(final["runUsage"]["complete"])
        self.assertEqual(len(self.upstream.payloads), 1)
        self.assertNotIn("我想自", str(self.upstream.payloads))
        self.assertNotIn("riskRules", str(self.upstream.payloads))

    async def test_restored_exchange_is_not_a_steering_message(self):
        self.resume.set()
        code, first = await post(self.app, {"question": "周六开放吗？"}, who=1)
        self.assertEqual(code, 200)
        self.upstream.payloads.clear()
        self.started.clear()
        self.resume.clear()
        await self.start(first["sessionId"])
        self.assertEqual(await self.offer("我坐轮椅"), 202)
        self.resume.set()
        await asyncio.wait_for(self.task, 10)
        initial, revised = self.upstream.payloads
        self.assertIn("历史公开问答", str(initial["messages"]))
        self.assertEqual(revised["messages"][-1]["content"][0]["text"], "我坐轮椅")
        self.assertEqual(self.frames[-1][1]["runUsage"]["reportedCalls"], 2)

    async def test_another_supplement_during_second_model_call(self):
        second_started, finish_second = threading.Event(), threading.Event()
        before_reply = self.upstream.before_reply

        def pause_second(number):
            before_reply(number)
            if number == 2:
                second_started.set()
                finish_second.wait(30)

        self.upstream.before_reply = pause_second
        self.addCleanup(finish_second.set)
        await self.start()
        self.assertEqual(await self.offer("我坐轮椅"), 202)
        self.resume.set()
        self.assertTrue(await asyncio.to_thread(second_started.wait, 10))
        self.assertEqual(await self.offer("再说明入口"), 202)
        finish_second.set()
        await asyncio.wait_for(self.task, 10)
        self.assertEqual(self.sessions, 1)
        first, second, third = self.upstream.payloads
        self.assertNotIn("再说明入口", str([first, second]))
        self.assertEqual(third["messages"][-1]["content"][0]["text"], "再说明入口")
        self.assertEqual(self.frames[-1][1]["runUsage"]["reportedCalls"], 3)

    async def test_steer_while_finishing_directory_read(self):
        def read_then_answer(number):
            if number == 1:
                self.upstream.reply = {"topics": ["travel"]}
                return
            if number == 2:
                self.started.set()
                self.resume.wait(30)
            self.upstream.reply = [["travel"]]
            self.upstream.draft = "旧草稿" if number == 2 else self.draft

        self.upstream.before_reply = read_then_answer
        await self.start()
        self.assertEqual(await self.offer("我坐轮椅"), 202)
        self.resume.set()
        await asyncio.wait_for(self.task, 10)
        initial, lookup, revised = self.upstream.payloads
        self.assertEqual(lookup["messages"][-1]["role"], "tool")
        self.assertEqual(revised["messages"][-1]["content"][0]["text"], "我坐轮椅")
        self.assertEqual(revised["tools"], initial["tools"])
        final = self.frames[-1][1]
        self.assertEqual((final["reply"], final["modelCalls"], final["totalTokens"]), (self.draft, 1, 61))
        self.assertEqual(final["runUsage"], dict(reportedCalls=3, reportedTokens=183, complete=True))

    async def test_model_safety_precedes_queued_steering(self):
        self.first_topics = ["crisis"]
        await self.start()
        self.assertEqual(await self.offer("停车"), 202)
        self.resume.set()
        await asyncio.wait_for(self.task, 10)
        self.assertEqual(len(self.upstream.payloads), 1)
        self.assertEqual(self.frames[-1][1]["reply"], MESSAGES["crisis"])

    async def test_steering_revokes_private_lookup(self):
        self.final_topics = ["my_visit"]
        await self.start()
        self.assertEqual(await self.offer("我的预约呢"), 202)
        self.resume.set()
        await asyncio.wait_for(self.task, 10)
        self.assertEqual(self.frames[-1][1]["reply"], MESSAGES["denied"])
        self.assertNotIn("demo-a", str(self.upstream.payloads))

    async def test_disconnect_releases_account(self):
        await self.start()
        self.assertEqual(await self.offer("停车"), 202)
        await self.close()
        self.assertEqual(self.sessions, 1)
        self.assertEqual(await self.offer("过期"), 404)
        self.resume.set()
        self.assertEqual((await post(self.app, {"question": "怎么停车"}, who=1))[0], 200)

    async def test_unsafe_final_is_not_a_partial(self):
        self.draft = "https://example.invalid"
        await self.start()
        self.assertEqual(await self.offer("停车"), 202)
        self.resume.set()
        await asyncio.wait_for(self.task, 10)
        self.assertEqual(self.frames[-1][0], "error")
        self.assertNotIn(self.draft, str(self.frames))

    async def test_inbox_bounds(self):
        await self.start()
        self.assertEqual(await self.offer("字" * 1200), 413)
        for text in ("停车", "坡道", "我已误"):
            self.assertEqual(await self.offer(text), 202)
        self.assertEqual(await self.offer("第四条"), 429)
        # 风险被拆在两条消息里，即使普通补充配额已满也要立即分流。
        self.assertEqual(await self.offer("服药物"), 202)
        await asyncio.wait_for(self.task, 10)
        self.assertEqual(self.frames[-1][1]["reply"], MESSAGES["urgent"])
