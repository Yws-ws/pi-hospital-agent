"""One Pi session per request. Keep stdin open for cancellation and streaming input."""
import asyncio
import json
import os
import subprocess
from pathlib import Path

from .policy import LOCAL_TOPICS, RISK_RULES, TOPICS

ADAPTER = Path(__file__).resolve().parents[1] / "bridge" / "pi.mjs"


class ServiceError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


class PiInput:
    """One in-flight pipe acknowledgement. Only the Pi SDK owns the message queue."""

    def __init__(self, turn):
        self.turns = [turn]
        self.ready = asyncio.Event()
        self.writer = self.receipt = self.proposed = None
        self.closed = False
        self.calls = self.tokens = 0

    def close(self):
        self.closed = True
        self.writer = None
        self.ready.set()
        if self.receipt and not self.receipt.done():
            self.receipt.set_result(409)

    async def offer(self, text, prepare):
        await self.ready.wait()
        if self.writer is None:
            raise ServiceError(409, "本次答复已封口，请另起一轮。")
        # 合并文本仅供重算预算、权限及核对风格。只把新增原话作为本次 Pi 输入。
        policy = prepare(self.turns[-1]["question"] + "\n" + text, True)
        self.proposed = policy
        self.receipt = asyncio.get_running_loop().create_future()
        frame = {k: policy[k] for k in ("dynamicPrompt", "level", "maxTokens", "deniedTopics",
                                        "pendingClarification", "prefetched")}
        try:
            self.writer.write((json.dumps(dict(text=text, policy=frame), ensure_ascii=False) + "\n").encode())
            await self.writer.drain()
            status = await asyncio.shield(self.receipt)
            if status == 202:
                return
            if status == 413:
                raise ServiceError(413, "原问题和补充合计超过字符上限。")
            if status == 429:
                raise ServiceError(429, "每次运行最多接收三条普通补充。")
        except asyncio.CancelledError:
            # 命令已写入；持有发送锁直到收到回执或会话结束，避免下一次 POST 取错回执。
            await asyncio.shield(self.receipt)
            raise
        except (OSError, RuntimeError):
            self.close()
        raise ServiceError(409, "本次答复已封口，请另起一轮。")

    def acknowledge(self, status):
        if (self.receipt is None or self.receipt.done() or type(status) is not int
                or status not in (202, 409, 413, 429)):
            raise ValueError("Unexpected steering acknowledgement")
        if status == 202:
            self.turns.append(self.proposed)
        self.receipt.set_result(status)


def model_env(key, model):
    # Do not give the SDK the hospital account table (or unrelated host credentials).
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE",
                                       "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS") if k in os.environ}
    env.update(DEEPSEEK_API_KEY=key, DEEPSEEK_MODEL=model)
    return env


async def run_pi(turn, key, model, *, adapter=ADAPTER, on_progress=None, steering=None):
    # Pi 导读｜第 2、7 章：每次 HTTP 运行只创建一个 Pi 会话，首问和补充共用这条 NDJSON 管道。
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        "node", str(adapter), cwd=ADAPTER.parent.parent, env=model_env(key, model), stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
    proc = None
    try:
        proc = await asyncio.shield(spawn)
        first = dict(turn, progress=on_progress is not None, steering=steering is not None, riskRules=RISK_RULES)
        encoded = (json.dumps(first, ensure_ascii=False) + "\n").encode("utf-8")
        proc.stdin.write(encoded)
        await proc.stdin.drain()
        if steering is not None:
            steering.writer = proc.stdin
            steering.ready.set()
        data = None
        async for line in proc.stdout:
            frame = json.loads(line)
            if (on_progress is not None and isinstance(frame, dict) and set(frame) == {"stage"}
                    and frame["stage"] in ("model", "draft", "check", "revised") and data is None):
                on_progress(frame["stage"])
            elif steering and isinstance(frame, dict) and set(frame) == {"inputStatus"} and data is None:
                steering.acknowledge(frame["inputStatus"])
            elif steering and isinstance(frame, dict) and set(frame) == {"intercepted"} and data is None:
                topic = frame["intercepted"]
                if topic not in {key for key, _ in RISK_RULES}:
                    raise ValueError("Invalid Pi input topic")
                # Pi 已拦截并开始 abort。只接收本地类别，不再读取原答复或草稿。
                steering.acknowledge(202)
                steering.turns[-1]["localTopic"] = topic
                proc.stdin.close()
                return dict(interrupted=True, revision=len(steering.turns) - 1, topics=[topic],
                            modelCalls=0, totalTokens=0, pendingClarification=None, audit=[], budget=None, reply=None)
            elif steering and isinstance(frame, dict) and set(frame) == {"used"} and data is None:
                if type(frame["used"]) is not int or frame["used"] < 0:
                    raise ValueError("Invalid Pi usage")
                steering.calls += 1
                steering.tokens += frame["used"]
            elif isinstance(frame, dict) and data is None:
                data = frame
                if steering:
                    steering.close()
                proc.stdin.close()
            else:
                raise ValueError("Invalid Pi frame")
        await proc.wait()
        if proc.returncode:
            raise ValueError("Pi exited")
        if isinstance(data, dict) and data.get("error") == 413:
            if data.get("limit") == "question":
                raise ServiceError(413, "提问超过本轮字符上限。")
            raise ServiceError(413, "模型输入已超出 24,000 字节预算。")
        if steering and isinstance(data, dict):
            revision = data.get("revision")
            if type(revision) is not int or not 0 <= revision < len(steering.turns):
                raise ValueError("Invalid Pi revision")
            if revision != len(steering.turns) - 1 and data.get("topics") not in (["urgent"], ["crisis"], ["medication"]):
                raise ValueError("Pi did not consume accepted steering")
            turn = steering.turns[revision]
        if (not isinstance(data, dict) or not isinstance(data.get("topics"), list) or not data["topics"]
                or any(t not in TOPICS for t in data["topics"])
                or "pendingClarification" not in data or (data["pendingClarification"] is not None
                    and data["pendingClarification"] not in data["topics"])
                or type(data.get("modelCalls")) is not int or data["modelCalls"] not in (0, 1, 2)
                or "budget" not in data or data["budget"] != (
                    dict(level=turn["level"], maxTokens=turn["maxTokens"]) if data["modelCalls"] else None)
                or type(data.get("totalTokens")) is not int or data["totalTokens"] < 0
                or not isinstance(data.get("audit"), list) or any(type(a) is not bool for a in data["audit"])):
            raise ValueError("Invalid Pi response")
        local = any(t in LOCAL_TOPICS for t in data["topics"])
        if ("reply" not in data or (data["modelCalls"] == 0) != bool(turn["localTopic"])
                or (turn["localTopic"] and data["topics"] != [turn["localTopic"]])
                or (local and (len(data["topics"]) != 1 or data["reply"] is not None
                               or data["pendingClarification"] is not None))
                or (not local and (data["audit"] != [True] * data["modelCalls"] or not isinstance(data["reply"], str)
                                   or not 1 <= len(data["reply"].strip()) <= 2000))):
            raise ValueError("Invalid Pi answer")
        return data
    except (ValueError, OSError) as exc:
        raise ServiceError(502, "模型服务暂不可用，请稍后重试或联系人工服务台。") from exc
    finally:
        if steering:
            steering.close()
        # Cancellation during spawn can race with OS process creation.
        if proc is None and not spawn.cancelled():
            try:
                proc = await spawn
            except OSError:
                pass
        if proc is not None and proc.returncode is None:
            # 取消按钮、HTTP 断连和超时共用控制帧。让 Pi 先清空队列、停止推理并释放会话。
            try:
                async with asyncio.timeout(2):
                    await proc.communicate(None if proc.stdin.is_closing() else b'{"cancel":true}\n')
            except (TimeoutError, OSError):
                pass
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.communicate()
