"""Sealed exam: draw two unseen protocols, commit only ciphertext and hash, open after the freeze.

rehearse  run the whole path with excluded protocols and a throwaway key
seal      draw the real questions; every attempt is committed and pushed before anything is drawn
abandon   close an attempt that was interrupted, so that another one may start
check     verify the seal, the exam files and the GitHub protection; needs no key. Code cannot vouch
          for itself: before approving, run it from a worktree of the sealing commit with --rev freeze
open      run by .github/workflows/exam.yaml after the user approves
frozen    compare the frozen paths of a tag with HEAD and verify the opened question
"""
import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
MODEL = "claude-opus-5-6"
GROUPS = ("driven", "followed")
COUNT = 6
MIN_ELIGIBLE = 3
ENVIRONMENT = "exam"
SECRET = "EXAM_KEY"
# Append-only. One line per event: attempt, then failed, or sealed and stored.
LOG = "exam/seal.jsonl"
# What handles the key and the question. It must not change between the seal and the opening.
TOOLS = (".github/workflows/exam.yaml", "exam/exam.py", "exam/prompt.md", "exam/setup.json")
# One-time pad. The fixed size hides the length. In base64 it fits a GitHub secret (48 KB) and a
# Windows environment variable (32767 characters).
SIZE = 20 * 1024
NONCE = 32

# program_words is told to the author but not checked: nobody knows it before the firmware exists.
LIMITS = ("clock_mhz", "inputs", "outputs", "bidirectional", "min_response_ns", "max_pin_toggle_mhz",
          "program_words", "data_bytes")
# The question must be at least this hard.
FLOORS = ("driven_min_toggle_mhz", "followed_max_response_ns")
REHEARSAL = {
    "limits": {"clock_mhz": 50, "inputs": 8, "outputs": 8, "bidirectional": 8, "min_response_ns": 100,
               "max_pin_toggle_mhz": 25, "program_words": 1024, "data_bytes": 1024},
    "floors": {"driven_min_toggle_mhz": 0.001, "followed_max_response_ns": 1000000},
}
KEEP_ENV = ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "HOME", "USERPROFILE",
            "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "LANG")

EXCLUDED = {
    "UART": r"uart|usart|rs-?(232|422|485)",
    "SPI": r"\bq?spi\b|serial peripheral interface",
    "I2C": r"i2c|i²c|inter-integrated|smbus|pmbus",
    "USB": r"\busb|universal serial bus",
    "Ethernet": r"ethernet|10base|802\.3",
    "JTAG": r"jtag|1149",
    "SWD": r"\bswd\b|serial wire debug",
    "PS/2": r"ps/?2\b",
    "CAN": r"\bcan\b|can[- ]?(bus|fd)|controller area network",
    "1-Wire": r"1-?wire|one-?wire",
    "WS2812": r"ws281|sk6812|neopixel",
    "NEC infrared": r"\bnec\b",
}

TEXT = {"type": "string", "minLength": 1}
TEXTS = {"type": "array", "items": TEXT, "minItems": 3}
NUMBER = {"type": "number", "minimum": 0}
CANDIDATE = {
    "name": TEXT,
    "aliases": {"type": "array", "items": TEXT},
    "role": TEXT,
    "speed": TEXT,
    "inputs": NUMBER,
    "outputs": NUMBER,
    "bidirectional": NUMBER,
    "fastest_response_ns": NUMBER,
    "fastest_toggle_mhz": NUMBER,
    "data_bytes": NUMBER,
    "required_behaviours": TEXTS,
    "pass_conditions": TEXTS,
    "out_of_scope": {"type": "array", "items": TEXT},
    "sources": {
        "type": "array",
        "minItems": 1,
        "items": {
            "type": "object",
            "properties": {"title": TEXT, "url": TEXT, "sections": TEXT},
            "required": ["title", "url", "sections"],
            "additionalProperties": False,
        },
    },
}
SCHEMA = {
    "type": "object",
    "properties": {
        group: {
            "type": "array",
            "items": {
                "type": "object",
                "properties": CANDIDATE,
                "required": list(CANDIDATE),
                "additionalProperties": False,
            },
        }
        for group in GROUPS
    },
    "required": list(GROUPS),
    "additionalProperties": False,
}


class ExamError(Exception):
    """The message is safe to print and to publish: it never contains question text or a local path."""


def load_setup():
    setup = json.loads((HERE / "setup.json").read_text(encoding="utf-8"))
    if set(setup) != {"repository_id", "owner_id", "limits", "floors", "frozen"} \
            or set(setup["limits"]) != set(LIMITS) or set(setup["floors"]) != set(FLOORS) or not setup["frozen"]:
        raise ExamError("setup.json has missing or unknown entries")
    limits, floors = setup["limits"], setup["floors"]
    numbers = {**limits, **floors}
    unset = [name for name, value in numbers.items() if value is None]
    if unset:
        raise ExamError("not set, G1 is not finished: " + ", ".join(unset))
    wrong = [name for name, value in numbers.items() if type(value) not in (int, float) or not value > 0]
    if wrong:
        raise ExamError("not a positive number: " + ", ".join(wrong))
    if (max(limits["inputs"], limits["outputs"], limits["bidirectional"]) > 8
            or limits["min_response_ns"] < 1000 / limits["clock_mhz"]
            or limits["max_pin_toggle_mhz"] > limits["clock_mhz"] / 2
            or floors["driven_min_toggle_mhz"] > limits["max_pin_toggle_mhz"]
            or floors["followed_max_response_ns"] < limits["min_response_ns"]):
        raise ExamError("the limits contradict the chip or each other")
    return setup


def build_prompt(setup, rehearsal=False):
    names = ", ".join(EXCLUDED)
    values = {
        "limits": "\n".join(f"- {name}: {value}" for name, value in setup["limits"].items()),
        "count": COUNT,
        "subject": (f"This is a rehearsal. Use only these protocols: {names}." if rehearsal
                    else f"Excluded, together with their variants: {names}."),
        **setup["floors"],
    }
    text = (HERE / "prompt.md").read_text(encoding="utf-8")
    for name, value in values.items():
        text = text.replace("{" + name + "}", str(value))
    return text


def ask_claude(prompt):
    claude = shutil.which("claude")
    if not claude:
        raise ExamError("claude CLI not found")
    command = [
        claude, "-p", "--model", MODEL, "--effort", "xhigh", "--tools", "",
        "--no-session-persistence", "--safe-mode", "--strict-mcp-config",
        "--system-prompt", "You are an exam author. Answer only with the requested structure.",
        "--output-format", "json", "--json-schema", json.dumps(SCHEMA),
    ]
    env = {name: os.environ[name] for name in KEEP_ENV if name in os.environ}
    # An empty directory keeps this repository's instructions and memory out of the author's context.
    with tempfile.TemporaryDirectory() as empty:
        done = subprocess.run(command, input=prompt.encode(), capture_output=True, cwd=empty, env=env, timeout=3600)
    if done.returncode:
        raise ExamError(f"claude exited with {done.returncode}")
    try:
        reply = json.loads(done.stdout)
        used = list(reply["modelUsage"])
        questions = reply["structured_output"]
    except (ValueError, KeyError, TypeError):
        raise ExamError("claude returned no structured answer") from None
    if reply.get("is_error") or not used or not all(name.startswith(MODEL) for name in used):
        raise ExamError("claude reported an error or used another model")
    return questions


def check_traces(questions, since):
    """Refuse questions whose text the claude CLI left in a file on this machine."""
    texts = [t for group in GROUPS for c in questions[group] for t in c["required_behaviours"] + c["pass_conditions"]]
    # Plain runs only, so that JSON escaping cannot hide a match.
    phrases = [run[:40].encode() for t in texts for run in re.findall(r"[A-Za-z0-9 ,.]{24,}", t)]
    if not phrases:
        raise ExamError("the questions contain no phrase to search for")
    home = Path.home()
    found = unread = 0
    for root in (home / ".claude", home / ".claude.json", home / ".paseo", home / ".cache",
                 home / "AppData/Roaming/Claude", home / "AppData/Local/claude-cli-nodejs",
                 Path(tempfile.gettempdir())):
        if os.name == "nt":
            root = Path("\\\\?\\" + str(root.resolve()))  # otherwise paths over 259 characters look missing
        for path in [root] if root.is_file() else (p for p in root.rglob("*") if p.is_file()):
            try:
                if path.stat().st_mtime >= since:
                    data = read_patiently(path)
                    found += any(phrase in data for phrase in phrases)
            except FileNotFoundError:
                pass
            except OSError:
                unread += 1
    if found or unread:
        raise ExamError(f"question text in {found} files on this machine, {unread} changed files unreadable")
    print("no question text on disk;", len(phrases), "phrases")


def read_patiently(path, tries=5):
    """Another program may hold a file for a moment."""
    for _ in range(tries - 1):
        try:
            return path.read_bytes()
        except PermissionError:
            time.sleep(1)
    return path.read_bytes()


def is_excluded(candidate):
    names = " | ".join([candidate["name"], *candidate["aliases"]]).lower()
    return any(re.search(pattern, names) for pattern in EXCLUDED.values())


def fits(group, candidate, setup):
    limits, floors = setup["limits"], setup["floors"]
    return (
        all(candidate[pins] <= limits[pins] for pins in ("inputs", "outputs", "bidirectional"))
        and candidate["fastest_response_ns"] >= limits["min_response_ns"]
        and candidate["fastest_toggle_mhz"] <= limits["max_pin_toggle_mhz"]
        and candidate["data_bytes"] <= limits["data_bytes"]
        and (group != "driven" or candidate["fastest_toggle_mhz"] >= floors["driven_min_toggle_mhz"])
        and (group != "followed" or candidate["fastest_response_ns"] <= floors["followed_max_response_ns"])
        and all(source["url"].startswith("https://") for source in candidate["sources"])
        and all(len(candidate[key]) >= 3 for key in ("required_behaviours", "pass_conditions"))
    )


def same(one, other):
    """True when two candidates share a name or an alias, ignoring case and punctuation."""
    one, other = ({re.sub(r"[\W_]+", "", name.lower()) for name in (c["name"], *c["aliases"])} - {""}
                  for c in (one, other))
    return not one.isdisjoint(other)


def draw(questions, setup, rehearsal=False):
    """Pick one candidate per group at random. Returns the pick and the pool sizes."""
    pools = {}
    try:
        for group in GROUPS:
            if len(questions[group]) != COUNT:
                raise ExamError(f"a group does not have {COUNT} candidates")
            pools[group] = []
            for c in questions[group]:
                if fits(group, c, setup) and is_excluded(c) == rehearsal and not any(same(c, k) for k in pools[group]):
                    pools[group].append(c)
    except (KeyError, TypeError, AttributeError):
        raise ExamError("a candidate does not match the schema") from None
    sizes = {group: len(pool) for group, pool in pools.items()}
    if min(sizes.values()) < MIN_ELIGIBLE:
        raise ExamError(f"too few usable candidates: {sizes}")
    driven = secrets.choice(pools["driven"])
    others = [c for c in pools["followed"] if not same(c, driven)]
    if not others:
        raise ExamError("both groups contain the same protocols")
    return {"driven": driven, "followed": secrets.choice(others)}, sizes


def pack(nonce, pick):
    text = json.dumps(pick, ensure_ascii=False).encode()
    if NONCE + len(text) > SIZE:
        raise ExamError("questions are too long to seal")
    return nonce + text.ljust(SIZE - NONCE)


def encrypt(pick):
    plain = pack(secrets.token_bytes(NONCE), pick)
    key = secrets.token_bytes(SIZE)
    cipher = bytes(a ^ b for a, b in zip(plain, key))
    return base64.b64encode(key).decode(), {
        "sha256": hashlib.sha256(plain).hexdigest(),
        "ciphertext": base64.b64encode(cipher).decode(),
    }


def decrypt(sealed, key):
    try:
        cipher = base64.b64decode(sealed["ciphertext"], validate=True)
        pad = base64.b64decode(key.strip(), validate=True)
    except ValueError:
        raise ExamError("key or ciphertext is not base64") from None
    if not len(cipher) == len(pad) == SIZE:
        raise ExamError("key or ciphertext has the wrong size")
    plain = bytes(a ^ b for a, b in zip(cipher, pad))
    if hashlib.sha256(plain).hexdigest() != sealed["sha256"]:
        raise ExamError("hash does not match the sealed file")
    return {"nonce": plain[:NONCE].hex(), "questions": json.loads(plain[NONCE:])}


def run(*command, stdin=None):
    done = subprocess.run(command, input=stdin, capture_output=True, cwd=ROOT, encoding="utf-8")
    if done.returncode:
        raise ExamError(f"{' '.join(command[:2])} exited with {done.returncode}")
    return done.stdout.strip()


def github(path):
    """Read the public API. Every setting checked here is readable without signing in."""
    token = os.environ.get("GH_TOKEN")
    headers = {"Accept": "application/vnd.github+json", **({"Authorization": f"Bearer {token}"} if token else {})}
    try:
        with urllib.request.urlopen(urllib.request.Request(f"https://api.github.com/{path}", headers=headers),
                                    timeout=30) as reply:
            return json.load(reply)
    except (OSError, ValueError):
        raise ExamError(f"GitHub gave no answer for {path}") from None


def check_repository(repo):
    """Refuse to go on unless the owner alone has to approve every use of the key."""
    setup = json.loads((HERE / "setup.json").read_text(encoding="utf-8"))
    info = github(f"repos/{repo}")
    if (info["id"], info["owner"]["id"], info["private"]) != (setup["repository_id"], setup["owner_id"], False):
        raise ExamError("this is not the public repository named in setup.json")
    for url in (run("git", "remote", "get-url", "origin"), run("git", "remote", "get-url", "--push", "origin")):
        if not re.fullmatch(rf"(https://github\.com/|git@github\.com:){re.escape(repo)}(\.git)?/?", url, re.I):
            raise ExamError("origin is another repository")
    env = github(f"repos/{repo}/environments/{ENVIRONMENT}")
    rules = [rule for rule in env.get("protection_rules", []) if rule.get("type") == "required_reviewers"]
    reviewers = [(r["type"], r["reviewer"]["id"]) for rule in rules for r in rule["reviewers"]]
    if reviewers != [("User", setup["owner_id"])]:
        raise ExamError(f"environment '{ENVIRONMENT}' must have the owner as its only required reviewer")
    if any(rule.get("prevent_self_review") for rule in rules):
        raise ExamError(f"environment '{ENVIRONMENT}' keeps the owner from approving")
    if env.get("can_admins_bypass") is not False:
        raise ExamError(f"environment '{ENVIRONMENT}' lets administrators skip the approval")
    policies = github(f"repos/{repo}/environments/{ENVIRONMENT}/deployment-branch-policies")
    if [(p.get("type"), p["name"]) for p in policies["branch_policies"]] != [("tag", "freeze")]:
        raise ExamError(f"environment '{ENVIRONMENT}' must allow only the tag 'freeze'")
    if not {"deletion", "non_fast_forward"} <= {rule["type"] for rule in github(f"repos/{repo}/rules/branches/main")}:
        raise ExamError("main can be deleted or force-pushed, so the seal log could be rewritten")


def send_key(repo, key):
    run("gh", "secret", "set", SECRET, "--env", ENVIRONMENT, "--repo", repo, stdin=key)
    if SECRET not in run("gh", "secret", "list", "--env", ENVIRONMENT, "--repo", repo).split():
        raise ExamError("the secret is missing after it was sent")


def blobs(rev):
    return {path: run("git", "rev-parse", f"{rev}:{path}") for path in TOOLS}


def read_log(rev="HEAD"):
    """Entries of the seal log at rev. Refuses changed or removed entries and events out of order."""
    lines = []
    for commit in run("git", "log", "--full-history", "--topo-order", "--reverse", "--format=%H", rev, "--",
                      LOG).split():
        now = run("git", "show", f"{commit}:{LOG}").splitlines()
        if now[:len(lines)] != lines:
            raise ExamError("an entry of the seal log was changed or removed")
        lines = now
    log = [json.loads(line) for line in lines]
    follows = {None: {"attempt"}, "failed": {"attempt"}, "attempt": {"sealed", "failed"},
               "sealed": {"stored", "failed"}, "stored": set()}
    last, number = None, 0
    for entry in log:
        number += entry["event"] == "attempt"
        if entry["event"] not in follows[last] or entry["number"] != number:
            raise ExamError("the seal log has events out of order")
        last = entry["event"]
    return log


def record(event, **details):
    with (ROOT / LOG).open("a", encoding="utf-8", newline="\n") as log:
        log.write(json.dumps({"event": event, **details}) + "\n")
    run("git", "add", "--", LOG)
    run("git", "commit", "-qm", f"Record exam event: {event}", "--", LOG)
    run("git", "push", "-q", "origin", "HEAD:main")


def seal(repo, generate=ask_claude, trace=check_traces, check=check_repository, send=send_key):
    setup = load_setup()
    if run("git", "status", "--porcelain", "--", *TOOLS, LOG):
        raise ExamError("the exam files have uncommitted changes")
    log = read_log()
    if log and log[-1]["event"] == "stored":
        raise ExamError("already sealed")
    if log and log[-1]["event"] != "failed":
        raise ExamError("the last attempt was interrupted; close it with abandon")
    head = run("git", "rev-parse", "HEAD")
    if run("git", "ls-remote", "origin", "refs/heads/main").split()[:1] != [head]:
        raise ExamError("HEAD is not the pushed main")
    check(repo)
    prompt = build_prompt(setup)
    number = 1 + sum(entry["event"] == "attempt" for entry in log)
    # Public before anything is drawn, so that a discarded draw cannot be hidden.
    record("attempt", number=number, commit=head, model=MODEL,
           prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(), files=blobs(head))
    try:
        since = time.time()
        questions = generate(prompt)
        trace(questions, since)
        pick, sizes = draw(questions, setup)
        key, sealed = encrypt(pick)
        record("sealed", number=number, usable_candidates=sizes, **sealed)
        send(repo, key)
    except BaseException as error:
        record("failed", number=number, reason=str(error) if isinstance(error, ExamError) else type(error).__name__)
        raise
    record("stored", number=number)
    print("sealed in attempt", number, "sha256", sealed["sha256"])


def rehearse(generate=ask_claude, trace=check_traces):
    since = time.time()
    questions = generate(build_prompt(REHEARSAL, rehearsal=True))
    trace(questions, since)
    pick, sizes = draw(questions, REHEARSAL, rehearsal=True)
    key, sealed = encrypt(pick)
    if decrypt(sealed, key)["questions"] != pick:
        raise ExamError("round trip failed")
    print("rehearsed", sizes, "sha256", sealed["sha256"])


def abandon(reason):
    log = read_log()
    if not log or log[-1]["event"] in ("failed", "stored"):
        raise ExamError("no attempt is open")
    record("failed", number=log[-1]["number"], reason=f"abandoned: {reason}")


def check_seal(rev="HEAD"):
    """Return the seal log at rev, its last attempt and the ciphertext, or refuse."""
    log = read_log(rev)
    if not log or log[-1]["event"] != "stored":
        raise ExamError("nothing is sealed")
    attempt, sealed, _ = log[-3:]
    now = blobs(rev)
    changed = [path for path in TOOLS if now[path] != attempt["files"][path]]
    if changed:
        raise ExamError("changed since the seal: " + ", ".join(changed))
    run("git", "merge-base", "--is-ancestor", attempt["commit"], rev)
    return log, attempt, sealed


def check(repo, rev="HEAD"):
    check_repository(repo)
    _, attempt, sealed = check_seal(rev)
    for path in json.loads(run("git", "show", f"{rev}:exam/setup.json"))["frozen"]:
        run("git", "cat-file", "-e", f"{rev}:{path}")
    print("seal intact, attempt", attempt["number"], "sha256", sealed["sha256"],
          "at", run("git", "rev-parse", f"{rev}^{{commit}}"))


def open_sealed(target=None):
    key = os.environ.get(SECRET)
    if not key:
        raise ExamError(f"{SECRET} is empty")
    log, attempt, sealed = check_seal()
    opened = {
        "frozen_at": run("git", "rev-parse", "HEAD"),
        "attempts": attempt["number"],
        "failures": [entry["reason"] for entry in log if entry["event"] == "failed"],
        "sha256": sealed["sha256"],
        **decrypt(sealed, key),
    }
    (target or HERE / "opened.json").write_text(json.dumps(opened, indent=2, ensure_ascii=False) + "\n",
                                                encoding="utf-8")
    print("opened, hash matches", sealed["sha256"], "at", opened["frozen_at"])


def frozen(tag, before_opening=False):
    # The list comes from the tag, so that it cannot shrink after the freeze.
    paths = [*json.loads(run("git", "show", f"{tag}:exam/setup.json"))["frozen"], *TOOLS, LOG]
    for path in paths:
        run("git", "cat-file", "-e", f"{tag}:{path}")
    if run("git", "status", "--porcelain", "--", *paths):
        raise ExamError("frozen paths have uncommitted changes")
    changed = run("git", "diff", "--name-only", tag, "HEAD", "--", *paths)
    if changed:
        raise ExamError("changed since the freeze: " + ", ".join(changed.split()))
    commit = run("git", "rev-parse", f"{tag}^{{commit}}")
    if not before_opening:
        if not (HERE / "opened.json").exists():
            raise ExamError("opened.json is missing")
        opened = json.loads((HERE / "opened.json").read_text(encoding="utf-8"))
        if opened["frozen_at"] != commit:
            raise ExamError(f"{tag} is not the commit at which the exam was opened")
        plain = pack(bytes.fromhex(opened["nonce"]), opened["questions"])
        if hashlib.sha256(plain).hexdigest() != check_seal(tag)[2]["sha256"]:
            raise ExamError("opened.json is not the question that was sealed")
    print(f"{len(paths)} frozen paths identical to {tag} ({commit}),",
          "not opened yet" if before_opening else "opened question matches the seal")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("rehearse")
    for name in ("seal", "check"):
        commands.add_parser(name).add_argument("--repo", required=True, metavar="OWNER/NAME")
    commands.choices["check"].add_argument("--rev", default="HEAD")
    commands.add_parser("abandon").add_argument("reason", help="published; no local paths or names")
    commands.add_parser("open")
    commands.add_parser("frozen").add_argument("tag")
    commands.choices["frozen"].add_argument("--before-opening", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "rehearse":
            rehearse()
        elif args.command == "seal":
            seal(args.repo)
        elif args.command == "check":
            check(args.repo, args.rev)
        elif args.command == "abandon":
            abandon(args.reason)
        elif args.command == "open":
            open_sealed()
        else:
            frozen(args.tag, args.before_opening)
    except ExamError as error:
        print("error:", error, file=sys.stderr)
        return 1
    except Exception as error:  # a traceback could print question text
        print("error: unexpected", type(error).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
