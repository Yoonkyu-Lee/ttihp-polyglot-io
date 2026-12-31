import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import exam

MARK = "MARKER-7f3a"
SETUP = {**exam.REHEARSAL, "repository_id": 1, "owner_id": 2, "frozen": ["src"]}


def candidate(name, **changes):
    return {
        "name": f"{MARK} {name}", "aliases": [], "role": "both", "speed": "slow",
        "inputs": 1, "outputs": 1, "bidirectional": 0, "fastest_response_ns": 1000,
        "fastest_toggle_mhz": 1, "data_bytes": 16,
        "required_behaviours": ["a", "b", "c"], "pass_conditions": ["a", "b", "c"], "out_of_scope": [],
        "sources": [{"title": "t", "url": "https://example.com/spec", "sections": "1"}], **changes,
    }


def questions(**changes):
    return {group: [candidate(f"{group}{i}", **changes) for i in range(exam.COUNT)] for group in exam.GROUPS}


class Draw(unittest.TestCase):
    def test_one_per_group(self):
        pick, sizes = exam.draw(questions(), SETUP)
        self.assertEqual(sizes, {"driven": 6, "followed": 6})
        for group in exam.GROUPS:
            self.assertIn(group, pick[group]["name"])

    def test_every_candidate_can_be_drawn(self):
        picks = [exam.draw(questions(), SETUP)[0] for _ in range(300)]
        for group in exam.GROUPS:
            self.assertEqual(len({pick[group]["name"] for pick in picks}), 6)

    def test_excluded_names_and_aliases(self):
        for name in ("UART", "RS-485 link", "SPI", "QSPI", "I2C", "I²C", "SMBus", "USB 1.1", "10BASE-T", "JTAG",
                     "SWD", "PS/2 keyboard", "CAN bus", "CAN 2.0B", "1-Wire", "WS2812B", "NEC infrared"):
            self.assertTrue(exam.is_excluded({"name": name, "aliases": []}), name)
            self.assertTrue(exam.is_excluded({"name": "x", "aliases": [name]}), name)
        for name in ("Scanner link", "Connector X", "Spin protocol"):
            self.assertFalse(exam.is_excluded({"name": name, "aliases": []}), name)

    def test_candidates_outside_the_limits_or_too_easy(self):
        for change in ({"inputs": 9}, {"outputs": 9}, {"bidirectional": 9}, {"fastest_response_ns": 99},
                       {"fastest_toggle_mhz": 26}, {"data_bytes": 1025}, {"required_behaviours": ["a"]},
                       {"pass_conditions": []}, {"sources": [{"title": "t", "url": "book", "sections": "1"}]},
                       {"fastest_toggle_mhz": 0.0001}, {"fastest_response_ns": 2000000}):
            with self.subTest(change), self.assertRaisesRegex(exam.ExamError, "too few"):
                exam.draw(questions(**change), SETUP)

    def test_each_group_has_its_own_floor(self):
        slow = questions()
        slow["driven"] = [candidate(f"d{i}", fastest_response_ns=2000000) for i in range(6)]
        slow["followed"] = [candidate(f"f{i}", fastest_toggle_mhz=0.0001) for i in range(6)]
        self.assertEqual(exam.draw(slow, SETUP)[1], {"driven": 6, "followed": 6})

    def test_wrong_number_of_candidates(self):
        for count in (5, 7):
            wrong = questions()
            wrong["followed"] = [candidate(str(i)) for i in range(count)]
            with self.subTest(count), self.assertRaisesRegex(exam.ExamError, "6 candidates"):
                exam.draw(wrong, SETUP)

    def test_repeated_candidates_count_once(self):
        repeated = questions()
        repeated["driven"] = [candidate("a"), candidate("A."), candidate("x", aliases=[f"{MARK} a"]),
                              candidate("b"), candidate("c"), candidate("c")]
        self.assertEqual(exam.draw(repeated, SETUP)[1]["driven"], 3)
        repeated["driven"][4] = candidate("b")
        repeated["driven"][5] = candidate("b")
        with self.assertRaisesRegex(exam.ExamError, "too few"):
            exam.draw(repeated, SETUP)

    def test_same_protocol_is_not_drawn_twice(self):
        both = {"driven": [candidate(str(i)) for i in range(6)],
                "followed": [candidate(f"other {i}", aliases=[f"{MARK}-{i}"]) for i in range(6)]}
        for _ in range(100):
            pick, _ = exam.draw(both, SETUP)
            self.assertFalse(exam.same(pick["driven"], pick["followed"]))


class Setup(unittest.TestCase):
    def load(self, **changes):
        setup = json.loads(json.dumps(SETUP))
        for name, value in changes.items():
            for part in ("limits", "floors"):
                if name in setup[part]:
                    setup[part][name] = value
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(exam, "HERE", Path(folder)):
            (Path(folder) / "setup.json").write_text(json.dumps(setup))
            return exam.load_setup()

    def test_accepted(self):
        self.assertEqual(self.load(), SETUP)

    def test_refused(self):
        for change in ({"clock_mhz": None}, {"clock_mhz": "50"}, {"data_bytes": True}, {"program_words": 0},
                       {"inputs": 9}, {"min_response_ns": 5}, {"max_pin_toggle_mhz": 26},
                       {"driven_min_toggle_mhz": 25.5}, {"followed_max_response_ns": 99}):
            with self.subTest(change), self.assertRaises(exam.ExamError):
                self.load(**change)

    def test_missing_or_unknown_entries(self):
        for part, name in (("limits", "clock_mhz"), ("floors", "driven_min_toggle_mhz")):
            for changed in ({k: v for k, v in SETUP[part].items() if k != name}, {**SETUP[part], "extra": 1}):
                with self.subTest(part), mock.patch.dict(SETUP, {part: changed}), self.assertRaises(exam.ExamError):
                    self.load()

    def test_the_committed_file_waits_for_g1_or_is_valid(self):
        try:
            exam.load_setup()
        except exam.ExamError as error:
            self.assertIn("G1", str(error))

    def test_prompt_has_no_open_placeholder(self):
        for rehearsal in (False, True):
            text = exam.build_prompt(SETUP, rehearsal)
            self.assertNotRegex(text, r"\{\w+\}")
            self.assertIn("0.001 MHz", text)


class Cipher(unittest.TestCase):
    def setUp(self):
        self.pick, _ = exam.draw(questions(), SETUP)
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
    """seal, check, open and frozen in a throwaway repository with its own origin."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "work"
        self.exam = self.root / "exam"
        self.log = self.root / exam.LOG
        for path in ("exam", "src", ".github/workflows"):
            (self.root / path).mkdir(parents=True)
        for path in exam.TOOLS:
            (self.root / path).write_bytes((exam.ROOT / path).read_bytes())
        self.setup(SETUP)
        (self.root / "src" / "a.v").write_text("module a; endmodule\n")
        subprocess.run(["git", "init", "-q", "--bare", str(Path(folder.name) / "origin")], check=True)
        self.git("init", "-q", "-b", "main")
        for name, value in (("user.name", "t"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
            self.git("config", name, value)
        self.git("remote", "add", "origin", str(Path(folder.name) / "origin"))
        self.push()
        for name, value in (("HERE", self.exam), ("ROOT", self.root)):
            patch = mock.patch.object(exam, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.opened = self.exam / "opened.json"
        self.keys = []

    def setup(self, content):
        (self.exam / "setup.json").write_text(json.dumps(content))

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "x")

    def push(self):
        self.commit()
        self.git("push", "-q", "origin", "HEAD:main")

    def seal(self, **changes):
        options = {"generate": lambda prompt: questions(), "trace": lambda found, since: None,
                   "check": lambda repo: None, "send": lambda repo, key: self.keys.append(key), **changes}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            exam.seal("o/r", **options)
        return out.getvalue()

    def events(self):
        return [json.loads(line)["event"] for line in self.log.read_text(encoding="utf-8").splitlines()]

    def open(self, key=None):
        with mock.patch.dict(os.environ, {exam.SECRET: key or self.keys[-1]}), \
                contextlib.redirect_stdout(io.StringIO()):
            exam.open_sealed(self.opened)
        return json.loads(self.opened.read_text(encoding="utf-8"))

    def frozen(self, before_opening=False):
        with contextlib.redirect_stdout(io.StringIO()):
            exam.frozen("freeze", before_opening)

    def write_log(self, *events):
        numbered, number = [], 0
        for event in events:
            number += event == "attempt"
            numbered.append(json.dumps({"event": event, "number": number}) + "\n")
        self.log.write_text("".join(numbered), encoding="utf-8", newline="\n")
        self.commit()

    def test_seal_then_open(self):
        out = self.seal()
        self.assertEqual(self.events(), ["attempt", "sealed", "stored"])
        self.assertNotIn(MARK, out + self.log.read_text(encoding="utf-8"))
        self.assertNotIn(self.keys[0][:40], out + self.log.read_text(encoding="utf-8"))
        self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "origin/main"))
        opened = self.open()
        self.assertIn(MARK, json.dumps(opened))
        self.assertEqual((opened["attempts"], opened["failures"]), (1, []))

    def test_the_attempt_is_public_before_the_question_exists(self):
        seen = []
        def generate(prompt):
            seen.append(self.git("ls-remote", "origin", "refs/heads/main").split()[0])
            seen.extend(self.events())
            return questions()
        self.seal(generate=generate)
        self.assertEqual(seen[1:], ["attempt"])
        self.assertIn("attempt", self.git("show", f"{seen[0]}:{exam.LOG}"))

    def test_the_seal_is_public_before_the_key_leaves(self):
        seen = []
        self.seal(send=lambda repo, key: seen.append(self.git("show", f"origin/main:{exam.LOG}")))
        self.assertIn("ciphertext", seen[0])

    def test_failed_attempts_stay_on_record(self):
        def fail(*_):
            raise exam.ExamError("no")
        def crash(*_):
            raise ValueError(MARK)
        for step, call, reason in (("generate", crash, "ValueError"), ("trace", fail, "no"), ("send", fail, "no")):
            with self.subTest(step), self.assertRaises((exam.ExamError, ValueError)):
                self.seal(**{step: call})
            last = json.loads(self.log.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual((last["event"], last["reason"]), ("failed", reason))
            with self.assertRaisesRegex(exam.ExamError, "nothing is sealed"):
                exam.check_seal()
        self.seal()
        self.assertNotIn(MARK, self.log.read_text(encoding="utf-8"))
        opened = self.open()
        self.assertEqual((opened["attempts"], opened["failures"]), (4, ["ValueError", "no", "no"]))

    def test_a_rejected_draw_is_still_searched_for_on_disk(self):
        seen = []
        with self.assertRaisesRegex(exam.ExamError, "6 candidates"):
            self.seal(generate=lambda prompt: {group: [candidate("a")] for group in exam.GROUPS},
                      trace=lambda found, since: seen.append(found))
        self.assertEqual(len(seen), 1)

    def test_order_of_events(self):
        for number, events in enumerate((
            ["sealed"], ["stored"], ["failed"], ["attempt", "stored"], ["attempt", "attempt"],
            ["attempt", "sealed", "attempt"], ["attempt", "sealed", "stored", "attempt"],
            ["attempt", "sealed", "stored", "attempt", "sealed", "stored"],
            ["attempt", "failed", "sealed", "stored"], ["attempt", "sealed", "stored", "failed"],
        )):
            with self.subTest(events):
                self.git("checkout", "-q", "-b", f"case{number}", "origin/main")
                self.write_log(*events)
                with self.assertRaisesRegex(exam.ExamError, "out of order"):
                    exam.read_log()
        self.git("checkout", "-q", "-b", "number", "origin/main")
        self.log.write_text('{"event": "attempt", "number": 2}\n', encoding="utf-8", newline="\n")
        self.commit()
        with self.assertRaisesRegex(exam.ExamError, "out of order"):
            exam.read_log()
        self.git("checkout", "-q", "-b", "good", "origin/main")
        self.write_log("attempt", "failed", "attempt", "sealed", "failed", "attempt", "sealed", "stored")
        self.assertEqual(len(exam.read_log()), 8)

    def test_an_interrupted_attempt_is_not_redrawn_silently(self):
        real = exam.record
        def broken(event, **details):
            if event == "stored":
                raise exam.ExamError("disk full")
            real(event, **details)
        with mock.patch.object(exam, "record", broken), self.assertRaises(exam.ExamError):
            self.seal()
        self.assertEqual((self.events(), len(self.keys)), (["attempt", "sealed"], 1))
        with self.assertRaisesRegex(exam.ExamError, "interrupted"):
            self.seal()
        exam.abandon("disk full")
        with self.assertRaisesRegex(exam.ExamError, "no attempt"):
            exam.abandon("again")
        self.seal()
        self.assertEqual(self.open()["failures"], ["abandoned: disk full"])
        with self.assertRaisesRegex(exam.ExamError, "no attempt"):
            exam.abandon("after the seal")

    def test_an_unprotected_environment_stops_before_any_attempt(self):
        def fail(_):
            raise exam.ExamError("no")
        with self.assertRaises(exam.ExamError):
            self.seal(check=fail)
        self.assertFalse(self.log.exists())

    def test_refuses_to_seal_twice_dirty_unpushed_or_before_g1(self):
        (self.exam / "prompt.md").write_text("changed")
        with self.assertRaisesRegex(exam.ExamError, "uncommitted"):
            self.seal()
        self.commit()
        with self.assertRaisesRegex(exam.ExamError, "pushed"):
            self.seal()
        self.setup({**SETUP, "limits": {**SETUP["limits"], "clock_mhz": None}})
        self.push()
        with self.assertRaisesRegex(exam.ExamError, "clock_mhz"):
            self.seal()
        self.setup(SETUP)
        self.push()
        self.seal()
        with self.assertRaisesRegex(exam.ExamError, "already sealed"):
            self.seal()

    def test_a_rewritten_log_is_refused(self):
        with self.assertRaises(exam.ExamError):
            self.seal(send=lambda repo, key: exam.run("git", "no-such-command"))
        self.seal()
        lines = self.log.read_text(encoding="utf-8").splitlines(keepends=True)
        self.log.write_text("".join(lines[3:]), encoding="utf-8", newline="\n")
        self.commit()
        with self.assertRaisesRegex(exam.ExamError, "changed or removed"):
            self.open()
        self.log.write_text("".join(lines), encoding="utf-8", newline="\n")
        self.commit()
        with self.assertRaisesRegex(exam.ExamError, "changed or removed"):
            self.open()

    def test_changed_exam_files_are_refused(self):
        self.seal()
        for path in exam.TOOLS:
            before = (self.root / path).read_bytes()
            (self.root / path).write_bytes(before + b"\n")
            self.commit()
            with self.subTest(path), self.assertRaisesRegex(exam.ExamError, path):
                self.open()
            (self.root / path).write_bytes(before)
            self.commit()
        self.open()

    def test_open_needs_the_right_key(self):
        self.seal()
        with mock.patch.dict(os.environ, {exam.SECRET: ""}), self.assertRaisesRegex(exam.ExamError, "empty"):
            exam.open_sealed(self.opened)
        with self.assertRaisesRegex(exam.ExamError, "hash"):
            self.open(exam.encrypt({})[0])
        self.assertFalse(self.opened.exists())

    def test_check(self):
        with mock.patch.object(exam, "check_repository", lambda repo: None), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaisesRegex(exam.ExamError, "nothing is sealed"):
                exam.check("o/r")
            self.seal()
            exam.check("o/r")
            self.assertIn("attempt 1", out.getvalue())
            self.git("rm", "-rq", "src")
            self.commit()
            with self.assertRaises(exam.ExamError):
                exam.check("o/r")

    def test_the_sealing_code_can_judge_another_commit(self):
        self.seal()
        trusted = json.loads(self.log.read_text(encoding="utf-8").splitlines()[0])["commit"]
        self.git("tag", "good")
        with (self.exam / "exam.py").open("a") as tool:
            tool.write("\n")
        self.commit()
        self.git("tag", "bad")
        self.git("checkout", "-q", trusted)
        with mock.patch.object(exam, "check_repository", lambda repo: None), \
                contextlib.redirect_stdout(io.StringIO()):
            exam.check("o/r", "good")
            with self.assertRaisesRegex(exam.ExamError, "exam/exam.py"):
                exam.check("o/r", "bad")

    def test_frozen(self):
        self.seal()
        self.git("tag", "freeze")
        self.frozen(before_opening=True)
        with self.assertRaisesRegex(exam.ExamError, "missing"):
            self.frozen()
        opened = self.open()
        self.commit()
        self.frozen()
        opened["questions"]["driven"]["speed"] = "slower"
        self.opened.write_text(json.dumps(opened), encoding="utf-8")
        with self.assertRaisesRegex(exam.ExamError, "not the question"):
            self.frozen()
        (self.root / "src" / "a.v").write_text("module b; endmodule\n")
        with self.assertRaisesRegex(exam.ExamError, "uncommitted"):
            self.frozen()
        self.commit()
        with self.assertRaisesRegex(exam.ExamError, "src/a.v"):
            self.frozen()

    def test_the_frozen_list_cannot_shrink(self):
        self.seal()
        self.git("tag", "freeze")
        self.setup({**SETUP, "frozen": ["info.yaml"]})
        (self.root / "src" / "a.v").write_text("module b; endmodule\n")
        self.commit()
        with self.assertRaisesRegex(exam.ExamError, "src/a.v"):
            self.frozen(before_opening=True)

    def test_a_moved_freeze_tag_is_refused(self):
        self.seal()
        self.git("tag", "freeze")
        self.open()
        self.commit()
        self.git("tag", "-f", "freeze")
        with self.assertRaisesRegex(exam.ExamError, "opened"):
            self.frozen()

    def test_frozen_paths_must_exist(self):
        self.setup({**SETUP, "frozen": ["src", "missing"]})
        self.push()
        self.seal()
        self.git("tag", "freeze")
        with self.assertRaisesRegex(exam.ExamError, "cat-file"):
            self.frozen(before_opening=True)


class Protection(unittest.TestCase):
    OWNER = {"type": "User", "reviewer": {"id": 2}}
    GOOD = {
        "repos/o/r": {"id": 1, "owner": {"id": 2}, "private": False},
        "repos/o/r/environments/exam": {
            "protection_rules": [{"type": "required_reviewers", "prevent_self_review": False, "reviewers": [OWNER]},
                                 {"type": "branch_policy"}],
            "can_admins_bypass": False},
        "repos/o/r/environments/exam/deployment-branch-policies": {
            "branch_policies": [{"type": "tag", "name": "freeze"}]},
        "repos/o/r/rules/branches/main": [{"type": "deletion"}, {"type": "non_fast_forward"}],
    }

    def check(self, origin="https://github.com/o/r.git", **changes):
        replies = {**self.GOOD, **changes}
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(exam, "HERE", Path(folder)), \
                mock.patch.object(exam, "run", lambda *command: origin), \
                mock.patch.object(exam, "github", lambda path: replies[path]):
            (Path(folder) / "setup.json").write_text(json.dumps(SETUP))
            exam.check_repository("o/r")

    def test_protected(self):
        for origin in ("https://github.com/o/r.git", "https://github.com/O/r", "git@github.com:o/r.git"):
            self.check(origin)

    def test_origin_is_another_repository(self):
        for origin in ("https://github.com/o/other", "https://github.com.example.com/o/r", "https://example.com/o/r"):
            with self.subTest(origin), self.assertRaisesRegex(exam.ExamError, "origin"):
                self.check(origin)

    def test_unprotected(self):
        repo, env, tags, rules = self.GOOD
        def reviewers(*found, **more):
            return {env: {**self.GOOD[env], "protection_rules": [
                {"type": "required_reviewers", "prevent_self_review": False, "reviewers": list(found), **more}]}}
        for change in (
            {repo: {**self.GOOD[repo], "id": 9}},
            {repo: {**self.GOOD[repo], "owner": {"id": 9}}},
            {repo: {**self.GOOD[repo], "private": True}},
            {env: {**self.GOOD[env], "protection_rules": []}},
            {env: {**self.GOOD[env], "can_admins_bypass": True}},
            {env: {"protection_rules": self.GOOD[env]["protection_rules"]}},
            reviewers(),
            reviewers({"type": "User", "reviewer": {"id": 9}}),
            reviewers({"type": "Team", "reviewer": {"id": 2}}),
            reviewers(self.OWNER, {"type": "User", "reviewer": {"id": 9}}),
            reviewers(self.OWNER, prevent_self_review=True),
            {tags: {"branch_policies": []}},
            {tags: {"branch_policies": [{"type": "branch", "name": "freeze"}]}},
            {tags: {"branch_policies": [{"type": "tag", "name": "freeze"}, {"type": "branch", "name": "main"}]}},
            {rules: []},
            {rules: [{"type": "deletion"}]},
        ):
            with self.subTest(change), self.assertRaises(exam.ExamError):
                self.check(**change)

    def test_the_key_never_appears_on_a_command_line(self):
        calls = []
        def run(*command, stdin=None):
            calls.append((command, stdin))
            return exam.SECRET
        with mock.patch.object(exam, "run", run):
            exam.send_key("o/r", "the-key")
        self.assertEqual([stdin for _, stdin in calls], ["the-key", None])
        self.assertFalse(any("the-key" in part for command, _ in calls for part in command))


class Claude(unittest.TestCase):
    def ask(self, models=(exam.MODEL,), code=0, **reply):
        body = {"modelUsage": dict.fromkeys(models, {}), "structured_output": {"text": MARK}, **reply}
        self.calls = []
        def run(command, **options):
            self.calls.append(options)
            return subprocess.CompletedProcess(command, code, stdout=json.dumps(body).encode(), stderr=MARK.encode())
        with mock.patch.object(exam.shutil, "which", lambda _: "claude"), mock.patch.object(exam.subprocess, "run", run):
            return exam.ask_claude("x")

    def test_answer(self):
        self.assertEqual(self.ask(), {"text": MARK})
        self.assertEqual(self.ask(models=[exam.MODEL + "-20260101"]), {"text": MARK})

    def test_refusals_do_not_show_the_answer(self):
        for change in ({"code": 1}, {"is_error": True}, {"models": ["other"]}, {"models": []},
                       {"models": [exam.MODEL, "other"]}):
            with self.subTest(change), self.assertRaises(exam.ExamError) as caught:
                self.ask(**change)
            self.assertNotIn(MARK, str(caught.exception))

    def test_only_listed_variables_are_passed_on(self):
        with mock.patch.dict(os.environ, {"CLAUDE_X": "1", "PASEO_X": "1", "GH_TOKEN": "1", "UNKNOWN": "1"}):
            self.ask()
        self.assertLessEqual(set(self.calls[0]["env"]), set(exam.KEEP_ENV))


class Traces(unittest.TestCase):
    TEXT = "the output shall settle within 40 ns of the edge"

    def check(self, content, since=0):
        folder = tempfile.mkdtemp()
        base = ("\\\\?\\" if os.name == "nt" else "") + str(Path(folder).resolve())
        self.addCleanup(shutil.rmtree, base)
        deep = Path(base, ".claude", *["d" * 90] * 4)  # longer than the Windows path limit
        deep.mkdir(parents=True)
        (deep / "x.jsonl").write_text(content, encoding="utf-8")
        with mock.patch.object(exam.Path, "home", lambda: Path(folder)), \
                mock.patch.object(exam.tempfile, "gettempdir", lambda: folder + "/none"), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            exam.check_traces(questions(required_behaviours=['"µ" ' + self.TEXT] * 3), since)
        return out.getvalue()

    def test_clean(self):
        self.assertNotIn(MARK, self.check("nothing here"))

    def test_question_text_in_a_file(self):
        with self.assertRaisesRegex(exam.ExamError, "in 1 files"):
            self.check(json.dumps({"text": '"µ" ' + self.TEXT}))

    def test_an_unreadable_file_is_not_a_pass(self):
        with mock.patch.object(exam.time, "sleep", lambda _: None), \
                mock.patch.object(exam.Path, "read_bytes", side_effect=PermissionError), \
                self.assertRaisesRegex(exam.ExamError, "1 changed files unreadable"):
            self.check("nothing here")

    def test_older_files_are_not_the_cli(self):
        self.check(self.TEXT, since=time.time() + 60)

    def test_nothing_to_search_for(self):
        with self.assertRaisesRegex(exam.ExamError, "no phrase"):
            exam.check_traces(questions(), 0)


class Leaks(unittest.TestCase):
    def test_rehearsal_does_not_print_the_question(self):
        rehearsal = {group: [candidate(f"{group} {i}", aliases=["UART " + group + str(i)]) for i in range(6)]
                     for group in exam.GROUPS}
        with contextlib.redirect_stdout(io.StringIO()) as out:
            exam.rehearse(generate=lambda prompt: rehearsal, trace=lambda found, since: None)
        self.assertIn("rehearsed", out.getvalue())
        self.assertNotIn(MARK, out.getvalue())

    def test_unexpected_errors_do_not_print_the_question(self):
        def fail():
            raise ValueError(MARK)
        out = io.StringIO()
        with mock.patch.object(exam, "rehearse", fail), contextlib.redirect_stderr(out):
            self.assertEqual(exam.main(["rehearse"]), 1)
        self.assertIn("ValueError", out.getvalue())
        self.assertNotIn(MARK, out.getvalue())


if __name__ == "__main__":
    unittest.main()
