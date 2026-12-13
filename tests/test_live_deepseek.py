"""Opt-in check of a running local FastAPI service, using its regular CLI and real upstream."""
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path


@unittest.skipUnless(os.getenv("HOSPITAL_LIVE_CHECK") == "1", "explicit opt-in required: real DeepSeek call")
class LiveDeepSeekTest(unittest.TestCase):
    def ask(self, question, *args):
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "hospital_agent", "ask", "visitor", question, *args],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, encoding="utf-8", timeout=55,
        )
        self.assertEqual(result.returncode, 0, "请求失败，请检查服务、已轮换的密钥及上游可用性。")
        response = json.loads(result.stdout)
        self.assertEqual((response["replyMode"], response["modelCalls"]), ("model", 1))
        self.assertGreater(response["totalTokens"], 0)
        self.assertTrue(response["reply"].strip())
        return response

    def test_patient_words_override_style_and_carry_to_followups(self):
        first = self.ask("门诊服务台周六午间开放吗？一句话告诉我。", "--style", "detail")
        self.assertIn("hours", first["sources"])
        self.assertEqual(first["replyStyle"], "brief")
        self.assertEqual(len([s for s in re.split(r"[。！？!?\n]+", first["reply"]) if s.strip()]), 1)
        chat = first["sessionId"]
        self.assertEqual(self.ask("那几点开门？", chat)["replyStyle"], "brief")
        self.assertEqual(self.ask("只这次分步说明：已预约到院怎么报到？", chat)["replyStyle"], "steps")
        self.assertEqual(self.ask("药房在哪里？", chat)["replyStyle"], "brief")
