"""Run a single Pi turn and reap its process even if the HTTP task is cancelled."""
import asyncio
import json
import os
import subprocess
from pathlib import Path

from .policy import LOCAL_TOPICS, TOPICS

ADAPTER = Path(__file__).resolve().parents[1] / "bridge" / "pi.mjs"


class ServiceError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


async def run_pi(turn, key, model, *, adapter=ADAPTER, on_progress=None):
    # Do not give the SDK the hospital account table (or unrelated host credentials).
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE",
                                       "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS") if k in os.environ}
    env.update(DEEPSEEK_API_KEY=key, DEEPSEEK_MODEL=model)
    # Pi 导读｜第 2、7 章：这是本项目的单轮 JSON 协议，不是 Pi CLI 的 RPC；子进程直接调用 createAgentSession。
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        "node", str(adapter), cwd=ADAPTER.parent.parent, env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
    proc = None
    try:
        proc = await asyncio.shield(spawn)
        encoded = (json.dumps(dict(turn, progress=on_progress is not None), ensure_ascii=False) + "\n").encode("utf-8")
        proc.stdin.write(encoded)
        await proc.stdin.drain()
        proc.stdin.close()  # Node reads one request through EOF; stdout remains live.
        data = None
        async for line in proc.stdout:
            frame = json.loads(line)
            if (on_progress is not None and isinstance(frame, dict) and set(frame) == {"stage"}
                    and frame["stage"] in ("model", "draft", "check") and data is None):
                on_progress(frame["stage"])
            elif isinstance(frame, dict) and data is None:
                data = frame
            else:
                raise ValueError("Invalid Pi frame")
        await proc.wait()
        if proc.returncode:
            raise ValueError("Pi exited")
        if isinstance(data, dict) and data.get("error") == 413:
            if data.get("limit") == "question":
                raise ServiceError(413, "提问超过本轮字符上限。")
            raise ServiceError(413, "模型输入已超出 24,000 字节预算。")
        if (not isinstance(data, dict) or not isinstance(data.get("topics"), list) or not data["topics"]
                or any(t not in TOPICS for t in data["topics"])
                or "pendingClarification" not in data or (data["pendingClarification"] is not None
                    and data["pendingClarification"] not in data["topics"])
                or type(data.get("modelCalls")) is not int or data["modelCalls"] not in (0, 1)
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
                or (not local and (data["audit"] != [True] or not isinstance(data["reply"], str)
                                   or not 1 <= len(data["reply"].strip()) <= 2000))):
            raise ValueError("Invalid Pi answer")
        return data
    except (ValueError, OSError) as exc:
        raise ServiceError(502, "模型服务暂不可用，请稍后重试或联系人工服务台。") from exc
    finally:
        # Cancellation during spawn can race with OS process creation.
        if proc is None and not spawn.cancelled():
            try:
                proc = await spawn
            except OSError:
                pass
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.communicate()
