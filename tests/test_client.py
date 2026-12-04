import email.message
import hashlib
import importlib.util
import io
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch
from urllib.request import BaseHandler
from urllib.response import addinfourl

spec = importlib.util.spec_from_file_location(
    "muninn", Path(__file__).parents[1] / "scripts/muninn.py"
)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.session = str(uuid.uuid4())
        self.photo = str(uuid.uuid4())
        self.content = b"\xff\xd8\xffsynthetic\xff\xd9"
        self.sha = hashlib.sha256(self.content).hexdigest()
        self.client = mod.Client(
            {
                "origin": "https://relay.example.test",
                "app_token": "test-only",
                "gateway_token": "test-only",
            },
            "host-a",
            "chat-a",
        )
        self.calls = []
        self.state = {
            "id": self.session,
            "environment": "host-a",
            "thread": "chat-a",
            "state": "done",
            "photos": [
                {"id": self.photo, "sha256": self.sha, "size": len(self.content)}
            ],
        }
        self.client.request = self.request

    def request(self, method, path, data=None, session=None, binary=False):
        self.calls.append((method, path))
        if binary:
            return self.content
        if path.endswith("/ack"):
            self.state["state"] = "delivered"
            self.state["remote_deleted"] = True
            return {"state": "delivered"}
        return self.state

    def test_verified_files_then_ack_and_repeat_without_download(self):
        result = self.client.fetch(self.session, self.temp.name)
        self.assertEqual(Path(result["files"][0]).read_bytes(), self.content)
        self.assertTrue(self.calls[-2][1].endswith("/ack"))
        self.assertEqual(self.calls[-1][0], "GET")
        self.assertTrue(result["remote_deleted"])
        self.calls = []
        self.state["state"] = "delivered"
        self.client.fetch(self.session, self.temp.name)
        self.assertFalse(any("/photos/" in path for _, path in self.calls))

    def test_corruption_never_acknowledges(self):
        self.state["photos"][0]["sha256"] = "0" * 64
        with self.assertRaises(mod.ClientError):
            self.client.fetch(self.session, self.temp.name)
        self.assertFalse(any(path.endswith("/ack") for _, path in self.calls))

    def test_wrong_thread_never_downloads(self):
        self.state["thread"] = "other"
        with self.assertRaises(mod.ClientError):
            self.client.fetch(self.session, self.temp.name)
        self.assertEqual(len(self.calls), 1)

    def test_duplicate_manifest_never_acknowledges(self):
        self.state["photos"] *= 2
        with self.assertRaises(mod.ClientError):
            self.client.fetch(self.session, self.temp.name)
        self.assertFalse(any(path.endswith("/ack") for _, path in self.calls))

    def test_delivery_token_binds_all_three_fields(self):
        token = self.client.delivery_token(self.session)
        self.client.thread = "different"
        self.assertNotEqual(token, self.client.delivery_token(self.session))
        self.client.thread = "chat-a"
        self.client.environment = "host-b"
        self.assertNotEqual(token, self.client.delivery_token(self.session))

    def test_maintenance_paginates_and_prunes(self):
        pages = iter(
            [
                {"purged_sessions": 25, "more": True},
                {"purged_sessions": 2, "more": False},
            ]
        )
        self.client.request = lambda *args, **kwargs: next(pages)
        result = mod.maintain(self.client, self.temp.name, 7)
        self.assertEqual(result["purged_sessions"], 27)

    def test_maintenance_credential_failure_propagates_without_phone(self):
        with (
            patch.object(
                mod, "load_config", return_value={"alert_command": ["notify"]}
            ),
            patch.object(
                mod,
                "credential_bundle",
                side_effect=mod.ClientError("Synthetic credential failure"),
            ),
            patch.object(mod.subprocess, "run") as notify,
            patch.object(
                mod.sys, "argv", ["muninn", "--thread", "maintenance", "maintain"]
            ),
        ):
            notify.return_value.returncode = 0
            with self.assertRaisesRegex(
                mod.ClientError, "Synthetic credential failure"
            ):
                mod.main()
            notify.assert_not_called()

    def test_maintenance_storage_failure_propagates_without_phone(self):
        with (
            patch.object(
                mod, "load_config", return_value={"alert_command": ["notify"]}
            ),
            patch.object(
                mod, "run", side_effect=mod.ClientError("Synthetic storage failure")
            ),
            patch.object(mod.subprocess, "run") as notify,
            patch.object(
                mod.sys, "argv", ["muninn", "--thread", "maintenance", "maintain"]
            ),
        ):
            notify.return_value.returncode = 0
            with self.assertRaisesRegex(mod.ClientError, "Synthetic storage failure"):
                mod.main()
            notify.assert_not_called()

    def test_acknowledgement_recovery_uses_local_verified_bytes(self):
        self.client.fetch(self.session, self.temp.name)
        self.calls = []
        self.state["state"] = "acknowledging"
        self.client.fetch(self.session, self.temp.name)
        self.assertFalse(any("/photos/" in path for _, path in self.calls))

    def test_no_redirect(self):
        with self.assertRaises(mod.ClientError):
            mod.NoRedirect().redirect_request(
                None, None, 302, "", {}, "https://elsewhere.example.test"
            )

    def test_cache_symlink_refused(self):
        link = Path(self.temp.name) / "link"
        link.symlink_to(self.temp.name)
        with self.assertRaises(mod.ClientError):
            mod.private_directory(link)

    def test_cache_inside_repository_refused(self):
        (Path(self.temp.name) / ".git").mkdir()
        with self.assertRaises(mod.ClientError):
            mod.private_directory(Path(self.temp.name) / "photos")

    def test_windows_credential_command_uses_no_window_flag(self):
        completed = type(
            "Result",
            (),
            {
                "returncode": 0,
                "stdout": json.dumps(
                    {
                        "origin": "https://muninn.example.test",
                        "gateway_token": "gw",
                        "app_token": "app",
                    }
                ).encode("utf-8"),
            },
        )()
        with (
            patch.object(mod.os, "name", "nt"),
            patch.object(mod.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True),
            patch.object(mod.subprocess, "run", return_value=completed) as run,
        ):
            bundle = mod.credential_bundle(
                {
                    "origin": "https://muninn.example.test",
                    "credential_command": ["python.exe", "muninn_wincred.py", "get"],
                }
            )
            self.assertEqual(bundle["origin"], "https://muninn.example.test")
            self.assertEqual(run.call_args.kwargs["creationflags"], 0x08000000)


class CapturingHTTPSHandler(BaseHandler):
    """Answers HTTPS requests locally after urllib applies its default headers."""

    handler_order = 100  # Run before the real HTTPSHandler opens a connection.

    def __init__(self, body):
        self.body = body
        self.requests = []

    def https_open(self, req):
        self.requests.append(req)
        headers = email.message.Message()
        headers["Content-Type"] = "application/json"
        response = addinfourl(io.BytesIO(self.body), headers, req.full_url, 200)
        response.msg = "OK"
        return response


class RequestHeaderTests(unittest.TestCase):
    def test_request_identifies_with_explicit_user_agent(self):
        client = mod.Client(
            {
                "origin": "https://relay.example.test",
                "app_token": "test-only",
                "gateway_token": "test-only",
            },
            "host-a",
            "chat-a",
        )
        capture = CapturingHTTPSHandler(b'{"ok": true}')
        client.opener = mod.build_opener(mod.NoRedirect(), capture)
        self.assertEqual(client.request("POST", "/api/cleanup", {}), {"ok": True})
        sent = capture.requests[0]
        self.assertEqual(sent.get_header("User-agent"), mod.USER_AGENT)
        agents = [v for k, v in sent.header_items() if k.lower() == "user-agent"]
        self.assertEqual(agents, [mod.USER_AGENT])
        self.assertNotIn("Python-urllib", mod.USER_AGENT)


if __name__ == "__main__":
    unittest.main()
