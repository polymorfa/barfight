# Setting up the repository on GitHub

The workflow runs only on standard runners, which are free for public repositories. These settings keep it that way and protect the private test server.

## Money

- Organisation → Billing → Budgets: a budget of **$0** for Actions with "Stop usage when budget limit is reached". Larger runners and extra storage then fail instead of costing money.
- `bench.json` lists the runner labels that are allowed. The workflow checks the label twice and refuses anything else.
- A result is a few kilobytes and is kept for 5 days. The compiled clients go into the Actions cache, which has its own limit of 10 GB per repository and removes old entries by itself.

## Who may start it

- Only people with write access can start a workflow. Give write access to as few people as possible.
- The workflow `Check` runs the tests. It is started by hand too.
- Settings → Actions → General: allow only actions by GitHub, require actions to be pinned to a full-length commit SHA, set the workflow token to read-only, and don't let Actions create or approve pull requests.
- Protect `main`: changes only through a pull request with one approval, no force pushes, no bypass. Add a `CODEOWNERS` file for `.github/`, `bench.py`, `Dockerfile` and `versions.json`.

## The test server

The finished image is a file in the private repository `polymorfa/barfight-server`. Nothing else is in there: no source and no recipe. `bench.json` pins the commit, the SHA-256 of the file, the ID of the image and GitHub's host key.

1. An SSH key pair was made for this one purpose. Its public half is a **read-only deploy key** of `polymorfa/barfight-server`, so it opens that repository and no other. No extra account and no personal token is needed.
2. Its private half is the **environment** secret `TEST_SERVER_KEY` in Settings → Environments → `benchmark`. The environment is limited to the branch `main`. Don't store it as a repository secret.
3. Optional: required reviewers for the environment. Someone then has to approve every round, those of the weekly run too.

New key: `ssh-keygen -t ed25519 -N '' -f key`, add `key.pub` as a deploy key without write access, run `gh secret set TEST_SERVER_KEY -R polymorfa/barfight --env benchmark < key`, remove the old deploy key, delete both files.

New image: commit the file to `polymorfa/barfight-server` and change the pins under `server` in `bench.json`. Results measured with another image can't stand in one table with older ones, so all libraries have to run again.

## The results page

A complete comparison on `main` updates https://barfight.polymorfa.com. Set it up in this order. The DNS record comes after the site has claimed the name; the other way round, somebody else could claim it.

1. Verify the domain: organisation settings → Pages → Add a domain → `polymorfa.com`. GitHub shows a TXT record named `_github-pages-challenge-polymorfa.polymorfa.com`. Add it in Cloudflare, wait until `dig` shows it, press Verify, and keep the record for good. It also covers `barfight.polymorfa.com`.
2. This repository → Settings → Pages → Build and deployment → Source: **GitHub Actions**.
3. Same page → Custom domain: `barfight.polymorfa.com` → Save. The DNS check fails for now. A deployment through Actions takes the domain from this setting; it neither needs nor reads a `CNAME` file.
4. Cloudflare: `CNAME`, name `barfight`, target `polymorfa.github.io`, **DNS only** (grey cloud). No wildcard record.
5. When the DNS check is green and the certificate is there (up to 24 hours): turn on Enforce HTTPS.
6. Settings → Environments → `github-pages`: limit it to the branch `main`.
7. Start the workflow once with "small", a check with 20 and 50 connections that never changes the page. When its report is fine, start it with "all", all libraries and "new page" ticked. Never tick it again unless the published results are lost.

Before you ever turn Pages off, remove the custom domain or delete the repository, delete the DNS record first.

A run of all three sizes with 8 rounds has 24 jobs, at most 8 at the same time. If a few jobs fail, use "Re-run failed jobs" within 5 days: the finished rounds are kept, and the page follows when all are there. The time limits in `bench.json` are estimates from another machine. Check them against the first real run.

The weekly run starts on Sundays at 03:23 UTC. It is on hold at the moment: its lines in `benchmark.yml` are commented out. All runs share one concurrency group: a run waits until the one before it has ended. GitHub keeps only one waiting run and cancels it when another one is started, so don't start a third. GitHub also switches off the schedule of a public repository after 60 days without a commit; Actions → Benchmark → Enable workflow turns it on again.

The history lives in `data/results.json` on the page itself, so no job needs write access to the repository. The job `page` reads that file, checks it, adds the new results and builds the site. A run of some libraries whose reference is out of line ends in this job with the word FLAGGED and the values on the summary page of the run. Nothing is published then. Run it again, or run all libraries. The job `deploy` publishes it; it is the only one with `pages: write` and `id-token: write`, and it runs only GitHub's action. An incomplete comparison, a value that [`publish.py`](../publish.py) doesn't know, or a published file that is missing or broken stops the job, and the page stays as it was. To recover the history after a loss, commit a saved copy as `site/saved-results.json` and start with "new page". Download a copy now and then.

## What protects the test server

- The round job fetches the image before any library is on the machine. The key and the file exist only in a temporary folder and are deleted in the same step. No later step gets the key.
- Dependencies of the clients are installed and compiled in a different job that has no secret, inside `docker build`.
- In the round job their code runs only in a container without network, without root, without added rights, without the Docker socket and without any folder of the machine. It can talk to the test server, not read its files.
- The output of the server is off. Only known numbers and fixed words leave the client container (`clean` in `bench.py`).
- The image is deleted at the end of the job, and GitHub deletes the machine.

What remains: whoever can change the workflow on `main`, or approve such a change, can read the key and the image. So can someone who breaks out of a container, or who takes over GitHub's own actions at the pinned commit. A client in the container can send any request to the server and learn how it behaves.

## x64 runners

The image of the test server is for `linux/arm64` only, so a start on `ubuntu-24.04` is refused. All base images in `versions.json` exist for both platforms. With a server image for `linux/amd64`, add the label to `server.runners` in `bench.json` and to the choices in `benchmark.yml`. Results from x64 and arm64 never share a table.
