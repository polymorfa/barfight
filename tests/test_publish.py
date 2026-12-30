import copy, json, os, re, statistics, subprocess, sys, tempfile, unittest, unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, f"{ROOT}/tests"]
import bench, publish
from made_up import REF, everything, jobs, lose, overload, page, phase, round_, run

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
        for cell in bench.ready(): self.refused(page, [r for r in everything() if r["cell"] != cell], say="not every size")
        self.refused(page, everything()[:-1], say="a round is missing"); self.refused(page, everything() + [round_(9)]); self.refused(page, everything() + [round_(1)])
        self.refused(page, [r for r in everything() if r["cell"] == "conns-250"], [j for j in jobs() if j["cell"] == "conns-250"], say="not every size")
        self.refused(page, everything(3), jobs(3), say="at least 5 rounds")

    def test_the_small_check_never_reaches_the_page(self):
        self.refused(page, [round_(0, "conns-20"), round_(0, "conns-50")], [{"cell": "conns-20", "round": 0}, {"cell": "conns-50", "round": 0}], say="not every size")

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

    def add(self, old, libs=("hypermeow",), run_id=2, factor=None, rounds=5, plan=None, **k):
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
        old = page(rounds); self.add(old, factor=lambda c, at: 1.55); self.assertIsInstance(self.refused(self.add, old, factor=lambda c, at: 1.7), publish.Flagged)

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
        rounds = everything(libs=["hypermeow"]); run(rounds[0], REF)["status"] = "timeout"; e = self.refused(page, rounds, old=page(everything()), run_id=2, libs=["hypermeow"], say="did not finish twice"); self.assertNotIsInstance(e, publish.Flagged)

    def test_missing_sizes_and_other_numbers_of_rounds(self):
        old = page(everything()); self.refused(page, [r for r in everything(libs=["hypermeow"]) if r["cell"] != "conns-50"], old=old, run_id=2, libs=["hypermeow"], say="not every size"); self.refused(self.add, old, rounds=6, say="5 rounds")
        self.refused(page, everything(libs=["hypermeow"]), old=old, run_id=2, libs=["zapo"], say="is not complete")  # other libraries than planned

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
                p = self.add(p, ("zapo", "whatsmeow", "whatsapp-rust"), 3); self.assertEqual(p["current"], first)
                bad = self.refused(self.add, p, BAILEYS, 4, factor=lambda c, at: 3); self.assertIsInstance(bad, publish.Flagged)  # a new set has its own reference from its first run
                p = self.add(p, BAILEYS, 4); self.assertNotEqual(p["current"], first); self.assertEqual(set(publish.rows(p, p["current"])), publish.need()); self.assertEqual({e["set"] for e in publish.rows(p, p["current"]).values()}, {p["current"]})

    def test_all_libraries_replace_the_reference_too(self):
        p = page(everything(factor=lambda c, at: 2), old=page(everything()), run_id=2); self.assertEqual(p["sets"][p["current"]]["reference"]["conns-250"]["dmP50"]["value"], 20); self.assertEqual({e["runId"] for e in publish.rows(p, p["current"]).values()}, {2})

    def test_the_run_says_before_it_starts_what_it_will_do(self):
        old, r = page(everything()), "ubuntu-24.04-arm"
        self.assertIn("only the rows of: zapo", publish.look(old, ["zapo"], r, 5)); self.assertIn("in the order they ran", publish.look(old, ["zapo"], r, 1)); self.refused(publish.look, None, ["zapo"], r, 8); self.refused(publish.look, old, None, r, 1)
        with self.other(server="a" * 12): text = publish.look(old, ["zapo"], r, 5)
        self.assertIn("the test server. All libraries have to run again", text); self.assertIn("complete results of 2026-12-28 until", text); self.assertIn("whatsmeow", text.split("Still missing")[1]); self.assertNotIn("zapo", text.split("Still missing")[1])


class Processors(unittest.TestCase):
    """The check of single libraries on real rounds: the first published run, on two kinds of processors."""
    refused = Publish.refused

    def setUp(self):
        self.old = json.load(open(f"{ROOT}/tests/data/run-52361285099.json")); publish.PAGE(self.old, "page"); self.key = self.old["current"]; self.detail = self.old["runs"]["52361285099"]
        self.others = [c for c in publish.rows(self.old, self.key) if c != REF]

    def again(self, config, choose):
        """A run of one library made of published rounds. `choose` takes {processor: rounds} and gives eight rounds."""
        detail = {}
        for cell, rounds in self.detail.items():
            detail[cell] = [{**r, "ratios": {c: v for c, v in r["ratios"].items() if c in (config, REF)}, "runs": [x for x in r["runs"] if x["config"] in (config, REF)]} for r in choose(publish.types(rounds))]
            self.assertEqual(len(detail[cell]), 8)
        now = publish.rows(self.old, self.key); entries = [{**copy.deepcopy(now[c]), "runId": 2} for c in (config, REF)]
        return {"id": self.key, "entries": entries, "set": {**self.old["sets"][self.key], "runId": 2}, "detail": detail}

    def without(self, config):
        p = copy.deepcopy(self.old); p["history"] = [e for e in p["history"] if e["config"] != config]; return p

    def merged(self, config, choose): return publish.rows(publish.merge(self.without(config), self.again(config, choose)), self.key)[config]

    def test_rounds_of_one_processor_are_refused_for_every_library(self):
        for one in ("Neoverse N2, 4 cores", "Neoverse V3, 4 cores"):
            for c in self.others:
                e = self.refused(self.merged, c, lambda t: (t[one] * 8)[:8], say="the processors of this run do not match"); self.assertNotIsInstance(e, publish.Flagged)

    def test_they_would_have_moved_the_row(self):
        for one, low, high in (("Neoverse N2, 4 cores", 0.2, 0.3), ("Neoverse V3, 4 cores", 0.5, 0.6)):
            q = [r["ratios"]["whatsmeow"]["dmP50"] for r in publish.types(self.detail["conns-250"])[one]]; self.assertTrue(low < sorted(q)[len(q) // 2] < high)

    def test_one_round_on_a_processor_is_not_enough(self):
        self.refused(self.merged, "whatsmeow", lambda t: t["Neoverse V3, 4 cores"][:1] + (t["Neoverse N2, 4 cores"] * 2)[:7], say="1 on Neoverse V3, 4 cores, needed 2")

    def test_an_unknown_processor_is_refused(self):
        def other(t): r = copy.deepcopy(t["Neoverse N2, 4 cores"][0]); r["cpu"] = ["Neoverse V2, 4 cores"]; return (t["Neoverse V3, 4 cores"][:2] + t["Neoverse N2, 4 cores"] * 2)[:7] + [r]
        self.refused(self.merged, "whatsmeow", other, say="which the published run never had")

    def test_the_same_rounds_give_the_same_row(self):
        for c in self.others:
            a, b = publish.rows(self.old, self.key)[c]["sizes"], self.merged(c, lambda t: [r for x in t.values() for r in x])["sizes"]
            for cell in a:
                for k, v in b[cell]["ratio"].items():
                    for x, y in zip(v, a[cell]["ratio"][k]): self.assertAlmostEqual(x, y, 3)
                self.assertEqual(set(a[cell]["ratio"]) - set(b[cell]["ratio"]), {k for k in a[cell]["ratio"] if 2 * sum(k in r["ratios"].get(c, {}) for r in self.detail[cell]) <= 8})

    def test_another_mix_is_weighted_back(self):
        """Half of the rounds on each processor. Unweighted, the direct messages of whatsmeow would move far from the published value."""
        half = lambda t: [r for x in t.values() for r in (x * 4)[:4]]; run = self.again("whatsmeow", half); plain = sorted(r["ratios"]["whatsmeow"]["dmP50"] for r in run["detail"]["conns-250"]); plain = (plain[3] + plain[4]) / 2
        was, now = (x["sizes"]["conns-250"]["ratio"]["dmP50"][0] for x in (publish.rows(self.old, self.key)["whatsmeow"], self.merged("whatsmeow", half)))
        self.assertLess(abs(now / was - 1), 0.1); self.assertGreater(plain / was, 1.3)

    def test_a_reference_that_is_off_on_one_processor_only_is_flagged(self):
        def slow(t):
            t = copy.deepcopy(t)
            for r in t["Neoverse V3, 4 cores"]:
                for x in r["runs"]:
                    if x["config"] == REF: x["metrics"]["cpuMixed"] *= 1.4  # still inside the range of both processors together
            return [r for x in t.values() for r in x]
        e = self.refused(self.merged, "whatsmeow", slow, say="on Neoverse V3"); self.assertIsInstance(e, publish.Flagged); self.assertNotIn("N2", str(e)); self.assertNotIn("Direct", str(e))

    def pool(self, kinds):
        """Rounds of whatsmeow in the order they ran, on the given processors (2: N2, 3: V3, 1: an unknown one), at every size."""
        return [{**round_(k, cell, libs=["whatsmeow"]), "machine": {"cpu": f"Neoverse {({'2': 'N2', '3': 'V3'}).get(x, 'V1')}", "cores": 4}} for cell in bench.ready() for k, x in enumerate(kinds)]

    def test_only_the_processor_and_the_order_choose_the_rounds(self):
        table = copy.deepcopy(self.detail); need = {t: max(2, len(r)) for t, r in publish.types(table["conns-250"]).items()}; n2, v3 = need["Neoverse N2, 4 cores"], need["Neoverse V3, 4 cores"]
        for c in table: table[c] = table["conns-250"]
        kinds = "1" + "2" * (n2 + 3) + "3" * (v3 + 2); rounds = self.pool(kinds); want = [*range(1, n2 + 1), *range(n2 + 4, n2 + 4 + v3)]
        got, ran = publish.choose(table, rounds[::-1], ["whatsmeow"]); self.assertEqual([r["round"] for r in got if r["cell"] == "conns-50"], want); self.assertEqual(set(ran.values()), {len(kinds)})
        for r in rounds: lose(r, "whatsmeow"); run(r, "whatsmeow").update(status="timeout")  # nothing the library does changes the choice
        self.assertEqual([r["round"] for r in publish.choose(table, rounds, ["whatsmeow"])[0] if r["cell"] == "conns-50"], want)
        bad = next(r for r in rounds if (r["cell"], r["round"]) == ("conns-50", 1)); run(bad, "whatsmeow")["status"] = "server-error"  # the next one takes its place
        self.assertEqual([r["round"] for r in publish.choose(table, rounds, ["whatsmeow"])[0] if r["cell"] == "conns-50"], [*want[1:n2], n2 + 1, *want[n2:]])
        self.refused(publish.choose, table, self.pool("2" * 20 + "3" * (v3 - 1)), ["whatsmeow"], say=f"{v3 - 1} of {v3} on Neoverse V3"); self.refused(publish.choose, table, rounds + rounds[:1], ["whatsmeow"], say="twice")

    def test_one_published_round_on_a_processor_is_enough_and_the_new_run_needs_two(self):
        old = copy.deepcopy(self.old); rounds = old["runs"]["52361285099"]["conns-250"]; v3 = [r for r in rounds if "V3" in r["cpu"][0]]
        for r in v3[1:]: r["cpu"] = ["Neoverse N2, 4 cores"]
        with unittest.mock.patch.object(bench, "basis", lambda *a: old["sets"][self.key]["basis"]): self.assertIn("1 rounds on Neoverse V3", publish.look(old, ["whatsmeow"], "ubuntu-24.04-arm", 8))
        self.refused(publish.choose, old["runs"]["52361285099"], self.pool("2" * 20 + "3"), ["whatsmeow"], say="250 connections: 1 of 2 on Neoverse V3")

    def test_only_the_named_library_may_have_fewer_and_the_page_says_so(self):
        lib = bench.CFG["single"]["fewer"]["library"]; self.assertIsNone(publish.fewer(["zapo"])); self.assertIsNone(publish.fewer([lib, "zapo"])); self.assertIsNone(publish.fewer(None))
        old = page(everything()); on = lambda r, n: {**r, "cpu": [f"Neoverse {n}, 4 cores"]}
        for c, rs in old["runs"]["1"].items(): old["runs"]["1"][c] = [on(r, "V3" if k == 0 else "N2") for k, r in enumerate(rs)]
        def go(libs):
            rounds = [round_(k, c, libs=libs) for c in bench.ready() for k in range(9)]; got, ran = publish.choose(old["runs"]["1"], rounds, libs)
            return publish.merge(old, publish.run_of(got, [{"cell": r["cell"], "round": r["round"]} for r in got], libs, "ubuntu-24.04-arm", 2, "2026-12-30T10:00Z", count=5, ran=ran))
        self.refused(go, ["zapo"], say="0 of 2 on Neoverse V3"); p = go([lib]); publish.PAGE(p, "page")
        self.assertEqual({(r["lib"], *map(tuple, r["mix"])) for r in publish.shown(p)[0][1]["rows"] if r["mix"]}, {("Baileys 7.4.0 build 3", ("Neoverse N2", 4, 4), ("Neoverse V3", 0, 1))})

    def test_the_page_says_how_many_rounds_count(self):
        old = page(everything()); rounds = [round_(k, c, libs=["zapo"]) for c in bench.ready() for k in range(9)]; got, ran = publish.choose(old["runs"]["1"], rounds, ["zapo"]); self.assertEqual(len(got), 15)
        p = publish.merge(old, publish.run_of(got, [{"cell": r["cell"], "round": r["round"]} for r in got], ["zapo"], "ubuntu-24.04-arm", 2, "2026-12-30T10:00Z", count=5, ran=ran)); publish.PAGE(p, "page")
        self.assertEqual({(r["lib"], r["runs"], r["ran"]) for r in publish.shown(p)[0][1]["rows"] if r["ran"]}, {("Zapo 1.14.0", 5, 9)})

    def test_building_the_page_again_changes_no_result(self):
        with tempfile.TemporaryDirectory() as d:
            f = f"{ROOT}/tests/data/run-52361285099.json"; r = subprocess.run([sys.executable, "-B", f"{ROOT}/publish.py", "--rebuild", "--runner", "ubuntu-24.04-arm", "--previous", f, "--out", f"{d}/site"], capture_output=True, text=True); self.assertEqual(r.returncode, 0, r.stdout)
            self.assertEqual(json.load(open(f"{d}/site/data/results.json")), json.load(open(f))); self.assertEqual(subprocess.run([sys.executable, "-B", f"{ROOT}/publish.py", "--rebuild", "--runner", "ubuntu-24.04-arm", "--previous", f"{d}/none", "--out", f"{d}/x"], capture_output=True).returncode, 1); self.assertFalse(os.path.exists(f"{d}/x"))

    def test_the_weighted_median(self):
        for v in ([3, 1, 2], [4, 1, 3, 2], [5], [1, 9]): self.assertEqual(publish.middle([(x, 1) for x in v]), statistics.median(v))
        self.assertEqual(publish.middle([(1, 3), (2, 1), (3, 1)]), 1)


# the unreleased builds of Baileys that are switched on: {number: commit}
BUILDS = {x["build"]: x["commit"] for k, x in bench.PINS["libraries"].items() if x["source"] == "git" and k in {bench.CFG["configs"][c]["lib"] for c in publish.need()}}
BAILEYS = tuple(k for k in dict.fromkeys(bench.CFG["configs"][c]["lib"] for c in bench.configs("conns-250")) if k.startswith("baileys"))


class Page(unittest.TestCase):
    def sizes(self, rounds): return {s["n"]: {(r["lib"], r["rt"]): r for r in s["rows"]} for s in publish.shown(page(rounds))[0]}

    def test_a_value_is_the_reference_times_the_ratio(self):
        s = self.sizes(everything()); self.assertEqual(s[250]["Zapo 1.14.0", "Node"]["v"]["direct"], [5, 5, 5]); self.assertEqual(s[250]["Baileys 7.3.0", "Node"]["v"]["direct"], [10, 10, 10])
        self.assertNotIn("p99", s[50]["Baileys 7.3.0", "Node"]["v"]); self.assertIn("p99", s[250]["Baileys 7.3.0", "Node"]["v"])

    def test_overloaded_in_half_of_the_rounds_has_no_value_but_all_counts(self):
        rounds = everything(); [overload(r, "zapo-bun") for r in rounds[5:8]]; z = self.sizes(rounds)[250]["Zapo 1.14.0", "Bun"]
        self.assertNotIn("group", z["v"]); self.assertIn("direct", z["v"]); self.assertEqual((z["over"]["group"], z["runs"]), (3, 5)); self.assertEqual(z["rel"], [500, 3, 6, 6, 0, 0, 9, 0, 0])

    def test_a_repeat_is_counted_and_a_second_stop_is_a_failed_round(self):
        rounds = everything(); run(rounds[5], "zapo-bun")["repeated"] = bench.REPEAT; p = page(rounds); self.assertEqual({(r["lib"], r["rt"], r["again"]) for r in publish.shown(p)[0][1]["rows"] if r["again"]}, {("Zapo 1.14.0", "Bun", 1)})
        some = everything(libs=["zapo"]); run(some[5], REF)["repeated"] = bench.REPEAT; self.assertEqual({r["rt"] for r in publish.shown(page(some, old=p, run_id=2, libs=["zapo"]))[0][1]["rows"] if r["again"]}, {"Node", "Bun"})
        run(rounds[5], "zapo-bun")["status"] = "server-error"
        with self.assertRaises(publish.Refused): page(rounds)

    def test_a_lost_message_is_shown(self):
        rounds = everything(); lose(rounds[5], "hypermeow"); self.assertEqual([r["rel"][1] for (n, _), r in self.sizes(rounds)[250].items() if n.startswith("HyperMeow")], [1])

    def test_an_overloaded_reference_leaves_no_speed(self):
        rounds = everything()
        for r in rounds[5:10]:
            for x in r["runs"]:
                if x["config"] == REF: x["phases"]["group-32"] = phase(True); x["metrics"]["groupP50"] = None
        s = self.sizes(rounds)[250]; self.assertFalse([1 for r in s.values() if "group" in r["v"]]); self.assertTrue(s["Baileys 7.3.0", "Node"]["over"]["group"])

    def test_an_unreleased_build_is_marked_and_links_to_its_commit(self):
        p = page(everything()); s, v = publish.shown(p); self.assertEqual({(r["lib"], r["rt"]) for r in s[1]["rows"] if r["up"]}, {(f"Baileys 7.4.0 build {n}", r) for n in BUILDS for r in ("Node", "Bun")})
        self.assertEqual([(x["ver"], x["up"], x["url"]) for x in v if x["up"]], [(f"7.4.0 build {n}", c[:7], f"https://github.com/WhiskeySockets/Baileys/commit/{c[:12]}") for n, c in BUILDS.items()]); self.assertEqual(BUILDS[1][:7], "b60d64c")

    def test_two_builds_stand_beside_each_other_and_the_published_one_keeps_its_id(self):
        """The results of build 1 were published under the name baileys-7.4.0. Only the name on the page says which build it is."""
        self.assertEqual([publish.name(k, "7.4.0+b60d64ce32d5") for k in ("baileys-7.4.0", "baileys-7.4.0-build-2")], ["Baileys 7.4.0 build 1", "Baileys 7.4.0 build 2"]); self.assertEqual(publish.name("baileys-7.3.0", "7.3.0"), "Baileys 7.3.0")
        old = page(everything()); old["history"] = [e for e in old["history"] if not e["library"].startswith("baileys-7.4.0-build-")]; rows = publish.shown(old)[0][0]["rows"]  # the published page, before the later builds have a result
        self.assertEqual([r["lib"] for r in rows if r["up"]], ["Baileys 7.4.0 build 1"] * 2); self.assertEqual(len({(r["lib"], r["rt"]) for r in rows}), len(rows))

    def test_an_unreleased_build_that_loses_messages_is_not_published(self):
        old = page(everything()); old["history"] = [e for e in old["history"] if e["library"] != "baileys-7.4.0"]
        for spoil in (lambda r: lose(r, "baileys-7.4.0-bun"), lambda r: overload(r, "baileys-7.4.0-node")):
            rounds = everything(libs=["baileys-7.4.0"]); spoil(rounds[5])
            with self.assertRaisesRegex(publish.Flagged, "unreleased build lost"): page(rounds, old=old, run_id=2, libs=["baileys-7.4.0"])
        page(rounds, old=page(everything()), run_id=2, libs=["baileys-7.4.0"])  # later its losses are shown like those of any other library

    def test_versions_on_the_page_are_the_measured_ones(self):
        v = {(x["lib"], x["ver"]): x for x in publish.shown(page(everything()))[1]}; self.assertEqual(set(v), {("Baileys", "7.3.0"), *(("Baileys", f"7.4.0 build {n}") for n in BUILDS), ("Baileys", "7.0.0-rc14"), ("Zapo", "1.14.0"), ("HyperMeow", "16af0ec"), ("whatsmeow", "64f7de6"), ("whatsapp-rust", "0.9.0")})
        self.assertEqual(v["Zapo", "1.14.0"]["url"], "https://www.npmjs.com/package/zapo-js/v/1.14.0"); self.assertEqual(v["whatsmeow", "64f7de6"]["url"], "https://github.com/tulir/whatsmeow/commit/64f7de68a738"); self.assertEqual(v["Baileys", "7.3.0"]["rts"], ["Node", "Bun"])

    def test_nothing_from_outside_and_nothing_left_over(self):
        html = read("site/index.html")
        self.assertFalse(re.findall(r"<script[^>]+src|<link[^>]+href=.https?:|@import|url\((?!fonts/|\"data:)|fetch\(|sendBeacon|/Users/|MacBook", html))
        self.assertEqual(set(re.findall(r"\{\{(\w+)\}\}", html)), {"SYMBOL", "LOCKUP", "PT", "DATA"})
        with tempfile.TemporaryDirectory() as d: publish.build(page(everything()), f"{d}/x", example=True); self.assertNotIn("{{", open(f"{d}/x/index.html").read()); self.assertFalse(os.path.exists(f"{d}/x/data/results.json"))

    def test_every_translation_is_used(self):
        html = read("site/index.html"); norm = lambda s: re.sub(r"\s+", " ", s); html += "".join(f"{{w}} uses {{n}} less {k}" for k in ("CPU", "memory"))  # put together in the script
        self.assertEqual([k for k in json.loads(read("site/pt-BR.json")) if norm(k) not in norm(html)], [])


if __name__ == "__main__": unittest.main()
