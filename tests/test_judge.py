"""One fake client per kind of fault. Each replays a real schedule, writes the log a client writes and the notes the test server makes."""
import json, os, random, sys, tempfile, threading, time, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, f"{ROOT}/harness"]
import analyze, run, schedule

W = json.load(open(f"{ROOT}/harness/workload.json"))
SPEC = [(p["name"], p["warmS"], p["windowS"], p["rate"]) for p in W["phases"]]
GROUPS, PRIME, PHASES = schedule.phases(W, 60, SPEC)
EVENTS = {name: ev for name, _, _, ev in PHASES}
stanza = lambda i: f"3EB0{i:018X}"


class FakeClient:
    """Delivers everything in order, 1 ms per step. The sets name the messages with which something goes wrong."""

    def __init__(self, events, **faults):
        self.lines, self.notes, f = [], [], {k: faults.get(k, {}) for k in ("lose", "drop_in_server", "never_reach", "fail", "hang", "skip", "double", "hold", "retry", "no_file", "bad_file")}
        held = {}
        for i, e in analyze.messages(events).items():
            t = e[1]
            if i in f["skip"]: continue
            self.lines.append(f"S {i} {t:.2f} {t:.2f}")
            if i in f["hang"]: continue
            if i in f["fail"]: self.lines.append(f"K {i} {t + 1:.2f} 1 fail {f['fail'][i]}"); continue
            self.lines.append(f"K {i} {t + 1:.2f} 1 ok")
            if i in f["never_reach"]: continue
            self.notes.append(f"I {stanza(i)} s{e[3]} {t + .5:.3f}")
            for r in analyze.receivers(e, GROUPS):
                if i in f["drop_in_server"]: continue
                self.notes.append(f"O {stanza(i)} s{r} {t + 1:.3f}")
                if i in f["lose"]: continue
                about = e[5] if e[2] in "RQE" else 0
                got = [f"R {r} {i} {t + 2:.2f} 1 {about} {analyze.KIND[e[2]]}"] * (2 if i in f["double"] else 1)
                if i in f["retry"]: got = [f"U {r} {i} {t + 1.5:.2f}", *got]; self.notes.append(f"O {stanza(i)} s{r} {t + 1.8:.3f}")
                if e[2] in "IVF" and i not in f["no_file"]: got.append(f"M {r} {i} {t + 3:.2f} 0 0 0" if i in f["bad_file"] else f"M {r} {i} {t + 3:.2f} 1 100 1")
                if i in f["hold"]: held[f["hold"][i]] = got  # arrives right after the message named there
                else: self.lines += got
            if i in held: self.lines += held.pop(i)

    def log(self):
        with tempfile.NamedTemporaryFile("w", suffix=".log", delete=False) as f: f.write("".join(l + "\n" for l in self.lines))
        log = analyze.Log([f.name]); log.read(); os.unlink(f.name); log.server("\n".join(self.notes), {f"s{p}": p for p in range(60)}); return log


def pick(phase, kinds="D", n=1): return [i for i, e in analyze.messages(EVENTS[phase]).items() if e[2] in kinds][5:5 + n]


def two_in_a_row(phase="dm"):
    """Two messages of one sender in one chat, one directly after the other."""
    last = {}
    for i, e in analyze.messages(EVENTS[phase]).items():
        if (e[3], e[4]) in last: return last[e[3], e[4]], i
        last[e[3], e[4]] = i


class Judge(unittest.TestCase):
    def judge(self, phase="dm", quiet=True, **faults):
        ev = EVENTS[phase]; c = analyze.judge(ev, GROUPS, FakeClient(ev, **faults).log(), quiet); self.assertTrue(analyze.adds_up(c), c); return c

    def only(self, c, **want):
        """Nothing but the named counts differs from a perfect run."""
        rest = {k: v for k, v in c.items() if k in analyze.COUNTS and v and k not in ("planned", "started", "accepted", "expected", "received")}
        self.assertEqual(rest, want); self.assertFalse(c["correct"])

    def test_nothing_wrong_in_any_phase(self):
        for name in EVENTS:
            c = self.judge(name); self.assertTrue(c["correct"], (name, c)); self.assertEqual((c["started"], c["accepted"], c["received"]), (c["planned"], c["planned"], c["expected"]))

    def test_lost_message(self):
        i = pick("dm")
        self.only(self.judge(lose=i), lost=1, lostAfterServer=1); self.only(self.judge(drop_in_server=i), lost=1, lostInServer=1); self.only(self.judge(never_reach=i), lost=1, lostBeforeServer=1)

    def test_lost_in_a_group_counts_every_receiver(self):
        i = pick("group-32", "G"); others = len(analyze.receivers(analyze.messages(EVENTS["group-32"])[i[0]], GROUPS)); self.assertEqual(others, 31)
        self.only(self.judge("group-32", lose=i), lost=others, lostAfterServer=others)

    def test_failed_send(self):
        a, b, d = pick("mixed", "IVF", 3)
        c = self.judge("mixed", fail={a: "ENOSPC: no space left on device, write", b: "Media upload failed on all hosts", d: "something /tmp/x"})
        self.only(c, failed=3, notSent=3); self.assertEqual(c["failedWhy"], {"no-space": 1, "upload": 1, "other": 1})

    def test_unfinished_send(self):
        a, b = pick("dm", n=2); self.only(self.judge(quiet=False, hang=[a], skip=[b]), unfinished=1, notStarted=1, notFinished=2)

    def test_missing_is_lost_only_after_the_queue_ran_empty(self):
        i = pick("dm"); self.only(self.judge(quiet=False, lose=i), notFinished=1)

    def test_duplicate(self): self.only(self.judge(double=pick("dm")), duplicated=1)

    def test_wrong_order(self):
        a, b = two_in_a_row(); c = self.judge(hold={a: b}); self.only(c, outOfOrder=1); x = c["disorder"][0]
        self.assertEqual((x["id"], x["overtakenBy"], x["stage"], x["retry"], x["arrived"] - x["planned"]), (a, b, "receiver", False, 1))

    def test_wrong_order_after_a_retry(self):
        a, b = two_in_a_row(); c = self.judge(hold={a: b}, retry=[a]); self.only(c, outOfOrder=1, outOfOrderAfterRetry=1, receivedAfterRetry=1, undecryptable=1); self.assertTrue(c["disorder"][0]["retry"])

    def test_order_is_compared_per_chat_and_sender_only(self):
        ev = EVENTS["dm"]; m = analyze.messages(ev); a = next(i for i in m if any(m[j][4] == m[i][4] and m[j][3] != m[i][3] for j in list(m)[list(m).index(i) + 1:]))
        lane, later = (m[a][3], m[a][4]), list(m)[list(m).index(a) + 1:]; b = next(j for j in later if m[j][4] == m[a][4] and m[j][3] != m[a][3])
        if any((m[j][3], m[j][4]) == lane for j in later[:later.index(b)]): self.skipTest("the schedule has no such pair")
        self.assertTrue(self.judge(hold={a: b})["correct"])

    def test_retry_that_arrives_is_received(self):
        c = self.judge(retry=pick("dm", n=3)); self.assertTrue(c["correct"]); self.assertEqual((c["receivedAfterRetry"], c["undecryptable"], c["lost"]), (3, 3, 0))

    def test_file_that_never_came(self):
        i = pick("mixed", "I"); self.only(self.judge("mixed", no_file=i), mediaMissing=1); self.only(self.judge("mixed", quiet=False, no_file=i), mediaUnfinished=1)
        self.only(self.judge("mixed", bad_file=i), downloadFailed=1)  # the message itself is not lost

    def test_sums_hold_for_any_mixture(self):
        rng = random.Random(1); kinds = ("lose", "drop_in_server", "never_reach", "hang", "skip", "double", "retry")
        for n in range(40):
            name = rng.choice(list(EVENTS)); ids = list(analyze.messages(EVENTS[name])); f = {k: set(rng.sample(ids, min(len(ids), rng.randrange(6)))) for k in kinds}
            c = self.judge(name, rng.random() < .5, fail={i: "x timeout" for i in rng.sample(ids, min(len(ids), 4))}, **f); self.assertGreaterEqual(c["expected"], c["received"])

    def test_sums_notice_a_missing_message(self):
        c = self.judge(); c["received"] -= 1; self.assertFalse(analyze.adds_up(c))


class Rows(unittest.TestCase):
    def test_one_row_per_message_and_receiver(self):
        ev = EVENTS["dm"]; a, b, d = pick("dm", n=3); log = FakeClient(ev, never_reach=[a], fail={b: "read timeout at /tmp/secret"}, lose=[d]).log()
        table = {int(r.split("\t")[1]): r.split("\t") for r in analyze.rows("dm", ev, GROUPS, log, 0)}; self.assertEqual(len(table), len(analyze.messages(ev)))
        self.assertEqual((bool(table[a][8]), table[a][9], table[a][12]), (True, "", "")); self.assertEqual(table[b][8:], ["!timeout", "", "", "0", ""]); self.assertEqual((bool(table[d][10]), table[d][12]), (True, ""))


class Reasons(unittest.TestCase):
    def test_words(self):
        for text, want in (("ENOSPC: no space left on device, write", "no-space"), ("Upload timeout", "timeout"), ("context deadline exceeded", "timeout"), ("Media upload failed on all hosts", "upload"), ("Connection Closed", "connection"), ("read ECONNRESET", "connection"), ("no session record", "encryption"), ("", "other")):
            self.assertEqual(analyze.reason(text), want, text)

    def test_tidy_drops_paths_ids_and_keys(self):
        secret = ("ENOENT: open '/tmp/image3EB0AABBCCDDEEFF0011-enc' https://mmg.example.net/v/t62?auth=AbC to 15550100123@s.whatsapp.net:3 id 3EB0000000000000003C1F "
                  "key q83vEjRWeJASNFZ4kBI0VniQEjRWeJASNFZ4kBI0Vng= at 127.0.0.1:8443")
        out = analyze.tidy(secret)
        for x in ("/tmp", "3EB0", "example", "auth", "15550", "whatsapp", "q83v", "127.0"): self.assertNotIn(x, out)
        self.assertIn("ENOENT: open", out)


class Queue(unittest.TestCase):
    def queue(self, **faults):
        ev = EVENTS["dm"]; log = FakeClient(ev, **faults).log(); log.files = []; q = analyze.Queue(log, 15); q.expect(ev, GROUPS); return q

    def test_empty_at_once_when_all_arrived(self): self.assertTrue(self.queue().empty(0))

    def test_a_duplicate_does_not_stand_in_for_a_missing_message(self):
        a, b = pick("dm", n=2); self.assertFalse(self.queue(double=[a], lose=[b]).empty(0))

    def test_a_lost_message_ends_the_wait_after_the_client_reported_long_enough(self):
        q = self.queue(lose=pick("dm")); self.assertFalse(q.empty(100)); self.assertFalse(q.empty(114)); self.assertTrue(q.empty(115))

    def test_a_blocked_client_is_not_an_empty_queue(self):
        q = self.queue(lose=pick("dm")); self.assertFalse(any(q.empty(100) for _ in range(1000)))

    def test_an_unfinished_send_is_never_empty(self):
        q = self.queue(hang=pick("dm")); self.assertFalse(any(q.empty(n) for n in range(1000)))

    def test_late_start(self):
        ev = EVENTS["dm"]; end = 28000.0; log = FakeClient(ev).log(); self.assertEqual(round(analyze.late_start(ev, log, 0, end)), 0)
        log.start = {i: t + 1500 for i, t in log.start.items()}; self.assertAlmostEqual(analyze.late_start(ev, log, 0, end), 1500, delta=1)
        log.start = {}; self.assertEqual(analyze.late_start(ev, log, 0, end), float("inf"))


class Drain(unittest.TestCase):
    """The real waiting loop against a client that is still writing."""

    def drain(self, limit, beat, **faults):
        ev = EVENTS["dm"]; lines = FakeClient(ev, **faults).lines
        class Client: beats = 0
        with tempfile.TemporaryDirectory() as d:
            open(f"{d}/log", "w").write("".join(l + "\n" for l in lines[:-40])); log = analyze.Log([f"{d}/log"]); q = analyze.Queue(log, 3); q.expect(ev, GROUPS)
            r = run.Run({"n": 60}, None); r.client = Client; r.check = lambda: None; stop = threading.Event()
            def write():
                time.sleep(1.5); open(f"{d}/log", "a").write("".join(l + "\n" for l in lines[-40:]))
                while beat and not stop.wait(0.1): Client.beats += 1
            t = threading.Thread(target=write); t.start(); old = run.W["overload"]; run.W["overload"] = {**old, "drainLimitS": limit}
            try: return r.drain(q)
            finally: stop.set(); t.join(); run.W["overload"] = old; [f.close() for f in log.files]

    def test_waits_for_late_messages(self):
        x = self.drain(10, False); self.assertTrue(x["empty"]); self.assertGreater(x["waitedS"], 1.4)

    def test_stops_at_the_limit(self):
        x = self.drain(2, True, hang=pick("dm")); self.assertFalse(x["empty"]); self.assertLess(x["waitedS"], 4)

    def test_a_lost_message_does_not_hold_it_until_the_limit(self): self.assertTrue(self.drain(20, True, lose=pick("dm"))["empty"])


if __name__ == "__main__": unittest.main()
