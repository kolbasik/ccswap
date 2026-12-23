"""The whole cycle in one open session of the installed Claude Code: made-up accounts, a mock API on
localhost and a throwaway config folder. Run it after a Claude Code update."""

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from ccswap import Swap, TokenFiles, probe, signed_in_account

TOKENS = {"first": f"sk-ant-oat01-{'F' * 95}", "second": f"sk-ant-oat01-{'S' * 95}"}


class Api(BaseHTTPRequestHandler):
    limits = {}

    def log_message(self, *args):
        pass

    def answer(self, code, kind, body, **headers):
        self.send_response(code)
        for name, value in {"content-type": kind, "content-length": len(body), **headers}.items():
            self.send_header(name.replace("_", "-"), str(value))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.answer(404, "application/json", b"{}")

    do_HEAD = do_GET

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        if "/v1/messages" not in self.path:
            return self.do_GET()
        who = next((name for name, token in TOKENS.items() if token in self.headers.get("authorization", "")), "main")
        if time.time() < Api.limits.get(who, 0):
            limit = "anthropic_ratelimit_unified_"
            return self.answer(429, "application/json", b'{"type":"error","error":{"type":"rate_limit_error","message":"limit"}}', x_should_retry="false",
                               **{f"{limit}status": "rejected", f"{limit}reset": Api.limits[who], f"{limit}representative_claim": "five_hour"})
        message = {"id": "m", "type": "message", "role": "assistant", "model": request["model"], "content": [], "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}
        events = [("message_start", {"message": message}), ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
                  ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": who}}), ("content_block_stop", {"index": 0}),
                  ("message_delta", {"delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 1}}), ("message_stop", {})]
        self.answer(200, "text/event-stream", "".join(f"event: {e}\ndata: {json.dumps({'type': e, **d})}\n\n" for e, d in events).encode())


@unittest.skipUnless(shutil.which("claude") and shutil.which("ccswap"), "needs `claude` and an installed `ccswap`")
class CycleTest(unittest.TestCase):
    def test_open_session_moves_through_fallbacks_and_back_after_reset(self):
        # Arrange
        folder = tempfile.TemporaryDirectory(prefix="ccswap-cycle-", ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        config, project = root / "config", root / "project"
        for path in (config, project, root / "home"):
            path.mkdir()
        api = ThreadingHTTPServer(("127.0.0.1", 0), Api)
        threading.Thread(target=api.serve_forever, daemon=True).start()
        self.addCleanup(api.server_close)
        self.addCleanup(api.shutdown)
        settings = config / "settings.json"
        settings.write_text('{"permissions": {"allow": ["Read"]}}')
        (config / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True, "oauthAccount": {
            "accountUuid": "00000000-0000-4000-8000-000000000001", "organizationUuid": "00000000-0000-4000-8000-000000000002", "emailAddress": "me@work.example", "organizationName": "Work", "organizationType": "claude_team"}}))
        (config / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "made-up-main", "refreshToken": "made-up-main", "expiresAt": int(time.time() + 86400) * 1000, "scopes": ["user:inference", "user:profile"], "subscriptionType": "team"}}))
        base = f"http://127.0.0.1:{api.server_port}"
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC", "CLAUDE"))}
        env = {**keep, "HOME": str(root / "home"), "CLAUDE_CONFIG_DIR": str(config), "ANTHROPIC_BASE_URL": base, "CCSWAP_TEST_BASE_URL": base, "CLAUDE_CODE_API_KEY_HELPER_TTL_MS": "1000",
               "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1", "CCSWAP_TEST_TOKENS": str(root / "tokens")}
        with mock.patch.dict(os.environ, env, clear=True):
            store = TokenFiles(root / "tokens")
            swap = Swap(config, shutil.which("ccswap"), store, signed_in_account, probe, print)
            main = signed_in_account()
            swap.patch(main=main)
            for name, token in TOKENS.items():
                swap.add(name, token)
            swap.install()
            session = subprocess.Popen([shutil.which("claude"), "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose", "--model", "claude-opus-5-6"],
                                       cwd=project, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
        self.addCleanup(session.stdout.close)
        self.addCleanup(session.wait)
        self.addCleanup(session.kill)
        self.addCleanup(session.stdin.close)

        def say(text):
            session.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}}) + "\n")
            session.stdin.flush()
            for line in session.stdout:
                event = json.loads(line)
                if event.get("type") == "result":
                    return event["result"]
            self.fail("claude ended")

        def wait_until(active):
            end = time.time() + 15
            while swap.state().get("active") != active:
                self.assertLess(time.time(), end, f"no switch; {swap.state()}")
                time.sleep(0.1)
            time.sleep(2.5)  # the open session reloads its settings

        # Act
        answers = [say("one")]
        Api.limits["main"] = int(time.time()) + 20
        answers.append(say("two"))
        wait_until("first")
        until = swap.state()["until"]
        answers.append(say("three"))
        Api.limits["first"] = int(time.time()) + 3600
        answers.append(say("four"))
        wait_until("second")
        answers.append(say("five"))
        time.sleep(max(0, Api.limits["main"] - time.time()) + 1.1)
        say("six, which finds the main reset passed")
        wait_until(None)
        answers.append(say("seven"))

        # Assert
        self.assertRegex(main["label"], r"me@work\.example \(Work")
        self.assertEqual([answers[i] for i in (0, 2, 4, 5)], ["main", "first", "second", "main"])
        self.assertRegex(answers[1] + answers[3], r"hit your 5-hour limit.*\(429\)")
        self.assertEqual(until, Api.limits["main"])
        self.assertEqual(swap.state()["limits"], {"first": Api.limits["first"]})
        self.assertNotIn("apiKeyHelper", json.loads(settings.read_text()))
        self.assertEqual(json.loads(settings.read_text())["permissions"], {"allow": ["Read"]})


if __name__ == "__main__":
    unittest.main()
