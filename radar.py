#!/usr/bin/env python3
"""Company Radar by email: a morning brief of new companies, and replies that add them.

Nothing reaches Notion until you answer. The daily Claude task (company-radar)
researches candidates and runs `send`, which has Mail on this Mac send the brief
from your iCloud address to your Columbia inbox (Outlook). Mail is already signed
in to iCloud, so no password is stored here. You hit reply; the reply lands in
iCloud, and `replies` (run by the same task plus a midday and an evening check,
company-radar-replies) reads it in Mail, adds what you chose to Outreach as
"1. Target", and mails you a one-line confirmation.

How to answer (reply to the brief, the top of your reply is all that is read):
    add 1 3          or just: 1, 3
    add all          add all but 2
    skip 2           (never suggested again)
    none             (skip everything in that brief)
Company names work too: "add Arondite". Numbers you do not mention stay open and
can be answered later by replying to the same brief again.

  python3 radar.py seen                         # names already suggested, with status
  python3 radar.py render candidates.json out.json   # build the brief, record nothing
  python3 radar.py send out.json               # mail it via Mail.app, log it, ping the phone
  python3 radar.py replies [--dry-run]          # read replies in Mail, apply, confirm
  python3 radar.py record out.json <message-id>      # log a brief sent some other way
  python3 radar.py open                         # briefs with unanswered numbers
  python3 radar.py apply <brief-id> <message-id> reply.txt [--dry-run]
  python3 radar.py parse "add 1 and 3, skip 2" 3     # test the reply parser

The ledger of what was suggested and decided lives outside this public repo, in
~/.config/jobwatch/radar_ledger.json, because it holds notes about people.
"""
import datetime, html, json, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import notify  # noqa: E402
from radar_approve import api, query_all, text, core, rich  # noqa: E402

LEDGER = os.path.expanduser(os.environ.get("RADAR_LEDGER", "~/.config/jobwatch/radar_ledger.json"))


# ---------- ledger ----------
def load():
    try:
        with open(LEDGER) as f:
            led = json.load(f)
    except FileNotFoundError:
        led = {}
    for k in ("companies", "briefs", "brief_msgs", "handled_msgs"):
        led.setdefault(k, {} if k in ("companies", "briefs") else [])
    return led


def save(led):
    os.makedirs(os.path.dirname(LEDGER), exist_ok=True)
    tmp = LEDGER + ".tmp"
    with open(tmp, "w") as f:
        json.dump(led, f, indent=1, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, LEDGER)


def outreach_names():
    if not (os.environ.get("NOTION_TOKEN", "").strip() and os.environ.get("DATABASE_ID", "").strip()):
        sys.exit("radar: NOTION_TOKEN or DATABASE_ID not set")
    names = {}
    for row in query_all(os.environ["DATABASE_ID"].strip()):
        for prop in row["properties"].values():
            if prop.get("type") == "title":
                names[core(text(prop))] = row["url"]
    return names


# ---------- Mail.app (iCloud, signed in on this Mac; no password here) ----------
import subprocess  # noqa: E402

RS, US = "\x1e", "\x1f"

SEND_AS = r"""
on run argv
  set {theSender, theTo, theSubject, theBody} to argv
  tell application "Mail"
    set m to make new outgoing message with properties {subject:theSubject, content:theBody, visible:false}
    tell m
      set sender to theSender
      make new to recipient at end of to recipients with properties {address:theTo}
    end tell
    send m
  end tell
  return "ok"
end run
"""

READ_AS = r"""
on run argv
  set {fromAddr, nDays} to argv
  set RS to character id 30
  set US to character id 31
  set cutoff to (current date) - (nDays as integer) * days
  set out to ""
  tell application "Mail"
    set acct to account "iCloud"
    repeat with boxName in {"INBOX", "Junk", "Company Radar"}
      try
        set mb to mailbox boxName of acct
        set ms to (messages of mb whose date received > cutoff and subject contains "[CR-")
        repeat with m in ms
          set out to out & (message id of m) & US & (sender of m) & US & (subject of m) & US & (content of m) & RS
        end repeat
      end try
    end repeat
  end tell
  return out
end run
"""


def osa(script, *args, timeout=120):
    r = subprocess.run(["osascript", "-", *args], input=script, capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        sys.exit("radar: Mail error: " + r.stderr.strip())
    return r.stdout.rstrip("\n")

TIDY_AS = r"""
on run argv
  tell application "Mail"
    set acct to account "iCloud"
    if not (exists mailbox "Company Radar" of acct) then make new mailbox with properties {name:"Company Radar"} at acct
    set dest to mailbox "Company Radar" of acct
    set n to 0
    repeat with boxName in {"INBOX", "Junk", "Sent Messages"}
      try
        set ms to (messages of mailbox boxName of acct whose subject contains "[CR-")
        repeat with m in ms
          move m to dest
          set n to n + 1
        end repeat
      end try
    end repeat
  end tell
  return n as string
end run
"""


def mail_tidy():
    """File every Company Radar copy in iCloud (sent copy, the forwarded copy from
    Columbia, replies, confirmations) into one 'Company Radar' folder, so only the
    Columbia inbox shows the brief. Moves, never deletes."""
    try:
        return osa(TIDY_AS)
    except SystemExit as e:
        print(e)


def mail_from():
    return (os.environ.get("MAIL_USER") or os.environ.get("GMAIL_USER") or "").strip()


def mail_send(subject, body, to=None):
    to = to or os.environ.get("ALERT_TO", "").strip()
    if not (to and mail_from()):
        sys.exit("radar: ALERT_TO or GMAIL_USER not set")
    osa(SEND_AS, mail_from(), to, subject, body)


def reply_senders():
    """Her own school addresses. Outlook may send from the GSB alias, not eae2150.
    Never include the iCloud address: the confirmations go out from it."""
    extra = os.environ.get("RADAR_REPLY_FROM", "eemcke27@gsb.columbia.edu")
    addrs = {a.strip().lower() for a in (os.environ.get("ALERT_TO", "") + "," + extra).split(",") if a.strip()}
    return addrs - {mail_from().lower()}


def mail_replies(days=30):
    raw = osa(READ_AS, "", str(days))
    ok = reply_senders()
    out = []
    for rec in raw.split(RS):
        parts = rec.split(US, 3)
        if len(parts) != 4:
            continue
        addr = re.search(r"[\w.%+-]+@[\w.-]+", parts[1])
        if addr and addr.group(0).lower() in ok:
            out.append({"id": parts[0].strip(), "subject": parts[2], "body": parts[3]})
    return out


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


def cmd_render(path, out):
    with open(path) as f:
        cands = json.load(f)
    led = load()
    tracked = outreach_names()
    items = []
    for c in cands:
        name = (c.get("company") or "").strip()
        k = core(name)
        if not name or k in led["companies"] or k in tracked or any(core(i["company"]) == k for i in items):
            print(f"radar: {name} already suggested or tracked, left out")
            continue
        items.append(c)
    if not items:
        print("radar: nothing new to send")
        return
    brief_id, n = datetime.date.today().isoformat(), 2
    while brief_id in led["briefs"]:
        brief_id = f"{datetime.date.today().isoformat()}-{n}"
        n += 1
    subject, body, body_html = render(brief_id, items)
    with open(out, "w") as f:
        json.dump({"brief_id": brief_id, "subject": subject, "body": body, "html": body_html,
                   "items": items, "to": os.environ.get("ALERT_TO", "").strip()}, f, indent=1, ensure_ascii=False)
    print(f"radar: brief {brief_id} with {len(items)} written to {out}")
    print("subject: " + subject)


def cmd_record(out, msg_id):
    with open(out) as f:
        b = json.load(f)
    led = load()
    led["briefs"][b["brief_id"]] = [c["company"] for c in b["items"]]
    for i, c in enumerate(b["items"], 1):
        led["companies"][core(c["company"])] = {**c, "status": "open", "brief": b["brief_id"], "n": i}
    led["brief_msgs"].append(msg_id)
    save(led)
    print(f"radar: recorded brief {b['brief_id']}")
    notify.send_push("Company Radar: " + str(len(b["items"])) + " to review",
                     ", ".join(c["company"] for c in b["items"]) + ". In your Columbia inbox; reply with the numbers to add.",
                     tags="mag")


def cmd_send(out):
    with open(out) as f:
        b = json.load(f)
    mail_send(b["subject"], b["body"])
    print(f"radar: sent {b['subject']}")
    cmd_record(out, "brief:" + b["brief_id"])
    import time
    time.sleep(20)
    mail_tidy()


def cmd_replies(dry):
    import tempfile
    led = load()
    if not led["briefs"]:
        print("radar: no briefs yet")
        return
    n = 0
    mail_tidy()
    for m in mail_replies():
        if m["id"] in led["handled_msgs"]:
            continue
        if not re.match(r"\s*(re|aw|antw|sv)\s*:", m["subject"], re.I):
            continue  # the brief itself (e.g. forwarded to iCloud), not a reply
        tag = re.search(r"\[CR-([0-9]{4}-[0-9]{2}-[0-9]{2}(?:-[0-9]+)?)\]", m["subject"])
        if not tag or tag.group(1) not in led["briefs"]:
            continue
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write(m["body"])
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cmd_apply(tag.group(1), m["id"], f.name, dry)
        os.unlink(f.name)
        res = next((ln for ln in reversed(buf.getvalue().splitlines()) if ln.startswith("{")), "{}")
        print(f"radar: reply to [CR-{tag.group(1)}]: {res}")
        n += 1
        if dry:
            continue
        r = json.loads(res)
        if r["understood"] and not (r["added"] or r["skipped"]):
            continue  # a repeat of an answer already applied: no second confirmation
        if r["understood"]:
            parts = []
            if r["added"] or r["already_in_outreach"]:
                parts.append("Added to Outreach: " + ", ".join(r["added"] + r["already_in_outreach"]) + ".")
            if r["skipped"]:
                parts.append("Skipped: " + ", ".join(r["skipped"]) + ".")
            if r["still_open"]:
                parts.append("Still open: " + ", ".join(r["still_open"]) + ".")
            msg = " ".join(parts)
        else:
            msg = "I couldn't read a choice. Reply with numbers, e.g. add 1 3, skip 2, or none."
        subj = m["subject"] if m["subject"].lower().startswith("re:") else "Re: " + m["subject"]
        mail_send(subj, msg)
        led = load()
    if n:
        import time
        time.sleep(20)
        mail_tidy()
    else:
        print("radar: no new replies")


def cmd_open():
    led = load()
    print("brief messages (never treat these as replies): " + " ".join(led["brief_msgs"]))
    print("already handled replies: " + " ".join(led["handled_msgs"]))
    for bid, names in led["briefs"].items():
        st = [f"{i}. {nm} [{led['companies'][core(nm)]['status']}]" for i, nm in enumerate(names, 1)]
        print(f"[CR-{bid}] " + "; ".join(st))


def cmd_apply(brief_id, msg_id, path, dry):
    led = load()
    if brief_id not in led["briefs"]:
        sys.exit(f"radar: no brief {brief_id}")
    if msg_id in led["brief_msgs"]:
        print("radar: that message is the brief itself, not a reply; nothing done")
        return
    if msg_id in led["handled_msgs"]:
        print("radar: reply already handled; nothing done")
        return
    with open(path) as f:
        reply = f.read()
    keep = []
    for line in reply.splitlines():
        if QUOTE_START.match(line.strip()):
            break
        keep.append(line)
    names = led["briefs"][brief_id]
    add, skip = parse("\n".join(keep), names)
    tracked = outreach_names()
    today = datetime.date.today().isoformat()
    added, already, skipped = [], [], []
    for i in sorted(add):
        c = led["companies"][core(names[i - 1])]
        url, new = add_to_outreach(c, tracked, dry)
        (added if new else already).append(c["company"])
        c.update(status="added", decided=today, outreach=url)
    for i in sorted(skip):
        c = led["companies"][core(names[i - 1])]
        if c["status"] != "added":
            c.update(status="skipped", decided=today)
            skipped.append(c["company"])
    still = [nm for nm in names if led["companies"][core(nm)]["status"] == "open"]
    print(json.dumps({"added": added, "already_in_outreach": already, "skipped": skipped,
                      "still_open": still, "understood": bool(add or skip)}))
    if dry:
        return
    led["handled_msgs"].append(msg_id)
    save(led)
    if added:
        notify.send_push("Added to Outreach", ", ".join(added) + ". The job watcher starts on them within minutes.", tags="memo")


def main():
    args = [a for a in sys.argv[1:] if a != "--dry-run"]
    dry = "--dry-run" in sys.argv
    cmd = args[0] if args else ""
    if cmd == "seen":
        for c in load()["companies"].values():
            print(f"{c['company']}\t{c['status']}")
    elif cmd == "render" and len(args) == 3:
        cmd_render(args[1], args[2])
    elif cmd == "record" and len(args) == 3:
        cmd_record(args[1], args[2])
    elif cmd == "send" and len(args) == 2:
        cmd_send(args[1])
    elif cmd == "replies":
        cmd_replies(dry)
    elif cmd == "open":
        cmd_open()
    elif cmd == "apply" and len(args) == 4:
        cmd_apply(args[1], args[2], args[3], dry)
    elif cmd == "parse" and len(args) == 3:
        print(parse(args[1], [f"company{i}" for i in range(1, int(args[2]) + 1)]))
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
