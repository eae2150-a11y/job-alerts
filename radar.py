#!/usr/bin/env python3
"""Company Radar by email: a morning brief of new companies, and replies that add them.

Nothing reaches Notion until you answer. The daily Claude task (company-radar)
researches candidates and hands them to `send`. You read the brief in Outlook
(it goes to ALERT_TO) and just reply. mini.sh runs `replies` every couple of
minutes, which reads your answer from the sender mailbox and adds what you chose
to the Outreach tracker as "1. Target".

How to answer (reply to the brief, the top of your reply is all that is read):
    add 1 3          or just: 1, 3
    add all
    skip 2           (never suggested again)
    none             (skip everything in that brief)
Company names work too: "add Arondite". Numbers you do not mention stay open and
can be answered later by replying to the same brief again.

  python3 radar.py seen                    # names already suggested, for the Claude task
  python3 radar.py send candidates.json    # send today's brief
  python3 radar.py send candidates.json --dry-run
  python3 radar.py replies [--dry-run]     # process replies (mini.sh runs this)
  python3 radar.py parse "add 1 and 3, skip 2" 3   # test the reply parser

The ledger of what was suggested and decided lives outside this public repo, in
~/.config/jobwatch/radar_ledger.json, because it holds notes about people.
"""
import datetime, email, html, imaplib, json, os, re, sys
from email.header import decode_header, make_header
from email.utils import parseaddr

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import notify  # noqa: E402
from radar_approve import api, query_all, text, core, rich  # noqa: E402

LEDGER = os.path.expanduser(os.environ.get("RADAR_LEDGER", "~/.config/jobwatch/radar_ledger.json"))
TAG = re.compile(r"\[CR-(\d{4}-\d{2}-\d{2}(?:-\d+)?)\]")


# ---------- ledger ----------
def load():
    try:
        with open(LEDGER) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"companies": {}, "briefs": {}}


def save(led):
    os.makedirs(os.path.dirname(LEDGER), exist_ok=True)
    tmp = LEDGER + ".tmp"
    with open(tmp, "w") as f:
        json.dump(led, f, indent=1, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, LEDGER)


def outreach_names():
    if not (os.environ.get("NOTION_TOKEN", "").strip() and os.environ.get("DATABASE_ID", "").strip()):
        return {}
    names = {}
    for row in query_all(os.environ["DATABASE_ID"].strip()):
        for prop in row["properties"].values():
            if prop.get("type") == "title":
                names[core(text(prop))] = row["url"]
    return names


# ---------- send ----------
FIELDS = [("city", "Where"), ("signal", "Signal"), ("why", "Why it fits you"),
          ("contact", "Who to contact"), ("source", "Source")]


def render(brief_id, items):
    day = datetime.date.fromisoformat(brief_id[:10]).strftime("%a %-d %b")
    subject = f"Company Radar, {day}: {len(items)} to review [CR-{brief_id}]"
    lines = [f"{len(items)} new compan{'y' if len(items) == 1 else 'ies'} for your Outreach tracker. "
             "Reply with the numbers to add, e.g. \"add 1 3\", \"add all\", \"skip 2\" or \"none\".", ""]
    rows = []
    for i, c in enumerate(items, 1):
        lines.append(f"{i}. {c['company']}" + (f"  ({c['thesis']})" if c.get("thesis") else ""))
        cells = []
        for key, label in FIELDS:
            if c.get(key):
                lines.append(f"   {label}: {c[key]}")
                val = html.escape(c[key])
                if key == "source":
                    val = f'<a href="{val}">{val}</a>'
                cells.append(f"<div style='margin:2px 0'><b>{label}:</b> {val}</div>")
        lines.append("")
        rows.append(f"<div style='margin:0 0 16px'><div style='font-size:16px'><b>{i}. "
                    f"{html.escape(c['company'])}</b> <span style='color:#666'>"
                    f"{html.escape(c.get('thesis', ''))}</span></div>{''.join(cells)}</div>")
    lines.append("Nothing is added until you reply. Unanswered numbers stay open.")
    body_html = ("<div style='font-family:-apple-system,Segoe UI,sans-serif;font-size:14px;line-height:1.45'>"
                 f"<p>{html.escape(lines[0])}</p>{''.join(rows)}"
                 "<p style='color:#666'>Nothing is added until you reply. Unanswered numbers stay open.</p></div>")
    return subject, "\n".join(lines), body_html


def cmd_send(path, dry):
    with open(path) as f:
        cands = json.load(f)
    led = load()
    tracked = outreach_names()
    items, dropped = [], []
    for c in cands:
        name = (c.get("company") or "").strip()
        k = core(name)
        if not name or k in led["companies"] or k in tracked or any(core(i["company"]) == k for i in items):
            dropped.append(name)
            continue
        items.append(c)
    for d in dropped:
        print(f"radar: {d} already suggested or tracked, left out")
    if not items:
        print("radar: nothing new to send")
        return
    brief_id = datetime.date.today().isoformat()
    n = 2
    while brief_id in led["briefs"]:
        brief_id = f"{datetime.date.today().isoformat()}-{n}"
        n += 1
    subject, body, body_html = render(brief_id, items)
    if dry:
        print(subject + "\n\n" + body)
        return
    if not notify.send_email(subject, body, body_html):
        sys.exit("radar: email failed, nothing recorded, so the same companies can be sent again")
    led["briefs"][brief_id] = [c["company"] for c in items]
    for i, c in enumerate(items, 1):
        led["companies"][core(c["company"])] = {**c, "status": "open", "brief": brief_id, "n": i}
    save(led)
    notify.send_push("Company Radar: " + str(len(items)) + " to review",
                     ", ".join(c["company"] for c in items) + ". Brief is in your Columbia inbox; reply with the numbers to add.",
                     tags="mag")


# ---------- replies ----------
def parse(reply, names):
    """names: company names in brief order. Returns (add, skip) as sets of 1-based numbers."""
    count = len(names)
    t = reply.lower()
    add, skip = set(), set()
    if re.search(r"\b(none|no thanks)\b", t):
        return set(), set(range(1, count + 1))
    # Company names first, then strip them so their digits do not count as numbers.
    for i, nm in enumerate(names, 1):
        pat = re.escape(nm.lower())
        m = re.search(r"(skip|no|reject|pass on)\W+(?:\w+\W+){0,2}" + pat, t)
        if m:
            skip.add(i)
        elif re.search(pat, t):
            add.add(i)
        t = re.sub(pat, " ", t)
    mode, add_all, skip_all = "add", False, False
    for tok in re.findall(r"[a-z]+|\d+", t):
        if tok in ("except", "but"):
            mode = "skip" if mode == "add" else "add"
        elif tok in ("skip", "no", "reject", "pass", "drop"):
            mode = "skip"
        elif tok in ("add", "yes", "approve", "keep", "include"):
            mode = "add"
        elif tok == "all":
            if mode == "add":
                add_all = True
            else:
                skip_all = True
        elif tok.isdigit() and 1 <= int(tok) <= count:
            (add if mode == "add" else skip).add(int(tok))
    # A named number beats "all": "add all but skip 2" adds 1 and 3.
    everything = set(range(1, count + 1))
    if add_all:
        add |= everything - skip
    if skip_all:
        skip |= everything - add
    return add, skip - add


QUOTE_START = re.compile(r"^(>|on .+ wrote:|from:|-----original message|________________|sent from my)", re.I)


def reply_text(msg):
    plain, htm = "", ""
    for part in msg.walk():
        if part.get_content_maintype() == "multipart" or part.get_filename():
            continue
        payload = part.get_payload(decode=True) or b""
        s = payload.decode(part.get_content_charset() or "utf-8", "replace")
        if part.get_content_type() == "text/plain" and not plain:
            plain = s
        elif part.get_content_type() == "text/html" and not htm:
            htm = s
    if not plain and htm:
        plain = html.unescape(re.sub(r"<[^>]+>", "\n", re.sub(r"(?is)<(style|script).*?</\1>", "", htm)))
    keep = []
    for line in plain.splitlines():
        if QUOTE_START.match(line.strip()):
            break
        keep.append(line)
    return "\n".join(keep).strip()


def add_to_outreach(c, tracked, dry):
    k = core(c["company"])
    if k in tracked:
        return tracked[k], False
    if dry:
        return "(dry run)", True
    note = f"FROM COMPANY RADAR, added {datetime.date.today().isoformat()}. {c.get('why', '')}\n\nSignal: {c.get('signal', '')}"
    if c.get("city"):
        note += f"\nWhere: {c['city']}"
    if c.get("source"):
        note += f"\nSource: {c['source']}"
    page = api("POST", "pages", {
        "parent": {"database_id": os.environ["DATABASE_ID"].strip()},
        "properties": {
            "Company": {"title": rich(c["company"])},
            "Contact status": {"multi_select": [{"name": "1. Target"}]},
            "Contact": {"rich_text": rich(c.get("contact", ""))},
            "Next step": {"rich_text": rich(note)},
        }})
    tracked[k] = page["url"]
    return page["url"], True


def cmd_replies(dry):
    user, password, _, imap_host = notify.mail_account()
    allowed = {a.strip().lower() for a in (os.environ.get("ALERT_TO", "") + "," + os.environ.get("RADAR_REPLY_FROM", "")).split(",") if a.strip()}
    if not (user and password and allowed):
        print("radar: mail account or ALERT_TO not set, skipping replies")
        return
    led = load()
    if not led["briefs"]:
        return
    M = imaplib.IMAP4_SSL(imap_host, timeout=30)
    try:
        M.login(user, password)
        M.select("INBOX", readonly=dry)
        typ, data = M.search(None, '(UNSEEN SUBJECT "[CR-")')
        ids = data[0].split() if typ == "OK" else []
        tracked = None
        for mid in ids:
            typ, raw = M.fetch(mid, "(BODY.PEEK[])")
            msg = email.message_from_bytes(raw[0][1])
            subject = str(make_header(decode_header(msg.get("Subject", ""))))
            sender = parseaddr(msg.get("From", ""))[1].lower()
            m = TAG.search(subject)
            if not m or m.group(1) not in led["briefs"]:
                continue
            if sender not in allowed:
                print(f"radar: ignoring a reply from an address not in ALERT_TO")
                if not dry:
                    M.store(mid, "+FLAGS", "\\Seen")
                continue
            brief_id = m.group(1)
            names = led["briefs"][brief_id]
            body = reply_text(msg)
            add, skip = parse(body, names)
            if tracked is None:
                tracked = outreach_names()
            added, already, skipped = [], [], []
            for i in sorted(add):
                c = led["companies"][core(names[i - 1])]
                url, new = add_to_outreach(c, tracked, dry)
                (added if new else already).append(c["company"])
                c.update(status="added", decided=datetime.date.today().isoformat(), outreach=url)
            for i in sorted(skip):
                c = led["companies"][core(names[i - 1])]
                if c["status"] != "added":
                    c.update(status="skipped", decided=datetime.date.today().isoformat())
                    skipped.append(c["company"])
            print(f"radar: reply to {brief_id}: add {added + already}, skip {skipped}")
            if dry:
                continue
            save(led)
            M.store(mid, "+FLAGS", "\\Seen")
            still = [nm for nm in names if led["companies"][core(nm)]["status"] == "open"]
            parts = []
            if added:
                parts.append("Added to Outreach: " + ", ".join(added) + ". The job watcher starts on them within minutes.")
            if already:
                parts.append("Already in Outreach: " + ", ".join(already) + ".")
            if skipped:
                parts.append("Skipped for good: " + ", ".join(skipped) + ".")
            if still:
                parts.append("Still open: " + ", ".join(still) + ".")
            if not (added or already or skipped):
                parts.append("I could not read a choice in your reply. Reply with numbers, e.g. \"add 1 3\" or \"none\".")
            notify.send_email("Re: " + subject, "\n".join(parts), to=sender,
                              headers={"In-Reply-To": msg.get("Message-ID", ""), "References": msg.get("Message-ID", "")})
            if added:
                notify.send_push("Added to Outreach", ", ".join(added), tags="memo")
    finally:
        try:
            M.logout()
        except Exception:
            pass


def main():
    args = [a for a in sys.argv[1:] if a != "--dry-run"]
    dry = "--dry-run" in sys.argv
    cmd = args[0] if args else ""
    if cmd == "seen":
        for c in load()["companies"].values():
            print(f"{c['company']}\t{c['status']}")
    elif cmd == "send" and len(args) == 2:
        cmd_send(args[1], dry)
    elif cmd == "replies":
        cmd_replies(dry)
    elif cmd == "parse" and len(args) == 3:
        print(parse(args[1], [f"company{i}" for i in range(1, int(args[2]) + 1)]))
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
