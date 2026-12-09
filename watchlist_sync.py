#!/usr/bin/env python3
"""Keep watchlist.json in step with the Notion Outreach tracker.

Runs before run.py on the Mac mini. For every company in the tracker that is not
watched yet, it looks for the company's job board on Greenhouse, Ashby and Lever,
and adds it only when the board's own name matches the company. The new company's
current openings are recorded as already seen, so the next alert carries only roles
posted from now on, not the whole back catalogue.

  python3 watchlist_sync.py                       # sync from Notion
  python3 watchlist_sync.py --dry-run             # show what it would add, write nothing
  python3 watchlist_sync.py --names-file f.txt    # use names from a file, not Notion

Rules:
- Rows whose Contact status includes "4. Not Interested Right now" are left out.
- Nothing is ever removed from the watchlist. Deleting a Notion row leaves the
  company watched until it is taken out of watchlist.json by hand.
- "_notion_aliases" in watchlist.json maps a Notion name to an existing watchlist
  entry ("Google DeepMind": "Google") or to null to ignore it (a foundation, a
  program). Edit it by hand.
- Companies with no board found are listed in sync_state.json and retried weekly.
  A push goes out only when that list or the watchlist changes.

Read-only against Notion.
"""
import datetime, json, os, pathlib, re, sys, time, urllib.error, urllib.request

HERE = pathlib.Path(__file__).parent
WATCHLIST = HERE / "watchlist.json"
STATE = HERE / "state.json"
SYNC_STATE = HERE / "sync_state.json"
UA = {"User-Agent": "job-watch/1.0"}
RETRY_DAYS = 7

# Words a board name or a company name often carries or drops.
FILLER = re.compile(r"\b(ai|a\.i\.|labs?|inc|incorporated|technologies|technology|tech|hq"
                    r"|corp|corporation|co|company|ltd|limited|gmbh|jobs|careers)\b", re.I)
NOT_INTERESTED = "4."


def norm(s):
    return "".join(c for c in s.lower() if c.isalnum())


def core(s):
    """Name without filler words: 'Thinking Machines Lab' -> 'thinkingmachines'."""
    return norm(FILLER.sub(" ", s.replace("&", " ")))


# ---------------------------------------------------------------- Notion

def notion_rows():
    """[(company, [statuses])] from the Outreach database, all pages."""
    token = os.environ.get("NOTION_TOKEN", "").strip()
    db = os.environ.get("DATABASE_ID", "").strip()
    if not (token and db):
        raise SystemExit("NOTION_TOKEN and DATABASE_ID must both be set")
    rows, cursor = [], None
    while True:
        body = {"page_size": 100}
        if cursor:
            body["start_cursor"] = cursor
        req = urllib.request.Request(
            f"https://api.notion.com/v1/databases/{db}/query",
            data=json.dumps(body).encode(), method="POST",
            headers={"Authorization": f"Bearer {token}", "Notion-Version": "2022-06-28",
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode())
        for row in data.get("results", []):
            name, statuses = "", []
            for prop in (row.get("properties") or {}).values():
                if prop.get("type") == "title":
                    name = "".join(t.get("plain_text", "") for t in prop["title"]).strip()
                elif prop.get("type") == "multi_select":
                    statuses += [o.get("name", "") for o in prop["multi_select"]]
            if name:
                rows.append((name, statuses))
        if not data.get("has_more"):
            return rows
        cursor = data.get("next_cursor")


def file_rows(path):
    """One company per line, optionally 'Name|status'. For testing without Notion."""
    rows = []
    for line in pathlib.Path(path).read_text().splitlines():
        if line.strip():
            name, _, st = line.partition("|")
            rows.append((name.strip(), [st.strip()] if st.strip() else []))
    return rows


# ---------------------------------------------------------------- board lookup

def get(url):
    """(status, text). One attempt: a 404 here is an answer, not a failure."""
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read(400_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        return 0, ""


def title_of(html):
    m = re.search(r"<title>([^<]*)</title>", html, re.I)
    return m.group(1).strip() if m else ""


def board_name(ats, slug):
    """The company name the board itself shows, or None if there is no such board."""
    if ats == "greenhouse":
        st, body = get(f"https://boards-api.greenhouse.io/v1/boards/{slug}")
        if st == 200:
            try:
                return json.loads(body).get("name") or ""
            except ValueError:
                return None
    elif ats == "ashby":
        st, body = get(f"https://jobs.ashbyhq.com/{slug}")
        if st == 200:
            return re.sub(r"\s+Jobs$", "", title_of(body))
    elif ats == "lever":
        st, body = get(f"https://jobs.lever.co/{slug}")
        if st == 200:
            return title_of(body)
    return None


def slugs_for(name):
    words = re.findall(r"[a-z0-9]+", name.lower().replace("&", " "))
    trimmed = [w for w in words if not FILLER.fullmatch(w)] or words
    out = []
    for ws in (words, trimmed):
        for s in ("".join(ws), "-".join(ws)):
            if s and s not in out:
                out.append(s)
    base = "".join(trimmed)
    for extra in (base + "ai", base + "-ai", base + "labs", base + "hq"):
        if extra not in out:
            out.append(extra)
    return out


def names_match(company, shown, slug=""):
    a, b = core(company), core(shown or "")
    if not a or not b:
        return False
    # "Current AI" must not land on a board called plain "Current" at slug "current":
    # when the company says AI, the board's name or its slug has to say it too.
    says_ai = re.compile(r"\bai\b", re.I)
    if says_ai.search(company) and not (says_ai.search(shown) or "ai" in slug.split("-")
                                        or slug.endswith("ai")):
        return False
    if a == b:
        return True
    # "Fireworks AI" vs "Fireworks", "Isomorphic Labs" vs "Isomorphic Labs Ltd".
    short, long_ = sorted((a, b), key=len)
    return len(short) >= 5 and long_.startswith(short)


def find_board(company, wrong=()):
    """{'ats','slug'} for the first board whose own name matches, else None.
    wrong holds "ats/slug" pairs already found to belong to a different company."""
    for slug in slugs_for(company):
        for ats in ("greenhouse", "ashby", "lever"):
            if f"{ats}/{slug}" in wrong:
                continue
            shown = board_name(ats, slug)
            if shown is not None and names_match(company, shown, slug):
                return {"ats": ats, "slug": slug}
            time.sleep(0.15)
    return None


# ---------------------------------------------------------------- main

def load_json(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def main():
    args = sys.argv[1:]
    dry = "--dry-run" in args
    rows = (file_rows(args[args.index("--names-file") + 1]) if "--names-file" in args
            else notion_rows())

    raw = json.loads(WATCHLIST.read_text())
    aliases = {k: v for k, v in raw.get("_notion_aliases", {}).items() if not k.startswith("_")}
    watched = {norm(k) for k in raw if not k.startswith("_")}
    # A string or null covers or ignores the company; a {"ats","slug"} is a board found by hand.
    hints = {norm(k): v for k, v in aliases.items() if isinstance(v, dict)}
    alias_n = {norm(k): v for k, v in aliases.items() if not isinstance(v, dict)}
    wrong = set(raw.get("_wrong_boards", []))
    sync = load_json(SYNC_STATE, {"unmatched": {}})
    unmatched_before = set(sync.get("unmatched", {}))
    today = datetime.date.today()

    todo, seen_names = [], set()
    for name, statuses in rows:
        n = norm(name)
        if n in seen_names:
            continue
        seen_names.add(n)
        if any(s.startswith(NOT_INTERESTED) for s in statuses):
            continue
        if n in watched or n in alias_n:
            continue
        prev = sync["unmatched"].get(name)
        if prev and n not in hints and (today - datetime.date.fromisoformat(prev)).days < RETRY_DAYS:
            continue
        todo.append(name)

    # Companies that dropped out of Notion, were aliased or added by hand stop counting.
    active = {norm(n) for n, s in rows if not any(x.startswith(NOT_INTERESTED) for x in s)}
    sync["unmatched"] = {k: v for k, v in sync["unmatched"].items()
                         if norm(k) in active and norm(k) not in watched
                         and norm(k) not in alias_n}

    added = {}
    for name in todo:
        hit = hints.get(norm(name)) or find_board(name, wrong)
        if hit:
            added[name] = hit
            sync["unmatched"].pop(name, None)
        else:
            sync["unmatched"][name] = today.isoformat()

    for name, cfg in added.items():
        print(f"+ {name}: {cfg['ats']}/{cfg['slug']}")
    still = sorted(sync["unmatched"])
    print(f"Notion rows: {len(rows)}  checked: {len(todo)}  added: {len(added)}  "
          f"no board found: {len(still)}")
    if dry:
        if still:
            print("No board found: " + ", ".join(still))
        return

    if added:
        seed(added)
        for name, cfg in added.items():
            raw[name] = cfg
        WATCHLIST.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n")
    SYNC_STATE.write_text(json.dumps(sync, indent=1, sort_keys=True) + "\n")

    new_unmatched = sorted(set(still) - unmatched_before)
    if added or new_unmatched:
        import notify
        lines = []
        if added:
            lines.append("Now watching: " + ", ".join(sorted(added)))
        if new_unmatched:
            lines.append("No job board found, add by hand: " + ", ".join(new_unmatched))
        notify.send_push("Watchlist synced from Notion", "\n".join(lines), tags="memo")
        print("\n".join(lines))


def seed(added):
    """Record the new companies' current matching openings as seen, so run.py does
    not alert on every role they already have open."""
    import checker
    checker.load_config()
    state = load_json(STATE, {})
    for name, cfg in added.items():
        try:
            jobs = checker.postings(name, cfg)
        except Exception as e:
            print(f"  could not seed {name} ({type(e).__name__}); its first run may alert")
            continue
        state[name] = sorted({j["id"] for j in jobs
                              if checker.wanted(j) and checker.keep_location(j)})
        print(f"  seeded {name}: {len(state[name])} current matching roles marked seen")
    STATE.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
