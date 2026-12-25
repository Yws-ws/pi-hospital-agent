import argparse
import asyncio
import json
import os
import secrets
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from dotenv import load_dotenv

from .policy import accounts_from


def init():
    accounts = [dict(patient=patient, token=secrets.token_hex(32)) for patient in (None, "demo-a", "demo-b")]
    try:
        fd = os.open(".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        print("沿用已有的 .env。")
        return
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write("DEEPSEEK_API_KEY=\nDEEPSEEK_MODEL=deepseek-flash\nHOSPITAL_ACCOUNTS_JSON=")
        file.write(json.dumps(accounts, separators=(",", ":")) + "\n")
    print("已创建 .env。请配置 DEEPSEEK_API_KEY。")


def main():
    parser = argparse.ArgumentParser(prog="python -m hospital_agent")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    commands.add_parser("serve")
    ask = commands.add_parser("ask")
    ask.add_argument("who", choices=["visitor", "demo-a", "demo-b"])
    ask.add_argument("question")
    ask.add_argument("sessionId", nargs="?")
    ask.add_argument("--include-my-visit", action="store_true")
    ask.add_argument("--style", choices=["detail", "steps", "brief"])
    ask.add_argument("--language", choices=["zh", "en"])
    args = parser.parse_args()
    if args.command == "init":
        return init()
    load_dotenv(".env", override=False, interpolate=False)
    accounts = accounts_from(os.getenv("HOSPITAL_ACCOUNTS_JSON"))
    port = int(os.getenv("PORT", "3100"))
    if args.command == "serve":
        import uvicorn
        from .memory import summarize_public
        from .retrieval import load_search
        from .server import create_app

        memory = os.getenv("HOSPITAL_MEMORY_LLM", "1") == "1"
        app = create_app(accounts, os.getenv("DEEPSEEK_API_KEY"), os.getenv("DEEPSEEK_MODEL") or "deepseek-flash",
                         memory_model=summarize_public if memory else None, search=load_search() if memory else None)
        config = uvicorn.Config(app, host=os.getenv("HOST") or "127.0.0.1", port=port, workers=1,
                                timeout_graceful_shutdown=48)
        # asyncio.run uses the native subprocess-capable event loop on Windows.
        asyncio.run(uvicorn.Server(config).serve())
        return
    patient = None if args.who == "visitor" else args.who
    token = next((token for token, identity in accounts.items() if identity == patient), None)
    if token is None:
        parser.error("该身份未配置。")
    body = dict(question=args.question, includeMyVisit=args.include_my_visit or os.getenv("INCLUDE_MY_VISIT") == "true")
    if args.sessionId:
        body["sessionId"] = args.sessionId
    if args.style:
        body["style"] = args.style
    if args.language:
        body["language"] = args.language
    request = Request(f"http://127.0.0.1:{port}/v1/chat", data=json.dumps(body).encode(),
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=50) as response:
            print(response.read().decode("utf-8"))
    except HTTPError as exc:
        print(exc.read().decode("utf-8"), file=sys.stderr)
        return 1
    except URLError:
        print("无法连接医院服务，请检查端口及服务状态。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
