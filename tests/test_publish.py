import copy, json, os, subprocess, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT]
import bench, publish

LOAD = {p: {k: 0 for k in ("stealCores", "otherCores")} for p in ("mixed", "dm", "group-32", "first-256")}


def phase(overloaded=False, why=None, **counts):
    return {"overloaded": overloaded, "waitedS": 1, "lateStartMs": 0, "counts": {**dict.fromkeys(bench.COUNTS, 0), "planned": 10, "started": 10, "accepted": 10, "expected": 20, "received": 20, **counts}, "failedWhy": why or {}}


def round_(n, **over):
    runs = [{"config": c, "at": i, "status": "ok", "correct": True, "metrics": {k: 10.0 if c == bench.CFG["reference"] else 5.0 for k in bench.METRICS}, "phases": {p: phase() for p in bench.PHASES},
             "load": LOAD, "serverLimited": [], "calibrationMs": 20} for i, c in enumerate(bench.order(bench.configs("main"), n))]
    r = {"schema": 2, "cell": "main", "round": n, "pinned": True, "machine": {"cpu": "Neoverse N2", "cores": 4}, "runs": runs}
    return {**r, "noise": bench.noise(r), **over}


def page(old=None, run_id=1, rounds=None):
    return publish.merge(old, *publish.comparison(rounds or [round_(0), round_(1)], [0, 1], "ubuntu-24.04-arm", run_id, "2026-12-28"))


class Publish(unittest.TestCase):
    def refused(self, f, *a): self.assertRaises(publish.Refused, f, *a)

    def test_good_page(self):
        p = page(); publish.PAGE(p, "p"); self.assertEqual(p["history"][0]["configs"]["zapo-node"]["ratio"]["dmP50"], [0.5, 0.5, 0.5])

    def test_history_grows_and_a_repeated_run_replaces_its_entry(self):
        p = page(page(page()), 2); self.assertEqual([e["runId"] for e in p["history"]], [1, 2]); publish.PAGE(p, "p")

    def test_incomplete_comparison(self):
        short = round_(1); short["runs"].pop()
        dead = round_(1); dead["runs"][0]["status"] = "server-stalled"
        ref = round_(1); next(r for r in ref["runs"] if r["config"] == bench.CFG["reference"])["status"] = "timeout"
        for rounds in ([round_(0)], [round_(0), short], [round_(0), dead], [round_(0), ref]): self.refused(page, None, 1, rounds)

    def test_a_library_that_fails_is_a_result(self):
        r = round_(1)
        for x in r["runs"]:
            if x["config"] == "zapo-bun": x.update(status="timeout", metrics=dict.fromkeys(bench.METRICS))
        p = page(None, 1, [round_(0), r]); publish.PAGE(p, "p"); self.assertEqual(p["history"][0]["configs"]["zapo-bun"]["messages"]["brokeOff"], 1)

    def test_overloaded_hides_no_count(self):
        r = round_(1); x = next(x for x in r["runs"] if x["config"] == "zapo-bun")
        x["phases"]["dm"] = phase(True, {"timeout": 2}, accepted=8, failed=2, received=15, notSent=2, notFinished=2, lost=1, lostAfterServer=1, outOfOrder=3); x["metrics"].update(dmP50=None, dmP99=None)
        p = page(None, 1, [round_(0), r]); publish.PAGE(p, "p"); m = p["history"][0]["configs"]["zapo-bun"]["messages"]
        self.assertEqual((m["overloaded"], m["counts"]["lost"], m["counts"]["notSent"], m["counts"]["outOfOrder"]), ({"dm": 1}, 1, 2, 3)); self.assertEqual(p["latest"]["main"]["phases"]["zapo-bun"]["dm"]["failedWhy"], {"timeout": 2})

    def test_counts_that_do_not_add_up_are_refused(self):
        r = round_(1); r["runs"][0]["phases"]["dm"] = phase(received=19); self.refused(page, None, 1, [round_(0), r])

    def test_rounds_from_before_the_overload_rule_are_not_read(self):
        with tempfile.TemporaryDirectory() as d:
            json.dump({**round_(0), "schema": 1}, open(f"{d}/main-0.json", "w")); self.assertEqual(bench.load(d), [])

    def test_everything_unknown_is_refused(self):
        def bad(change):
            p = copy.deepcopy(page()); change(p); self.refused(publish.PAGE, p, "p")
        e = lambda p: p["history"][0]
        bad(lambda p: p.update(extra=1)); bad(lambda p: e(p).update(note="x")); bad(lambda p: e(p).update(runner="self-hosted")); bad(lambda p: e(p).update(cpus=["<b>"])); bad(lambda p: e(p).update(date="today"))
        bad(lambda p: e(p)["configs"].update(other={})); bad(lambda p: e(p)["versions"].update(zapo="a b")); bad(lambda p: e(p)["configs"]["zapo-node"]["value"].update(dmP50="5"))
        bad(lambda p: e(p)["configs"]["zapo-node"]["value"].update(dmP50=float("nan"))); bad(lambda p: e(p)["configs"]["zapo-node"]["value"].update(dmP50=True)); bad(lambda p: p["latest"]["main"]["rounds"][0]["runs"][0].update(status="log text"))
        bad(lambda p: p["latest"]["main"]["rounds"][0]["noise"].append({"code": "log text", "config": None, "value": None}))

    def test_a_missing_broken_or_huge_page_stops_everything(self):
        with tempfile.TemporaryDirectory() as d:
            self.refused(publish.previous, f"{d}/none")
            for raw in ("", "<html>", "{}", "[]", " " * (publish.MAX_BYTES + 1)):
                open(f"{d}/x", "w").write(raw); self.refused(publish.previous, f"{d}/x")

    def test_nothing_is_written_when_refused(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(f"{d}/r"); json.dump(round_(0), open(f"{d}/r/main-0.json", "w"))
            r = subprocess.run([sys.executable, "-B", f"{ROOT}/publish.py", "--rounds", f"{d}/r", "--expected", "[0,1]", "--runner", "ubuntu-24.04-arm", "--run-id", "1", "--new-page", "--out", f"{d}/site"], capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0); self.assertIn("nothing is published", r.stderr); self.assertFalse(os.path.exists(f"{d}/site"))


if __name__ == "__main__": unittest.main()
