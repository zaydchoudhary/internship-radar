#!/usr/bin/env python3
"""Internship Radar - watches for network engineering / infrastructure internships.

One file, standard library only. Each pass:
  1. pulls a broad internship feed (thousands of live listings)
  2. queries named employer job boards directly (Workday / Greenhouse / Lever /
     Ashby / SmartRecruiters), using board slugs harvested from the feed itself
  3. scores every posting against the role keywords, vetoes the noise
  4. keeps only the areas in config.json, drops anything already seen
  5. emails a digest of what is new

Usage
  radar.py                 one pass, email anything new            (what launchd runs)
  radar.py --dry           one pass, no email, print the table
  radar.py --digest        rebuild the last digest and open it
  radar.py --all           digest of everything on file, not just new
  radar.py --install       write and load the LaunchAgent
  radar.py --setup-email   write smtp.json (you type your own password)
  radar.py --status        counts, last run, next steps
  radar.py --check         run the filter self check
  radar.py --import FILE   load listings saved by a previous run
  radar.py --export FILE   write every listing to JSON (the website's data)
"""
import datetime, json, os, re, sqlite3, sys, time, hashlib, smtplib, subprocess
import urllib.request, urllib.error, urllib.parse
import concurrent.futures as futures
from email.message import EmailMessage

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "radar.db")
CFG_PATH = os.path.join(HERE, "config.json")
SMTP_PATH = os.path.join(HERE, "smtp.json")
DIGEST_PATH = os.path.join(HERE, "digest.html")
LOG_PATH = os.path.join(HERE, "radar.log")
LABEL = "local.internship-radar"
PLIST = os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist")
# touch this to retire the Mac schedule for good: it stops the self-heal below from
# quietly reinstalling the agent the next time anyone runs radar.py by hand.
RETIRED = os.path.join(HERE, "retired")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


# ---------------------------------------------------------------- plumbing

def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}"
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def cfg():
    with open(CFG_PATH) as f:
        return json.load(f)


def http(url, data=None, timeout=30, tries=3):
    """GET, or POST when data is given. Returns parsed JSON or raises."""
    headers = {"User-Agent": UA, "Accept": "application/json"}
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, data=body, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            # 4xx other than 429 will not fix itself, so stop early
            if e.code != 429 and 400 <= e.code < 500:
                raise
            last = e
        except Exception as e:
            last = e
        time.sleep(1.5 * (attempt + 1))
    raise last


# ---------------------------------------------------------------- matching

def matcher(terms):
    """Word-boundary alternation. Keeps 'ux' out of 'linux' and 'ml' out of 'html'."""
    if not terms:
        return None
    parts = sorted((re.escape(t.strip().lower()) for t in terms if t.strip()), key=len, reverse=True)
    return re.compile(r"\b(?:" + "|".join(parts) + r")\b")


INTERN = re.compile(r"\b(intern|interns|internship|internships|co-?op|co-?ops|"
                    r"summer analyst|early career|early talent|apprentice|trainee|placement)\b", re.I)
REMOTE = re.compile(r"\b(remote|work from home|wfh|anywhere|distributed|virtual|hybrid)\b", re.I)
US_WIDE = re.compile(r"\b(united states|usa|u\.s\.|nationwide|multiple locations|various locations|"
                     r"\d+ locations)\b", re.I)
FOREIGN = re.compile(r"\b(canada|ontario|quebec|british columbia|india|bangalore|bengaluru|hyderabad|"
                     r"pune|chennai|united kingdom|london|ireland|dublin|germany|munich|berlin|france|"
                     r"paris|spain|netherlands|amsterdam|poland|israel|tel aviv|japan|tokyo|china|"
                     r"shanghai|beijing|shenzhen|singapore|australia|sydney|brazil|mexico|philippines|"
                     r"taiwan|korea|vietnam|malaysia|switzerland|sweden|denmark|norway|finland|italy|"
                     r"portugal|romania|czech|hungary|austria|belgium|egypt|turkey|argentina|chile|"
                     r"colombia|costa rica|new zealand|south africa|dubai|uae|saudi)\b", re.I)

STATE_NAME = {
    "AL": "alabama", "AK": "alaska", "AZ": "arizona", "AR": "arkansas", "CA": "california",
    "CO": "colorado", "CT": "connecticut", "DE": "delaware", "FL": "florida", "GA": "georgia",
    "HI": "hawaii", "ID": "idaho", "IL": "illinois", "IN": "indiana", "IA": "iowa",
    "KS": "kansas", "KY": "kentucky", "LA": "louisiana", "ME": "maine", "MD": "maryland",
    "MA": "massachusetts", "MI": "michigan", "MN": "minnesota", "MS": "mississippi",
    "MO": "missouri", "MT": "montana", "NE": "nebraska", "NV": "nevada",
    "NH": "new hampshire", "NJ": "new jersey", "NM": "new mexico", "NY": "new york",
    "NC": "north carolina", "ND": "north dakota", "OH": "ohio", "OK": "oklahoma",
    "OR": "oregon", "PA": "pennsylvania", "RI": "rhode island", "SC": "south carolina",
    "SD": "south dakota", "TN": "tennessee", "TX": "texas", "UT": "utah", "VT": "vermont",
    "VA": "virginia", "WA": "washington", "WV": "west virginia", "WI": "wisconsin",
    "WY": "wyoming", "DC": "district of columbia",
}


def state_hit(hay, code):
    """True when a location string names this state, by code or by full name."""
    code = code.upper()
    if re.search(r"(?:^|[,|/(]\s*)" + code + r"(?:\s*(?:$|[,|/)]))", hay, re.I):
        return True
    name = STATE_NAME.get(code)
    return bool(name and re.search(r"\b" + name + r"\b", hay, re.I))


def area_of(locations, conf):
    """Which configured area this posting sits in, or None to drop it."""
    hay = " | ".join(str(l) for l in locations if l and str(l).strip())
    if not hay:
        return None
    named = {code for code in STATE_NAME if state_hit(hay, code)}
    if FOREIGN.search(hay) and not (named or US_WIDE.search(hay)):
        return None

    def wanted(spec):
        return {s.upper() for s in spec.get("states", [])}

    # 1. the posting names a state he wants
    for name, spec in conf["areas"].items():
        if named & wanted(spec):
            return name
    # 2. it names a city he wants, and no other state contradicts it.
    #    This is what keeps "Aurora, CO" out of Chicagoland.
    for name, spec in conf["areas"].items():
        if named and not (named & wanted(spec)):
            continue
        for city in spec.get("cities", []):
            if re.search(r"\b" + re.escape(city.lower()) + r"\b", hay, re.I):
                return name
    # 3. remote, or no area stated at all
    for name, spec in conf["areas"].items():
        if spec.get("remote") and REMOTE.search(hay):
            return name
        if spec.get("us_wide") and US_WIDE.search(hay):
            return name
    # 4. anywhere else in the US. He relocates for an internship, so a named US state
    #    that is not one of his home areas still counts, it just groups on its own.
    #    Checked last so Remote and his four areas keep their own groups.
    for name, spec in conf["areas"].items():
        if spec.get("any_state") and named:
            return name
    return None


def score_of(title, conf, M):
    """Role score, or None when a veto word kills it.

    Weights add up across distinct matching terms, which is what separates a real
    sysadmin posting ("Unix/Linux Systems Engineer") from a software one that merely
    mentions the same word ("Software Engineering Intern - C++ - Unix").
    """
    t = (title or "").lower()
    if M["veto"] and M["veto"].search(t):
        return None
    total = 0
    for weight, m in M["roles"].items():
        if m:
            total += int(weight) * len(set(m.findall(t)))
    return min(total, 8)


# ---------------------------------------------------------------- sources

def rec(source, company, title, locations, url, posted=0, active=True):
    if isinstance(locations, str):
        locations = [locations]
    return {"source": source, "company": (company or "").strip(),
            "title": (title or "").strip(), "locations": [str(l) for l in (locations or [])],
            "url": (url or "").strip(), "posted": int(posted or 0), "active": bool(active)}


def fetch_feed(conf):
    """The broad aggregator feed. One request, thousands of listings."""
    out = []
    for url in conf["feeds"]:
        try:
            data = http(url, timeout=60)
        except Exception as e:
            log(f"  feed failed {url.rsplit('/', 3)[-1]}: {type(e).__name__} {e}")
            continue
        for r in data if isinstance(data, list) else []:
            if not r.get("is_visible", True):
                continue
            out.append(rec("feed", r.get("company_name"), r.get("title"),
                           r.get("locations") or [], r.get("url"),
                           r.get("date_posted"), r.get("active", True)))
    return out


SLUG = {
    "workday": re.compile(r"https?://([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/"
                          r"(?:[a-z]{2}-[A-Z]{2}/)?([^/?#]+)/job/", re.I),
    "greenhouse": re.compile(r"(?:boards|job-boards)\.greenhouse\.io/([^/?#]+)", re.I),
    "lever": re.compile(r"jobs\.lever\.co/([^/?#]+)", re.I),
    "ashby": re.compile(r"jobs\.ashbyhq\.com/([^/?#]+)", re.I),
    "smartrecruiters": re.compile(r"jobs\.smartrecruiters\.com/([^/?#]+)", re.I),
}


def harvest(conn, records):
    """Learn board slugs from the feed's own URLs, so coverage grows by itself."""
    now = int(time.time())
    rows = []
    for r in records:
        u = r["url"]
        if not u:
            continue
        m = SLUG["workday"].search(u)
        if m:
            rows.append(("workday", m.group(1), f"{m.group(2)}/{m.group(3)}", r["company"], now))
            continue
        for ats in ("greenhouse", "lever", "ashby", "smartrecruiters"):
            m = SLUG[ats].search(u)
            if m:
                rows.append((ats, m.group(1), "", r["company"], now))
                break
    conn.executemany("INSERT INTO boards(ats,token,extra,company,seen) VALUES(?,?,?,?,?) "
                     "ON CONFLICT(ats,token,extra) DO UPDATE SET seen=excluded.seen,"
                     "company=COALESCE(NULLIF(excluded.company,''),company)", rows)
    conn.commit()
    return conn.execute("SELECT COUNT(*) FROM boards").fetchone()[0]


WD_AGE = re.compile(r"posted\s+(today|yesterday|(\d+)\+?\s*days?)", re.I)


def iso_ts(v):
    """ISO 8601 (with or without a zone) or epoch ms/seconds -> epoch seconds, else 0."""
    if not v:
        return 0
    if isinstance(v, (int, float)):
        # Lever hands out milliseconds; anything that large cannot be seconds.
        return int(v / 1000) if v > 10_000_000_000 else int(v)
    t = str(v).strip().replace("Z", "+00:00")
    try:
        d = datetime.datetime.fromisoformat(t)
    except ValueError:
        return 0
    if d.tzinfo is None:
        d = d.replace(tzinfo=datetime.timezone.utc)
    return int(d.timestamp())


def wd_ts(text):
    """Workday gives "Posted Today" / "Posted 6 Days Ago", never a date. Resolve to the
    start of that day: a same-day posting must read as today, not as 24 hours ago."""
    m = WD_AGE.search(text or "")
    if not m:
        return 0
    days = 0 if m.group(1).lower() == "today" else 1 if m.group(1).lower() == "yesterday" \
        else int(m.group(2))
    midnight = int(time.time()) // 86400 * 86400
    return midnight - days * 86400


def fetch_workday(tenant, dc, site, company, pages=4):
    url = f"https://{tenant}.{dc}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
    out = []
    for page in range(pages):
        d = http(url, data={"appliedFacets": {}, "limit": 20, "offset": page * 20,
                            "searchText": "intern"})
        posts = d.get("jobPostings") or []
        for p in posts:
            path = p.get("externalPath") or ""
            full = f"https://{tenant}.{dc}.myworkdayjobs.com/{site}{path}" if path else url
            out.append(rec("workday:" + tenant, company or tenant, p.get("title"),
                           p.get("locationsText") or "", full, wd_ts(p.get("postedOn"))))
        if len(posts) < 20 or len(out) >= (d.get("total") or 0):
            break
    return out


def fetch_greenhouse(token, company):
    d = http(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs")
    return [rec("greenhouse:" + token, company or token, j.get("title"),
                (j.get("location") or {}).get("name") or "", j.get("absolute_url"),
                iso_ts(j.get("first_published") or j.get("updated_at")))
            for j in d.get("jobs") or []]


def fetch_lever(token, company):
    d = http(f"https://api.lever.co/v0/postings/{token}?mode=json")
    return [rec("lever:" + token, company or token, j.get("text"),
                (j.get("categories") or {}).get("location") or "", j.get("hostedUrl"),
                iso_ts(j.get("createdAt")))
            for j in d if isinstance(d, list)]


def fetch_ashby(token, company):
    d = http(f"https://api.ashbyhq.com/posting-api/job-board/{token}")
    return [rec("ashby:" + token, company or token, j.get("title"), j.get("location") or "",
                j.get("jobUrl"), iso_ts(j.get("publishedAt") or j.get("updatedAt")))
            for j in d.get("jobs") or []]


def fetch_smartrecruiters(token, company):
    out = []
    for offset in (0, 100):
        d = http(f"https://api.smartrecruiters.com/v1/companies/{token}/postings"
                 f"?limit=100&offset={offset}")
        items = d.get("content") or []
        for j in items:
            loc = j.get("location") or {}
            where = ", ".join(x for x in (loc.get("city"), loc.get("region")) if x) or \
                    (loc.get("country") or "")
            out.append(rec("smartrecruiters:" + token, company or token, j.get("name"), where,
                           f"https://jobs.smartrecruiters.com/{token}/{j.get('id')}",
                           iso_ts(j.get("releasedDate"))))
        if len(items) < 100:
            break
    return out


def board_call(ats, token, extra, company):
    """(function, args) for one board, whatever ATS it is."""
    if ats == "workday":
        dc, _, site = (extra or "wd1/External").partition("/")
        return fetch_workday, (token, dc, site or "External", company)
    return {"greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby,
            "smartrecruiters": fetch_smartrecruiters}[ats], (token, company)


def due_boards(conn, n, skip):
    """The n harvested boards queried longest ago. Boards that have failed repeatedly are
    left out: a harvested slug that 404s is usually a dead site, not a blip."""
    if n <= 0:
        return []
    rows = conn.execute(
        "SELECT ats, token, extra, company FROM boards "
        "WHERE fails < 3 ORDER BY queried ASC, seen DESC LIMIT ?", (n + len(skip),)).fetchall()
    return [r for r in rows if (r[0], r[1], r[2]) not in skip][:n]


def fetch_boards(conf, conn=None):
    """Query employer boards in parallel: the pinned ones every pass, plus a rotating
    slice of the harvested ones so all ~2,300 are covered over a few hours.

    Boards are the only source that can show a posting the day it opens — the aggregate
    feed lags about a day — so this is what makes max_age_days 1 worth anything.
    """
    jobs, pinned = [], set()
    for b in conf["boards"]["workday"]:
        key = ("workday", b["tenant"], f"{b['dc']}/{b['site']}")
        pinned.add(key)
        jobs.append((key, fetch_workday,
                     (b["tenant"], b["dc"], b["site"], b.get("company"))))
    for ats, fn in (("greenhouse", fetch_greenhouse), ("lever", fetch_lever),
                    ("ashby", fetch_ashby), ("smartrecruiters", fetch_smartrecruiters)):
        for b in conf["boards"].get(ats, []):
            key = (ats, b["token"], "")
            pinned.add(key)
            jobs.append((key, fn, (b["token"], b.get("company"))))

    sampled = 0
    if conn is not None:
        for ats, token, extra, company in due_boards(
                conn, conf.get("board_sample", 0), pinned):
            fn, args = board_call(ats, token, extra, company)
            jobs.append(((ats, token, extra), fn, args))
            sampled += 1

    out, ok, bad = [], [], []
    with futures.ThreadPoolExecutor(max_workers=conf.get("workers", 6)) as ex:
        running = {ex.submit(fn, *args): key for key, fn, args in jobs}
        for fut in futures.as_completed(running):
            key = running[fut]
            try:
                out.extend(fut.result())
                ok.append(key)
            except Exception:
                bad.append(key)
    # One line, not one per board: a 300-board pass always has dead slugs in it.
    log(f"  boards queried {len(jobs)} ({len(jobs) - sampled} pinned, {sampled} sampled), "
        f"{len(bad)} unreachable")
    if conn is not None:
        now = int(time.time())
        conn.executemany("UPDATE boards SET queried=?, fails=0 WHERE ats=? AND token=? "
                         "AND extra=?", [(now,) + k for k in ok])
        conn.executemany("UPDATE boards SET queried=?, fails=fails+1 WHERE ats=? AND token=? "
                         "AND extra=?", [(now,) + k for k in bad])
        conn.commit()
    return out


# ---------------------------------------------------------------- store

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS jobs(
      key TEXT PRIMARY KEY, source TEXT, company TEXT, title TEXT,
      location TEXT, area TEXT, url TEXT, score INTEGER,
      posted INTEGER, first_seen INTEGER, last_seen INTEGER, emailed INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS boards(
      ats TEXT, token TEXT, extra TEXT, company TEXT, seen INTEGER,
      queried INTEGER DEFAULT 0, fails INTEGER DEFAULT 0,
      PRIMARY KEY(ats, token, extra));
    CREATE TABLE IF NOT EXISTS sent(
      ident TEXT PRIMARY KEY, ts INTEGER);
    CREATE TABLE IF NOT EXISTS runs(
      ts INTEGER, seen INTEGER, kept INTEGER, fresh INTEGER, note TEXT);
    CREATE INDEX IF NOT EXISTS jobs_new ON jobs(emailed, score DESC, first_seen DESC);
    """)
    # databases made before board sampling existed
    have = {r[1] for r in conn.execute("PRAGMA table_info(boards)")}
    for col in ("queried", "fails"):
        if col not in have:
            conn.execute(f"ALTER TABLE boards ADD COLUMN {col} INTEGER DEFAULT 0")
    conn.execute("CREATE INDEX IF NOT EXISTS boards_due ON boards(fails, queried)")
    conn.commit()
    return conn


SUFFIX = re.compile(r"\b(corporation|corp|incorporated|inc|llc|ltd|limited|plc|"
                    r"company|holdings|group)\b\.?", re.I)


def squash(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def ident_of(company, title):
    """One role at one company, independent of area and of which board found it.

    key_of() includes the area, so the same job in two cities is two listings -- right for
    the site, wrong for email and for the tracker, where "Network Intern at Acme" is one
    thing he has already seen or already applied to.
    """
    base = f"{squash(SUFFIX.sub('', company or ''))}|{squash(title)}"
    return hashlib.sha1(base.encode()).hexdigest()[:16]


def key_of(r, area):
    """Same role at the same company in the same area is one listing, however many
    boards and mirror sites it appears on."""
    base = f"{squash(SUFFIX.sub('', r['company']))}|{squash(r['title'])}|{area}"
    return hashlib.sha1(base.encode()).hexdigest()[:16]


APPLIED_PATH = os.path.join(HERE, "applied.json")


def applied_idents():
    """Roles already in his tracker, as ident_of() hashes.

    Hashes, not names: this repository is public, and which companies he has applied to is
    his business. sync_applied.py rebuilds the file from the tracker.
    """
    if not os.path.exists(APPLIED_PATH):
        return set()
    try:
        with open(APPLIED_PATH) as f:
            return set(json.load(f).get("idents") or [])
    except (ValueError, OSError) as e:
        log(f"  applied.json unreadable ({type(e).__name__}), suppressing nothing")
        return set()


def cutoff(conf):
    """Epoch second a posting must be newer than, or 0 when max_age_days is unset."""
    days = conf.get("max_age_days", 0)
    return int(time.time()) - int(days) * 86400 if days else 0


def fresh_enough(posted, before):
    """A posting is in scope if it is new enough, or if nobody will say when it opened."""
    return not before or not posted or posted >= before


def learn_dates(conn, rows):
    """Teach stored rows a posted date they were saved without.

    This has to happen before the age filter, not after. Rows saved back when the board
    fetchers returned no date sit at posted=0, and prune() will not touch those -- so if
    the stale ones were filtered out before save() ever saw them, they could never learn
    their real date and would stay on the site forever.
    """
    pairs = [(r[8], r[0]) for r in rows if r[8]]
    if not pairs:
        return 0
    n = conn.executemany(
        "UPDATE jobs SET posted=? WHERE key=? AND posted=0", pairs).rowcount
    conn.commit()
    return n


def forget_applied(conn):
    """Drop stored rows for roles that have since reached his tracker.

    keep() stops new ones coming in, but a role found yesterday and applied to today is
    already saved; without this it would sit on the site forever.
    """
    applied = applied_idents()
    if not applied:
        return 0
    gone = [(k,) for k, co, ti in conn.execute("SELECT key, company, title FROM jobs")
            if ident_of(co, ti) in applied]
    conn.executemany("DELETE FROM jobs WHERE key=?", gone)
    conn.commit()
    return len(gone)


def prune(conn, conf):
    """Drop stored rows that have aged past the cutoff since they were first saved."""
    before = cutoff(conf)
    if not before:
        return 0
    n = conn.execute("DELETE FROM jobs WHERE posted > 0 AND posted < ?", (before,)).rowcount
    conn.commit()
    return n


def keep(records, conf):
    """Filter and score. Returns rows ready for the database."""
    M = {"veto": matcher(conf["veto"]),
         "roles": {w: matcher(terms) for w, terms in conf["role_scores"].items()}}
    min_score = conf.get("min_score", 2)
    boost = {c.lower() for c in conf.get("boost_companies", [])}
    applied = applied_idents()
    seen = {}
    for r in records:
        if not r["active"] or not r["title"] or not r["url"]:
            continue
        # already in his tracker, applied or not: he has seen it, so it is not news
        if applied and ident_of(r["company"], r["title"]) in applied:
            continue
        if not INTERN.search(r["title"]):
            continue
        s = score_of(r["title"], conf, M)
        if s is None:
            continue
        if r["company"].lower() in boost:
            s += 1
        if s < min_score:
            continue
        area = area_of(r["locations"], conf)
        if not area:
            continue
        k = key_of(r, area)
        row = (k, r["source"], r["company"], r["title"],
               ", ".join(r["locations"])[:200], area, r["url"], s, r["posted"])
        if k in seen and seen[k][7] >= s:
            continue
        seen[k] = row
    return list(seen.values())


def save(conn, rows):
    now = int(time.time())
    before = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    conn.executemany(
        "INSERT INTO jobs(key,source,company,title,location,area,url,score,posted,"
        "first_seen,last_seen) VALUES(?,?,?,?,?,?,?,?,?," + str(now) + "," + str(now) + ") "
        "ON CONFLICT(key) DO UPDATE SET last_seen=" + str(now) +
        ", score=MAX(jobs.score, excluded.score)"
        # a row saved before the boards reported dates has posted=0; let it learn one,
        # otherwise it can never age out
        ", posted=MAX(jobs.posted, excluded.posted)", rows)
    conn.commit()
    after = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    return after - before


def pending(conn, everything=False):
    where = "" if everything else "WHERE emailed=0"
    return conn.execute(
        f"SELECT key,company,title,location,area,url,score,source,first_seen "
        f"FROM jobs {where} ORDER BY score DESC, first_seen DESC").fetchall()


COLS = ["key", "source", "company", "title", "location", "area", "url", "score",
        "posted", "first_seen", "last_seen", "emailed"]


def export_json(conn, path):
    """Write every listing to JSON. Sorted by key, so an unchanged run makes no diff."""
    rows = conn.execute(f"SELECT {','.join(COLS)} FROM jobs ORDER BY key").fetchall()
    out = {"generated": int(time.time()),
           "count": len(rows),
           # opaque hashes, carried so a clean CI machine remembers what it has mailed
           "sent": [r[0] for r in conn.execute("SELECT ident FROM sent ORDER BY ident")],
           "recruiter_angles": recruiter_angles(cfg()),
           "recruiter_titles": RECRUITER_TITLES,
           "listings": [dict(zip(COLS, r)) for r in rows]}
    if os.path.dirname(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(out, f, indent=1, sort_keys=True)
    return len(rows)


def import_json(conn, path):
    """Reload listings saved by a previous run, so dedupe survives a clean machine."""
    if not os.path.exists(path):
        return 0
    with open(path) as f:
        data = json.load(f)
    rows = [tuple(l.get(c, 0 if c in ("score", "posted", "first_seen", "last_seen",
                                      "emailed") else "") for c in COLS)
            for l in data.get("listings", [])]
    conn.executemany(f"INSERT OR IGNORE INTO jobs({','.join(COLS)}) "
                     f"VALUES({','.join('?' * len(COLS))})", rows)
    conn.executemany("INSERT OR IGNORE INTO sent(ident, ts) VALUES(?, 0)",
                     [(i,) for i in data.get("sent") or []])
    conn.commit()
    return len(rows)


# ---------------------------------------------------------------- digest

RECRUITER_TITLES = '("university recruiter" OR "early career recruiter" OR "campus recruiter")'


def recruiter_url(company, angle=""):
    """A LinkedIn people search for recruiters at one company, 1st and 2nd degree only.

    LinkedIn is never fetched: it needs a logged-in session and bans automated reading.
    These stay links a person clicks. Do not turn this into a scraper.
    """
    q = f'"{company}" {RECRUITER_TITLES}' + (f" {angle}" if angle else "")
    return ("https://www.linkedin.com/search/results/people/?keywords="
            + urllib.parse.quote(q) + "&network=%5B%22F%22%2C%22S%22%5D")


def recruiter_angles(conf):
    """Extra words to narrow a recruiter search, e.g. a school. [""] is a plain search."""
    return conf.get("recruiter_angles") or [""]


def digest(rows, everything=False):
    n = len(rows)
    label = "on file" if everything else "new"
    subject = f"Internship Radar: {n} {label} network/infra internship{'s' if n != 1 else ''}"
    by_area = {}
    for r in rows:
        by_area.setdefault(r[4], []).append(r)

    angles = recruiter_angles(cfg())
    esc = lambda s: (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    H = ["<!doctype html><meta charset='utf-8'>",
         "<div style=\"font:15px/1.55 -apple-system,BlinkMacSystemFont,'Helvetica Neue',"
         "Arial,sans-serif;color:#111;max-width:46em;margin:0 auto;padding:8px 4px\">",
         f"<p style='margin:0 0 2px'>{n} {label} listing{'s' if n != 1 else ''} · "
         f"{time.strftime('%b %-d, %Y at %-I:%M %p')}</p>"]
    T = [f"{n} {label} listings - {time.strftime('%b %d, %Y %H:%M')}", ""]

    for area in sorted(by_area, key=lambda a: -len(by_area[a])):
        items = by_area[area]
        H.append(f"<hr style='border:0;border-top:1px solid #ddd;margin:22px 0 14px'>")
        H.append(f"<p style='margin:0 0 14px;color:#666'>{esc(area)} · {len(items)}</p>")
        T.append(f"--- {area} ({len(items)}) ---")
        for r in items:
            _, company, title, loc, _, url, score, source, _ = r
            star = "·" * score
            H.append(
                f"<p style='margin:0 0 13px'>"
                f"<a href='{esc(url)}' style='color:#06c;text-decoration:none'>{esc(title)}</a><br>"
                f"<span style='color:#444'>{esc(company)}</span>"
                f"<span style='color:#888'> · {esc(loc) or 'location not stated'} · match {star}</span>"
                # one link, not the whole angle set: the digest stays short enough to scan
                f" <a href='{esc(recruiter_url(company, angles[0]))}' "
                f"style='color:#06c;text-decoration:none'>recruiters</a>"
                f"</p>")
            T.append(f"  {title}\n    {company} | {loc} | match {score}\n    {url}")
        T.append("")

    H.append("<hr style='border:0;border-top:1px solid #ddd;margin:22px 0 12px'>")
    H.append("<p style='margin:0;color:#888;font-size:13px'>Internship Radar · "
             "~/Documents/Internship Radar · runs hourly</p></div>")
    return subject, "\n".join(H), "\n".join(T)


def smtp_conf():
    """smtp.json locally, else environment variables (GitHub Actions secrets)."""
    if os.path.exists(SMTP_PATH):
        with open(SMTP_PATH) as f:
            return json.load(f)
    user = os.environ.get("RADAR_SMTP_USER")
    pw = os.environ.get("RADAR_SMTP_PASS")
    to = os.environ.get("RADAR_DIGEST_TO")
    if user and pw and to:
        return {"host": os.environ.get("RADAR_SMTP_HOST", "smtp.gmail.com"),
                "port": int(os.environ.get("RADAR_SMTP_PORT", 587)),
                "user": user, "password": pw, "from": user, "to": to}
    return None


def send(subject, html, text):
    """SMTP when configured, otherwise leave the digest on disk and open it."""
    conf = smtp_conf()
    if conf:
        try:
            s = conf
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = s["from"]
            msg["To"] = s["to"]
            msg.set_content(text)
            msg.add_alternative(html, subtype="html")
            with smtplib.SMTP(s.get("host", "smtp.gmail.com"), int(s.get("port", 587)),
                              timeout=30) as srv:
                srv.starttls()
                srv.login(s["user"], s["password"])
                srv.send_message(msg)
            log(f"  emailed {s['to']}")
            return True
        except Exception as e:
            log(f"  email failed ({type(e).__name__}: {str(e)[:90]}) - digest saved instead")
    with open(DIGEST_PATH, "w") as f:
        f.write(html)
    if not conf:
        log("  email not configured, so nothing was sent. Run:  radar.py --setup-email")
    # Only steal focus when a person is watching. The hourly launchd run must never
    # throw a browser window on screen; it leaves digest.html on disk and these rows
    # stay unsent, so they all go out in the first email once SMTP is configured.
    if sys.stdout.isatty():
        subprocess.run(["/usr/bin/open", DIGEST_PATH], check=False)
    return False


# ---------------------------------------------------------------- launchd

def install(quiet=False):
    uid = os.getuid()
    py = sys.executable
    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key>
  <array><string>{py}</string><string>{os.path.join(HERE, 'radar.py')}</string></array>
  <key>WorkingDirectory</key><string>{HERE}</string>
  <key>StartInterval</key><integer>3600</integer>
  <key>RunAtLoad</key><true/>
  <key>ProcessType</key><string>Background</string>
  <key>LowPriorityIO</key><true/>
  <key>Nice</key><integer>5</integer>
  <key>StandardOutPath</key><string>{os.path.join(HERE, 'launchd.log')}</string>
  <key>StandardErrorPath</key><string>{os.path.join(HERE, 'launchd.log')}</string>
</dict>
</plist>
"""
    os.makedirs(os.path.dirname(PLIST), exist_ok=True)
    with open(PLIST, "w") as f:
        f.write(plist)
    subprocess.run(["/bin/launchctl", "bootout", f"gui/{uid}/{LABEL}"],
                   capture_output=True, check=False)
    r = subprocess.run(["/bin/launchctl", "bootstrap", f"gui/{uid}", PLIST],
                       capture_output=True, text=True, check=False)
    if not quiet:
        if r.returncode == 0:
            log("installed: runs every hour, and at login")
        else:
            log(f"launchctl said: {(r.stderr or r.stdout).strip()[:120]}")
    return r.returncode == 0


def setup_email():
    print("\nEmail setup. Your password is never shown, stored only in smtp.json here,\n"
          "and you type it yourself.\n")
    print("For Gmail you need an App Password (not your normal one):")
    print("  1. myaccount.google.com/security -> turn on 2-Step Verification")
    print("  2. myaccount.google.com/apppasswords -> make one named 'Internship Radar'")
    print("  3. paste the 16 characters below\n")
    import getpass
    addr = input("Send the digest TO which address? ").strip()
    user = input("Gmail address to send FROM: ").strip()
    if not addr or not user:
        print("nothing entered, stopping")
        return
    pw = getpass.getpass("App Password (hidden): ").strip().replace(" ", "")
    if not pw:
        print("nothing entered, stopping")
        return
    with open(SMTP_PATH, "w") as f:
        json.dump({"host": "smtp.gmail.com", "port": 587, "user": user,
                   "password": pw, "from": user, "to": addr}, f, indent=2)
    os.chmod(SMTP_PATH, 0o600)
    print(f"\nsaved {SMTP_PATH} (readable only by you)")
    print("sending a test message...")
    ok = send("Internship Radar: email working",
              "<p style=\"font:15px -apple-system,sans-serif\">Email delivery works. "
              "Digests will arrive here.</p>", "Email delivery works.")
    print("test sent" if ok else "test did not send, see the message above")


def status():
    conn = db()
    total = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    unsent = conn.execute("SELECT COUNT(*) FROM jobs WHERE emailed=0").fetchone()[0]
    boards = conn.execute("SELECT COUNT(*) FROM boards").fetchone()[0]
    last = conn.execute("SELECT ts,seen,kept,fresh FROM runs ORDER BY ts DESC LIMIT 1").fetchone()
    print(f"\nInternship Radar")
    print(f"  listings on file   {total}")
    print(f"  not yet emailed    {unsent}")
    print(f"  boards known       {boards}")
    if last:
        print(f"  last run           {time.strftime('%b %d %H:%M', time.localtime(last[0]))} "
              f"({last[1]} scanned, {last[2]} matched, {last[3]} new)")
    else:
        print("  last run           never")
    print(f"  email              {'configured' if os.path.exists(SMTP_PATH) else 'NOT set up -> radar.py --setup-email'}")
    r = subprocess.run(["/bin/launchctl", "print", f"gui/{os.getuid()}/{LABEL}"],
                       capture_output=True, text=True, check=False)
    print(f"  hourly schedule    {'loaded' if r.returncode == 0 else 'NOT loaded -> radar.py --install'}")
    print(f"  top matches        {min(5, total)} shown by: radar.py --all\n")
    for row in conn.execute("SELECT company,title,area,score FROM jobs "
                            "ORDER BY score DESC, first_seen DESC LIMIT 5"):
        print(f"    [{row[3]}] {row[0]} - {row[1][:52]} ({row[2]})")
    print()



# ---------------------------------------------------------------- self check

def check_recruiter():
    """The search URL is built right and the digest stays to one link per listing."""
    u = recruiter_url("Acme Systems", "Purdue")
    assert "%22Acme%20Systems%22" in u, u            # the name is quoted, so it matches as a phrase
    assert u.endswith("%5B%22F%22%2C%22S%22%5D"), u  # 1st and 2nd degree only
    assert "Purdue" in u and "university%20recruiter" in u, u
    assert "&" not in recruiter_url("A&B Corp").split("keywords=")[1].split("&network")[0], "ampersand must be encoded"
    assert recruiter_angles({}) == [""] and recruiter_angles({"recruiter_angles": ["X"]}) == ["X"]
    row = (0, "Acme", "Net Intern", "Chicago, IL", "Chicagoland (IL)", "http://x", 3, "feed", 0)
    _, h, _ = digest([row])
    assert h.count("linkedin.com/search") == 1, "one recruiter link per listing, not one per angle"
    return 5


def selfcheck():
    """Every case here is one the filter actually got wrong at some point."""
    conf = cfg()
    M = {"veto": matcher(conf["veto"]),
         "roles": {w: matcher(t) for w, t in conf["role_scores"].items()}}
    fails = []

    def area(locs, expect, why):
        got = area_of(locs if isinstance(locs, list) else [locs], conf)
        if got != expect:
            fails.append(f"area {locs!r}: wanted {expect!r}, got {got!r}  ({why})")

    def score(title, lo, hi, why):
        got = score_of(title, conf, M)
        ok = (got is None and lo is None) or (got is not None and lo is not None and lo <= got <= hi)
        if not ok:
            fails.append(f"score {title!r}: wanted {lo}..{hi}, got {got}  ({why})")

    # --- areas
    area("Rosemont, IL", "Chicagoland", "state code")
    area("San Jose, CA", "California", "state code")
    area("US, CA, Santa Clara", "California", "Workday puts the state in the middle")
    area("Indianapolis, IN", "Indiana", "state code")
    area("Tampa, Florida", "Florida", "full state name")
    area("Aurora, CO, San Antonio, TX", "Elsewhere in the US", "not Chicagoland, but still US")
    area("Austin, TX", "Elsewhere in the US", "widened 2026-11-23, relocates for internships")
    area("Remote - Austin, TX", "Remote", "remote wins over the catch-all")
    area("Seattle, WA", "Elsewhere in the US", "catch-all")
    area("Chicago", "Chicagoland", "city with no state given")
    area("Remote - US", "Remote", "remote wording")
    area("5 Locations", "US-wide (area not stated)", "Workday placeholder")
    area("Ottawa, ON, Canada", None, "foreign")
    area("Bengaluru, India", None, "foreign")
    area("Hanover, MD | Herndon, VA", "Elsewhere in the US", "catch-all")

    # --- roles
    score("Network Engineer Intern", 3, 8, "core target")
    score("Unified Communications Technology Intern", 3, 8, "core target")
    score("Computer Network Operations Developer Intern", 3, 8, "core target")
    score("IT Support Intern", 2, 8, "IT ops, in scope")
    score("Unix/Linux Systems Engineer Co-op", 2, 8, "sysadmin, in scope")
    score("Software Engineering Intern - C++ - Unix", 0, 1, "software that merely says Unix")
    score("Systems Engineer Intern", 0, 1, "too vague on its own")
    score("Machine Learning Intern", None, None, "vetoed")
    score("AI Infrastructure Engineer Intern", None, None, "vetoed")
    score("Optical Systems Engineer Intern", None, None, "vetoed")
    score("Backend Engineer Intern - Infrastructure", None, None, "vetoed")
    score("Data Platform Engineering Intern", None, None, "vetoed")
    score("Product Management MBA Intern - Data Center GPU", None, None, "vetoed")
    score("SkillBridge - Data Center Technician - Trainee", None, None, "military programme")
    score("Marketing Intern", None, None, "vetoed")

    # --- internship gate and dedupe
    if INTERN.search("Senior Network Engineer"):
        fails.append("INTERN matched a senior role")
    if not INTERN.search("Network Engineering Co-Op"):
        fails.append("INTERN missed a co-op")
    if key_of({"company": "KLA Corporation", "title": "Unix Intern"}, "California") != \
       key_of({"company": "KLA", "title": "Unix  Intern"}, "California"):
        fails.append("dedupe did not collapse a mirrored Workday posting")

    # --- freshness
    day = 86400
    now = int(time.time())
    before = cutoff(dict(conf, max_age_days=1))
    def fresh(posted, want, why):
        if fresh_enough(posted, before) != want:
            fails.append(f"fresh_enough({posted}) wanted {want}  ({why})")
    fresh(now - 2 * 3600, True, "posted two hours ago")
    fresh(wd_ts("Posted Today"), True, "Workday same-day posting")
    fresh(now - 10 * day, False, "ten days old at a one-day window")
    fresh(0, True, "no date at all is not evidence of staleness")
    if not fresh_enough(now - 200 * day, cutoff(dict(conf, max_age_days=0))):
        fails.append("max_age_days 0 should switch the age filter off")
    # keep() must NOT filter by age: run() needs the stale rows to teach stored
    # ones their date before they are dropped.
    if keep([rec("feed", "Acme", "Network Engineer Intern", ["Chicago, IL"],
                 "https://x/1", now - 200 * day, True)], conf) == []:
        fails.append("keep() dropped an old posting; run() must see it to date-stamp rows")

    # --- suppression: already mailed, already in the tracker
    i = ident_of
    if i("KLA Corporation", "Unix Intern") != i("KLA", "Unix  Intern"):
        fails.append("ident_of did not collapse a company suffix")
    if i("Acme", "Network Intern") == i("Acme", "Security Intern"):
        fails.append("ident_of collapsed two different roles")
    # key_of carries the area so the site can list both cities; ident_of must not, or he
    # gets the same role mailed twice and the tracker lookup misses.
    if i("Acme", "Net Intern") != i("Acme", "Net Intern"):
        fails.append("ident_of is not stable")
    if key_of({"company": "Acme", "title": "Net Intern"}, "California") == \
       key_of({"company": "Acme", "title": "Net Intern"}, "Remote"):
        fails.append("key_of should still separate areas")
    try:
        import sync_applied
        if sync_applied.ident_of("Acme", "Net Intern") != i("Acme", "Net Intern"):
            fails.append("sync_applied hashes differently from radar: suppression would miss")
        # The nightly job cannot import this file (launchd has no access to ~/Documents), so
        # it carries its own copy of ident_of and asserts this same constant. Change the
        # hashing and this fails here first -- update sync-applied.py in
        # ~/Library/Application Support/Internship Radar/ and the constant in both.
        co, ti, want = sync_applied.GOLDEN
        if i(co, ti) != want:
            fails.append(f"ident_of({co!r}, {ti!r}) is now {i(co, ti)}, not the {want} the "
                         f"nightly sync expects: update sync-applied.py too")
    except ImportError:
        pass

    # --- posting dates from the boards
    def ts(label, got, want, why):
        if got != want:
            fails.append(f"{label}: wanted {want}, got {got}  ({why})")
    ts("iso_ts Z", iso_ts("2026-11-25T15:27:28.875Z"), 1795620448, "SmartRecruiters releasedDate")
    ts("iso_ts offset", iso_ts("2026-03-09T16:05:19-04:00"), 1773086719, "Greenhouse first_published")
    ts("iso_ts ms", iso_ts(1764460800000), 1764460800, "Lever createdAt is milliseconds")
    ts("iso_ts secs", iso_ts(1764460800), 1764460800, "already seconds")
    ts("iso_ts junk", iso_ts("not a date"), 0, "unparseable means unknown, not now")
    ts("iso_ts none", iso_ts(None), 0, "missing means unknown")
    midnight = int(time.time()) // 86400 * 86400
    ts("wd today", wd_ts("Posted Today"), midnight, "same-day Workday posting")
    ts("wd yesterday", wd_ts("Posted Yesterday"), midnight - 86400, "yesterday")
    ts("wd 6 days", wd_ts("Posted 6 Days Ago"), midnight - 6 * 86400, "n days")
    ts("wd 30+", wd_ts("Posted 30+ Days Ago"), midnight - 30 * 86400, "the 30+ bucket")
    ts("wd junk", wd_ts(""), 0, "no text means unknown")
    # "Posted Today" must survive a 1-day window; a plain now-86400 would not.
    if keep([rec("workday:x", "Acme", "Network Engineer Intern", ["Chicago, IL"],
                 "https://x/1", wd_ts("Posted Today"), True)],
            dict(conf, max_age_days=1)) == []:
        fails.append("a Workday posting marked Posted Today was aged out at max_age_days 1")

    try:
        check_recruiter()
    except AssertionError as e:
        fails.append(f"recruiter search: {e}")

    for f in fails:
        print("  FAIL " + f)
    print(f"\nselfcheck: {'all passed' if not fails else str(len(fails)) + ' failed'}")
    return 1 if fails else 0


# ---------------------------------------------------------------- main

def run(dry=False, everything=False):
    conf = cfg()
    conn = db()
    # heals a missing schedule, but only on a Mac. On a CI runner there is no launchctl.
    if sys.platform == "darwin" and not os.environ.get("RADAR_CI") \
            and not os.path.exists(PLIST) and not os.path.exists(RETIRED) and not dry:
        install(quiet=True)

    t0 = time.time()
    feed = fetch_feed(conf)
    log(f"feed: {len(feed)} listings")
    learned = harvest(conn, feed)
    boards = fetch_boards(conf, conn)
    log(f"boards: {len(boards)} listings")

    rows = keep(feed + boards, conf)
    dated = learn_dates(conn, rows)
    before = cutoff(conf)
    current = [r for r in rows if fresh_enough(r[8], before)]
    fresh = save(conn, current)
    dropped = prune(conn, conf)
    tracked = forget_applied(conn)
    log(f"matched {len(rows)}, {len(current)} current, {fresh} new, {dropped} aged out, "
        f"{tracked} in tracker, {dated} dated late ({learned} board slugs known)")
    conn.execute("INSERT INTO runs(ts,seen,kept,fresh,note) VALUES(?,?,?,?,?)",
                 (int(t0), len(feed) + len(boards), len(rows), fresh,
                  f"{time.time() - t0:.1f}s"))
    conn.commit()

    todo = pending(conn, everything)
    if not everything:
        # emailed=0 is not enough on its own: prune() deletes rows, and the flag goes with
        # them, so a role that comes back would be sent twice. The sent ledger outlives the
        # listings and is keyed without the area, so the same role in two cities is one mail.
        already = {r[0] for r in conn.execute("SELECT ident FROM sent")}
        todo = [r for r in todo if ident_of(r[1], r[2]) not in already]
    if dry:
        subject, _, text = digest(todo, everything)
        print("\n" + subject + "\n")
        print(text[:6000])
        return
    if not todo:
        log("nothing new")
        return
    subject, html, text = digest(todo, everything)
    if send(subject, html, text) and not everything:
        conn.execute("UPDATE jobs SET emailed=1 WHERE emailed=0")
        conn.executemany("INSERT OR IGNORE INTO sent(ident, ts) VALUES(?, ?)",
                         [(ident_of(r[1], r[2]), int(time.time())) for r in todo])
        conn.commit()


def main():
    argv = sys.argv[1:]
    a = set(argv)

    def val(flag, default):
        i = argv.index(flag)
        return argv[i + 1] if i + 1 < len(argv) else default

    if "--import" in a:
        conn = db()
        n = import_json(conn, val("--import", "docs/data.json"))
        return log(f"imported {n} listings")
    if "--export" in a:
        conn = db()
        path = val("--export", "docs/data.json")
        return log(f"exported {export_json(conn, path)} listings to {path}")
    if "--setup-email" in a:
        return setup_email()
    if "--install" in a:
        return install()
    if "--check" in a:
        return sys.exit(selfcheck())
    if "--status" in a:
        return status()
    if "--digest" in a:
        conn = db()
        subject, html, _ = digest(pending(conn, True), True)
        with open(DIGEST_PATH, "w") as f:
            f.write(html)
        return subprocess.run(["/usr/bin/open", DIGEST_PATH], check=False)
    run(dry="--dry" in a, everything="--all" in a)


if __name__ == "__main__":
    main()
