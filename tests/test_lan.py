"""覆盖手机配对与旁观进度。单元测试不监听外部网卡。"""
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from chat_agent import lan
from chat_agent.web import Handler


class LanTests(unittest.TestCase):
    def listener(self):
        with patch.object(lan,"certificate",return_value=(None,"test")):
            server = lan.LanServer(None,"127.0.0.1",0,None)
        self.addCleanup(server.server_close)
        return server

    def test_no_public_or_loopback_listener(self):
        for address in ("127.0.0.1","0.0.0.0","8.8.8.8","172.32.1.2","::1","localhost"):
            self.assertFalse(lan.private(address))
        for address in ("192.168.1.2","10.0.0.1","172.31.0.1"):
            self.assertTrue(lan.private(address))
        with patch.object(lan,"addresses",return_value=["192.168.1.2"]):
            with self.assertRaises(ValueError):
                lan.Sharing().start(None,"192.168.1.3",None)

    def test_one_time_code_expires_and_can_be_revoked(self):
        server = self.listener()
        pin = server.pin
        self.assertFalse(server.valid(""))
        cookie = server.login(pin)
        self.assertTrue(server.valid(cookie))
        self.assertIsNone(server.login(pin))
        self.assertIsNone(server.info()["pin"])
        with patch.object(lan,"monotonic",return_value=server.expires+1):
            self.assertFalse(server.valid(cookie))
        with patch.object(server,"shutdown"):
            server.close_access()
        self.assertFalse(server.valid(cookie))

    def test_failed_logins_block_guesses(self):
        server = self.listener()
        for _ in range(5):
            self.assertIsNone(server.login("wrong"))
        self.assertIsNone(server.login(server.pin))
        self.assertTrue(server.info()["locked"])
        fresh = self.listener()
        with patch.object(lan,"monotonic",return_value=fresh.expires):
            self.assertIsNone(fresh.login(fresh.pin))

    def test_revocation_during_upload_blocks_action(self):
        server = self.listener()
        cookie = server.login(server.pin)
        handler = object.__new__(Handler)
        handler.remote = True
        handler.site = server
        handler.headers = {"Cookie": "__Host-vct="+cookie}
        handler._authorize = lambda **kwargs: handler._paired()
        handler.path = "/api/sessions/01/chat"
        handler._json = Mock()
        handler._chat = Mock()

        def read_body():
            with patch.object(server,"shutdown"):
                server.close_access()
            return {"text":"继续"}

        handler._body = read_body
        handler.do_POST()
        self.assertEqual(handler._json.call_args.args[0],401)
        handler._chat.assert_not_called()

    def test_live_approval_and_final_state(self):
        live = lan.Live()
        approvals = SimpleNamespace(lock=Lock(),pending={"x":{"answered":False}})
        live.start("01","run","测试")
        live.emit("approval",dict(id="x"))
        live.emit("tree",dict(node=dict(id="n",status="running")))
        live.emit("chunk",dict(text="进度"))
        first = live.view(approvals)
        self.assertEqual(first["approval"]["id"],"x")
        approvals.pending["x"]["answered"]=True
        live.emit("tree",dict(node=dict(id="n",status="completed")))
        current = live.view(approvals)
        self.assertNotIn("approval",current)
        self.assertEqual(current["tree"],[dict(id="n",status="completed")])
        self.assertEqual(first["tree"][0]["status"],"running")
        live.finish()
        self.assertNotIn("answer",live.view(approvals))
        self.assertFalse(live.view(approvals)["running"])
