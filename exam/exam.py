"""Sealed exam: draw two unseen protocols, commit only ciphertext and hash, open after the freeze.

rehearse  run the whole path with excluded protocols and a throwaway key
seal      draw the real questions; every attempt is committed and pushed before anything is drawn
confirm   finish a seal whose key reached GitHub but whose last entry was not written
void      give up an open attempt or a sealed question, so that another one may be drawn. The owner decides
check     verify the seal, the exam files and the GitHub protection; needs no key. Code cannot vouch
          for itself: before approving, run it from a worktree of the sealing commit with --tag freeze
open      run by .github/workflows/exam.yaml after the user approves
frozen    compare everything but the changeable paths with the tag and verify the opened question

Intent: agents cannot see, choose or swap a question, and mistakes show up. It does not stop an owner
who switches the GitHub rules off; the list of people who may bypass them is visible only to the owner.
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
PROBE = "EXAM_PROBE"
WORKFLOW = ".github/workflows/exam.yaml"
# Append-only. One line and one commit per event.
LOG = "exam/seal.jsonl"
OPENED = "exam/opened.json"
# The script writes "failed" only before a question is sealed. After that only the owner may give it up.
FOLLOWS = {None: {"attempt"}, "attempt": {"sealed", "failed", "void"}, "failed": {"attempt", "void"},
           "sealed": {"stored", "void"}, "stored": {"void"}, "void": {"attempt"}}
RETRY = (5, 20, 60)  # seconds; a lost connection must not cost a sealed question
# One-time pad. The fixed size hides the length. In base64 it fits a GitHub secret (48 KB) and a
# Windows environment variable (32767 characters).
SIZE = 20 * 1024
NONCE = 32
CANDIDATE_SIZE = (SIZE - NONCE - 100) // len(GROUPS)  # any pair fits, so the draw never depends on length

# program_words is told to the author but not checked: nobody knows it before the firmware exists.
LIMITS = ("clock_mhz", "inputs", "outputs", "bidirectional", "min_response_ns", "max_pin_toggle_mhz",
          "min_pulse_ns", "program_words", "data_bytes")
# The question must be at least this hard.
FLOORS = ("driven_min_toggle_mhz", "followed_max_response_ns")
REHEARSAL = {
    "limits": {"clock_mhz": 50, "inputs": 8, "outputs": 8, "bidirectional": 8, "min_response_ns": 100,
               "max_pin_toggle_mhz": 25, "min_pulse_ns": 20, "program_words": 1024, "data_bytes": 1024},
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
COUNTED = {"type": "integer", "minimum": 0}
CANDIDATE = {
    "name": TEXT,
    "aliases": {"type": "array", "items": TEXT},
    "role": TEXT,
    "speed": TEXT,
    "inputs": COUNTED,
    "outputs": COUNTED,
    "bidirectional": COUNTED,
    "fastest_response_ns": {"type": ["number", "null"], "minimum": 0},
    "fastest_response_between": TEXT,
    "fastest_toggle_mhz": NUMBER,
    "shortest_pulse_ns": NUMBER,
    "data_bytes": COUNTED,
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


def load_setup(text=None):
    setup = json.loads(text or (HERE / "setup.json").read_text(encoding="utf-8"))
    if set(setup) != {"repository_id", "owner_id", "limits", "floors", "changeable", "frozen"} \
            or set(setup["limits"]) != set(LIMITS) or set(setup["floors"]) != set(FLOORS):
        raise ExamError("setup.json has missing or unknown entries")
    limits, floors = setup["limits"], setup["floors"]
    numbers = {**limits, **floors}
    wrong = [name for name, value in numbers.items() if type(value) not in (int, float) or not value > 0]
    if wrong:
        raise ExamError("not a positive number: " + ", ".join(wrong))
    if (max(limits["inputs"], limits["outputs"], limits["bidirectional"]) > 8
            or limits["min_response_ns"] < 1000 / limits["clock_mhz"]
            or limits["min_pulse_ns"] < 1000 / limits["clock_mhz"]
            or limits["min_pulse_ns"] > 500 / limits["max_pin_toggle_mhz"]
            or floors["driven_min_toggle_mhz"] > limits["max_pin_toggle_mhz"]
            or floors["followed_max_response_ns"] < limits["min_response_ns"]):
        raise ExamError("the limits contradict the chip or each other")
    return setup


def build_prompt(setup, template, rehearsal=False):
    names = ", ".join(EXCLUDED)
    values = {
        "limits": "\n".join(f"- {name}: {value}" for name, value in setup["limits"].items()),
        "count": COUNT,
        "subject": (f"This is a rehearsal. Use only these protocols: {names}." if rehearsal
                    else f"Excluded, together with their variants: {names}."),
        **setup["floors"],
    }
    for name, value in values.items():
        template = template.replace("{" + name + "}", str(value))
    return template


def committed(rev):
    """Setup and prompt as they are in a commit, whatever the working tree says meanwhile."""
    setup = load_setup(run("git", "show", f"{rev}:exam/setup.json"))
    return setup, build_prompt(setup, run("git", "show", f"{rev}:exam/prompt.md"))


def digest(prompt):
    return hashlib.sha256(prompt.encode()).hexdigest()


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


def check_traces(questions, since, names=True):
    """Refuse questions whose text the claude CLI left in a file on this machine."""
    candidates = [c for group in GROUPS for c in questions[group]]
    texts = [t for c in candidates for t in c["required_behaviours"] + c["pass_conditions"]]
    # Plain runs only, so that JSON escaping cannot hide a match.
    phrases = [run[:40].encode() for t in texts for run in re.findall(r"[A-Za-z0-9 ,.]{24,}", t)]
    if not phrases:
        raise ExamError("the questions contain no phrase to search for")
    if names:  # not in a rehearsal: this project's own sessions write about the excluded protocols
        phrases += [t.encode() for c in candidates for t in (c["name"], *(s["url"] for s in c["sources"]))
                    if len(t) >= 6]  # shorter names also occur by chance
    home = Path.home()
    found, unread = 0, []
    temp = Path(tempfile.gettempdir())
    for root in (home / ".claude", home / ".claude.json", home / ".paseo", home / ".cache",
                 home / "AppData/Roaming/Claude", home / "AppData/Local/claude-cli-nodejs", temp):
        temporary = root == temp
        if os.name == "nt":
            root = Path("\\\\?\\" + str(root.resolve()))  # otherwise paths over 259 characters look missing
        closed = []
        inside = (Path(folder, name) for folder, _, names in os.walk(root, onerror=closed.append) for name in names)
        for path in [root] if root.is_file() else inside:
            try:
                if patiently(path.stat).st_mtime >= since:
                    data = patiently(lambda path=path: read_shared(path))
                    hits = [phrase for phrase in phrases if phrase in data]
                    found += bool(hits)
                    if hits and not names:  # rehearsal questions are no secret, so show what to look into
                        print("found in", path, hits[:3], file=sys.stderr)
            except FileNotFoundError:
                pass
            except OSError:
                unread.append(path)
        for folder in (Path(error.filename) for error in closed if not isinstance(error, FileNotFoundError)):
            try:  # other programs leave closed folders behind in the temporary directory
                if not temporary or patiently(folder.stat).st_mtime >= since:
                    unread.append(folder)
            except FileNotFoundError:
                pass
            except OSError:
                unread.append(folder)
    for path in unread:  # on this screen only: a path is not question text, but it is not for the public log
        print("unreadable:", path, file=sys.stderr)
    if found or unread:
        raise ExamError(f"question text in {found} files on this machine, {len(unread)} changed files unreadable")
    print("no question text on disk;", len(phrases), "phrases")


def read_shared(path):
    """Read a file. On Windows also one that another program will delete on closing, which open() refuses."""
    if os.name != "nt":
        return path.read_bytes()
    import ctypes
    import msvcrt
    create = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
    create.restype = ctypes.c_void_p
    number, pointer = ctypes.c_uint32, ctypes.c_void_p
    create.argtypes = [ctypes.c_wchar_p, number, number, pointer, number, number, pointer]
    # GENERIC_READ, share read + write + delete, OPEN_EXISTING
    handle = create(str(path), 0x80000000, 7, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    with os.fdopen(msvcrt.open_osfhandle(handle, os.O_RDONLY), "rb") as file:
        return file.read()


def patiently(action, tries=5):
    """Another program may hold a file, or be deleting it, for a moment."""
    for _ in range(tries - 1):
        try:
            return action()
        except PermissionError:
            time.sleep(1)
    return action()


def is_excluded(candidate):
    names = " | ".join([candidate["name"], *candidate["aliases"]]).lower()
    return any(re.search(pattern, names) for pattern in EXCLUDED.values())


def fits(group, candidate, setup):
    limits, floors = setup["limits"], setup["floors"]
    response = candidate["fastest_response_ns"]  # None when the chip never answers an input
    answers = (response is not None and candidate["inputs"] + candidate["bidirectional"] > 0
               and candidate["fastest_response_between"].strip().lower() not in ("", "none"))
    return (
        all(candidate[pins] <= limits[pins] for pins in ("inputs", "outputs", "bidirectional"))
        and (response is None or response >= limits["min_response_ns"])
        and candidate["fastest_toggle_mhz"] <= limits["max_pin_toggle_mhz"]
        and limits["min_pulse_ns"] <= candidate["shortest_pulse_ns"]
        and candidate["shortest_pulse_ns"] * candidate["fastest_toggle_mhz"] <= 500  # half a period
        and candidate["data_bytes"] <= limits["data_bytes"]
        and (group != "driven" or candidate["fastest_toggle_mhz"] >= floors["driven_min_toggle_mhz"])
        and candidate["outputs"] + candidate["bidirectional"] > 0
        and (group != "followed" or answers and response <= floors["followed_max_response_ns"])
        and len(json.dumps(candidate, ensure_ascii=False).encode()) <= CANDIDATE_SIZE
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
    pools, kept = {}, []
    try:
        for group in GROUPS:
            if len(questions[group]) != COUNT:
                raise ExamError(f"a group does not have {COUNT} candidates")
            pools[group] = []
            for c in questions[group]:
                # A protocol offered twice stays in the first pool only, so both picks are independent.
                if fits(group, c, setup) and is_excluded(c) == rehearsal and not any(same(c, k) for k in kept):
                    pools[group].append(c)
                    kept.append(c)
    except (KeyError, TypeError, AttributeError):
        raise ExamError("a candidate does not match the schema") from None
    sizes = {group: len(pool) for group, pool in pools.items()}
    if min(sizes.values()) < MIN_ELIGIBLE:
        raise ExamError(f"too few usable candidates: {sizes}")
    return {group: secrets.choice(pool) for group, pool in pools.items()}, sizes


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
    plain = bytes(a ^ b for a, b in zip(cipher, pad))
    if hashlib.sha256(plain).hexdigest() != sealed["sha256"]:
        raise ExamError("hash does not match the sealed file")
    return {"nonce": plain[:NONCE].hex(), "questions": json.loads(plain[NONCE:])}


def run(*command, stdin=None):
    done = subprocess.run(command, input=stdin, capture_output=True, cwd=ROOT, encoding="utf-8")
    if done.returncode:
        raise ExamError(f"{' '.join(command[:2])} exited with {done.returncode}")
    return done.stdout.strip()


def persist(action, *args):
    for wait in RETRY:
        try:
            return action(*args)
        except ExamError:
            time.sleep(wait)
    return action(*args)


def github(path, key=None):
    """Read the public API, all pages of a list. Every setting checked here is readable without signing in."""
    token = os.environ.get("GH_TOKEN")
    headers = {"Accept": "application/vnd.github+json", **({"Authorization": f"Bearer {token}"} if token else {})}
    url, items = f"https://api.github.com/{path}", []
    try:
        while url:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as reply:
                page = json.load(reply)
                if key is None and not isinstance(page, list):
                    return page
                items += page if key is None else page[key]
                following = re.search(r'<(https://api\.github\.com/[^>]+)>; rel="next"', reply.headers.get("Link", ""))
                url = following and following[1]
        return items
    except (OSError, ValueError):
        raise ExamError(f"GitHub gave no answer for {path}") from None


def freeze_tag(log):
    """The one tag that may open the question sealed last: freeze, then freeze-2 for a second exam."""
    exams = sum(entry["event"] == "stored" for entry in log)
    return "freeze" if exams <= 1 else f"freeze-{exams}"


def tag_commit(tag):
    commit = run("git", "rev-parse", f"refs/tags/{tag}^{{commit}}")
    remote = {ref: sha for sha, ref in (line.split("\t") for line in run(
        "git", "ls-remote", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}").splitlines())}
    if remote.get(f"refs/tags/{tag}^{{}}", remote.get(f"refs/tags/{tag}")) != commit:
        raise ExamError(f"the tag {tag} here is not the one on GitHub")
    return commit


def check_repository(repo, tag):
    """Refuse to go on unless the owner alone has to approve every use of the key."""
    setup = json.loads((HERE / "setup.json").read_text(encoding="utf-8"))
    info = github(f"repos/{repo}")
    if (info["id"], info["owner"]["id"], info["private"]) != (setup["repository_id"], setup["owner_id"], False):
        raise ExamError("this is not the public repository named in setup.json")
    for direction in ((), ("--push",)):  # git pushes to every push URL, so there may be only one
        url = run("git", "remote", "get-url", "--all", *direction, "origin")
        if not re.fullmatch(rf"(https://github\.com/|git@github\.com:){re.escape(repo)}(\.git)?/?", url, re.I):
            raise ExamError("origin is another repository or more than one")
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
    if [(p.get("type"), p["name"]) for p in policies["branch_policies"]] != [("tag", tag)]:
        raise ExamError(f"environment '{ENVIRONMENT}' must allow only the tag '{tag}'")
    if not {"deletion", "non_fast_forward"} <= {rule["type"] for rule in github(f"repos/{repo}/rules/branches/main")}:
        raise ExamError("main can be deleted or force-pushed, so the seal log could be rewritten")
    found = github(f"repos/{repo}/rulesets?targets=tag")
    rulesets = [github(f"repos/{repo}/rulesets/{entry['id']}") for entry in found]
    if not any(rules["target"] == "tag" and rules["enforcement"] == "active"
               and {"refs/tags/freeze*", "~ALL"} & set(rules["conditions"]["ref_name"]["include"])
               and not rules["conditions"]["ref_name"]["exclude"]
               and {"update", "deletion"} <= {rule["type"] for rule in rules["rules"]} for rules in rulesets):
        raise ExamError("tags 'freeze*' can be moved or deleted, so another chip could be passed off as the frozen one")


def check_publication(repo, log):
    """GitHub's own record: main was never rewritten and each entry of the log was public before the next one."""
    activity = github(f"repos/{repo}/activity?ref=refs/heads/main&per_page=100")
    pushed = {item["after"]: item["timestamp"] for item in activity}
    steps = [pushed.get(entry["recorded_in"]) for entry in log]
    if None in steps or steps != sorted(steps):
        raise ExamError("GitHub has no separate push, in this order, for every entry of the seal log")
    if any(item["activity_type"] in ("force_push", "branch_deletion", "branch_creation")
           and item["timestamp"] >= steps[0] for item in activity):
        raise ExamError("main was rewritten after the first attempt")
    return steps[-3:]


def list_secrets(repo):
    return [secret["name"] for secret in json.loads(
        run("gh", "secret", "list", "--env", ENVIRONMENT, "--repo", repo, "--json", "name"))]


def send_key(repo, key, name=SECRET):
    run("gh", "secret", "set", name, "--env", ENVIRONMENT, "--repo", repo, stdin=key)
    if name not in list_secrets(repo):
        raise ExamError("the secret is missing after it was sent")


def check_delivery(repo):
    """Send a test value first: without a way to deliver the key, a sealed question is lost."""
    if not shutil.which("gh"):
        raise ExamError("gh is not on the PATH")
    if {SECRET, PROBE} & set(list_secrets(repo)):
        raise ExamError(f"environment '{ENVIRONMENT}' still holds an older key or test value; the owner deletes it")
    send_key(repo, "test", PROBE)
    run("gh", "secret", "delete", PROBE, "--env", ENVIRONMENT, "--repo", repo)


def exam_files(rev):
    """Mode and blob of every file that handles the key or the question. They must not change after the seal."""
    found = {}
    for line in filter(None, run("git", "ls-tree", "-rz", rev, "--", "exam", ".github").split("\0")):
        (mode, _, blob), path = line.split("\t")[0].split(), line.split("\t")[1]
        if path in (LOG, OPENED):
            continue
        if path == WORKFLOW or path.startswith("exam/"):
            found[path] = f"{mode} {blob}"
        elif re.search("environment|secrets", run("git", "cat-file", "-p", blob), re.I):
            raise ExamError(f"{path} could reach the key: only the exam workflow may name an environment or secrets")
    return found


def read_log(rev="HEAD"):
    """Entries of the seal log at rev. Refuses changed or removed entries, events out of order, several
    events in one commit and attempts that misstate where they started."""
    lines, log = [], []
    for commit in run("git", "log", "--full-history", "--topo-order", "--reverse", "--format=%H", rev, "--",
                      LOG).split():
        now = run("git", "show", f"{commit}:{LOG}").splitlines()
        if now[:len(lines)] != lines:
            raise ExamError("an entry of the seal log was changed or removed")
        if len(now) > len(lines) + 1:
            raise ExamError("several entries of the seal log came in one commit")
        log += [{**json.loads(line), "recorded_in": commit} for line in now[len(lines):]]
        lines = now
    last, number, files = None, 0, None
    for entry in log:
        number += entry["event"] == "attempt"
        if entry["event"] not in FOLLOWS[last] or entry["number"] != number:
            raise ExamError("the seal log has events out of order")
        last = entry["event"]
        if last == "attempt" and (entry["commit"] != run("git", "rev-parse", entry["recorded_in"] + "^")
                                  or entry["files"] != exam_files(entry["commit"])):
            raise ExamError("an attempt does not match the commit it started from")
        # Otherwise the limits or the prompt could be tuned until a draw pleases.
        if last == "attempt" and files not in (None, entry["files"]):
            raise ExamError("the exam files changed after a failed attempt without the owner's void")
        files = {"attempt": entry.get("files"), "void": None}.get(last, files)
    return log


def record(event, **details):
    # Nothing but the entry may be published, also when somebody else commits here during the draw.
    parent = run("git", "rev-parse", "HEAD")
    if persist(run, "git", "ls-remote", "origin", "refs/heads/main").split()[:1] != [parent]:
        raise ExamError("HEAD is no longer the public main")
    with (ROOT / LOG).open("a", encoding="utf-8", newline="\n") as log:
        log.write(json.dumps({"event": event, **details}) + "\n")
    run("git", "add", "--", LOG)
    run("git", "commit", "-qm", f"Record exam event: {event}", "--", LOG)
    commit = run("git", "rev-parse", "HEAD")
    if run("git", "show", "--format=%P", "--name-only", commit).split() != [parent, LOG]:
        raise ExamError("another commit came in between")
    persist(run, "git", "push", "-q", "origin", f"{commit}:refs/heads/main")


def open_log(repo, check):
    """Read the log for a command that adds to it. HEAD has to be the public main of the right repository."""
    if run("git", "status", "--porcelain", "--", "exam", ".github"):
        raise ExamError("the exam files have uncommitted changes")
    log = read_log()
    last = log[-1]["event"] if log else None
    check(repo, freeze_tag(log if last == "stored" else [*log, {"event": "stored"}]))
    main, head = run("git", "ls-remote", "origin", "refs/heads/main").split()[:1], run("git", "rev-parse", "HEAD")
    if main != [head]:
        # Only entries that a broken connection kept here may be published now.
        ahead = run("git", "log", "-m", "--format=", "--name-only", f"{''.join(main)}..{head}").split()
        if set(ahead) != {LOG}:
            raise ExamError("HEAD is not the pushed main")
        run("git", "push", "-q", "origin", f"{head}:refs/heads/main")
    return log, last


def seal(repo, generate=ask_claude, trace=check_traces, check=check_repository, deliverable=check_delivery,
         send=send_key):
    load_setup()
    log, last = open_log(repo, check)
    if last == "stored":
        raise ExamError("already sealed")
    if "attempt" not in FOLLOWS[last]:
        raise ExamError("the last attempt is still open; finish it with confirm, or the owner gives it up with void")
    head = run("git", "rev-parse", "HEAD")
    if last == "failed" and exam_files(head) != next(e["files"] for e in reversed(log) if e["event"] == "attempt"):
        raise ExamError("the exam files changed after a failed attempt; only the owner can allow that, with void")
    deliverable(repo)
    setup, prompt = committed(head)
    number = 1 + sum(entry["event"] == "attempt" for entry in log)
    # Public before anything is drawn, so that a discarded draw cannot be hidden.
    record("attempt", number=number, commit=head, model=MODEL,
           prompt_sha256=digest(prompt), files=exam_files(head))
    try:
        since = time.time()
        questions = generate(prompt)
        trace(questions, since)
        pick, sizes = draw(questions, setup)
        key, sealed = encrypt(pick)
    except BaseException as error:
        record("failed", number=number, reason=str(error) if isinstance(error, ExamError) else type(error).__name__)
        raise
    # From here on nothing is drawn again unless the owner says so.
    record("sealed", number=number, usable_candidates=sizes, **sealed)
    persist(send, repo, key)
    record("stored", number=number)
    print("sealed in attempt", number, "sha256", sealed["sha256"])


def rehearse(generate=ask_claude, trace=check_traces):
    since = time.time()
    template = (HERE / "prompt.md").read_text(encoding="utf-8")
    questions = generate(build_prompt(REHEARSAL, template, rehearsal=True))
    trace(questions, since, names=False)
    pick, sizes = draw(questions, REHEARSAL, rehearsal=True)
    key, sealed = encrypt(pick)
    if decrypt(sealed, key)["questions"] != pick:
        raise ExamError("round trip failed")
    print("rehearsed", sizes, "sha256", sealed["sha256"])


def confirm(repo, check=check_repository, secrets_in=list_secrets):
    log, last = open_log(repo, check)
    if last != "sealed":
        raise ExamError("no seal is waiting for its key")
    # seal() starts only when no key is there, so a key that is there now belongs to this seal.
    if SECRET not in secrets_in(repo):
        raise ExamError("the key never arrived and is lost; only void is left")
    record("stored", number=log[-1]["number"])


def ask_owner(number):
    if not sys.stdin.isatty():
        raise ExamError("void is the owner's decision, so the owner runs it in a terminal")
    print(f"Attempt {number} will be given up for good, and the reason is published.")
    if input(f"Type {number} to confirm: ").strip() != str(number):
        raise ExamError("not confirmed")


def void(repo, reason, check=check_repository, agree=ask_owner):
    log, last = open_log(repo, check)
    if "void" not in FOLLOWS[last]:
        raise ExamError("there is nothing to give up")
    agree(log[-1]["number"])
    record("void", number=log[-1]["number"], reason=reason)


def check_seal(rev="HEAD"):
    """Return the seal log at rev, its last attempt and the ciphertext, or refuse."""
    log = read_log(rev)
    if not log or log[-1]["event"] != "stored":
        raise ExamError("nothing is sealed")
    attempt, sealed, _ = log[-3:]
    now = exam_files(rev)
    changed = sorted(path for path in {*now, *attempt["files"]} if now.get(path) != attempt["files"].get(path))
    if changed:
        raise ExamError("changed since the seal: " + ", ".join(changed))
    if (attempt["model"], attempt["prompt_sha256"]) != (MODEL, digest(committed(attempt["commit"])[1])):
        raise ExamError("the question was drawn with another model or prompt than the committed one")
    return log, attempt, sealed


def check_current(log):
    """A question that was given up on main after the freeze must not be opened."""
    run("git", "fetch", "-q", "origin", "refs/heads/main")
    if read_log("FETCH_HEAD") != log:
        raise ExamError("the seal log on main is another one than at this commit")


def check(repo, tag=None):
    rev = tag or "HEAD"
    log, attempt, sealed = check_seal(rev)
    if tag and tag != freeze_tag(log):
        raise ExamError(f"this question may be opened only with the tag '{freeze_tag(log)}'")
    commit = tag_commit(tag) if tag else run("git", "rev-parse", "HEAD")
    check_current(log)
    check_repository(repo, freeze_tag(log))
    times = check_publication(repo, log)
    for entry in log:
        if entry["event"] in ("failed", "void"):
            print("attempt", entry["number"], entry["event"] + ":", entry["reason"])
    print("attempt", attempt["number"], "started", times[0], "sealed", times[1], "key stored", times[2])
    print("seal intact, sha256", sealed["sha256"], "at", commit, "" if tag else "(not a freeze tag)")
    print("not visible here: who may bypass the rules for main and the freeze tags. Only the owner sees that list")


def summary(log):
    """What opened.json says about the seal, all of it taken from the log."""
    return {"attempts": log[-1]["number"], "sha256": log[-2]["sha256"],
            "failures": [entry["reason"] for entry in log if entry["event"] in ("failed", "void")]}


def open_sealed():
    key = os.environ.get(SECRET)
    if not key:
        raise ExamError(f"{SECRET} is empty")
    log, _, sealed = check_seal()
    check_current(log)
    tag, head = freeze_tag(log), run("git", "rev-parse", "HEAD")
    if os.environ.get("GITHUB_REF_NAME") != tag or tag_commit(tag) != head:
        raise ExamError(f"this question may be opened only at the tag '{tag}'")
    opened = {"frozen_at": head, **summary(log), **decrypt(sealed, key)}
    (ROOT / OPENED).write_text(json.dumps(opened, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("opened, hash matches", sealed["sha256"], "at", opened["frozen_at"])


def is_frozen(path, setup):
    listed = {kind: any(path == entry or entry.endswith("/") and path.startswith(entry) for entry in setup[kind])
              for kind in ("frozen", "changeable")}
    return listed["frozen"] or not listed["changeable"]


def frozen(repo, tag, before_opening=False):
    # The lists come from the tag, so that they cannot change after the freeze.
    setup = json.loads(run("git", "show", f"{tag}:exam/setup.json"))
    commit = run("git", "rev-parse", f"{tag}^{{commit}}") if before_opening else tag_commit(tag)
    kept = [path for path in run("git", "ls-tree", "-rz", "--name-only", tag).split("\0") if is_frozen(path, setup)]
    run("git", "merge-base", "--is-ancestor", tag, "HEAD")
    names = ("-z", "--name-only", "--no-renames")
    touched = [run("git", "log", "-m", "--format=", *names, f"{tag}..HEAD"),  # also what a later commit put back
               run("git", "diff", "--cached", *names, tag), run("git", "diff", *names, tag),
               run("git", "ls-files", "-z", "--others", "--exclude-standard")]
    changed = sorted({path for path in "\0".join(touched).split("\0") if path and is_frozen(path, setup)})
    if changed:
        raise ExamError("changed since the freeze: " + ", ".join(changed))
    if not before_opening:
        log, _, sealed = check_seal(tag)
        check_current(log)
        if not (ROOT / OPENED).exists():
            raise ExamError("opened.json is missing")
        opened = json.loads((ROOT / OPENED).read_text(encoding="utf-8"))
        runs = github(f"repos/{repo}/actions/workflows/exam.yaml/runs?per_page=100", "workflow_runs")
        runs = [found for found in runs if found["head_branch"] == tag]
        if tag != freeze_tag(log) or opened["frozen_at"] != commit \
                or {found["head_sha"] for found in runs} != {commit} \
                or "success" not in {found["conclusion"] for found in runs}:
            raise ExamError(f"{tag} is not the only commit at which GitHub opened the exam")
        plain = pack(bytes.fromhex(opened["nonce"]), opened["questions"])
        if hashlib.sha256(plain).hexdigest() != sealed["sha256"] \
                or set(opened) != {"frozen_at", "nonce", "questions", *summary(log)} \
                or any(opened[name] != value for name, value in summary(log).items()):
            raise ExamError("opened.json is not the question that was sealed")
    print(f"{len(kept)} frozen files identical to {tag} ({commit}),",
          "not opened yet" if before_opening else "opened question matches the seal")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("rehearse")
    commands.add_parser("open")
    for name in ("seal", "confirm", "void", "check", "frozen"):
        commands.add_parser(name).add_argument("--repo", required=True, metavar="OWNER/NAME")
    commands.choices["void"].add_argument("reason", help="published; no local paths or names")
    commands.choices["check"].add_argument("--tag")
    commands.choices["frozen"].add_argument("tag")
    commands.choices["frozen"].add_argument("--before-opening", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "rehearse":
            rehearse()
        elif args.command == "seal":
            seal(args.repo)
        elif args.command == "confirm":
            confirm(args.repo)
        elif args.command == "void":
            void(args.repo, args.reason)
        elif args.command == "check":
            check(args.repo, args.tag)
        elif args.command == "open":
            open_sealed()
        else:
            frozen(args.repo, args.tag, args.before_opening)
    except ExamError as error:
        print("error:", error, file=sys.stderr)
        return 1
    except Exception as error:  # a traceback could print question text
        print("error: unexpected", type(error).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
