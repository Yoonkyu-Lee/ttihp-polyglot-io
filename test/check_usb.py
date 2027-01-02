"""Low-speed USB 2.0, at the A plug of a captive cable on a hub port.

Times are ps. dp/dm are digital levels, pull enables the D- resistor. The
source drives both wires, then releases both. The peer adapts to replies.
check() replays only the DUT's pin transitions into a fresh host. No decoded
messages, control state or verdicts are accepted from the device or adapter.
"""
from dataclasses import dataclass
from struct import pack

from pins import NS, SECOND, X, Z, Report, Sim

MS = SECOND // 1000
BIT = SECOND / 1_500_000
J, K, SE0, FREE = (0, 1), (1, 0), (0, 0), (Z, Z)
SETUP, IN, OUT, DATA0, DATA1, ACK, NAK, STALL = 0x2d, 0x69, 0xe1, 0xc3, 0x4b, 0xd2, 0x5a, 0x1e
LINES = ("dp", "dm")
INPUTS = ("right", "left", "down", "up", "button")

# USB 2.0 unless prefixed HID (Device Class Definition 1.11). The pin map,
# VID/PID, movement, polling interval and change-only policy are project choices.
RULES = {
    "attach": "7.1.5, 7.1.7.3, Table 7-14",
    "quiet": "7.1.1, 7.1.7.4.1, 8.4.6",
    "reset": "7.1.7.5, 9.1.1.3, 9.2.6.2",
    "keep": "7.1.7.1, 7.1.7.6, 11.8.4.1",
    "skew": "7.1.4, Table 7-10 TLST",
    "se1": "7.1.1",
    "rate": "7.1.11",
    "jitter": "7.1.13.1.1, 7.1.15.1, Table 7-10 TUDJ1/2",
    "eop": "7.1.13.2.1, Table 7-10 TLEOPT, TLDEOP",
    "release": "7.1.7.4.1, Table 7-2",
    "early": "7.1.18.1 TIPD",
    "late": "7.1.18.1 TRSPIPD2, 8.7.2",
    "sync": "7.1.10, 8.2",
    "nrzi": "7.1.8, 8.1, 8.4.4-5",
    "stuff": "7.1.9.1",
    "pid": "8.3.1, 8.4.5",
    "crc": "8.3.5.2",
    "setup": "8.4.6.4",
    "control": "8.5.3, 8.6.1, 9.2.6.3-5",
    "address": "8.3.2, 9.2.6.3, 9.4.6",
    "device": "9.4.3, 9.6.1, HID 6.1",
    "configuration": "9.4.3, 9.6.3, 9.6.5, HID 6.1",
    "endpoint": "8.6.5, 9.6.6, HID 4.4",
    "hid": "HID 6.2.1, 7.1.1",
    "layout": "HID 6.2.2, 8.4, B.2",
    "standard": "9.4.1-5, 9.4.7, 9.4.9-10",
    "stall": "8.5.3.4, 9.2.7",
    "protocol": "HID 7.2.5-6, Appendix G",
    "get_report": "HID 7.2.1, Appendix G",
    "idle": "HID 7.2.3-4, Appendix G",
    "mouse": "8.5.4, HID B.2",
    "nak": "8.4.6.1, HID 7.2.4",
    "toggle": "8.5.4, 8.6.1-2, 9.4.5",
    "retry": "8.6.4",
    "other": "8.3.2, 8.4.6.4",
    "bad_crc5": "8.3.5.1, 8.7.1",
    "bad_crc16": "8.3.5.2, 8.7.1",
    "bad_pid": "8.3.1, 8.7.1",
    "bad_stuff": "7.1.9.1, 8.7.1",
    "short": "8.4.1, 8.4.4, 8.7.1",
    "clock": "7.1.11, 7.1.13.2.1, 7.1.15.1, Table 7-10 TDJR1/2 and TLEOPR, Fig. 7-51",
}
IDS = tuple(RULES)
EXTRA = {
    "enumeration": "standard stall",
    "hid": "protocol get_report idle stall",
    "mouse": "mouse nak toggle retry",
    "errors": "bad_crc5 bad_crc16 bad_pid bad_stuff short other retry",
    "fast": "clock mouse nak toggle",
    "slow": "clock mouse nak toggle",
}
COMMON = set(IDS) - set(" ".join(EXTRA.values()).split())


@dataclass(frozen=True)
class Config:
    name: str = "usb.enumeration"
    grade: str = "usb"
    seed: int = 41
    phase: int = 0
    phase_span: int = 0
    ppm: int = 0
    jitter: int = 0
    transition_se0: int = 0
    eop_delay: int = 0

    @property
    def kind(self):
        return self.name.split(".")[-1]


def scenes():
    for i, name in enumerate(EXTRA):
        ppm = {"fast": 500, "slow": -500}.get(name, 0)
        yield Config("usb." + name, phase=10331*i, ppm=ppm, jitter=75*NS if ppm else 0)


def exercised(c):
    return COMMON | set(EXTRA[c.kind].split())


def bus(c):
    s = Sim(c.seed, pulls={"dp": 0, "dm": 0, "pull": 0})

    def connect(v):
        s.pulls["dm"] = int(v == 1)
        s.drive("bias", "dm", Z)

    s.listen("pull", connect)
    return s


def crc(bits, width, reflected):
    mask = (1 << width) - 1
    r = mask
    for b in bits:
        r = (r >> 1) ^ (reflected if (r ^ b) & 1 else 0)
    return r ^ mask


def bits(data):
    return [(b >> i) & 1 for b in data for i in range(8)]


def token(pid, addr, ep=0):
    value = addr | ep << 7
    check = crc((value >> i & 1 for i in range(11)), 5, 0x14)
    return pack("<BH", pid, value | check << 11)


def data_packet(pid, payload):
    return bytes([pid]) + payload + pack("<H", crc(bits(payload), 16, 0xa001))


def encoded(packet, fault=""):
    raw = bits(b"\x80" + packet)
    if fault == "bad_pid":
        raw[15] ^= 1
    if fault in ("bad_crc5", "bad_crc16"):
        raw[-1] ^= 1
    if fault == "short":
        del raw[-5:]
    level, ones = J, 0
    for b in raw:
        if not b:
            level = K if level == J else J
        yield level
        ones = ones+1 if b else 0
        if ones == 6:
            if fault == "bad_stuff":
                # Skip an interior stuffed zero in a run of >6 data ones.
                fault = ""
                continue
            level = K if level == J else J
            yield level
            ones = 0


def host_edges(stream, bit, jitter):
    """Crossings at the receiver. Include frequency error in both interval limits."""
    indices = [i for i, level in enumerate(stream) if not i or level != stream[i-1]]
    # Table 7-10 and Fig. 7-51. Aim a limiting interval at the longest
    # run. The other extrema exercise both signs on the same packet.
    shape = (0, 75, 45, 30, 0, 30, 45, 75)
    longest = max(range(1, len(indices)), key=lambda j: indices[j]-indices[j-1])
    offset = (1-longest) % len(shape)
    sign = -1 if bit < BIT else 1
    times = []
    for j, i in enumerate(indices):
        delta = shape[(offset+j) % len(shape)] - shape[offset]
        at = round(i*bit + sign*jitter*delta/75)
        # USB LS bit time is exactly 2,000,000/3 ps. Round both limits
        # inward, even across stuffed bits and the longest paired spans.
        lo, hi = 0, round((i+1)*BIT)
        for back, bound in ((1, 75*NS), (2, 45*NS)):
            if j >= back:
                span = (i-indices[j-back])*2_000_000
                lo = max(lo, times[j-back]+(span-3*bound+2)//3)
                hi = min(hi, times[j-back]+(span+3*bound)//3)
        at = min(hi, max(lo, at))
        times.append(at)
        yield i, at


def le(data, i=0):
    return int.from_bytes(data[i:i+2], "little")


class Violation(Exception):
    """Stop at the first invalid transaction, before issuing dependent requests."""


def decode(edges, end, need):
    """Recover bit runs from differential crossings, including the last run."""
    raw = []
    indices = []
    for i, t in enumerate(edges):
        indices.append(len(raw))
        duration = (edges[i+1] if i+1 < len(edges) else end) - t
        n = round(duration / BIT)
        need("jitter", n > 0, f"runt differential pulse {duration} ps", t)
        if i+1 < len(edges):
            need("jitter", abs(duration-n*BIT) <= 95*NS+1, f"next edge {duration} ps / {n} bits", t)
        elif n == 1:
            need("eop", -40*NS-1 <= duration-BIT <= 100*NS+1, "last bit to SE0", t)
        if i >= 2:
            span = (indices[i]-indices[i-2])*BIT
            need("jitter", abs(t-edges[i-2]-span) <= 150*NS+1, "paired edges", t)
        raw.extend([0]+[1]*(n-1))
    # §7.1.15.1 permits trading source clock error for jitter. For a jittered
    # trace allow endpoint uncertainty when bounding the underlying rate.
    period = (edges[-1]-edges[0])/indices[-1] if indices[-1] else BIT
    regular = all(abs(t-edges[0]-n*period) <= 2 for n, t in zip(indices, edges))
    error = (2 if regular else 150*NS) / max(1, indices[-1])
    lo = max(SECOND/1_522_500, period-error)
    hi = min(SECOND/1_477_500, period+error)
    need("rate", lo <= hi, f"bit period {period:.1f} ps", edges[0])
    # At exactly 40 chip clocks per bit, quantization of individual
    # crossings to ps must not turn the strict 7.5-bit limit into <=.
    if all(abs(t-edges[0]-n*BIT) <= 1 for n, t in zip(indices, edges)):
        hi = BIT
    need("sync", raw[:8] == [0]*7+[1], "expected KJKJKJKK", edges[0])
    plain, ones = [], 0
    for b in raw:
        if ones == 6:
            need("stuff", not b, "seven consecutive ones")
            ones = 0
        else:
            plain.append(b)
            ones = ones+1 if b else 0
    need("stuff", ones != 6, "missing final stuffed zero")
    need("nrzi", len(plain) >= 16 and not len(plain) % 8, f"{len(plain)} unstuffed bits")
    packet = bytes(sum(b << i for i, b in enumerate(plain[j:j+8]))
                   for j in range(8, len(plain), 8))
    pid = packet[0]
    need("pid", pid in (ACK, NAK, STALL, DATA0, DATA1), f"invalid response PID {pid:02x}")
    if pid in (DATA0, DATA1):
        need("nrzi", 3 <= len(packet) <= 11, f"DATA packet length {len(packet)}")
        need("crc", packet == data_packet(pid, packet[1:-2]), f"bad DATA CRC16 {packet.hex()}")
    else:
        need("nrzi", len(packet) == 1, "handshake has trailing data")
    return pid, packet[1:-2], lo, hi


def response(w, start, stop, need):
    times = sorted({t for p in LINES for t, _ in w.between(p, start, stop, "dut")})
    need("late", bool(times), "no response", start)
    states = [(t, tuple(w.at(p, t, "dut") for p in LINES)) for t in times]
    crossings = []
    last = J
    eop = None
    for i, (t, state) in enumerate(states):
        need("se1", state != (1, 1), "both outputs driven high", t)
        if state == FREE:
            need("release", i == len(states)-1, "drivers switched off mid-packet", t)
            break
        if Z in state:
            # Allow enable/disable skew at the two ends, not floating data bits.
            need("skew", i in (0, len(states)-2) and i+1 < len(states)
                 and states[i+1][0]-t <= 210*NS, "only one wire driven", t)
            continue
        if state == SE0:
            need("eop", i+1 < len(states), "unterminated SE0", t)
            after, level = states[i+1]
            width = after-t
            if width <= 210*NS:
                need("skew", level in (K, J) and level != last, "spurious SE0", t)
                continue
            need("skew", width >= 670*NS, f"SE0 during transition {width} ps", t)
            need("eop", eop is None and level == J and 1250*NS <= width <= 1500*NS,
                 f"EOP SE0 {width} ps, then {level}", t)
            eop = t, after
        elif eop is not None:
            need("eop", state == J, "expected J after SE0", t)
        elif state != last:
            if i and states[i-1][1] == SE0:
                t = (states[i-1][0]+t)//2
            crossings.append(t)
            last = state
    need("eop", bool(eop and crossings), "missing SOP or EOP")
    need("release", states[-1][1] == FREE and abs(times[-1]-eop[1]-BIT) <= 95*NS+1,
         f"EOP J to release {times[-1]-eop[1]} ps")
    pid, payload, lo, hi = decode(crossings, eop[0], need)
    delay = crossings[0]-start
    need("early", delay+1 >= 2*lo, f"response after {delay} ps", crossings[0])
    need("late", delay < 7.5*hi, f"response after {delay} ps", crossings[0])
    return pid, payload, eop[1], delay


def mouse_layout(descriptor):
    """HID 6.2.2. Decode item sizes, global stack, local usages and bit offsets."""
    g, stack, uses, collections = {}, [], [], []
    i = offset = 0
    fields = {}
    while i < len(descriptor):
        prefix = descriptor[i]
        i += 1
        if prefix == 0xfe:
            if i+2 > len(descriptor):
                return False
            i += 2+descriptor[i]
            continue
        size = (0, 1, 2, 4)[prefix & 3]
        if i+size > len(descriptor):
            return False
        key = prefix & 0xfc
        value = int.from_bytes(descriptor[i:i+size], "little",
                               signed=key == 0x14 or (key == 0x24 and g.get(0x14, 0) < 0))
        i += size
        if key == 0xa4:
            stack.append(g.copy())
        elif key == 0xb4:
            if not stack:
                return False
            g = stack.pop()
        elif key & 12 == 4:
            g[key] = value
        elif key in (0x08, 0x18, 0x28):
            usage = value if size == 4 else g.get(4, 0) << 16 | value
            if key == 0x28:
                if not uses or usage < uses[-1]:
                    return False
                uses.extend(range(uses[-1]+1, min(usage+1, uses[-1]+25)))
            else:
                uses.append(usage)
        elif key & 12 == 0:
            if key == 0xa0:
                collections.append((value, uses[0] if uses else None))
            elif key == 0xc0:
                if not collections:
                    return False
                collections.pop()
            elif key == 0x80:
                width, count = g.get(0x74, 0), g.get(0x94, 0)
                if not width or not count or offset+width*count > 24 or 0x84 in g:
                    return False
                for j in range(count):
                    if value & 3 == 2 and uses and (1, 0x10002) in collections:
                        fields[offset] = (uses[min(j, len(uses)-1)], width, bool(value & 4),
                                          g.get(0x14, 0), g.get(0x24, 0))
                    offset += width
            uses.clear()
    if i != len(descriptor) or collections or offset != 24 or not {0, 8, 16} <= fields.keys():
        return False
    button = fields[0]
    return (button[:3] == (0x90001, 1, False) and button[3] <= 0 and button[4] >= 1
            and all(fields[pos][:3] == (usage, 8, True)
                    and -128 <= fields[pos][3] <= -4 and 4 <= fields[pos][4] <= 127
                    for pos, usage in ((8, 0x10030), (16, 0x10031))))


class Host:
    def __init__(self, s, c):
        self.s, self.c = s, c
        self.report = Report(IDS, s.wave, "quiet")
        self.address = self.cursor = self.worst = 0
        self.bit = BIT * 1_000_000 / (1_000_000 + c.ppm)
        self.frame = min(MS+500*NS, max(MS-500*NS, round(1500*self.bit)))
        self.context = "attach"
        self.toggle = DATA0

    def need(self, key, ok, reason, t=None):
        self.report.check(key, ok, self.s.now if t is None else t,
                          f"{self.context}: {reason} ({RULES[key]})")
        if not ok:
            raise Violation

    def silent(self, key="quiet"):
        w, end = self.s.wave, self.s.now
        for p in LINES:
            for t, v in w.between(p, self.cursor, end+1, "dut"):
                self.need(key, v == Z, f"unexpected drive on {p}", t)
        self.need(key, all(w.at(p, end, "dut") == Z for p in LINES), "bus not released")
        self.cursor = end+1

    def drive(self, state):
        for p, level in zip(LINES, state):
            self.s.drive("peer", p, level)

    def reset(self):
        self.context = "bus reset"
        self.drive(SE0)
        yield 10*MS  # §7.1.7.5 external hub port
        self.drive(FREE)
        self.silent("reset")
        self.address = 0
        self.next_frame = self.s.now + self.frame
        yield from self.wait(10*MS)
        self.silent("keep")

    def wait(self, duration):
        """Reserve space for a complete transaction before the next frame."""
        target = self.s.now + duration
        while target + 160_000*NS >= self.next_frame:
            yield self.next_frame-self.s.now
            self.silent()
            self.drive(SE0)
            yield round(2*self.bit)
            self.drive(J)
            yield round(self.bit)
            self.drive(FREE)
            yield round(15*self.bit)
            self.silent("keep")
            self.next_frame += self.frame
        if target > self.s.now:
            yield target-self.s.now

    def send(self, packet, fault=""):
        # The hub-to-device link sees no PRE or SOF.
        elapsed = 0
        stream = list(encoded(packet, fault))
        transient = self.c.transition_se0
        if not 0 <= transient <= 210*NS:
            raise ValueError("outside USB 2.0 §7.1.4.1 TLST")
        for i, at in host_edges(stream, self.bit, self.c.jitter):
            if at > elapsed:
                yield at-elapsed-transient//2
                if transient:
                    # Experiment: model the two single-ended thresholds
                    # symmetrically about an unchanged differential crossing.
                    self.drive(SE0)
                    yield transient
            self.drive(stream[i])
            elapsed = at + (transient-transient//2 if i else 0)
        # §§7.1.9.1 and 7.1.14.1. A hub can delay the EOP by up to
        # 200 ns. Do not extend a run already six cells long.
        if not 0 <= self.c.eop_delay <= 200*NS:
            raise ValueError("outside USB 2.0 Table 7-11 TLEOPD")
        extra = self.c.eop_delay if len(stream)-i < 6 else 0
        yield round(len(stream)*self.bit)-round(i*self.bit)-(elapsed-at)+extra
        self.drive(SE0)
        # §7.1.13.2.1: after hub propagation a receiver must accept 670 ns.
        yield 670*NS if self.c.kind == "fast" else round(2*self.bit)
        self.drive(J)
        self.end = self.s.now
        yield round(self.bit)
        self.drive(FREE)
        self.silent()

    def receive(self):
        s = self.s
        # Stop polling soon enough to ACK from the observed SE0-to-J edge.
        active = False
        for i in range(256):
            if any(s.wave.at(p, s.now, "dut") != Z for p in LINES):
                active = True
            elif active or i >= 24:
                break
            yield round(BIT/2)
        if self.c.ppm:
            self.need("clock", active, f"no reply at {self.c.ppm} ppm with jitter")
        pid, data, end, gap = response(s.wave, self.end, s.now+1, self.need)
        self.worst = max(self.worst, gap)
        self.cursor = s.now+1
        self.end = end
        return pid, data

    def gap(self):
        # §7.1.18.1, SE0-to-J to the following J-to-K at the host.
        gap = {"fast": 2, "slow": 7.5}.get(self.c.kind, 4)
        yield self.end + round(gap*self.bit) - self.s.now

    def transaction(self, pid, packet=None, ep=0, *, address=None, fault="", quiet=None):
        yield from self.wait(round(16*self.bit))
        addr = self.address if address is None else address
        on_data = packet is not None and fault in ("bad_crc16", "bad_stuff")
        yield from self.send(token(pid, addr, ep), "" if on_data else fault)
        if packet is not None:
            yield from self.gap()
            yield from self.send(packet, fault if on_data else "")
        if quiet:
            yield round(24*BIT)
            self.silent(quiet)
            return
        return (yield from self.receive())

    def acknowledge(self, corrupt=False):
        yield from self.gap()
        yield from self.send(bytes([ACK]), "bad_pid" if corrupt else "")

    def stage(self, status=False, out=False):
        # §§9.2.6.3-5: NAK is legal flow control outside SETUP. Retry across
        # frames, including the last poll covering the processing deadline.
        until = self.s.now + (50 if status else 500)*MS
        while True:
            if out:
                result = yield from self.transaction(OUT, data_packet(DATA1, b""))
            else:
                result = yield from self.transaction(IN)
            if result[0] != NAK:
                return result
            self.need("control", self.s.now <= until, "control NAK timeout")
            yield from self.wait(self.frame)

    def control(self, bm, request, value=0, index=0, length=0, *, optional=False,
                reject=False, retry=False):
        self.context = f"EP0 {bm:02x}/{request:02x} value={value:04x} index={index} len={length}"
        body = pack("<BBHHH", bm, request, value, index, length)
        pid, _ = yield from self.transaction(SETUP, data_packet(DATA0, body))
        self.need("setup", pid == ACK, f"SETUP got {pid:02x}")
        result, toggle = b"", DATA1
        while len(result) < length:
            packet = yield from self.stage()
            pid, data = packet
            if pid == STALL and (optional or reject):
                self.need("stall", True, "")
                return None
            if retry:
                again = yield from self.stage()
                self.need("retry", packet == again, "EP0 changed unacknowledged packet")
                retry = False
            self.need("control", pid == toggle and len(result)+len(data) <= length,
                      f"expected {toggle:02x}, got {pid:02x} {data.hex()}")
            yield from self.acknowledge()
            result += data
            toggle = DATA0 if toggle == DATA1 else DATA1
            if len(data) < 8:
                break
        pid, data = yield from self.stage(status=True, out=bool(length))
        if pid == STALL and (reject or optional):
            self.need("stall", True, "")
            return None
        self.need("stall" if reject else "control", not reject and not data
                  and pid == (ACK if length else DATA1), f"status {pid:02x} {data.hex()}")
        if not length:
            yield from self.acknowledge()
        return result

    def descriptors(self, first):
        # Two successive stuffed zeros put paired crossings fourteen bits apart.
        length = 0xffff if self.c.jitter else 64
        d = yield from self.control(0x80, 6, 0x100, length=length, retry=self.c.kind == "errors")
        self.need("device", len(d) == 18 and d[:8] == first and d[:2] == b"\x12\x01"
                  and d[4:8] == b"\0\0\0\x08" and d[8:12] == b"\x09\x12\x01\0"
                  and d[16] == 0 and d[17] and 0x100 <= le(d, 2) <= 0x2ff
                  and all(x % 16 < 10 and x >> 4 < 10 for x in d[2:4]+d[12:14]),
                  f"device descriptor {d.hex()}")
        header = yield from self.control(0x80, 6, 0x200, length=9)
        self.need("configuration", len(header) == 9 and header[:2] == b"\x09\x02"
                  and header[4] == 1 and header[5] and header[7] & 0x9f == 0x80
                  and header[8] <= 250 and le(header, 2) >= 34, f"config header {header.hex()}")
        self.configuration = header[5]
        tree = yield from self.control(0x80, 6, 0x200, length=max(255, le(header, 2)))
        self.need("configuration", tree[:9] == header and len(tree) == le(header, 2),
                  "inconsistent configuration length or header")
        items = []
        pos = 9
        while pos < len(tree):
            n = tree[pos]
            self.need("configuration", n >= 2 and pos+n <= len(tree), f"item length at {pos}")
            items.append(tree[pos:pos+n])
            pos += n
        self.need("configuration", items and items[0][:8] == bytes([9, 4, 0, 0, 1, 3, 1, 2]),
                  "expected one HID boot mouse interface")
        primary = []
        for item in items[1:]:
            if item[1] == 4:
                self.need("configuration", len(item) == 9 and item[2] == 0 and item[3],
                          "unexpected interface")
                break
            if item[1] in (0x21, 5):
                primary.append(item)
        self.need("hid", len(primary) == 2 and primary[0][1] == 0x21 and primary[1][1] == 5,
                  "missing or misplaced HID/endpoint descriptor")
        hid, ep = primary
        self.need("hid", len(hid) >= 9 and len(hid) == 6+hid[5]*3 and le(hid, 2) == 0x111
                  and hid[6] == 0x22 and le(hid, 7), f"HID descriptor {hid.hex()}")
        self.need("endpoint", len(ep) == 7 and 0x81 <= ep[2] <= 0x8f and ep[3] == 3
                  and 3 <= le(ep, 4) <= 8 and ep[6] == 10, f"endpoint {ep.hex()}")
        self.ep = ep[2] & 15
        yield from self.control(0, 9, self.configuration)
        copy = yield from self.control(0x81, 6, 0x2100, length=len(hid))
        self.need("hid", copy == hid, "HID descriptor differs from configuration")
        layout = yield from self.control(0x81, 6, 0x2200, length=max(255, le(hid, 7)))
        self.need("layout", len(layout) == le(hid, 7) and mouse_layout(layout),
                  f"report descriptor {layout.hex()}")
        if self.c.kind == "enumeration":
            indices = set(d[14:16]+header[6:7]+items[0][8:9]) - {0}
            if indices:
                langs = yield from self.control(0x80, 6, 0x300, length=255)
                self.need("device", len(langs) >= 4 and langs[:2] == bytes([len(langs), 3])
                          and len(langs) % 2 == 0, "missing LANGID")
                for index in sorted(indices):
                    string = yield from self.control(0x80, 6, 0x300+index, le(langs, 2), 255)
                    self.need("device", len(string) >= 2 and string[:2] == bytes([len(string), 3])
                              and len(string) % 2 == 0, f"bad string {index}")

    def standard(self):
        for bm, req, index, allowed in (
                (0x80, 8, 0, [bytes([self.configuration])]), (0x81, 10, 0, [b"\0"]),
                (0x80, 0, 0, [b"\0\0", b"\x01\0"]), (0x81, 0, 0, [b"\0\0"]),
                (0x82, 0, 0x80+self.ep, [b"\0\0"])):
            data = yield from self.control(bm, req, index=index, length=len(allowed[0]))
            self.need("standard", data in allowed, f"unexpected reply {data.hex()}")
        # §§9.4.10 and 9.4.5 allow STALL for a lone setting and for commanded halt.
        yield from self.control(1, 11, optional=True)
        endpoint = 0x80 + self.ep
        halted = yield from self.control(2, 3, index=endpoint, optional=True)
        if halted is not None:
            data = yield from self.control(0x82, 0, index=endpoint, length=2)
            pid, _ = yield from self.transaction(IN, ep=self.ep)
            self.need("standard", data == b"\x01\0" and pid == STALL, "halt not effective")
        yield from self.control(2, 1, index=endpoint)
        data = yield from self.control(0x82, 0, index=endpoint, length=2)
        self.need("standard", data == b"\0\0", "halt did not clear")
        yield from self.control(0x80, 0x7f, length=1, reject=True)
        yield from self.control(0, 9, 0)
        data = yield from self.control(0x80, 8, length=1)
        self.need("standard", data == b"\0", "did not unconfigure")
        yield from self.transaction(IN, ep=self.ep, quiet="other")
        yield from self.control(0, 9, self.configuration)
        old = self.address
        yield from self.reset()
        yield from self.transaction(IN, address=old, ep=self.ep, quiet="reset")
        d = yield from self.control(0x80, 6, 0x100, length=8)
        self.need("reset", d[:2] == b"\x12\x01", "EP0 did not return to address 0")

    def hid(self):
        for protocol in (None, 0, 1):
            if protocol is not None:
                yield from self.control(0x21, 11, protocol)
            active = yield from self.control(0xa1, 3, length=1)
            self.need("protocol", active == bytes([int(protocol != 0)]), f"protocol {active.hex()}")
            button = int(protocol == 0)
            self.s.drive("peer", "button", button)
            yield from self.wait(10*self.frame)
            data = yield from self.control(0xa1, 1, 0x100, length=3)
            self.need("get_report", data == bytes([button, 0, 0]), f"GET_REPORT {data.hex()}")
        # Appendix G permits STALL for either idle request on a boot mouse.
        for value in (11, 0):
            ok = yield from self.control(0x21, 10, value << 8, optional=True)
            rate = yield from self.control(0xa1, 2, length=1, optional=True)
            self.need("idle", rate is None or len(rate) == 1 and
                      (ok is None or rate[0] == value), f"GET_IDLE {rate!r}")
        yield from self.control(0x21, 0x7f, reject=True)
        pid, _ = yield from self.transaction(IN)
        self.need("stall", pid == STALL, "protocol stall cleared before new SETUP")
        data = yield from self.control(0xa1, 3, length=1)
        self.need("stall", data == b"\x01", "did not recover on new SETUP")

    def errors(self):
        self.context = "foreign traffic"
        body = data_packet(DATA0, pack("<BBHHH", 0x80, 6, 0x100, 0, 0xffff))
        yield from self.transaction(IN, ep=self.ep, address=self.address ^ 64, quiet="other")
        yield from self.transaction(SETUP, body, address=self.address ^ 1, quiet="other")
        yield from self.transaction(IN, ep=self.ep % 15 + 1, quiet="other")
        yield from self.transaction(SETUP, body, ep=self.ep, quiet="other")
        for fault, setup in (("bad_crc5", False), ("bad_pid", False), ("short", False),
                             ("bad_crc16", True), ("bad_stuff", True), ("bad_stuff", False)):
            self.context = fault
            if setup:
                yield from self.transaction(SETUP, body, fault=fault, quiet=fault)
            else:
                yield from self.transaction(IN, ep=self.ep, fault=fault, quiet=fault)
            data = yield from self.control(0x80, 8, length=1)
            self.need(fault, data == bytes([self.configuration]), "failed to recover")

    def poll(self, mask, expected, *, ack=True, retry=False):
        self.context = f"interrupt IN ep={self.ep} ui={mask << 2:02x}"
        for i, pin in enumerate(INPUTS):
            self.s.drive("peer", pin, mask >> i & 1)
        yield from self.wait(10*self.frame)
        pid, report = yield from self.transaction(IN, ep=self.ep)
        if expected is None:
            self.need("nak", pid == NAK, f"unchanged input got {pid:02x}")
            return
        if retry:
            self.need("retry", (pid, report) == (self.toggle, expected),
                      f"retransmission changed {pid:02x} {report.hex()}")
        self.need("toggle", pid == self.toggle, f"expected {self.toggle:02x}, got {pid:02x}")
        self.need("mouse", report == expected, f"{report.hex()} != {expected.hex()}")
        if ack:
            yield from self.acknowledge(ack == "corrupt")
            if ack is True:
                self.toggle = DATA1 if self.toggle == DATA0 else DATA0

    def mouse(self):
        yield from self.poll(0, None)
        yield from self.poll(1, b"\0\x04\0")
        if self.c.kind != "mouse":
            return
        yield from self.control(0x21, 11, 0)
        yield from self.poll(2, b"\0\xfc\0")
        yield from self.poll(4, b"\0\0\x04")
        yield from self.poll(8, b"\0\0\xfc")
        yield from self.poll(16, b"\x01\0\0")
        yield from self.poll(16, None)
        yield from self.poll(0, b"\0\0\0")
        movement = b"\x01\x04\xfc"
        yield from self.poll(25, movement, ack=False)
        yield from self.poll(22, movement, ack="corrupt", retry=True)
        yield from self.poll(22, movement, retry=True)
        yield from self.poll(22, b"\x01\xfc\x04")
        yield from self.poll(22, b"\x01\xfc\x04")
        yield from self.poll(0, b"\0\0\0")
        yield from self.poll(0, None)
        # §9.4.5 CLEAR_FEATURE resets the toggle even on a running endpoint.
        yield from self.poll(1, b"\0\x04\0")
        yield from self.control(2, 1, index=0x80+self.ep)
        self.toggle = DATA0
        yield from self.poll(1, b"\0\x04\0")

    def run(self):
        s = self.s
        try:
            for pin in INPUTS:
                s.drive("peer", pin, 0)
            self.need("attach", s.read("pull") == 0, "pull-up already enabled at reset")
            yield "pull", 1, 100*MS
            self.need("attach", s.read("pull") == 1 and 0 < s.now < 100*MS,
                      "missing or late D- pull-up")
            yield 100*MS+s.phase(self.c)
            self.silent()
            self.need("attach", (s.read("dp"), s.read("dm")) == J, "not low-speed idle")
            yield from self.reset()
            first = yield from self.control(0x80, 6, 0x100, length=8)
            self.need("device", len(first) == 8 and first[7] == 8, "EP0 first eight bytes")
            # Address 127 forces an interior stuffed bit in every IN token.
            address = 127 if self.c.kind == "errors" else 95
            yield from self.control(0, 5, address)
            yield from self.wait(2*MS)
            self.address = address
            yield from self.transaction(IN, address=0, quiet="address")
            value = yield from self.control(0x80, 8, length=1)
            self.need("address", value == b"\0", "expected unconfigured at new address")
            yield from self.descriptors(first)
            if self.c.kind == "enumeration":
                yield from self.standard()
            elif self.c.kind == "hid":
                yield from self.hid()
            elif self.c.kind == "errors":
                yield from self.errors()
            else:
                yield from self.mouse()
            yield from self.wait(2*MS)
            self.silent()
        except Violation:
            pass
        finally:
            s.finished = True


def peer(s, c):
    s.finished = False
    host = Host(s, c)
    s.start(host.run())
    return host


def check(w, c):
    if not w.lines:
        return Report(IDS, w, "quiet")
    replay = bus(c)
    for p in (*LINES, "pull"):
        for t, v in w.events(p, "dut"):
            replay.after(t, replay.drive, "dut", p, v)
    host = peer(replay, c)
    replay.run(w.end)
    r = host.report
    r.worst_ps = host.worst
    pull = w.events("pull")
    if len(pull) > 2:
        r.check("attach", False, pull[2][0], "D- pull-up removed after attach")
    for key, events in w.lines.items():
        for t, v in events:
            if v == X:
                r.check("quiet", False, t, f"conflict on {key}")
    if not r.failures():
        r.check("control", replay.finished, w.end, "trace ended before host completed")
        for pin in (*LINES, "pull", *INPUTS):
            r.check("quiet", w.events(pin) == replay.wave.events(pin), w.end,
                    f"inconsistent trace on {pin}")
        for pin in LINES:
            r.check("quiet", not w.between(pin, host.cursor, w.end+1, "dut"), w.end,
                    f"unexpected trailing drive on {pin}")
    return r
