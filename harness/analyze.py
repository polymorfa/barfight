"""Judges a run from the schedule and the raw client logs. The clients only
write down what happened; every number about correctness and latency is made here,
the same way for every library."""
import collections, re, statistics

MESSAGES = set("DGRQEIVF")
KIND = {"D": "T", "G": "T", "R": "R", "Q": "Q", "E": "E", "I": "I", "V": "V", "F": "F"}
SHIFT = 4096


def quantiles(v, lost=0):
    """Percentiles of a list; `lost` deliveries count as infinitely late in p99All."""
    if not v:
        return {"n": 0}
    v.sort()
    at = lambda q: v[min(len(v) - 1, int(len(v) * q))]
    all_ = int((len(v) + lost) * 0.99)
    return {"n": len(v), "p50": round(at(.5), 2), "p90": round(at(.9), 2), "p99": round(at(.99), 2), "p999": round(at(.999), 2),
            "max": round(v[-1], 2), "mean": round(sum(v) / len(v), 2), "p99CountingLost": round(v[all_], 2) if all_ < len(v) else None}


# ---- error reasons --------------------------------------------------------------
# Only these words leave the container. The order matters: the first match counts.
REASONS = [(name, re.compile(rx, re.I)) for name, rx in (
    ("no-space", r"ENOSPC|no space left|disk quota"),
    ("too-many-files", r"EMFILE|ENFILE|too many open files"),
    ("no-memory", r"ENOMEM|out of memory|allocation failed"),
    ("timeout", r"time[d-]? ?out|ETIMEDOUT|deadline"),
    ("connection", r"not connected|disconnected|connection (was )?(closed|lost|reset|refused|terminated)|ECONN|EPIPE|broken pipe|hang up|ENETUNREACH|EHOSTUNREACH|unreachable|stream closed"),
    ("upload", r"upload"),
    ("encryption", r"session|pre-?key|sender ?key|encrypt|decrypt|signature|identity"),
    ("rejected", r"not-acceptable|bad-request|forbidden|not-allowed|rate-|status|server returned"),
)]
REASON_NAMES = [n for n, _ in REASONS] + ["other"]


def reason(text): return next((n for n, rx in REASONS if rx.search(text)), "other")


def tidy(text):
    """An error text without addresses, paths, ids and keys. Only for --explain on your own machine."""
    text = re.sub(r"[a-z][a-z0-9+.-]*://\S+", "<url>", text, flags=re.I)
    text = re.sub(r"(?<![\w<])[./~]*/[^\s'\",:)]+", "<path>", text)
    text = re.sub(r"\S+@\S+", "<address>", text)
    text = re.sub(r"\b\d{1,3}(\.\d{1,3}){3}(:\d+)?\b", "<address>", text)
    return re.sub(r"[A-Za-z0-9+/=_-]*\d[A-Za-z0-9+/=_-]{7,}|[A-Za-z0-9+/=_-]{24,}|\d{4,}", "<id>", text)[:200]


class Log:
    """Reads the client logs, all at once or bit by bit while a run is going."""

    def __init__(self, paths):
        self.files = [open(p, errors="replace") for p in paths]
        self.rest = [""] * len(paths)
        self.start, self.due, self.end, self.why = {}, {}, {}, {}
        self.first, self.copies = {}, collections.Counter()
        self.received = []      # (id, receiver, time) in the order written
        self.wrong, self.media, self.undecryptable = [], {}, []
        self.about, self.kind = {}, {}
        self.reached, self.handed = {}, collections.defaultdict(list)  # from the test server: id -> time, (id, receiver) -> times

    def read(self):
        for n, f in enumerate(self.files):
            data = self.rest[n] + f.read()
            lines = data.split("\n")
            self.rest[n] = lines.pop()
            for l in lines:
                self._line(l.split(" "))

    def _line(self, p):
        k = p[0]
        if k == "R":
            who, i, t = int(p[1]), int(p[2]), float(p[3])
            key = i * SHIFT + who
            self.copies[key] += 1
            if key not in self.first:
                self.first[key] = t
                self.received.append((i, who, t))
                self.kind[key] = p[6]
                if p[5] != "0":
                    self.about[key] = int(p[5])
            if p[4] != "1":
                self.wrong.append((i, who))
        elif k == "S":
            i = int(p[1])
            if i not in self.start:
                self.due[i], self.start[i] = float(p[2]), float(p[3])
        elif k == "K":
            i = int(p[1]); self.end[i] = (float(p[2]), int(p[3]), p[4] == "ok")
            if p[4] != "ok": self.why[i] = " ".join(p[5:])
        elif k == "M":
            self.media[int(p[2]) * SHIFT + int(p[1])] = (float(p[3]), float(p[4]), int(p[5]), p[6] == "1")
        elif k == "U":
            self.undecryptable.append((int(p[2]), int(p[1]), float(p[3])))

    def server(self, text, people):
        """What the test server noted: `I id account ms` when a message reached it, `O id account ms` when it handed one out."""
        for l in text.split("\n"):
            p = l.split(" ")
            if len(p) != 4 or len(p[1]) != 22 or not p[1].startswith("3EB0"): continue
            try: i, t = int(p[1][4:], 16), float(p[3])
            except ValueError: continue
            if p[0] == "I": self.reached.setdefault(i, t)
            elif p[0] == "O" and p[2] in people: self.handed[i * SHIFT + people[p[2]]].append(t)


def receivers(e, groups):
    if e[4][0] == "d":
        return (int(e[4][1:]),)
    return [m for m in groups[int(e[4][1:])]["members"] if m != e[3]]


def messages(events):
    """{id: event} of everything somebody must receive."""
    return {e[0]: e for e in events if e[2] in MESSAGES}


COUNTS = ("planned started notStarted accepted failed unfinished "                      # sends
          "expected received lost notSent notFinished "                                 # deliveries: one per message and receiver
          "receivedAfterRetry lostBeforeServer lostInServer lostAfterServer "           # parts of the ones above
          "duplicated undecryptable outOfOrder outOfOrderAfterRetry wrongPayload wrongHash downloadFailed mediaMissing mediaUnfinished unexpectedReceiver sentAgainAfterReconnect").split()


def judge(events, groups, log, quiet=True):
    """Counts of one phase. `quiet` tells that the queue ran empty after it: only then a missing message is lost, before it is not finished.
      planned = started + notStarted        started = accepted + failed + unfinished        failed = all reasons together
      expected = received + lost + notSent + notFinished        lost = lostBeforeServer + lostInServer + lostAfterServer"""
    c, why, sent = collections.Counter(), collections.Counter(), messages(events)
    bad_text = {(i, r) for i, r, _ in log.undecryptable}
    for i, e in sent.items():
        to, end = receivers(e, groups), log.end.get(i)
        c["planned"] += 1; c["expected"] += len(to)
        c["started" if i in log.start else "notStarted"] += 1
        if i in log.start: c["unfinished" if not end else "accepted" if end[2] else "failed"] += 1
        if end and not end[2]: why[reason(log.why.get(i, ""))] += 1
        if end and end[1] > 1: c["sentAgainAfterReconnect"] += 1
        for r in to:
            key = i * SHIFT + r
            n = log.copies.get(key, 0)
            if not n:
                if end and not end[2]: c["notSent"] += 1
                elif not end or not quiet: c["notFinished"] += 1
                else: c["lost"] += 1; c["lostAfterServer" if key in log.handed else "lostInServer" if i in log.reached else "lostBeforeServer"] += 1
                continue
            c["received"] += 1; c["duplicated"] += n - 1
            if retried(log, i, r, bad_text): c["receivedAfterRetry"] += 1
            if log.kind[key] != KIND[e[2]] or (e[2] in "RQE" and log.about.get(key) != e[5]): c["wrongPayload"] += 1
            if e[2] in "IVF":
                m = log.media.get(key)
                if not m: c["mediaMissing" if quiet else "mediaUnfinished"] += 1
                elif not m[3]: c["wrongHash" if m[2] else "downloadFailed"] += 1  # the message arrived, but the library could not fetch its file in three attempts
    c["wrongPayload"] += sum(i in sent for i, _ in log.wrong)
    c["undecryptable"] = sum(i in sent for i, _, _ in log.undecryptable)
    c["unexpectedReceiver"] = sum(i in sent and r not in receivers(sent[i], groups) for i, r, _ in log.received)
    swaps = disorder(sent, groups, log, bad_text)
    c["outOfOrder"], c["outOfOrderAfterRetry"] = len(swaps), sum(x["retry"] for x in swaps)
    out = {k: c[k] for k in COUNTS}
    out["failedWhy"] = dict(why)
    out["correct"] = out["received"] == out["expected"] and not any(out[k] for k in ("failed", "duplicated", "outOfOrder", "wrongPayload", "wrongHash", "downloadFailed", "mediaMissing", "mediaUnfinished", "unexpectedReceiver"))
    out["disorder"] = swaps[:50]
    return out


def adds_up(c):
    """The sums that must hold for every phase."""
    return (c["planned"] == c["started"] + c["notStarted"] and c["started"] == c["accepted"] + c["failed"] + c["unfinished"] and c["failed"] == sum(c["failedWhy"].values())
            and c["expected"] == c["received"] + c["lost"] + c["notSent"] + c["notFinished"] and c["lost"] == c["lostBeforeServer"] + c["lostInServer"] + c["lostAfterServer"]
            and c["receivedAfterRetry"] <= c["received"] and c["outOfOrderAfterRetry"] <= c["outOfOrder"])


def retried(log, i, r, bad_text=None):
    """The receiver could not read it at first, or the server handed it out again before it was read."""
    if (i, r) in (bad_text if bad_text is not None else {(a, b) for a, b, _ in log.undecryptable}): return True
    key = i * SHIFT + r
    return sum(t <= log.first.get(key, float("inf")) for t in log.handed.get(key, ())) > 1


def disorder(sent, groups, log, bad_text):
    """Messages that arrived after a later one of the same sender in the same chat at the same receiver. Nothing else is compared."""
    lanes, out = collections.defaultdict(list), []
    for i, r, t in log.received:
        if i in sent and r in receivers(sent[i], groups): lanes[r, sent[i][3], sent[i][4]].append(i)
    for (r, sender, chat), ids in lanes.items():
        plan = {i: n for n, i in enumerate(sorted(ids, key=lambda i: (sent[i][1], i)), 1)}
        top = None
        for at, i in enumerate(ids, 1):
            if top is not None and plan[i] < plan[top]:
                a, b = i * SHIFT + r, top * SHIFT + r  # a should have come before b
                late = lambda x, y: x is not None and y is not None and x > y
                stage = ("send" if late(log.start.get(i), log.start.get(top)) else "way to the server" if late(log.reached.get(i), log.reached.get(top))
                         else "server" if late(next(iter(log.handed.get(a, ())), None), next(iter(log.handed.get(b, ())), None)) else "receiver")
                out.append({"receiver": r, "sender": sender, "chat": chat, "id": i, "kind": sent[i][2], "overtakenBy": top, "overtakenByKind": sent[top][2], "planned": plan[i], "arrived": at,
                            "retry": retried(log, i, r, bad_text), "stage": stage})
            else: top = i
    return out


# ---- overload ---------------------------------------------------------------------
class Queue:
    """Tells when everything has arrived, and when nothing moves any more although the client is alive."""

    def __init__(self, log, stall):
        self.log, self.stall, self.open, self.wait, self.last, self.beats = log, stall, set(), set(), None, None

    def expect(self, events, groups):
        self.open |= {e[0] for e in events if e[2] != "T"}
        self.wait |= {i * SHIFT + r for i, e in messages(events).items() for r in receivers(e, groups)}

    def empty(self, beats):
        """`beats`: how often the client has reported so far, about once a second. A blocked client is silent, and that is not an empty queue."""
        log = self.log; log.read()
        self.open -= log.end.keys(); self.wait -= log.first.keys()
        files = sum(k in "IVF" for k in log.kind.values()) - len(log.media)
        now = (len(self.open), len(self.wait), files)
        if now != self.last: self.last, self.beats = now, beats
        if self.open or files > 0: return False
        return not self.wait or beats - self.beats >= self.stall


def late_start(events, log, t0, end, last=5000):
    """How late the sends of the last seconds of a phase started, in ms: the median. A send that never started is as late as can be."""
    v = [log.start[i] - t0 - e[1] if i in log.start else float("inf") for i, e in messages(events).items() if end - last <= e[1] < end]
    return statistics.median_high(v) if v else 0.0


# ---- one row per message ------------------------------------------------------------
def rows(phase, events, groups, log, t0):
    """One line per message and receiver: phase, id, kind, sender, chat, receiver, then ms after the start of the phase:
    planned, started, accepted (`!` and the reason after a failed send), reached the server, handed out (first), times handed out, received."""
    ms = lambda t: "" if t is None else f"{t - t0:.1f}"
    for i, e in messages(events).items():
        end = log.end.get(i); done = "" if not end else ms(end[0]) if end[2] else "!" + reason(log.why.get(i, ""))
        for r in receivers(e, groups):
            key = i * SHIFT + r; out = log.handed.get(key, ())
            yield "\t".join((phase, str(i), e[2], str(e[3]), e[4], str(r), f"{e[1]:.1f}", ms(log.start.get(i)), done, ms(log.reached.get(i)), ms(out[0] if out else None), str(len(out)), ms(log.first.get(key))))


def latency(events, groups, log, t0, start, end):
    """Delivery latency of events due in [start, end) ms, from the scheduled time."""
    text, media_msg, media_done, late, queue, call = [], [], [], [], [], []  # `text` also leaves as "all"
    kinds, done, lost, transfer = {}, set(), 0, []
    for e in events:
        if not (start <= e[1] < end) or e[2] not in MESSAGES or e[0] in done:
            continue
        done.add(e[0]); at = t0 + e[1]
        if e[0] in log.start:
            late.append(log.due[e[0]] - at); queue.append(log.start[e[0]] - log.due[e[0]])
            if e[0] in log.end: call.append(log.end[e[0]][0] - log.start[e[0]])
        for r in receivers(e, groups):
            key = e[0] * SHIFT + r
            t = log.first.get(key)
            if t is None: lost += 1; continue
            kinds.setdefault(e[2], []).append(t - at)
            if e[2] in "IVF":
                media_msg.append(t - at)
                m = log.media.get(key)
                if m and m[3]:
                    media_done.append(m[0] - at); transfer.append((m[2], m[1]))
            else:
                text.append(t - at)
    return {"all": text, "messages": quantiles(text, lost), "mediaNotice": quantiles(media_msg), "mediaDownloaded": quantiles(media_done), "byKind": {k: quantiles(v) for k, v in kinds.items()},
            "generatorLateness": quantiles(late), "waitBehindEarlierSend": quantiles(queue), "sendCall": quantiles(call), "undelivered": lost,
            "downloadMBperS": round(sum(b for b, _ in transfer) / 1e6 / max(1e-9, sum(ms for _, ms in transfer) / 1000), 1) if transfer else None}


def rates(log, t0, start, end):
    a, b = t0 + start, t0 + end
    n = sum(1 for _, _, t in log.received if a <= t < b)
    m = [x for x in log.media.values() if a <= x[0] < b and x[3]]
    return {"deliveries": n, "deliveriesPerS": round(n / (end - start) * 1000, 2), "mediaFiles": len(m), "mediaMBperS": round(sum(x[2] for x in m) / 1e6 / (end - start) * 1000, 2)}
