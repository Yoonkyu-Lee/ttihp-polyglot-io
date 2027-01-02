"""Pin-only half-duplex 10BASE-T peer. RD is the comparator output at the MDI.

Input times are in ps. No assumptions about firmware buffers, internal CRC
state, or execution latency. A finite recording window is not an RFC deadline.
"""
from binascii import crc32
from dataclasses import dataclass, replace
from math import ceil, floor
from random import Random
from struct import pack

import check_ethernet as tx
from pins import NS, Report, Wave

MAC = bytes.fromhex("020000000001")
IP = bytes((192, 168, 1, 50))
GO = 10_000*NS
MS, BIT = tx.MS, tx.BIT
# Measurement in the Jane Street protocol emulator competition FAQ. This
# is one board, not a tolerance guaranteed for every oscillator.
CHIP_HZ = 60_000_000 + 60*92
NO_CSMA = "미지원(규격 4.2.3.2.4-5)"
RX_JITTER = 13_500  # 14.3.1.3.1, at RD. 7.5.2.2 tests DI, not RD.
START = 20_000*NS
COLLIDE = 120*BIT
RECOVER = 2*MS

# IEEE 802.3-2012 unless specified. Host checksum rejection for ICMP is
# a project choice: RFC 792 defines the checksum, not a host discard MUST.
IGNORE = {
    "bad_fcs": "802.3 4.2.4.1.2-3",
    "arp_fcs": "802.3 4.2.4.1.2-3",
    "other_mac": "802.3 4.2.4.1.1 (normal address filtering)",
    "other_ip": "RFC 1122 3.2.1.3",
    "other_arp": "RFC 826 Packet Reception",
    "bad_ip": "RFC 1122 3.2.1.2",
    "bad_version": "RFC 1122 3.2.1.1",
    "short": "802.3 4.2.4.2.2 collision fragment",
    "bad_icmp": "project valid requests only, RFC 792 Echo Checksum",
    "unknown_icmp": "RFC 1122 3.2.2",
    "unknown_ip": "project silence, RFC 1122 3.2.2.1 recommends Protocol Unreachable",
    "unknown_type": "project ARP and IP only, RFC 894 Frame Format",
}
PHYSICAL = {"both", "skew", "preamble", "sfd", "rate", "jitter", "manchester",
            "tp_idl", "length", "fcs", "ifg"}
ARP = {"arp_type", "arp_opcode", "arp_sender", "arp_target"}
ECHO = {"ip_header", "ip_address", "ip_sum", "icmp_header", "icmp_sum", "identity", "payload"}
RULES = {**{k: tx.RULES[k] for k in PHYSICAL}, **IGNORE,
         "stimulus": "project RD comparator, 7.3.1.1, 14.2.1.1, 14.3.1.3.1",
         "quiet": "project one reply, 14.2.1.1",
         "reply": "RFC 826 Packet Reception, RFC 1122 3.2.2.6",
         "mac": "3.2.3-6, RFC 826 Packet Reception, RFC 894 Frame Format",
         "ip_header": "RFC 791 3.1, RFC 894 Frame Format",
         "ip_address": "RFC 1122 3.2.2.6",
         "ip_sum": "RFC 791 3.1",
         "icmp_header": "RFC 792 Echo Type and Code",
         "icmp_sum": "RFC 792 Echo Checksum",
         "identity": "RFC 792 Echo Identifier and Sequence Number",
         "payload": "RFC 1122 3.2.2.6",
         "recovery": "project recovery after overlap, 4.2.3.2.4-5 observed only",
         **{k: "RFC 826 Packet format, Packet Reception" for k in ARP}}
IDS = tuple(RULES)


@dataclass(frozen=True)
class Config:
    name: str = "ethernet.rx.low.arp"
    kinds: tuple = ("arp",)
    size: int = 32
    idle: int = 0
    ppm: int = 0
    jitter: int = 0
    lost: int = 0
    broken_first: bool = False
    hold: float = 3
    seed: int = 41
    phase: int = 0
    phase_span: int = 0
    grade: str = "ethernet"
    window: int = 2*MS
    chip_hz: int = CHIP_HZ

    @property
    def collision(self):
        return self.kinds[0] == "overlap"

    @property
    def bit(self):
        return BIT*1_000_000/(1_000_000+self.ppm)


def scenes():
    for idle, label in enumerate(("low", "high")):
        base = Config(idle=idle, phase=idle*9357)
        def case(name, *kinds, **kwargs):
            return replace(base, name=f"ethernet.rx.{label}.{name}", kinds=kinds, **kwargs)
        yield case("arp", "arp")
        for size in (32, 56, 4, 33):
            yield case(f"echo{size}", "echo", size=size)
        for kind in IGNORE:
            yield case(kind, kind)
        # 14.2.1.1: up to two lost bits plus one invalid bit at the
        # transmitter. Do not also subtract the MAU's RD-to-DI loss.
        for ppm in (-100, 100):
            edge = "slow" if ppm < 0 else "fast"
            yield case(edge, "echo", size=56, ppm=ppm, jitter=RX_JITTER,
                       lost=2, broken_first=True, hold=2.5 if ppm < 0 else 4.5)
        yield case("partial", "arp", lost=1, broken_first=True, jitter=RX_JITTER)
        # A foreign first DA leaves no local reply racing the next SOP.
        yield case("consecutive", "other_mac", "echo", size=33)
        yield case("recovery", "overlap", "arp")


def exercised(c):
    required = {"stimulus", "quiet"}
    if c.collision:
        required.add("recovery")
    for kind in c.kinds:
        if kind in IGNORE:
            required.add(kind)
        elif kind != "overlap":
            required.update(PHYSICAL, {"reply", "mac"}, ARP if kind == "arp" else ECHO)
    return required


def checksum(data):
    if len(data) % 2:
        data += b"\0"
    s = sum(int.from_bytes(data[i:i+2], "big") for i in range(0, len(data), 2))
    while s > 65535:
        s = (s & 65535)+(s >> 16)
    return pack("!H", s ^ 65535)


def packet(kind, size, seed):
    """Corrupt only the intended layer. Lower-layer checksums stay valid."""
    rng = Random(seed)
    src = b"\x02"+rng.randbytes(5)
    ip = IP[:3]+bytes([rng.randrange(64, 240)])
    foreign = IP[:3]+b"\x34"
    if kind in ("arp", "other_arp", "arp_fcs"):
        arp = bytes.fromhex("0001080006040001")+src+ip
        arp += (b"\xff" if seed & 1 else b"\0")*6+(foreign if kind == "other_arp" else IP)
        raw = b"\xff"*6+src+b"\x08\x06"+arp
    else:
        dst = MAC[:-1]+b"\x02" if kind == "other_mac" else MAC
        data = rng.randbytes(size)
        head = bytes([253 if kind == "unknown_icmp" else 8, 0])
        rest = rng.randbytes(4)+data
        ck = checksum(head+b"\0\0"+rest)
        icmp = head+bytes([ck[0] ^ (kind == "bad_icmp"), ck[1]])+rest
        header = pack("!BBHHHBB", 0x65 if kind == "bad_version" else 0x45, 0,
                      20+len(icmp), rng.randrange(65536), 0x4000, 61, 253 if kind == "unknown_ip" else 1)
        addresses = ip+(foreign if kind == "other_ip" else IP)
        ck = checksum(header+b"\0\0"+addresses)
        typ = b"\x88\xb5" if kind == "unknown_type" else b"\x08\0"
        raw = dst+src+typ+header+bytes([ck[0] ^ (kind == "bad_ip"), ck[1]])+addresses+icmp
    raw = raw.ljust(60, b"\0")
    fcs = crc32(raw) ^ (kind in ("bad_fcs", "arp_fcs"))
    return (raw+pack("<I", fcs))[:38 if kind == "short" else None]


@dataclass
class Incoming:
    kind: str
    start: int
    end: int
    frame: bytes
    events: list


def encode(c, kind, i, start):
    seed = c.seed+997*i
    frame = packet(kind, c.size, seed)
    raw = b"\x55"*7+b"\xd5"+frame
    rng = Random(seed+901)
    events = []
    last = c.idle
    bit = c.bit
    crossings = 0
    count = 8*len(raw)-c.lost
    for j in range(count):
        k = j+c.lost
        b = (raw[k//8] >> (k % 8)) & 1
        # The first corrupted symbol has no center crossing.
        for side in (0, 1):
            level = 1-b if not side or (not j and c.broken_first) else b
            if level == last:
                continue
            delta = 0
            if c.jitter and (j or side):
                # Include both polarities of the limiting excursion as
                # well as independent intermediate offsets on this packet.
                delta = (c.jitter, -c.jitter, -c.jitter, c.jitter)[crossings % 16] if (
                    crossings % 16 < 4) else rng.randint(-c.jitter, c.jitter)
            nominal = (j+side/2)*bit
            at = round(nominal)+delta
            if c.jitter:
                at = min(floor(nominal+c.jitter), max(ceil(nominal-c.jitter), at))
            events.append((start+at, level))
            last = level
            crossings += 1
    end = start+round(count*bit)
    if not last:
        events.append((end, 1))
    if not c.idle:
        events.append((events[-1][0]+round(c.hold*bit), 0))
    return Incoming(kind, start, end, frame, events)


def plan(c, overlap=None):
    t = START+c.phase if overlap is None else overlap+COLLIDE
    result = []
    for i, kind in enumerate(c.kinds):
        item = encode(c, kind, i, t)
        result.append(item)
        t = item.end+(RECOVER if kind == "overlap" else round(96*c.bit))
    return result


def first_edge(c):
    return GO if c.collision else plan(c)[0].events[0][0]-c.phase


def peer(s, c):
    s.drive("peer", "rd", c.idle)
    s.drive("peer", "go", 0)

    def send(overlap=None):
        for req in plan(c, overlap):
            for t, level in req.events:
                s.after(t-s.now, s.drive, "peer", "rd", level)

    if not c.collision:
        send()
        return

    def transmitting(level):
        if level == 1 and s.now >= GO+c.phase:
            s.listeners["tdm"].remove(transmitting)
            send(s.now)

    s.listen("tdm", transmitting)
    s.after(GO+c.phase, s.drive, "peer", "go", 1)
    s.after(GO+c.phase+4_000*NS, s.drive, "peer", "go", 0)


def horizon(c):
    if c.collision:
        return c.phase+RECOVER+2*c.window+2*MS
    return plan(c)[-1].end+c.window


def verify(frame, req, need):
    start = tx.mac_frame(frame, need)
    src = req.frame[6:12]
    arp = req.kind == "arp"
    typ = b"\x08\x06" if arp else b"\x08\0"
    need("mac", frame[:12] == src+MAC and frame[start-2:start] == typ,
         f"wrong destination, source or type {frame[:start].hex()}")
    body = frame[start:-4]
    if arp:
        need("arp_type", len(frame) == 64 and body[:6] == bytes.fromhex("000108000604"),
             "expected Ethernet/IPv4 ARP, hardware/protocol lengths 6/4")
        need("arp_opcode", body[6:8] == b"\0\x02", "expected ARP reply")
        need("arp_sender", body[8:18] == MAC+IP, "wrong ARP sender")
        need("arp_target", body[18:28] == req.frame[22:32], "wrong ARP target")
        return
    need("ip_header", len(body) >= 20, "truncated IPv4 header")
    h, total = (body[0] & 15)*4, tx.word(body, 2)
    need("ip_header", body[0] >> 4 == 4 and 20 <= h <= total-8
         and total <= len(body) <= max(46, total) and body[8] and body[9] == 1
         and not tx.word(body, 6) & 0xbfff, "invalid IPv4 header, length or fragment")
    need("ip_address", body[12:20] == IP+req.frame[26:30], "wrong IPv4 reply addresses")
    need("ip_sum", tx.valid_sum(body[:h]), "invalid IPv4 checksum")
    message = body[h:total]
    need("icmp_header", message[:2] == b"\0\0", "expected Echo Reply type 0, code 0")
    need("icmp_sum", tx.valid_sum(message), "invalid ICMP checksum")
    need("identity", message[4:8] == req.frame[38:42], "changed identifier or sequence")
    need("payload", message[8:] == req.frame[42:14+tx.word(req.frame, 16)],
         "echo data changed, truncated or includes padding")


def collision_observation(records, incoming):
    """Only pin evidence of a jam-sized fragment and a valid UDP retry.

    CI, jam contents and random backoff state are not exposed. Do not
    infer CSMA/CD conformance from this observation (4.2.3.2.4-5).
    """
    event, recovery = incoming
    jam = retry = overlap = False
    def require(key, ok, why):
        if not ok:
            raise tx.Violation
    for start, _, edges, stop in records:
        if not edges or stop is None or start >= recovery.start:
            continue
        if start < event.start < stop:
            overlap = True
            # Collision detection may lag by 9 BT (14.2.1.4). The last
            # CD1 can rise half a bit before the last jam bit ends.
            tail = edges[-1][0]-event.start
            jam = 31*BIT <= tail <= 42*BIT
        elif start >= event.end:
            try:
                tx.decode(start, edges, stop, require)
                retry = True
            except tx.Violation:
                pass
    return overlap, dict(jam=jam, retry=retry,
                         status="jam/retry 관측" if jam and retry else NO_CSMA)


def check(w, c):
    r = Report(IDS, w, "quiet")
    r.skew_ps = r.worst_ps = 0
    r.collision = None
    if not w.lines:
        return r

    def need(key, ok, reason):
        r.check(key, ok, start, f"{reason} ({RULES[key]})")
        if not ok:
            raise tx.Violation

    go = [(0, 0)]
    anchor = None
    if c.collision:
        go += [(GO+c.phase, 1), (GO+c.phase+4000*NS, 0)]
        anchor = next((t for t in w.edges("tdm", 1) if t >= go[1][0]), None)
        r.check("recovery", anchor is not None, GO+c.phase, "no transmission to overlap")
        if anchor is None:
            return r
    incoming = plan(c, anchor)
    req = incoming[-1]
    rd = [(0, c.idle)]+[edge for item in incoming for edge in item.events]
    r.check("stimulus", w.events("rd") == rd and w.events("go") == go and w.end >= req.end+c.window,
            w.end, "missing or changed RD, go or observation tail")
    if c.collision:
        # Discard only the collision observation interval. Recheck the
        # recovery exchange including normal pin-state and skew checks.
        probe = Report(IDS, w, "quiet")
        probe.skew_ps = 0
        overlap, r.collision = collision_observation(list(tx.bursts(w, probe)), incoming)
        r.check("recovery", overlap, incoming[0].start, "RD did not overlap active TD")
        tail = Wave()
        for p in tx.LINES:
            tail.put(p, req.start, w.at(p, req.start))
            for t, v in w.between(p, req.start+1, w.end+1):
                tail.put(p, t, v)
        tail.end = w.end
        w = tail
    begin = req.start if c.collision else 0
    r.check("quiet", all(w.at(p, begin) == 0 for p in tx.LINES), begin, "expected idle TD")
    frames = []
    last = None
    for start, initial, edges, stop in tx.bursts(w, r):
        # A normal link pulse is not a reply. It must follow silence.
        if (not edges and initial and stop is not None and
                1.2*tx.FAST-1 <= stop-start <= 2.6*tx.SLOW+1 and
                (last is None or start-last >= 8*MS)):
            last = stop
            continue
        if req.kind not in IGNORE:
            r.check("quiet", start >= req.end and not frames, start, "unsolicited TD activity")
        frames.append((start, edges, stop))
        last = stop
    for item in incoming:
        if item.kind in IGNORE:
            bad = next((t for t, _, _ in frames if t < req.end or item is req), None)
            r.check(item.kind, bad is None, bad if bad is not None else w.end,
                    f"answered {item.kind} ({IGNORE[item.kind]})")
    if req.kind in IGNORE:
        return r
    r.check("reply", len(frames) == 1, w.end, f"expected one reply, observed {len(frames)} in capture")
    for start, edges, stop in frames:
        delay = start-req.end
        try:
            need("ifg", delay >= 192*tx.FAST-2*tx.JITTER-2,
                 f"premature transmission, gap from last RD FCS {delay} ps")
            need("tp_idl", stop is not None, "unfinished TD packet")
            tx.decode(start, edges, stop, need, lambda frame, check: verify(frame, req, check))
            r.worst_ps = max(r.worst_ps, delay)
        except tx.Violation:
            pass
    if c.collision:
        r.check("recovery", bool(r.worst_ps), w.end, "no valid ARP reply after overlap")
    return r


def measure_pair(w, c):
    """Two valid Echo requests, 96 BT apart. Buffer depth is not a gate."""
    requests = plan(c)
    if (w.events("rd") != [(0, c.idle)]+[edge for q in requests for edge in q.events]
            or w.end < requests[-1].end+c.window):
        raise ValueError("incomplete two-request stimulus")
    r = Report(IDS, w, "quiet")
    r.skew_ps = 0
    answered = set()
    worst = invalid = 0
    busy_until = requests[-1].end
    overlap = jam = retry = False

    def require(key, ok, reason):
        if not ok:
            raise tx.Violation

    for start, _, edges, stop in tx.bursts(w, r):
        if not edges:
            continue
        second = requests[1]
        if start < second.end and (stop is None or stop > second.start):
            overlap = True
            tail = edges[-1][0]-max(second.start, start)
            jam |= 31*BIT <= tail <= 42*BIT
            continue
        if stop is None or start-busy_until < 192*tx.FAST-2*tx.JITTER-2:
            invalid += 1
            continue
        for i, req in enumerate(requests):
            if i in answered or start < req.end:
                continue
            try:
                _, busy_until = tx.decode(start, edges, stop, require,
                                          lambda frame, check: verify(frame, req, check))
            except tx.Violation:
                continue
            answered.add(i)
            retry |= overlap and i == 0
            worst = max(worst, start-req.end)
            break
        else:
            invalid += 1
    return dict(replies=len(answered), invalid=invalid+bool(r.failures()), overlap=overlap,
                unsupported=overlap and not (jam and retry), worst_ps=worst)
