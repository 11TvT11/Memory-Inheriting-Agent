"""临时工作区中的本地网页交互检查。模拟模型响应，不接入外网。"""
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread, Event
from unittest.mock import patch
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from chat_agent.web import WebServer
from chat_agent.agent import ChatAgent, ExecutionAgent
from chat_agent.memory import MemoryStore


def invoke(name, **args):
    return {"tool_calls":[dict(type="function",id=name,function=dict(
        name=name,arguments=json.dumps(args,ensure_ascii=False)))]}


def test(page, server, release):
    errors = []
    page.on("pageerror",lambda e: errors.append(str(e)))
    page.set_default_timeout(7000)
    page.goto(server.origin)
    page.wait_for_selector("#send-message")
    page.wait_for_function("!document.querySelector('#message-input').disabled")
    for width in (390, 768, 1280):
        page.set_viewport_size(dict(width=width,height=820))
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        if "--preview" in sys.argv:
            page.screenshot(path=str(ROOT/"docs"/("preview-%d.png"%width)))
    page.fill("#message-input","检查文件")
    page.click("#send-message")
    page.wait_for_selector("#update-line")
    page.fill("#message-input","仅返回版本")
    page.click("#send-message")
    page.get_by_text("仅返回版本",exact=True).first.wait_for()
    release.set()
    page.wait_for_selector("#update-line",state="hidden")
    page.get_by_text("v2 · 已送达",exact=True).wait_for()
    page.click("#library-open")
    page.wait_for_selector("#library-items article")
    page.click("[data-role=execution]")
    page.get_by_text("确认启用",exact=True).first.click()
    page.get_by_text("文件核对 · 生效中",exact=True).wait_for()
    page.click("#library-close")
    page.click("#correct")
    page.fill("#correct-text","重新核实")
    page.click("#correct-send")
    page.get_by_text("继续此任务",exact=True).wait_for()
    page.set_viewport_size(dict(width=390,height=820))
    page.click("#board-toggle")
    page.click("#board-close")
    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
    assert not errors, errors


if __name__=="__main__":
    from contextlib import ExitStack
    with ExitStack() as stack:
        tmp = stack.enter_context(TemporaryDirectory(dir=ROOT))
        os.environ["TEMP"] = os.environ["TMP"] = tmp
        pw = stack.enter_context(sync_playwright())
        server = WebServer(0,MemoryStore(Path(tmp)/"memory"),"dummy")
        release = Event()
        def worker(*args,**kwargs):
            release.wait(12)
            return invoke("read_local_file",path="requirements.txt") if args[0][-1]["role"]=="user" else {"content":"已核对"}
        thread = Thread(target=server.serve_forever,daemon=True)
        thread.start()
        try:
            with patch.object(ChatAgent,"_completion",side_effect=[invoke("dispatch_task",objective="核对文件"),
                    {"content":"已核对版本"}]),patch.object(ExecutionAgent,"_completion",side_effect=worker):
                browser = pw.chromium.launch(channel="msedge",headless=True)
                test(browser.new_page(),server,release)
                browser.close()
                print("OK")
        finally:
            release.set()
            server.shutdown()
            server.server_close()
