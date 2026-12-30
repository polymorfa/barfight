"""python3 -m unittest tests/test_sets.py"""
import json, os, struct, sys, tempfile, unittest, unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, f"{ROOT}/harness", f"{ROOT}/sets"]
import bench, set as sets

REFERENCE = bench.CFG["reference"]


def result(**over):
    phases = {p["name"]: {"overloaded": False, "deliveries": 100, "cpuMsPerMessage": 2, "otherCores": 0.5, "stealCores": 0, "latency": {"p50": 5, "p99": 9}} for p in bench.WORK["phases"]}
    counts = {p: {k: 0 for k in bench.COUNTS} for p in bench.PHASES}
    return {"status": "ok", "correct": True, "peakMB": 100, "idleMB": 50, "connect": {"wallMs": 3000}, "phases": phases, "correctness": counts, "prime": {"empty": True}, "wallS": 200, "errors": [],
            "store": {"kind": "postgres", "roundTripMs": 1.1, "peakMB": 80, "secret": "x", "phases": {p: {"writes": 200, "cpuMs": 6000, "secret": 1} for p in phases}}, **over}


class Sets(unittest.TestCase):
    def tearDown(self): bench.CFG["reference"] = REFERENCE

    def test_the_basis_of_the_message_results_is_untouched_by_sets(self):
        before = bench.basis("ubuntu-24.04-arm")
        for name in sets.SETS:
            b = sets.basis(sets.load(name), "ubuntu-24.04-arm"); bench.CFG["reference"] = REFERENCE
            self.assertIn("setCode", b); self.assertNotIn("setCode", before); self.assertEqual({k: b[k] for k in ("workload", "server", "images")}, {k: before[k] for k in ("workload", "server", "images")})
        self.assertEqual(before, bench.basis("ubuntu-24.04-arm"))

    def test_every_configuration_is_complete(self):
        for name in sets.SETS:
            s = sets.load(name); self.assertIn(s["reference"], s["configs"])
            for k, c in s["configs"].items():
                self.assertIn(f"{k.split('/')[0]}/{s['pairs']}", s["configs"]); self.assertIn(c["lib"].split("+")[0], [*bench.PINS["libraries"], s.get("candidate")]); self.assertEqual("store" in c, "durability" in c); self.assertEqual("store" in c, "setup" in c)
                if c["runtime"] == "go" and "store" in c: self.assertIn(f'"{c["opts"][0].split(":")[1]}"', open(f"{ROOT}/sets/stores/go/store.go").read() + open(f"{ROOT}/sets/stores/go/hypermeow.store.go").read())
            if "postgres" in s: self.assertIn("@sha256:", s["postgres"]["image"])
            self.assertFalse(set(s["configs"]) & set(s["empty"]))

    def test_a_set_of_builds_differs_from_its_base_only_in_the_build(self):
        """Both builds and zapo are measured exactly as in the set whose image they use."""
        for name in ("stores", "bun-aot"):
            base = sets.load(name); s = sets.load(f"{name}-builds"); new, old = s["versus"]; swap = lambda x: json.loads(json.dumps(x).replace(new, old))
            self.assertEqual((s["files"], s["image"], s["cells"], s["cpus"], s.get("postgres")), (name, base["image"], base["cells"], base["cpus"], base.get("postgres")))
            for k, c in s["configs"].items(): self.assertEqual(swap(c), base["configs"][swap(k)])
            count = lambda lib: sum(k.split("/")[0] == lib for k in s["configs"]); self.assertEqual(count(new), count(old)); self.assertEqual(len(s["configs"]), count(new) + count(old) + count("zapo"))
            files = "".join(open(f"{ROOT}/sets/{name}/{f}").read() for f in (["Dockerfile"] if name == "stores" else ["build.sh"]))
            for c in s["configs"].values(): self.assertIn(c["lib"].split("+")[0] + ("+$s" if "+" in c["lib"] else ""), files + "zapo baileys-7.4.0")

    def test_a_candidate_is_measured_like_the_message_results(self):
        """The same sizes, cores and settings, and every library in every round; only the candidate itself is not in versions.json."""
        s = sets.load("candidate"); main = lambda k: bench.CFG["configs"].get(k.replace("/", "-"))
        for k, c in s["configs"].items(): self.assertEqual(c, main(k) or {"lib": s["candidate"], "runtime": k.split("/")[1]})
        self.assertEqual({k: (v["n"], v["runTimeoutMinutes"]) for k, v in s["cells"].items()}, {str(x["n"]): (x["n"], x["runTimeoutMinutes"]) for k in bench.ready() for x in [bench.CFG["cells"][k]]}); self.assertEqual(s["cpus"], bench.CFG["cpus"]); self.assertEqual(s["reference"].replace("/", "-"), REFERENCE)
        with unittest.mock.patch("builtins.print") as out, unittest.mock.patch.dict(os.environ, {"GITHUB_OUTPUT": ""}): sets.plan(type("A", (), {"set": "candidate", "configs": "all", "cell": "all", "rounds": 0, "first": 3}))
        jobs = json.loads(out.call_args.args[0].split("jobs=")[1]); self.assertEqual([sum(j["cell"] == c for j in jobs) for c in ("50", "250", "500")], [4, 8, 4])
        with self.assertRaises(SystemExit): sets.plan(type("A", (), {"set": "stores", "configs": "all", "cell": "all", "rounds": 0, "first": 3}))
        y = open(f"{ROOT}/.github/workflows/candidate.yml").read(); self.assertNotIn("pages", y); self.assertNotIn("publish.py", y)

    def test_the_report_compares_the_two_builds(self):
        s = sets.load("bun-aot-builds"); runs = []
        for k in s["configs"]: r = sets.clean(s, result()); r["metrics"]["dmP50"] = 2.0 if "build-2" in k else 4.0; runs.append({"config": k, **r})
        with tempfile.TemporaryDirectory() as d:
            json.dump({"set": s["name"], "cell": "50", "round": 1, "machine": {"cpu": "N2"}, "runs": runs}, open(f"{d}/a.json", "w"))
            with unittest.mock.patch("builtins.print"): sets.report(type("A", (), {"dir": d, "out": f"{d}/r.md"}))
            t = open(f"{d}/r.md").read()
        part = t.split("`baileys-7.4.0-build-2` against `baileys-7.4.0`")[1].split("Against the same library")[0]
        self.assertIn("| baileys-7.4.0-build-2/aot | 0.50× |", part); self.assertNotIn("| zapo", part); self.assertNotIn("Durability", t)

    def test_the_versions_are_those_of_the_message_results(self):
        for lib in ("whatsmeow", "hypermeow"):
            x = bench.PINS["libraries"][lib]; self.assertIn(f"\t{x['package']} {x['version']}\n", open(f"{ROOT}/sets/stores/go/{lib}.mod").read())
        lock = json.load(open(f"{ROOT}/sets/stores/node/package-lock.json"))["packages"]; self.assertTrue(all("integrity" in v for k, v in lock.items() if k))

    def test_only_known_numbers_and_texts_leave_the_container(self):
        s = sets.load("stores"); c = sets.clean(s, result(errors=[{"text": "warn | database is locked | /private", "n": 3}, {"text": "private words", "n": 1}]))
        self.assertNotIn("secret", json.dumps(c)); self.assertNotIn("private", json.dumps(c)); self.assertEqual(c["storeLines"], {"database is locked": 3}); self.assertEqual(sets.per({**c}, "dm", "writes"), 2)
        self.assertAlmostEqual(c["load"]["mixed"]["otherCores"], 0.5 - 6000 / 20000)

    def test_the_reason_of_an_early_end(self):
        s = sets.load("stores"); f = lambda t, status="client-died": sets.why(s, {"status": status, "why": t})
        self.assertEqual(f("['load: store: no such file'] exit=2 private"), "load: store: no such file'"); self.assertEqual(f("connect: pq: sorry, too many clients already private"), "too many clients already")
        self.assertEqual(f("private words"), "not known"); self.assertEqual(f("private words", "server-error"), "not known"); self.assertEqual(f("no Postgres", "server-error"), "no Postgres")

    def test_a_choice_always_has_the_reference(self):
        s = sets.load("stores"); self.assertEqual(sets.choice(s, "zapo/sqlite"), [s["reference"], "zapo/sqlite"]); self.assertEqual(len(sets.choice(s, "all")), len(s["configs"]))
        with self.assertRaises(SystemExit): sets.choice(s, "nothing")

    def test_a_missing_copy_is_not_put_down_to_the_test_server(self):
        self.assertIn("its receiver got no copy", sets.words({"code": "lostInServer", "config": "a/b", "value": 3}))
        x = {"code": "serverBusy", "config": "a/b", "value": None}; self.assertEqual(sets.words(x), bench.words(x))

    def test_the_report_shows_a_run_that_failed_and_the_empty_cells(self):
        s = sets.load("stores"); ok = sets.clean(s, result()); dead = sets.clean(s, {"status": "client-died", "why": "exit 1"})
        with tempfile.TemporaryDirectory() as d:
            json.dump({"set": "stores", "cell": "50", "round": 1, "machine": {"cpu": "N2"}, "runs": [{"config": "zapo/memory", **ok}, {"config": "zapo/postgres", **ok}, {"config": "whatsmeow/sqlite", **dead}]}, open(f"{d}/a.json", "w"))
            with unittest.mock.patch("builtins.print"): sets.report(type("A", (), {"dir": d, "out": f"{d}/r.md"}))
            t = open(f"{d}/r.md").read()
        self.assertIn("whatsmeow/sqlite: client-died: exit 1", t); self.assertIn("| whatsapp-rust/postgres | ships no Postgres store |", t); self.assertIn("| zapo/postgres | 1.00× |", t)


class Counters(unittest.TestCase):
    """How sets/run.py counts the changes in a SQLite file, checked against SQLite itself."""
    def test_changes_of_both_journals(self):
        import sqlite3
        src = open(f"{ROOT}/sets/run.py").read(); space = {"glob": __import__("glob"), "struct": struct}; body = src[src.index("def sqlite_writes"):src.index("class Store:")]
        for mode in ("wal", "delete"):
            with tempfile.TemporaryDirectory() as d:
                exec(body, space); space["DIR"] = d; db = sqlite3.connect(f"{d}/a.db", isolation_level=None); db.execute(f"PRAGMA journal_mode={mode}"); db.execute("CREATE TABLE t (x)"); first = space["sqlite_writes"]()
                for i in range(7): db.execute("INSERT INTO t VALUES (?)", (i,))
                db.execute("SELECT * FROM t").fetchall(); db.execute("BEGIN"); db.execute("INSERT INTO t VALUES (8)"); db.execute("INSERT INTO t VALUES (9)"); db.execute("COMMIT")
                self.assertEqual(space["sqlite_writes"]() - first, 8, mode); db.close()


if __name__ == "__main__": unittest.main()
