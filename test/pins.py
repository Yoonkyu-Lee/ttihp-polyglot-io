"""Public pin traces. Times and delays are integer ps, including at the adapter boundary."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import count
from random import Random

NS = 1000
SECOND = 10**12
Z, X = "z", "x"
REQUIRED, RECOMMENDED, LIMIT, OPTIONAL = "required", "recommended", "limit", "optional"


def resolve(values, pull=Z):
    active = set(values) - {Z}
    return next(iter(active)) if len(active) == 1 else X if active else pull


def _time(t):
    if type(t) is not int or t < 0:
        raise ValueError(f"invalid ps time {t!r}")
    return t


class Wave:
    def __init__(self):
        self.end = 0
        self.lines = defaultdict(list)
        self.spans = {}  # End of transition -> measured 30%-70% crossing interval.
        self.spikes = []  # Known external injections only.
        self.sweeps = []

    def put(self, pin, t, value, driver=None, span=None):
        _time(t)
        if value not in (0, 1, Z, X):
            raise ValueError(value)
        key = pin if driver is None else (driver, pin)
        line = self.lines[key]
        if line and line[-1][0] > t:
            raise ValueError("out of order pin record")
        if line and line[-1][0] == t:
            line.pop()
            self.spans.pop((key, t), None)
        if not line or line[-1][1] != value:
            line.append((t, value))
            if span is not None:
                self.spans[key, t] = _time(span)
        self.end = max(self.end, t)

    def events(self, pin, driver=None):
        return self.lines.get(pin if driver is None else (driver, pin), [])

    def at(self, pin, t, driver=None):
        line = self.events(pin, driver)
        i = bisect_right(line, t, key=lambda e: e[0])
        return line[i-1][1] if i else Z

    def between(self, pin, start, stop, driver=None):
        line = self.events(pin, driver)
        a = bisect_left(line, start, key=lambda e: e[0])
        b = bisect_left(line, stop, key=lambda e: e[0])
        return line[a:b]

    def edges(self, pin, value=None, driver=None):
        return [t for t, v in self.events(pin, driver)[1:] if value is None or v == value]


@dataclass
class Result:
    count: int = 0
    time: int | None = None
    reason: str = ""

    @property
    def status(self):
        return "FAIL" if self.time is not None else "PASS" if self.count else "NOT_RUN"


class Report(dict):
    def __init__(self, ids, wave, primary):
        super().__init__((i, Result()) for i in ids)
        for key, line in wave.lines.items():
            for t, v in line:
                if v == X:
                    self.check(primary, False, t, f"unknown or conflicting drive on {key}")

    def check(self, ids, ok, t, reason):
        for i in ids.split():
            result = self[i]
            result.count += 1
            if not ok and (result.time is None or result.time > t):
                result.time, result.reason = t, reason

    def failures(self):
        return {k: v for k, v in self.items() if v.status == "FAIL"}


class Sim:
    def __init__(self, seed=0, pulls=None, slew=None):
        self.wave = Wave()
        self.now = 0
        self.rng = Random(seed)
        self.queue = []
        self.seq = count()
        self.pulls = dict(pulls or {})
        self.slew = dict(slew or {})
        self.drivers = defaultdict(dict)
        self.desired = {}
        self.generation = defaultdict(int)
        self.listeners = defaultdict(list)
        self.forced = {}
        for pin, v in self.pulls.items():
            self.wave.put(pin, 0, v)

    def after(self, delay, fn, *args):
        heappush(self.queue, (self.now + _time(delay), next(self.seq), fn, args))

    def phase(self, config):
        return config.phase + self.rng.randint(0, config.phase_span)

    def listen(self, pin, fn):
        self.listeners[pin].append(fn)

    def read(self, pin):
        return self.wave.at(pin, self.now)

    def drive(self, who, pin, v):
        self.wave.put(pin, self.now, v, who)
        self.drivers[pin][who] = v
        value = resolve(self.drivers[pin].values(), self.pulls.get(pin, Z))
        if self.desired.get(pin) == value:
            return
        self.desired[pin] = value
        self.generation[pin] += 1
        span = None
        if pin in self.slew and value in (0, 1) and self.read(pin) in (0, 1):
            span = self.slew[pin][1-value]
        if span:
            self.after(span, self._settle, pin, value, span, self.generation[pin])
        else:
            self._settle(pin, value, span, self.generation[pin])

    def _settle(self, pin, value, span, generation):
        if generation == self.generation[pin] and pin not in self.forced:
            self._publish(pin, value, span)

    def _publish(self, pin, value, span=None):
        if self.read(pin) == value and self.wave.events(pin):
            return
        self.wave.put(pin, self.now, value, span=span)
        for fn in tuple(self.listeners[pin]):
            self.after(0, fn, value)

    def spike(self, pin, width):
        # A pulse at the receiver pin can also be positive on a driven LOW.
        self.wave.spikes.append((pin, self.now, self.now + width))
        self.forced[pin] = True
        self._publish(pin, 1 - self.read(pin))
        self.after(width, self._restore, pin)

    def _restore(self, pin):
        del self.forced[pin]
        self._publish(pin, self.desired.get(pin, self.pulls.get(pin, Z)))

    def start(self, process):
        def resume():
            delay = next(process, None)
            if isinstance(delay, tuple):
                pin, level, *timeout = delay
                def wake(v):
                    watchers = self.listeners[pin]
                    if wake in watchers and v == level:
                        watchers.remove(wake)
                        resume()
                if self.read(pin) == level:
                    self.after(0, resume)
                else:
                    self.listen(pin, wake)
                    if timeout:
                        self.after(timeout[0], wake, level)
            elif delay is not None:
                self.after(delay, resume)
        self.after(0, resume)

    @property
    def next_time(self):
        return self.queue[0][0] if self.queue else None

    def run(self, until=None, budget=1000000):
        if until is not None and _time(until) < self.now:
            raise ValueError("time reversal")
        while self.queue and (until is None or self.next_time <= until):
            if not budget:
                raise RuntimeError("event budget exhausted")
            budget -= 1
            self.now, _, fn, args = heappop(self.queue)
            fn(*args)
        if until is not None:
            self.now = until
        self.wave.end = self.now
        return self.wave
