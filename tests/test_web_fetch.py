import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from chat_agent.safe_tools import ToolError
from chat_agent.web_fetch import FETCH_URL, MAX_EXCERPT, read_web_page


class WebFetchTests(unittest.TestCase):
    @patch("chat_agent.web_fetch.build_opener")
    def test_returns_bounded_excerpt_from_hosted_public_fetch(self, opener):
        link = "https://example.com/schedule"
        content = "赛程\n" + "字" * 2600
        opener.return_value.open.return_value = io.BytesIO(json.dumps({"title": "日程", "content": content}).encode())
        result = read_web_page("test-key", link, offset=2)
        req = opener.return_value.open.call_args.args[0]
        self.assertEqual(req.full_url, FETCH_URL)
        self.assertEqual(req.get_header("Authorization"), "Bearer test-key")
        self.assertEqual(json.loads(req.data), {"url": link})
        self.assertEqual(result["excerpt"], content[2:MAX_EXCERPT + 2])
        self.assertEqual(result["next_offset"], MAX_EXCERPT + 2)

    @patch("chat_agent.web_fetch.build_opener")
    def test_blocks_private_credentials_and_signature_urls_without_network(self, opener):
        for url in ("https://127.0.0.1/x", "http://[::1]/x", "https://x.internal/foo", "file:///etc/passwd",
                    "https://user:password@example.com/", "https://example.com/?access_token=secret",
                    "https://example.com/?X-Amz-Signature=example", "https://example.com/?data=test-key"):
            with self.subTest(url=url), self.assertRaises(ToolError):
                read_web_page("test-key", url)
        opener.assert_not_called()

    @patch("chat_agent.web_fetch.build_opener")
    def test_failure_does_not_return_untrusted_server_error_body(self, opener):
        opener.return_value.open.side_effect = HTTPError(FETCH_URL, 403, "Forbidden", {}, io.BytesIO(b"sensitive"))
        with self.assertRaisesRegex(ToolError, "HTTP 403") as exc:
            read_web_page("test-key", "https://example.com/")
        self.assertNotIn("sensitive", str(exc.exception))
