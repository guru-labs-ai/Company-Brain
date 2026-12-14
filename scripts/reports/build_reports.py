"""Builds the 2-week report, the monthly overview, the this-week live dashboard
(sprint-38-dashboard.html, kept under its old name because links point at it) and
the Guru master board (miro-master-board.html) from the Slack Team board plus ClickUp.

WHY THIS EXISTS. Both reports used to be written by a cloud routine (two-week) or
by hand (monthly). The routine ran in a sandbox that cannot reach ClickUp and lost
its GitHub login, so from mid August it fired every Monday and delivered nothing,
and the monthly page sat on May 2026. Nobody was told. This script runs inside a
GitHub Action instead, which has normal network access and its own push token.

WHERE THE NUMBERS COME FROM (since 30 Nov 2026). The team moved its task tracking
to the Slack Team board in mid November, and ClickUp stopped being updated: on 30 Nov
Sprint 69 held 322 tasks, about 300 of them moved in on 23 Nov and never touched
again. Counting those as "active" made the pages say things that were not true. So:
  - Open work (doing, to do, blocked) comes from the Team board, plus any ClickUp
    task that was created in the last four weeks (real new tasks people still add there).
  - Finished work counts from both: done on the Team board, or closed in ClickUp,
    inside the weeks shown.
  - Older open ClickUp tasks are left out, and the page says how many.
When ClickUp is switched off, delete the CLICKUP_API_KEY secret and the same pages
build from the Team board alone. A key that ClickUp refuses still fails loudly.

Weeks run Monday to Sunday on Matt's time zone (Cancun, UTC-5 all year), the same
weeks the Team board bot uses. The 2-week report is last week plus this week; the
monthly overview is the last four weeks including this one.

WHAT IT WRITES. Only facts counted at run time: totals, status splits, per-product
and per-person counts, what was finished, what is blocked. No hand-written
commentary, because commentary is what went stale last time. If a source cannot be
read the script exits non-zero and leaves the old pages untouched, so a failure is
loud, never a page full of zeros.

The pages are public GitHub Pages, so task names are only listed for finished,
in-progress and blocked work, and anything tagged "matt", mentioning money or
personal admin, or sitting under Operations or no product is counted but never named.

Team board data: team-timeline-data.json, written every 15 minutes by the Team board
bot in guru-labs-ai/Company-Brain. Read from the checkout when it is there, otherwise
from the published copy, so the Clickup-live repo builds the same pages.

Python standard library only.
"""

import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

TEAM_ID = "90132046592"
SPRINT_FOLDER_ID = "901310760791"  # "Active Weekly Sprints"
OUT_DIR = sys.argv[1] if len(sys.argv) > 1 else "."
BOARD_FILE = os.path.join(OUT_DIR, "team-timeline-data.json")
BOARD_URL_PUBLISHED = "https://guru-labs-ai.github.io/Company-Brain/team-timeline-data.json"
SLACK_FILE = os.path.join(OUT_DIR, "slack-updates-data.json")
SLACK_URL_PUBLISHED = "https://guru-labs-ai.github.io/Company-Brain/slack-updates-data.json"
TZ = dt.timezone(dt.timedelta(hours=-5), "Cancun")

KEY = os.environ.get("CLICKUP_API_KEY", "").strip()

# Tag (lower case) -> product. First match in this order wins, so a task tagged
# both "drm" and "marketing" counts under DRM.
PRODUCT_TAGS = [
    ("drm", "DRM"),
    ("ai sponsor", "AI Sponsor"),
    ("qa guru", "QA Guru"),
    ("qa-guru", "QA Guru"),
    ("rekindle", "Rekindle"),
    ("conscious ninjas", "Conscious AI Academy"),
    ("upworklt", "Upwork OS"),  # Upwork LT was renamed Upwork OS; the Team board uses the new name
    ("audos-black-webinar", "Webinars and funnels"),
    ("ghl", "Webinars and funnels"),
    ("guru-labs-site", "Webinars and funnels"),
    ("hyros", "Tracking and Route B"),
    ("claude", "Company Brain"),
    ("marketing", "Marketing"),
    ("operation", "Operations"),
]
# Fallback when no tag matched: a product name anywhere in the task title.
NAME_WORDS = [
    (r"\bdrm\b", "DRM"), (r"ai sponsor", "AI Sponsor"), (r"qa guru", "QA Guru"),
    (r"\brekin", "Rekindle"), (r"conscious ai academy|\bcaia\b", "Conscious AI Academy"),
    (r"webinar|funnel|\bghl\b", "Webinars and funnels"), (r"upwork", "Upwork OS"),
    (r"hyros|route b", "Tracking and Route B"), (r"company brain", "Company Brain"),
]
UNTAGGED = "Not tagged to a product"
PRIVATE_TAGS = {"matt"}
# These pages are public. Names matching these are counted but never shown.
PRIVATE_WORDS = re.compile(r"\$|\bcard\b|inbox|password|1password|salary|refund|invoice|payment|seats?\b|"
                           r"subscription|bank|personal|email management", re.I)
HIDE_GROUPS = {UNTAGGED, "Operations"}
# "OptZ2UGG20I" = the board's "Waiting for Matt's approval" status (14 Dec 2026): open, shown on its own so
# Matt sees what waits for him. "to_do" is called "Approved" on the board since 14 Dec; the pages say
# "Not started", because ClickUp's to-do tasks share that bucket and Matt never approved those.
# "Opt3E4JBB6T" = "⏸ Paused" (14 Dec 2026): work stopped for now. Its bucket is not in OPEN, so paused
# tasks are left out of every open count (they are not blocked, and nobody is working on them); the
# pages show how many there are.
BOARD_STATUS = {"done": "done", "doing": "active", "to_do": "todo", "blocked": "blocked", "OptZ2UGG20I": "waiting",
                "Opt3E4JBB6T": "paused"}
# One person marking this many ClickUp tasks done on one day is a catch-up, not that day's
# work (14 Nov 2026: 38 closed in one go, 29 of them created before November). Those are
# kept out of the done counts and named in a note instead.
BULK_CLOSES = 10
OPEN = ("active", "waiting", "todo", "blocked", "hold")


# ---------------------------------------------------------------- ClickUp

def api(path, tries=4):
    url = "https://api.clickup.com/api/v2/" + path
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"Authorization": KEY})
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                sys.exit(f"ClickUp refused the key ({e.code}). Rotate CLICKUP_API_KEY, or delete the secret "
                         "if ClickUp has been switched off (the reports then use the Team board alone).")
            if i == tries - 1:
                raise
        except (urllib.error.URLError, TimeoutError):
            if i == tries - 1:
                raise
        time.sleep(3 * (i + 1))


def sprint_lists():
    lists = []
    for archived in ("false", "true"):
        for l in api(f"folder/{SPRINT_FOLDER_ID}/list?archived={archived}").get("lists", []):
            m = re.match(r"Sprint (\d+)", l["name"])
            if m and l.get("start_date") and l.get("due_date"):
                lists.append({"id": l["id"], "num": int(m.group(1)),
                              "start": int(l["start_date"]), "end": int(l["due_date"])})
    uniq = {l["id"]: l for l in lists}
    return sorted(uniq.values(), key=lambda l: l["start"])


def list_tasks(list_id):
    out, page = [], 0
    while True:
        d = api(f"list/{list_id}/task?include_closed=true&subtasks=true&page={page}")
        t = d.get("tasks", [])
        out += t
        if len(t) < 100 or d.get("last_page"):
            return out
        page += 1


def cu_bucket(task):
    s = task["status"]
    name, typ = s["status"].lower(), s.get("type")
    if typ in ("done", "closed"):
        return "done"
    if "block" in name:
        return "blocked"
    if "hold" in name:
        return "hold"
    if typ == "open" or name in ("to do", "backlog", "open"):
        return "todo"
    return "active"  # in progress, in review and other custom working states


def cu_product(task):
    tags = [t["name"].lower() for t in task.get("tags", [])]
    for tag, prod in PRODUCT_TAGS:
        if tag in tags:
            return prod
    name = task["name"].lower()
    for pat, prod in NAME_WORDS:
        if re.search(pat, name):
            return prod
    return UNTAGGED


def local_day(ms):
    return dt.datetime.fromtimestamp(int(ms) / 1000, TZ).date() if ms else None


PRIORITY_RANK = {"urgent": 0, "high": 1, "normal": 2, "low": 3}


def from_clickup(task, alias):
    tags = {t["name"].lower() for t in task.get("tags", [])}
    prod = cu_product(task)
    return {
        "src": "ClickUp", "id": "cu-" + task["id"], "name": task["name"], "product": prod,
        "bucket": cu_bucket(task),
        "people": [alias(a.get("username") or a.get("email", "?")) for a in task.get("assignees", [])],
        "done_day": local_day(task.get("date_done") or task.get("date_closed")),
        "created_day": local_day(task.get("date_created")),
        "due": local_day(task.get("due_date")),
        "rank": PRIORITY_RANK.get(((task.get("priority") or {}).get("priority") or "normal"), 2),
        "private": bool(tags & PRIVATE_TAGS) or bool(PRIVATE_WORDS.search(task["name"])) or prod in HIDE_GROUPS,
        "week_of": None, "catchup": False,
    }


# ---------------------------------------------------------------- Team board

def fix_text(s):
    """Some rows arrive double-encoded (Matt's shows as Mattâ€™s). Undo that when it is clearly the case."""
    if s and ("â€" in s or "Ã" in s):
        try:
            return s.encode("cp1252").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return s
    return s


def load_board():
    if os.path.exists(BOARD_FILE):
        with open(BOARD_FILE, encoding="utf-8") as f:
            data = json.load(f)
        where = "checkout"
    else:
        for i in range(4):
            try:
                with urllib.request.urlopen(BOARD_URL_PUBLISHED, timeout=60) as r:
                    data = json.load(r)
                break
            except (urllib.error.URLError, TimeoutError):
                if i == 3:
                    sys.exit("Could not read the Team board data; refusing to publish without it")
                time.sleep(5 * (i + 1))
        where = "published copy"
    tasks = data.get("tasks")
    if not tasks:
        sys.exit("The Team board data has no tasks; refusing to publish an empty report")
    print(f"Team board: {len(tasks)} tasks from the {where}, last changed {data.get('updated')}")
    return data


def load_slack():
    """Work items read from Slack chats by scripts/slack-updates/read_slack.py (daily).
    Optional: until the first run there is no file, and the pages simply skip the section."""
    if os.path.exists(SLACK_FILE):
        with open(SLACK_FILE, encoding="utf-8") as f:
            return json.load(f)
    try:
        with urllib.request.urlopen(SLACK_URL_PUBLISHED, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def day(s):
    return dt.date.fromisoformat(s) if s else None


def from_board(t):
    name = fix_text(t.get("task") or "")
    prod = t.get("product") or UNTAGGED
    return {
        "src": "Team board", "id": "tb-" + t["id"], "name": name, "product": prod,
        "bucket": BOARD_STATUS.get(t.get("status") or "to_do", "todo"),
        "people": [fix_text(p) for p in (t.get("owner") or [])],
        "done_day": day(t.get("done_on")), "created_day": day(t.get("created")), "due": day(t.get("due")),
        "rank": 0 if t.get("urgent") else 2,
        "private": bool(PRIVATE_WORDS.search(name)) or prod in HIDE_GROUPS,
        "week_of": day(t.get("week_of")), "catchup": False,
    }


def make_alias(board_people):
    """ClickUp says 'Muhammad Mubashir', the board says 'Mubashir'. Count them as one person."""
    known = {p.lower(): p for p in board_people}

    def alias(n):
        low = n.lower()
        if low in known:
            return known[low]
        words = low.split()
        for k, p in known.items():
            if " " not in k and k in words:
                return p
        return n
    return alias


# ---------------------------------------------------------------- helpers

def monday_of(d):
    return d - dt.timedelta(days=d.weekday())


def fmt_day(d):
    return f"{d.strftime('%b')} {d.day}"


def esc(s):
    return html.escape(str(s), quote=True)


def in_range(d, start, end):
    return d is not None and start <= d <= end


def done_in(tasks, start, end):
    return [t for t in tasks if t["bucket"] == "done" and not t["catchup"] and in_range(t["done_day"], start, end)]


def catchup_note(tasks, start, end):
    days = {}
    for t in tasks:
        if t["catchup"] and in_range(t["done_day"], start, end):
            days.setdefault(t["done_day"], []).append(t)
    out = []
    for d, ts in sorted(days.items()):
        older = sum(1 for t in ts if t["created_day"] and t["created_day"] < d.replace(day=1))
        out.append(f"On {fmt_day(d)}, {len(ts)} ClickUp tasks were marked done in one go"
                   + (f" ({older} of them created before {d.strftime('%B')})" if older else "")
                   + ", so they are not counted as work done in these weeks.")
    return " ".join(out)


def people_of(t):
    return t["people"] or ["Unassigned"]


# ---------------------------------------------------------------- page parts

CSS = """
:root{--bg:#0b1220;--panel:#121b2e;--panel2:#18233a;--line:#25324d;--ink:#e8eef8;--muted:#93a3bd;
--green:#34d399;--yellow:#fbbf24;--red:#f87171;--blue:#60a5fa;--violet:#a78bfa;color-scheme:dark}
@media (prefers-color-scheme: light){:root{--bg:#f3f5f9;--panel:#ffffff;--panel2:#f7f9fc;--line:#d9e0eb;
--ink:#0f1a2b;--muted:#54627a;--green:#0f8a5f;--yellow:#a26a00;--red:#c0392b;--blue:#2563eb;--violet:#6d4fd8;color-scheme:light}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,"Segoe UI",Roboto,sans-serif}
.wrap{max-width:1000px;margin:0 auto;padding:22px 16px 60px;display:flex;flex-direction:column;gap:22px}
h1{font-size:24px;margin:0;line-height:1.2}h2{font-size:17px;margin:0 0 10px}
.sub{color:var(--muted);font-size:13px;margin-top:6px}.live{color:var(--green);font-weight:600}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px;min-width:0}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px 14px}
.kpi b{display:block;font-size:26px;line-height:1.1;font-variant-numeric:tabular-nums}.kpi span{color:var(--muted);font-size:12.5px}
.g{color:var(--green)}.y{color:var(--yellow)}.r{color:var(--red)}.b{color:var(--blue)}.v{color:var(--violet)}
.sprints{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}
.bar{height:8px;background:var(--panel2);border-radius:99px;overflow:hidden;margin:10px 0 6px}.bar i{display:block;height:100%;background:var(--green)}
.meta{display:flex;justify-content:space-between;color:var(--muted);font-size:12.5px;gap:8px;flex-wrap:wrap}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}.chip{font-size:12px;padding:2px 8px;border-radius:99px;background:var(--panel2);border:1px solid var(--line)}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13.5px;font-variant-numeric:tabular-nums}
th,td{padding:7px 8px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}th:first-child,td:first-child{text-align:left}
th{color:var(--muted);font-weight:600;font-size:12px}
ul.items{margin:0;padding-left:18px}ul.items li{margin:3px 0}.who{color:var(--muted);font-size:12.5px}
.prod{font-weight:600;margin:12px 0 4px}.note{color:var(--muted);font-size:12.5px}
th,td:first-child{white-space:normal}th{vertical-align:bottom}@media (max-width:480px){th,td{padding:6px 5px}}
"""


def page(title, subtitle, body, generated, sources, note_extra):
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="report-generated" content="{generated.isoformat()}">
<title>{esc(title)}</title><style>{CSS}</style></head>
<body><div class="wrap">
<header><h1>{esc(title)}</h1>
<div class="sub">{subtitle} · <span class="live">Updated {generated.strftime('%d %b %Y, %H:%M')} UTC</span> from {sources}</div></header>
{body}
<p class="note">Built automatically three times a day. {note_extra}Weeks run Monday to Sunday, Cancun time. Not started = approved on the Team board, or still to do in ClickUp. Paused tasks are counted but left out of open work. Task names are shown only for finished, in-progress, waiting and blocked work; private items are counted but not named. If this date is more than a day old, the update has failed and Mariam gets a Slack alert.</p>
</div></body></html>
"""


def kpi_row(items):
    return '<div class="kpis">' + "".join(
        f'<div class="kpi"><b class="{c}">{v}</b><span>{esc(l)}</span></div>' for v, l, c in items) + "</div>"


def week_card(week, tasks, open_now, today, use_clickup):
    end = week + dt.timedelta(days=6)
    current = week <= today <= end
    done = done_in(tasks, week, end)
    new = [t for t in tasks if in_range(t["created_day"], week, end)]
    chips = [f'<span class="chip g">{len(done)} done</span>', f'<span class="chip b">{len(new)} new</span>']
    if use_clickup:
        board_done = sum(1 for t in done if t["src"] == "Team board")
        chips.append(f'<span class="chip">{board_done} on Team board · {len(done) - board_done} in ClickUp</span>')
    if current:
        planned = [t for t in open_now if t["src"] == "Team board" and t["week_of"] == week]
        total = len(done) + len(planned)
        pct = round(100 * len(done) / total) if total else 0
        bar = (f'<div class="bar"><i style="width:{pct}%"></i></div>'
               f'<div class="meta"><span>{len(planned)} still open for this week</span><span class="g">{pct}% of this week done so far</span></div>')
        state = "This week"
    else:
        bar = ""
        state = "Closed"
    return (f'<div class="panel"><h2>Week of {fmt_day(week)} <span class="note">{fmt_day(week)} to {fmt_day(end)} · {state}</span></h2>'
            f'{bar}<div class="chips">{"".join(chips)}</div></div>')


def product_table(done, open_now, paused=()):
    rows = {}
    for t in done + open_now + list(paused):
        r = rows.setdefault(t["product"], {"done": 0, "active": 0, "waiting": 0, "todo": 0, "blocked": 0, "hold": 0, "paused": 0})
        r[t["bucket"]] += 1
    order = sorted(rows.items(), key=lambda kv: -sum(v for k, v in kv[1].items() if k != "paused"))
    body = "".join(
        f"<tr><td>{esc(p)}</td><td class='g'>{r['done']}</td><td class='y'>{r['active']}</td><td class='v'>{r['waiting']}</td>"
        f"<td>{r['todo']}</td><td class='r'>{r['blocked'] + r['hold']}</td><td class='b'>{r['paused']}</td></tr>" for p, r in order)
    if not body:
        return '<div class="panel"><h2>By product</h2><p class="note">Nothing yet.</p></div>'
    return ('<div class="panel"><h2>By product</h2><div class="scroll"><table><tr><th>Product</th><th>Done</th>'
            '<th>Doing</th><th>Waiting for Matt</th><th>Not started</th><th>Blocked</th><th>Paused</th></tr>'
            + body + "</table></div></div>")


def people_table(done, open_now):
    rows = {}
    for t in done + open_now:
        for p in people_of(t):
            r = rows.setdefault(p, {"done": 0, "open": 0})
            r["done" if t["bucket"] == "done" else "open"] += 1
    order = sorted(rows.items(), key=lambda kv: (-kv[1]["done"], -kv[1]["open"]))
    body = "".join(f"<tr><td>{esc(p)}</td><td class='g'>{r['done']}</td><td>{r['open']}</td></tr>" for p, r in order)
    return ('<div class="panel"><h2>By person</h2><div class="scroll"><table><tr><th>Person</th><th>Done</th>'
            '<th>Still open</th></tr>' + body + "</table></div></div>")


def item_list(title, tasks, limit_per_product=12, dated=False):
    groups, hidden = {}, 0
    for t in tasks:
        if t["private"]:
            hidden += 1
            continue
        groups.setdefault(t["product"], []).append(t)
    if not groups and not hidden:
        return f'<div class="panel"><h2>{esc(title)}</h2><p class="note">None.</p></div>'
    out = [f'<div class="panel"><h2>{esc(title)}</h2>']
    for prod_name, items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        if dated:
            items = sorted(items, key=lambda t: t["done_day"] or dt.date.min, reverse=True)
        out.append(f'<div class="prod">{esc(prod_name)} <span class="note">({len(items)})</span></div><ul class="items">')
        for t in items[:limit_per_product]:
            bits = [", ".join(t["people"])] if t["people"] else []
            if dated and t["done_day"]:
                bits.append(fmt_day(t["done_day"]))
            out.append(f'<li>{esc(t["name"])}' + (f' <span class="who">· {esc(" · ".join(bits))}</span>' if bits else "") + "</li>")
        if len(items) > limit_per_product:
            out.append(f'<li class="note">and {len(items) - limit_per_product} more</li>')
        out.append("</ul>")
    if hidden:
        out.append(f'<p class="note">{hidden} more counted but not named here: admin, untagged or private items.</p>')
    out.append("</div>")
    return "".join(out)


SLACK_STATUS = [("done", "✓ Done", "g"), ("doing", "● Doing", "y"), ("blocked", "■ Blocked", "r"), ("planned", "→ Planned", "b")]


def slack_section(slack, start, end, title):
    if slack is None:
        return ""
    items = [i for i in slack.get("items", []) if start.isoformat() <= i["date"] <= end.isoformat()]
    hidden = [i for i in items if i.get("private") or PRIVATE_WORDS.search(i["item"])]
    shown = [i for i in items if i not in hidden]
    cap = ('<p class="note">Read once a day from the team work channels and turned into short work items by Claude. '
           'Shown next to the numbers above, not added to them, because the same work often also sits on the Team board. '
           'Tap ↗ to open the message in Slack.' + (f' Slack last read {esc(slack.get("updated", "")[:16].replace("T", " "))} UTC.' if slack.get("updated") else "") + '</p>')
    if not items:
        return f'<div class="panel"><h2>{esc(title)}</h2><p class="note">Nothing picked up from Slack in these days yet.</p>{cap}</div>'
    counts = {k: sum(1 for i in items if i["status"] == k) for k, _, _ in SLACK_STATUS}
    out = [f'<div class="panel"><h2>{esc(title)}</h2><div class="chips">' + "".join(
        f'<span class="chip {c}">{counts[k]} {label.split(" ", 1)[1].lower()}</span>' for k, label, c in SLACK_STATUS) + "</div>"]
    by_prod = {}
    for i in shown:
        by_prod.setdefault(i["product"], []).append(i)
    order = {k: n for n, (k, _, _) in enumerate(SLACK_STATUS)}
    for prod_name, its in sorted(by_prod.items(), key=lambda kv: -len(kv[1])):
        out.append(f'<div class="prod">{esc(prod_name)} <span class="note">({len(its)})</span></div><ul class="items">')
        for i in sorted(its, key=lambda i: (order.get(i["status"], 9), i["date"]))[:15]:
            mark = dict((k, (l.split(" ")[0], c)) for k, l, c in SLACK_STATUS).get(i["status"], ("·", ""))
            d = dt.date.fromisoformat(i["date"])
            out.append(f'<li><span class="{mark[1]}">{mark[0]}</span> {esc(i["item"])} <span class="who">· {esc(i["person"])} · '
                       f'{fmt_day(d)}</span> <a href="{esc(i["link"])}" target="_blank" rel="noopener">↗</a></li>')
        if len(its) > 15:
            out.append(f'<li class="note">and {len(its) - 15} more</li>')
        out.append("</ul>")
    if hidden:
        out.append(f'<p class="note">{len(hidden)} more counted but not named here: private items.</p>')
    out.append(cap + "</div>")
    return "".join(out)


def master_board(done, open_now):
    """One card per product: what finished recently (dated), what is in motion, what is next."""
    by_prod = {}
    for t in done + open_now:
        by_prod.setdefault(t["product"], []).append(t)
    cards = []
    order = sorted((p for p in by_prod if p not in HIDE_GROUPS), key=lambda p: -len(by_prod[p]))
    for p in order:
        ts = [t for t in by_prod[p] if not t["private"]]
        fin = sorted((t for t in ts if t["bucket"] == "done"), key=lambda t: t["done_day"] or dt.date.min, reverse=True)[:5]
        now_ = [t for t in ts if t["bucket"] == "active"][:5]
        stuck = [t for t in ts if t["bucket"] in ("blocked", "hold")][:3]
        nxt = sorted((t for t in ts if t["bucket"] == "todo"), key=lambda t: (t["rank"], t["due"] or dt.date.max))[:4]

        def rows(items, label, cls, dated=False):
            if not items:
                return ""
            li = "".join(f"<li>{esc(t['name'])}" + (f" <span class='who'>· {fmt_day(t['done_day'])}</span>"
                         if dated and t["done_day"] else "") + "</li>" for t in items)
            return f'<div class="prod {cls}">{label}</div><ul class="items">{li}</ul>'

        body = (rows(fin, "✓ Finished recently", "g", dated=True) + rows(now_, "● Happening now", "y")
                + rows(stuck, "■ Blocked", "r") + rows(nxt, "→ Next up", "b"))
        if not body:
            body = '<p class="note">Nothing open or finished in these weeks.</p>'
        counts = {k: sum(1 for t in by_prod[p] if t["bucket"] == k) for k in ("done", "active", "waiting", "todo")}
        wait_chip = f'<span class="chip v">{counts["waiting"]} waiting for Matt</span>' if counts["waiting"] else ""
        cards.append(f'<div class="panel"><h2>{esc(p)}</h2><div class="chips"><span class="chip g">{counts["done"]} done</span>'
                     f'<span class="chip y">{counts["active"]} doing</span>{wait_chip}'
                     f'<span class="chip">{counts["todo"]} not started</span></div>{body}</div>')
    hidden = sum(len(by_prod[p]) for p in by_prod if p in HIDE_GROUPS)
    note = (f'<p class="note">{hidden} admin or untagged tasks are not shown here. Give tasks a product on the Team board '
            f'and they appear on the right card.</p>') if hidden else ""
    return '<div class="sprints">' + "".join(cards) + "</div>" + note


# ---------------------------------------------------------------- build

def build():
    now = dt.datetime.now(dt.timezone.utc)
    today = now.astimezone(TZ).date()
    this_week = monday_of(today)
    weeks2 = [this_week - dt.timedelta(days=7), this_week]
    weeksm = [this_week - dt.timedelta(days=7 * k) for k in (3, 2, 1, 0)]
    end = this_week + dt.timedelta(days=6)
    start2, startm = weeks2[0], weeksm[0]

    board = load_board()
    slack = load_slack()
    board_tasks = [from_board(t) for t in board["tasks"]]
    alias = make_alias({p for t in board_tasks for p in t["people"]})

    use_clickup = bool(KEY)
    cu_tasks, cu_left_out = [], 0
    if use_clickup:
        seen = set()
        for s in sprint_lists():
            s_end = local_day(s["end"])
            if s_end and s_end < startm:
                continue  # sprint ended before the month window
            for raw in list_tasks(s["id"]):
                if raw["id"] in seen:
                    continue
                seen.add(raw["id"])
                t = from_clickup(raw, alias)
                fresh = in_range(t["created_day"], startm, end)
                finished = t["bucket"] == "done" and in_range(t["done_day"], startm, end)
                if fresh or finished:
                    cu_tasks.append(t)
                elif t["bucket"] in OPEN:
                    cu_left_out += 1
        per = {}
        for t in cu_tasks:
            if t["bucket"] == "done" and t["done_day"]:
                for p in t["people"]:
                    per[(t["done_day"], p)] = per.get((t["done_day"], p), 0) + 1
        bulk = {k for k, n in per.items() if n >= BULK_CLOSES}
        for t in cu_tasks:
            t["catchup"] = t["bucket"] == "done" and any((t["done_day"], p) in bulk for p in t["people"])
        print(f"ClickUp: {len(cu_tasks)} tasks created or finished in the last four weeks, {cu_left_out} older open tasks "
              f"left out, {sum(t['catchup'] for t in cu_tasks)} catch-up closes not counted as done")

    tasks = board_tasks + cu_tasks
    open_now = [t for t in tasks if t["bucket"] in OPEN]
    paused = [t for t in tasks if t["bucket"] == "paused"]
    waiting = [t for t in open_now if t["bucket"] == "waiting"]
    parts = ["the Slack Team board"] + (["Slack chats"] if slack else []) + (["ClickUp"] if use_clickup else [])
    sources = ", ".join(parts[:-1]) + " and " + parts[-1] if len(parts) > 1 else parts[0]
    if use_clickup:
        note = ("Open work comes from the Slack Team board, plus ClickUp tasks created in the last four weeks. "
                "Finished work counts both: done on the Team board or closed in ClickUp inside these weeks. "
                + (f"{cu_left_out} older open ClickUp tasks are left out because they are no longer updated. " if cu_left_out else ""))
    else:
        note = "Task numbers come from the Slack Team board. "

    def who_count(done):
        return len({p for t in done + open_now for p in t["people"]})

    # ---------- 2-week report
    done2 = done_in(tasks, start2, end)
    new2 = [t for t in tasks if in_range(t["created_day"], start2, end)]
    blocked = [t for t in open_now if t["bucket"] in ("blocked", "hold")]
    span2 = f"Weeks of {fmt_day(weeks2[0])} and {fmt_day(weeks2[1])} · {fmt_day(start2)} to {fmt_day(end)}, {end.year}"
    body2 = "".join([
        kpi_row([
            (len(done2), "Done in these two weeks", "g"),
            (sum(1 for t in open_now if t["bucket"] == "active"), "Doing now", "y"),
            (len(waiting), "Waiting for Matt's approval", "v"),
            (sum(1 for t in open_now if t["bucket"] == "todo"), "Not started", ""),
            (len(blocked), "Blocked", "r"),
            (len(paused), "Paused", "b"),
            (len(new2), "New tasks added", "b"),
            (who_count(done2), "People with tasks", "v"),
        ]),
        '<div class="sprints">' + "".join(week_card(w, tasks, open_now, today, use_clickup) for w in weeks2) + "</div>",
        product_table(done2, open_now, paused),
        item_list("Waiting for Matt's approval", waiting),
        item_list("Finished in these two weeks", done2, dated=True),
        item_list("Blocked", blocked),
        slack_section(slack, start2, end, "From Slack chats, these two weeks"),
        people_table(done2, open_now),
    ])
    write("two-week-report.html", page("Guru Labs, 2-Week Sprint Report", esc(span2) + " · For Matt", body2, now, sources,
                                       note + with_space(catchup_note(tasks, start2, end))))

    # ---------- monthly overview
    donem = done_in(tasks, startm, end)
    newm = [t for t in tasks if in_range(t["created_day"], startm, end)]
    trend = ""
    for w in weeksm:
        we = w + dt.timedelta(days=6)
        d = done_in(tasks, w, we)
        b = sum(1 for t in d if t["src"] == "Team board")
        n = sum(1 for t in tasks if in_range(t["created_day"], w, we))
        cu_cell = f"<td>{len(d) - b}</td>" if use_clickup else ""
        cu_skip = sum(1 for t in tasks if t["catchup"] and in_range(t["done_day"], w, we))
        skip_note = f" <span class='note'>(+{cu_skip} catch-up, not counted)</span>" if cu_skip else ""
        trend += (f"<tr><td>Week of {fmt_day(w)} <span class='note'>{fmt_day(w)} to {fmt_day(we)}</span>{skip_note}</td>"
                  f"<td class='g'>{len(d)}</td><td>{b}</td>{cu_cell}<td class='b'>{n}</td></tr>")
    cu_head = "<th>In ClickUp</th>" if use_clickup else ""
    spanm = f"Weeks of {fmt_day(weeksm[0])} to {fmt_day(weeksm[-1])} · {fmt_day(startm)} to {fmt_day(end)}, {end.year}"
    bodym = "".join([
        kpi_row([
            (len(donem), "Done in these four weeks", "g"),
            (len(newm), "New tasks added", "b"),
            (sum(1 for t in open_now if t["bucket"] == "active"), "Doing now", "y"),
            (len(blocked), "Blocked now", "r"),
            (who_count(donem), "People with tasks", "v"),
        ]),
        '<div class="panel"><h2>Week by week</h2><div class="scroll"><table><tr><th>Week</th><th>Done</th>'
        f'<th>On Team board</th>{cu_head}<th>New tasks</th></tr>' + trend + "</table></div>"
        '<p class="note">The current week is still running.</p></div>',
        product_table(donem, open_now, paused),
        item_list("Finished in these four weeks", donem, limit_per_product=15, dated=True),
        slack_section(slack, startm, end, "From Slack chats, these four weeks"),
        people_table(donem, open_now),
    ])
    write("monthly-overview.html", page("Guru Labs, Monthly Overview", esc(spanm) + " · For the KPI review on the 15th",
                                        bodym, now, sources, note + with_space(catchup_note(tasks, startm, end))))

    # ---------- this-week live dashboard (file name kept: links and embeds point at it)
    donew = done_in(tasks, this_week, end)
    bodys = "".join([
        week_card(this_week, tasks, open_now, today, use_clickup),
        product_table(donew, open_now, paused),
        item_list("Waiting for Matt's approval", waiting),
        item_list("Being worked on now", [t for t in open_now if t["bucket"] == "active"]),
        item_list("Blocked", blocked),
        item_list("Finished this week", donew, dated=True),
        slack_section(slack, this_week, end, "From Slack chats, this week"),
        people_table(donew, open_now),
    ])
    write("sprint-38-dashboard.html", page("This Week Live Dashboard",
          esc(f"Week of {fmt_day(this_week)} · {fmt_day(this_week)} to {fmt_day(end)}") + " · What the team is doing right now",
          bodys, now, sources, note + with_space(catchup_note(tasks, this_week, end))))

    # ---------- Guru master board: per product, done recently / now / next
    write("miro-master-board.html", page("Guru Master Board",
          esc(spanm) + " · Every product: finished recently, happening now, next up",
          master_board(donem, open_now), now, sources, note + with_space(catchup_note(tasks, startm, end))))

    status = {
        "generated_at": now.isoformat(),
        "sources": {"slack_items": len(slack.get("items", [])) if slack else None, "team_board": len(board_tasks), "clickup": len(cu_tasks) if use_clickup else None,
                    "clickup_left_out": cu_left_out if use_clickup else None},
        "two_week": {"from": start2.isoformat(), "to": end.isoformat(), "done": len(done2), "open": len(open_now),
                     "waiting_for_matt": len(waiting), "paused": len(paused)},
        "monthly": {"from": startm.isoformat(), "to": end.isoformat(), "done": len(donem), "new": len(newm)},
    }
    write("reports-status.json", json.dumps(status, indent=2) + "\n")
    print(json.dumps(status))


def with_space(s):
    return s + " " if s else ""


def write(name, text):
    with open(os.path.join(OUT_DIR, name), "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


if __name__ == "__main__":
    build()
