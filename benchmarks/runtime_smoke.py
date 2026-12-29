"""离线检查后台发送、预算、任务切换和工作流确认，不使用真实模型。"""
from ui_smoke import (ROOT, TemporaryDirectory, Path, Thread, Event, ChatAgent, WebServer,
                      MemoryStore, sync_playwright, os, patch, invoke)
from chat_agent.experience import Experience
from contextlib import ExitStack


def run():
    with ExitStack() as stack:
        folder=stack.enter_context(TemporaryDirectory(dir=ROOT))
        pw=stack.enter_context(sync_playwright())
        gate=Event()
        server=WebServer(0,MemoryStore(Path(folder)/"memory"),"dummy")
        first=server.store.create_session(title="任务甲",workspace=folder)
        second=server.store.create_session(title="任务乙",workspace=folder)
        library=Experience(first,folder)
        calls=[invoke("read_local_file",path=p)["tool_calls"][0] for p in ("a.txt","b.txt")]
        library.candidate("first","核实两份资料",[{"tool_calls":calls}])
        Thread(target=server.serve_forever,daemon=True).start()
        stack.callback(server.server_close)
        stack.callback(server.shutdown)
        stack.callback(gate.set)
        def reply(agent,messages,*args,**kwargs):
            if agent._session.id==first.id:
                gate.wait(24)
                return {"content":"甲已结束"}
            return {"content":"乙已完成"}
        stack.enter_context(patch.object(ChatAgent,"_completion",reply))
        browser=pw.chromium.launch(channel="msedge",headless=True)
        stack.callback(browser.close)
        page=browser.new_page(viewport=dict(width=1360,height=860))
        page.set_default_timeout(7000)
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.goto(server.origin)
        page.locator(".session-button",has_text="任务甲").click()
        page.click("#library-open")
        page.click("[data-role=workflow]")
        page.get_by_text("确认复用",exact=True).click()
        page.get_by_text("已确认 · 1 次",exact=True).wait_for()
        page.click("#library-close")
        page.click("#budget-open")
        page.fill("input[name=requests]","4")
        page.click("#limits button[type=submit]")
        page.fill("#message-input","执行甲")
        page.click("#background-send")
        page.wait_for_selector("#live-banner")
        assert server.runtime.view(first.id)["limits"]["requests"]==4
        page.locator(".session-button",has_text="任务乙").click()
        page.fill("#message-input","执行乙")
        page.click("#send-message")
        page.get_by_text("乙已完成",exact=True).first.wait_for()
        assert server.runtime.active(first.id)
        page.click("#tasks-open")
        page.locator("#active-jobs button",has_text="执行甲").click()
        page.wait_for_selector("#update-line")
        gate.set()
        page.get_by_text("甲已结束",exact=True).first.wait_for()
        assert second.snapshot().last_turn==1 and not errors,errors
        print("OK")


if __name__=="__main__":
    run()
