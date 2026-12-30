"""Builds the one seeded schedule that every library replays.

A run has two timelines. `prime` opens the sessions (first messages between
contacts, first sender-key message in each group). `main` is the measured load.
Every line is: id, time in ms, kind, sender, chat, ref, size, author of ref
  kind D text to one person, G text to a group, R reaction, Q quoted reply,
       E edit, I image, V video, F document, T typing, A/X add/remove member
  chat d<person> or g<group>
  ref  the event a reaction/quote/edit is about, or the member of A/X
  size text length, or the file number in pool/
Only ids of D G R Q E I V F are messages that somebody must receive.
"""
import bisect, json, math, random, sys

MESSAGES = "DGRQEIVF"


def poisson(rng, rate, start, end):
    t = start
    while rate > 0:
        t += rng.expovariate(rate / 1000.0)
        if t >= end:
            return
        yield t


class Builder:
    def __init__(self, cfg, n, seed, group_sizes):
        self.cfg, self.n = cfg, n
        self.rng = random.Random(f"{seed}:{n}:{group_sizes}:False")
        self.next_id = 1
        self.contacts = self._contacts()
        self.groups = self._groups(group_sizes)
        self.extra = {}  # one member more or less, kept across phases
        self.member_of = {}
        for g, group in enumerate(self.groups):
            for m in group["senders"]:
                self.member_of.setdefault(m, []).append(g)

    def _contacts(self):
        n, rng = self.n, self.rng
        links = [set() for _ in range(n)]
        want = min(self.cfg["contactsPerBot"], n - 1)
        order = list(range(n)); rng.shuffle(order)
        for a, b in zip(order, order[1:] + order[:1]):
            if a != b:
                links[a].add(b); links[b].add(a)
        target, tries = n * want // 2, 0
        while sum(map(len, links)) // 2 < target and tries < target * 50:
            tries += 1
            a, b = rng.randrange(n), rng.randrange(n)
            if a != b and len(links[a]) < want + 2 and len(links[b]) < want + 2:
                links[a].add(b); links[b].add(a)
        return [sorted(x) for x in links]

    def _groups(self, sizes):
        groups = []
        for size in sizes:
            for _ in range(max(1, round(self.n * self.cfg["groupsPerBotAndSize"] / size))):
                real = min(size, self.n)
                members = self.rng.sample(range(self.n), real)
                senders = members[: min(self.cfg["sendersPerGroup"], real)]
                groups.append({"size": size, "members": members, "synthetic": size - real, "senders": senders})
        return groups

    def length(self):
        t = self.cfg["textLength"]
        return int(min(t["max"], max(t["min"], self.rng.lognormvariate(math.log(t["median"]), t["sigma"]))))

    def event(self, t, kind, sender, chat, ref=0, size=0):
        e = [self.next_id, t, kind, sender, chat, ref, size, -1]
        self.next_id += 1
        return e

    def prime(self):
        rng, out = self.rng, []
        pairs = [(a, b) for a in range(self.n) for b in self.contacts[a] if a < b]
        keys = sum((g["size"] - 1) * len(g["senders"]) for g in self.groups if not g.get("first"))
        half = max(3000.0, len(pairs) * 2 / 250 * 500)
        for a, b in pairs:
            if rng.random() < 0.5:
                a, b = b, a
            t = rng.random() * half
            out.append(self.event(t, "D", a, f"d{b}", 0, self.length()))
            out.append(self.event(half + t, "D", b, f"d{a}", 0, self.length()))
        spread = max(3000.0, keys / 400 * 1000)
        for g, group in enumerate(self.groups):
            if group.get("first"): continue  # nobody has written there yet: that is what the last phase measures
            for s in group["senders"]:
                out.append(self.event(2 * half + rng.random() * spread, "G", s, f"g{g}", 0, self.length()))
        return sorted(out, key=lambda e: e[1])

    def main(self, steps, shares, group_mix):
        """steps: [(start_ms, end_ms, deliveries per second)]"""
        rng, cfg, out = self.rng, self.cfg, []
        def peer():
            a = rng.randrange(self.n)
            if self.n > cfg["contactsPerBot"] + 1 and rng.random() < cfg["newContactShare"]:
                b = rng.randrange(self.n - 1)
                return a, b + (b >= a)
            return a, rng.choice(self.contacts[a])
        by_size = {}
        for g, group in enumerate(self.groups):
            if group.get("first"): continue
            by_size.setdefault(str(group["size"]), []).append(g)
        extra = self.extra

        def group_send(t, kind, g):
            group = self.groups[g]
            out.append(self.event(t, kind, rng.choice(group["senders"]), f"g{g}", 0, self.length()))

        rsplit = cfg["reactEditQuoteSplit"]
        text_share = shares.get("dmText", 0) + shares.get("groupText", 0)
        dm_part = shares.get("dmText", 0) / text_share if text_share else 1.0
        mix_total = sum(v for k, v in group_mix.items() if k in by_size) or 1
        for start, end, rate in steps:
            for t in poisson(rng, rate * shares.get("dmText", 0), start, end):
                a, b = peer()
                out.append(self.event(t, "D", a, f"d{b}", 0, self.length()))
                if rng.random() < cfg["typingShare"]:
                    out.append(self.event(max(start, t - cfg["typingLeadMs"]), "T", a, f"d{b}"))
            for size, share in group_mix.items():
                if size not in by_size:
                    continue
                ids = by_size[size]
                fan = sum(len(self.groups[g]["members"]) - 1 for g in ids) / len(ids)
                sends = rate * shares.get("groupText", 0) * share / mix_total / fan
                for t in poisson(rng, sends, start, end):
                    group_send(t, "G", rng.choice(ids))
                for t in poisson(rng, sends * cfg["memberChangeShare"], start, end):
                    g = rng.choice(ids)
                    present = extra.get(g, 0)
                    extra[g] = 1 - present
                    out.append(self.event(t, "X" if present else "A", self.groups[g]["members"][0], f"g{g}", g))
            for kind, share in (("I", "image"), ("V", "video"), ("F", "document")):
                for t in poisson(rng, rate * shares.get(share, 0), start, end):
                    a, b = peer()
                    out.append(self.event(t, kind, a, f"d{b}", 0, rng.randrange(4 if kind == "I" else 2 if kind == "V" else 1)))
            special = rate * shares.get("reactEditQuote", 0)
            for kind, share in (("R", "reaction"), ("Q", "quote"), ("E", "edit")):
                for t in poisson(rng, special * rsplit[share] * dm_part, start, end):
                    out.append(self.event(t, kind, -1, "d"))
                for size, gshare in group_mix.items():
                    if size not in by_size:
                        continue
                    ids = by_size[size]
                    fan = sum(len(self.groups[g]["members"]) - 1 for g in ids) / len(ids)
                    for t in poisson(rng, special * rsplit[share] * (1 - dm_part) * gshare / mix_total / fan, start, end):
                        out.append(self.event(t, kind, -1, f"g{size}"))
        out.sort(key=lambda e: e[1])
        return self._resolve(out)

    def _resolve(self, events):
        """Gives each reaction, quote and edit an earlier message to be about."""
        texts = {"d": [], **{f"g{s}": [] for s in ("8", "32", "256")}}
        when = {k: [] for k in texts}
        out = []
        for e in events:
            kind = e[2]
            if kind in "RQE" and e[3] == -1:
                pool = texts[e[4]]
                times = when[e[4]]
                low, high = bisect.bisect(times, e[1] - 60000), bisect.bisect(times, e[1] - 3000)
                if low >= high:
                    continue  # nothing to refer to yet, only at the very start
                ref = pool[self.rng.randrange(low, high)]
                e[5], e[7] = ref[0], ref[3]
                if kind == "E":
                    e[3], e[4], e[6] = ref[3], ref[4], self.length()
                elif ref[4][0] == "d":
                    e[3], e[4] = int(ref[4][1:]), f"d{ref[3]}"
                else:
                    g = self.groups[int(ref[4][1:])]
                    others = [m for m in g["senders"] if m != ref[3]] or [m for m in g["members"] if m != ref[3]]
                    e[3], e[4] = self.rng.choice(others), ref[4]
                if kind == "Q":
                    e[6] = self.length()
            elif kind == "D":
                texts["d"].append(e); when["d"].append(e[1])
            elif kind == "G":
                key = f"g{self.groups[int(e[4][1:])]['size']}"
                texts[key].append(e); when[key].append(e[1])
            out.append(e)
        return out


def shares_for(cfg, traffic):
    if traffic == "mixed":
        return cfg["mixed"], cfg["groupMix"], [8, 32, 256]
    if traffic == "dm":
        return {"dmText": 1.0}, {}, []
    if traffic.startswith("group-"):
        size = traffic[6:]
        return {"groupText": 1.0}, {size: 1.0}, [int(size)]
    raise SystemExit(f"unknown traffic {traffic}")


def spec(cfg, n, quick=False):
    """[(name, warm s, window s, rate)] of a size. A larger size sends more messages per second, so its phases are shorter; a size without own lengths takes those of the nearest one. The quick check has its own."""
    size = lambda x: "quick" if quick else min((k for k in x if k != "quick"), key=lambda k: abs(int(k) - n))
    return [(p["name"], p["warmS"], p["windowS"][size(p["windowS"])], p["rate"]) for p in cfg["phases"]]


def phases(cfg, n, spec):
    """One set of accounts, four measured phases one after another. spec: [(name, warm s, window s, rate per connection)].
    Returns groups, prime and [(name, warm ms, window ms, events)], the times of each phase start at 0."""
    b = Builder(cfg, n, cfg["seed"], [8, 32, 256])
    first = next((x for x in spec if x[0] == "first-256"), None)
    if first:
        busy = {m for g in b.groups if g["size"] == 256 for m in g["senders"]}
        free = [m for m in range(n) if m not in busy]
        for sender in b.rng.sample(free, int(first[3])):
            real = min(256, n)
            members = [sender] + b.rng.sample([m for m in range(n) if m != sender], real - 1)
            b.groups.append({"size": 256, "members": members, "synthetic": 256 - real, "senders": [sender], "first": True})
    prime, out = b.prime(), []
    for name, warm, window, rate in spec:
        if name == "first-256":
            ids = [g for g, x in enumerate(b.groups) if x.get("first")]
            gap = window * 1000.0 / len(ids)
            ev = [b.event(warm * 1000 + k * gap, "G", b.groups[g]["senders"][0], f"g{g}", 0, b.length()) for k, g in enumerate(ids)]
        else:
            shares, mix, _ = shares_for(cfg, name)
            ev = b.main([(0.0, (warm + window) * 1000.0, rate * n)], shares, mix)
        out.append((name, warm * 1000.0, window * 1000.0, ev))
    return b.groups, prime, out


def write(path, events):
    with open(path, "w") as f:
        for e in events:
            f.write(f"{e[0]}\t{e[1]:.1f}\t{e[2]}\t{e[3]}\t{e[4]}\t{e[5]}\t{e[6]}\t{e[7]}\n")
