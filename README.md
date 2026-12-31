# barfight

Benchmarks for WhatsApp libraries

This repository measures how fast WhatsApp client libraries send and receive messages, and how much CPU and memory they need. It runs on GitHub's free runners, against barback on the same machine. barback is Polymorfa's own WhatsApp test server, written in Rust. No message goes to WhatsApp. The results are at [barfight.polymorfa.com](https://barfight.polymorfa.com).

Polymorfa runs this benchmark and maintains HyperMeow, one of the libraries in it. People at Polymorfa also maintain Baileys and whatsapp-rust. The clients, the workload and the rules are in this repository, so you can check them. Corrections from maintainers of any library are welcome.

## What is compared

| Library | Version | Runs on |
|---|---|---|
| [Baileys](https://github.com/WhiskeySockets/Baileys) | 7.4.0, 7.3.0 and 7.0.0-rc14 | Node.js, Bun |
| [zapo](https://github.com/vinikjkkj/zapo) | 1.14.0, plain and with `@zapo-js/native` 0.1.0 | Node.js, Bun |
| [whatsmeow](https://github.com/tulir/whatsmeow) | commit `64f7de68a738` | Go |
| [HyperMeow](https://github.com/polymorfa/hypermeow) | commit `16af0ec7cff6` | Go |
| [whatsapp-rust](https://github.com/oxidezap/whatsapp-rust) | 0.9.0 | Rust |

Older versions leave the normal list and stand in a group of their own, with the results they had. Baileys 7.3.0 stays the reference of every round.

Only published versions are compared. The one exception is builds of an upcoming version of Baileys. They are built from a pinned commit of its public repository and marked as unreleased. A build of the final commit loses the mark once npm has that version. If such a build loses messages before it has its first row, we look for the cause first. From then on it is treated like every other library. [versions.json](versions.json) has the exact pins, also of Node.js, Bun, Go and Rust. The two Go libraries are pinned to a commit because whatsmeow publishes no releases and the only standing tag of HyperMeow is from August 2026. Dependencies are the ones npm, Go and Cargo chose on the day of the pin.

## What is measured

One process opens 50, 250 or 500 connections, and they write to each other with end-to-end encryption. Each size is a comparison of its own.

| Phase | Traffic |
|---|---|
| Connect | one new login per connection, 16 at a time |
| Mixed, 12 to 20 s | direct and group texts, replies, reactions, edits, images, videos, a few documents |
| Direct, 15 to 25 s | texts to one person |
| Group, 10 to 20 s | texts to groups of 32 |
| First message, 12 to 14 s | the first message to 8 new groups of 256; members without a connection exist only as addresses |

The rate per connection is the same for every size; only the first messages are always 8. A larger size sends more messages per second, so its phases are shorter. The lengths are in [workload.json](harness/workload.json). Reported are the latency from the scheduled time to the arrival (p50), CPU time per received message, peak memory, the time until every session is ready (logged in, and the server holds its keys, so that others can write to it), and the messages that were lost, doubled, unreadable, out of order or wrong. Unreadable means that a message could not be decrypted at the first attempt; if the library asks for it again and it arrives, it is not lost. Memory is what belongs to the process alone, without shared program files.

The slowest 1% (p99) is shown only for direct messages, and only when at least 1,000 of them are planned in a run. That is the case with 250 and 500 connections. It varies a lot between rounds, so read it together with its range. The group phase sends too few messages for it at every size. The p50 of groups with 50 connections rests on fewer than 20 messages to 31 receivers each, so it is less exact.

## How

- The send times come from one seeded schedule, the same for every library. [`harness/analyze.py`](harness/analyze.py) judges the logs of all clients the same way.
- **One job is one complete round of one size.** All libraries run one after another on the same machine. Each round starts at another library, and every second one runs backwards.
- **Only one kind of processor is measured: Neoverse N2.** GitHub also hands out others, and the ratios between libraries depend on them. The first step of a job reads the processor. On any other kind the job ends within seconds, before anything is loaded.
- All sizes and rounds run at the same time, in one wave of 6 rounds each. More jobs start than are needed. Those that reach the right processor first measure, the others end. A size gets 6 more rounds when the 95% range of a main number of a library is wider than 15% to either side. Only this spread decides, never the result. A value for which Baileys 7.3.0 was at its limit does not count for this, because more rounds would not make it more exact. Missing rounds are started again.
- GitHub's machines are shared and differ from job to job. So a result is a **ratio to Baileys 7.3.0 on Node.js in the same round**. The report shows the median of these ratios and the lowest and highest. Absolute values are only there for orientation. The one exception is a value for which Baileys 7.3.0 was at its limit: it was overloaded in at least one round, or its highest round is more than twice its lowest. A ratio to it says nothing there, so the page shows the median of what was measured for each library itself, and says so.
- With 50 and 250 connections, Baileys 7.3.0 on Node.js runs twice in each round. The difference between its two runs shows how exact the round is. With 500 it runs once, because it takes much longer there.
- A new build of Baileys is also compared directly with the build before it, in the same rounds. The report starts with everything that got worse by more than 2.5% and by more than chance explains (95% range of the ratios). For this, the rounds have rows that are never on the results page: the build before, and the new build with its default settings when the page shows it with another setting.
- The delivery time of every direct message is kept for 30 days as an artifact of the run (`samples-…`).
- barback and the harness share core 0, the client has cores 1 to 3.
- Every run records the CPU model, time taken by other guests of the host (steal), other load and the speed of a core. A round over the limits in [bench.json](bench.json) is marked as noisy and stays in the report. The limits were set before the first round.
- `/tmp` is in memory, 2 GB for every library. That is more than three times the media of the largest phase. The highest use is recorded.
- Clients have no network except loopback. Any attempt to leave the machine fails the run.

### Lost, failed, not finished, overloaded

Every message is followed from its planned time to its arrival: planned, started, accepted by the library, reached barback, handed out, received. These counts are kept apart and add up:

- **Lost**: the library reported the send as done, the queue ran empty, and the message never arrived.
- **Not sent**: the library gave an error. The reasons are counted.
- **Not finished**: still on its way when the wait ended.
- **After a retry**: the message arrived, but only after the receiver asked for it again or barback handed it out a second time.
- **Downloads failed**: the message arrived, but the library could not fetch its image, video or document. The message is not counted as lost.
- **Out of order**: a message arrived after a later one of the same sender in the same chat. Different chats and senders are not compared.

After each phase the harness waits until the queue is empty, for at most 180 seconds. A phase is **overloaded** when that is not enough, when the queue of the phase before it was not empty, or when sends still start more than 1 second late in its last 5 seconds (median). For an overloaded phase no latency and no ratio is shown, because they would describe the queue. All counts of messages stay visible.

These limits are the same for every library and every size. They were set after a trial run at 1,000 connections, in which some clients could not keep up. That run and all rounds before the rule are not used as results.

## Limits of this benchmark

- barback is not WhatsApp. It has no internet latency, no rate limits and no old history. Its code is private, so you can't repeat the runs without access to it.
- Go and Rust can use all three client cores. Node.js and Bun run a library's code on one thread. Compare CPU per message, not only latency.
- All libraries keep their keys in memory. A database costs more, in each library a different amount. The two Go libraries ship only SQL stores, so they use [an in-memory store of this repository](clients/go/memstore.go).
- Defaults are used wherever possible. All other settings:
  - **Baileys**: the cache for keys that its README recommends, `getMessage` to look up sent messages, and no cache for group data. It logs warnings only.
  - **Baileys 7.4.0 since build 3**: `persistAllMessageSecrets: false`. Saves message secrets only for polls, events and bot prompts, like Zapo's default. Baileys saves them for every message unless you turn this off. 7.3.0 runs with its default. The list on the results page says which results were measured with this setting.
  - **Zapo + native**: Zapo with its optional module `@zapo-js/native` 0.1.0, which does key exchanges and signatures in WebAssembly. Zapo uses it by itself once it is installed. The results page shows Zapo in its default form, without it. The values with it are in the raw results.
  - **whatsmeow and HyperMeow**: the in-memory store of this repository.
  - **whatsapp-rust**: a fixed WhatsApp version instead of asking for the newest one, and no signature checks at login, as described below.
- barback signs logins with its own key. whatsapp-rust can't be given another key, so it skips the two signature checks of each login that the other libraries make. This only touches the time to connect.
- Every client writes one line per message and checks the hash of each file. This is a larger share of the work for the cheaper libraries.
- Up to 500 connections in one process at a steady, moderate rate. Other loads can give another order.
- A difference smaller than the one between the two reference runs means nothing.

## Run it

People with write access: Actions → Benchmark → Run workflow. The report is on the summary page of the run.

- **all** measures all three sizes and updates the results page when everything is complete. "libraries" is `usual` by default: the newest build of Baileys and Zapo, beside the reference, and the build before it for the report. The other libraries run again when their version or the test changes, and in the weekly run, which is paused at the moment.
- **quick** is a short check with 250 connections. Each runtime is measured on machines of its own, with shorter phases and the reference once per round. Its numbers are for a first look and never reach the page.
- **small** is one round with 20 and 50 connections, and never reaches the page either.
- A single size gives a report and leaves the page as it is. So does every run with "hold", which is on by default. Only a run with "hold" switched off can change the page: "all" with its own rounds, or later "add" with the rounds of some libraries from the same commit.

A measuring run never compiles anything. After a pin or a file of a client has changed, start the workflow **Clients** first. It builds only what changed and keeps the rest, also the Rust core of Baileys, which is kept by the hash of its sources. Two measuring runs never overlap. [docs/setup.md](docs/setup.md) lists the settings the repository needs.

"libraries" takes `usual`, `all` or names from [versions.json](versions.json) with commas, such as `zapo` or `zapo@1.14.0, hypermeow`. From a terminal:

```sh
gh workflow run clients.yml -R polymorfa/barfight                                    # after a pin
gh workflow run benchmark.yml -R polymorfa/barfight -f cell=quick                    # quick check
gh workflow run benchmark.yml -R polymorfa/barfight -f cell=all                      # newest build and Zapo, measured only
gh workflow run benchmark.yml -R polymorfa/barfight -f cell=all -f libraries=all     # everything
```

A run of some libraries replaces only their rows on the results page. These rules keep the table fair:

- The reference runs in every round of every run.
- Results stand in one table only if they were measured with the same workload, the same measuring code, the same barback, the same base images and the same kind of runner. If one of them changes, all libraries have to run again. The run says so before it starts, and the page keeps the last complete table until the new one is complete.
- Every size needs at least 6 rounds. All rounds of the commit since the last published result of these libraries are put together, and all of them count, whatever their result. A round is left out only when the test server failed, a run was killed from outside or the reference did not finish. The page says how many rounds count and how many ran.
- The reference has to agree with the table: its median has to lie within the lowest and highest round there, with 15% added on both sides. Values for which the reference was at its limit are left out. The slowest 1% may differ by a factor of 2, because it changes that much between rounds. Otherwise the run is flagged and nothing is published.
- Each round is compared with the reference beside it, on the same machine.

Older results stay in the history, with version, date and link to the run.

A measurement that ended because of the test server is listed in the report, with the reason. It is repeated once, for any library, only if the reason is that two groups got the same address: that happens before any message is sent. A second stop counts as a failed round. Repeats are listed in the report and on the page. The choice "page" measures nothing. It builds the page again from the published results, after a change of its texts. "diagnose" names the reasons when messages were lost or not sent, and lists the way of each of them in the result file. Such a run never updates the page. Texts are shown only when they are in [log-lines.txt](log-lines.txt), which was collected from the public source of the libraries.

On your own Linux machine with Docker, four cores, 16 GB of memory and a local image `test-server`:

```sh
python3 bench.py check
python3 bench.py build
for r in 0 1 2; do python3 bench.py round --cell conns-250 --round $r --out out; done
python3 bench.py report out
```

The other sizes are `conns-50` and `conns-500`. `python3 tests/made_up.py DIR` writes an example of the results page with made-up numbers and a notice that says so. Two more comparisons are planned and refused for now: Bun compiled ahead of time with its experimental flag `--aot`, and SQLite against Postgres.

## Add or update a library

`python3 bench.py pin zapo 1.14.0` changes the version in `versions.json` and in the lock file next to the client. Run `python3 bench.py check`, commit, start the workflow "Clients", then a run for that library. For an unreleased build of Baileys, `pin` takes the full commit instead of a version, and its configurations in `bench.json` carry `"upcoming": true`. Two builds of the same version have a `build` number in `versions.json`, which the page shows behind the version. A client reads one JSON file, takes commands on its standard input and writes one log line per message; the three in [`clients/`](clients) follow the same contract.

The code is under the [MIT license](LICENSE). The license does not cover the name and the logos of Polymorfa in `site/brand/`. The font Geist in `site/fonts/` has [its own license](site/fonts/Geist-LICENSE.txt).
