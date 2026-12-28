"""python3 -m unittest discover tests"""
import json, os, sys, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, f"{ROOT}/harness"]
import analyze, bench, schedule

W = json.load(open(f"{ROOT}/harness/workload.json"))
SPEC = [(p["name"], p["warmS"], p["windowS"], p["rate"]) for p in W["phases"]]


def fake(values, **over):
    """A complete round with made-up numbers: {config: factor}."""
    load = {p: {k: 0 for k in ("stealCores", "otherCores")} for p in ("mixed", "dm", "group-32", "first-256")}
    runs = [{"config": c, "status": "ok", "metrics": {k: 10 * values.get(c, 1) for k in bench.METRICS}, "load": load, "serverLimited": [], "calibrationMs": 20} for c in bench.order(bench.configs("main"), 0)]
    return {"runs": runs, **over}


class Order(unittest.TestCase):
    def test_every_library_once_and_the_reference_twice(self):
        names = bench.configs("main")
        for r in range(40):
            o = bench.order(names, r)
            self.assertEqual(sorted(o), sorted(names + [bench.CFG["reference"]]))
            a, b = [i for i, x in enumerate(o) if x == bench.CFG["reference"]]
            self.assertGreaterEqual(b - a, 4)

    def test_each_library_starts_a_round_equally_often(self):
        names = bench.configs("main"); first = [bench.order(names, r)[0] for r in range(len(names))]
        self.assertEqual(sorted(first), sorted(names))

    def test_builds_that_are_not_released_stay_out(self):
        self.assertFalse([c for c in bench.configs("main") if "7.4.0" in c]); self.assertEqual(sum("7.4.0" in c for c in bench.CFG["configs"]), 4)


class Schedule(unittest.TestCase):
    def test_same_seed_same_schedule(self):
        self.assertEqual(schedule.phases(W, 60, SPEC), schedule.phases(W, 60, SPEC))

    def test_first_messages_go_to_groups_nobody_wrote_to(self):
        groups, prime, phases = schedule.phases(W, 200, SPEC)
        first = {e[4] for name, _, _, ev in phases if name == "first-256" for e in ev}
        before = {e[4] for e in prime} | {e[4] for name, _, _, ev in phases if name != "first-256" for e in ev}
        self.assertEqual(len(first), 8); self.assertFalse(first & before)
        self.assertTrue(all(groups[int(g[1:])]["size"] == 256 for g in first))


class Judge(unittest.TestCase):
    def judge(self, lines):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".log") as f:
            f.write("".join(l + "\n" for l in lines)); f.flush()
            log = analyze.Log([f.name]); log.read()
        return analyze.judge([[1, 0.0, "D", 0, "d1", 0, 20, -1], [2, 5.0, "D", 0, "d1", 0, 20, -1]], [], log)

    def test_all_arrived(self):
        self.assertTrue(self.judge(["S 1 0 0", "R 1 1 10 1 0 T", "R 1 2 11 1 0 T"])["correct"])

    def test_lost_doubled_and_swapped(self):
        self.assertEqual(self.judge(["R 1 1 10 1 0 T"])["lost"], 1)
        self.assertEqual(self.judge(["R 1 1 10 1 0 T", "R 1 1 10 1 0 T", "R 1 2 11 1 0 T"])["duplicated"], 1)
        self.assertEqual(self.judge(["R 1 2 10 1 0 T", "R 1 1 11 1 0 T"])["outOfOrder"], 1)
        self.assertEqual(self.judge(["U 1 1 9", "R 1 1 10 1 0 T", "R 1 2 11 1 0 T"])["undecryptable"], 1)


class Report(unittest.TestCase):
    def test_ratio_is_against_the_same_round(self):
        r = bench.ratios(fake({"zapo-node": 0.5})); self.assertAlmostEqual(r["zapo-node"]["dmP50"], 0.5); self.assertNotIn(bench.CFG["reference"], r)

    def test_noise_is_named(self):
        self.assertEqual(bench.noise(fake({})), [])
        x = fake({}); x["runs"][3] = {**x["runs"][3], "calibrationMs": 30}; self.assertEqual(bench.noise(x)[0]["code"], "coreSpeed")
        x = fake({}); x["runs"][2] = {**x["runs"][2], "load": {"dm": {"stealCores": 0.5, "otherCores": 0}}}; self.assertEqual(bench.noise(x)[0]["code"], "stealCores")

    def test_only_known_values_leave_the_container(self):
        c = bench.clean({"status": "<script>", "why": "secret", "extra": "secret", "peakMB": "secret", "serverLimited": ["secret", "dm"], "phases": {"dm": {"latency": {"p50": 1.5}}}, "correctness": {"dm": {"lost": 2, "expected": 9}}})
        self.assertNotIn("secret", json.dumps(c)); self.assertEqual((c["status"], c["metrics"]["dmP50"], c["faults"]["lost"], c["serverLimited"]), ("client-died", 1.5, 2, ["dm"]))


class Refuse(unittest.TestCase):
    def test_other_runners_cells_and_sizes(self):
        import argparse
        for over in ({"runner": "ubuntu-24.04-16core"}, {"runner": "self-hosted"}, {"cell": "stores"}, {"cell": "x"}, {"rounds": 17}, {"rounds": 0}):
            with self.assertRaises(SystemExit): bench.plan(argparse.Namespace(**{"runner": "ubuntu-24.04-arm", "cell": "main", "rounds": 1, "first": 0, **over}))


if __name__ == "__main__": unittest.main()
