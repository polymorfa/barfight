import copy, json, os, re, subprocess, sys, tempfile, unittest, unittest.mock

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
        old = page(rounds); self.add(old, factor=lambda c, at: 1.35); self.assertIsInstance(self.refused(self.add, old, factor=lambda c, at: 1.5), publish.Flagged)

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
                bad = self.refused(self.add, p, ("baileys-7.3.0", "baileys-7.0.0-rc14"), 4, factor=lambda c, at: 3); self.assertIsInstance(bad, publish.Flagged)  # a new set has its own reference from its first run
                p = self.add(p, ("baileys-7.3.0", "baileys-7.0.0-rc14"), 4); self.assertNotEqual(p["current"], first); self.assertEqual(set(publish.rows(p, p["current"])), publish.need()); self.assertEqual({e["set"] for e in publish.rows(p, p["current"]).values()}, {p["current"]})

    def test_all_libraries_replace_the_reference_too(self):
        p = page(everything(factor=lambda c, at: 2), old=page(everything()), run_id=2); self.assertEqual(p["sets"][p["current"]]["reference"]["conns-250"]["dmP50"]["value"], 20); self.assertEqual({e["runId"] for e in publish.rows(p, p["current"]).values()}, {2})

    def test_the_run_says_before_it_starts_what_it_will_do(self):
        old, r = page(everything()), "ubuntu-24.04-arm"
        self.assertIn("only the rows of: zapo", publish.look(old, ["zapo"], r, 5)); self.refused(publish.look, old, ["zapo"], r, 8, say="Start with the same number"); self.refused(publish.look, None, ["zapo"], r, 8); self.refused(publish.look, old, None, r, 1)
        with self.other(server="a" * 12): text = publish.look(old, ["zapo"], r, 5)
        self.assertIn("the test server. All libraries have to run again", text); self.assertIn("complete results of 2026-12-28 until", text); self.assertIn("whatsmeow", text.split("Still missing")[1]); self.assertNotIn("zapo", text.split("Still missing")[1])


class Page(unittest.TestCase):
    def sizes(self, rounds): return {s["n"]: {(r["lib"], r["rt"]): r for r in s["rows"]} for s in publish.shown(page(rounds))[0]}

    def test_a_value_is_the_reference_times_the_ratio(self):
        s = self.sizes(everything()); self.assertEqual(s[250]["Zapo 1.14.0", "Node"]["v"]["direct"], [5, 5, 5]); self.assertEqual(s[250]["Baileys 7.3.0", "Node"]["v"]["direct"], [10, 10, 10])
        self.assertNotIn("p99", s[50]["Baileys 7.3.0", "Node"]["v"]); self.assertIn("p99", s[250]["Baileys 7.3.0", "Node"]["v"])

    def test_overloaded_in_half_of_the_rounds_has_no_value_but_all_counts(self):
        rounds = everything(); [overload(r, "zapo-bun") for r in rounds[5:8]]; z = self.sizes(rounds)[250]["Zapo 1.14.0", "Bun"]
        self.assertNotIn("group", z["v"]); self.assertIn("direct", z["v"]); self.assertEqual((z["over"]["group"], z["runs"]), (3, 5)); self.assertEqual(z["rel"], [500, 3, 6, 6, 0, 0, 9, 0, 0])

    def test_a_lost_message_is_shown(self):
        rounds = everything(); lose(rounds[5], "hypermeow"); self.assertEqual([r["rel"][1] for (n, _), r in self.sizes(rounds)[250].items() if n.startswith("HyperMeow")], [1])

    def test_an_overloaded_reference_leaves_no_speed(self):
        rounds = everything()
        for r in rounds[5:10]:
            for x in r["runs"]:
                if x["config"] == REF: x["phases"]["group-32"] = phase(True); x["metrics"]["groupP50"] = None
        s = self.sizes(rounds)[250]; self.assertFalse([1 for r in s.values() if "group" in r["v"]]); self.assertTrue(s["Baileys 7.3.0", "Node"]["over"]["group"])

    def test_unreleased_builds_have_a_name(self): self.assertEqual(publish.name("baileys-7.4.0-build-1", "7.4.0-build-1+0123456789ab"), "Baileys 7.4.0 Build 1")

    def test_versions_on_the_page_are_the_measured_ones(self):
        v = {(x["lib"], x["ver"]): x for x in publish.shown(page(everything()))[1]}; self.assertEqual(set(v), {("Baileys", "7.3.0"), ("Baileys", "7.0.0-rc14"), ("Zapo", "1.14.0"), ("HyperMeow", "16af0ec"), ("whatsmeow", "64f7de6"), ("whatsapp-rust", "0.9.0")})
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
