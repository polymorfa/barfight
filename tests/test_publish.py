import copy, io, json, os, re, shutil, subprocess, sys, tempfile, unittest, unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, f"{ROOT}/tests"]
import bench, publish
from made_up import REAL_ON_NPM, REF, everything, jobs, lose, overload, page, phase, round_, run

read = lambda p: open(f"{ROOT}/{p}").read()


def only(page, config):
    """The newest result of a configuration in the set on the page."""
    return publish.rows(page, page["current"])[config]


class Publish(unittest.TestCase):
    def refused(self, f, *a, say=None, **k):
        with self.assertRaises(publish.Refused) as e: f(*a, **k)
        if say: self.assertIn(say, str(e.exception))
        return e.exception

    def changed(self, change, cell="conns-250", n=1, **k):
        rounds = everything(**k); change(next(r for r in rounds if (r["cell"], r["round"]) == (cell, n))); return rounds

    def test_good_page(self):
        p = page(everything()); z = only(p, "zapo-node"); self.assertEqual(sorted(x["connections"] for x in z["sizes"].values()), [50, 250, 500]); self.assertEqual(z["sizes"]["conns-250"]["ratio"]["dmP50"], [0.5, 0.5, 0.5])
        self.assertEqual((z["version"], z["runId"], z["date"], z["commit"], z["cpus"], z["runnerImages"]), ("1.14.0", 1, "2026-12-28T04:05Z", "0" * 40, ["Neoverse N2, 4 cores"], ["ubuntu24 20261220.1"])); self.assertEqual(set(p["sets"][p["current"]]["basis"]), {"workload", "harness", "server", "images", "runner"})

    def test_history_grows_and_a_repeated_run_replaces_its_entries(self):
        p = page(everything(), old=page(everything(), old=page(everything())), run_id=2); n = len(publish.need()); self.assertEqual([e["runId"] for e in p["history"]], [1] * n + [2] * n)

    def test_every_size_and_every_round_must_be_there(self):
        for cell in bench.ready(): self.refused(page, [r for r in everything() if r["cell"] != cell], say="0 of 6")
        self.refused(page, everything()[:-1], say="5 of 6"); self.refused(page, everything() + [round_(1)], say="twice"); page(everything() + [round_(9)])
        self.refused(page, [r for r in everything() if r["cell"] == "conns-250"], [j for j in jobs() if j["cell"] == "conns-250"], say="not every size")
        self.refused(page, everything(3), [{**j, "need": 3} for j in jobs(3)], say="3 of 6")

    def test_the_small_check_never_reaches_the_page(self):
        self.refused(page, [round_(0, "conns-20"), round_(0, "conns-50")], [{"cell": "conns-20", "round": 0, "need": 1}, {"cell": "conns-50", "round": 0, "need": 1}], say="not every size")

    def test_incomplete_round(self):
        for change in (lambda r: r["runs"].pop(), lambda r: r["runs"][0].update(status="server-stalled"), lambda r: run(r, REF).update(status="timeout")): self.refused(page, self.changed(change))

    def test_a_library_that_fails_is_a_result(self):
        p = page(self.changed(lambda r: run(r, "zapo-bun").update(status="timeout", metrics=dict.fromkeys(bench.METRICS)))); self.assertEqual(only(p, "zapo-bun")["sizes"]["conns-250"]["messages"]["brokeOff"], 1)

    def test_overloaded_hides_no_count(self):
        x = only(page(self.changed(lambda r: overload(r, "zapo-bun", "dm"))), "zapo-bun")["sizes"]["conns-250"]; m = x["messages"]
        self.assertEqual((m["overloaded"], m["counts"]["lost"], m["counts"]["notSent"], m["counts"]["outOfOrder"]), ({"dm": 1}, 1, 2, 3)); self.assertEqual(x["phases"]["dm"]["failedWhy"], {"timeout": 2})

    def test_the_note_about_the_server_needs_its_rejection_for_every_failed_send(self):
        line = bench.CFG["serverRejections"]["line"]; self.assertIn(line, bench.LOG_LINES)
        def note(*broken, server=None, run_id=1, config="whatsapp-rust"):
            rounds = everything()
            for n, (sends, lines) in enumerate(broken):
                x = run(next(r for r in rounds if (r["cell"], r["round"]) == ("conns-500", n)), config)
                x["phases"]["prime"] = phase(why={"other": sends}, accepted=10 - sends, failed=sends, received=20 - 2 * sends, notSent=2 * sends); x["logLines"] = {"send failed": sends, **({line: lines} if lines else {})}
            p = page(rounds, run_id=run_id)
            with unittest.mock.patch.dict(bench.CFG["serverRejections"], **({"server": server} if server else {})): return [x["lib"].split()[0] for s in publish.shown(p)[0] if s["n"] == 500 for x in s["rows"] if x["server"]]
        self.assertEqual(note((1, 1)), ["whatsapp-rust"]); self.assertEqual(note((1, 1), (2, 2)), ["whatsapp-rust"])
        self.assertEqual(note(), [])                            # nothing failed
        self.assertEqual(note((1, 0)), []); self.assertEqual(note((2, 1)), []); self.assertEqual(note((1, 1), (1, 0)), [])  # a failure without it
        self.assertEqual(note((1, 1), server="another"), [])    # results of another test server
        self.assertEqual(note((1, 1), config="hypermeow"), [])  # another library
        known = bench.CFG["serverRejections"]["runs"][0]; self.assertEqual(note((1, 0), run_id=known), ["whatsapp-rust"]); self.assertEqual(note(run_id=known), [])  # the run that was checked by hand

    def test_counts_that_do_not_add_up_are_refused(self):
        self.refused(page, self.changed(lambda r: r["runs"][0]["phases"].update(dm=phase(received=19))), say="add up")

    def test_rounds_from_before_the_overload_rule_are_not_read(self):
        with tempfile.TemporaryDirectory() as d:
            json.dump({**round_(0), "schema": 1}, open(f"{d}/x-0.json", "w")); self.assertEqual(bench.load(d), [])

    def test_everything_unknown_is_refused(self):
        good = page(everything())
        def bad(change):
            p = copy.deepcopy(good); change(p); self.refused(publish.PAGE, p, "p")
        e = lambda p: p["history"][0]; z = lambda p: only(p, "zapo-node")["sizes"]["conns-250"]
        bad(lambda p: p.update(extra=1)); bad(lambda p: p.update(current="x")); bad(lambda p: e(p).update(note="x")); bad(lambda p: e(p).update(cpus=["<b>"])); bad(lambda p: e(p).update(date="today")); bad(lambda p: e(p).update(version="a b")); bad(lambda p: e(p).update(commit="main")); bad(lambda p: e(p).update(runnerImages=["<b>"]))
        bad(lambda p: next(iter(p["sets"].values()))["basis"].update(runner="self-hosted")); bad(lambda p: p["sets"].update({"<b>": {}})); bad(lambda p: z(p)["value"].update(dmP50="5")); bad(lambda p: z(p)["value"].update(dmP50=float("nan"))); bad(lambda p: z(p)["value"].update(dmP50=True))
        bad(lambda p: p["runs"]["1"]["conns-250"][0]["runs"][0].update(status="log text")); bad(lambda p: p["runs"]["1"]["conns-250"][0]["noise"].append({"code": "log text", "config": None, "value": None}))

    def test_a_missing_broken_or_huge_page_stops_everything(self):
        with tempfile.TemporaryDirectory() as d:
            self.refused(publish.previous, f"{d}/none")
            for raw in ("", "<html>", "{}", "[]", " " * (publish.MAX_BYTES + 1)):
                open(f"{d}/x", "w").write(raw); self.refused(publish.previous, f"{d}/x")

    def test_the_history_stays_within_its_limits(self):
        p = page(everything())
        with unittest.mock.patch.object(publish, "MAX_HISTORY", 20):
            for i in range(2, 6): p = page(everything(libs=["zapo"]), old=p, run_id=i, libs=["zapo"])
            for i in range(6, 9): p = page(everything(), old=p, run_id=i)
        self.assertLessEqual(len(p["history"]), 20); self.assertEqual(set(publish.rows(p, p["current"])), publish.need()); self.assertEqual(set(p["runs"]), {"8"})

    def test_the_command_writes_a_page_only_when_nothing_is_missing(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(f"{d}/r")
            for r in everything(): json.dump(r, open(f"{d}/r/{r['cell']}-{r['round']}.json", "w"))
            env = {**os.environ, "GITHUB_STEP_SUMMARY": f"{d}/summary"}; go = lambda *more: subprocess.run([sys.executable, "-B", f"{ROOT}/publish.py", "--results", f"{d}/r", "--expected", json.dumps(jobs()), "--runner", "ubuntu-24.04-arm", "--out", f"{d}/site", *more], capture_output=True, text=True, env=env)
            r = go("--run-id", "1", "--new-page"); self.assertEqual(r.returncode, 0, r.stdout + r.stderr); publish.previous(f"{d}/site/data/results.json"); self.assertTrue(os.path.exists(f"{d}/site/fonts/Geist-LICENSE.txt")); os.rename(f"{d}/site/data/results.json", f"{d}/old.json")
            before = open(f"{d}/site/index.html").read(); os.remove(f"{d}/r/conns-500-1.json"); r = go("--run-id", "2", "--new-page"); self.assertEqual(r.returncode, 1); self.assertIn("nothing is published", r.stdout); self.assertEqual(open(f"{d}/site/index.html").read(), before)
            for r in everything(libs=["zapo"], factor=lambda c, at: 2): json.dump(r, open(f"{d}/r/{r['cell']}-{r['round']}.json", "w"))
            r = go("--run-id", "3", "--libraries", "zapo", "--previous", f"{d}/old.json"); self.assertEqual(r.returncode, 3, r.stdout); self.assertIn("FLAGGED", open(f"{d}/summary").read()); self.assertEqual(open(f"{d}/site/index.html").read(), before)


class OneLibrary(unittest.TestCase):
    """Results of some libraries, added to a complete set."""
    refused = Publish.refused

    def add(self, old, libs=("hypermeow",), run_id=2, factor=None, rounds=6, plan=None, **k):
        return page(everything(rounds, libs=list(libs), factor=factor or (lambda c, at: 1 if c == REF else 0.25)), plan or jobs(rounds), old=old, run_id=run_id, date="2026-12-30T10:00Z", libs=list(libs), **k)

    def test_only_its_row_changes_and_the_old_one_stays_in_the_history(self):
        old = page(everything()); p = self.add(old); a, b = publish.rows(old, old["current"]), publish.rows(p, p["current"])
        self.assertEqual({c for c in b if a[c] != b[c]}, {"hypermeow"}); self.assertEqual((b["hypermeow"]["runId"], b["hypermeow"]["date"]), (2, "2026-12-30T10:00Z")); self.assertEqual([e["runId"] for e in p["history"] if e["config"] == "hypermeow"], [1, 2])
        self.assertEqual(p["sets"], old["sets"]); self.assertEqual(b[REF]["runId"], 1); self.assertEqual(set(p["runs"]), {"1", "2"})
        s, v = publish.shown(p); row = next(r for r in s[1]["rows"] if r["lib"].startswith("HyperMeow")); self.assertEqual(row["v"]["direct"], [2.5, 2.5, 2.5]); self.assertEqual({x["lib"]: x["date"][:10] for x in v}["HyperMeow"], "2026-12-30"); self.assertEqual({x["lib"]: x["date"][:10] for x in v}["Baileys"], "2026-12-28")

    def test_several_libraries_and_both_runtimes(self):
        p = self.add(page(everything()), ("zapo", "whatsmeow")); self.assertEqual({c for c, e in publish.rows(p, p["current"]).items() if e["runId"] == 2}, {"zapo-node", "zapo-bun", "whatsmeow"})

    def test_a_new_version_and_a_new_library(self):
        old = page(everything()); gone = copy.deepcopy(old); gone["history"] = [e for e in gone["history"] if e["config"] != "whatsapp-rust"]
        p = self.add(gone, ("whatsapp-rust",)); self.assertEqual(only(p, "whatsapp-rust")["runId"], 2)  # was not on the page before
        with unittest.mock.patch.dict(bench.PINS["libraries"]["zapo"], version="1.15.0"): p = self.add(old, ("zapo",)); self.assertEqual({x["ver"] for x in publish.shown(p)[1] if x["lib"] == "Zapo"}, {"1.15.0"})
        self.assertEqual([e["version"] for e in p["history"] if e["config"] == "zapo-node"], ["1.14.0", "1.15.0"])

    def test_a_reference_that_is_off_is_flagged(self):
        old = page(everything())
        for f in (1.2, 0.8):
            e = self.refused(self.add, old, factor=lambda c, at: f, say="the reference differs"); self.assertIsInstance(e, publish.Flagged)
        self.add(old, factor=lambda c, at: 1.04)  # within the tolerance

    def test_what_counts_is_the_range_of_the_rounds_of_the_set(self):
        rounds = everything()
        for r in rounds:
            for x in r["runs"]:
                if x["config"] == REF: x["metrics"] = {k: v and v * (1 + 0.1 * r["round"]) for k, v in x["metrics"].items()}
        old = page(rounds); self.add(old, factor=lambda c, at: 1.7); self.assertIsInstance(self.refused(self.add, old, factor=lambda c, at: 1.8), publish.Flagged)

    def test_one_size_with_a_bad_reference_is_enough(self):
        rounds = everything(libs=["hypermeow"])
        for r in rounds:
            for x in r["runs"]:
                if r["cell"] == "conns-500" and x["config"] == REF: x["metrics"]["peakMB"] *= 1.5
        e = self.refused(page, rounds, old=page(everything()), run_id=2, libs=["hypermeow"]); self.assertIsInstance(e, publish.Flagged); self.assertIn("Peak memory at 500 connections", str(e)); self.assertNotIn("250", str(e))

    def test_an_overloaded_reference_is_flagged_and_a_failed_one_refused(self):
        rounds = everything(libs=["hypermeow"])
        for r in rounds:
            for x in r["runs"]:
                if x["config"] == REF: x["phases"]["dm"] = phase(True); x["metrics"].update(dmP50=None, dmP99=None)
        self.assertIsInstance(self.refused(page, rounds, old=page(everything()), run_id=2, libs=["hypermeow"], say="overloaded"), publish.Flagged)
        rounds = everything(libs=["hypermeow"]); run(rounds[0], REF)["status"] = "timeout"; e = self.refused(page, rounds, old=page(everything()), run_id=2, libs=["hypermeow"], say="5 of 6"); self.assertNotIsInstance(e, publish.Flagged)

    def test_missing_sizes_and_other_numbers_of_rounds(self):
        old = page(everything()); self.refused(page, [r for r in everything(libs=["hypermeow"]) if r["cell"] != "conns-50"], old=old, run_id=2, libs=["hypermeow"], say="50 connections: 0 of 6"); self.refused(self.add, old, rounds=5, say="5 of 6"); self.add(old, rounds=9)
        self.refused(page, everything(libs=["hypermeow"]), old=old, run_id=2, libs=["zapo"], say="0 of 6")  # other libraries than planned

    def test_first_results_must_be_complete(self): self.refused(self.add, None, say="all libraries")

    def other(self, **change):
        """Everything as if the basis had changed."""
        real = bench.basis; return unittest.mock.patch.object(bench, "basis", lambda *a: {**real(*a), **change})

    def test_mixed_digests_in_one_run_are_refused(self):
        for k in ("server", "workload", "harness", "images"):
            rounds = everything(); rounds[3]["basis"] = {**rounds[3]["basis"], k: "0" * 12}; self.refused(page, rounds, say="another workload")
        rounds = everything(); rounds[0]["commit"] = "1" * 40; self.refused(page, rounds, say="different commits")
        with self.other(server="other"): rounds = everything()
        self.refused(page, rounds, say="test server")

    def test_a_new_server_starts_a_new_set_and_the_old_one_stays_until_it_is_complete(self):
        old = page(everything()); first = old["current"]
        for k in ("server", "workload", "harness", "images"):
            with self.other(**{k: "a" * 12}):
                p = self.add(old, ("hypermeow",)); self.assertEqual(p["current"], first); self.assertEqual(len(p["sets"]), 2); self.assertEqual(publish.rows(p, first), publish.rows(old, first)); self.assertEqual(publish.shown(p), publish.shown(old))
                p = self.add(p, ("zapo", "zapo-native", "whatsmeow", "whatsapp-rust"), 3); self.assertEqual(p["current"], first)
                bad = self.refused(self.add, p, BAILEYS, 4, factor=lambda c, at: 3); self.assertIsInstance(bad, publish.Flagged)  # a new set has its own reference from its first run
                p = self.add(p, BAILEYS, 4); self.assertNotEqual(p["current"], first); self.assertEqual(set(publish.rows(p, p["current"])), publish.need()); self.assertEqual({e["set"] for e in publish.rows(p, p["current"]).values()}, {p["current"]})

    def test_all_libraries_replace_the_reference_too(self):
        p = page(everything(factor=lambda c, at: 2), old=page(everything()), run_id=2); self.assertEqual(p["sets"][p["current"]]["reference"]["conns-250"]["dmP50"]["value"], 20); self.assertEqual({e["runId"] for e in publish.rows(p, p["current"]).values()}, {2})

    def test_the_run_says_before_it_starts_what_it_will_do(self):
        old, r = page(everything()), "ubuntu-24.04-arm"
        self.assertIn("only the rows of: zapo", publish.look(old, ["zapo"], r, 5)); self.assertIn("count together", publish.look(old, ["zapo"], r, 1)); self.refused(publish.look, None, ["zapo"], r, 8); self.refused(publish.look, old, None, r, 1)
        with self.other(server="a" * 12): text = publish.look(old, ["zapo"], r, 6)
        self.assertIn("the test server. All libraries have to run again", text); self.assertIn("complete results of 2026-12-28 until", text); self.assertIn("whatsmeow", text.split("Still missing")[1]); self.assertNotIn("zapo-node", text.split("Still missing")[1])


class Rounds(unittest.TestCase):
    """Which rounds count."""
    refused = Publish.refused

    def test_only_one_kind_of_processor(self):
        rounds = everything(); rounds[4]["machine"] = {"cpu": "Neoverse V3", "cores": 4}; self.refused(page, rounds, say="ran on Neoverse V3")

    def test_a_second_wave_counts_whole(self):
        more = [round_(100 + k, "conns-500", libs=["zapo"]) for k in range(6)]; p = page(everything(libs=["zapo"]) + more, old=page(everything()), run_id=2, libs=["zapo"]); s = {x["n"]: {(r["lib"], r["rt"]): r for r in x["rows"]} for x in publish.shown(p)[0]}
        self.assertEqual([s[n]["Zapo 1.14.0", "Bun"]["n"] for n in (50, 250, 500)], [6, 6, 12]); self.assertEqual({r["ran"] for x in s.values() for r in x.values()}, {0}); self.assertEqual({r["n"] for r in s[500].values()}, {6, 12})
        both = page(everything() + [round_(100 + k, "conns-50") for k in range(6)]); self.assertEqual([(x["n"], x["rounds"], x["rows"][0]["n"]) for x in publish.shown(both)[0]], [(50, 12, 12), (250, 6, 6), (500, 6, 6)])

    def test_never_a_result_decides(self):
        rounds = everything(libs=["zapo"]) + [round_(9, c, libs=["zapo"]) for c in bench.ready()]
        for r in rounds: lose(r, "zapo-bun"); run(r, "zapo-node").update(status="timeout")
        got, ran = publish.choose(rounds, jobs(), ["zapo"]); self.assertEqual(len(got), 21); self.assertEqual(set(ran.values()), {7})
        run(rounds[0], "zapo-bun")["status"] = "server-error"; got, ran = publish.choose(rounds, jobs(), ["zapo"]); self.assertEqual((len(got), set(ran.values())), (20, {7}))
        self.refused(publish.choose, rounds + rounds[1:2], jobs(), ["zapo"], say="twice"); self.refused(publish.choose, [r for r in rounds if r["round"]], jobs()[:0], ["zapo"][:0] or ["hypermeow"], say="0 of 6")

    def test_the_page_says_how_many_rounds_count(self):
        rounds = everything(8, libs=["zapo"]); run(rounds[0], "zapo-bun")["status"] = "run-killed"; p = page(rounds, old=page(everything()), run_id=2, libs=["zapo"]); cell = rounds[0]["cell"]
        self.assertEqual({(x["n"], r["lib"], r["n"], r["ran"]) for x in publish.shown(p)[0] for r in x["rows"] if r["ran"]}, {(bench.CFG["cells"][cell]["n"], "Zapo 1.14.0", 7, 8)})

    def test_building_the_page_again_changes_no_result(self):
        with tempfile.TemporaryDirectory() as d:
            f = f"{ROOT}/tests/data/run-52361285099.json"; r = subprocess.run([sys.executable, "-B", f"{ROOT}/publish.py", "--rebuild", "--runner", "ubuntu-24.04-arm", "--previous", f, "--out", f"{d}/site"], capture_output=True, text=True); self.assertEqual(r.returncode, 0, r.stdout)
            self.assertEqual(json.load(open(f"{d}/site/data/results.json")), json.load(open(f))); self.assertEqual(subprocess.run([sys.executable, "-B", f"{ROOT}/publish.py", "--rebuild", "--runner", "ubuntu-24.04-arm", "--previous", f"{d}/none", "--out", f"{d}/x"], capture_output=True).returncode, 1); self.assertFalse(os.path.exists(f"{d}/x"))


# the unreleased builds of Baileys that are switched on: {name on the page: commit}
BUILDS = {publish.name(k, publish.version(k)).split(" ", 1)[1]: x["commit"] for k, x in bench.PINS["libraries"].items() if x["source"] == "git" and k in {bench.CFG["configs"][c]["lib"] for c in publish.need()}}
NEWEST = next(bench.CFG["configs"][c]["lib"] for c in publish.need() if bench.CFG["configs"][c].get("upcoming"))  # the build on the page
PLAIN, PREVIOUS = list(dict.fromkeys(c["extra"] for c in bench.CFG["configs"].values() if "extra" in c))[-2:]  # measured only for the report
BAILEYS = tuple(k for k in dict.fromkeys(bench.CFG["configs"][c]["lib"] for c in bench.configs("conns-250")) if k.startswith("baileys"))


class Page(unittest.TestCase):
    def sizes(self, rounds): return {s["n"]: {(r["lib"], r["rt"]): r for r in s["rows"]} for s in publish.shown(page(rounds))[0]}

    def test_a_value_is_the_reference_times_the_ratio(self):
        s = self.sizes(everything()); self.assertEqual(s[250]["Zapo 1.14.0", "Node"]["v"]["direct"], [5, 5, 5]); self.assertEqual(s[250]["Baileys 7.3.0", "Node"]["v"]["direct"], [10, 10, 10])
        self.assertNotIn("p99", s[50]["Baileys 7.3.0", "Node"]["v"]); self.assertIn("p99", s[250]["Baileys 7.3.0", "Node"]["v"])

    def test_overloaded_in_half_of_the_rounds_has_no_value_but_all_counts(self):
        rounds = everything(); [overload(r, "zapo-bun") for r in rounds[6:9]]; z = self.sizes(rounds)[250]["Zapo 1.14.0", "Bun"]
        self.assertNotIn("group", z["v"]); self.assertIn("direct", z["v"]); self.assertEqual((z["over"]["group"], z["runs"]), (3, 6)); self.assertEqual(z["rel"], [600, 3, 6, 6, 0, 0, 9, 0, 0]); self.assertEqual(z["got"] + sum(z["rel"][1:4]), z["rel"][0])

    def test_a_repeat_is_counted_and_a_second_stop_is_a_failed_round(self):
        rounds = everything(); run(rounds[6], "zapo-bun")["repeated"] = bench.REPEAT; p = page(rounds); self.assertEqual({(r["lib"], r["rt"], r["again"]) for r in publish.shown(p)[0][1]["rows"] if r["again"]}, {("Zapo 1.14.0", "Bun", 1)})
        some = everything(libs=["zapo"]); run(some[6], REF)["repeated"] = bench.REPEAT; self.assertEqual({r["rt"] for r in publish.shown(page(some, old=p, run_id=2, libs=["zapo"]))[0][1]["rows"] if r["again"]}, {"Node", "Bun"})
        run(rounds[6], "zapo-bun")["status"] = "server-error"
        with self.assertRaises(publish.Refused): page(rounds)

    def test_a_lost_message_is_shown(self):
        rounds = everything(); lose(rounds[6], "hypermeow"); self.assertEqual([r["rel"][1] for (n, _), r in self.sizes(rounds)[250].items() if n.startswith("HyperMeow")], [1])

    def test_beside_an_overloaded_reference_every_library_is_shown_with_its_own_times(self):
        def spoiled(n, start=6):
            rounds = everything(factor=lambda c, at: 1 if c == REF else .5)
            for r in rounds[start:start + n]: overload(r, REF)
            return rounds
        few, all_, none = (self.sizes(spoiled(n))[250] for n in (1, 6, 0)); z = ("Zapo 1.14.0", "Bun"); ref = ("Baileys 7.3.0", "Node")
        for s in (few, all_):
            self.assertEqual(s[z]["v"]["group"], [20, 20, 20]); self.assertEqual({k for r in s.values() for k in r["own"]}, {"group", "cpuG"}); self.assertEqual(s[z]["v"]["direct"], none[z]["v"]["direct"])  # other parts keep the ratio
        self.assertEqual(few[ref]["v"]["group"], [40, 40, 40]); self.assertNotIn("group", all_[ref]["v"]); self.assertEqual(all_[ref]["over"]["group"], 6); self.assertFalse(any(r["own"] for r in none.values()))

    def test_an_overloaded_part_of_the_reference_does_not_stop_a_later_run(self):
        first = everything(); [overload(r, REF) for r in first[12:14]]; old = page(first); later = everything(libs=["zapo"]); [overload(r, REF) for r in later[12:16]]
        self.assertEqual(only(page(later, old=old, run_id=2, libs=["zapo"]), "zapo-bun")["runId"], 2)
        with self.assertRaises(publish.Flagged): page(later, old=page(everything()), run_id=2, libs=["zapo"])  # it never was overloaded there before

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_the_script_of_the_page_is_valid(self):
        with tempfile.TemporaryDirectory() as d:
            publish.build(page(everything()), f"{d}/s"); t = open(f"{d}/s/index.html").read(); i = t.rindex("<script>") + 8; open(f"{d}/p.js", "w").write(t[i:t.index("</script>", i)])
            r = subprocess.run(["node", "--check", f"{d}/p.js"], capture_output=True, text=True); self.assertEqual(r.returncode, 0, r.stderr[-300:])

    def swinging(self, high):
        """Rounds in which the reference needs much longer for direct messages with 500 connections in one round than in the others, but is not overloaded."""
        rounds = everything(factor=lambda c, at: 1 if c == REF else .5)
        for x in rounds[-1]["runs"]:
            if x["config"] == REF: x["metrics"]["dmP50"] = 10 * high
        return rounds

    def test_a_reference_whose_rounds_swing_is_no_yardstick(self):
        s, calm = self.sizes(self.swinging(2.1))[500], self.sizes(self.swinging(1.9))[500]; z = ("Zapo 1.14.0", "Bun"); self.assertEqual({k for r in s.values() for k in r["own"]}, {"direct"}); self.assertTrue(all("direct" in r["own"] for r in s.values()))
        self.assertEqual(s[z]["v"]["direct"], [5, 5, 5]); self.assertFalse(any(r["own"] for r in calm.values())); self.assertLess(calm[z]["v"]["direct"][1], 5); self.assertEqual(self.sizes(self.swinging(2.1))[250][z]["own"], {})

    def test_the_reference_shows_the_range_of_its_rounds_where_it_runs_once(self):
        s = self.sizes(self.swinging(1.9)); self.assertEqual(s[500]["Baileys 7.3.0", "Node"]["v"]["direct"], [10, 10, 19]); self.assertEqual(s[250]["Baileys 7.3.0", "Node"]["v"]["direct"], [10, 10, 10])

    def test_zapo_is_never_shown_with_one_row_only(self):
        """A new set takes over only when the plain Zapo and the one with its native module are both in it."""
        self.assertLessEqual({"zapo-node", "zapo-bun", "zapo-native-node", "zapo-native-bun"}, publish.need()); old = page(everything()); basis = bench.basis("ubuntu-24.04-arm")
        libs = list(dict.fromkeys(bench.CFG["configs"][c]["lib"] for c in bench.configs("conns-250")))
        with unittest.mock.patch.object(bench, "basis", lambda *a: {**basis, "server": "a" * 12}):
            for one in ("zapo", "zapo-native"):
                some = [x for x in libs if x != one]; p = page(everything(libs=some), old=old, run_id=2, libs=some); self.assertEqual(publish.shown(p), publish.shown(old)); q = page(everything(libs=[one]), old=p, run_id=3, libs=[one]); self.assertNotEqual(q["current"], old["current"])

    def test_a_hidden_library_is_stored_but_not_on_the_page(self):
        """One switch, "hidden" in bench.json. Nothing on the page is computed from it, and without the switch it is back."""
        def built(p):
            with tempfile.TemporaryDirectory() as d:
                publish.build(p, f"{d}/site"); html = open(f"{d}/site/index.html").read(); return json.loads(re.search(r"RAW=(\{.*\});", html)[1]), json.load(open(f"{d}/site/data/results.json"))
        p = page(everything())
        for e in p["history"]:
            if e["library"] == "zapo-native": e["date"] = "2099-01-01T00:00Z"; e["sizes"]["conns-250"]["referenceGap"] = [9, 9]; e["cpus"] = ["Other"]
        raw, stored = built(p); self.assertNotIn("+ native", json.dumps(raw)); self.assertNotIn("2099", json.dumps(raw)); self.assertNotIn("Other", json.dumps(raw)); self.assertLess(max(s["margin"] for s in raw["sizes"]), 100)
        self.assertEqual({e["config"] for e in stored["history"]}, publish.need())
        with unittest.mock.patch.dict(bench.CFG, hidden=[]):
            every = built(page(everything()))[0]; self.assertEqual({r["rt"] for r in every["sizes"][0]["rows"] if r["lib"].endswith("+ native")}, {"Node", "Bun"}); self.assertEqual(every["pair"], raw["pair"])

    @unittest.mock.patch.dict(bench.CFG, opening=["newest", "baileys-7.3.0-node"])
    def test_the_page_opens_with_the_newest_baileys_and_the_reference(self):
        p = page(everything()); now = publish.rows(p, p["current"]); pair = publish.pair(publish.visible(p)); self.assertEqual(pair, [[publish.name(NEWEST, publish.version(NEWEST)), "Node"], ["Baileys 7.3.0", "Node"]])
        for s in publish.shown(p)[0]: self.assertEqual([[r["lib"], r["rt"]] for r in s["rows"] if [r["lib"], r["rt"]] in pair], pair[::-1])
        e = {"runtime": "node", "config": "x", "library": "baileys-7.4.0-release", "version": "7.4.0"}; self.assertEqual(publish.pair([e, *now.values()])[0], ["Baileys 7.4.0", "Node"])  # a release comes after its builds
        few = [x for x in now.values() if x["library"] != NEWEST]; self.assertEqual(publish.pair(few), [["Baileys 7.0.0-rc14", "Node"], ["Baileys 7.3.0", "Node"]])

    def test_older_versions_stand_in_a_group_of_their_own_with_the_same_values(self):
        """One switch, "archived" in bench.json. The rounds and the stored results do not change by it."""
        p = page(everything()); now, _ = publish.shown(p); before = copy.deepcopy(p); drop = lambda s: [{**x, "rows": [{**r, "old": None} for r in x["rows"]]} for x in s]
        with unittest.mock.patch.dict(bench.CFG, archived=["baileys-7.3.0", NEWEST]):
            s, v = publish.shown(p); self.assertEqual(drop(s), drop(now)); self.assertEqual({r["lib"] for r in s[0]["rows"] if r["old"]}, {"Baileys 7.3.0", publish.name(NEWEST, publish.version(NEWEST))}); self.assertEqual({x["ver"] for x in v if x["old"]}, {"7.3.0", *BUILDS}); self.assertEqual(p, before)
            # a build that is not measured any more keeps its result, also when its rounds have left the page
            gone = {k: {**c, **({"extra": "x"} if c["lib"] == NEWEST else {})} for k, c in bench.CFG["configs"].items()}
            for e in p["history"]:
                if e["library"] == NEWEST: e["runId"] = 77
            with unittest.mock.patch.dict(bench.CFG, configs=gone), unittest.mock.patch.dict(bench.CFG, archived=[NEWEST]): self.assertEqual({(r["rt"], r["n"], r["runs"]) for r in publish.shown(p)[0][0]["rows"] if r["old"]}, {("Node", 6, 6), ("Bun", 6, 6)})
        self.assertLessEqual({*bench.CFG["archived"]}, {*bench.PINS["libraries"]})

    def test_the_opening_pair_is_one_setting(self):
        p = page(everything()); opening = lambda *x: unittest.mock.patch.dict(bench.CFG, opening=list(x)); pair = lambda: publish.pair(publish.visible(p))
        with opening("newest", "zapo-node"): self.assertEqual(pair(), [[publish.name(NEWEST, publish.version(NEWEST)), "Node"], ["Zapo 1.14.0", "Node"]])
        with opening("zapo-bun", "whatsmeow"): self.assertEqual(pair(), [["Zapo 1.14.0", "Bun"], ["whatsmeow 64f7de6", "Go"]])
        with unittest.mock.patch.dict(bench.CFG, archived=["baileys-7.3.0"], opening=["newest", "baileys-7.3.0-node"]): self.assertEqual(pair()[1], ["Baileys 7.3.0", "Node"])  # an older version can still be one of the two

    def test_rows_of_an_earlier_run_are_kept_until_the_rest_is_measured(self):
        names = bench.choice("all,baileys-7.4.0-build-2"); early = [x for x in names if x in ("baileys-7.3.0", "baileys-7.0.0-rc14", "whatsmeow", "hypermeow", "whatsapp-rust")]; late = [x for x in names if x not in early and x != "baileys-7.4.0-build-2"]
        old = page(everything()); before = copy.deepcopy(old); new = publish.set_id(bench.basis("ubuntu-24.04-arm"))
        text = json.dumps(before).replace(new, "0" * 12); before = json.loads(text); before["sets"]["0" * 12]["basis"]["workload"] = "1" * 12  # the page as it is: another setup
        with tempfile.TemporaryDirectory() as d:
            f = f"{d}/kept.json"; json.dump(publish.run_of(everything(libs=early), jobs(), early, "ubuntu-24.04-arm", 7, "2026-12-30T20:00Z"), open(f, "w"))
            p = publish.kept(before, "ubuntu-24.04-arm", f); publish.PAGE(p, "page"); self.assertEqual(p["current"], "0" * 12); self.assertEqual(publish.shown(p), publish.shown(before))  # nothing changes on the page yet
            q = page(everything(libs=late), old=p, run_id=8, libs=late); self.assertEqual(q["current"], new); r = publish.rows(q, new); self.assertEqual(set(r), publish.need()); self.assertEqual((r["whatsmeow"]["runId"], r[REF]["runId"], r["zapo-node"]["runId"]), (7, 7, 8))
            self.assertIs(publish.kept(q, "ubuntu-24.04-arm", f), q)  # and never again
            with unittest.mock.patch.object(bench, "basis", lambda *a: {"workload": "2" * 12}): self.assertIs(publish.kept(before, "x", f), before)

    def test_what_is_measured_only_for_the_report_stays_off_the_page(self):
        libs = bench.choice(f"all,{PREVIOUS},{PLAIN}"); rounds = everything(libs=libs); self.assertEqual(len(rounds[6]["runs"]), len(everything()[6]["runs"]) + 4)
        p = page(rounds, libs=libs); text = json.dumps(p); self.assertNotIn(PREVIOUS, text); self.assertNotIn(PLAIN, text); self.assertEqual({e["config"] for e in p["history"]}, publish.need())

    def test_an_unreleased_build_is_marked_and_links_to_its_commit(self):
        p = page(everything()); s, v = publish.shown(p); self.assertEqual({(r["lib"], r["rt"]) for r in s[1]["rows"] if r["up"]}, {(f"Baileys {n}", r) for n in BUILDS for r in ("Node", "Bun")})
        self.assertEqual([(x["ver"], x["up"], x["url"]) for x in v if x["up"]], [(n, c[:7], f"https://github.com/WhiskeySockets/Baileys/commit/{c[:12]}") for n, c in BUILDS.items()]); self.assertEqual([f"Baileys {n}" for n in BUILDS], [publish.name(NEWEST, publish.version(NEWEST))])

    def test_the_mark_goes_when_npm_has_the_version(self):
        """Asked whenever the page is built, so it needs no change of the code. A numbered build keeps its mark."""
        with unittest.mock.patch.dict(bench.PINS["libraries"][NEWEST]):
            bench.PINS["libraries"][NEWEST].pop("build", None)
            for there in (False, True):
                with unittest.mock.patch.object(publish, "on_npm", lambda *a: there): s, v = publish.shown(page(everything()))
                self.assertEqual({(r["lib"], bool(r["up"])) for r in s[0]["rows"] if r["lib"].startswith("Baileys 7.4")}, {("Baileys 7.4.0", not there)}); self.assertEqual([(bool(x["up"]), "/commit/" in x["url"]) for x in v if x["ver"] == "7.4.0"], [(not there, True)])
            bench.PINS["libraries"][NEWEST]["build"] = 9
            with unittest.mock.patch.object(publish, "on_npm", lambda *a: True): self.assertTrue(all(r["up"] for r in publish.shown(page(everything()))[0][0]["rows"] if r["lib"].endswith("build 9")))
        ask = lambda **k: unittest.mock.patch.object(publish.urllib.request, "urlopen", **k); error = lambda n: publish.urllib.error.HTTPError("", n, "", {}, None)
        with ask(return_value=io.BytesIO(b'{"version": "7.4.0"}')): self.assertTrue(REAL_ON_NPM("a", "7.4.0"))
        with ask(side_effect=error(404)): self.assertFalse(REAL_ON_NPM("b", "7.4.0"))
        for bad in (error(503), OSError()):
            with ask(side_effect=bad), self.assertRaises(publish.Refused): REAL_ON_NPM("c", "7.4.0")

    def test_two_builds_stand_beside_each_other_and_the_published_one_keeps_its_id(self):
        """The results of build 1 were published under the name baileys-7.4.0. Only the name on the page says which build it is."""
        self.assertEqual([publish.name(k, "7.4.0+b60d64ce32d5") for k in ("baileys-7.4.0", "baileys-7.4.0-build-2")], ["Baileys 7.4.0 build 1", "Baileys 7.4.0 build 2"]); self.assertEqual(publish.name("baileys-7.3.0", "7.3.0"), "Baileys 7.3.0")
        rows = publish.shown(page(everything()))[0][0]["rows"]; self.assertEqual([r["lib"] for r in rows if r["up"]], [f"Baileys {n}" for n in BUILDS] * 2); self.assertEqual(len({(r["lib"], r["rt"]) for r in rows}), len(rows))

    def test_an_unreleased_build_that_loses_messages_is_not_published(self):
        old = page(everything()); old["history"] = [e for e in old["history"] if e["library"] != NEWEST]
        for spoil in (lambda r: lose(r, f"{NEWEST}-bun"), lambda r: overload(r, f"{NEWEST}-node")):
            rounds = everything(libs=[NEWEST]); spoil(rounds[6])
            with self.assertRaisesRegex(publish.Flagged, "unreleased build lost"): page(rounds, old=old, run_id=2, libs=[NEWEST])
        page(rounds, old=page(everything()), run_id=2, libs=[NEWEST])  # later its losses are shown like those of any other library

    def test_a_setting_that_is_not_the_default_is_stored_and_shown(self):
        """Results with and without it are different series: each is a library of its own, and only the one with the setting carries it."""
        with unittest.mock.patch.dict(bench.CFG["configs"][f"{NEWEST}-node"], opts=["fewer-secrets"]), unittest.mock.patch.dict(bench.CFG["configs"][f"{NEWEST}-bun"], opts=["fewer-secrets"]): p = page(everything())
        self.assertEqual({e["config"] for e in p["history"] if "settings" in e}, {f"{NEWEST}-node", f"{NEWEST}-bun", "zapo-native-node", "zapo-native-bun"})
        v = {(x["lib"], x["ver"]): x["set"] for x in publish.shown(p)[1]}; self.assertIn("fewer-secrets", v["Baileys", next(iter(BUILDS))]); self.assertFalse([k for k, x in v.items() if "fewer-secrets" in x and k != ("Baileys", next(iter(BUILDS)))]); self.assertEqual(v["Zapo", "1.14.0"], ["no-native-module"])
        self.assertEqual({c["lib"] for c in bench.CFG["configs"].values() if "fewer-secrets" in c.get("opts", [])}, {"baileys-7.4.0-build-3", "baileys-7.4.0-build-4", "baileys-7.4.0-final"})

    def test_versions_on_the_page_are_the_measured_ones(self):
        v = {(x["lib"], x["ver"]): x for x in publish.shown(page(everything()))[1]}; self.assertEqual(set(v), {("Baileys", "7.3.0"), *(("Baileys", n) for n in BUILDS), ("Baileys", "7.0.0-rc14"), ("Zapo", "1.14.0"), ("HyperMeow", "16af0ec"), ("whatsmeow", "64f7de6"), ("whatsapp-rust", "0.9.0")})
        self.assertEqual(v["Zapo", "1.14.0"]["url"], "https://www.npmjs.com/package/zapo-js/v/1.14.0"); self.assertEqual(v["whatsmeow", "64f7de6"]["url"], "https://github.com/tulir/whatsmeow/commit/64f7de68a738"); self.assertEqual(v["Baileys", "7.3.0"]["rts"], ["Node", "Bun"])

    def test_rows_link_to_the_run_that_measured_them(self):
        """A run that only publishes has no rounds of its own. The stored results keep its number, the page links to the one with the rounds."""
        p = page(everything(), run_id=7)
        with unittest.mock.patch.dict(bench.CFG["measuredIn"], {"7": 5}): self.assertEqual({v["run"].rsplit("/", 1)[1] for v in publish.shown(p)[1]}, {"5"})
        self.assertEqual({v["run"].rsplit("/", 1)[1] for v in publish.shown(p)[1]}, {"7"})

    def test_nothing_from_outside_and_nothing_left_over(self):
        html = read("site/index.html")
        self.assertFalse(re.findall(r"<script[^>]+src|<link[^>]+href=.https?:|@import|url\((?!fonts/|\"data:)|fetch\(|sendBeacon|/Users/|MacBook", html))
        self.assertEqual(set(re.findall(r"\{\{(\w+)\}\}", html)), {"SYMBOL", "LOCKUP", "PT", "DATA"})
        with tempfile.TemporaryDirectory() as d: publish.build(page(everything()), f"{d}/x", example=True); self.assertNotIn("{{", open(f"{d}/x/index.html").read()); self.assertFalse(os.path.exists(f"{d}/x/data/results.json"))

    def test_every_translation_is_used(self):
        html = read("site/index.html"); norm = lambda s: re.sub(r"\s+", " ", s); html += "".join(f"{{w}} uses {{n}} less {k}" for k in ("CPU", "memory"))  # put together in the script
        self.assertEqual([k for k in json.loads(read("site/pt-BR.json")) if norm(k) not in norm(html)], [])


if __name__ == "__main__": unittest.main()
