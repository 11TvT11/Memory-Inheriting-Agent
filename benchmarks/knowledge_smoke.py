"""用临时会话和真实本地网页验证双层图谱，浏览器不接入外网。"""
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import sys

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from chat_agent.web import WebServer
from chat_agent.memory import MemoryStore
from chat_agent.task_board import TaskBoard
from chat_agent.cognition import Cognition
from chat_agent.task_graph import TaskGraph, fingerprint
from chat_agent.selection import Selection


def prepare(root):
    store = MemoryStore(root/"sessions")
    session = store.create_session(workspace=str(root))
    board = TaskBoard(session,root)
    board.start("b"*32,"蓝桥采购 · 费用核对",None)
    graph = TaskGraph(board,root,"蓝桥采购")
    g=graph.graph
    view = Selection(g,"chain:orders.txt")
    for i, value in enumerate([43,29,74]):
        key="read:"+str(i)
        file="file:订单"+str(i)+".txt"
        (root/file[5:]).write_text(str(value),encoding="utf8")
        g.put(file,"file",fingerprint(root,file[5:]))
        g.put(key,"fact",str(value),[file])
        g.nodes[key]["ref"]="ref"+str(i)
        view.append(key,("P"+str(i),"办公",value),"ref"+str(i))
    view.limit("read:0","办公",50)
    view.exclude("read:0",[])
    view.evaluate()
    graph.save()
    board.progress(status="completed",turn=1)
    cog=Cognition(board)
    cog.capture(1,"蓝桥采购我偏好本地供应商","入选 P0、P1",[dict(objective="核对订单")],
                [dict(evidence_ids=["ref0","ref1","ref2"])],[])
    return store


def smoke(page,server):
    errors=[]
    page.on("pageerror",lambda e:errors.append(str(e)))
    page.set_default_timeout(6000)
    page.goto(server.origin)
    page.locator(".session-button").first.click()
    page.locator("#knowledge-open").click()
    page.locator("#kg-map .kg-node").first.wait_for()
    page.locator('#kg-map [aria-label="办公 · 上限 50"]').click()
    page.get_by_role("button",name="修改",exact=True).click()
    page.locator("#kg-detail textarea").fill("办公 · 上限 35")
    page.get_by_role("button",name="保存并确认",exact=True).click()
    page.locator('#kg-map [aria-label="入选 1 项 · P1"]').first.wait_for()
    page.locator('#kg-map [aria-label="P0 · 排除"]').wait_for()
    page.locator("#kg-add").click()
    page.locator("#kg-detail textarea").fill("蓝桥采购需要编号")
    page.get_by_role("button",name="保存并确认",exact=True).click()
    page.locator("#kg-detail .kg-body",has_text="蓝桥采购需要编号").wait_for()
    page.get_by_role("button",name="否定",exact=True).click()
    page.locator("#kg-detail small",has_text="已否定").wait_for()
    page.get_by_role("button",name="确认",exact=True).click()
    page.locator("#kg-detail small",has_text="已确认").wait_for()
    page.locator('#kg-map .conclusion[aria-label="入选 1 项 · P1"]').click()
    for w in [1280,390]:
        page.set_viewport_size(dict(width=w,height=860))
        assert page.evaluate("document.querySelector('#knowledge').scrollWidth <= document.querySelector('#knowledge').clientWidth+1")
        if "--preview" in sys.argv:
            page.screenshot(path=str(ROOT/"logs"/f"kg-{w}.png"))
    assert not errors, errors


if __name__=="__main__":
    with TemporaryDirectory(dir=ROOT) as temp, sync_playwright() as pw:
        server=WebServer(0,prepare(Path(temp)),"fake")
        Thread(target=server.serve_forever,daemon=True).start()
        try:
            browser=pw.chromium.launch(channel="msedge",headless=True)
            smoke(browser.new_page(),server)
            browser.close()
            print("OK")
        finally:
            server.shutdown()
            server.server_close()
