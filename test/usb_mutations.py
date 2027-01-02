"""Measure receiver timing variants with the same pin oracle as --grade usb."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from time import monotonic

import check_usb as usb
import firmware as fw
from lockstep import scratch
from model import Model

PROFILES = ([(ns, 0) for ns in (0, 120, 150, 180, 210)]
            + [(ns, delay) for delay in (200, 150, 100) for ns in (0, 210)])


def variants():
    source = fw.source("usb_device", None).read_text(encoding="utf8")
    next_sample = ".equ NEXT, BIT + BIT / 2 - 8"
    hold = "        add r7, r5, 40"
    # Remove both instructions, including the WAIT. Merely setting its
    # deadline to NOW still costs the receiver two extra thread slots.
    start = source.index(hold)
    end = source.index("        jmp free", start)
    if source.count(next_sample) != 1 or source.count(hold) != 1 or (
            source[start:end].splitlines()[1].strip() != "wait TIME, 1"):
        raise ValueError("receiver timing sites changed")
    with scratch() as work:
        path = work / "usb_device.s"
        for name, text in (
                ("early8", source.replace(next_sample, next_sample+" - 8")),
                ("late8", source.replace(next_sample, next_sample+" + 8")),
                ("no_hold", source[:start]+source[end:])):
            path.write_text(text, encoding="utf8")
            yield name, fw.assemble(path)


def probe(item):
    name, image, c = item
    return name, c, fw.run_trial(c, *image)


def receive_limits(item):
    """Repeat a legal EP0 read after one attach. Stop at the first pin error."""
    name, image = item
    config = next(c for c in usb.scenes() if c.kind == "fast")
    board = fw.Board(usb, config, Model(*image))
    s = board.sim
    host = usb.Host(s, config)
    completed = 0
    context = ""

    def run():
        nonlocal completed, context
        try:
            for pin in usb.INPUTS:
                s.drive("peer", pin, 0)
            yield "pull", 1, 100*usb.MS
            host.need("attach", s.read("pull") == 1, "no pull-up")
            yield 100*usb.MS
            yield from host.reset()
            for width, delay in PROFILES:
                host.c = replace(config, transition_se0=width*usb.NS, eop_delay=delay*usb.NS)
                for seed in (config.seed, config.seed+1):
                    board.rng.seed(seed)
                    for phase in fw.phases(usb, config):
                        # Align the SETUP SOP to the four-thread period. The
                        # transaction itself adds 16 bit times before SOP.
                        yield from host.wait(20_000*usb.NS)
                        target = config.phase + phase + fw.PAD
                        sop = s.now + round(16*host.bit)
                        yield round((3*(target-sop) % 200000)/3)
                        context = f"transition_SE0={width}ns EOP_delay={delay}ns offset={phase}ps seed={seed}"
                        first = yield from host.control(0x80, 6, 0x100, length=8)
                        host.need("device", first[:2] == b"\x12\x01" and len(first) == 8,
                                  "invalid descriptor prefix")
                        completed += 1
        except usb.Violation:
            pass
        finally:
            s.finished = True

    s.start(run())
    board.run(None)
    error = next(iter(host.report.failures().values()), None)
    return name, completed, (context+" "+error.reason if error else "")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=6)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--sweep", action="store_true", help="all phases and seeds on both timing scenes")
    mode.add_argument("--limits", action="store_true", help="require a clean EP0 reference and three detections")
    args = parser.parse_args()
    started = monotonic()
    configs = [trial for c in fw.usb.scenes()
               for trial in fw.trials(fw.usb, c, quick=not (args.sweep and c.jitter))]
    images = dict(variants())
    if args.limits:
        images["original"] = fw.assemble(fw.source("usb_device", None))
        expected = len(PROFILES)*2*len(fw.phases(usb, next(c for c in configs if c.kind == "fast")))
        detected = set()
        clean = False
        with ProcessPoolExecutor(args.jobs) as pool:
            for name, completed, error in pool.map(receive_limits, images.items()):
                if name == "original":
                    clean = not error and completed == expected > 0
                elif error:
                    detected.add(name)
                print(name, f"completed={completed}/{expected}", error or "all passed", flush=True)
        missed = sorted(images.keys()-detected-{"original"})
        print(f"clean={clean} detected={len(detected)} missed={missed} elapsed={monotonic()-started:.1f}s")
        return int(not clean or not detected or bool(missed))
    counts = {k: [0, 0] for k in images}
    tasks = [(name, image, c) for c in configs for name, image in images.items()]
    with ProcessPoolExecutor(args.jobs) as pool:
        for name, c, result in pool.map(probe, tasks):
            if not result.executed:
                raise RuntimeError(f"{name} {c.name} {result.reason}")
            counts[name][0] += 1
            if result.reason:
                if not counts[name][1]:
                    print(name, c.name, f"phase={c.phase} seed={c.seed}", result.reason, flush=True)
                counts[name][1] += 1
    for name, (ran, failed) in counts.items():
        print(f"{name} detected={failed}/{ran} missing={len(configs)-ran}")
    print(f"elapsed={monotonic()-started:.1f}s")
    return int(not configs or any(ran != len(configs) for ran, _ in counts.values()))


if __name__ == "__main__":
    raise SystemExit(main())
