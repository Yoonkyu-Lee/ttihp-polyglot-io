"""Independent, wire-driven ARP/ICMP peer and targeted receiver defects."""
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from struct import pack
import unittest
from unittest.mock import patch

import check_ethernet_rx as rx
import firmware as fw
from check_test import internet_sum, remainder
from pins import NS, SECOND, Sim


def wire(data):
    return [(v >> k) & 1 for v in data for k in range(8)]


def fcs(data):
    return [int(b) for b in format(remainder(wire(data), 32, 0x04c11db7) ^ 0xffffffff, "032b")]


def read_packets(w, fault=""):
    """Recover phase from alternating crossings. Sample pairs of quarters.

    This reference sees only RD. There is no sender packet, length, SFD
    position, start time, polarity, seed or jitter passed to the receiver.
    """
    groups = []
    for t in w.edges("rd"):
        if not groups or t-groups[-1][-1] > 200*NS:
            groups.append([])
        groups[-1].append(t)
    previous_end = None
    for group in groups:
        if len(group) < 35:
            continue
        if fault == "idle_high" and w.at("rd", 0):
            continue
        if fault == "rearm" and previous_end and group[0]-previous_end < 10_000*NS:
            continue
        if fault == "first_symbol" and min(b-a for a, b in zip(group, group[1:6])) < 65*NS:
            continue
        if fault == "idle_width" and not 275*NS <= w.edges("rd")[-1]-group[-1] <= 325*NS:
            continue
        phase = [t-i*100*NS for i, t in enumerate(group[5:35])]
        if fault == "narrow_lock" and max(phase)-min(phase) > 20*NS:
            continue
        t = round((min(phase)+max(phase))/2)
        period = {"fast_sampler": 99980, "slow_sampler": 100020}.get(fault, 100*NS)
        bits = []
        while t <= group[-1]+100*NS:
            left, right = w.at("rd", t-25*NS), w.at("rd", t+25*NS)
            if left == right:
                break
            bits.append(right)
            t += period
        sfd = "".join(map(str, bits)).find("10101011")
        if sfd < 0 or (fault == "long_preamble" and sfd < 51):
            continue
        bits = bits[sfd+8:]
        data = bytes(sum(b << j for j, b in enumerate(bits[i:i+8])) for i in range(0, len(bits), 8))
        previous_end = t-50*NS
        yield group[0], previous_end, data


LOCAL = bytes.fromhex("020000000001")
ADDRESS = bytes.fromhex("c0a80132")


def fixed(data, pos):
    return data[:pos]+pack("!H", internet_sum(data))+data[pos+2:]


def answer(frame, fault):
    """Parse received octets and construct a fresh reply, including new checksums."""
    force = fault == "accept"
    if not force and (len(frame) < 64 or remainder(wire(frame), 32, 0x04c11db7) != 0xc704dd7b
                      or frame[:6] not in (LOCAL, b"\xff"*6)):
        return
    dest = frame[6:12]
    header = dest+LOCAL+frame[12:14]
    if fault == "mac":
        header = LOCAL+header[6:]
    body = frame[14:-4]
    if frame[12:14] == b"\x08\x06":
        if not force and (body[6:8] != b"\0\x01" or body[24:28] != ADDRESS):
            return
        arp = bytearray(bytes.fromhex("0001080006040002")+LOCAL+ADDRESS+body[8:18])
        if fault in ("arp_type", "arp_opcode", "arp_sender", "arp_target"):
            arp[{"arp_type": 4, "arp_opcode": 7, "arp_sender": 17, "arp_target": 27}[fault]] ^= 1
        return (header+arp).ljust(60, b"\0")
    if force:
        return (header+body).ljust(60, b"\0")
    if (frame[12:14] != b"\x08\0" or body[:1] != b"\x45" or body[9] != 1
            or body[16:20] != ADDRESS or internet_sum(body[:20]) != 65535):
        return
    icmp = body[20:int.from_bytes(body[2:4], "big")]
    if icmp[:2] != b"\x08\0" or internet_sum(icmp) != 65535:
        return
    reply = bytearray(b"\0"*4+icmp[4:])
    if fault in ("icmp_header", "identity", "sequence", "payload"):
        reply[{"icmp_header": 1, "identity": 4, "sequence": 7, "payload": -1}[fault]] ^= 1
    if fault == "pad":
        reply += bytes(3)
    reply = fixed(reply, 2)
    if fault == "icmp_sum":
        reply = reply[:2]+b"\0\0"+reply[4:]
    # Vary legal IP fields rather than copying the request as a template.
    ip = bytearray(pack("!BBHHHBBH", 0x45, 0, 20+len(reply), 0x5ac3, 0, 89, 1, 0)
                   +ADDRESS+body[12:16])
    if fault in ("ip_header", "ip_address", "ttl", "fragment"):
        ip[{"ip_header": 3, "ip_address": 12, "ttl": 8, "fragment": 7}[fault]] ^= (
            89 if fault == "ttl" else 1)
    if fault != "ip_sum":
        ip = fixed(ip, 10)
    return (header+ip+reply).ljust(60, b"\0")


def transmit(start, raw, emit, fault=""):
    """Separate clock, polynomial register and Manchester encoder."""
    # Start on the next board tick so a phase sweep changes the observed
    # turnaround even for this continuous-time reference receiver.
    start = -(-start*60_005_520//SECOND)*SECOND//60_005_520
    prefix = [1, 0]*31+[1, 1]
    if fault in ("preamble", "sfd"):
        prefix[25 if fault == "preamble" else 61] ^= 1
    if fault == "length":
        raw = raw[:59]
    bits = prefix+wire(raw)+fcs(raw)
    if fault == "fcs":
        bits[-4] ^= 1
    if fault == "jam":
        bits = bits[:152]
    levels = [v for b in bits for v in (1-b, b)]+[1]
    if fault == "manchester":
        levels[399] = levels[398]
    period = 51*NS if fault == "rate" else 50*NS/1.000092
    for k, v in enumerate(levels):
        if k and v == levels[k-1]:
            continue
        t = start+round(k*period)
        if k == 21:
            if fault == "jitter":
                t += 18*NS
            elif fault == "both":
                emit(t-NS, (1, 1))
            elif fault == "skew":
                emit(t-18*NS, (0, 0))
        emit(t, (v, 1-v))
    emit(t+(150 if fault == "tp_idl" else 300)*NS, (0, 0))


def capture(c, fault=""):
    sim = Sim(c.seed)
    for p in ("tdp", "tdm"):
        sim.drive("dut", p, 0)

    def on_go(value):
        if not value:
            return
        udp = pack("!HHHH", 8000, 9000, 10, 0)+b"\0\x01"
        ip = fixed(bytes.fromhex("4500001e0100000040110000")+ADDRESS+b"\xff"*4, 10)
        packet = (b"\xff"*6+LOCAL+b"\x08\0"+ip+udp).ljust(60, b"\0")
        def schedule(t, pair):
            for p, v in zip(("tdp", "tdm"), pair):
                sim.after(t-sim.now, sim.drive, "dut", p, v)
        if fault == "retry":
            transmit(sim.now+5000*NS, packet, schedule, "jam")
            transmit(sim.now+250000*NS, packet, schedule)
        else:
            transmit(sim.now+5000*NS, packet, schedule)

    sim.listen("go", on_go)
    rx.peer(sim, c)
    w = sim.run(rx.horizon(c))
    def drive(t, pair):
        for p, v in zip(("tdp", "tdm"), pair):
            w.put(p, t, v)
    if fault == "noise":
        drive(3*NS, (0, 1))
        drive(4*NS, (0, 0))
    packets = list(read_packets(w, fault))
    for i, (sop, end, packet) in enumerate(packets):
        if fault in ("mute", "no_recovery"):
            continue
        if w.at("tdp", sop) or w.at("tdm", sop):
            continue
        reply = answer(packet, fault)
        if reply is None:
            continue
        if fault in ("buffer", "one"):
            if i == 0 and fault == "one":
                continue
            transmit(packets[-1][1]+(15_000+i*150_000)*NS, reply, drive)
            continue
        delay = {"ifg": 9500, "slow": 480000}.get(fault, 14_000)
        transmit(end+delay*NS, reply, drive, fault)
        if fault == "duplicate":
            transmit(end+180_000*NS, reply, drive)
    return w


CASES = {c.name: c for c in rx.scenes()}
FAULTS = {k: k for k in rx.ARP | rx.ECHO | rx.PHYSICAL | {"mac"}}
FAULTS.update(mute="reply", duplicate="reply", noise="quiet", no_recovery="recovery",
              sequence="identity", pad="payload", ttl="ip_header", fragment="ip_header",
              edit_rd="stimulus")


class EthernetRXTest(unittest.TestCase):
    def test_reference_every_phase_and_seed(self):
        count = 0
        hit = set()
        for c in CASES.values():
            trials = list(fw.trials(rx, c, False))
            self.assertGreaterEqual(len({trial.phase for trial in trials}), 20)
            for trial in trials:
                with self.subTest(scene=c.name, phase=trial.phase, seed=trial.seed):
                    w = capture(trial)
                    r = rx.check(w, trial)
                    self.assertEqual(fw.judge(rx, trial, w, r), ([], []))
                    hit.update(k for k, v in r.items() if v.count)
                    count += 1
        self.assertEqual(hit, set(rx.IDS))
        self.assertEqual(count, 40*len(CASES))
        print(f"Ethernet RX: {len(CASES)} scenes, {count} trials, {len(hit)} rules")

    def test_required_mutations(self):
        hit = set()
        for fault, rule in sorted(FAULTS.items()):
            with self.subTest(fault=fault):
                name = ("arp" if rule in rx.ARP or fault == "length" else
                        "recovery" if rule == "recovery" else "echo4" if fault == "pad" else "echo33")
                c = CASES["ethernet.rx.low."+name]
                w = capture(c, fault)
                if fault == "edit_rd":
                    w.events("rd").pop(50)
                self.assertIn(rule, rx.check(w, c).failures())
                hit.add(rule)
        for kind in rx.IGNORE:
            with self.subTest(accept=kind):
                c = CASES["ethernet.rx.high."+kind]
                self.assertIn(kind, rx.check(capture(c, "accept"), c).failures())
                hit.add(kind)
        self.assertEqual(hit, set(rx.IDS))
        print(f"Ethernet RX defects: {len(FAULTS)+len(rx.IGNORE)} detected")

    def test_wave_limits_and_minimum_spacing(self):
        for c in CASES.values():
            if c.collision:
                continue
            w = capture(c)
            self.assertEqual(w.at("rd", 0), c.idle)
            self.assertEqual(w.at("rd", w.end), c.idle)
            packets = list(read_packets(w))
            self.assertEqual(len(packets), len(c.kinds))
            if len(c.kinds) > 1:
                first, second = rx.plan(c)
                self.assertEqual(second.start-first.end, 9600*NS)
                self.assertEqual(packets[1][0]-packets[0][1], (9600 if c.idle else 9650)*NS)
            if c.jitter:
                edges = w.edges("rd")
                clean = capture(replace(c, jitter=0)).edges("rd")
                shifts = [x-y for x, y in zip(edges, clean, strict=True)]
                self.assertEqual((min(shifts), max(shifts)), (-13500, 13500))
                if not c.idle:
                    self.assertEqual(edges[-1]-edges[-2], round(c.bit*c.hold))
                if c.lost == 2:
                    self.assertEqual(c.bit, 10**12/(10_000_000+10*c.ppm))
                    first = w.at("rd", rx.START+c.phase+25*NS)
                    self.assertEqual(first, w.at("rd", rx.START+c.phase+75*NS))

    def test_selective_receive_defects(self):
        # Each impaired receiver still handles a normal, idle-low Echo.
        defects = {"idle_high": "high.echo32", "rearm": "low.consecutive",
                   "long_preamble": "low.fast", "first_symbol": "low.partial",
                   "fast_sampler": "low.slow", "slow_sampler": "low.fast",
                   "narrow_lock": "high.fast", "idle_width": "low.slow"}
        normal = CASES["ethernet.rx.low.echo32"]
        for fault, scene in defects.items():
            with self.subTest(fault=fault):
                self.assertFalse(rx.check(capture(normal, fault), normal).failures())
                c = CASES["ethernet.rx."+scene]
                self.assertIn("reply", rx.check(capture(c, fault), c).failures())
        print(f"Ethernet selective RX defects: {len(defects)} detected")

    def test_bad_input_isolated_to_one_layer(self):
        for kind in rx.IGNORE:
            data = rx.packet(kind, 32, 41)
            with self.subTest(kind=kind):
                self.assertEqual(remainder(wire(data), 32, 0x04c11db7) == 0xc704dd7b,
                                 kind not in ("bad_fcs", "arp_fcs", "short"))
                if data[12:14] == b"\x08\0" and kind != "short":
                    self.assertEqual(internet_sum(data[14:34]) == 65535, kind != "bad_ip")
                    self.assertEqual(internet_sum(data[34:-4]) == 65535, kind != "bad_icmp")

    def test_board_clock_and_sampling(self):
        self.assertEqual(rx.CHIP_HZ, 60_005_520)
        for c in CASES.values():
            slots = set()
            for trial in fw.trials(rx, c, False):
                arrival = rx.first_edge(trial)+trial.phase+fw.PAD
                n = fw.ceiling(arrival, trial.chip_hz)
                if fw.tick(n, trial.chip_hz)-arrival == fw.SETUP//2:
                    slots.add(n % 4)
            self.assertEqual(slots, {0, 1, 2, 3})
        from firmware_test import image
        c = replace(rx.Config(), idle=1)
        m = fw.Model(*image(0x52000000, 0x10050000, 0x60000301))
        board = fw.Board(rx, c, m)
        w = board.run(fw.tick(20, c.chip_hz))
        self.assertEqual(m.regs[0][1], 4)
        self.assertEqual(w.events("tdm")[-1], (fw.tick(12, c.chip_hz)+fw.PAD, 0))

    def test_overlap_and_no_response_deadline(self):
        c = CASES["ethernet.rx.low.recovery"]
        for fault, support in (("", False), ("retry", True)):
            w = capture(c, fault)
            r = rx.check(w, c)
            self.assertFalse(r.failures())
            self.assertEqual(r.collision["jam"], support)
            self.assertEqual(r.collision["retry"], support)
            self.assertEqual(r.collision["status"] == rx.NO_CSMA, not support)
        c = CASES["ethernet.rx.high.echo32"]
        r = rx.check(capture(c, "slow"), c)
        self.assertFalse(r.failures())
        self.assertTrue(480000*NS <= r.worst_ps < 480017*NS)

    def test_grade_and_measurements_without_firmware(self):
        from firmware_test import idle
        run_scene = fw.run_scene
        def fake_scene(mod, c, **kwargs):
            self.assertIs(mod, rx)
            with patch.object(fw, "capture", return_value=capture(c)):
                return run_scene(mod, c, idle, **kwargs)
        with (patch.object(fw, "run_scene", side_effect=fake_scene),
              redirect_stdout(StringIO()) as output):
            code = fw.main(["--grade", "ethernet", "ethernet.rx", "--quick", "--json",
                            "--ethernet-source", "test/fixture.s"])
        result = json.loads(output.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(result["executed"], len(CASES))
        self.assertEqual(result["missing_required"], [])
        self.assertEqual(result["chip_hz"], 60_005_520)
        self.assertTrue(all(r["source"] == "fixture.s" for r in result["scenes"]))
        self.assertTrue(all(r["collision"]["status"] == rx.NO_CSMA for r in result["scenes"]
                            if r["name"].endswith("recovery")))
        self.assertGreater(result["roles"]["ethernet"]["worst_ps"]["rx_end_to_td"], 0)

        def measure(c, *unused):
            bad = c.size > 1469 or c.jitter > 15500 or c.jitter == 5000
            return fw.Trial(True, "invalid echo" if bad else "", [], {"rx_end_to_td": c.size}, 0)
        with (patch.object(fw, "assemble", side_effect=idle), patch.object(fw, "run_trial", measure),
              redirect_stdout(StringIO()) as output):
            code = fw.main(["ethernet.rx", "--grade", "limit", "--quick", "--json"])
        result = json.loads(output.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "MEASURED")
        self.assertEqual(result["measurements"]["max_echo_bytes"], 1469)
        self.assertEqual(result["measurements"]["max_tested_jitter_ps"], 15500)
        self.assertNotIn(5000, result["measurements"]["jitter_pass_ps"])
        self.assertEqual(result["worst_ps"]["rx_end_to_td"], 1469)
        self.assertTrue(result["misses"])

    def test_two_valid_requests_are_only_a_measurement(self):
        from firmware_test import idle
        # The immediate responder collides on its first reply. It still
        # sends the second 14 us after the second request's FCS.
        for fault, replies, overlap in (("buffer", 2, 0), ("one", 1, 0), ("mute", 0, 0), ("", 1, 1)):
            def reference(mod, c, *args):
                return capture(c, fault)
            with (patch.object(fw, "assemble", side_effect=idle),
                  patch.object(fw, "capture", side_effect=reference),
                  redirect_stdout(StringIO()) as output):
                code = fw.main(["ethernet.rx.pair", "--grade", "limit", "--quick", "--json"])
            result = json.loads(output.getvalue())
            self.assertEqual(code, 0, result)
            counts = result["measurements"]["pair"]
            self.assertEqual(counts["replies"][replies], 2)
            self.assertEqual(counts["overlap"], 2*overlap)
            if overlap:
                self.assertEqual(counts["status"], rx.NO_CSMA)
