"""Sealed exam: draw two unseen protocols, commit only ciphertext and hash, open after the freeze.

rehearse  run the whole path with excluded protocols and a throwaway key
seal      draw the real questions; the key goes straight to the GitHub environment secret
open      run by .github/workflows/exam.yaml after the user approves
frozen    compare the frozen paths of a tag with HEAD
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
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
MODEL = "claude-opus-5-6"
GROUPS = ("driven", "followed")
COUNT = 6
MIN_ELIGIBLE = 3
ENVIRONMENT = "exam"
SECRET = "EXAM_KEY"
# One-time pad. The fixed size hides the length. In base64 it fits a GitHub secret (48 KB) and a
# Windows environment variable (32767 characters).
SIZE = 20 * 1024
NONCE = 32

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
    """The message is safe to print: it never contains question text."""


def load_limits():
    limits = json.loads((HERE / "setup.json").read_text(encoding="utf-8"))["limits"]
    unset = [name for name, value in limits.items() if value is None]
    if unset:
        raise ExamError("limits not set, G1 is not finished: " + ", ".join(unset))
    return limits


def build_prompt(limits, rehearsal=False):
    names = ", ".join(EXCLUDED)
    subject = (
        f"This is a rehearsal. Use only these protocols: {names}."
        if rehearsal
        else f"Excluded, together with their variants: {names}."
    )
    text = (HERE / "prompt.md").read_text(encoding="utf-8")
    listing = "\n".join(f"- {name}: {value}" for name, value in limits.items())
    return text.replace("{limits}", listing).replace("{count}", str(COUNT)).replace("{subject}", subject)


def ask_claude(prompt):
    claude = shutil.which("claude")
    if not claude:
        raise ExamError("claude CLI not found")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("CLAUDE", "PASEO"))}
    command = [
        claude, "-p", "--model", MODEL, "--effort", "xhigh", "--tools", "",
        "--no-session-persistence", "--safe-mode", "--strict-mcp-config",
        "--system-prompt", "You are an exam author. Answer only with the requested structure.",
        "--output-format", "json", "--json-schema", json.dumps(SCHEMA),
    ]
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
    if reply.get("is_error") or not any(name.startswith(MODEL) for name in used):
        raise ExamError("claude reported an error or used another model")
    return questions


def is_excluded(candidate):
    names = " | ".join([candidate["name"], *candidate["aliases"]]).lower()
    return any(re.search(pattern, names) for pattern in EXCLUDED.values())


def fits(candidate, limits):
    return (
        all(candidate[pins] <= limits[pins] for pins in ("inputs", "outputs", "bidirectional"))
        and candidate["fastest_response_ns"] >= limits["min_response_ns"]
        and candidate["fastest_toggle_mhz"] <= limits["max_pin_toggle_mhz"]
        and candidate["data_bytes"] <= limits["data_bytes"]
        and all(source["url"].startswith("https://") for source in candidate["sources"])
        and all(len(candidate[key]) >= 3 for key in ("required_behaviours", "pass_conditions"))
    )


def draw(questions, limits, rehearsal=False):
    """Pick one candidate per group at random. Returns the pick and the pool sizes."""
    try:
        pools = {
            group: [c for c in questions[group] if fits(c, limits) and is_excluded(c) == rehearsal]
            for group in GROUPS
        }
    except (KeyError, TypeError, AttributeError):
        raise ExamError("a candidate does not match the schema") from None
    sizes = {group: len(pool) for group, pool in pools.items()}
    if min(sizes.values()) < MIN_ELIGIBLE:
        raise ExamError(f"too few usable candidates: {sizes}")
    pick, taken = {}, set()
    for group in GROUPS:
        fresh = [c for c in pools[group] if c["name"].strip().lower() not in taken]
        if not fresh:
            raise ExamError("both groups contain the same protocols")
        pick[group] = secrets.choice(fresh)
        taken.add(pick[group]["name"].strip().lower())
    return pick, sizes


def encrypt(pick):
    text = json.dumps(pick, ensure_ascii=False).encode()
    if NONCE + len(text) > SIZE:
        raise ExamError("questions are too long to seal")
    plain = secrets.token_bytes(NONCE) + text.ljust(SIZE - NONCE)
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
        raise ExamError(f"{' '.join(command[:3])} exited with {done.returncode}")
    return done.stdout.strip()


def check_environment(repo):
    """Refuse to hand over the key unless a person has to approve every use of it."""
    env = json.loads(run("gh", "api", f"repos/{repo}/environments/{ENVIRONMENT}"))
    reviewers = [r for rule in env.get("protection_rules", []) for r in rule.get("reviewers", [])]
    if not reviewers:
        raise ExamError(f"environment '{ENVIRONMENT}' has no required reviewer")
    if env.get("can_admins_bypass") is not False:
        raise ExamError(f"environment '{ENVIRONMENT}' lets administrators skip the approval")
    policies = json.loads(run("gh", "api", f"repos/{repo}/environments/{ENVIRONMENT}/deployment-branch-policies"))
    allowed = [(p.get("type"), p["name"]) for p in policies["branch_policies"]]
    if allowed != [("tag", "freeze")]:
        raise ExamError(f"environment '{ENVIRONMENT}' must allow only the tag 'freeze'")


def send_key(repo, key):
    run("gh", "secret", "set", SECRET, "--env", ENVIRONMENT, "--repo", repo, stdin=key)
    if SECRET not in run("gh", "secret", "list", "--env", ENVIRONMENT, "--repo", repo).split():
        raise ExamError("the secret is missing after it was sent")


def seal(repo, target=HERE / "sealed.json", generate=ask_claude, check=check_environment, send=send_key):
    if target.exists():
        raise ExamError(f"{target.name} already exists")
    limits = load_limits()
    if run("git", "status", "--porcelain", "--", "exam"):
        raise ExamError("exam/ has uncommitted changes")
    commit = run("git", "rev-parse", "HEAD")
    check(repo)
    prompt = build_prompt(limits)
    pick, sizes = draw(generate(prompt), limits)
    key, sealed = encrypt(pick)
    send(repo, key)
    record = {
        "commit": commit,
        "model": MODEL,
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "usable_candidates": sizes,
        **sealed,
    }
    target.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    print("sealed", sizes, "sha256", sealed["sha256"])


def rehearse(generate=ask_claude):
    limits = {
        "clock_mhz": 50, "inputs": 8, "outputs": 8, "bidirectional": 8, "min_response_ns": 100,
        "max_pin_toggle_mhz": 25, "program_words": 1024, "data_bytes": 1024,
    }
    pick, sizes = draw(generate(build_prompt(limits, rehearsal=True)), limits, rehearsal=True)
    key, sealed = encrypt(pick)
    if decrypt(sealed, key)["questions"] != pick:
        raise ExamError("round trip failed")
    print("rehearsed", sizes, "sha256", sealed["sha256"])
    print(json.dumps(pick, indent=2, ensure_ascii=False))


def open_sealed(source=HERE / "sealed.json", target=HERE / "opened.json"):
    key = os.environ.get(SECRET)
    if not key:
        raise ExamError(f"{SECRET} is empty")
    sealed = json.loads(source.read_text(encoding="utf-8"))
    history = run("git", "log", "--format=%H", "--", "exam/sealed.json").split()
    if len(history) != 1:
        raise ExamError(f"sealed.json was committed {len(history)} times, expected once")
    record = {
        "sealed_in": history[0],
        "frozen_at": run("git", "rev-parse", "HEAD"),
        "sha256": sealed["sha256"],
        **decrypt(sealed, key),
    }
    target.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("opened, hash matches", sealed["sha256"])


def frozen(tag, paths=None):
    paths = paths or json.loads((HERE / "setup.json").read_text(encoding="utf-8"))["frozen"]
    for path in paths:
        run("git", "cat-file", "-e", f"{tag}:{path}")
    if run("git", "status", "--porcelain", "--", *paths):
        raise ExamError("frozen paths have uncommitted changes")
    changed = run("git", "diff", "--name-only", tag, "HEAD", "--", *paths)
    if changed:
        raise ExamError("changed since the freeze: " + ", ".join(changed.split()))
    print(f"{len(paths)} frozen paths identical to {tag}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("rehearse")
    commands.add_parser("seal").add_argument("--repo", required=True, metavar="OWNER/NAME")
    commands.add_parser("open")
    commands.add_parser("frozen").add_argument("tag")
    args = parser.parse_args(argv)
    try:
        if args.command == "rehearse":
            rehearse()
        elif args.command == "seal":
            seal(args.repo)
        elif args.command == "open":
            open_sealed()
        else:
            frozen(args.tag)
    except ExamError as error:
        print("error:", error, file=sys.stderr)
        return 1
    except Exception as error:  # a traceback could print question text
        print("error: unexpected", type(error).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
