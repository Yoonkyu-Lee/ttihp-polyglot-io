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
SETUP = {**exam.REHEARSAL, "repository_id": 1, "owner_id": 2,
         "changeable": ["fw/", "README.md", "exam/opened.json"], "frozen": ["fw/asm.py"]}


def candidate(name, **changes):
    return {
        "name": f"{MARK} {name}", "aliases": [], "role": "both", "speed": "slow",
        "inputs": 1, "outputs": 1, "bidirectional": 0, "fastest_response_ns": 1000,
        "fastest_response_between": "a to b", "fastest_toggle_mhz": 1, "shortest_pulse_ns": 100, "data_bytes": 16,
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

    def test_only_a_rehearsal_draws_excluded_protocols(self):
        mixed = questions()
        for group in exam.GROUPS:
            mixed[group][:3] = [candidate(f"{group} {i}", aliases=[f"UART {group} {i}"]) for i in range(3)]
        for rehearsal in (False, True):
            for _ in range(20):
                pick, sizes = exam.draw(mixed, SETUP, rehearsal)
                self.assertEqual(sizes, {"driven": 3, "followed": 3})
                self.assertEqual([exam.is_excluded(pick[group]) for group in exam.GROUPS], [rehearsal] * 2)

    def test_candidates_outside_the_limits_or_too_easy(self):
        for change in ({"inputs": 9}, {"outputs": 9}, {"bidirectional": 9}, {"fastest_response_ns": 99},
                       {"fastest_toggle_mhz": 26}, {"data_bytes": 1025}, {"required_behaviours": ["a"]},
                       {"pass_conditions": []}, {"sources": [{"title": "t", "url": "book", "sections": "1"}]},
                       {"fastest_toggle_mhz": 0.0001}, {"fastest_response_ns": 2000000},
                       {"fastest_response_ns": None}, {"shortest_pulse_ns": 19}, {"shortest_pulse_ns": 501},
                       {"out_of_scope": ["x" * exam.CANDIDATE_SIZE]}, {"inputs": 0}, {"outputs": 0},
                       {"fastest_response_between": "None "}, {"fastest_response_between": " "}):
            with self.subTest(change), self.assertRaisesRegex(exam.ExamError, "too few"):
                exam.draw(questions(**change), SETUP)

    def test_the_toggle_limit_counts_by_itself(self):
        setup = {**SETUP, "limits": {**SETUP["limits"], "min_pulse_ns": 10}}
        with self.assertRaisesRegex(exam.ExamError, "too few"):
            exam.draw(questions(fastest_toggle_mhz=26, shortest_pulse_ns=15), setup)

    def test_each_group_has_its_own_floor(self):
        slow = questions()
        slow["followed"] = [candidate(f"f{i}", fastest_toggle_mhz=0.0001) for i in range(6)]
        for response in (2000000, None):
            slow["driven"] = [candidate(f"d{i}", fastest_response_ns=response) for i in range(6)]
            self.assertEqual(exam.draw(slow, SETUP)[1], {"driven": 6, "followed": 6})

    def test_the_longest_pair_can_be_sealed(self):
        spare = exam.CANDIDATE_SIZE - len(json.dumps(candidate("driven0", out_of_scope=[""])).encode())
        pick, _ = exam.draw(questions(out_of_scope=["x" * (spare - 2)]), SETUP)
        exam.encrypt(pick)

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

    def test_a_protocol_in_both_groups_never_narrows_the_second_pick(self):
        both = {"driven": [candidate(str(i)) for i in range(6)],
                "followed": [candidate(f"other {i}", aliases=[f"{MARK}-{i + 3}"]) for i in range(6)]}
        picks = [exam.draw(both, SETUP) for _ in range(200)]
        self.assertEqual(picks[0][1], {"driven": 6, "followed": 3})
        self.assertEqual(len({pick["followed"]["name"] for pick, _ in picks}), 3)
        self.assertFalse(any(exam.same(pick["driven"], pick["followed"]) for pick, _ in picks))
        both["followed"][3] = candidate("other", aliases=[f"{MARK}-0"])
        with self.assertRaisesRegex(exam.ExamError, "too few"):
            exam.draw(both, SETUP)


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
                       {"driven_min_toggle_mhz": 25.5}, {"followed_max_response_ns": 99},
                       {"min_pulse_ns": 19}, {"min_pulse_ns": 21}):
            with self.subTest(change), self.assertRaises(exam.ExamError):
                self.load(**change)

    def test_missing_or_unknown_entries(self):
        for part, name in (("limits", "clock_mhz"), ("floors", "driven_min_toggle_mhz")):
            for changed in ({k: v for k, v in SETUP[part].items() if k != name}, {**SETUP[part], "extra": 1}):
                with self.subTest(part), mock.patch.dict(SETUP, {part: changed}), self.assertRaises(exam.ExamError):
                    self.load()
        with mock.patch.dict(SETUP, {"extra": 1}), self.assertRaises(exam.ExamError):
            self.load()

    def test_the_committed_file_is_valid(self):
        exam.load_setup()

    def test_prompt_has_no_open_placeholder(self):
        for rehearsal in (False, True):
            text = exam.build_prompt(SETUP, (exam.HERE / "prompt.md").read_text(encoding="utf-8"), rehearsal)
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
        for path in ("exam", "src", "fw", ".github/workflows"):
            (self.root / path).mkdir(parents=True)
        for path in (exam.WORKFLOW, "exam/exam.py", "exam/prompt.md"):
            (self.root / path).write_bytes((exam.ROOT / path).read_bytes())
        self.setup(SETUP)
        for path in ("src/a.v", "fw/asm.py", "fw/a.s", "README.md", "plugin.py", ".github/workflows/test.yaml"):
            (self.root / path).write_text("one\n")
        subprocess.run(["git", "init", "-q", "--bare", str(Path(folder.name) / "origin")], check=True)
        self.git("init", "-q", "-b", "main")
        for name, value in (("user.name", "t"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
            self.git("config", name, value)
        self.git("remote", "add", "origin", str(Path(folder.name) / "origin"))
        self.push()
        for name, value in (("HERE", self.exam), ("ROOT", self.root), ("RETRY", (0, 0))):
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
                   "check": lambda repo, tag: None, "deliverable": lambda repo: None,
                   "send": lambda repo, key: self.keys.append(key), **changes}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            exam.seal("o/r", **options)
        return out.getvalue()

    def events(self):
        return [json.loads(line)["event"] for line in self.log.read_text(encoding="utf-8").splitlines()]

    def void(self, reason="r"):
        exam.void("o/r", reason, check=lambda repo, tag: None, agree=lambda number: None)

    def confirm(self, *names):
        exam.confirm("o/r", check=lambda repo, tag: None, secrets_in=lambda repo: names)

    def tag(self, name="freeze"):
        self.git("tag", "-f", name)
        self.git("push", "-qf", "origin", name)

    def lose_connection(self, after):
        """Let the push of one kind of event fail for good."""
        real = exam.run
        def run(*command, **options):
            if command[:2] == ("git", "push") and self.events()[-1] == after:
                raise exam.ExamError("no connection")
            return real(*command, **options)
        return mock.patch.object(exam, "run", run)

    def open(self, key=None, tag="freeze", move=True):
        if move:
            self.tag(tag)
        with mock.patch.dict(os.environ, {exam.SECRET: key or self.keys[-1], "GITHUB_REF_NAME": tag}), \
                contextlib.redirect_stdout(io.StringIO()):
            exam.open_sealed()
        return json.loads(self.opened.read_text(encoding="utf-8"))

    def frozen(self, before_opening=False, opened_at=None, conclusion="success", tag="freeze"):
        shas = opened_at or [self.git("rev-parse", tag + "^{commit}")]
        runs = [{"head_branch": tag, "head_sha": sha, "conclusion": conclusion} for sha in shas]
        runs.append({"head_branch": "freeze-9", "head_sha": "0" * 40, "conclusion": "success"})
        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(exam, "github", lambda path, key: runs):
            exam.frozen("o/r", tag, before_opening)

    def add_entry(self, event, number, **changes):
        head = self.git("rev-parse", "HEAD")
        start = {"commit": head, "files": exam.exam_files(head)} if event == "attempt" else {}
        with self.log.open("a", encoding="utf-8", newline="\n") as log:
            log.write(json.dumps({"event": event, "number": number, **start, **changes}) + "\n")

    def write_rest(self):
        for event in ("sealed", "stored"):
            self.add_entry(event, 1)
            self.commit()

    def write_log(self, *events):
        number = 0
        for event in events:
            number += event == "attempt"
            self.add_entry(event, number)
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
        for step, call, reason in (("generate", crash, "ValueError"), ("trace", fail, "no"),
                                   ("trace", crash, "ValueError")):
            with self.subTest(step), self.assertRaises((exam.ExamError, ValueError)):
                self.seal(**{step: call})
            last = json.loads(self.log.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual((last["event"], last["reason"]), ("failed", reason))
            with self.assertRaisesRegex(exam.ExamError, "nothing is sealed"):
                exam.check_seal()
        self.seal()
        self.assertNotIn(MARK, self.log.read_text(encoding="utf-8"))
        opened = self.open()
        self.assertEqual((opened["attempts"], opened["failures"]), (4, ["ValueError", "no", "ValueError"]))

    def test_a_rejected_draw_is_still_searched_for_on_disk(self):
        seen = []
        with self.assertRaisesRegex(exam.ExamError, "6 candidates"):
            self.seal(generate=lambda prompt: {group: [candidate("a")] for group in exam.GROUPS},
                      trace=lambda found, since: seen.append(found))
        self.assertEqual(len(seen), 1)

    def test_order_of_events(self):
        for number, events in enumerate((
            ["sealed"], ["stored"], ["failed"], ["void"], ["attempt", "stored"], ["attempt", "attempt"],
            ["attempt", "sealed", "attempt"], ["attempt", "sealed", "failed"], ["attempt", "sealed", "sealed"],
            ["attempt", "sealed", "stored", "attempt"], ["attempt", "void", "void"],
            ["attempt", "failed", "sealed", "stored"], ["attempt", "sealed", "stored", "failed"],
        )):
            with self.subTest(events):
                self.git("checkout", "-q", "-b", f"case{number}", "origin/main")
                self.write_log(*events)
                with self.assertRaisesRegex(exam.ExamError, "out of order"):
                    exam.read_log()
        self.git("checkout", "-q", "-b", "number", "origin/main")
        self.add_entry("attempt", 2)
        self.commit()
        with self.assertRaisesRegex(exam.ExamError, "out of order"):
            exam.read_log()
        self.git("checkout", "-q", "-b", "good", "origin/main")
        self.write_log("attempt", "failed", "attempt", "sealed", "void", "attempt", "void", "attempt", "failed",
                       "void", "attempt", "sealed", "stored", "void", "attempt")
        self.assertEqual(len(exam.read_log()), 15)

    def test_each_entry_needs_its_own_commit(self):
        self.add_entry("attempt", 1)
        self.add_entry("failed", 1)
        self.commit()
        with self.assertRaisesRegex(exam.ExamError, "one commit"):
            exam.read_log()

    def test_an_attempt_has_to_describe_its_start(self):
        wrong = self.git("rev-parse", "HEAD")
        (self.root / "README.md").write_text("two\n")
        self.commit()
        for number, change in enumerate(({"commit": wrong}, {"files": {}}, {"files": {"exam/exam.py": "0" * 40}})):
            with self.subTest(change):
                self.git("checkout", "-q", "-B", f"case{number}", "main")
                self.add_entry("attempt", 1, **change)
                self.commit()
                with self.assertRaisesRegex(exam.ExamError, "does not match"):
                    exam.read_log()

    def test_a_sealed_question_is_never_redrawn_by_itself(self):
        def fail(*_):
            raise exam.ExamError("no")
        with self.assertRaisesRegex(exam.ExamError, "no"):
            self.seal(send=fail)
        self.assertEqual(self.events(), ["attempt", "sealed"])
        with self.assertRaisesRegex(exam.ExamError, "still open"):
            self.seal()
        with self.assertRaisesRegex(exam.ExamError, "never arrived"):
            self.confirm("OTHER")
        self.void("environment lost")  # a word that no other workflow may contain
        with self.assertRaisesRegex(exam.ExamError, "nothing to give up"):
            self.void("again")
        self.seal()
        self.assertEqual(self.open()["failures"], ["environment lost"])

    def test_a_stored_key_survives_a_lost_record(self):
        with self.lose_connection(after="stored"), self.assertRaisesRegex(exam.ExamError, "connection"):
            self.seal()
        self.assertEqual((self.events(), len(self.keys)), (["attempt", "sealed", "stored"], 1))
        self.git("reset", "-q", "--hard", "HEAD^")  # the entry was not even written
        with self.assertRaisesRegex(exam.ExamError, "still open"):
            self.seal()
        self.confirm(exam.SECRET)
        self.assertEqual(self.events(), ["attempt", "sealed", "stored"])
        self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "origin/main"))
        with self.assertRaisesRegex(exam.ExamError, "no seal"):
            self.confirm(exam.SECRET)
        self.open()

    def test_the_key_does_not_leave_before_the_seal_is_public(self):
        with self.lose_connection(after="sealed"), self.assertRaisesRegex(exam.ExamError, "connection"):
            self.seal()
        self.assertEqual((self.events(), self.keys), (["attempt", "sealed"], []))
        self.void("connection lost")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "origin/main"))
        with self.lose_connection(after="attempt"), self.assertRaisesRegex(exam.ExamError, "connection"):
            self.seal(generate=lambda prompt: self.fail("drawn before the attempt was public"))

    def test_the_exam_files_stay_the_same_until_the_owner_gives_up(self):
        with self.assertRaises(exam.ExamError):
            self.seal(trace=lambda found, since: exam.run("git", "no-such-command"))
        self.setup({**SETUP, "floors": {**SETUP["floors"], "followed_max_response_ns": 999999}})
        self.push()
        with self.assertRaisesRegex(exam.ExamError, "only the owner"):
            self.seal()
        self.git("checkout", "-q", "-b", "forged")
        self.add_entry("attempt", 2)
        self.commit()
        with self.assertRaisesRegex(exam.ExamError, "without the owner's void"):
            exam.read_log()
        self.git("checkout", "-q", "main")
        self.void("limits changed")
        self.seal()
        self.open()

    def test_a_commit_during_the_draw_is_not_published(self):
        def generate(prompt):
            (self.root / "README.md").write_text("private\n")
            self.commit()
            return questions()
        with self.assertRaisesRegex(exam.ExamError, "no longer the public main"):
            self.seal(generate=generate)
        self.assertEqual((self.events(), self.keys), (["attempt"], []))
        self.assertEqual(self.git("show", "origin/main:README.md"), "one")

    def test_a_commit_while_waiting_for_the_connection_is_not_published(self):
        real, refused = exam.run, []
        def run(*command, **options):
            if command[:2] == ("git", "push") and not refused:
                refused.append(command)
                (self.root / "README.md").write_text("private\n")
                self.commit()
                raise exam.ExamError("no connection")
            return real(*command, **options)
        with mock.patch.object(exam, "run", run), self.assertRaisesRegex(exam.ExamError, "no longer the public main"):
            self.seal()
        self.assertEqual(self.git("show", "origin/main:README.md"), "one")
        self.assertIn("attempt", self.git("show", f"origin/main:{exam.LOG}"))

    def test_an_entry_is_committed_alone(self):
        real = exam.run
        def run(*command, **options):
            if command[:2] == ("git", "commit"):
                (self.root / "README.md").write_text("private\n")
                self.git("commit", "-qm", "x", "README.md")
            return real(*command, **options)
        with mock.patch.object(exam, "run", run), self.assertRaisesRegex(exam.ExamError, "in between"):
            self.seal(generate=lambda prompt: self.fail("drawn after a foreign commit"))
        self.assertEqual(self.git("show", "origin/main:README.md"), "one")

    def test_the_question_comes_from_the_committed_prompt_and_model(self):
        prompts = []
        def generate(prompt):
            prompts.append(prompt)
            return questions()
        def edit(repo):  # after the check for uncommitted changes
            (self.exam / "prompt.md").write_text("Write something easy.")
            self.setup({**SETUP, "limits": {**SETUP["limits"], "data_bytes": 777}})
        self.seal(generate=generate, deliverable=edit)
        self.assertIn("sealed exam", prompts[0])
        self.assertNotIn("777", prompts[0])
        self.git("checkout", "-q", "exam")
        self.check()
        for change in ({"model": "other"}, {"prompt_sha256": exam.digest("Write something easy.")}):
            self.git("checkout", "-q", "-B", "forged", self.git("rev-parse", "main~3"))
            self.add_entry("attempt", 1, **{"model": exam.MODEL, "prompt_sha256": exam.digest(prompts[0]), **change})
            self.commit()
            self.write_rest()
            with self.subTest(change), self.assertRaisesRegex(exam.ExamError, "another model or prompt"):
                exam.check_seal()

    def test_a_given_up_question_cannot_be_opened(self):
        self.seal()
        self.tag()
        self.check("freeze")
        self.void("changed our minds")
        with self.assertRaisesRegex(exam.ExamError, "log on main"):
            self.check("freeze")
        self.git("checkout", "-q", "freeze")
        with self.assertRaisesRegex(exam.ExamError, "log on main"):
            self.open(move=False)
        self.assertFalse(self.opened.exists())

    def test_a_given_up_exam_is_no_longer_a_result(self):
        self.seal()
        self.open()
        self.push()
        self.frozen()
        opened_at = self.git("rev-parse", "HEAD")
        self.void("hardware changed")
        self.git("checkout", "-q", opened_at)
        with self.assertRaisesRegex(exam.ExamError, "log on main"):
            self.frozen()

    def test_only_the_owner_gives_up(self):
        for tty, typed, message in ((False, "3", "terminal"), (True, "yes", "not confirmed"), (True, "3", None)):
            stdin = mock.Mock(isatty=lambda: tty)
            with self.subTest(tty=tty, typed=typed), mock.patch.object(exam.sys, "stdin", stdin), \
                    mock.patch("builtins.input", lambda text: typed), contextlib.redirect_stdout(io.StringIO()):
                if message:
                    with self.assertRaisesRegex(exam.ExamError, message):
                        exam.ask_owner(3)
                else:
                    exam.ask_owner(3)
        with self.assertRaises(exam.ExamError):
            self.seal(send=lambda repo, key: exam.run("git", "no-such-command"))
        def refuse(number):
            raise exam.ExamError("not confirmed")
        with self.assertRaisesRegex(exam.ExamError, "not confirmed"):
            exam.void("o/r", "r", check=lambda repo, tag: None, agree=refuse)
        self.assertEqual(self.events(), ["attempt", "sealed"])

    def test_short_outages_do_not_cost_the_seal(self):
        tries = []
        def send(repo, key):
            tries.append(key)
            if len(tries) < 3:
                raise exam.ExamError("no")
        real, refused = exam.run, []
        def run(*command, **options):
            if command[:2] == ("git", "push") and len(refused) < 2:
                refused.append(command)
                raise exam.ExamError("no")
            return real(*command, **options)
        with mock.patch.object(exam, "run", run):
            self.seal(send=send)
        self.assertEqual((self.events(), len(set(tries))), (["attempt", "sealed", "stored"], 1))
        self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "origin/main"))

    def test_only_log_entries_are_published_on_the_way(self):
        with self.lose_connection(after="failed"), self.assertRaises(exam.ExamError):
            self.seal(trace=lambda found, since: exam.run("git", "no-such-command"))
        (self.root / "README.md").write_text("private\n")
        self.commit()
        with self.assertRaisesRegex(exam.ExamError, "pushed"):
            self.seal()
        self.git("reset", "-q", "--hard", "HEAD^")
        self.seal()

    def test_a_second_exam_gets_another_tag(self):
        asked = []
        self.seal(check=lambda repo, tag: asked.append(tag))
        self.open()
        self.opened.unlink()
        exam.void("o/r", "hardware changed", check=lambda repo, tag: asked.append(tag), agree=lambda number: None)
        self.seal(check=lambda repo, tag: asked.append(tag))
        self.assertEqual(asked, ["freeze", "freeze", "freeze-2"])
        with self.assertRaisesRegex(exam.ExamError, "'freeze-2'"):
            self.open()
        self.assertEqual(self.open(tag="freeze-2")["failures"], ["hardware changed"])

    def test_the_question_opens_only_at_the_public_tag(self):
        self.seal()
        self.tag()
        (self.root / "README.md").write_text("two\n")
        self.commit()
        with self.assertRaisesRegex(exam.ExamError, "only at the tag"):
            self.open(move=False)
        self.git("tag", "-f", "freeze")
        with self.assertRaisesRegex(exam.ExamError, "not the one on GitHub"):
            self.open(move=False)
        self.assertFalse(self.opened.exists())
        self.git("tag", "-fam", "annotated", "freeze")
        self.git("push", "-qf", "origin", "freeze")
        self.open(move=False)

    def test_an_unprotected_environment_stops_before_any_attempt(self):
        def fail(*_):
            raise exam.ExamError("no")
        for step in ("check", "deliverable"):
            with self.subTest(step), self.assertRaises(exam.ExamError):
                self.seal(**{step: fail})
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
            self.seal(trace=lambda found, since: exam.run("git", "no-such-command"))
        self.seal()
        lines = self.log.read_text(encoding="utf-8").splitlines(keepends=True)
        self.log.write_text("".join(lines[2:]), encoding="utf-8", newline="\n")
        self.commit()
        with self.assertRaisesRegex(exam.ExamError, "changed or removed"):
            self.open()
        self.log.write_text("".join(lines), encoding="utf-8", newline="\n")
        self.commit()
        with self.assertRaisesRegex(exam.ExamError, "changed or removed"):
            self.open()

    def test_changed_exam_files_are_refused(self):
        self.seal()
        for path in exam.exam_files("HEAD"):
            before = (self.root / path).read_bytes()
            (self.root / path).write_bytes(before + b"\n")
            self.commit()
            with self.subTest(path), self.assertRaisesRegex(exam.ExamError, path):
                self.open()
            (self.root / path).write_bytes(before)
            self.commit()
        for name in ("json.py", "새 파일.py"):
            (self.exam / name).write_text("")
            self.commit()
            with self.assertRaisesRegex(exam.ExamError, f"exam/{name}"):
                self.open()
            (self.exam / name).unlink()
            self.commit()
        self.git("update-index", "--chmod=+x", "exam/exam.py")
        self.git("commit", "-qm", "x")
        with self.assertRaisesRegex(exam.ExamError, "exam/exam.py"):
            self.open()
        self.git("update-index", "--chmod=-x", "exam/exam.py")
        self.git("commit", "-qm", "x")
        self.open()

    def test_no_other_workflow_may_reach_the_key(self):
        for text in ("environment: exam\n", "x: ${{ toJSON(Secrets) }}\n"):
            (self.root / ".github/workflows/test.yaml").write_text(text)
            self.push()
            with self.subTest(text), self.assertRaisesRegex(exam.ExamError, "test.yaml could reach the key"):
                self.seal()
        self.assertFalse(self.log.exists())

    def test_open_needs_the_right_key(self):
        self.seal()
        with mock.patch.dict(os.environ, {exam.SECRET: ""}), self.assertRaisesRegex(exam.ExamError, "empty"):
            exam.open_sealed()
        with self.assertRaisesRegex(exam.ExamError, "hash"):
            self.open(exam.encrypt({})[0])
        self.assertFalse(self.opened.exists())

    def history(self, times=None, **changes):
        """What GitHub would list for the pushes made so far."""
        commits = self.git("log", "--format=%H", "origin/main").split()
        items = [{"after": sha, "timestamp": f"2027-01-01T00:{59 - i:02}:00Z", "activity_type": "push"}
                 for i, sha in enumerate(commits)]
        items[-1]["activity_type"] = "branch_creation"
        return items

    def check(self, tag=None, history=None, module=exam):
        out = io.StringIO()
        with mock.patch.object(module, "check_repository", lambda repo, tag: None), \
                mock.patch.object(module, "github", lambda path: history or self.history()), \
                contextlib.redirect_stdout(out):
            module.check("o/r", tag)
        return out.getvalue()

    def test_check(self):
        with self.assertRaisesRegex(exam.ExamError, "nothing is sealed"):
            self.check()
        with self.assertRaises(exam.ExamError):
            self.seal(trace=lambda found, since: exam.run("git", "no-such-command"))
        self.seal()
        out = self.check()
        self.assertIn("attempt 1 failed: git no-such-command", out)
        self.assertIn("attempt 2 started 2027", out)
        self.assertIn("not a freeze tag", out)
        self.tag()
        self.assertNotIn("not a freeze tag", self.check("freeze"))
        self.tag("freeze-2")
        with self.assertRaisesRegex(exam.ExamError, "only with the tag 'freeze'"):
            self.check("freeze-2")
        (self.root / "README.md").write_text("two\n")
        self.commit()
        self.git("tag", "-f", "freeze")
        with self.assertRaisesRegex(exam.ExamError, "not the one on GitHub"):
            self.check("freeze")

    def test_each_step_was_public_in_time(self):
        with self.assertRaises(exam.ExamError):
            self.seal(trace=lambda found, since: exam.run("git", "no-such-command"))
        self.seal()
        for position, step in enumerate(reversed(self.events())):
            history = self.history()
            del history[position]
            with self.subTest(step, missing=position), self.assertRaisesRegex(exam.ExamError, "no separate push"):
                self.check(history=history)
        history = self.history()
        history[0]["timestamp"], history[1]["timestamp"] = history[1]["timestamp"], history[0]["timestamp"]
        with self.assertRaisesRegex(exam.ExamError, "in this order"):
            self.check(history=history)
        for kind in ("force_push", "branch_deletion", "branch_creation"):
            history = self.history()
            history.insert(0, {"after": "0" * 40, "timestamp": "2027-01-02T00:00:00Z", "activity_type": kind})
            with self.subTest(kind), self.assertRaisesRegex(exam.ExamError, "rewritten"):
                self.check(history=history)
            history[0]["timestamp"] = "2026-12-01T00:00:00Z"
            self.check(history=history)

    def test_the_sealing_code_can_judge_another_commit(self):
        self.seal()
        trusted = json.loads(self.log.read_text(encoding="utf-8").splitlines()[0])["commit"]
        self.tag()
        self.git("checkout", "-q", trusted)
        self.check("freeze")
        self.git("checkout", "-q", "main")
        with (self.exam / "exam.py").open("a") as tool:
            tool.write("\n")
        self.commit()
        self.tag()
        self.git("checkout", "-q", trusted)
        with self.assertRaisesRegex(exam.ExamError, "exam/exam.py"):
            self.check("freeze")

    def test_frozen(self):
        self.seal()
        self.git("tag", "freeze")
        self.frozen(before_opening=True)
        with self.assertRaisesRegex(exam.ExamError, "not the one on GitHub"):
            self.frozen()
        self.tag()
        with self.assertRaisesRegex(exam.ExamError, "missing"):
            self.frozen()
        opened = self.open()
        self.commit()
        self.frozen()
        exam.check_seal()  # the opened question is no change of the exam files
        self.git("tag", "freeze-2", "freeze")
        self.git("push", "-q", "origin", "freeze-2")
        with self.assertRaisesRegex(exam.ExamError, "only commit"):
            self.frozen(tag="freeze-2")
        changed = json.loads(json.dumps(opened["questions"]))
        changed["driven"]["speed"] = "slower"
        for change in ({"questions": changed}, {"attempts": 2}, {"failures": ["x"]}, {"sha256": "0" * 64},
                       {"note": "x"}):
            self.opened.write_text(json.dumps({**opened, **change}), encoding="utf-8")
            with self.subTest(change), self.assertRaisesRegex(exam.ExamError, "not the question"):
                self.frozen()

    def test_only_listed_paths_may_change_after_the_freeze(self):
        self.seal()
        self.git("tag", "freeze")
        for path in ("README.md", "fw/a.s", "fw/new.s", "exam/opened.json"):
            (self.root / path).write_text("two\n")
        self.frozen(before_opening=True)
        self.commit()
        self.frozen(before_opening=True)
        base = self.git("rev-parse", "HEAD")
        def refused():
            with self.assertRaisesRegex(exam.ExamError, path):
                self.frozen(before_opening=True)
        for path in ("src/a.v", "src/new.v", "plugin.py", "README.md.v", "fw/asm.py", "exam/setup.json",
                     "exam/new.py", exam.LOG, exam.WORKFLOW, ".github/workflows/new.yaml"):
            with self.subTest(path):
                file = self.root / path
                before = file.read_bytes() if file.exists() else None
                def restore():
                    file.unlink() if before is None else file.write_bytes(before)
                file.write_text("two\n")
                refused()
                self.git("add", "-A")
                restore()
                refused()  # staged only
                file.write_text("two\n")
                self.commit()
                restore()
                refused()  # committed, put back in the working tree only
                self.commit()
                refused()  # committed and put back by another commit
                self.git("reset", "-q", "--hard", base)
        self.git("mv", "src/a.v", "fw/a.v")
        with self.assertRaisesRegex(exam.ExamError, "src/a.v"):
            self.frozen(before_opening=True)
        self.git("reset", "-q", "--hard", "freeze~1")
        with self.assertRaisesRegex(exam.ExamError, "merge-base"):
            self.frozen(before_opening=True)

    def test_a_merge_cannot_carry_a_change(self):
        self.seal()
        self.git("tag", "freeze")
        for text in ("two\n", "one\n"):  # changed in one merge, put back in the next
            self.git("checkout", "-q", "-B", "side")
            (self.root / "README.md").write_text(text + "x")
            self.commit()
            self.git("checkout", "-q", "main")
            self.git("merge", "-q", "--no-ff", "--no-commit", "side")
            (self.root / "src" / "a.v").write_text(text)
            self.commit()
        with self.assertRaisesRegex(exam.ExamError, "src/a.v"):
            self.frozen(before_opening=True)

    def test_the_frozen_list_cannot_shrink(self):
        self.seal()
        self.git("tag", "freeze")
        self.setup({**SETUP, "changeable": ["src/", "exam/"]})
        (self.root / "src" / "a.v").write_text("module b; endmodule\n")
        self.commit()
        with self.assertRaisesRegex(exam.ExamError, "src/a.v"):
            self.frozen(before_opening=True)

    def test_a_moved_freeze_is_refused_even_with_a_matching_record(self):
        self.seal()
        opened = self.open()
        first = opened["frozen_at"]
        (self.root / "src" / "a.v").write_text("module b; endmodule\n")
        self.git("add", "src")
        self.git("commit", "-qm", "another chip")
        self.tag()
        with self.assertRaisesRegex(exam.ExamError, "only commit"):
            self.frozen()
        second = self.git("rev-parse", "HEAD")
        self.opened.write_text(json.dumps({**opened, "frozen_at": second}), encoding="utf-8")
        for shas in ([first], [first, second], []):
            with self.subTest(shas), self.assertRaisesRegex(exam.ExamError, "only commit"):
                self.frozen(opened_at=shas or ["0" * 40])
        with self.assertRaisesRegex(exam.ExamError, "only commit"):
            self.frozen(conclusion="failure")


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
        "repos/o/r/rulesets?targets=tag": [{"id": 7}],
        "repos/o/r/rulesets/7": {
            "target": "tag", "enforcement": "active", "rules": [{"type": "update"}, {"type": "deletion"}],
            "conditions": {"ref_name": {"include": ["refs/tags/freeze*"], "exclude": []}}},
    }

    def check(self, origin="https://github.com/o/r.git", push=None, tag="freeze", **changes):
        replies = {**self.GOOD, **changes}
        def remote(*command):  # git shows only the first URL unless it is asked for all
            urls = push if push and "--push" in command else origin
            return urls if "--all" in command else urls.splitlines()[0]
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(exam, "HERE", Path(folder)), \
                mock.patch.object(exam, "run", remote), \
                mock.patch.object(exam, "github", lambda path: replies[path]):
            (Path(folder) / "setup.json").write_text(json.dumps(SETUP))
            exam.check_repository("o/r", tag)

    def test_protected(self):
        for origin in ("https://github.com/o/r.git", "https://github.com/O/r", "git@github.com:o/r.git"):
            self.check(origin)

    def test_origin_is_another_repository(self):
        for origin in ("https://github.com/o/other", "https://github.com.example.com/o/r", "https://example.com/o/r",
                       "https://github.com/o/r\nhttps://example.com/o/r"):
            with self.subTest(origin), self.assertRaisesRegex(exam.ExamError, "origin"):
                self.check(origin)
            with self.subTest(push=origin), self.assertRaisesRegex(exam.ExamError, "origin"):
                self.check(push=origin)

    def test_unprotected(self):
        repo, env, tags, rules, rulesets, ruleset = self.GOOD
        good = self.GOOD[ruleset]
        def refs(include, exclude=()):
            return {ruleset: {**good, "conditions": {"ref_name": {"include": include, "exclude": list(exclude)}}}}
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
            {rulesets: []},
            {ruleset: {**good, "target": "branch"}},
            {ruleset: {**good, "enforcement": "evaluate"}},
            {ruleset: {**good, "rules": [{"type": "deletion"}, {"type": "non_fast_forward"}]}},
            {ruleset: {**good, "rules": [{"type": "update"}]}},
            refs(["refs/tags/v*"]),
            refs(["refs/tags/freeze*"], ["refs/tags/freeze"]),
        ):
            with self.subTest(change), self.assertRaises(exam.ExamError):
                self.check(**change)

    def test_a_second_exam_needs_its_own_tag_in_the_environment(self):
        with self.assertRaisesRegex(exam.ExamError, "only the tag 'freeze-2'"):
            self.check(tag="freeze-2")

    def test_all_pages_are_read(self):
        class Reply(io.BytesIO):
            headers = {}
        pages = {"https://api.github.com/x": ([1], '<https://api.github.com/x?after=1>; rel="next"'),
                 "https://api.github.com/x?after=1": ([2], '<https://api.github.com/x>; rel="prev"'),
                 "https://api.github.com/one": ({"id": 3}, ""),
                 "https://api.github.com/y": ({"runs": [4]}, '<https://api.github.com/y?page=2>; rel="next"'),
                 "https://api.github.com/y?page=2": ({"runs": [5]}, "")}
        def urlopen(request, timeout):
            body, link = pages[request.full_url]
            reply = Reply(json.dumps(body).encode())
            reply.headers = {"Link": link}
            return reply
        with mock.patch.object(exam.urllib.request, "urlopen", urlopen):
            self.assertEqual((exam.github("x"), exam.github("one"), exam.github("y", "runs")),
                             ([1, 2], {"id": 3}, [4, 5]))


class Delivery(unittest.TestCase):
    """send_key and check_delivery against a stand-in for gh."""

    def setUp(self):
        self.secrets, self.calls, self.writable = {}, [], True
        for name, value in (("run", self.gh), ("shutil", mock.Mock(which=lambda name: name))):
            patch = mock.patch.object(exam, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def gh(self, *command, stdin=None):
        self.calls.append(command)
        self.assertEqual(command[command.index("--env") + 1], "exam")
        self.assertEqual(command[command.index("--repo") + 1], "o/r")
        action, name = command[2:4]
        if action == "set" and self.writable:
            self.secrets[name] = stdin
        elif action == "delete":
            del self.secrets[name]
        return json.dumps([{"name": name} for name in self.secrets])

    def test_the_key_never_appears_on_a_command_line(self):
        exam.send_key("o/r", "the-key")
        self.assertEqual(self.secrets, {exam.SECRET: "the-key"})
        self.assertFalse(any("the-key" in part for command in self.calls for part in command))

    def test_a_key_that_did_not_arrive_is_noticed(self):
        self.writable = False
        with self.assertRaisesRegex(exam.ExamError, "missing"):
            exam.send_key("o/r", "the-key")

    def test_delivery_is_proven_before_a_question_exists(self):
        exam.check_delivery("o/r")
        self.assertIn("set", [command[2] for command in self.calls])
        self.assertEqual(self.secrets, {})
        self.writable = False
        with self.assertRaisesRegex(exam.ExamError, "missing"):
            exam.check_delivery("o/r")

    def test_an_older_key_or_a_missing_tool_stops_the_seal(self):
        for name in (exam.SECRET, exam.PROBE):
            self.secrets = {name: "old"}
            with self.subTest(name), self.assertRaisesRegex(exam.ExamError, "older key"):
                exam.check_delivery("o/r")
            self.assertEqual(self.secrets, {name: "old"})
        self.secrets = {}
        with mock.patch.object(exam.shutil, "which", lambda name: None), \
                self.assertRaisesRegex(exam.ExamError, "PATH"):
            exam.check_delivery("o/r")


class Claude(unittest.TestCase):
    def ask(self, models=(exam.MODEL,), code=0, **reply):
        body = {"modelUsage": dict.fromkeys(models, {}), "structured_output": {"text": MARK}, **reply}
        self.calls = []
        def run(command, **options):
            self.calls.append(options)
            return subprocess.CompletedProcess(command, code, stdout=json.dumps(body).encode(), stderr=MARK.encode())
        with mock.patch.object(exam.shutil, "which", lambda _: "claude"), \
                mock.patch.object(exam.subprocess, "run", run):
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

    def test_no_claude(self):
        with mock.patch.object(exam.shutil, "which", lambda _: None), \
                self.assertRaisesRegex(exam.ExamError, "not found"):
            exam.ask_claude("x")

    def test_only_listed_variables_are_passed_on(self):
        with mock.patch.dict(os.environ, {"CLAUDE_X": "1", "PASEO_X": "1", "GH_TOKEN": "1", "UNKNOWN": "1"}):
            self.ask()
        self.assertLessEqual(set(self.calls[0]["env"]), set(exam.KEEP_ENV))


class Traces(unittest.TestCase):
    TEXT = "the output shall settle within 40 ns of the edge"

    def check(self, content, since=0, **options):
        folder = tempfile.mkdtemp()
        base = ("\\\\?\\" if os.name == "nt" else "") + str(Path(folder).resolve())
        self.addCleanup(shutil.rmtree, base)
        deep = Path(base, ".claude", *["d" * 90] * 4)  # longer than the Windows path limit
        deep.mkdir(parents=True)
        (deep / "x.jsonl").write_text(content, encoding="utf-8")
        Path(folder, "temporary").mkdir()
        with mock.patch.object(exam.Path, "home", lambda: Path(folder)), \
                mock.patch.object(exam.tempfile, "gettempdir", lambda: str(Path(folder, "temporary"))), \
                contextlib.redirect_stderr(io.StringIO()) as self.shown, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            exam.check_traces(questions(required_behaviours=['"µ" ' + self.TEXT] * 3), since, **options)
        return out.getvalue()

    def test_clean(self):
        self.assertNotIn(MARK, self.check("nothing here"))

    def test_question_text_in_a_file(self):
        with self.assertRaisesRegex(exam.ExamError, "in 1 files"):
            self.check(json.dumps({"text": '"µ" ' + self.TEXT}))

    def test_the_name_or_the_source_alone_is_a_trace(self):
        for text in (f"{MARK} driven3", "see https://example.com/spec for it"):
            with self.subTest(text), self.assertRaisesRegex(exam.ExamError, "in 1 files"):
                self.check(text)
            self.assertEqual(self.shown.getvalue(), "")  # nobody is led to the text
            self.check(text, names=False)

    def test_an_unreadable_folder_is_not_a_pass(self):
        real, later = os.walk, time.time() + 60
        for folder, since, passes in ((".claude", 0, False), (".claude", later, False),
                                      ("temporary", 0, False), ("temporary", later, True)):
            def walk(top, onerror):
                if Path(top).name == folder:
                    onerror(PermissionError(13, "closed", str(top)))
                return real(top)
            with self.subTest(folder, since=since), mock.patch.object(exam.os, "walk", walk):
                if passes:  # left there earlier by another program
                    self.check("nothing here", since)
                else:
                    with self.assertRaisesRegex(exam.ExamError, "1 changed files unreadable"):
                        self.check("nothing here", since)

    def test_an_unreadable_file_is_not_a_pass(self):
        with mock.patch.object(exam.time, "sleep", lambda _: None), \
                mock.patch.object(exam, "read_shared", side_effect=PermissionError), \
                self.assertRaisesRegex(exam.ExamError, "1 changed files unreadable"):
            self.check("nothing here")

    def test_a_file_held_for_a_moment_is_read_later(self):
        real, refused = exam.read_shared, []
        def read(path):
            if not refused:
                refused.append(path)
                raise PermissionError
            return real(path)
        with mock.patch.object(exam.time, "sleep", lambda _: None), mock.patch.object(exam, "read_shared", read), \
                self.assertRaisesRegex(exam.ExamError, "in 1 files"):
            self.check(" " + self.TEXT)

    def test_a_file_that_vanishes_on_closing_is_read(self):
        with tempfile.NamedTemporaryFile() as held:  # on Windows open() cannot read this one
            held.write(self.TEXT.encode())
            held.flush()
            self.assertEqual(exam.read_shared(Path(held.name)), self.TEXT.encode())
        with self.assertRaises(FileNotFoundError):
            exam.read_shared(Path(held.name))

    def test_older_files_are_not_the_cli(self):
        self.check(self.TEXT, since=time.time() + 60)

    def test_nothing_to_search_for(self):
        with mock.patch.object(self, "TEXT", "x"), self.assertRaisesRegex(exam.ExamError, "no phrase"):
            self.check("nothing here")


class Leaks(unittest.TestCase):
    def test_rehearsal_does_not_print_the_question(self):
        rehearsal = {group: [candidate(f"{group} {i}", aliases=["UART " + group + str(i)]) for i in range(6)]
                     for group in exam.GROUPS}
        with contextlib.redirect_stdout(io.StringIO()) as out:
            exam.rehearse(generate=lambda prompt: rehearsal, trace=lambda found, since, names: None)
        self.assertIn("rehearsed", out.getvalue())
        self.assertNotIn(MARK, out.getvalue())
        with mock.patch.object(exam, "decrypt", lambda sealed, key: {"questions": {}}), \
                self.assertRaisesRegex(exam.ExamError, "round trip"):
            exam.rehearse(generate=lambda prompt: rehearsal, trace=lambda found, since, names: None)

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
