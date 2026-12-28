import copy, json, os, re, subprocess, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, f"{ROOT}/tests"]
import bench, publish
from made_up import REF, everything, jobs, lose, overload, page, phase, round_, run

read = lambda p: open(f"{ROOT}/{p}").read()


class Publish(unittest.TestCase):
    def refused(self, f, *a): self.assertRaises(publish.Refused, f, *a)

    def changed(self, change, cell="conns-250", n=1):
        rounds = everything(); change(next(r for r in rounds if (r["cell"], r["round"]) == (cell, n))); return rounds

    def test_good_page(self):
        p = page(everything()); self.assertEqual([e["connections"] for e in p["history"]], [50, 250, 500]); self.assertEqual(p["history"][1]["configs"]["zapo-node"]["ratio"]["dmP50"], [0.5, 0.5, 0.5])

    def test_history_grows_and_a_repeated_run_replaces_its_entries(self):
        p = page(everything(), old=page(everything(), old=page(everything())), run_id=2); self.assertEqual([e["runId"] for e in p["history"]], [1, 1, 1, 2, 2, 2])

    def test_every_size_and_every_round_must_be_there(self):
        for cell in bench.ready(): self.refused(page, [r for r in everything() if r["cell"] != cell]); self.refused(page, everything()[:-1])
        self.refused(page, everything() + [round_(7)]); self.refused(page, everything() + [round_(1)])
        one = [j for j in jobs() if j["cell"] == "conns-250"]; self.refused(page, [round_(0), round_(1)], one)

    def test_incomplete_round(self):
        for change in (lambda r: r["runs"].pop(), lambda r: r["runs"][0].update(status="server-stalled"), lambda r: run(r, REF).update(status="timeout")): self.refused(page, self.changed(change))

    def test_a_library_that_fails_is_a_result(self):
        p = page(self.changed(lambda r: run(r, "zapo-bun").update(status="timeout", metrics=dict.fromkeys(bench.METRICS)))); self.assertEqual(p["history"][1]["configs"]["zapo-bun"]["messages"]["brokeOff"], 1)

    def test_overloaded_hides_no_count(self):
        p = page(self.changed(lambda r: overload(r, "zapo-bun", "dm"))); m = p["history"][1]["configs"]["zapo-bun"]["messages"]
        self.assertEqual((m["overloaded"], m["counts"]["lost"], m["counts"]["notSent"], m["counts"]["outOfOrder"]), ({"dm": 1}, 1, 2, 3)); self.assertEqual(p["latest"]["conns-250"]["phases"]["zapo-bun"]["dm"]["failedWhy"], {"timeout": 2})

    def test_counts_that_do_not_add_up_are_refused(self):
        self.refused(page, self.changed(lambda r: r["runs"][0]["phases"].update(dm=phase(received=19))))

    def test_rounds_from_before_the_overload_rule_are_not_read(self):
        with tempfile.TemporaryDirectory() as d:
            json.dump({**round_(0), "schema": 1}, open(f"{d}/x-0.json", "w")); self.assertEqual(bench.load(d), [])

    def test_everything_unknown_is_refused(self):
        good = page(everything())
        def bad(change):
            p = copy.deepcopy(good); change(p); self.refused(publish.PAGE, p, "p")
        e = lambda p: p["history"][0]
        bad(lambda p: p.update(extra=1)); bad(lambda p: e(p).update(note="x")); bad(lambda p: e(p).update(runner="self-hosted")); bad(lambda p: e(p).update(cpus=["<b>"])); bad(lambda p: e(p).update(date="today"))
        bad(lambda p: e(p)["configs"].update(other={})); bad(lambda p: e(p)["versions"].update(zapo="a b")); bad(lambda p: e(p)["configs"]["zapo-node"]["value"].update(dmP50="5"))
        bad(lambda p: e(p)["configs"]["zapo-node"]["value"].update(dmP50=float("nan"))); bad(lambda p: e(p)["configs"]["zapo-node"]["value"].update(dmP50=True)); bad(lambda p: p["latest"]["conns-250"]["rounds"][0]["runs"][0].update(status="log text"))
        bad(lambda p: p["latest"]["conns-250"]["rounds"][0]["noise"].append({"code": "log text", "config": None, "value": None}))

    def test_a_missing_broken_or_huge_page_stops_everything(self):
        with tempfile.TemporaryDirectory() as d:
            self.refused(publish.previous, f"{d}/none")
            for raw in ("", "<html>", "{}", "[]", " " * (publish.MAX_BYTES + 1)):
                open(f"{d}/x", "w").write(raw); self.refused(publish.previous, f"{d}/x")

    def test_the_command_writes_a_page_only_when_a_size_is_not_missing(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(f"{d}/r")
            for r in everything(): json.dump(r, open(f"{d}/r/{r['cell']}-{r['round']}.json", "w"))
            go = lambda: subprocess.run([sys.executable, "-B", f"{ROOT}/publish.py", "--rounds", f"{d}/r", "--expected", json.dumps(jobs()), "--runner", "ubuntu-24.04-arm", "--run-id", "1", "--new-page", "--out", f"{d}/site"], capture_output=True, text=True)
            r = go(); self.assertEqual(r.returncode, 0, r.stderr); publish.previous(f"{d}/site/data/results.json"); self.assertTrue(os.path.exists(f"{d}/site/fonts/Geist-LICENSE.txt"))
            before = open(f"{d}/site/index.html").read(); os.remove(f"{d}/r/conns-500-1.json"); r = go(); self.assertNotEqual(r.returncode, 0); self.assertIn("nothing is published", r.stderr); self.assertEqual(open(f"{d}/site/index.html").read(), before)


class Page(unittest.TestCase):
    def sizes(self, rounds):
        p = page(rounds); return {e["connections"]: {(r["lib"], r["rt"]): r for r in publish.shown(e, p["latest"][e["cell"]])["rows"]} for e in p["history"]}

    def test_a_value_is_the_reference_times_the_ratio(self):
        s = self.sizes(everything()); self.assertEqual(s[250]["Zapo 1.14.0", "Node"]["v"]["direct"], [5, 5, 5]); self.assertEqual(s[250]["Baileys 7.3.0", "Node"]["v"]["direct"], [10, 10, 10])
        self.assertNotIn("p99", s[50]["Baileys 7.3.0", "Node"]["v"]); self.assertIn("p99", s[250]["Baileys 7.3.0", "Node"]["v"])

    def test_overloaded_in_half_of_the_rounds_has_no_value_but_all_counts(self):
        rounds = everything(); overload(rounds[2], "zapo-bun"); z = self.sizes(rounds)[250]["Zapo 1.14.0", "Bun"]
        self.assertNotIn("group", z["v"]); self.assertIn("direct", z["v"]); self.assertEqual((z["over"]["group"], z["runs"]), (1, 2)); self.assertEqual(z["rel"], [200, 1, 2, 2, 0, 0, 3, 0, 0])

    def test_a_lost_message_is_shown(self):
        rounds = everything(); lose(rounds[2], "hypermeow"); self.assertEqual([r["rel"][1] for (n, _), r in self.sizes(rounds)[250].items() if n.startswith("HyperMeow")], [1])

    def test_an_overloaded_reference_leaves_no_speed(self):
        rounds = everything()
        for r in rounds[2:4]:
            for x in r["runs"]:
                if x["config"] == REF: x["phases"]["group-32"] = phase(True); x["metrics"]["groupP50"] = None
        s = self.sizes(rounds)[250]; self.assertFalse([1 for r in s.values() if "group" in r["v"]]); self.assertTrue(s["Baileys 7.3.0", "Node"]["over"]["group"])

    def test_unreleased_builds_have_a_name(self): self.assertEqual(publish.name("baileys-7.4.0-build-1", "7.4.0-build-1+0123456789ab"), "Baileys 7.4.0 Build 1")

    def test_versions_on_the_page_are_the_pinned_ones(self):
        html = read("site/index.html")
        for k in {c["lib"] for c in bench.CFG["configs"].values() if "notReady" not in c}:
            v = bench.PINS["libraries"][k]["version"]; self.assertIn(v.split("-")[-1][:7] if v.startswith("v0.0.0-") else v, html, k)

    def test_nothing_from_outside_and_nothing_left_over(self):
        html = read("site/index.html")
        self.assertFalse(re.findall(r"<script[^>]+src|<link[^>]+href=.https?:|@import|url\((?!fonts/|\"data:)|fetch\(|sendBeacon|/Users/|MacBook", html))
        self.assertEqual(set(re.findall(r"\{\{(\w+)\}\}", html)), {"SYMBOL", "LOCKUP", "PT", "DATA"})
        with tempfile.TemporaryDirectory() as d: publish.build(page(everything()), f"{d}/x", example=True); self.assertNotIn("{{", open(f"{d}/x/index.html").read()); self.assertFalse(os.path.exists(f"{d}/x/data/results.json"))

    def test_every_translation_is_used(self):
        html = read("site/index.html"); norm = lambda s: re.sub(r"\s+", " ", s); html += "".join(f"{{w}} uses {{n}} less {k}" for k in ("CPU", "memory"))  # put together in the script
        self.assertEqual([k for k in json.loads(read("site/pt-BR.json")) if norm(k) not in norm(html)], [])


if __name__ == "__main__": unittest.main()
