"""10BASE-T transmit oracle. Only resolved digital pins and times in ps.

IEEE Std 802.3-2012, clauses 3, 4, 7, 14. Fixed speed, no auto-negotiation.
The positive and negative pin codes stand for active drive, 00 for silence.
No voltage, slew, transformer, termination or twisted-pair model is inferred.
"""
from binascii import crc32
from dataclasses import dataclass

from pins import NS, SECOND, Report

MS = SECOND // 1000
BIT = 100*NS
HALF = BIT//2
# 7.3.2 is a frequency tolerance, not a period tolerance.
FAST, SLOW = HALF/1.0001, HALF/0.9999
# 14.3.1.2.3: digital timing proxy for direct TD with an ideal input
# clock. The separate jitter test after a twisted-pair model is analog.
JITTER = 8*NS
LINES = ("tdp", "tdm")

RULES = {
    "trigger": "project ui3 rising edge, IEEE 802.3 3.1.1",
    "quiet": "14.2.1.1, project idle 00",
    "both": "14.2.1.1, project TD pin encoding",
    "skew": "7.3.1.1, 14.3.1.2.3 (one digital transition)",
    "rate": "7.3.2",
    "jitter": "14.3.1.2.3, B.4.3.3",
    "manchester": "7.3.1.1, 14.2.1.1",
    "preamble": "3.2.1, 4.2.5, 14.2.1.1",
    "sfd": "3.2.2",
    "order": "3.2.6, 3.3, RFC 894 Frame Format",
    "length": "3.2.7-8, 3.4, 4.4.2 Table 4-2",
    "fcs": "3.2.9, 3.3",
    "address": "3.2.3-5, RFC 894 Broadcast Address",
    "ipv4": "RFC 791 3.1, RFC 1122 3.2.1",
    "destination": "RFC 919 7, RFC 1122 3.2.1.3, 3.3.6",
    "ip_sum": "RFC 791 3.1",
    "udp": "RFC 768 Fields, RFC 791 3.1",
    "udp_sum": "RFC 768 Fields, RFC 1122 4.1.3.4",
    "data": "project changing UDP payload, RFC 768 Format",
    "tp_idl": "14.3.1.2.1 Fig 14-11",
    "link": "14.3.1.2.1 Fig 14-13",
    "interval": "14.2.1.1",
    "ifg": "4.2.3.2.2, 4.4.2 Table 4-2",
}
IDS = tuple(RULES)


@dataclass(frozen=True)
class Config:
    name: str = "ethernet.single"
    grade: str = "ethernet"
    seed: int = 41
    phase: int = 0
    phase_span: int = 0
    # Observation windows are stimulus choices, not a MAC response deadline.
    requests: tuple = ((10_000*NS, 2*MS),)
    duration: int = 3*MS
    after_idle: bool = False


def scenes():
    yield Config()
    yield Config("ethernet.repeat", phase=9173,
                 requests=((10_000*NS, 4_000*NS), (2*MS, 6_000*NS),
                           (4*MS+57*NS, 30_000*NS)), duration=7*MS)
    # Even at maximum silence there must be two pulses after a prompt
    # packet. Test a quiet prefix and the restart of the link timer.
    yield Config("ethernet.link", phase=23517, requests=((2*MS, 50_000*NS),), duration=54*MS)
    # The second delay is measured from the observed return to 00.
    yield Config("ethernet.spacing", phase=31879, after_idle=True,
                 requests=((10_000*NS, 4000*NS), (2000*NS, 30_000*NS)), duration=5*MS)


def exercised(c):
    rules = set(IDS)
    if len(c.requests) < 2:
        rules.remove("ifg")
    if c.duration < 24*MS:
        rules -= {"link", "interval"}
    return rules


def peer(s, c):
    offset = s.phase(c)
    s.drive("peer", "go", 0)

    def request(delay, width):
        s.after(delay, s.drive, "peer", "go", 1)
        s.after(delay+width, s.drive, "peer", "go", 0)

    if not c.after_idle:
        for start, width in c.requests:
            request(start+offset, width)
        return
    start, width = c.requests[0]
    request(start+offset, width)
    # TD- is never high during a normal link pulse. Qualify idle for
    # one bit so a skewed crossover cannot cause a second request.
    sent = False

    def change(_):
        nonlocal sent
        if s.read("tdm") == 1:
            sent = True
        elif sent and s.read("tdp") == 0:
            s.after(BIT, confirm, s.now)

    def confirm(t):
        nonlocal sent
        if sent and all(s.wave.events(p)[-1][0] <= t for p in LINES):
            sent = False
            for p in LINES:
                s.listeners[p].remove(change)
            delay, width = c.requests[1]
            request(delay-BIT, width)

    for p in LINES:
        s.listen(p, change)


def valid_sum(data):
    if len(data) % 2:
        data += b"\0"
    total = sum((hi << 8) + lo for hi, lo in zip(data[::2], data[1::2]))
    while total >> 16:
        total = (total & 65535) + (total >> 16)
    return total == 65535


def word(data, at):
    return int.from_bytes(data[at:at+2], "big")


def mac_frame(frame, need):
    """Return the first payload octet after validating the MAC envelope."""
    need("length", len(frame) >= 64, f"short MAC frame ({len(frame)} octets)")
    start = 14
    while word(frame, start-2) in (0x8100, 0x88a8) and start+4 <= len(frame)-4:
        start += 4
    maximum = min(2000, start+1500+4)
    need("length", len(frame) <= maximum, f"MAC length {len(frame)} exceeds {maximum}")
    need("fcs", crc32(frame[:-4]) == int.from_bytes(frame[-4:], "little"), "bad Ethernet CRC-32")
    return start


def datagram(frame, need):
    """Frame starts at DA. Never include Ethernet pad in an IP/UDP check."""
    start = mac_frame(frame, need)
    need("address", frame[:6] == b"\xff"*6 and not frame[6] & 1,
         f"expected broadcast DA and individual SA, got {frame[:12].hex()}")
    need("order", word(frame, start-2) == 0x0800, "expected IPv4 EtherType 08 00, LSB first")
    ip = frame[start:-4]
    need("ipv4", len(ip) >= 20 and ip[0] >> 4 == 4, "truncated or non-IPv4 header")
    h, total = (ip[0] & 15)*4, word(ip, 2)
    # Tag insertion may keep the pad of an already padded basic frame.
    need("ipv4", 20 <= h <= total-8 and total <= len(ip) <= max(46, total),
         f"IHL {h}, total length {total}, MAC data {len(ip)}")
    need("ipv4", ip[8] > 0 and ip[9] == 17 and not word(ip, 6) & 0xbfff,
         "expected nonzero TTL and one complete UDP datagram without fragments")
    need("ipv4", ip[12] != 127 and ip[12] < 224, "loopback, multicast or reserved IPv4 source")
    # No subnet mask in the contract. A directed broadcast must have at
    # least two all-one host bits. Its exact prefix cannot be proved here.
    dst = ip[16:20]
    need("destination", dst == b"\xff"*4 or
         (0 < dst[0] < 224 and dst[0] != 127 and dst[3] & 3 == 3),
         f"not a limited or possible directed broadcast: {dst.hex()}")
    need("ip_sum", valid_sum(ip[:h]), "bad IPv4 header checksum")
    udp = ip[h:total]
    need("udp", word(udp, 4) == len(udp), f"UDP length {word(udp, 4)}, IP payload {len(udp)}")
    pseudo = ip[12:20] + b"\0\x11" + udp[4:6]
    need("udp_sum", word(udp, 6) == 0 or valid_sum(pseudo+udp), "bad UDP pseudo-header checksum")
    need("data", len(udp) > 8, "empty UDP payload")
    return udp[8:]


def clock_fit(points):
    """Is there ONE allowed frequency and phase for all observed crossings?

    The range of t - slot * period is convex in period. The two extreme
    slots give its slope. Accommodate a full early-to-late excursion, not
    just half of one measured from a possibly late trigger (B.4.3.3).
    """
    left, right = FAST, SLOW
    period = HALF
    for _ in range(36):
        low = high = 0
        lo_at = hi_at = 0
        for slot, t in points:
            residual = t-slot*period
            if residual < low:
                low, lo_at = residual, slot
            if residual > high:
                high, hi_at = residual, slot
        if high-low <= 2*JITTER+1:  # two ps-quantized timestamps
            return True
        if hi_at > lo_at:
            left = period
        else:
            right = period
        period = (left+right)/2
    return False


def decode(start, edges, stop, need, unpack=datagram):
    """Edges are (crossing time, new polarity) excluding idle entry/exit."""
    need("preamble", len(edges) > 60, "too few transitions for preamble and SFD")
    # Alternating preamble bits transition only at their centers. Lock
    # after the possibly invalid first bit, then track *relative* slots
    # so that legal clock error can accumulate over a maximum-size frame.
    anchor = next((i for i, (t, _) in enumerate(edges) if t >= start+4*BIT), None)
    need("preamble", anchor is not None, "no stable preamble")
    pivot = edges[anchor][0]
    origin = 2*round((pivot-start-HALF)/BIT)+1
    slots = [origin+round((t-pivot)/HALF) for t, _ in edges[:anchor]] + [origin]
    for i in range(anchor+1, len(edges)):
        slots.append(slots[-1]+round((edges[i][0]-edges[i-1][0])/HALF))
    count = (slots[-1]+1)//2
    lost = -count % 8
    need("preamble", lost <= 3 and count+lost >= 64, f"unexplained preamble loss or partial octet ({count} bits)")
    # 14.2.1.1: two bits can be lost and one more can be invalid.
    first = int(lost < 3)
    active = [(k, t, v) for k, (t, v) in zip(slots, edges) if 2*first < k < 2*count]
    need("manchester", bool(active) and all(1 <= b[0]-a[0] <= 2 for a, b in zip(active, active[1:])),
         "extra or missing Manchester transition")
    bits = [v for k, _, v in active if k & 1]
    need("manchester", len(bits) == count-first, "missing mid-bit transition")
    k0, t0, _ = active[0]
    points = [(k-k0, t-t0) for k, t, _ in active]
    n, span = points[-1]
    need("rate", n*FAST-2*JITTER-1 <= span <= n*SLOW+2*JITTER+1,
         f"{span} ps over {n} half bits outside 10 Mb/s ±100 ppm")
    need("jitter", clock_fit(points), "crossings do not fit one clock within ±8 ns")
    lead = 56-lost-first
    need("preamble", bits[:lead] == [1-(i & 1) for i in range(first+lost, 56)], "invalid alternating preamble")
    need("sfd", bits[lead:lead+8] == [1, 0, 1, 0, 1, 0, 1, 1], "expected SFD 10101011 on wire")
    body = bits[lead+8:]
    frame = bytes(sum(b << i for i, b in enumerate(body[j:j+8])) for j in range(0, len(body), 8))
    # Last zero needs a final rising boundary. Last one already rose at
    # its center. The positive drive duration is measured from that rise.
    last, level = edges[-1]
    need("tp_idl", level == 1 and slots[-1] == 2*count-bits[-1]
         and sum(k >= 2*count for k in slots) == 1-bits[-1], "invalid positive start of TP_IDL")
    if not bits[-1]:
        need("tp_idl", FAST-2*JITTER-1 <= last-active[-1][1] <= SLOW+2*JITTER+1,
             "last zero did not return high at the cell boundary")
    need("tp_idl", 5*FAST-1 <= stop-last <= 9*SLOW+1, f"TP_IDL positive drive {stop-last} ps")
    return unpack(frame, need), active[-1][1]+HALF


class Violation(Exception):
    pass


def bursts(w, r):
    """Merge the two pin event streams. A TD polarity change may pass through 00."""
    times = sorted({t for pin in LINES for t, _ in w.events(pin) if t <= w.end})
    start = off = polarity = None
    edges = []
    for t in times:
        pair = tuple(w.at(pin, t) for pin in LINES)
        r.check("both", pair != (1, 1), t, "TD+ and TD- both high")
        if pair not in ((0, 0), (1, 0), (0, 1)):
            r.check("quiet", False, t, f"invalid TD drive {pair}")
            continue
        if pair == (0, 0):
            if start is not None:
                off = t
            continue
        value = pair[0]
        if off is not None:
            if t-off >= BIT or polarity == value:
                yield start, initial, edges, off
                start, edges = None, []
            off_time = off
            off = None
        else:
            off_time = t
        if start is None:
            start, initial = t, value
        else:
            # There is no independent digital pin-skew number in Clause 14.
            # Treat the two times as the ends of one switching window.
            skew = t-off_time
            r.skew_ps = max(r.skew_ps, skew)
            if edges:  # 14.2.1.1 permits an invalid first bit.
                r.check("skew", skew <= 2*JITTER, off_time, f"TD switching window {skew} ps")
            edges.append(((t+off_time)//2, value))
        polarity = value
    if start is not None:
        yield start, initial, edges, off


def check(w, c):
    r = Report(IDS, w, "quiet")
    r.skew_ps = r.worst_ps = 0
    if not w.lines:
        return r

    def need(key, ok, reason):
        r.check(key, ok, start, f"{reason} ({RULES[key]})")
        if not ok:
            raise Violation

    r.check("quiet", all(w.at(p, 0) == 0 for p in LINES), 0, "expected TD idle 00")
    r.check("quiet", w.end >= c.duration+c.phase, w.end, "incomplete observation window")
    requests = [t for t in w.edges("go", 1) if t <= w.end]
    r.check("trigger", len(requests) == len(c.requests), w.end, "missing or extra ui3 stimulus")
    previous = previous_end = last_stop = None
    frames = 0
    for start, initial, edges, stop in bursts(w, r):
        # 14.2.1.1: a packet can cut a positive link pulse short. A
        # negative first half-bit followed by the first rising midpoint
        # distinguishes this from two ordinary alternating bit centers.
        if (initial and len(edges) > 2 and edges[0][0]-start <= 2.6*SLOW+1
                and FAST-2*JITTER-1 <= edges[1][0]-edges[0][0] <= SLOW+2*JITTER+1
                and (last_stop is None or start-last_stop >= 8*MS)):
            start, edges = edges[0][0], edges[1:]
        silence = start-(last_stop or 0)
        r.check("interval", silence <= 24*MS, start, f"silence {silence} ps without link pulse")
        if not edges:
            r.check("quiet", initial == 1, start, "negative pulse while idle")
            r.check("interval", last_stop is None or silence >= 8*MS, start,
                    f"only {silence} ps of silence before link pulse")
            # Fig 14-13: the required positive lobe covers 0.25..0.85 BT.
            # Test only digital pulse timing, not the voltage mask or decay.
            width = (w.end if stop is None else stop)-start
            r.check("link", initial == 1 and (stop is None or width >= 1.2*FAST-1)
                    and width <= 2.6*SLOW+1, start, f"link pulse polarity {initial}, width {width} ps")
        else:
            if previous_end is not None:
                gap = start-previous_end
                r.check("ifg", gap >= 192*FAST-2*JITTER-2, start, f"interpacket gap {gap} ps")
            r.check("quiet", frames < len(requests) and start >= requests[frames], start,
                    "unsolicited transmission")
            if frames < len(requests):
                r.worst_ps = max(r.worst_ps, start-requests[frames])
            frames += 1
            try:
                need("tp_idl", stop is not None, "packet never returned to idle")
                payload, previous_end = decode(start, edges, stop, need)
                need("data", payload != previous, "unchanged UDP payload")
                previous = payload
            except Violation:
                pass
        last_stop = w.end if stop is None else stop
    r.check("interval", w.end-(last_stop or 0) <= 24*MS, w.end, "missing link pulse in trailing idle")
    r.check("trigger", frames == len(requests), w.end, f"{len(requests)} rising edges, {frames} packets")
    return r
