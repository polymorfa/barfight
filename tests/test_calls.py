"""python3 -m unittest tests/test_calls.py"""
import json, os, re, sys, tempfile, unittest, unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, f"{ROOT}/sets"]
import bench, calls

REFERENCE, SERVER = bench.CFG["reference"], bench.CFG["server"]

SIDE = {"offered": 100, "submitted": 100, "verified": 99, "repeated": 0, "lateFeed": 0, "firstAudioMs": 400.0, "ordered": True, "wrongSide": False, "silent": False, "private": 1}


def result(**over): return {"status": "ok", "correct": True, "cpuMsPerCallSecond": 90, "idleMB": 50, "peakMB": 90, "private": "x", "errors": [], "audio": {"delayP50Ms": 120, "missing": 1, "offered": 100, "directions": [SIDE, SIDE], "private": 1}, **over}


class Calls(unittest.TestCase):
    def test_a_run_that_ended_early_names_known_lines_of_the_library_and_nothing_else(self):
        line = "Companion prekey message with an unverifiable ADV identity; requesting retry"
        c = calls.clean({"status": "client-died", "why": f"no first message exit=2 1 warn {line} private words"})
        self.assertIn(line, c["lines"]); self.assertIn("exit=2", c["lines"]); self.assertNotIn("private", json.dumps(c)); self.assertNotIn(line, calls.clean({"status": "ok", "why": line})["lines"])

    def test_the_basis_of_the_message_results_is_untouched(self):
        before = bench.basis("ubuntu-24.04-arm"); b = calls.basis("ubuntu-24.04-arm")
        self.assertEqual({k: b[k] for k in ("workload", "images")}, {k: before[k] for k in ("workload", "images")}); self.assertIn("setCode", b); self.assertEqual(before, bench.basis("ubuntu-24.04-arm"))

    def test_the_versions_are_those_of_the_message_results(self):
        libs = bench.PINS["libraries"]; read = lambda f: open(f"{ROOT}/sets/calls/{f}").read()
        for lib in ("whatsmeow", "hypermeow"): self.assertIn(f"\t{libs[lib]['package']} {libs[lib]['version']}\n", read(f"go/{lib}.mod"))
        self.assertIn(f'name = "whatsapp-rust"\nversion = "{libs["whatsapp-rust"]["version"]}"', read("rust/Cargo.lock"))
        for folder, lib in (("baileys", "baileys-7.3.0"), ("zapo", "zapo")):
            lock = json.loads(read(f"node/{folder}/package-lock.json"))["packages"]; self.assertEqual(lock[f"node_modules/{libs[lib]['package']}"]["version"], libs[lib]["version"]); self.assertTrue(all("integrity" in v for k, v in lock.items() if k))

    def test_only_known_numbers_and_texts_leave_the_container(self):
        c = calls.clean(result(errors=[{"text": "warn ICE failed for private", "n": 1}])); self.assertNotIn("private", json.dumps(c)); self.assertEqual(c["lines"], ["ICE"]); self.assertEqual(c["directions"][0]["verified"], 99); self.assertIs(c["directions"][0]["ordered"], True)
        self.assertEqual(calls.clean({"status": "private"})["status"], "client-died")

    def test_the_server_with_calls_is_a_pin_of_its_own(self):
        before = dict(bench.CFG["server"])
        try:
            with unittest.mock.patch.dict(calls.SET, {"server": None}), self.assertRaises(SystemExit): calls.pin()
            with unittest.mock.patch.dict(calls.SET, {"server": {"file": "other"}}): calls.pin(); self.assertEqual(bench.CFG["server"]["file"], "other")
        finally: bench.CFG["server"] = before; bench.CFG["reference"] = REFERENCE
        if calls.SET["server"]:
            self.assertTrue(re.fullmatch(r"[0-9a-f]{40}", calls.SET["server"]["commit"]) and re.fullmatch(r"[0-9a-f]{64}", calls.SET["server"]["sha256"])); self.assertNotEqual(calls.SET["server"]["sha256"], before["sha256"])

    def test_a_round_runs_every_library_in_both_lengths(self):
        ran = []
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch("builtins.print"), unittest.mock.patch.object(calls, "one", lambda *a: ran.append(a) or result()), unittest.mock.patch.object(bench, "server_id", lambda: None), unittest.mock.patch.object(bench, "machine", dict):
            try: calls.round_(type("A", (), {"configs": "all", "out": d, "calls": 1, "round": 3, "network": "none", "seconds": [6, 30], "runner": "ubuntu-24.04-arm"}))
            finally: bench.CFG["server"], bench.CFG["reference"] = SERVER, REFERENCE
            self.assertEqual(len(json.load(open(f"{d}/calls-1-3-none.json"))["runs"]), 16)
        for seconds in (6, 30): self.assertEqual({a[0] for a in ran if a[2] == seconds}, set(calls.SET["configs"])); self.assertEqual(sum(a[0] == calls.SET["reference"] for a in ran if a[2] == seconds), 2)

    def test_a_full_run_is_1_and_5_calls_with_the_same_rounds(self):
        with unittest.mock.patch("builtins.print") as p, unittest.mock.patch.dict(os.environ): os.environ.pop("GITHUB_OUTPUT", None); calls.plan(type("A", (), {"calls": "all", "rounds": 8, "first": 0}))
        jobs = json.loads(p.call_args[0][0].split("=", 1)[1]); self.assertEqual({(j["calls"], j["round"]) for j in jobs}, {(c, r) for c in (1, 5) for r in range(8)}); self.assertEqual(len(jobs), 16)
        for calls_, rounds in (("7", 1), ("1", 0), ("1", 17)):
            with self.assertRaises(SystemExit): calls.plan(type("A", (), {"calls": calls_, "rounds": rounds, "first": 0}))

    def test_the_report_compares_inside_a_round_and_names_what_was_late_or_disturbed(self):
        run = lambda c, cpu, late=300, **k: {"config": c, "seconds": 30, **calls.clean(result(cpuMsPerCallSecond=cpu, **k)) | {"audio": {**calls.clean(result())["audio"], "delayP99Ms": late}}}
        with tempfile.TemporaryDirectory() as d:
            for n, f in enumerate((1, 3)): json.dump({"set": "calls", "calls": 5, "round": n, "network": "none", "machine": {"cpu": "N2"}, "runs": [run(calls.SET["reference"], 40 * f), run(calls.SET["reference"], 40 * f), run("whatsmeow", 20 * f, late=401 if n else 400, stealCores=0.5 if n else 0)]}, open(f"{d}/{n}.json", "w"))
            with unittest.mock.patch("builtins.print"): calls.report(type("A", (), {"dir": d, "out": f"{d}/r.md"}))
            t = open(f"{d}/r.md").read()
        self.assertIn("| whatsmeow | 0.50 (0.50 to 0.50)× |", t); self.assertIn("round 0, N2: nothing to report", t); self.assertIn("round 1, N2: whatsmeow: taken by the host 0.50 cores, overloaded", t)

    def test_the_report_shows_runs_that_failed(self):
        with tempfile.TemporaryDirectory() as d:
            json.dump({"set": "calls", "calls": 1, "round": 0, "network": "none", "runs": [{"config": "zapo/node", "seconds": 6, **calls.clean(result())}, {"config": "whatsmeow", "seconds": 6, **calls.clean({"status": "client-died", "why": "no answer"})}]}, open(f"{d}/a.json", "w"))
            with unittest.mock.patch("builtins.print"): calls.report(type("A", (), {"dir": d, "out": f"{d}/r.md"}))
            t = open(f"{d}/r.md").read()
        self.assertIn("| zapo/node | 1, 1 | 99.0 % | 90.0 |", t); self.assertIn("client-died, no answer", t)


if __name__ == "__main__": unittest.main()
