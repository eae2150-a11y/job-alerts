#!/usr/bin/env python3
"""Watch target companies' job boards for roles Emilia would actually want.

Reads watchlist.json, hits each company's public ATS API, keeps the postings whose
titles match the role families she is recruiting for, and diffs against the last run.
Writes a digest of what is NEW since last time.

  python3 watch.py            # normal run: report new postings, update state
  python3 watch.py --all      # report every current match, ignore state
  python3 watch.py --seed     # record current postings as the baseline, report nothing
"""
import datetime
import json, re, sys, urllib.request, urllib.parse, datetime, pathlib

HERE = pathlib.Path(__file__).parent
OUT = HERE / "digest.md"
UA = {"User-Agent": "job-watch/1.0"}

# Role families she is recruiting into.
WANT = re.compile(r"""
    forward.deployed | applied\s+ai
  | solutions?\s+(architect|engineer|consultant|specialist)
  | customer\s+(engineer|success\s+manager|solutions)
  | technical\s+account | sales\s+engineer | deployment | implementation
  | gtm\s+(strategy|programs|operations) | go.to.market\s+(strategy|programs|operations)
  | account\s+executive | business\s+development\s+representative
  | partnerships?\s+(manager|lead|associate)? | product\s+manager
""", re.I | re.X)

# Titles that match WANT by accident but are not for her.
SKIP = re.compile(r"""
    ^(head\s+of|director|vp\b|vice\s+president|manager[,\s]+of\b|manager,)
  | \b(senior\s+manager|principal|director|vice\s+president)\b
  | (software|ml|machine\s+learning|infrastructure|security|platform|backend|frontend|data)\s+engineer
  | research\s+(scientist|engineer) | \brecruiter\b | recruiting
  | accountant | controller | \bcounsel\b | legal | paralegal
  | data\s+scientist | hardware | mechanical | \bintern\b
  | communications | sourcing | systems\s+analyst | finance
  | ^(sr\.?|senior|staff|lead|principal|head|chief)\b
  | \b(sr\.?|senior|staff|principal)\s
  | \b(iii|iv|v|vi)\b
  | engineering\s+manager | \bmanager\s+(ii|iii|iv)\b
  | executive\s+assistant | \bsde\b | \btax\b | \bpayroll\b
""", re.I | re.X)

# Early-career titles worth surfacing whatever the role family says. These are the reqs
# that open once a year and close fast, which is the whole reason this watcher exists.
EARLY = re.compile(r"""
    \bmba\b | university\s+grad | new\s+grad | graduate\s+(program|programme|role)
  | early\s+(career|in\s+career|in\s+profession) | campus\s+hire | rotational
  | \baspire\b | associate\s+product\s+manager | \bapm\b
""", re.I | re.X)

# Big-company boards are query-driven rather than "list everything", so each one is
# searched for these phrases and the results put through the same WANT/SKIP filter.
DEFAULT_QUERIES = ["forward deployed", "applied ai", "customer engineer",
                   "solutions architect", "solutions engineer", "product manager",
                   "go to market", "partnerships", "MBA"]

def load_config(path=None):
    """Rebuild WANT / EARLY / SKIP from config.json so filters are editable without code."""
    global WANT, EARLY, SKIP, KEEP_LOCATIONS, LOCATION_BUCKETS, CONFIG
    cfg = json.loads((pathlib.Path(path) if path else HERE / "config.json").read_text())
    joined = lambda key: re.compile("|".join(f"(?:{x})" for x in cfg[key]), re.I)
    WANT, EARLY, SKIP = joined("want"), joined("early"), joined("skip")
    global EARLY_SKIP
    EARLY_SKIP = joined("early_skip") if cfg.get("early_skip") else re.compile(r"(?!x)x")
    KEEP_LOCATIONS = tuple(cfg.get("keep_locations", DEFAULT_KEEP))
    if cfg.get("location_buckets"):
        # JSON preserves key order, and order is the bucket priority.
        LOCATION_BUCKETS = [(name, re.compile(pat, re.I))
                            for name, pat in cfg["location_buckets"].items()]
    CONFIG = cfg
    return cfg


CONFIG = {}
DEFAULT_KEEP = ["NY", "London", "Paris", "SF", "Remote"]
KEEP_LOCATIONS = tuple(DEFAULT_KEEP)


class UnresolvedATS(Exception):
    """Raised when a company's board type is unknown, so run.py can log it for fixing."""


REMOTE = re.compile(r"remote|anywhere|distributed", re.I)

# Fallbacks used only if config.json has no location_buckets block. The live patterns
# live in config.json so she can edit them without touching code. Order is priority.
LOCATION_BUCKETS = [
    ("NY", re.compile(r"new york|nyc|\bny\b|brooklyn|manhattan", re.I)),
    ("London", re.compile(r"\blondon\b(?!,?\s*(?:on|ont|ontario))|united kingdom|\buk\b|\bengland\b", re.I)),
    ("Paris", re.compile(r"\bparis\b(?!,?\s*(?:tx|texas))|\bfrance\b", re.I)),
    ("SF", re.compile(r"san francisco|\bsfo?\b|bay area|palo alto|mountain view|menlo park|sunnyvale|redwood city|\boakland\b", re.I)),
    ("Remote", REMOTE),
]


def fetch(url, tries=4):
    """Fetch JSON, retrying transient network and rate-limit failures with backoff.

    A scheduled run gets one shot a day, so a board that fails silently is a board
    that is not watched. Only a persistent failure is allowed to raise.
    """
    import time
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=25) as f:
                return json.loads(f.read().decode())
        except Exception as e:
            last = e
            if attempt < tries - 1:
                time.sleep(2 ** attempt)   # 1s, 2s, 4s
    raise last


MS_MAX_PAGES = 10   # 10 results a page; "Microsoft AI" in New York alone ran to 87 results


def _ms_positions(q, loc):
    """Yield every Microsoft search result for one query and city, page by page.

    The search API returns 10 results a page, and reading only the first page
    missed most matches on busy searches such as "product manager" in Redmond.
    """
    import time
    for start in range(0, MS_MAX_PAGES * 10, 10):
        u = ("https://apply.careers.microsoft.com/api/pcsx/search?domain=microsoft.com"
             f"&query={urllib.parse.quote(q)}&location={urllib.parse.quote(loc)}"
             f"&start={start}&hl=en")
        try:
            d = fetch(u)
        except Exception:
            return
        data = d.get("data") or {}
        page = data.get("positions") or []
        yield from page
        if len(page) < 10 or start + 10 >= (data.get("count") or 0):
            return
        time.sleep(0.3)


def fetch_text(url, tries=4):
    """Same retry policy as fetch(), for pages that are HTML rather than JSON."""
    import time
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=25) as f:
                return f.read().decode("utf-8", "replace")
        except Exception as e:
            last = e
            if attempt < tries - 1:
                time.sleep(2 ** attempt)
    raise last


def postings(company, cfg):
    """Return [{id,title,team,location,remote,url,posted}] for one company."""
    ats, slug = cfg["ats"], cfg.get("slug", "")
    out = []
    if ats == "greenhouse":
        d = fetch(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
        for j in d.get("jobs", []):
            loc = (j.get("location") or {}).get("name", "")
            out.append(dict(id=str(j["id"]), title=j.get("title", ""), team="", blurb="",
                            location=loc, remote=bool(REMOTE.search(loc)),
                            url=j.get("absolute_url", ""),
                            posted=j.get("first_published") or j.get("updated_at", "")))
    elif ats == "ashby":
        d = fetch(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
        for j in d.get("jobs", []):
            if j.get("isListed") is False:
                continue
            out.append(dict(id=j["id"], title=j.get("title", ""), team=j.get("team", "") or "", blurb="",
                            location=j.get("location", "") or "", remote=bool(j.get("isRemote")),
                            url=j.get("jobUrl", ""), posted=j.get("publishedAt", ""),
                            desc=j.get("descriptionPlain", "") or ""))
    elif ats == "lever":
        d = fetch(f"https://api.lever.co/v0/postings/{slug}?mode=json")
        for j in d:
            cats = j.get("categories") or {}
            loc = cats.get("location", "") or ""
            out.append(dict(id=j["id"], title=j.get("text", ""), team=cats.get("team", "") or "", blurb="",
                            location=loc, remote=bool(REMOTE.search(loc)),
                            url=j.get("hostedUrl", ""),
                            posted=_from_epoch_ms(j.get("createdAt")),
                            desc=" ".join([j.get("descriptionPlain", "") or "",
                                           *[x.get("content", "") or "" for x in j.get("lists") or []],
                                           j.get("additionalPlain", "") or ""])))
    elif ats == "page":
        # Hand-rolled careers page with no applicant-tracking system behind it.
        # cfg["url"] is the page; cfg["pattern"] pulls out one posting per match.
        import html as _html
        raw = fetch_text(cfg["url"])
        found = re.findall(cfg["pattern"], raw, re.S)
        if not found:
            raise RuntimeError("careers page parsed to 0 roles; the page markup probably changed")
        def _text(x):
            return _html.unescape(re.sub(r"<[^>]+>", " ", x)).strip()
        for title, loc in found:
            blurb = _text(title.partition('<span class="d">')[2])
            title = _text(re.split(r"<span\b", title)[0])
            loc = _text(loc) or cfg.get("location", "")
            out.append(dict(id=title.lower(), title=title, team=blurb, blurb=blurb, location=loc,
                            remote=bool(REMOTE.search(loc)), url=cfg["url"], posted=""))
    elif ats == "microsoft":
        got = set()
        # Each query and city is a separate paged search, and run one after another they
        # took over six minutes. Four at a time keeps the run short without hammering it.
        from concurrent.futures import ThreadPoolExecutor
        pairs = [(q, loc) for q in cfg.get("queries", DEFAULT_QUERIES)
                 for loc in cfg.get("locations", ["New York"])]
        with ThreadPoolExecutor(4) as pool:
            pages = list(pool.map(lambda p: list(_ms_positions(*p)), pairs))
        for (q, loc), page in zip(pairs, pages):
                for j in page:
                    jid = str(j.get("id") or j.get("displayJobId") or "")
                    if not jid or jid in got:
                        continue
                    got.add(jid)
                    locs = j.get("locations") or j.get("standardizedLocations") or []
                    locs = [x if isinstance(x, str) else (x.get("name") or "") for x in locs]
                    lt = ", ".join(x for x in locs if x) or loc
                    out.append(dict(id=jid, title=j.get("name", ""),
                                    team=j.get("department", "") or "", blurb="",
                                    location=lt, remote=bool(REMOTE.search(lt)),
                                    url=("https://apply.careers.microsoft.com" + j["positionUrl"]
                                         if str(j.get("positionUrl", "")).startswith("/")
                                         else j.get("positionUrl") or
                                         f"https://apply.careers.microsoft.com/careers?pid={jid}"),
                                    posted=str(j.get("postedTs", ""))))
    elif ats == "amazon":
        got = set()
        for q in cfg.get("queries", DEFAULT_QUERIES):
            for loc in cfg.get("locations", ["New York"]):
                u = ("https://www.amazon.jobs/en/search.json"
                     f"?base_query={urllib.parse.quote(q)}"
                     f"&loc_query={urllib.parse.quote(loc)}&result_limit=100")
                try:
                    d = fetch(u)
                except Exception:
                    continue
                for j in d.get("jobs", []):
                    jid = str(j.get("id_icims") or j.get("id") or "")
                    if not jid or jid in got:
                        continue
                    got.add(jid)
                    lt = j.get("normalized_location") or j.get("location") or loc
                    path = j.get("job_path") or ""
                    out.append(dict(id=jid, title=j.get("title", ""),
                                    team=j.get("business_category", "") or "", blurb="",
                                    location=lt, remote=bool(REMOTE.search(lt)),
                                    url=("https://www.amazon.jobs" + path) if path else "",
                                    posted=j.get("posted_date", "") or "",
                                    desc=j.get("basic_qualifications", "") or ""))
    elif ats == "google":
        # Google's results page is server-rendered, so there is no JSON API to call.
        # The job id and a slug of the title are both in the result hrefs.
        got = set()
        for q in cfg.get("queries", DEFAULT_QUERIES):
            for loc in cfg.get("locations", ["New York"]):
                u = ("https://www.google.com/about/careers/applications/jobs/results/"
                     f"?q={urllib.parse.quote(q)}&location={urllib.parse.quote(loc)}")
                try:
                    raw = fetch_text(u)
                except Exception:
                    continue
                for jid, slug in re.findall(r"jobs/results/(\d+)-([a-z0-9-]+)", raw):
                    if jid in got:
                        continue
                    got.add(jid)
                    out.append(dict(id=jid, title=slug.replace("-", " ").strip().title(),
                                    team="", blurb="", location=loc, remote=False,
                                    url="https://www.google.com/about/careers/applications/"
                                        f"jobs/results/{jid}-{slug}",
                                    posted=""))
    elif ats == "generic":
        # No known ATS. Fetch the careers page and treat each plausible job link as a
        # posting. Crude by design: the point is to notice that something appeared,
        # and the link in the alert takes her to the real page.
        import html as _html
        raw = fetch_text(cfg["url"])
        seen_href = set()
        for href, text in re.findall(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', raw, re.S | re.I):
            title = _html.unescape(re.sub(r"<[^>]+>", " ", text))
            title = re.sub(r"\s+", " ", title).strip()
            if not (4 < len(title) < 120):
                continue
            if not re.search(r"job|career|position|opening|role|apply|gh_jid|lever|ashby",
                             href, re.I):
                continue
            if href in seen_href:
                continue
            seen_href.add(href)
            url = href if href.startswith("http") else cfg["url"].rstrip("/") + "/" + href.lstrip("/")
            out.append(dict(id=title.lower(), title=title, team="", blurb="",
                            location=cfg.get("location", ""), remote=False,
                            url=url, posted=""))
        if not out:
            raise UnresolvedATS("careers page parsed to 0 links that look like jobs")
    else:
        raise UnresolvedATS(f"unknown ats {ats!r}")
    return out


def _from_epoch_ms(ms):
    """Lever hands back createdAt as epoch milliseconds. Everything else is ISO."""
    try:
        return datetime.datetime.fromtimestamp(int(ms) / 1000, datetime.timezone.utc).isoformat()
    except Exception:
        return ""


# How many years of experience a posting asks for. The title rarely says, so this reads
# the description: from the listing where the board already returns it (Ashby, Lever,
# Amazon), otherwise one extra request per new role. Only roles that already passed
# the role and location filters get checked, so a run makes a handful of these calls.
_YEARS = re.compile(
    r"(?<![\d$,.])(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen)"
    r"\s*\+?\s*(?:(?:-|\u2013|\u2014|to)\s*\d{1,2}\s*\+?\s*)?(?:years|yrs)\b"
    # Then either a word that says what the years were spent on ("8+ years of pre-sales",
    # "7+ years in strategy"), or the word experience later in the same sentence.
    # "Are 18 years of age or older" is the legal working-age line, so "of age" is skipped.
    r"(?!\s*of\s+age)"
    r"(?=['\u2019]?\s*(?:of\s+|in\b|as\b|on\b|across\b|at\b|working|leading|building"
    r"|managing|selling|running|experience)|[^.;\n]{0,120}?experience)", re.I)
_WORDS = dict(one=1, two=2, three=3, four=4, five=5, six=6, seven=7, eight=8, nine=9,
              ten=10, eleven=11, twelve=12, fifteen=15)


def _plain(x):
    import html as _html
    return re.sub(r"\s+", " ", _html.unescape(_html.unescape(re.sub(r"<[^>]+>", " ", x or ""))))


def description(j, cfg):
    """The posting's text, as plain text. Empty when the board will not give it up."""
    if j.get("desc"):
        return _plain(j["desc"])
    ats = cfg.get("ats")
    try:
        if ats == "greenhouse":
            d = fetch(f"https://boards-api.greenhouse.io/v1/boards/{cfg['slug']}/jobs/{j['id']}")
            return _plain(d.get("content", ""))
        if ats == "microsoft":
            d = fetch("https://apply.careers.microsoft.com/api/pcsx/position_details"
                      f"?position_id={j['id']}&domain=microsoft.com&hl=en")
            text = _plain((d.get("data") or {}).get("jobDescription", ""))
            m = re.search(r"Required Qualifications:?(.*?)(?:Preferred Qualifications|Other Requirements)",
                          text, re.S | re.I)
            return m.group(1) if m else text
        if ats == "google":
            text = _plain(fetch_text(j["url"]))
            # The page also lists other jobs; keep only this role's minimum qualifications.
            m = re.search(r"Minimum qualifications:?(.*?)(?:Preferred qualifications|About the job)",
                          text, re.S)
            return m.group(1) if m else ""
    except Exception:
        return ""
    return ""


def years_required(j, cfg):
    """The first years-of-experience figure in the posting, or None if it names none.
    First, because postings state the main requirement before anything else: in
    "8+ years of pre-sales, including 3+ years leading teams" the 8 is the bar, and a
    "preferred" figure, when there is one, comes after the required one.
    Microsoft is the exception. Its required section lists one figure per degree
    ("13+ years OR Bachelor's AND 10+ years OR Master's AND 8+ years"), and her MBA puts
    her on the lowest rung, so for Microsoft the smallest figure counts."""
    nums = []
    for m in _YEARS.finditer(description(j, cfg)):
        n = m.group(1).lower()
        n = _WORDS.get(n) or int(n)
        if 1 <= n <= 30:
            nums.append(n)
    if not nums:
        return None
    return min(nums) if cfg.get("ats") == "microsoft" else nums[0]


def too_senior(j, cfg):
    """True when the posting's floor is at or above config.json's max_years_required."""
    limit = CONFIG.get("max_years_required")
    if not limit:
        return False
    y = years_required(j, cfg)
    j["years"] = y
    return y is not None and y >= limit


def age_label(posted):
    """Short human age for a posting, so a 16-minute-old req reads differently from a
    400-day-old evergreen one. Empty string when the board publishes no date."""
    if not posted:
        return ""
    try:
        t = datetime.datetime.fromisoformat(str(posted).replace("Z", "+00:00"))
    except Exception:
        return ""
    if t.tzinfo is None:
        t = t.replace(tzinfo=datetime.timezone.utc)
    secs = (datetime.datetime.now(datetime.timezone.utc) - t).total_seconds()
    if secs < 0:
        return ""
    mins = int(secs // 60)
    if mins < 60:
        return f"{mins}m old"
    hours = mins // 60
    if hours < 48:
        return f"{hours}h old"
    days = hours // 24
    if days < 60:
        return f"{days}d old"
    return f"{days // 30}mo old"


def keep_location(j):
    return where(j) in KEEP_LOCATIONS


def wanted(j):
    """Match the role family on the title plus any blurb; screen seniority on the title alone."""
    t = j["title"]
    hay = f"{t} {j.get('blurb', '')}".strip()
    if (EARLY.search(hay) and not re.search(r"\bintern(ship)?\b", t, re.I)
            and not EARLY_SKIP.search(t)):
        return True
    return bool(WANT.search(hay)) and not SKIP.search(t)


def alert_all(j, cfg):
    """True when the company sets "alert_all_since": "YYYY-MM-DD" in watchlist.json and
    this posting was published on or after that date. Those postings skip the role and
    seniority filters, for small companies that title every job the same way (Callosum
    calls every role "Member of Technical Staff"). Postings older than the date, or with
    no publish date, go through the normal filters, so turning it on does not flood."""
    since = (cfg or {}).get("alert_all_since")
    posted = str(j.get("posted") or "")[:10]
    return bool(since and posted and posted >= since)


def role_match(j, cfg):
    return alert_all(j, cfg) or wanted(j)


# Words that carry no geography. Stripping them from a location string leaves the
# place behind, which is how Remote gets told apart from "Remote - India".
NO_GEOGRAPHY = re.compile(
    r"\b(?:fully|mostly|partially|100%?|remote|anywhere|distributed|hybrid|flexible"
    r"|work\s*from\s*home|wfh|based|friendly|first|only|optional|preferred|team|office"
    r"|location)\b", re.I)
BROAD_REGION = re.compile(
    r"\b(?:us|usa|u\.s\.a?|united\s+states|eu|emea|europe|european|global|worldwide"
    r"|americas|north\s+america|\bna\b)\b", re.I)


def remote_anywhere(loc):
    """True when the location string says remote and names no particular place.
    'Remote (US)' and 'Fully remote' qualify. 'Remote - India' and 'Remote, Dublin'
    do not, because those roles are anchored to a city she would not move to."""
    residue = BROAD_REGION.sub(" ", NO_GEOGRAPHY.sub(" ", loc))
    return not re.search(r"[^\W\d_]", residue)


def where(j):
    """Bucket a posting by its location string. First matching pattern wins, so a
    posting listing several cities takes the highest-priority one it mentions."""
    loc = j["location"] or ""
    for name, rx in LOCATION_BUCKETS:
        if not rx.search(loc):
            continue
        # Remote is the one bucket that can be faked by a city with a remote flag on it.
        if name == "Remote" and not remote_anywhere(loc):
            return "Other"
        return name
    # No location text at all, and the board flagged it remote.
    if j["remote"] and not loc.strip():
        return "Remote"
    return "Other"


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    watch = {k: v for k, v in json.loads((HERE / "watchlist.json").read_text()).items()
             if not k.startswith("_")}
    statef = HERE / "state.json"
    state = json.loads(statef.read_text()) if statef.exists() else {}
    reff = HERE / "referrals.json"
    refs = {k: v for k, v in (json.loads(reff.read_text()) if reff.exists() else {}).items()
            if not k.startswith("_")}

    new, errors, counts, fresh_state = {}, [], {}, {}
    for company, cfg in sorted(watch.items()):
        try:
            all_jobs = postings(company, cfg)
        except Exception as e:
            errors.append(f"{company}: {type(e).__name__} {e}")
            fresh_state[company] = state.get(company, [])
            continue
        matches = [j for j in all_jobs if role_match(j, cfg)]
        counts[company] = (len(matches), len(all_jobs))
        fresh_state[company] = sorted(j["id"] for j in matches)
        seen = set(state.get(company, []))
        picked = matches if mode == "--all" else [j for j in matches if j["id"] not in seen]
        picked = [j for j in picked if where(j) in ("NY", "Remote", "US")]
        if picked:
            new[company] = sorted(picked, key=lambda j: ({"NY": 0, "Remote": 1, "US": 2}[where(j)],
                                                         j["title"]))

    stamp = datetime.datetime.now().strftime("%d %b %Y, %H:%M")
    lines = [f"# Job watch", "", f"Run {stamp}. "
             f"{sum(len(v) for v in new.values())} new matching roles across "
             f"{len(watch)} companies.", ""]
    if new:
        for company, jobs in new.items():
            lines.append(f"## {company}")
            r = refs.get(company) or {}
            who, st, note = r.get("contact", ""), r.get("status", ""), r.get("note", "")
            if who:
                lines.append(f"Referral: {who} ({st})." + (f" {note}" if note else ""))
            else:
                lines.append("NO REFERRAL CONTACT. Find one before applying, "
                             + (note or "nobody identified yet."))
            lines.append("")
            for j in jobs:
                tag = where(j)
                team = f" · {j['team']}" if j["team"] else ""
                lines.append(f"- **[{j['title']}]({j['url']})** · {tag} · {j['location']}{team}")
            lines.append("")
    else:
        lines += ["Nothing new since the last run.", ""]

    gaps = [c for c in sorted(watch) if not (refs.get(c) or {}).get("contact")]
    if gaps:
        lines += ["", "## No referral contact yet", "",
                  "Every application into these goes in cold. This is the outreach queue.", ""]
        lines += [f"- {c}" for c in gaps]
        lines.append("")

    lines.append("## Board sizes this run")
    lines.append("")
    for c, (m, t) in sorted(counts.items()):
        lines.append(f"- {c}: {m} matching of {t} open")
    if errors:
        lines += ["", "## Boards that failed", ""] + [f"- {e}" for e in errors]

    OUT.write_text("\n".join(lines) + "\n")
    if mode != "--all":
        statef.write_text(json.dumps(fresh_state, indent=1))
    print("\n".join(lines))


if __name__ == "__main__":
    main()
