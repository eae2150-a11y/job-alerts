#!/usr/bin/env python3
"""Move companies you approved in the Notion "Company Radar" queue into Outreach.

The weekly radar (a Claude scheduled task) only ever writes Pending rows to the
Company Radar database. Nothing reaches the Outreach tracker until you set a
row's Decision to Approve. This script, run by mini.sh every 2 minutes before
watchlist_sync.py, then:

  1. creates the Outreach row (status "1. Target", with the radar's reasoning
     in Next step and the suggested contact in Contact), unless the company is
     already in Outreach;
  2. sets the radar row's Decision to Added and links the Outreach row.

watchlist_sync.py then picks the company up on the same run and starts
watching its job board. Reject rows are never touched; the radar reads them so
it never suggests that company again.

If the Notion integration has not been connected to Company Radar yet, this
prints one line and exits quietly.

  python3 radar_approve.py            # move approved rows
  python3 radar_approve.py --dry-run  # show what it would move, write nothing
"""
import datetime, json, os, re, sys, urllib.error, urllib.request

RADAR_DB = os.environ.get("RADAR_DATABASE_ID", "4315df0e09ac812c8de5f2d3e05b6c7a").strip()
FILLER = re.compile(r"\b(ai|labs?|inc|technologies|technology|corp|co|company|ltd|gmbh)\b", re.I)


def api(method, path, body=None):
    req = urllib.request.Request(
        "https://api.notion.com/v1/" + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": "Bearer " + os.environ["NOTION_TOKEN"].strip(),
                 "Notion-Version": "2022-06-28", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def query_all(db, filt=None):
    rows, cursor = [], None
    while True:
        body = {"page_size": 100}
        if filt:
            body["filter"] = filt
        if cursor:
            body["start_cursor"] = cursor
        data = api("POST", f"databases/{db}/query", body)
        rows += data.get("results", [])
        if not data.get("has_more"):
            return rows
        cursor = data.get("next_cursor")


def text(prop):
    if not prop:
        return ""
    kind = prop.get("type")
    if kind in ("title", "rich_text"):
        return "".join(t.get("plain_text", "") for t in prop[kind]).strip()
    if kind == "url":
        return prop.get("url") or ""
    return ""


def core(name):
    return re.sub(r"[^a-z0-9]", "", FILLER.sub("", name.lower()))


def rich(s):
    # Notion caps one text object at 2000 characters.
    return [{"type": "text", "text": {"content": s[i:i + 2000]}} for i in range(0, len(s), 2000)][:50]


def main():
    dry = "--dry-run" in sys.argv
    if not (os.environ.get("NOTION_TOKEN", "").strip() and os.environ.get("DATABASE_ID", "").strip()):
        print("radar: NOTION_TOKEN or DATABASE_ID not set, skipping")
        return
    outreach = os.environ["DATABASE_ID"].strip()
    try:
        approved = query_all(RADAR_DB, {"property": "Decision", "select": {"equals": "Approve"}})
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):
            print("radar: Company Radar not shared with the Notion integration yet, skipping")
            return
        raise
    if not approved:
        return

    existing = {}
    for row in query_all(outreach):
        for prop in row["properties"].values():
            if prop.get("type") == "title":
                existing[core(text(prop))] = row["url"]

    today = datetime.date.today().isoformat()
    moved = []
    for row in approved:
        p = row["properties"]
        name = text(p.get("Company"))
        if not name:
            continue
        link = existing.get(core(name))
        if link:
            print(f"radar: {name} already in Outreach, marking Added")
        else:
            why, signal, src = text(p.get("Why it fits")), text(p.get("Signal")), text(p.get("Source"))
            note = f"FROM COMPANY RADAR, approved {today}. {why}\n\nSignal: {signal}"
            if src:
                note += f"\nSource: {src}"
            print(f"radar: adding {name} to Outreach")
            if not dry:
                page = api("POST", "pages", {
                    "parent": {"database_id": outreach},
                    "properties": {
                        "Company": {"title": rich(name)},
                        "Contact status": {"multi_select": [{"name": "1. Target"}]},
                        "Contact": {"rich_text": rich(text(p.get("Who to contact")))},
                        "Next step": {"rich_text": rich(note)},
                    }})
                link = page["url"]
                existing[core(name)] = link
            moved.append(name)
        if not dry:
            api("PATCH", f"pages/{row['id']}", {"properties": {
                "Decision": {"select": {"name": "Added"}},
                "Outreach row": {"url": link}}})

    if moved and not dry:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import notify
        notify.send_push("Added to Outreach", "From Company Radar: " + ", ".join(moved)
                         + "\nThe watcher starts checking their job boards now.", tags="memo")


if __name__ == "__main__":
    main()
