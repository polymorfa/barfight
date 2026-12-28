# Setting up the repository on GitHub

The workflow runs only on standard runners, which are free for public repositories. These settings keep it that way and protect the private test server.

## Money

- Organisation → Billing → Budgets: a budget of **$0** for Actions with "Stop usage when budget limit is reached". Larger runners and extra storage then fail instead of costing money.
- `bench.json` lists the runner labels that are allowed. The workflow checks the label twice and refuses anything else.
- A result is a few kilobytes and is kept for 5 days. The compiled clients go into the Actions cache, which has its own limit of 10 GB per repository and removes old entries by itself.

## Who may start it

- Only people with write access can start a workflow. Give write access to as few people as possible.
- Settings → Actions → General: allow only actions by GitHub, require actions to be pinned to a full-length commit SHA, set the workflow token to read-only, and don't let Actions create or approve pull requests.
- Protect `main`: changes only through a pull request with one approval, no force pushes, no bypass. Add a `CODEOWNERS` file for `.github/`, `bench.py`, `Dockerfile` and `versions.json`.

## The secret

1. Create a machine account that can read **one** package, the test server image, and nothing else. Create a classic token for it with only `read:packages` and an expiry date.
2. Settings → Environments → new environment `benchmark`. Limit it to the branch `main`. Add these **environment** secrets, not repository secrets:
   - `TEST_SERVER_IMAGE`: the full image name with its digest, `registry/owner/name@sha256:…`
   - `TEST_SERVER_USER`: the name of the machine account
   - `TEST_SERVER_TOKEN`: its token
3. Optional: required reviewers for the environment. Someone then has to approve every round, those of the weekly run too.

The image must be private, and must not be linked to this repository, because a linked package can inherit the repository's access.

## The results page

A complete comparison on `main` updates https://barfight.polymorfa.com. Set it up in this order. The DNS record comes after the site has claimed the name; the other way round, somebody else could claim it.

1. Verify the domain: organisation settings → Pages → Add a domain → `polymorfa.com`. GitHub shows a TXT record named `_github-pages-challenge-polymorfa.polymorfa.com`. Add it in Cloudflare, wait until `dig` shows it, press Verify, and keep the record for good. It also covers `barfight.polymorfa.com`.
2. This repository → Settings → Pages → Build and deployment → Source: **GitHub Actions**.
3. Same page → Custom domain: `barfight.polymorfa.com` → Save. The DNS check fails for now. A deployment through Actions takes the domain from this setting; it neither needs nor reads a `CNAME` file.
4. Cloudflare: `CNAME`, name `barfight`, target `polymorfa.github.io`, **DNS only** (grey cloud). No wildcard record.
5. When the DNS check is green and the certificate is there (up to 24 hours): turn on Enforce HTTPS.
6. Settings → Environments → `github-pages`: limit it to the branch `main`.
7. Start the workflow once with "all" and "new page" ticked. Never tick it again unless the published results are lost.

Before you ever turn Pages off, remove the custom domain or delete the repository, delete the DNS record first.

A run of all three sizes with 8 rounds has 24 jobs, at most 8 at the same time. If a few jobs fail, use "Re-run failed jobs" within 5 days: the finished rounds are kept, and the page follows when all are there. The time limits in `bench.json` are estimates from another machine. Check them against the first real run.

The weekly run is switched off in `benchmark.yml` until the first complete page is online. Remove the two `#` there to switch it on.

The history lives in `data/results.json` on the page itself, so no job needs write access to the repository. The job `page` reads that file, checks it, adds the new comparison and builds the site. The job `deploy` publishes it; it is the only one with `pages: write` and `id-token: write`, and it runs only GitHub's action. An incomplete comparison, a value that [`publish.py`](../publish.py) doesn't know, or a published file that is missing or broken stops the job, and the page stays as it was. To recover the history after a loss, commit a saved copy as `site/saved-results.json` and start with "new page". Download a copy now and then.

## What protects the test server

- The round job fetches the image before anything else is on the machine, with a login that exists only in a temporary folder and is deleted in the same step. No later step gets the token.
- Dependencies of the clients are installed and compiled in a different job that has no secret, inside `docker build`.
- In the round job their code runs only in a container without network, without root, without added rights, without the Docker socket and without any folder of the machine. It can talk to the test server, not read its files.
- The output of the server is off. Only known numbers and fixed words leave the client container (`clean` in `bench.py`).
- The image is deleted at the end of the job, and GitHub deletes the machine.

What remains: whoever can change the workflow on `main`, or approve such a change, can read the token and the image. So can someone who breaks out of a container, or who takes over GitHub's own actions at the pinned commit. A client in the container can send any request to the server and learn how it behaves.

## x64 runners

Choose `ubuntu-24.04` when starting the workflow. It needs a test server image for `linux/amd64`; with an image for both platforms nothing else changes, because all base images in `versions.json` exist for both. Don't put x64 and arm64 rounds into one table.
