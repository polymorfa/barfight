"""Judges a run from the schedule and the raw client logs. The clients only
write down what happened; every number about correctness and latency is made here,
the same way for every library."""
import collections, math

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


class Log:
    """Reads the client logs, all at once or bit by bit while a run is going."""

    def __init__(self, paths):
        self.files = [open(p, errors="replace") for p in paths]
        self.rest = [""] * len(paths)
        self.start, self.due, self.end = {}, {}, {}
        self.starts = collections.Counter()
        self.first, self.copies = {}, collections.Counter()
        self.received = []      # (id, receiver, time) in the order written
        self.wrong, self.media, self.undecryptable, self.conn = [], {}, [], []
        self.about, self.kind = {}, {}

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
            i = int(p[1]); self.starts[i] += 1
            if i not in self.start:
                self.due[i], self.start[i] = float(p[2]), float(p[3])
        elif k == "K":
            self.end[int(p[1])] = (float(p[2]), int(p[3]), p[4] == "ok")
        elif k == "M":
            self.media[int(p[2]) * SHIFT + int(p[1])] = (float(p[3]), float(p[4]), int(p[5]), p[6] == "1")
        elif k == "U":
            self.undecryptable.append((int(p[2]), int(p[1]), float(p[3])))
        elif k == "C":
            self.conn.append((int(p[1]), p[2], float(p[3])))


def receivers(e, groups):
    if e[4][0] == "d":
        return (int(e[4][1:]),)
    return [m for m in groups[int(e[4][1:])]["members"] if m != e[3]]


def judge(events, groups, log):
    """Correctness of one timeline."""
    c = collections.Counter()
    lost, dup, sent_events = [], [], {}
    for e in events:
        if e[2] not in MESSAGES:
            continue
        i = e[0]
        if i in sent_events:
            continue
        sent_events[i] = e
        to = receivers(e, groups)
        c["scheduledSends"] += 1; c["expected"] += len(to)
        started, end = i in log.start, log.end.get(i)
        if not started:
            c["neverSent"] += len(to)
        elif not end:
            c["sendUnfinished"] += 1
        elif not end[2]:
            c["sendFailed"] += 1
        elif end[1] > 1:
            c["sentAgainAfterReconnect"] += 1
        for r in to:
            key = i * SHIFT + r
            n = log.copies.get(key, 0)
            if n == 0:
                lost.append((i, r, e[2]))
                continue
            if n > 1:
                c["duplicated"] += n - 1; dup.append((i, r, n))
            else:
                c["exactlyOnce"] += 1
            c["delivered"] += 1
            if log.kind[key] != KIND[e[2]] or (e[2] in "RQE" and log.about.get(key) != e[5]):
                c["wrongPayload"] += 1
            if e[2] in "IVF":
                m = log.media.get(key)
                if not m: c["mediaMissing"] += 1
                elif not m[3]: c["wrongHash"] += 1
    c["lost"] = len(lost)
    for i, r in log.wrong:
        if i in sent_events: c["wrongPayload"] += 1
    for i, r, _ in log.undecryptable:
        if i in sent_events or i == 0: c["undecryptable"] += 1
    # order: per receiver, chat and sender, in the order the messages were due
    seen = {}
    unexpected = 0
    want = {}
    for i, r, t in log.received:
        e = sent_events.get(i)
        if not e:
            continue
        if i not in want: want[i] = set(receivers(e, groups))
        if r not in want[i]: unexpected += 1
        key = (r, e[3], e[4])
        pos = (e[1], i)
        if key in seen and pos < seen[key]: c["outOfOrder"] += 1
        else: seen[key] = pos
    c["unexpectedReceiver"] = unexpected
    keys = ("scheduledSends expected delivered exactlyOnce duplicated lost neverSent sendUnfinished sendFailed sentAgainAfterReconnect "
            "undecryptable outOfOrder wrongPayload wrongHash mediaMissing unexpectedReceiver").split()
    out = {k: c.get(k, 0) for k in keys}
    out["correct"] = out["expected"] == out["exactlyOnce"] and not any(out[k] for k in ("wrongPayload", "wrongHash", "mediaMissing", "unexpectedReceiver", "outOfOrder"))
    out["lostExamples"] = lost[:20]; out["duplicateExamples"] = dup[:20]
    return out


def latency(events, groups, log, t0, start, end):
    """Delivery latency of events due in [start, end) ms, from the scheduled time."""
    text, media_msg, media_done, late, queue, call = [], [], [], [], [], []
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
    return {"messages": quantiles(text, lost), "mediaNotice": quantiles(media_msg), "mediaDownloaded": quantiles(media_done), "byKind": {k: quantiles(v) for k, v in kinds.items()},
            "generatorLateness": quantiles(late), "waitBehindEarlierSend": quantiles(queue), "sendCall": quantiles(call), "undelivered": lost,
            "downloadMBperS": round(sum(b for b, _ in transfer) / 1e6 / max(1e-9, sum(ms for _, ms in transfer) / 1000), 1) if transfer else None}


def rates(log, t0, start, end):
    a, b = t0 + start, t0 + end
    n = sum(1 for _, _, t in log.received if a <= t < b)
    m = [x for x in log.media.values() if a <= x[0] < b and x[3]]
    return {"deliveries": n, "deliveriesPerS": round(n / (end - start) * 1000, 2), "mediaFiles": len(m), "mediaMBperS": round(sum(x[2] for x in m) / 1e6 / (end - start) * 1000, 2)}
