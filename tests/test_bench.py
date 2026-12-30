"""python3 -m unittest discover tests"""
import base64, copy, gzip, json, os, sys, unittest, unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, f"{ROOT}/harness"]
import analyze, bench, schedule

W = json.load(open(f"{ROOT}/harness/workload.json"))
SPEC = schedule.spec(W, 250)


def fake(values, **over):
    """A complete round with made-up numbers: {config: factor}."""
    load = {p: {k: 0 for k in ("stealCores", "otherCores")} for p in ("mixed", "dm", "group-32", "first-256")}
    runs = [{"config": c, "status": "ok", "phases": {}, "metrics": {k: 10 * values.get(c, 1) for k in bench.METRICS}, "load": load, "serverLimited": [], "calibrationMs": 20} for c in bench.order(bench.configs("conns-250"), 0)]
    return {"runs": runs, **over}


class Order(unittest.TestCase):
    def test_every_library_once_and_the_reference_twice(self):
        names = bench.configs("conns-250")
        for r in range(40):
            o = bench.order(names, r)
            self.assertEqual(sorted(o), sorted(names + [bench.CFG["reference"]]))
            a, b = [i for i, x in enumerate(o) if x == bench.CFG["reference"]]
            self.assertGreaterEqual(b - a, 4)

    def test_the_reference_runs_once_with_500_connections(self):
        self.assertEqual([bench.references({"cell": c}) for c in bench.ready()], [2, 2, 1]); self.assertEqual(bench.references({"cell": "conns-250", "part": "bun"}), 1); names = bench.configs("conns-500")
        for r in range(20): self.assertEqual(sorted(bench.order(names, r, 1)), sorted(names))

    def test_the_time_of_every_direct_message_is_kept_as_a_number(self):
        self.assertEqual(bench.clean({"samples": {"dm": [1.234, "x", None, 2], "other": [3]}})["samples"], {"dm": [1.23, 2.0]}); self.assertEqual(bench.clean({})["samples"], {})

    def test_each_library_starts_a_round_equally_often(self):
        names = bench.configs("conns-250"); first = [bench.order(names, r)[0] for r in range(len(names))]
        self.assertEqual(sorted(first), sorted(names))

    def test_a_build_that_is_not_released_is_marked_and_has_a_full_commit(self):
        self.assertEqual([c for c, x in bench.CFG["configs"].items() if x.get("upcoming")], [c for c, x in bench.CFG["configs"].items() if bench.PINS["libraries"][x["lib"]]["source"] == "git"])
        on = {c["lib"] for c in bench.CFG["configs"].values() if "notReady" not in c}; builds = [x for x in bench.PINS["libraries"].values() if x["source"] == "git"]
        for k, x in bench.PINS["libraries"].items(): self.assertRegex(x["commit"] if x["source"] == "git" and k in on else "0" * 40, "^[0-9a-f]{40}$")
        self.assertEqual(len({(x["version"], x.get("build")) for x in builds}), len(builds)); self.assertEqual(bench.PINS["libraries"]["baileys-7.4.0"]["commit"][:12], "b60d64ce32d5")  # the build with published results


class Stops(unittest.TestCase):
    def test_the_reason_is_one_of_a_few_texts(self):
        self.assertEqual([bench.stopped({"why": w}) for w in ("two groups with one address", "groups: HTTP Error 400: secret", "/a/b: secret", "", None)], ["two groups with one address", "the request 'groups' failed", "not known", "not known", "not known"])


class Repeats(unittest.TestCase):
    STOP = {"status": "server-error", "why": bench.REPEAT}; OK = {"status": "ok"}

    def tries(self, *results):
        """What bench.measure returns when the runs end like this, and how many were started."""
        import argparse
        left = list(results)
        with unittest.mock.patch.object(bench, "one", lambda *a: left.pop(0)): r = bench.measure("zapo-node", argparse.Namespace(diagnose=False, cell="conns-50"))
        return *r, len(results) - len(left)

    def test_only_the_recorded_reason_repeats_and_only_once(self):
        self.assertEqual(self.tries(self.STOP, self.OK), (self.OK, bench.REPEAT, 2)); self.assertEqual(self.tries(self.STOP, self.STOP, self.OK), (self.STOP, bench.REPEAT, 2)); self.assertEqual(self.tries(self.OK, self.OK), (self.OK, None, 1))
        for other in ({"status": "server-error", "why": "groups: timed out"}, {"status": "server-error"}, {"status": "server-stalled", "why": "no answer"}, {"status": "client-died", "why": bench.REPEAT}, {**self.STOP, "phases": {"dm": {}}}, {"status": "ok", "correct": False}):
            self.assertEqual(self.tries(other, self.OK), (other, None, 1))


class Choice(unittest.TestCase):
    def test_names_and_pinned_versions(self):
        self.assertIsNone(bench.choice("all")); self.assertEqual(bench.choice(" hypermeow, zapo@1.14.0 "), ["zapo", "hypermeow"]); self.assertIsNone(bench.choice(",".join({c["lib"] for c in bench.CFG["configs"].values() if "notReady" not in c and "extra" not in c})))

    def test_the_reference_runs_twice_beside_every_choice(self):
        for libs in (["hypermeow"], ["zapo"], ["baileys-7.3.0"], ["zapo", "whatsmeow"], ["zapo", "whatsmeow", "hypermeow"]):
            names = bench.configs("conns-250", libs)
            for r in range(8):
                o = bench.order(names, r); self.assertEqual(sorted(o), sorted(names + [bench.CFG["reference"]])); a, b = [i for i, x in enumerate(o) if x == bench.CFG["reference"]]; self.assertGreater(b - a, 1)


class Diagnose(unittest.TestCase):
    def test_only_known_texts_and_numbers(self):
        rows = ["prime\t7\tG\t3\tg2\t5\t10.0\t11.0\t12.0\t13.0\t14.0\t1\t", "prime\t7\tG\t3\tg2\t6\t10.0\t11.0\t12.0\t13.0\t14.0\t1\t20.0", "prime\t8\tD\t3\td2\t2\t10.0\t11.0\t!other\t\t\t0\t"]
        r = {"errors": [{"text": "error | send failed | the connection bound to this operation has retired", "n": 1}, {"text": "warn | secret words | more", "n": 3}, {"text": "warn | retry outbound store at capacity, evicting oldest | ", "n": 2}], "records": base64.b64encode(gzip.compress("\n".join(rows).encode())).decode()}
        d = bench.diagnose(r); self.assertEqual(d["lines"], {"send failed | the connection bound to this operation has retired": 1, "other": 3, "retry outbound store at capacity, evicting oldest": 2})
        self.assertEqual([(x["id"], x["receiver"], x["receivers"], x["times"], x["accepted"]) for x in d["missing"]], [(7, 5, 2, 1, 12.0), (8, 2, 1, 0, None)]); self.assertNotIn("secret", json.dumps(d)); self.assertEqual(bench.diagnose({}), {"lines": {}, "missing": [], "confirmed": {}})
        self.assertEqual(d["confirmed"], {"prime 2-31": {"messages": 1, "receivers": 2, "early": 0, "again": 0, "hand": [1.0, 1.0], "confirm": [-1.0, -1.0]}})


class Schedule(unittest.TestCase):
    def test_same_seed_same_schedule(self):
        self.assertEqual(schedule.phases(W, 50, SPEC), schedule.phases(W, 50, SPEC))

    def test_first_messages_go_to_groups_nobody_wrote_to(self):
        groups, prime, phases = schedule.phases(W, 250, SPEC)
        first = {e[4] for name, _, _, ev in phases if name == "first-256" for e in ev}
        before = {e[4] for e in prime} | {e[4] for name, _, _, ev in phases if name != "first-256" for e in ev}
        self.assertEqual(len(first), 8); self.assertFalse(first & before)
        self.assertTrue(all(groups[int(g[1:])]["size"] == 256 for g in first))


class Report(unittest.TestCase):
    def test_ratio_is_against_the_same_round(self):
        r = bench.ratios(fake({"zapo-node": 0.5})); self.assertAlmostEqual(r["zapo-node"]["dmP50"], 0.5); self.assertNotIn(bench.CFG["reference"], r)

    def test_noise_is_named(self):
        self.assertEqual(bench.noise(fake({})), [])
        x = fake({}); x["runs"][3] = {**x["runs"][3], "calibrationMs": 30}; self.assertEqual(bench.noise(x)[0]["code"], "coreSpeed")
        x = fake({}); x["runs"][2] = {**x["runs"][2], "load": {"dm": {"stealCores": 0.5, "otherCores": 0}}}; self.assertEqual(bench.noise(x)[0]["code"], "stealCores")

    def test_only_known_values_leave_the_container(self):
        c = bench.clean({"status": "<script>", "why": "secret", "extra": "secret", "peakMB": "secret", "serverLimited": ["secret", "dm"], "phases": {"dm": {"latency": {"p50": 1.5}}}, "correctness": {"dm": {"lost": 2, "expected": 9, "failedWhy": {"timeout": 1, "/secret": 4}, "disorder": [{"stage": "secret", "kind": "D", "chat": "dsecret", "sender": "secret", "retry": "secret"}]}, "secret": {}}})
        self.assertNotIn("secret", json.dumps(c)); self.assertEqual((c["status"], c["metrics"]["dmP50"], bench.total(c, "lost"), c["serverLimited"], c["phases"]["dm"]["failedWhy"]), ("client-died", 1.5, 2, ["dm"], {"timeout": 1}))


class Overload(unittest.TestCase):
    def raw(self):
        zero = {**dict.fromkeys(analyze.COUNTS, 0), "failedWhy": {}}
        return {"status": "ok", "phases": {"dm": {"overloaded": True, "latency": {"p50": 9000, "p99": 9000}, "cpuMsPerMessage": 3}, "group-32": {"overloaded": False, "latency": {"p50": 5, "p99": 9}, "cpuMsPerMessage": 1}},
                "correctness": {"dm": {**zero, "planned": 9, "started": 9, "accepted": 7, "failed": 2, "failedWhy": {"no-space": 2}, "expected": 9, "received": 5, "notSent": 2, "lost": 1, "lostInServer": 1, "notFinished": 1, "outOfOrder": 1}, "group-32": zero}}

    def test_hides_latency_and_ratio_but_no_count(self):
        c = bench.clean(self.raw()); self.assertIsNone(c["metrics"]["dmP50"]); self.assertEqual(c["metrics"]["groupP50"], 5); self.assertEqual(c["metrics"]["cpuDm"], 3)
        self.assertEqual([bench.total(c, k) for k in ("lost", "notSent", "notFinished", "outOfOrder")], [1, 2, 1, 1]); self.assertEqual(c["phases"]["dm"]["failedWhy"], {"no-space": 2})
        r = fake({}); i = next(i for i, x in enumerate(r["runs"]) if x["config"] == "zapo-node"); r["runs"][i] = {**r["runs"][i], "phases": c["phases"]}
        q = bench.ratios(r)["zapo-node"]; self.assertNotIn("dmP50", q); self.assertNotIn("cpuDm", q); self.assertIn("groupP50", q); self.assertEqual(bench.noise(r)[0]["code"], "lostInServer")

    def test_an_overloaded_reference_gives_no_ratio(self):
        c = bench.clean(self.raw()); r = fake({})
        for x in r["runs"]:
            if x["config"] == bench.CFG["reference"]: x["phases"] = c["phases"]; x["metrics"] = {**x["metrics"], "dmP50": None}
        self.assertNotIn("dmP50", bench.ratios(r)["zapo-node"]); self.assertIn("groupP50", bench.ratios(r)["zapo-node"]); bench.noise(r); bench.reference_gap([r])

    def test_the_report_shows_state_counts_and_reasons(self):
        import argparse, contextlib, io, tempfile
        c = bench.clean(self.raw()); r = fake({}); r.update(schema=2, cell="conns-250", round=0, machine={"cpu": "x", "cores": 4})
        for x in r["runs"]:
            if x["config"] == "zapo-node": x["phases"] = c["phases"]; x["metrics"] = {**x["metrics"], "dmP50": None}
        r["noise"] = bench.noise(r)
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()) as out:
            json.dump(r, open(f"{d}/x-0.json", "w")); bench.report(argparse.Namespace(dir=d, out=None))
        text = out.getvalue(); row = next(l for l in text.split("\n") if l.startswith("| zapo-node | 1 |"))
        self.assertEqual(row, "| zapo-node | 1 | 0 | 9 | 5 | 0 | 1 | 2 | 1 | 0 | 0 | 1 | 0 | 0 |"); self.assertIn("| overloaded |", text); self.assertIn("no-space 2", text); self.assertIn("zapo-node was **overloaded** in the phase dm in 1 of 1", text)

    def test_the_limits_are_the_same_for_all(self):
        self.assertEqual(W["overload"], {"drainLimitS": 180, "stallBeats": 15, "lateStartMs": 1000}); self.assertFalse([c for c in [*bench.CFG["configs"].values(), *bench.CFG["cells"].values()] if "overload" in c or "tmpMB" in c])

    def test_tmp_holds_the_media_of_the_largest_phase_three_times(self):
        for cell in bench.ready():
            n = bench.CFG["cells"][cell]["n"]
            most = max(sum(W["mediaBytes"][{"I": "image", "V": "video", "F": "document"}[e[2]]] for e in ev if e[2] in "IVF") for _, _, _, ev in schedule.phases(W, n, schedule.spec(W, n))[2])
            self.assertLess(3 * most, bench.CFG["tmpMB"] * 1048576)


class Server(unittest.TestCase):
    def test_no_key_no_server(self):
        os.environ.pop("TEST_SERVER_KEY", None)
        with self.assertRaises(SystemExit) as e: bench.server(None)
        self.assertEqual(str(e.exception), "the test server's key is missing")

    def test_a_result_names_what_it_was_measured_with(self):
        b = bench.basis("ubuntu-24.04-arm"); self.assertEqual(set(b), {"workload", "harness", "server", "images", "runner"}); self.assertEqual(b, bench.basis("ubuntu-24.04-arm", bench.CFG["server"]["image"][0]))
        self.assertEqual(bench.basis("ubuntu-24.04-arm", "sha256:0")["server"], "other")

    def test_log_lines_leave_only_as_known_words(self):
        c = bench.clean({"errors": [{"text": "error | stream errored out | secret", "n": 20}, {"text": "secret", "n": 2}, {"text": "warn | other secret", "n": 1}]}); self.assertEqual(c["logLines"], {"stream errored out": 20, "other": 3})


def job(name, at, conclusion="success", step=bench.PLACE, n=1): return {"id": n, "name": name, "steps": [{"name": "Set up job", "started_at": "0", "conclusion": "success"}, {"name": step, "started_at": at, "conclusion": conclusion}]}


class Wave(unittest.TestCase):
    def test_more_jobs_than_rounds_and_all_sizes_start_together(self):
        jobs = bench.jobs_for({"conns-50": 6, "conns-250": 6, "conns-500": 6}, ["zapo"], 700)
        self.assertEqual(len(jobs), 36); self.assertEqual({(j["cell"], j["round"]) for j in jobs[:18]}, {(c, 700 + k) for c in bench.ready() for k in range(6)}); self.assertEqual(jobs[0]["cell"], "conns-500")
        self.assertLessEqual(3 * bench.CFG["rounds"]["default"], bench.CFG["rounds"]["maxParallel"])

    def test_only_the_time_of_arrival_gives_a_place(self):
        jobs = [job("round conns-50 3", "2026-01-01T00:00:09Z"), job("round conns-50 1", "2026-01-01T00:00:07Z", None), job("round conns-50 2", None, "skipped"), job("round conns-500 1", "2026-01-01T00:00:01Z"), job("round conns-50 4", "2026-01-01T00:00:07Z", n=0), {"id": 9, "name": "round conns-50 5"}]
        self.assertEqual(bench.in_order(jobs, "round conns-50 "), ["round conns-50 4", "round conns-50 1", "round conns-50 3"])

    def test_a_job_measures_when_github_does_not_answer(self):
        import argparse, contextlib, io
        with contextlib.redirect_stdout(io.StringIO()) as out, unittest.mock.patch.object(bench.time, "sleep"), unittest.mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "a/b", "GITHUB_RUN_ID": "1", "GH_TOKEN": "x"}), unittest.mock.patch.object(bench.urllib.request, "urlopen", side_effect=OSError):
            os.environ.pop("GITHUB_OUTPUT", None); bench.place(argparse.Namespace(wave="round", name="conns-50", round=1, need=6))
        self.assertIn("go=yes", out.getvalue())

    def second(self, rounds, need=6):
        import argparse, contextlib, io, tempfile
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()) as out:
            os.environ.pop("GITHUB_OUTPUT", None)
            for k, r in enumerate(rounds): json.dump({"schema": 2, "cell": "conns-250", "round": k, "noise": [], **r}, open(f"{d}/{k}.json", "w"))
            bench.more(argparse.Namespace(dir=d, libraries="zapo", jobs=json.dumps(bench.jobs_for({"conns-250": need}, ["zapo"], 100))))
        return json.loads(next(l for l in out.getvalue().split("\n") if l.startswith("jobs="))[5:])

    def test_the_second_wave_only_where_it_is_needed(self):
        calm, wild = [fake({"zapo-node": .5 + k / 100}) for k in range(6)], [fake({"zapo-node": .3 + k / 10}) for k in range(6)]
        self.assertEqual(self.second(calm), []); self.assertEqual({j["need"] for j in self.second(wild)}, {6}); self.assertEqual({j["need"] for j in self.second(calm[:4])}, {2}); self.assertEqual({j["need"] for j in self.second([])}, {6})
        self.assertGreater(min(j["round"] for j in self.second(wild)), 111); self.assertEqual(self.second(wild[:1], 1), [])
        busy = copy.deepcopy(wild); x = next(x for x in busy[0]["runs"] if x["config"] == bench.CFG["reference"]); PHASE = lambda over: {"overloaded": over}
        x["phases"] = {p: PHASE(True) for p in set(bench.PHASE_OF.values())}; self.assertEqual({j["need"] for j in self.second(busy)}, {6})  # memory has no part of its own and still decides
        with unittest.mock.patch.dict(bench.CFG["secondWave"], metrics=["dmP50"]): self.assertEqual(self.second(busy), []); self.assertEqual({j["need"] for j in self.second(wild)}, {6})

    def test_a_new_build_is_compared_directly_with_the_one_before(self):
        new, mid, old = "baileys-7.4.0-build-3", "baileys-7.4.0-build-3-default", "baileys-7.4.0-build-2"; libs = bench.choice("usual"); R = []
        for k in range(6):
            r = {**fake({}), "cell": "conns-250", "round": k}; r["runs"] = [{**r["runs"][0], "config": f"{b}-{rt}", "phases": {}, "metrics": {**{m: 10 * (3 + k) for m in bench.METRICS}, **more}} for b, more in ((old, {}), (mid, {"connectS": 14 * (3 + k), "peakMB": 10.2 * (3 + k), "idleMB": 8 * (3 + k), "dmP99": 10 * (3 + k) * (3 if k % 2 else .5)})) for rt in ("node", "bun")]; R.append(r)
        rows = {(rt, k): (g, lo, hi) for _, rt, k, g, lo, hi, _ in bench.against(R, mid, old)}; self.assertAlmostEqual(rows["node", "connectS"][0], 1.4); text = "\n".join(bench.versus(R)); worse = text.split("**Worse")[1].split("**Better")[0]
        self.assertIn("| 250 | node | Connect all | +40.0 % |", worse); self.assertNotIn("Peak memory", worse); self.assertNotIn("p99", worse); self.assertNotIn("Idle", worse); self.assertIn("Idle memory | -20.0 %", text.split("**Better")[1])  # 2% is the same, and a wild value is chance
        self.assertLess(text.index("**Worse"), text.index("**Better")); self.assertNotIn(f"## {new} against", text)  # only what was measured
        self.assertIn("Too few rounds", "\n".join(bench.versus(R[:2]))); self.assertNotIn("Worse", "\n".join(bench.versus(R[:2])))
        R[0]["runs"][0]["phases"] = {"dm": {"overloaded": True}}; self.assertEqual({n for _, rt, k, *_, n in bench.against(R, mid, old) if (rt, k) == ("node", "dmP50")}, {5})
        self.assertEqual(set(bench.configs("conns-250")) & {f"{b}-{rt}" for b in (mid, old) for rt in ("node", "bun")}, set()); self.assertIn(old, libs)

    def test_the_range(self): self.assertAlmostEqual(bench.half_range([1, 1.1, .9, 1, 1.05, .95]), .0772, 3); self.assertEqual(bench.half_range([1]), bench.math.inf); self.assertEqual(bench.half_range([2, 2, 2]), 0)

    def test_the_quick_check_measures_each_runtime_beside_the_reference(self):
        jobs = bench.jobs_for({"conns-250": 6}, bench.choice("usual"), 0, bench.PARTS["quick"]); self.assertEqual(len(jobs), 24); self.assertEqual({j["name"] for j in jobs}, {"conns-250 node", "conns-250 bun"})
        for part in bench.PARTS["quick"]: names = bench.configs("conns-250", bench.choice("usual"), part); self.assertEqual({bench.CFG["configs"][c]["runtime"] for c in names if c != bench.CFG["reference"]}, {part}); self.assertEqual(len(names), 5)

    def test_the_phases_follow_the_size(self):
        self.assertEqual({len(schedule.spec(W, n)) for n in (20, 50, 250, 500, 1000)}, {4}); self.assertEqual(schedule.spec(W, 20), schedule.spec(W, 50)); self.assertLess(sum(x[2] for x in schedule.spec(W, 250, True)), sum(x[2] for x in schedule.spec(W, 250)))


class Refuse(unittest.TestCase):
    def test_the_small_check_is_one_round_and_never_a_comparison(self):
        import argparse, contextlib, io
        with contextlib.redirect_stdout(io.StringIO()) as out: bench.plan(argparse.Namespace(runner="ubuntu-24.04-arm", cell="small", libraries="all", rounds=8, first=3))
        jobs = json.loads(next(l for l in out.getvalue().split("\n") if l.startswith("jobs="))[5:]); self.assertEqual(sorted({(j["cell"], j["need"]) for j in jobs}), [("conns-20", 1), ("conns-50", 1)]); self.assertNotIn("conns-20", bench.ready())

    def test_other_runners_cells_and_sizes(self):
        import argparse
        for over in ({"runner": "ubuntu-24.04-16core"}, {"runner": "self-hosted"}, {"runner": "ubuntu-24.04"}, {"libraries": "x"}, {"libraries": ""}, {"libraries": "zapo@9.9.9"}, {"libraries": "baileys-7.4.0-build-1"}, {"libraries": "baileys-7.4.0@b60d64c"}, {"cell": "stores"}, {"cell": "x"}, {"rounds": 17}, {"rounds": 0}):
            with self.assertRaises(SystemExit): bench.plan(argparse.Namespace(**{"runner": "ubuntu-24.04-arm", "cell": "conns-250", "libraries": "all", "rounds": 1, "first": 0, **over}))


if __name__ == "__main__": unittest.main()
