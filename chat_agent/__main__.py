"""使用 python -m chat_agent 启动终端聊天程序。"""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

# 直接运行脚本时，当前目录会加入 sys.path，但不会设置包名。
if __package__:
    from .agent import DEFAULT_MODEL, ChatAgent, ChatError
    from .memory import MemoryStore, MemoryError
    from .safe_tools import terminal_text
    from . import logsetup
else:
    from agent import DEFAULT_MODEL, ChatAgent, ChatError
    from memory import MemoryStore, MemoryError
    from safe_tools import terminal_text
    import logsetup


def _show_sessions(store):
    try:
        sessions = store.list_sessions()
    except MemoryError as exc:
        print(f"无法列出会话：{exc}", file=sys.stderr, flush=True)
        return
    if not sessions:
        print("暂无已保存的会话。")
        return

    print("已保存的会话：")
    for session in sessions:
        status = f" · {session['status']}" if session.get("status") else ""
        print(f"  会话:{session['id']}  {session['title']} · {session['updated_at']}{status}")


def _reply(agent, text):
    started = False
    notices = []

    def show_chunk(chunk):
        nonlocal started
        safe = terminal_text(chunk.replace("\r\n", "\n"))
        if safe:
            print(safe if started else f"Agent：{safe}", end="", flush=True)
            started = True

    def show_notice(notice):
        # 通知可能在两个文本片段之间到达，需与流式输出的 Markdown 分开显示。
        if started:
            notices.append(terminal_text(notice))
        else:
            print(terminal_text(notice), flush=True)

    def approve_cli(request):
        nonlocal started
        if not sys.stdin.isatty():
            return False
        if started:
            print(flush=True)
            started = False
        print("[本地 CLI 审批]", flush=True)
        print(terminal_text(f"操作：{request.action}\n目标：{request.path}\n影响：{request.effect}"), flush=True)
        try:
            return input("确认本次操作？仅输入 YES 执行（默认拒绝）：").strip() == "YES"
        except (EOFError, KeyboardInterrupt):
            print(flush=True)
            return False

    try:
        agent.reply(text, on_chunk=show_chunk, on_notice=show_notice, on_approve=approve_cli)
    except (ChatError, MemoryError) as exc:
        error = exc
    else:
        error = None

    if started:
        print(flush=True)
    for notice in notices:
        print(notice, flush=True)
    if error is not None:
        print(f"错误：{error}", file=sys.stderr, flush=True)
    else:
        print(flush=True)


def main() -> int:
    logsetup.setup()
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", interpolate=False)
    api_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        print("请先在项目根目录的 .env 中填写 DEEPSEEK_API_KEY。", file=sys.stderr)
        return 1

    model = os.getenv("DEEPSEEK_MODEL", "").strip() or DEFAULT_MODEL
    try:
        store = MemoryStore()
    except MemoryError as exc:
        print(f"无法打开会话存储：{exc}", file=sys.stderr, flush=True)
        return 1

    print(f"DeepSeek 聊天 · {model}")
    print("/sessions 列出会话，/new 或 /reset 新建会话（保留旧会话），/exit 退出")
    _show_sessions(store)
    agent = None
    try:
        while True:
            prompt = "你：" if agent is not None else "请选择会话（回车或 /new 新建，例：会话:01 续聊）："
            text = input(prompt).strip()
            if text == "/exit":
                break
            if text == "/sessions":
                _show_sessions(store)
                continue

            create = text in ("/new", "/reset", "新会话") or (agent is None and text.lower() in ("", "new"))
            prefix, colon, session_id = text.replace("：", ":", 1).partition(":")
            resume = bool(colon) and prefix.strip() == "会话"
            if create or resume:
                if resume and not session_id.strip():
                    print("请指定会话编号，例如：会话:01。")
                    continue
                try:
                    session = store.create_session() if create else store.open_session(session_id.strip())
                    agent = ChatAgent(api_key, model, session=session)
                except (ChatError, MemoryError) as exc:
                    print(f"无法选择会话：{exc}", file=sys.stderr, flush=True)
                    continue
                action = "新建" if create else "打开"
                print(f"已{action}会话:{session.id}。")
            elif agent is None:
                print("请用 /new 新建会话，或输入会话编号续聊，例如：会话:01。")
            elif text:
                _reply(agent, text)
    except (EOFError, KeyboardInterrupt):
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
