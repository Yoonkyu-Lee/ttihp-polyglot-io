import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import exam

MARK = "MARKER-7f3a"
LIMITS = {
    "clock_mhz": 50, "inputs": 8, "outputs": 8, "bidirectional": 8, "min_response_ns": 100,
    "max_pin_toggle_mhz": 25, "program_words": 1024, "data_bytes": 1024,
}


def candidate(name, **changes):
    return {
        "name": f"{MARK} {name}", "aliases": [], "role": "both", "speed": "slow",
        "inputs": 1, "outputs": 1, "bidirectional": 0, "fastest_response_ns": 1000,
        "fastest_toggle_mhz": 1, "data_bytes": 16,
        "required_behaviours": ["a", "b", "c"], "pass_conditions": ["a", "b", "c"], "out_of_scope": [],
        "sources": [{"title": "t", "url": "https://example.com/spec", "sections": "1"}], **changes,
    }


def questions(**changes):
    return {group: [candidate(f"{group}{i}", **changes) for i in range(4)] for group in exam.GROUPS}


class Draw(unittest.TestCase):
    def test_one_per_group(self):
        pick, sizes = exam.draw(questions(), LIMITS)
        self.assertEqual(sizes, {"driven": 4, "followed": 4})
        for group in exam.GROUPS:
            self.assertIn(group, pick[group]["name"])

    def test_every_candidate_can_be_drawn(self):
        seen = {exam.draw(questions(), LIMITS)[0]["driven"]["name"] for _ in range(300)}
        self.assertEqual(len(seen), 4)

    def test_excluded_names_and_aliases(self):
        for name in ("UART", "RS-485 link", "SPI", "QSPI", "I2C", "I²C", "SMBus", "USB 1.1", "10BASE-T", "JTAG",
                     "SWD", "PS/2 keyboard", "CAN bus", "CAN 2.0B", "1-Wire", "WS2812B", "NEC infrared"):
            self.assertTrue(exam.is_excluded({"name": name, "aliases": []}), name)
            self.assertTrue(exam.is_excluded({"name": "x", "aliases": [name]}), name)
        for name in ("Scanner link", "Connector X", "Spin protocol"):
            self.assertFalse(exam.is_excluded({"name": name, "aliases": []}), name)

    def test_candidates_over_the_limits(self):
        for change in ({"inputs": 9}, {"outputs": 9}, {"bidirectional": 9}, {"fastest_response_ns": 99},
                       {"fastest_toggle_mhz": 26}, {"data_bytes": 1025}, {"required_behaviours": ["a"]},
                       {"pass_conditions": []}, {"sources": [{"title": "t", "url": "book", "sections": "1"}]}):
            with self.subTest(change), self.assertRaises(exam.ExamError):
                exam.draw(questions(**change), LIMITS)

    def test_too_few_candidates(self):
        few = questions()
        few["followed"] = few["followed"][:2]
        with self.assertRaises(exam.ExamError):
            exam.draw(few, LIMITS)

    def test_same_protocol_is_not_drawn_twice(self):
        same = {group: [candidate(str(i)) for i in range(3)] for group in exam.GROUPS}
        for _ in range(50):
            pick, _ = exam.draw(same, LIMITS)
            self.assertNotEqual(pick["driven"]["name"], pick["followed"]["name"])


class Cipher(unittest.TestCase):
    def setUp(self):
        self.pick, _ = exam.draw(questions(), LIMITS)
        self.key, self.sealed = exam.encrypt(self.pick)

    def test_round_trip(self):
        self.assertEqual(exam.decrypt(self.sealed, self.key + "\n")["questions"], self.pick)

    def test_sealed_file_does_not_show_the_question(self):
        text = json.dumps(self.sealed)
        self.assertNotIn(MARK, text)
        self.assertNotIn(self.key[:40], text)

    def test_length_is_hidden(self):
        _, long = exam.encrypt({"x": "y" * 5000})
        self.assertEqual(len(long["ciphertext"]), len(self.sealed["ciphertext"]))

    def test_same_question_gives_another_hash(self):
        self.assertNotEqual(exam.encrypt(self.pick)[1]["sha256"], self.sealed["sha256"])

    def test_key_fits_a_secret_and_an_environment_variable(self):
        self.assertLess(len(self.key), 32767)

    def test_tampering(self):
        first = "A" if self.sealed["ciphertext"][0] != "A" else "B"
        broken = first + self.sealed["ciphertext"][1:]
        cases = (
            ({**self.sealed, "ciphertext": broken}, self.key),
            ({**self.sealed, "sha256": "0" * 64}, self.key),
            (self.sealed, exam.encrypt(self.pick)[0]),
            (self.sealed, self.key[:-8]),
            (self.sealed, "not base64!"),
        )
        for sealed, key in cases:
            with self.assertRaises(exam.ExamError):
                exam.decrypt(sealed, key)

    def test_too_long(self):
        with self.assertRaises(exam.ExamError):
            exam.encrypt({"x": "y" * exam.SIZE})


class Repository(unittest.TestCase):
    """seal, open and frozen in a throwaway repository."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.exam = self.root / "exam"
        self.exam.mkdir()
        (self.exam / "prompt.md").write_text((exam.HERE / "prompt.md").read_text(encoding="utf-8"), encoding="utf-8")
        self.setup({"limits": LIMITS, "frozen": ["src"]})
        (self.root / "src").mkdir()
        (self.root / "src" / "a.v").write_text("module a; endmodule\n")
        self.git("init", "-q")
        self.commit()
        for name, value in (("HERE", self.exam), ("ROOT", self.root)):
            patch = mock.patch.object(exam, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.target = self.exam / "sealed.json"
        self.keys = []

    def setup(self, content):
        (self.exam / "setup.json").write_text(json.dumps(content))

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                       cwd=self.root, check=True, capture_output=True)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "x")

    def seal(self, **changes):
        options = {"generate": lambda prompt: questions(), "check": lambda repo: None,
                   "send": lambda repo, key: self.keys.append(key), **changes}
        exam.seal("o/r", target=self.target, **options)

    def output(self, call):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                call()
            except exam.ExamError as error:
                print(error)
        return out.getvalue()

    def test_seal_then_open(self):
        out = self.output(self.seal)
        self.assertIn("sealed", out)
        self.assertNotIn(MARK, out)
        self.assertNotIn(MARK, self.target.read_text(encoding="utf-8"))
        self.commit()
        opened = self.exam / "opened.json"
        with mock.patch.dict(os.environ, {exam.SECRET: self.keys[0]}):
            self.output(lambda: exam.open_sealed(self.target, opened))
        self.assertIn(MARK, opened.read_text(encoding="utf-8"))

    def test_nothing_is_written_when_a_step_fails(self):
        def fail(*_):
            raise exam.ExamError("no")
        for step in ("generate", "check", "send"):
            with self.subTest(step), self.assertRaises(exam.ExamError):
                self.seal(**{step: fail})
            self.assertFalse(self.target.exists())

    def test_environment_is_checked_before_the_question_exists(self):
        order = []
        self.output(lambda: self.seal(
            check=lambda repo: order.append("check"),
            generate=lambda prompt: order.append("generate") or questions(),
            send=lambda repo, key: order.append("send")))
        self.assertEqual(order, ["check", "generate", "send"])

    def test_refuses_to_seal_twice_or_from_a_dirty_tree(self):
        (self.exam / "prompt.md").write_text("changed")
        with self.assertRaises(exam.ExamError):
            self.seal()
        self.commit()
        self.output(self.seal)
        with self.assertRaises(exam.ExamError):
            self.seal()

    def test_refuses_to_seal_before_limits_are_set(self):
        self.setup({"limits": {**LIMITS, "clock_mhz": None}, "frozen": ["src"]})
        self.commit()
        with self.assertRaisesRegex(exam.ExamError, "clock_mhz"):
            self.seal()

    def test_open_refuses_a_replaced_seal(self):
        self.output(self.seal)
        self.commit()
        self.target.unlink()
        self.commit()
        self.output(self.seal)
        self.commit()
        with mock.patch.dict(os.environ, {exam.SECRET: self.keys[1]}), self.assertRaises(exam.ExamError):
            exam.open_sealed(self.target, self.exam / "opened.json")

    def test_open_needs_a_key(self):
        with mock.patch.dict(os.environ, {exam.SECRET: ""}), self.assertRaises(exam.ExamError):
            exam.open_sealed(self.target, self.exam / "opened.json")

    def test_frozen(self):
        self.git("tag", "freeze")
        self.output(lambda: exam.frozen("freeze"))
        with self.assertRaises(exam.ExamError):
            exam.frozen("freeze", ["src", "missing"])
        (self.root / "src" / "a.v").write_text("module b; endmodule\n")
        with self.assertRaises(exam.ExamError):
            exam.frozen("freeze")
        self.commit()
        with self.assertRaisesRegex(exam.ExamError, "src/a.v"):
            exam.frozen("freeze")


class Environment(unittest.TestCase):
    GOOD = {"protection_rules": [{"type": "required_reviewers", "reviewers": [{"type": "User"}]}],
            "can_admins_bypass": False}
    TAG = {"branch_policies": [{"type": "tag", "name": "freeze"}]}

    def check(self, env, policies):
        replies = iter([json.dumps(env), json.dumps(policies)])
        with mock.patch.object(exam, "run", lambda *command, **_: next(replies)):
            exam.check_environment("o/r")

    def test_protected(self):
        self.check(self.GOOD, self.TAG)

    def test_unprotected(self):
        for env, policies in (
            ({"protection_rules": []}, self.TAG),
            ({**self.GOOD, "can_admins_bypass": True}, self.TAG),
            ({"protection_rules": self.GOOD["protection_rules"]}, self.TAG),
            (self.GOOD, {"branch_policies": []}),
            (self.GOOD, {"branch_policies": [{"type": "branch", "name": "freeze"}]}),
            (self.GOOD, {"branch_policies": [*self.TAG["branch_policies"], {"type": "branch", "name": "main"}]}),
        ):
            with self.subTest((env, policies)), self.assertRaises(exam.ExamError):
                self.check(env, policies)

    def test_the_key_never_appears_on_a_command_line(self):
        calls = []
        def run(*command, stdin=None):
            calls.append((command, stdin))
            return exam.SECRET
        with mock.patch.object(exam, "run", run):
            exam.send_key("o/r", "the-key")
        self.assertEqual([stdin for _, stdin in calls], ["the-key", None])
        self.assertFalse(any("the-key" in part for command, _ in calls for part in command))


class Leaks(unittest.TestCase):
    def test_unexpected_errors_do_not_print_the_question(self):
        def fail():
            raise ValueError(MARK)
        out = io.StringIO()
        with mock.patch.object(exam, "rehearse", fail), contextlib.redirect_stderr(out):
            self.assertEqual(exam.main(["rehearse"]), 1)
        self.assertIn("ValueError", out.getvalue())
        self.assertNotIn(MARK, out.getvalue())

    def test_failed_claude_does_not_print_its_output(self):
        done = subprocess.CompletedProcess([], 1, stdout=MARK.encode(), stderr=MARK.encode())
        with mock.patch.object(exam.shutil, "which", lambda _: "claude"), \
                mock.patch.object(exam.subprocess, "run", lambda *a, **k: done), \
                self.assertRaises(exam.ExamError) as caught:
            exam.ask_claude("x")
        self.assertNotIn(MARK, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
