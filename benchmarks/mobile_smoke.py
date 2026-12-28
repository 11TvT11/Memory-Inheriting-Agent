"""双浏览器验证配对、跨端观察、审批和断线续聊。仅绑定回环地址，模型使用模拟回复。"""
import os
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import patch

from ui_smoke import ROOT, ChatAgent, WebServer, MemoryStore, sync_playwright
from chat_agent import lan
from chat_agent.safe_tools import Approval


def run():
    release = Event()
    errors = []

    class Agent(ChatAgent):
        def reply(self, text, **options):
            options["on_context"](dict(used=12,limit=1000,phase="ready"))
            if text=="电脑任务":
                options["on_chunk"]("正在处理")
                if not options["on_approve"](Approval("create_empty_file","demo.md","模拟审批")):
                    raise AssertionError("审批未通过")
                release.wait(15)
            answer = "完成"+text
            self._session.save_turn(self._session.snapshot().last_turn,
                [dict(role="user",content=text),dict(role="assistant",content=answer)])
            return answer

    with ExitStack() as stack:
        tmp = stack.enter_context(TemporaryDirectory(dir=ROOT))
        os.environ["TEMP"]=os.environ["TMP"]=tmp
        pw = stack.enter_context(sync_playwright())
        server = WebServer(0,MemoryStore(Path(tmp)/"memory"),"dummy",agent_factory=Agent)
        server.store.create_session(title="跨端测试")
        stack.enter_context(patch.object(lan,"addresses",return_value=["127.0.0.2"]))
        stack.enter_context(patch.object(lan,"private",side_effect=lambda ip:ip.startswith("127.")))
        Thread(target=server.serve_forever,daemon=True).start()
        stack.callback(server.server_close)
        stack.callback(server.shutdown)
        stack.callback(release.set)
        browser = pw.chromium.launch(channel="msedge",headless=True)
        stack.callback(browser.close)
        pc = browser.new_page(viewport=dict(width=1360,height=880))
        phone = browser.new_page(viewport=dict(width=390,height=820),ignore_https_errors=True)
        for page in (pc,phone):
            page.on("pageerror",lambda e:errors.append(str(e)))
            page.set_default_timeout(9500)
        pc.goto(server.origin)
        pc.click(".session-button")
        pc.click("#phone-open")
        pc.click("#phone-start")
        pc.wait_for_selector("#phone-info")
        url = pc.inner_text("#phone-url")
        code = pc.inner_text("#phone-code")
        pc.click("#phone-close")
        phone.goto(url)
        assert server.token not in phone.content()
        pc.fill("#message-input","电脑任务")
        pc.click("#send-message")
        pc.wait_for_selector("#approval-dialog[open]")
        phone.fill("input[name=code]",code)
        phone.click("button[type=submit]")
        phone.wait_for_selector("#approval-dialog[open]")
        phone.click("#approval-allow")
        pc.wait_for_selector("#approval-dialog",state="hidden")
        pc.close()
        phone.reload()
        phone.get_by_text("正在处理",exact=True).first.wait_for()
        release.set()
        phone.get_by_text("完成电脑任务",exact=True).first.wait_for()
        phone.fill("#message-input","手机续聊")
        phone.click("#send-message")
        phone.get_by_text("完成手机续聊",exact=True).first.wait_for()
        # 故意延迟一次状态刷新，验证关闭操作优先，过时结果不能重新显示共享。
        desktop = browser.new_page(viewport=dict(width=1360,height=880))
        desktop.set_default_timeout(9500)
        desktop.on("pageerror",lambda e:errors.append(str(e)))
        desktop.goto(server.origin)
        desktop.wait_for_function("document.querySelector('#phone-badge').textContent==='已配对'")
        delayed = []
        def hold_refresh(route):
            if route.request.method=="GET":
                delayed.append(route)
            else:
                route.continue_()
        desktop.route("**/api/sharing",hold_refresh)
        with desktop.expect_request("**/api/sharing"):
            desktop.click("#phone-open")
        before = server.sharing.info()
        desktop.click("#phone-stop")
        desktop.wait_for_selector("#phone-info",state="hidden")
        assert server.sharing.listener is None
        delayed[0].fulfill(json=before)
        desktop.wait_for_function("document.querySelector('#phone-badge').textContent==='↗'")
        assert desktop.is_visible("#phone-setup")
        assert not errors,errors
        print("OK")


if __name__=="__main__":
    run()
