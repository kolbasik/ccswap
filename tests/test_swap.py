import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from ccswap import Problem, Swap, TokenFiles, parse_until, token_problem

TOKEN, NEW = f"sk-ant-oat01-{'F' * 95}", f"sk-ant-oat01-{'N' * 95}"
T0 = 1_800_000_000
REFUSED = {"error": "rate_limit", "last_assistant_message": "API Error: Request rejected (429)", "model": "opus"}
HIT = "You've hit your 5-hour limit · resets 1:38am (Europe/Amsterdam)"
WORK, HOME = {"id": "org-1 me@work.example", "label": "me@work.example (Work, team)"}, {"id": "org-2 me@home.example", "label": "me@home.example (max)"}


class SwapTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="ccswap-")
        self.addCleanup(folder.cleanup)
        self.dir, self.time, self.notes, self.signed_in = Path(folder.name), T0, [], WORK
        self.settings_file = self.dir / "settings.json"
        self.settings_file.write_text(json.dumps({"model": "opus"}))
        self.store = TokenFiles(self.dir / "tokens")
        self.store.save("a", TOKEN)
        self.rejected, self.limits = set(), {}
        self.swap = Swap(self.dir, "/bin/ccswap", self.store, lambda: self.signed_in, self.probe, self.notes.append, lambda: self.time)
        self.swap.patch(main=WORK, fallbacks=["a"])

    def probe(self, token, model=None):
        if token in self.rejected:
            raise Problem("401")
        return {"resets_at": self.limits[token]} if token in self.limits else None

    def settings(self):
        return json.loads(self.settings_file.read_text())

    def hit(self, resets_at, text=HIT):
        entry = {"isApiErrorMessage": True, "message": {"content": [{"type": "text", "text": text}]}, "apiErrorParams": {"rate_limit_info": {"resetsAt": resets_at}}}
        transcript = self.dir / "t.jsonl"
        transcript.write_text('{"type":"user"}\n' + json.dumps(entry, separators=(",", ":"), ensure_ascii=False) + "\n", "utf-8")
        return {"error": "rate_limit", "last_assistant_message": text, "transcript_path": str(transcript)}

    def test_main_limit_switches_until_reset_and_keeps_other_settings(self):
        # Act
        self.swap.hook(self.hit(T0 + 3600))
        # Assert
        self.assertEqual(self.settings(), {"model": "opus", "apiKeyHelper": '"/bin/ccswap" helper a'})
        self.assertEqual(self.swap.state()["until"], T0 + 3600)

    def test_helper_before_reset_stays_on_fallback(self):
        # Arrange
        self.swap.hook(self.hit(T0 + 3600))
        self.time = T0 + 3599
        # Act
        printed = self.swap.helper("a")
        # Assert
        self.assertEqual(printed, TOKEN)
        self.assertTrue(self.swap.is_on())

    def test_helper_after_reset_switches_back_and_still_prints_token(self):
        # Arrange
        self.swap.hook(self.hit(T0 + 3600))
        self.time = T0 + 3600
        # Act
        printed = self.swap.helper("a")
        # Assert
        self.assertEqual(printed, TOKEN)
        self.assertEqual(self.settings(), {"model": "opus"})

    def test_late_report_of_main_limit_keeps_fallback(self):
        # Arrange
        self.swap.hook(self.hit(T0 + 3600))
        self.limits[TOKEN] = T0 + 7200
        # Act
        self.swap.hook(self.hit(T0 + 3600))
        # Assert
        self.assertTrue(self.swap.is_on())

    def test_refusal_while_fallback_still_works_changes_nothing(self):
        # Arrange
        self.swap.hook(self.hit(T0 + 3600))
        # Act
        self.swap.hook(REFUSED)
        # Assert
        self.assertEqual(self.swap.state()["active"], "a")

    def test_last_fallback_at_limit_switches_back_and_is_not_reused_before_its_reset(self):
        # Arrange
        self.swap.hook(self.hit(T0 + 3600))
        self.limits[TOKEN] = T0 + 7200
        # Act
        self.swap.hook(REFUSED)
        after_fallback_limit, note = self.swap.is_on(), self.notes[-1]
        self.swap.hook(self.hit(T0 + 3600))
        # Assert
        self.assertFalse(after_fallback_limit)
        self.assertFalse(self.swap.is_on())
        self.assertIn(f"main resets {self.swap.at(T0 + 3600)}, a {self.swap.at(T0 + 7200)}", note)

    def test_next_fallback_takes_over_until_main_reset(self):
        # Arrange
        self.swap.add("b", NEW)
        self.swap.hook(self.hit(T0 + 3600))
        self.limits[TOKEN] = T0 + 7200
        # Act
        self.swap.hook(REFUSED)
        # Assert
        self.assertEqual((self.swap.state()["active"], self.swap.state()["until"]), ("b", T0 + 3600))
        self.assertEqual(self.settings()["apiKeyHelper"], '"/bin/ccswap" helper b')

    def test_first_fallback_is_used_again_after_its_reset(self):
        # Arrange
        self.swap.add("b", NEW)
        self.swap.patch(limits={"a": T0 + 100})
        # Act
        first = self.swap.on()
        self.time = T0 + 101
        second = self.swap.on()
        # Assert
        self.assertEqual((first, second), ("b", "a"))

    def test_same_reset_as_main_says_token_is_from_main_account(self):
        # Arrange
        self.swap.hook(self.hit(T0 + 3600))
        self.limits[TOKEN] = T0 + 3600
        # Act
        self.swap.hook(REFUSED)
        # Assert
        self.assertFalse(self.swap.is_on())
        self.assertIn("probably belongs to it", self.notes[-1])

    def test_token_at_its_limit_is_added_but_not_used_yet(self):
        # Arrange
        self.limits[NEW] = T0 + 600
        # Act
        self.swap.add("b", NEW)
        # Assert
        self.assertIn(f"2. b, at its limit until {self.swap.at(T0 + 600)}", self.swap.status())
        self.assertEqual(self.swap.limited_until("b"), T0 + 600)

    def test_removing_fallback_in_use_returns_to_main(self):
        # Arrange
        self.swap.on("a")
        # Act
        self.swap.remove("a")
        # Assert
        self.assertFalse(self.swap.is_on())
        self.assertEqual((self.swap.fallbacks(), self.store.read("a")), ([], ""))

    def test_same_token_under_second_name_is_refused(self):
        # Act
        with self.assertRaisesRegex(Problem, "already stored as a"):
            self.swap.add("b", TOKEN)
        # Assert
        self.assertEqual(self.swap.fallbacks(), ["a"])

    def test_limit_of_account_that_is_not_main_does_not_switch(self):
        # Arrange
        self.signed_in = HOME
        # Act
        self.swap.hook(self.hit(T0 + 3600))
        # Assert
        self.assertFalse(self.swap.is_on())
        self.assertIn("your main account is me@work.example", self.notes[-1])

    def test_limit_without_reset_time_returns_after_30_minutes(self):
        # Act
        self.swap.hook({**self.hit(1), "transcript_path": "/nonexistent"})
        # Assert
        self.assertEqual(self.swap.state()["until"], T0 + 1800)

    def test_hook_finds_reset_when_system_encoding_is_not_utf8(self):
        # Arrange
        self.swap.patch(main=None)
        env = {**os.environ, "CLAUDE_CONFIG_DIR": str(self.dir), "CCSWAP_TEST_TOKENS": str(self.store.folder), "PYTHONIOENCODING": "cp1252"}
        payload = json.dumps(self.hit(T0 + 3600), ensure_ascii=False).encode("utf-8")
        # Act
        subprocess.run([sys.executable, "-c", "import ccswap; ccswap.main()", "hook"], input=payload, env=env, check=True, capture_output=True)
        # Assert
        self.assertEqual(self.swap.state()["until"], T0 + 3600)

    def test_other_errors_do_not_switch(self):
        # Arrange
        payloads = [{"error": "server_error", "last_assistant_message": HIT}, {"error": "rate_limit", "last_assistant_message": "Server is temporarily limiting requests"}]
        # Act
        for payload in payloads:
            self.swap.hook(payload)
        # Assert
        self.assertFalse(self.swap.is_on())

    def test_company_policy_stops_switch(self):
        # Arrange
        (self.dir / "remote-settings.json").write_text('{"forceLoginOrgUUID": "x"}')
        # Act
        self.swap.hook(self.hit(T0 + 3600))
        # Assert
        self.assertFalse(self.swap.is_on())
        self.assertIn("forceLoginOrgUUID", self.notes[-1])

    def test_missing_token_stops_switch(self):
        # Arrange
        self.store.delete("a")
        # Act
        self.swap.hook(self.hit(T0 + 3600))
        # Assert
        self.assertFalse(self.swap.is_on())
        self.assertIn("no fallback is ready", self.notes[-1])

    def test_other_helper_and_broken_settings_stay_as_they_are(self):
        for text in ('{"apiKeyHelper": "other"}', "{ broken"):
            with self.subTest(text):
                # Arrange
                self.settings_file.write_text(text)
                # Act
                with self.assertRaises(Problem):
                    self.swap.on()
                # Assert
                self.assertEqual(self.settings_file.read_text(), text)

    def test_install_twice_then_uninstall_leaves_only_what_was_there(self):
        # Arrange
        before = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "x"}]}], "StopFailure": [{"hooks": [{"type": "command", "command": "mine"}]}]}, "model": "opus"}
        self.settings_file.write_text(json.dumps(before))
        # Act
        self.swap.install()
        self.swap.install()
        hooks = self.settings()["hooks"]["StopFailure"]
        self.swap.on()
        self.swap.uninstall()
        # Assert
        self.assertEqual([h["command"] for g in hooks for h in g["hooks"]], ["mine", '"/bin/ccswap" hook'])
        self.assertEqual(self.settings(), before)
        self.assertEqual(self.store.read("a"), "")
        self.assertFalse((self.dir / "ccswap").exists())

    @unittest.skipIf(sys.platform == "win32", "symlinks and modes")
    def test_symlinked_settings_stay_symlinked_with_their_mode(self):
        # Arrange
        real = self.dir / "dotfiles.json"
        self.settings_file.rename(real)
        os.chmod(real, 0o644)
        self.settings_file.symlink_to(real)
        # Act
        self.swap.on()
        # Assert
        self.assertTrue(self.settings_file.is_symlink())
        self.assertEqual(stat.S_IMODE(real.stat().st_mode), 0o644)
        self.assertIn("apiKeyHelper", json.loads(real.read_text()))

    def test_manual_switch_without_time_stays_until_off(self):
        # Arrange
        self.swap.on()
        self.time = T0 + 999_999
        # Act
        self.swap.helper("a")
        still_on = self.swap.is_on()
        self.swap.off()
        # Assert
        self.assertTrue(still_on)
        self.assertFalse(self.swap.is_on())

    def test_wrapped_paste_is_joined_tried_and_stored(self):
        # Act
        self.swap.add("a", f" {NEW[:60]}\r\n{NEW[60:]}\r")
        # Assert
        self.assertEqual(self.store.read("a"), NEW)

    def test_rejected_or_malformed_token_leaves_stored_one(self):
        # Arrange
        self.rejected.add(NEW)
        for typed in (NEW, "hello", ""):
            with self.subTest(typed[:5]):
                # Act
                with self.assertRaisesRegex(Problem, "[Nn]othing stored"):
                    self.swap.add("a", typed)
                # Assert
                self.assertEqual(self.store.read("a"), TOKEN)

    @unittest.skipIf(sys.platform == "win32", "modes")
    def test_token_file_is_readable_by_owner_only(self):
        # Act
        self.store.save("a", NEW)
        # Assert
        self.assertEqual(stat.S_IMODE((self.store.folder / "a").stat().st_mode), 0o600)

    def test_status_names_accounts_and_what_is_missing(self):
        # Arrange
        self.signed_in = HOME
        # Act
        text = self.swap.status()
        # Assert
        self.assertIn("Main:      me@work.example (Work, team)", text)
        self.assertIn("signed in to me@home.example (max)", text)
        self.assertIn("Fallbacks: 1. a, ready", text)
        self.assertIn("Automatic: no, run: ccswap setup", text)
        self.assertNotIn(TOKEN, text)

    def test_token_problem_never_repeats_value(self):
        # Act
        problems = [token_problem(t) for t in ("", "sk-ant-api03-abc", TOKEN)]
        # Assert
        self.assertIn("no token", problems[0])
        self.assertNotIn("abc", problems[1])
        self.assertIsNone(problems[2])

    def test_clock_time_already_past_means_tomorrow(self):
        # Arrange
        now = datetime(2026, 12, 23, 15, 0).timestamp()
        # Act
        times = [parse_until(t, now) - now for t in ("15:30", "14:30")]
        # Assert
        self.assertEqual(times, [1800, 84600])
        with self.assertRaises(Problem):
            parse_until("25:00", now)


if __name__ == "__main__":
    unittest.main()
