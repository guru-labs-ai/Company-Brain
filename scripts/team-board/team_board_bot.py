"""Team board bot. Reads the Slack List "Team board (TEST)" and posts to #team-board.

Usage:  TEAM_BOARD_TOKEN=<bot token> python team_board_bot.py <job> [--dry]
Jobs:
  link     post the board link in the channel
  sync     Done tracking + repeating tasks (no message). The first sync of each week (Matt's
           time) also starts the new week: rolls tasks forward and counts carried over.
           Slack pings a task's Owner on every edit, so sync edits each row at most once.
  morning  sync, then the deadline post (nothing is posted on a quiet day)
  monday   sync, then the Monday post with the week's numbers and any task carried 3+ weeks
--today=YYYY-MM-DD acts as if it were that day (for testing).
  friday   sync, then the Friday digest: what moved on each project first (from the board and the
           Slack work items in slack-updates-data.json, summed up by Claude), the week in numbers after.
           Without ANTHROPIC_API_KEY, or if Claude fails, it posts a plain list of what got done instead.
  auto     what the schedule runs every 15 minutes: sync, then whichever post is due now
           (Mon 9:00 new week, Tue-Fri 9:00 deadlines, Fri 16:00 Friday digest, Matt's time).
           Each post goes out once; posted.json next to this file remembers which went out.
           --now=YYYY-MM-DDTHH:MM acts as if it were that moment (for testing).
  export   write team-timeline-data.json for Matt's timeline page (reads the board, changes nothing)
--dry prints the message instead of posting (sync still writes to the board unless --dry).
The token is never stored in this file.
"""
import json, os, sys, calendar, urllib.request
from datetime import datetime, timedelta, timezone, date

TOKEN = os.environ["TEAM_BOARD_TOKEN"]
LIST_ID = "F0CH74LRCTY"
CHANNEL = "C0CH3MMN469"
TEAM = "T071T4U984F"
BOARD_URL = f"https://standupeightx.slack.com/lists/{TEAM}/{LIST_ID}"

# Column IDs of the board (read from the board on 12 Nov 2026).
COL = {
    "task": "Col0CHB0ELRB3", "product": "Col0CHCQ8K3KN", "status": "Col0CGTMXUBL7",
    "type": "Col0CJ3EMFPRN", "urgent": "Col0CH8TJKG8J",
    "watchers": "Col0CH74M1686", "details": "Col0CH3QE4VLM", "repeats": "Col0CHCQ8N12Q",
    "done_on": "Col0CGTMY1LF9", "completed": "Col00", "due": "Col02",
    # Owner is a plain People column with 'Notify people' OFF (made 30 Nov 2026). Slack's built-in
    # owner field (Col01, now 'Old owner (not used)') pinged its person on every edit and has no off
    # switch. Anything still put there (e.g. by an old form) is moved into Owner by sync.
    "owner": "Col0CN13RRF4H", "old_owner": "Col01",  # Owner's key is Col0CN2TR9HEG, its id Col0CN13RRF4H
    "when": "Col0CHCUF0HM2", "carried": "Col0CJ3JTSE2U", "rolled": "Col0CH311HLHH",
    "reported": "Col0CHD395FRS", "created_by": "Col0CH96K4BMY", "week_of": "Col0CJ42KSM7S",
    "week": "Col0CH80Z445C", "hours": "Col0CJDN597AR",
    "approved": "Col0CS5EEES11",  # 'Approved hours' (number, 1 decimal), made 14 Dec 2026
}
# Matt's approval (his voice note in #mariam-matt, 12 Dec 2026; Mariam 14 Dec: build it). Nobody works
# on a new task until Matt has approved it and its hours, so he can pause or speed up the week himself.
# New tasks start at Status 'Waiting for Matt'. Matt types the hours he approves in 'Approved hours'
# and sync moves the task to To do (hours typed by anyone else are erased).
# Switched on 14 Dec 2026 (Mariam: 'make it all go live'). False = new tasks start at To do again.
APPROVAL_ON = True
WAITING = "OptZ2UGG20I"  # value of the Status option '✋ Waiting for Matt's approval' (made 14 Dec 2026, renamed + moved to the top the same day)
# 14 Dec 2026: the board's 'To do' status is now called 'Approved' (Mariam). Its value is still "to_do".
# '⏸ Paused' (Mariam, 14 Dec 2026): work stopped for now by decision, e.g. the company reset to January.
# Paused tasks get no reminders: they are left out of the daily lists, overdue, stuck, no owner and no
# estimate, and they are not carried over each week. The Monday and Friday posts only count them.
# Setting one back to To do or Doing brings it back into everything.
PAUSED = "Opt3E4JBB6T"
MATT = "U07212P3QNS"
MARIAM = "U0B8NJSJYQH"


def is_waiting(r):
    """Still waiting for Matt: status Waiting for Matt and no approved hours typed yet."""
    return bool(WAITING) and r["status"] == WAITING and not r["approved"]


def mariams_own(r):
    """Mariam's own tasks skip Matt's approval (Mariam, 15 Dec 2026: 'I don't need Matt's approval,
    everyone else does'). Her own = she is an owner and every other owner is Matt. A task with no owner
    yet is not hers, so a task she makes for someone else still waits for Matt."""
    owners = set(r["owner"])
    return MARIAM in owners and owners <= {MARIAM, MATT}


# The "Week" column holds readable headings like "9 - 13 Nov 2026" for the Timeline view.
# Slack does not let a bot add options to a column, so every week was created in advance
# (12 Nov 2026), one option per Monday from FIRST_WEEK to LAST_WEEK, value "wYYYYMMDD",
# plus "later" for the backlog. Before LAST_WEEK, add more weeks (newest first) the same way.
FIRST_WEEK = date(2026, 10, 26)
LAST_WEEK = date(2028, 9, 4)
STUCK_AFTER = 3  # weeks carried over before the Monday post lists a task as stuck
PRODUCT = {"ai_sponsor": "AI Sponsor", "qa_guru": "QA Guru", "drm": "DRM", "upwork_os": "Upwork OS",
           "rebuild": "Rebuild", "rekindle": "Rekindle", "founders": "Founders", "conscious_labs": "Conscious Labs",
           "operations": "Operations"}


def call(method, body):
    req = urllib.request.Request("https://slack.com/api/" + method, data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json; charset=utf-8"})
    r = json.load(urllib.request.urlopen(req, timeout=30))
    if not r.get("ok"):
        sys.exit(f"{method} failed: {r.get('error')} {r.get('response_metadata', '')}")
    return r


TODAY_OVERRIDE = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--today=")), None)
NOW_OVERRIDE = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--now=")), None)
CANCUN = timezone(timedelta(hours=-5))  # Matt's time zone: UTC-5 all year, no daylight saving
STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "posted.json")


def now_local():
    if NOW_OVERRIDE:
        return datetime.fromisoformat(NOW_OVERRIDE)
    return datetime.now(CANCUN).replace(tzinfo=None)


def today_local():
    if TODAY_OVERRIDE:  # for testing, e.g. --today=2026-11-16 to act as if it were that Monday
        return date.fromisoformat(TODAY_OVERRIDE)
    if NOW_OVERRIDE:
        return now_local().date()
    # Matt's time zone (his Slack profile, checked 12 Nov 2026). Cancun is UTC-5 all year, no daylight saving.
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Cancun")).date()
    except Exception:
        return (datetime.now(timezone.utc) - timedelta(hours=5)).date()


def rows():
    out, cursor = [], None
    while True:
        body = {"list_id": LIST_ID, "limit": 100}
        if cursor:
            body["cursor"] = cursor
        r = call("slackLists.items.list", body)
        for it in r.get("items", []):
            f = {x.get("key"): x for x in it.get("fields", [])}
            f.update({x.get("column_id"): x for x in it.get("fields", []) if x.get("column_id")})
            g = lambda k, t: (f.get(k) or {}).get(t)
            d = lambda k: (g(k, "date") or [None])[0]
            rt = lambda k: (f.get(k) or {}).get("rich_text") or (
                json.loads(f[k]["value"]) if k in f and isinstance(f[k].get("value"), str) and f[k]["value"].startswith("[") else None)
            out.append({
                "id": it["id"],
                "task": g("task", "text") or "",
                "task_rt": rt("task"),
                "details_rt": rt("details"),
                "status": (g("status", "select") or [""])[0],
                "product": (g("product", "select") or [""])[0],
                "type": (g("type", "select") or [""])[0],
                "repeats": (g("repeats", "select") or [""])[0],
                "owner": g(COL["owner"], "user") or g("todo_assignee", "user") or [],
                "old_owner": g("todo_assignee", "user") or [],
                "watchers": g("watchers", "user") or [],
                "created_by": g("created_by", "user") or [],
                "updated_by": it.get("updated_by") or "",
                "urgent": bool(g("urgent", "checkbox")),
                "completed": bool(g("todo_completed", "checkbox")),
                "due": date.fromisoformat(d("todo_due_date")) if d("todo_due_date") else None,
                "done_on": date.fromisoformat(d("done_on")) if d("done_on") else None,
                "when": (g("when", "select") or [""])[0],
                "carried": int((g("carried_over", "number") or [0])[0] or 0),
                "rolled": date.fromisoformat(d("rolled_over_on_(bot)")) if d("rolled_over_on_(bot)") else None,
                "reported": date.fromisoformat(d("in_friday_post_(bot)")) if d("in_friday_post_(bot)") else None,
                "week_of": date.fromisoformat(d("week_of")) if d("week_of") else None,
                "week": (g("week", "select") or [""])[0],
                "hours": (g("hours", "number") or [None])[0],
                "approved": (g(COL["approved"], "number") or [None])[0] if COL["approved"] else None,
                "created": datetime.fromtimestamp(int(it.get("date_created") or 0), timezone.utc),
            })
        cursor = (r.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            return out


def update(row_id, **cells):
    payload = []
    for k, v in cells.items():
        c = {"row_id": row_id, "column_id": COL[k]}
        c.update(v)
        payload.append(c)
    call("slackLists.items.update", {"list_id": LIST_ID, "cells": payload})


def add_months(d, n):
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def next_due(base, repeats):
    return {"weekly": base + timedelta(days=7), "biweekly": base + timedelta(days=14),
            "monthly": add_months(base, 1)}.get(repeats)


def week_end(d):
    return d + timedelta(days=6 - d.weekday())  # the Sunday of d's week


def when_for(due, t):
    """Which week a task belongs in, from its due date. No due date = this week."""
    if not due or due <= week_end(t):
        return "this_week"
    if due <= week_end(t) + timedelta(days=7):
        return "next_week"
    return "later"


def monday_of(d):
    return d - timedelta(days=d.weekday())


def week_of_for(done, done_on, when, t):
    """The Monday of the week a task belongs to, for the Timeline view.
    Done tasks stay in the week they were finished; open ones follow When; Later has no week."""
    if done:
        return monday_of(done_on or t)
    return {"this_week": monday_of(t), "next_week": monday_of(t) + timedelta(days=7)}.get(when)


def week_label_value(week_of):
    """The Week option for a Monday: 'wYYYYMMDD', 'later' for no week, None if outside the options."""
    if week_of is None:
        return "later"
    if FIRST_WEEK <= week_of <= LAST_WEEK:
        return "w" + week_of.strftime("%Y%m%d")
    return None


def sync(dry=False, state=None):
    """Keep Status and Completed in step, stamp Done on, fill an empty When, keep the Week heading
    right, roll repeating tasks forward, and on the first run of each week roll the week forward.

    Mariam, 30 Nov: no notifications for edits, new tasks or weekly moves. Owner and Watchers are
    silent columns now, and the bot still sends every change to a row in ONE edit, only when
    something actually changed, so each task's history stays short."""
    t = today_local()
    monday = monday_of(t)
    own_state = state is None
    if own_state:
        state = load_state()
    # The week rolls on the first run of a new week, in the same edit that moves the Week heading.
    # (Before 30 Nov the heading moved at midnight and the roll came at 9:00: two pings per task.)
    rolling = state.get("rolled", "") < monday.isoformat()
    log = []
    seen = []
    was_waiting = set(state.get("waiting", []))  # tasks that were Waiting for Matt at the last run
    for r in rows():
        seen.append(r)
        if not r["task"] and not r["owner"]:
            continue  # empty row someone is still filling in
        cells = {}
        done = r["status"] == "done"
        # Someone used Slack's old built-in owner field: move the person into Owner and empty the old one.
        if r["old_owner"]:
            log.append(f"old owner field -> Owner: {r['task']}")
            cells["owner"] = {"user": r["owner"][:1]}
            cells["old_owner"] = {"user": []}
            r["owner"] = r["owner"][:1]
        # Tasks from the form or "Add to list" arrive with no Status: start them at To do, or at
        # 'Waiting for Matt' once his approval is switched on.
        if not r["status"] and not r["completed"]:
            first = WAITING if (APPROVAL_ON and WAITING and not mariams_own(r)) else "to_do"
            log.append(f"Status empty -> {first}: {r['task']}")
            cells["status"] = {"select": [first]}
            r["status"] = first
        # A brand-new task whose maker picked a status themselves skipped Matt (Mariam's test, 14 Dec).
        # Any task the bot has not seen before goes to Waiting, unless Matt or the bot made it.
        # On the very first run there is no list of known tasks yet, so nothing moves.
        known = state.get("people")
        if (APPROVAL_ON and WAITING and known is not None and r["id"] not in known
                and r["status"] != WAITING and MATT not in r["created_by"] and BOT_USER not in r["created_by"]
                and not mariams_own(r)):
            log.append(f"new task set to {r['status'] or 'Completed'} by {r['updated_by'] or 'someone'} "
                       f"without Matt's approval -> Waiting: {r['task']}")
            cells["status"] = {"select": [WAITING]}
            if r["completed"]:
                cells["completed"] = {"checkbox": False}
            r["status"], r["completed"], done = WAITING, False, False
        # Only Matt lets a task out of 'Waiting for Matt' (Mariam, 14 Dec). Slack cannot lock Status,
        # so the bot remembers which tasks were waiting at its last run. If one has moved on (or got
        # ticked Completed) and Matt was not the last to edit it, it goes back to Waiting for Matt.
        # The bot's own move after Matt's approval is fine. Same catch as the hours: someone editing
        # the task after Matt moved it, before this run, sends it back too (fails safe).
        if (WAITING and r["id"] in was_waiting and r["updated_by"] not in (MATT, BOT_USER)
                and (r["status"] != WAITING or r["completed"]) and not mariams_own(r)):
            what = "ticked Completed" if r["status"] == WAITING else f"moved to {r['status'] or 'no status'}"
            log.append(f"{what} by {r['updated_by'] or 'someone'} without Matt's OK -> back to Waiting: {r['task']}")
            if r["status"] != WAITING:
                cells["status"] = {"select": [WAITING]}
            if r["completed"]:
                cells["completed"] = {"checkbox": False}
            r["status"], r["completed"], done = WAITING, False, False
        # Mariam's own task never waits for Matt (15 Dec). The board's Status column starts every new
        # row at Waiting, so her new tasks (and any of hers still waiting) move straight to Approved.
        if WAITING and r["status"] == WAITING and not r["approved"] and mariams_own(r):
            log.append(f"Mariam's own task, no approval needed -> Approved: {r['task']}")
            cells["status"] = {"select": ["to_do"]}
            r["status"] = "to_do"
        # Matt typed the hours he approves: the task can start. Only Matt may approve (Mariam, 14 Dec).
        # Slack cannot lock one column, but it keeps who last edited each task: if that is not Matt,
        # the hours are erased and the task keeps waiting. (If someone edits the task after Matt typed
        # and before this run, his hours are erased too: it fails safe and shows in his list again.)
        if WAITING and r["status"] == WAITING and r["approved"]:
            if r["updated_by"] == MATT:
                log.append(f"approved by Matt ({r['approved']} h) -> Approved: {r['task']}")
                cells["status"] = {"select": ["to_do"]}
                r["status"] = "to_do"
            else:
                log.append(f"Approved hours typed by {r['updated_by'] or 'someone'}, not Matt: erased, "
                           f"still waiting: {r['task']}")
                cells["approved"] = {"number": []}
                r["approved"] = None
        # Someone ticked Completed but left Status alone: treat it as Done.
        if r["completed"] and not done and not r["done_on"]:
            log.append(f"ticked -> Done: {r['task']}")
            cells["status"] = {"select": ["done"]}
            cells["done_on"] = {"date": [t.isoformat()]}
            done, r["done_on"] = True, t
        # Status moved back from Done: untick Completed and clear the date.
        elif r["completed"] and not done and r["done_on"]:
            log.append(f"reopened: {r['task']}")
            cells["completed"] = {"checkbox": False}
            cells["done_on"] = {"date": []}
            r["completed"], r["done_on"] = False, None
        # Status set to Done: tick Completed and stamp the date.
        if done and (not r["completed"] or not r["done_on"]):
            log.append(f"Done -> stamped {t}: {r['task']}")
            cells["completed"] = {"checkbox": True}
            if not r["done_on"]:
                cells["done_on"] = {"date": [t.isoformat()]}
            r["done_on"] = r["done_on"] or t
        # New week: unfinished This week tasks stay and count +1 carried over, Next week tasks move
        # to This week, Later tasks due this week move to This week. Each row rolls once a week (the
        # bot writes the date). Tasks added this week are skipped: their When already means this week.
        if (rolling and not done and r["status"] != PAUSED and r["task"] and r["when"]
                and not (r["rolled"] and r["rolled"] >= monday)
                and r["created"].astimezone(CANCUN).date() < monday):
            move = None
            if r["when"] == "this_week":
                cells["carried"] = {"number": [r["carried"] + 1]}
                r["carried"] += 1
                move = f"carried over ({r['carried']})"
            elif r["when"] == "next_week":
                move = "next week -> this week"
            elif r["when"] == "later" and r["due"] and r["due"] <= week_end(t):
                move = f"later -> this week (due {r['due']})"
            if move:
                if r["when"] != "this_week":
                    cells["when"] = {"select": ["this_week"]}
                    r["when"] = "this_week"
                cells["rolled"] = {"date": [t.isoformat()]}
                log.append(f"{move}: {r['task']}")
        # New task with no week picked: put it in a week from its due date (no date = this week).
        if not done and not r["when"]:
            w = when_for(r["due"], t)
            log.append(f"When empty -> {w}: {r['task']}")
            cells["when"] = {"select": [w]}
            r["when"] = w
        # A finished repeating task: add the next copy, and move the repeat onto it.
        if done and r["repeats"]:
            nd = next_due(r["due"] or r["done_on"] or t, r["repeats"])
            while nd and nd <= t:  # never create a copy that is already overdue
                nd = next_due(nd, r["repeats"])
            log.append(f"repeat -> new copy due {nd}: {r['task']}")
            if not dry:
                fields = [
                    {"column_id": COL["task"], "rich_text": r["task_rt"] or [{"type": "rich_text", "elements": [
                        {"type": "rich_text_section", "elements": [{"type": "text", "text": r["task"]}]}]}]},
                    {"column_id": COL["status"], "select": ["to_do"]},
                    {"column_id": COL["repeats"], "select": [r["repeats"]]},
                    {"column_id": COL["due"], "date": [nd.isoformat()]},
                    {"column_id": COL["when"], "select": [when_for(nd, t)]},
                ]
                wk = week_of_for(False, None, when_for(nd, t), t)
                if wk:
                    fields.append({"column_id": COL["week_of"], "date": [wk.isoformat()]})
                wv = week_label_value(wk)
                if wv:
                    fields.append({"column_id": COL["week"], "select": [wv]})
                for key, val in (("product", r["product"]), ("type", r["type"])):
                    if val:
                        fields.append({"column_id": COL[key], "select": [val]})
                for key, val in (("owner", r["owner"]), ("watchers", r["watchers"])):
                    if val:
                        fields.append({"column_id": COL[key], "user": val})
                if r["urgent"]:
                    fields.append({"column_id": COL["urgent"], "checkbox": True})
                if r["details_rt"]:
                    fields.append({"column_id": COL["details"], "rich_text": r["details_rt"]})
                call("slackLists.items.create", {"list_id": LIST_ID, "initial_fields": fields})
            cells["repeats"] = {"select": []}
        # Week of: keep it matching, so the Timeline view puts every task under the right week.
        want = week_of_for(done, r["done_on"], r["when"], t)
        if want != r["week_of"]:
            log.append(f"Week of -> {want or 'none (Later)'}: {r['task']}")
            cells["week_of"] = {"date": [want.isoformat()] if want else []}
        # Week: the readable heading ("9 - 13 Nov 2026") the Timeline view groups by.
        wv = week_label_value(want)
        if wv is None:
            log.append(f"Week {want} is outside the prepared weeks, skipped: {r['task']}")
        elif wv != r["week"]:
            log.append(f"Week heading -> {wv}: {r['task']}")
            cells["week"] = {"select": [wv]}
        # One edit per row, so the Owner gets at most one ping per run.
        if cells and not dry:
            update(r["id"], **cells)
    print("\n".join(log) or "sync: nothing to change")
    state["waiting"] = sorted(r["id"] for r in seen if WAITING and r["status"] == WAITING)
    if rolling and not dry:
        state["rolled"] = t.isoformat()
    announce_new_people(seen, state, dry)
    announce_paused(seen, state, dry)
    if own_state:
        save_state(state, dry)


BOT_USER = "U0CH3P9AW2Z"  # the Team Board bot itself
# 30 Nov: Slack's own "Notify when field changes" alert on Owner and Watchers was tried instead,
# because the bot only ran every few hours then. 14 Dec (Mariam): Slack's alert also pinged people
# about tasks they gave themselves, and it can't tell who made the change, so it was switched off and
# the bot's message is back on (the bot runs every 15 min now). Her rule: you only hear about a task
# when SOMEONE ELSE makes you its owner, plus the deadline, blocked, Monday and Friday posts.
# Watchers get no message any more. False = the bot keeps track of owners but posts nothing.
ANNOUNCE_PEOPLE = True


def announce_new_people(all_rows, state, dry):
    """The board's Owner column is silent (no Slack notifications), so the bot tells people itself,
    once, when someone else makes them owner of a task (Mariam, 30 Nov; 14 Dec: owners only, no
    watchers). Never for edits or weekly moves. Nobody is told about a task they put themselves on.
    A task can have several owners: only the person just added is tagged.
    posted.json remembers who was on each task; on the very first run it only remembers."""
    now = {r["id"]: {"o": sorted(r["owner"]), "w": sorted(r["watchers"])} for r in all_rows if r["task"]}
    known = state.get("people")
    lines = []
    if known is not None:
        for r in all_rows:
            if not r["task"] or r["status"] == "done":
                continue
            before = known.get(r["id"])
            if before is None and BOT_USER in r["created_by"]:
                continue  # the bot's own copy of a repeating task
            self_added = set(r["created_by"]) if before is None else {r["updated_by"]}
            link = f"<{BOARD_URL}?record_id={r['id']}|{r['task']}>"
            old_o = set(before["o"]) if before else set()
            # Matt's approval (14 Dec): nobody starts a task that is still waiting for him.
            note = "  (waiting for Matt's approval, don't start yet)" if WAITING and r["status"] == WAITING else ""
            for u in r["owner"]:
                if u not in old_o and u not in self_added:
                    lines.append(f"• <@{u}> is now the owner of {link}{note}")
    if lines and ANNOUNCE_PEOPLE:
        post(":wave: *New on the Team board*\n" + "\n".join(lines), dry)
    elif lines:
        print("would announce (turned off):\n" + "\n".join(lines))
    if not dry:
        state["people"] = now


# Paused tasks (Mariam, 14 Dec 2026): owners "get a notification that those tasks are paused, so they
# know they shouldn't work on those tasks anymore, at least for now". When someone else pauses a task,
# its owners are tagged once in #team-board, grouped per person. When it is set back to Approved, Doing
# or Blocked they are tagged again so they know it is back on. Nobody is told about a change they made
# themselves. posted.json remembers which tasks were paused at the last run; with no list yet every
# paused task counts as new (so the first run told everyone about the tasks paused on 14 Dec).
# False = the bot keeps track but posts nothing.
ANNOUNCE_PAUSED = True
BACK_ON = {"to_do": "Approved", "doing": "Doing", "blocked": "Blocked"}


def announce_paused(all_rows, state, dry):
    was = set(state.get("paused", []))
    now = {r["id"] for r in all_rows if r["task"] and r["status"] == PAUSED}
    stopped, back = {}, []
    for r in all_rows:
        if not r["task"]:
            continue
        tell = [u for u in r["owner"] if u != r["updated_by"]]
        link = f"<{BOARD_URL}?record_id={r['id']}|{r['task']}>"
        if r["id"] in now and r["id"] not in was:
            for u in tell:
                stopped.setdefault(u, []).append(link)
        elif r["id"] in was and r["id"] not in now and r["status"] in BACK_ON and tell:
            back.append(f"• {who(tell)}  {link}  (now {BACK_ON[r['status']]})")
    parts = []
    if stopped:
        parts.append(":double_vertical_bar: *Paused for now: please stop work on these*\n"
                     "The bot won't remind you about them. You'll get a message here when one is back on.\n"
                     + "\n".join(f"\n<@{u}>\n" + "\n".join(f"• {l}" for l in links) for u, links in stopped.items()))
    if back:
        parts.append(":arrow_forward: *Back on: no longer paused*\n" + "\n".join(back))
    if parts and ANNOUNCE_PAUSED:
        post("\n\n".join(parts), dry)
    elif parts:
        print("would announce (turned off):\n" + "\n\n".join(parts))
    if not dry:
        state["paused"] = sorted(now)


def who(users):
    return " ".join(f"<@{u}>" for u in users)


def line(r, extra=""):
    link = f"<{BOARD_URL}?record_id={r['id']}|{r['task']}>"
    prod = PRODUCT.get(r["product"], "")
    flag = ":zap: " if r["urgent"] else ""
    return f"• {flag}{who(r['owner']) or 'No owner yet'}  {link}" + (f"  ·  {prod}" if prod else "") + extra


def day(d):
    return d.strftime("%a ") + str(d.day) + d.strftime(" %b")


def post(text, dry):
    if dry:
        print(text)
    else:
        call("chat.postMessage", {"channel": CHANNEL, "text": text, "unfurl_links": False, "unfurl_media": False})
        print("posted")


def plain(rt):
    """Rich text from a list cell -> plain text."""
    out = []

    def walk(e):
        if isinstance(e, dict):
            if e.get("type") == "text":
                out.append(e.get("text", ""))
            elif e.get("type") == "link":
                out.append(e.get("text") or e.get("url", ""))
            for v in e.values():
                if isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(e, list):
            for v in e:
                walk(v)
    walk(rt or [])
    return " ".join("".join(out).split())


def blocked_reason(r):
    """Why a task is blocked, from its Details: the sentence that says 'waiting on', else the first one."""
    text = plain(r["details_rt"])
    if not text:
        return "no reason written in Details yet"
    sentences, cur = [], ""
    for ch in text:
        cur += ch
        if ch in ".?!" and len(cur.strip()) > 3:
            sentences.append(cur.strip())
            cur = ""
    if cur.strip():
        sentences.append(cur.strip())
    pick = next((s for s in sentences if "waiting on" in s.lower()), sentences[0])
    return pick if len(pick) <= 160 else pick[:157].rstrip() + "..."


def morning(dry, monday=False, state=None):
    t = today_local()
    own_state = state is None
    if own_state:
        state = load_state()
    open_rows = [r for r in rows() if r["status"] != "done" and r["task"]]
    # Blocked: each task is posted ONCE, when it becomes blocked, with the reason from its Details
    # (Mariam, 30 Nov: the same blocked tasks every day with no reason meant nothing). It is posted
    # again only if it gets unblocked and later blocked again. The Friday post counts all blocked.
    now_blocked = {r["id"] for r in open_rows if r["status"] == "blocked"}
    seen_blocked = set(state.get("blocked_seen", []))
    blocked = [r for r in open_rows if r["id"] in now_blocked - seen_blocked]

    def remember_blocked():  # only after the post went out (or there was nothing to post)
        if not dry:
            state["blocked_seen"] = sorted(now_blocked & (seen_blocked | {r["id"] for r in blocked}))
            if own_state:
                save_state(state, dry)
    # Waiting for Matt's OK: listed every day, with Matt tagged, until he approves (Mariam, 14 Dec:
    # "remind matt too"). These tasks are left out of the deadline lists: nobody can start them yet.
    waiting = [r for r in open_rows if is_waiting(r)]
    open_rows = [r for r in open_rows if not is_waiting(r)]
    # Paused (14 Dec): no reminders at all, only a count in the Monday post.
    paused = [r for r in open_rows if r["status"] == PAUSED]
    open_rows = [r for r in open_rows if r["status"] != PAUSED]
    rest = [r for r in open_rows if r["status"] != "blocked" and r["due"]]
    overdue = sorted([r for r in rest if r["due"] < t], key=lambda r: r["due"])
    today = [r for r in rest if r["due"] == t]
    tomorrow = [r for r in rest if r["due"] == t + timedelta(days=1)]
    # The full week's list only goes in the Monday post, so the daily post stays short.
    later_this_week = sorted([r for r in rest if t + timedelta(days=1) < r["due"] <= week_end(t)],
                             key=lambda r: r["due"]) if monday else []
    # Blocked tasks are listed once, under Blocked, never again under stuck.
    long_carried = [r for r in open_rows if r["status"] != "blocked" and r["carried"] >= STUCK_AFTER] if monday else []
    stuck = sorted([r for r in long_carried if r["due"]], key=lambda r: -r["carried"])
    no_date = sorted([r for r in long_carried if not r["due"]], key=lambda r: -r["carried"])
    # Tasks added from a message or the form with nobody on them would otherwise sit unseen.
    no_owner = [r for r in open_rows if not r["owner"]]
    # Monday only: who still has tasks with no hours estimate (Mariam, 23 Nov). A count per person,
    # not the full list, so the post stays short as the team grows.
    no_estimate = {}
    if monday:
        for r in open_rows:
            if not r["hours"]:
                for u in (r["owner"] or ["nobody"]):
                    no_estimate[u] = no_estimate.get(u, 0) + 1
    if not (waiting or blocked or overdue or today or tomorrow or later_this_week or stuck or no_date or no_owner or no_estimate):
        print("nothing due, no post")
        remember_blocked()
        return
    parts = [f"*{'New week' if monday else 'Deadlines'}, {day(t)}*"]
    if monday:
        this_week = [r for r in open_rows if r["when"] == "this_week"]
        carried = [r for r in this_week if r["carried"] > 0]
        parts.append(f"{len(this_week)} open tasks this week, {len(carried)} carried over from last week."
                     + (f" :double_vertical_bar: {len(paused)} paused (no reminders)." if paused else ""))
    if waiting:
        hrs = lambda r: f"  ({r['hours']:g} h estimated)" if r["hours"] else "  (no estimate yet)"
        parts.append(f"\n:raised_hand: *Waiting for <@{MATT}>'s approval* (nobody starts these yet). "
                     "To approve one, type the hours you approve in its *Approved hours* column.\n"
                     + "\n".join(line(r, hrs(r)) for r in waiting))
    if overdue:
        parts.append("\n:red_circle: *Overdue*\n" + "\n".join(line(r, f"  (was due {day(r['due'])})") for r in overdue))
    if blocked:
        parts.append("\n:no_entry: *Blocked* (can't move until someone else acts)\n" + "\n".join(
            line(r, f"\n      {blocked_reason(r)}") for r in blocked))
    if today:
        parts.append("\n:large_yellow_circle: *Due today*\n" + "\n".join(line(r) for r in today))
    if tomorrow:
        parts.append("\n:white_circle: *Due tomorrow*\n" + "\n".join(line(r) for r in tomorrow))
    if later_this_week:
        parts.append("\n:spiral_calendar_pad: *Due later this week*\n" + "\n".join(
            line(r, f"  ({day(r['due'])})") for r in later_this_week))
    if stuck:
        parts.append(f"\n:hourglass: *Carried over {STUCK_AFTER}+ weeks*\n" + "\n".join(
            line(r, f"  ({r['carried']} weeks)") for r in stuck))
    if no_date:
        parts.append(f"\n:thinking_face: *No due date, carried {STUCK_AFTER}+ weeks:* split it into smaller tasks, give it a date, or move it to Later?\n"
                     + "\n".join(line(r, f"  ({r['carried']} weeks)") for r in no_date))
    if no_owner:
        parts.append("\n:bust_in_silhouette: *No owner yet*\n" + "\n".join(
            f"• <{BOARD_URL}?record_id={r['id']}|{r['task']}>" + (f"  ·  {PRODUCT[r['product']]}" if r["product"] in PRODUCT else "")
            for r in no_owner))
    if no_estimate:
        parts.append("\n:stopwatch: *No hours estimate yet:* please add one in the Hours column\n" + "\n".join(
            f"• {'No owner' if u == 'nobody' else who([u])}: {n} task{'s' if n != 1 else ''}"
            for u, n in sorted(no_estimate.items(), key=lambda x: -x[1])))
    if monday and t >= LAST_WEEK - timedelta(weeks=8):
        parts.append(f"\n:warning: The board's prepared weeks run out after the week of {day(LAST_WEEK)}. "
                     "Ask Claude to add the next batch of weeks to the Week column.")
    parts.append(f"\n<{BOARD_URL}|Open the Team board>")
    post("\n".join(parts), dry)
    remember_blocked()


# ---------------------------------------------------------------- Friday digest
# Mariam, 30 Nov 2026: the Friday post should say "what moved on projects first", high level;
# who did what and missing hours estimates come second. 23 Nov: no person-by-person list.
# The Slack items come from scripts/slack-updates/read_slack.py (it reads the team's work
# channels twice a day, plus Fri 15:07 so the digest has Friday's chat too).
SLACK_ITEMS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "slack-updates-data.json")
DASHBOARD_URL = "https://guru-labs-ai.github.io/Company-Brain/sprint-38-dashboard.html"
DIGEST_MODEL = "claude-opus-5-5"
DIGEST_SYSTEM = """You write the Friday digest for a small company's team channel in Slack. The founder reads it on his phone. It answers one question: what moved on each project this week.

You get this week's facts: tasks finished, in progress and blocked on the team board, and work items read from the team's Slack chats.

- headline: one sentence on the week as a whole.
- projects: one entry per project where something real happened, the project with the most movement first.
  - project: the project name as given in the facts.
  - moved: one or two short sentences on what moved forward (finished, shipped, decided, clearly progressed). Outcomes, not activity.
  - waiting: one short sentence on what is stuck and who or what it waits on, or an empty string if nothing is.

Plain everyday English, no jargon, no hype, no emoji. Use a first name only where it helps say who moved something; never list who did what person by person. Use only the facts given, and say a thing once when the board and Slack both mention it. Leave out projects with nothing real."""
DIGEST_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string"},
        "projects": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"project": {"type": "string"}, "moved": {"type": "string"},
                               "waiting": {"type": "string"}},
                "required": ["project", "moved", "waiting"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["headline", "projects"],
    "additionalProperties": False,
}


def slack_items(since):
    """Work items read from the team's Slack chats on or after `since`. Private ones are left out."""
    try:
        with open(SLACK_ITEMS, encoding="utf-8") as f:
            items = json.load(f).get("items", [])
    except (OSError, ValueError):
        print("no Slack items file, digest uses the board only")
        return []
    return [i for i in items if i.get("date", "") >= since.isoformat() and not i.get("private")]


def esc(s):
    """Text for a Slack message: &, < and > would otherwise be read as links or mentions."""
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def digest_facts(done, open_rows, items):
    prod = lambda r: PRODUCT.get(r["product"]) or "No project set"
    out = ["Team board, finished this week:"]
    out += [f"- [{prod(r)}] {r['task']} (owner: {', '.join(names(r['owner'])) or 'nobody'})" for r in done] or ["- none"]
    out.append("\nTeam board, in progress now:")
    out += [f"- [{prod(r)}] {r['task']}" for r in open_rows if r["status"] == "doing"][:60] or ["- none"]
    out.append("\nTeam board, blocked now:")
    out += [f"- [{prod(r)}] {r['task']}: {blocked_reason(r)}" for r in open_rows if r["status"] == "blocked"] or ["- none"]
    out.append("\nWork mentioned in the team's Slack chats this week (status: work item, person, date):")
    out += [f"- [{i['product']}] {i['status']}: {i['item']} ({i['person']}, {i['date']})" for i in items][:150] or ["- none"]
    return "\n".join(out)


def claude_digest(facts):
    """One Claude call; returns {"headline", "projects"} or raises."""
    import anthropic  # installed by the workflow only on runs that may send the Friday post

    client = anthropic.Anthropic()  # ANTHROPIC_API_KEY from the environment
    resp = client.beta.messages.create(
        model=DIGEST_MODEL,
        max_tokens=8000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        system=DIGEST_SYSTEM,
        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": DIGEST_SCHEMA}},
        messages=[{"role": "user", "content": facts}],
    )
    if resp.stop_reason in ("refusal", "max_tokens"):
        raise RuntimeError(f"Claude stopped: {resp.stop_reason}")
    u = resp.usage
    print(f"Claude digest ({resp.model}): {u.input_tokens} in, {u.output_tokens} out, "
          f"about ${u.input_tokens * 4e-6 + u.output_tokens * 20e-6:.4f}")
    return json.loads(next(b.text for b in resp.content if b.type == "text"))


def plain_digest(done, items):
    """If Claude is not available: what got done, per project, a few each."""
    by = {}
    for r in done:
        by.setdefault(PRODUCT.get(r["product"]) or "No project set", []).append(r["task"])
    for i in items:
        if i["status"] == "done":
            by.setdefault(i["product"], []).append(i["item"])
    lines = []
    for p, things in sorted(by.items(), key=lambda x: -len(x[1])):
        more = f" and {len(things) - 4} more" if len(things) > 4 else ""
        lines.append(f"*{esc(p)}*: {esc('; '.join(things[:4]))}{more}")
    return lines


def friday(dry, state):
    """Friday digest: what moved on each project first, then the week in numbers.
    No person-by-person list (Mariam, 23 Nov: too much as the team grows)."""
    t = today_local()
    all_rows = [r for r in rows() if r["task"]]
    # Every Done task not counted yet, so a task finished after last Friday's post is never lost.
    # Which tasks were counted lives in posted.json, not on the board: writing it on each task
    # pinged every owner on Fridays (Mariam, 30 Nov). The old 'In Friday post (bot)' dates still count.
    reported = set(state.get("reported", []))
    done = [r for r in all_rows if r["status"] == "done" and r["done_on"] and not r["reported"]
            and r["id"] not in reported and r["done_on"] <= t]
    open_rows = [r for r in all_rows if r["status"] != "done"]
    doing = sum(1 for r in open_rows if r["status"] == "doing")
    blocked = sum(1 for r in open_rows if r["status"] == "blocked")
    waiting = sum(1 for r in open_rows if is_waiting(r))
    paused = sum(1 for r in open_rows if r["status"] == PAUSED)
    to_do = len(open_rows) - doing - blocked - waiting - paused
    monday = t - timedelta(days=t.weekday())
    added = sum(1 for r in all_rows if r["created"].astimezone(CANCUN).date() >= monday)
    no_hours = sum(1 for r in open_rows if not r["hours"] and r["status"] != PAUSED)
    # Slack items since the day after last Friday's digest (so the weekend is not lost), else this Monday.
    last = state.get("friday")
    since = date.fromisoformat(last) + timedelta(days=1) if last and last < t.isoformat() else monday
    items = slack_items(since)

    parts = [f"*Friday digest, {day(t)}*"]
    if not done and not items:
        parts.append("A quiet week: nothing finished on the board or mentioned in the Slack work channels.")
    else:
        d = None
        if os.environ.get("ANTHROPIC_API_KEY"):
            try:
                d = claude_digest(digest_facts(done, open_rows, items))
            except Exception as e:  # the post still goes out, as a plain list
                print(f"Claude digest failed ({type(e).__name__}: {e}); posting the plain list")
        if d and d.get("projects"):
            parts.append(esc(d["headline"]))
            for p in d["projects"]:
                parts.append(f"\n*{esc(p['project'])}*\n{esc(p['moved'])}"
                             + (f"\n:no_entry: {esc(p['waiting'])}" if p["waiting"].strip() else ""))
        else:
            parts.append("What got done this week, by project:")
            parts += plain_digest(done, items)
    parts.append(f"\n*Week in numbers:* :white_check_mark: {len(done)} done  ·  :hammer_and_wrench: {doing} in progress  ·  "
                 f":no_entry: {blocked} blocked  ·  "
                 + (f":raised_hand: {waiting} waiting for Matt's approval  ·  " if waiting else "")
                 + f":spiral_note_pad: {to_do} approved, not started  ·  "
                 + (f":double_vertical_bar: {paused} paused  ·  " if paused else "")
                 + f"{added} new task{'s' if added != 1 else ''} added")
    if no_hours:
        parts.append(f":stopwatch: {no_hours} open task{'s' if no_hours != 1 else ''} still "
                     f"{'have' if no_hours != 1 else 'has'} no hours estimate.")
    parts.append(f"<{BOARD_URL}|Open the Team board>  ·  <{DASHBOARD_URL}|This week's dashboard>")
    post("\n".join(parts), dry)
    if not dry:  # mark them counted only after the post went out; forget tasks no longer on the board
        on_board = {r["id"] for r in all_rows}
        state["reported"] = sorted((reported & on_board) | {r["id"] for r in done})


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state, dry):
    if dry:
        return
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, sort_keys=True)


BOT_CHECK_LATE = timedelta(hours=2)  # Bot check runs every 30 minutes; 2 hours = 4 missed runs


def watch_the_watchdog(state, dry):
    """Bot check (bot-check.yml) messages Mariam when one of our bots misses its job, but nothing told
    anyone if Bot check itself stopped or could not reach her (Mariam, 14 Dec: "it should just work,
    and if it doesn't there should be an alert"). So every run of this bot looks at Bot check's runs:
    if it has not run for 2 hours, or its last run failed (it fails when Slack refuses its message),
    this bot tells Mariam privately. This bot is its own Slack app, so one broken token cannot silence
    both. At most once a day. Never stops the board work: any error here is printed and skipped."""
    gh, repo = os.environ.get("GH_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not gh or not repo:
        print("watchdog check skipped (not running on GitHub)")
        return
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/actions/workflows/bot-check.yml/runs?per_page=5",
            headers={"Authorization": "Bearer " + gh, "Accept": "application/vnd.github+json"})
        runs = json.load(urllib.request.urlopen(req, timeout=30)).get("workflow_runs", [])
    except Exception as e:
        print(f"watchdog check skipped: GitHub could not be read ({e.__class__.__name__}: {e})")
        return
    now = datetime.now(timezone.utc)
    problem = None
    if not runs:
        problem = "has never run"
    else:
        gap = now - datetime.fromisoformat(runs[0]["created_at"].replace("Z", "+00:00"))
        last_done = next((r for r in runs if r["status"] == "completed"), None)
        if gap > BOT_CHECK_LATE:
            problem = f"has not run for {gap.total_seconds() / 3600:.0f} hours"
        elif last_done and last_done["conclusion"] in ("failure", "timed_out", "startup_failure"):
            problem = "failed on its last run, so it may not be able to message you"
    print("watchdog check:", problem or "Bot check is running")
    today = today_local().isoformat()
    if not problem or state.get("watchdog_told") == today:
        return
    link = f"https://github.com/{repo}/actions/workflows/bot-check.yml"
    text = (f":rotating_light: *Bot check {problem}.* Bot check is the job that messages you when one of our "
            f"bots misses its work, so until it runs again nobody hears about missed posts. <{link}|See its runs>\n"
            f"_From the Team Board bot, at most once a day._")
    if dry:
        print("would message Mariam:\n" + text)
        return
    try:
        def soft(method, body):
            r = urllib.request.Request("https://slack.com/api/" + method, data=json.dumps(body).encode(),
                headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json; charset=utf-8"})
            return json.load(urllib.request.urlopen(r, timeout=30))
        o = soft("conversations.open", {"users": MARIAM})
        r = soft("chat.postMessage", {"channel": o["channel"]["id"], "text": text, "unfurl_links": False}) if o.get("ok") else o
        print("watchdog warning sent to Mariam" if r.get("ok") else f"watchdog warning refused by Slack: {r.get('error')}")
        if r.get("ok"):
            state["watchdog_told"] = today
    except Exception as e:
        print(f"watchdog warning not sent ({e.__class__.__name__}: {e})")


def auto(dry):
    """Run by the schedule every 15 minutes. GitHub starts scheduled runs hours late or skips them,
    so instead of one run per post, every run checks whether a post is due and not yet sent.
    Posts (Matt's time): Mon 9:00-17:00 new week, Tue-Fri 9:00-17:00 deadlines (skipped if the
    window passes, a deadline post in the evening is no use), Fri 16:00 to end of Sat the Friday digest."""
    now = now_local()
    t, wd = now.date(), now.weekday()
    state = load_state()
    sync(dry, state)  # on the first run of a new week this also rolls the week forward
    save_state(state, dry)
    watch_the_watchdog(state, dry)
    save_state(state, dry)
    if 9 <= now.hour < 17 and wd <= 4:
        key = "monday" if wd == 0 else "morning"
        if state.get(key) != t.isoformat():
            morning(dry, monday=(wd == 0), state=state)
            state[key] = t.isoformat()
            save_state(state, dry)
    if (wd == 4 and now.hour >= 16) or wd == 5:
        friday_date = (t - timedelta(days=wd - 4)).isoformat()
        if state.get("friday") != friday_date:
            friday(dry, state)
            state["friday"] = friday_date
            save_state(state, dry)


def names(user_ids, cache={}):
    """Slack user IDs -> display names, for the timeline page (it shows names, never IDs)."""
    out = []
    for u in user_ids:
        if u not in cache:
            q = "https://slack.com/api/users.info?user=" + u
            req = urllib.request.Request(q, headers={"Authorization": "Bearer " + TOKEN})
            r = json.load(urllib.request.urlopen(req, timeout=30))
            p = (r.get("user") or {}).get("profile") or {}
            cache[u] = (p.get("display_name") or r.get("user", {}).get("real_name") or "Someone") if r.get("ok") else "Someone"
        out.append(cache[u])
    return out


def export(path="team-timeline-data.json"):
    """Write the board as JSON for Matt's timeline page (team-timeline.html).
    Leaves out Details, Files and Watchers. Only rewrites the file when a task changed,
    so the page's 'updated' time is the last time something on the board moved."""
    t = today_local()
    local = lambda dt: (dt - timedelta(hours=5)).date()  # Cancun: UTC-5 all year
    iso = lambda d: d.isoformat() if d else None
    tasks = []
    for r in rows():
        if not r["task"]:
            continue
        tasks.append({
            "id": r["id"], "task": r["task"],
            "product": PRODUCT.get(r["product"], ""), "status": r["status"] or "to_do",
            "type": r["type"], "urgent": r["urgent"],
            "owner": names(r["owner"]),
            "created": iso(local(r["created"])), "due": iso(r["due"]), "done_on": iso(r["done_on"]),
            "week_of": iso(r["week_of"]), "when": r["when"], "carried": r["carried"], "hours": r["hours"],
            "approved": r["approved"],
        })
    tasks.sort(key=lambda x: (x["owner"][:1] or ["~"], x["due"] or "9999", x["task"]))
    try:
        old = json.load(open(path, encoding="utf-8"))
    except Exception:
        old = {}
    if old.get("tasks") == tasks:
        print("export: no change on the board, file left as it was")
        return
    data = {"updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "today": t.isoformat(),
            "board_url": BOARD_URL, "tasks": tasks}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print(f"export: wrote {len(tasks)} tasks to {path}")


if __name__ == "__main__":
    job, dry = sys.argv[1], "--dry" in sys.argv
    if job == "link":
        post(f":clipboard: Team board: <{BOARD_URL}|open it here>", dry)
    elif job == "sync":
        sync(dry)
    elif job == "morning":
        sync(dry)
        morning(dry)
    elif job == "monday":
        sync(dry)  # rolls the week forward if this week has not rolled yet
        morning(dry, monday=True)
    elif job == "friday":
        st = load_state()
        sync(dry, st)
        friday(dry, st)
        save_state(st, dry)
    elif job == "auto":
        auto(dry)
    elif job == "export":
        export()
    else:
        sys.exit("unknown job " + job)
