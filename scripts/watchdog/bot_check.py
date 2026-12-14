"""Bot check (Mariam, 10 Dec 2026): tells Mariam privately when one of our bots or scheduled jobs
did not do its job. Built after the Team Board bot went silent from 4 to 10 Dec without anyone
noticing. Started by its own schedule, and by the clock whenever that schedule was missed.

What it checks (times are Matt's, Cancun, UTC-5):
  1. Team board, from scripts/team-board/posted.json: by 10:00 on weekdays the Monday post (Mon)
     or the deadline post (Tue-Fri); by Fri 17:30 the Friday digest.
  2. The outside timer (cron-job.org) started the clock in the last hour. Until it is set up,
     a daily reminder that it is not running.
  3. With the timer running: every scheduled job ran at its last time (90 minutes' grace).
     (Without the timer GitHub starts jobs hours late, and point 2 already says why.)
  4. No job's latest run failed (each failed run is told once).
  5. The 2-week and monthly reports are under 30 hours old on both sites (was reports-watchdog.yml).

All problems go in ONE private message from the Team Updates bot, each at most once a day
(scripts/watchdog/told.json remembers). Nothing is posted in any channel.
Test: bot_check.py --dry prints instead of sending; --test sends even when all is well.
"""
import glob, importlib.util, json, os, re, sys, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))
_spec = importlib.util.spec_from_file_location("clock", os.path.join(ROOT, "scripts", "clock", "clock.py"))
clock = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(clock)  # its Cron reader, last_slot() and GitHub api(); needs GH_TOKEN + GITHUB_REPOSITORY

SLACK = os.environ.get("SLACK_UPDATES_TOKEN", "")  # the Team Updates bot (chat:write + im:write since 10 Dec)
MARIAM = "U0B8NJSJYQH"
CANCUN = timezone(timedelta(hours=-5))
TOLD = os.path.join(HERE, "told.json")
DRY, TEST = "--dry" in sys.argv, "--test" in sys.argv
NOW = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--now=")), None)  # UTC, for testing
GRACE = timedelta(minutes=90)
NOT_CHECKED = {"bot-check.yml", "clock.yml"}  # clock: covered by the timer check. This job can't report itself:
# the Team Board bot watches it instead (team_board_bot.watch_the_watchdog, 14 Dec 2026).
REPORTS = {"Company-Brain": "https://guru-labs-ai.github.io/Company-Brain/reports-status.json",
           "Clickup-live": "https://mariamgvv.github.io/Clickup-live/reports-status.json"}


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def ago(delta):
    h = delta.total_seconds() / 3600
    return f"{h * 60:.0f} minutes" if h < 1 else f"{h:.0f} hours" if h < 48 else f"{h / 24:.0f} days"


def local(t):
    return t.astimezone(CANCUN)


def team_board(now, out):
    try:
        with open(os.path.join(ROOT, "scripts", "team-board", "posted.json"), encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        out.append(("tb-record", "Team board: its record of sent posts (posted.json) could not be read."))
        return
    lt = local(now)
    t, wd, mins = lt.date(), lt.weekday(), lt.hour * 60 + lt.minute
    if wd <= 4 and mins >= 10 * 60:
        key, what = ("monday", "the Monday 'New week' post") if wd == 0 else ("morning", "today's deadline post")
        if st.get(key) != t.isoformat():
            out.append((f"tb-{key}", f"Team board: {what} has not gone out (due 9:00 Matt's time)."))
    if (wd == 4 and mins >= 17 * 60 + 30) or wd == 5:
        if st.get("friday") != (t - timedelta(days=wd - 4)).isoformat():
            out.append(("tb-friday", "Team board: the Friday digest has not gone out (due 16:00 Matt's time on Friday)."))


def timer(now, out):
    runs = clock.api("/actions/workflows/clock.yml/runs?event=workflow_dispatch&per_page=1")["workflow_runs"]
    if not runs:
        out.append(("timer-missing", "The 15-minute timer (cron-job.org) is not set up yet, so scheduled jobs "
                    "start hours late or not at all. This is what kept the Team board quiet from 4 to 10 Dec."))
        return False
    gap = now - ts(runs[0]["created_at"])
    if gap > timedelta(days=2):  # never really ran (the 30 Nov start was a test by hand) or long dead
        out.append(("timer-missing", "The 15-minute timer (cron-job.org) is not running: the clock was last started "
                    f"from outside {ago(gap)} ago. So scheduled jobs start hours late or not at all. "
                    "This is what kept the Team board quiet from 4 to 10 Dec."))
        return False
    if gap > timedelta(hours=1):
        out.append(("timer-stopped", f"The 15-minute timer has stopped: the clock was last started from outside "
                    f"{ago(gap)} ago. Check the job on cron-job.org (its GitHub key may have expired)."))
        return False
    return True


def jobs(now, out, timer_on):
    flows = {os.path.basename(w["path"]): w for w in clock.api("/actions/workflows?per_page=100")["workflows"]}
    for path in sorted(glob.glob(os.path.join(ROOT, ".github", "workflows", "*.yml"))):
        name = os.path.basename(path)
        w = flows.get(name)
        if name in NOT_CHECKED or not w or w["state"] != "active":
            continue
        label = w["name"]
        recent = [r for r in clock.api(f"/actions/workflows/{name}/runs?per_page=5")["workflow_runs"]
                  if r.get("conclusion") != "cancelled"]
        done = [r for r in recent if r["status"] == "completed"]
        if done and done[0]["conclusion"] == "failure":
            r = done[0]
            out.append((f"failed-{name}-{r['id']}", f"{label}: its last run failed "
                        f"({local(ts(r['created_at'])):%a %d %b %H:%M} Matt's time). <{r['html_url']}|See what went wrong>"))
        if not timer_on:
            continue
        with open(path, encoding="utf-8") as f:
            crons = [clock.Cron(c) for c in re.findall(r"""^\s*-\s*cron:\s*["']([^"']+)["']""", f.read(), re.M)]
        slot = clock.last_slot(crons, now - GRACE) if crons else None
        if slot is None:
            continue
        since = urllib.parse.quote(">=" + slot.strftime("%Y-%m-%dT%H:%M:%SZ"))
        ran = [r for r in clock.api(f"/actions/workflows/{name}/runs?created={since}&per_page=5")["workflow_runs"]
               if r.get("conclusion") != "cancelled"]
        if not ran:
            out.append((f"missed-{name}", f"{label}: did not run at its {local(slot):%a %H:%M} slot (Matt's time), "
                        "even with the timer running."))


def reports(now, out):
    for site, url in REPORTS.items():
        try:
            with urllib.request.urlopen(url + "?t=" + str(int(time.time())), timeout=30) as r:
                age = now - datetime.fromisoformat(json.load(r)["generated_at"])
            if age > timedelta(hours=30):
                out.append((f"reports-{site}", f"The 2-week and monthly reports on {site} were last updated {ago(age)} ago."))
        except Exception as e:
            out.append((f"reports-{site}", f"The reports status on {site} could not be read ({e.__class__.__name__})."))


def send(text):
    if DRY or not SLACK:
        print(("(dry run) " if DRY else "(no SLACK_UPDATES_TOKEN) ") + "would send to Mariam:\n" + text)
        return DRY
    def call(method, body):
        req = urllib.request.Request("https://slack.com/api/" + method, data=json.dumps(body).encode(),
            headers={"Authorization": "Bearer " + SLACK, "Content-Type": "application/json; charset=utf-8"})
        return json.load(urllib.request.urlopen(req, timeout=30))
    o = call("conversations.open", {"users": MARIAM})
    r = call("chat.postMessage", {"channel": o["channel"]["id"], "text": text, "unfurl_links": False}) if o.get("ok") else o
    print("sent" if r.get("ok") else f"Slack refused: {r.get('error')}")
    return bool(r.get("ok"))


def main():
    now = ts(NOW) if NOW else datetime.now(timezone.utc)
    out = []
    for name, check in (("Team board", lambda: team_board(now, out)), ("reports", lambda: reports(now, out))):
        try:
            check()
        except Exception as e:
            out.append((f"error-{name}", f"Bot check could not check the {name} ({e.__class__.__name__}: {e})."))
    try:
        jobs(now, out, timer(now, out))
    except Exception as e:
        out.append(("error-github", f"Bot check could not read the GitHub jobs ({e.__class__.__name__}: {e})."))
    for _, line in out:
        print("problem:", line)
    try:
        with open(TOLD, encoding="utf-8") as f:
            told = json.load(f)
    except (OSError, ValueError):
        told = {}
    today = local(now).date().isoformat()
    fresh = [(k, line) for k, line in out if told.get(k) != today and not (k.startswith("failed-") and k in told)]
    if not fresh and not TEST:
        print("nothing new to tell" if out else "all well")
        return
    lt = local(now)
    head = f":mag: *Bot check, {lt:%a} {lt.day} {lt:%b}, {lt:%H:%M} Matt's time*"
    body = "\n".join(f"• {line}" for _, line in fresh) if fresh else "Test message: everything checked is working, and these messages reach you."
    foot = "\nEach problem is told once a day until it is fixed." if fresh else ""
    if not send(f"{head}\n{body}{foot}"):
        # Fail the run on purpose: the Team Board bot watches this job and warns Mariam from its own
        # Slack app when its last run failed (team_board_bot.watch_the_watchdog, 14 Dec 2026).
        sys.exit("Mariam was NOT told: Slack refused the message (or SLACK_UPDATES_TOKEN is missing).")
    if not DRY:
        keep = {k: v for k, v in told.items() if v >= (local(now).date() - timedelta(days=14)).isoformat()}
        keep.update({k: today for k, _ in fresh})
        with open(TOLD, "w", encoding="utf-8") as f:
            json.dump(keep, f, indent=1, sort_keys=True)


if __name__ == "__main__":
    main()
