import asyncio
import os
import unittest
from unittest.mock import Mock

from hospital_agent.memory import PublicMemory
from hospital_agent.retrieval import VECTOR_PHRASES, best_goal, load_search, named_goals
from hospital_agent.server import create_app
from test_hospital import ACCOUNTS, post
from test_memory import answer, summary


def note(topic, goal):
    return dict(topics=[topic], focus=[goal], answered=[goal], open=[], askedAbout=None)


class RetrievalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.wheelchair = note("travel", "轮椅借用")
        self.parking = note("travel", "停车位置")
        self.memory = PublicMemory(first=self.wheelchair, recent=[self.parking])

    def test_exact_aliases_recall_even_after_eviction_without_encoding(self):
        encoder = Mock()
        for query in ("回到之前的代步设备", "再说行动辅助设备", "Back to the mobility aid"):
            self.assertEqual(self.memory.recall(query, encoder), self.wheelchair)
        self.assertEqual(self.memory.recall("再说停车", encoder), self.parking)
        self.assertIsNone(self.memory.recall("再说无障碍坡道", encoder))
        encoder.assert_not_called()

    def test_no_vector_lookup_for_ordinary_private_or_risky_requests(self):
        encoder = Mock()
        for q in ("辅助出行的器具", "回到我的预约", "再说危险药品", "再说之前的自残问题", "回到设备"):
            self.assertIsNone(self.memory.recall(q, encoder))
        self.assertIsNone(PublicMemory().recall("回到之前的出行工具", encoder))
        encoder.assert_not_called()

    def test_rejects_weak_ties_and_unseen_goals(self):
        def rank(values):
            return best_goal([values.get(p, 0) for p in VECTOR_PHRASES])

        self.assertIsNone(rank({"轮椅借用": 0.6}))
        self.assertIsNone(rank({"轮椅借用": 0.84, "停车位置": 0.82}))
        self.assertEqual(rank({"轮椅借用": 0.84, "代步设备": 0.82}), "轮椅借用")
        self.assertIsNone(self.memory.recall("再说领药的地方", lambda _: "药房位置"))
        with self.assertLogs("uvicorn.error", "WARNING") as logs:
            self.assertIsNone(self.memory.recall("再说领药的地方", Mock(side_effect=RuntimeError("PRIVATE"))))
        self.assertNotIn("PRIVATE", str(logs.output))

    def test_only_matched_focus_survives_a_multi_goal_recall(self):
        multi = dict(self.wheelchair, topics=["travel", "insurance"],
                     focus=["医保结算", "轮椅借用"], open=["医保结算"])
        memory = PublicMemory(recent=[multi])
        self.assertEqual(memory.recall("再说之前的代步工具"), self.wheelchair)
        self.assertEqual(multi["open"], ["医保结算"])

    async def test_retrieval_reaches_pi_turn_without_reauthorizing(self):
        turns = []
        ready = asyncio.Event()

        async def main(turn, *_):
            turns.append(turn)
            return answer("travel")

        async def generate(*_):
            ready.set()
            return summary("轮椅借用"), 20

        encoder = Mock(return_value="轮椅借用")
        app = create_app(ACCOUNTS, "test-only", bridge=main, memory_model=generate, search=encoder)
        _, first = await post(app, dict(question="轮椅在哪里", includeMyVisit=True), who=1)
        await asyncio.wait_for(ready.wait(), 2)
        follow = dict(sessionId=first["sessionId"], question="回到之前的辅助出行的器具")
        self.assertEqual((await post(app, follow, who=2))[0], 404)
        self.assertEqual((await post(app, follow, who=1))[0], 200)
        encoder.assert_called_once_with("辅助出行的器具")
        self.assertEqual(turns[-1]["returnTo"], self.wheelchair)
        self.assertEqual(turns[-1]["prefetched"][0], "travel")
        self.assertEqual(turns[-1]["deniedTopics"], ["my_visit"])
        await post(app, dict(follow, question="再说之前的停车位置"), who=1)
        self.assertNotIn("returnTo", turns[-1])
        self.assertFalse(turns[-1].get("memory"))

    @unittest.skipUnless(os.getenv("HOSPITAL_EMBEDDING_CHECK") == "1", "requires local MiniLM snapshot")
    def test_offline_minilm_unlisted_paraphrases(self):
        search = load_search()
        self.assertIsNotNone(search)
        self.memory.recent.append(note("pharmacy", "药房位置"))
        for query, expected in (("辅助出行的器具", "轮椅借用"), ("把汽车放在哪", "停车位置"),
                                ("到哪里领药", "药房位置")):
            self.assertFalse(named_goals(query))
            self.assertEqual(self.memory.recall("再说之前的" + query, search)["focus"], [expected])
        for query in ("那个事", "血常规", "厕所在哪", "报销和取药", "医疗设备"):
            self.assertIsNone(search(query))
