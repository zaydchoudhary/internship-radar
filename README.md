# Internship Radar

Finds network engineering, infrastructure and IT internships and puts them on a web page.
Checks every hour on GitHub Actions. No server, no database, no API keys.

**Site:** enable GitHub Pages (below) and it is at `https://<you>.github.io/internship-radar/`

## How it works

It is not a scraper in the usual sense. Greenhouse, Lever, Ashby, SmartRecruiters and Workday
all serve public JSON, so there is no browser, no HTML parsing and nothing to break when a
careers page gets redesigned. Two kinds of source:

1. **A broad feed** — the SimplifyJobs internship list, ~17,600 live listings in one request.
2. **Named employer boards** queried directly — Cisco, Equinix, CDW, Palo Alto Networks,
   Verizon, T-Mobile, Motorola Solutions, Arista, Cloudflare, Ciena, Cox, QTS and more.

Board slugs are **harvested, not guessed**. A Workday job URL contains the tenant and the site
slug (`cisco.wd5.myworkdayjobs.com/cisco_careers/job/...`), so every run re-reads them out of
the feed's own URLs. Hand-guessing found 2 of 12 employers; harvesting found over 1,100.

Every posting is scored against the keywords in `config.json`. Weights **add up** across
distinct matching terms, which is what keeps `Unix/Linux Systems Engineer Co-op` and drops
`Software Engineering Intern - C++ - Unix`. A veto list removes ML, optical, semiconductor,
MBA, product, backend and non-technical roles outright.

`docs/data.json` is both the website's data and the saved state — that is how deduplication
survives a runner that starts clean every hour.

## Nothing twice

Two separate guards, because the obvious one is not enough:

- **The sent ledger.** Each role that goes out is recorded as a hash of company + title, and
  that ledger is part of `docs/data.json`. A per-listing "emailed" flag is not sufficient on
  its own: listings are deleted once they age out, and the flag goes with them, so a reposted
  role would arrive a second time. The ledger ignores the location, so one role posted in two
  cities is one email and two entries on the site.
- **Your own tracker.** `applied.json` holds hashes of every role already in your application
  spreadsheet. Anything in it is dropped before scoring, and stored listings that reach the
  tracker later are removed on the next run. Only hashes are committed — this repository is
  public, and which companies you have applied to is nobody's business.

```sh
python sync_applied.py               # rebuild applied.json from the tracker, then commit it
python sync_applied.py --from-file   # read the .xlsx directly, if the logger app is not up
```

By default it asks a local app that holds the tracker (`127.0.0.1:8765/export-applied`) and
hashes what comes back. `--from-file` opens the `.xlsx` as a zip instead (stdlib only,
read-only), expecting company in column A and role in column B of a sheet named
`Applications`. GitHub Actions never sees the spreadsheet; it only reads the hashes you commit.

On this Mac it also runs itself. `local.radar-applied-sync` runs
`~/Library/Application Support/Internship Radar/sync-applied.py` at 03:40, which asks the app
for the tracked roles, hashes them and commits `applied.json` through `gh api`. It lives
outside `~/Documents` and never touches a clone, because macOS blocks a launchd-run process
from reading that tree — the working copy and the spreadsheet are both in it. Both writers
produce byte-identical output, so they never undo each other.

That job keeps its own copy of the hashing for the same reason, with a shared constant
asserted on both sides; `radar.py --check` fails if they ever drift.

## Make it yours

Everything tunable is in `config.json`; no code changes needed.

- **`areas`** — where you will work. Each area takes `states` (two-letter codes) and `cities`.
  `{"remote": true}` matches remote postings, `{"any_state": true}` is a catch-all for any
  other US state, matched last so your named areas keep their own groups. Delete the catch-all
  to restrict to your own areas.
- **`role_scores`** — tier 3 is the roles you actually want, tier 1 the weak signals. A tier 1
  term alone will not clear `min_score`, so it needs a second signal.
- **`veto`** — anything here is dropped no matter how well it scores.
- **`min_score`** — raise it for fewer, better matches.
- **`boards`** — add employers. For Workday, open any job on their site and read the tenant and
  slug straight out of the URL.

After editing, run `python radar.py --check`. It holds about 30 assertions, every one a case
the filter got wrong at some point.

## Setup

1. Fork or push this repo to GitHub (it must be **public** for free Actions and Pages).
2. **Settings → Pages → Source: Deploy from a branch → `main` / `/docs`.**
3. **Actions → Radar → Run workflow** to fill it immediately, or wait for the hour.

If the hourly job fails at the commit step with a permissions error, set
**Settings → Actions → General → Workflow permissions** to *Read and write permissions*.

### Optional: email digests

Add three repository secrets under Settings → Secrets and variables → Actions:
`RADAR_SMTP_USER`, `RADAR_SMTP_PASS` (a Gmail App Password, not your login) and
`RADAR_DIGEST_TO`. Without them the site still updates; nothing is emailed.

## Running it locally

```sh
python radar.py --dry      # one pass, print what it found, send nothing
python radar.py --check    # filter self check
python radar.py --status   # counts and health
python radar.py --export docs/data.json
```

`--dry` still writes to the local database; it only skips the email.

On a Mac, `python radar.py --install` adds a LaunchAgent that runs it hourly and emails you.
That is independent of the GitHub Actions copy and keeps its own state.
