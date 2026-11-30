"""The clock: starts this repo's scheduled jobs on time, because GitHub's own timer does not.

WHY. GitHub treats schedules as "best effort". In November 2026 it ran the Team board bot,
set to every 15 minutes, only 2 to 5 times a day. The 9:00 posts arrived 4 to 8 hours late,
Friday 27 Nov's deadline post never went out at all, and on 30 Nov two of the three report
rebuilds never happened. A job started through the API (workflow_dispatch) starts within
seconds, though, which is what this uses.

HOW. An outside timer (cron-job.org) starts .github/workflows/clock.yml every 15 minutes.
This script then looks at every other workflow in the repo that has a schedule and:
  1. reads the cron lines in that workflow's own file, so a time is still set in one place only,
  2. works out the latest time it should have run (looking back at most 26 hours),
  3. starts it if nothing has run since that time.
GitHub's own late runs still turn up on top. That is harmless: every job here is safe to run
twice. The Team board bot remembers what it posted in posted.json, the north star nudge checks
it has not posted this week, and the rest only rebuild or check things.

Run with --dry to print what is due without starting anything.
"""
import glob
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

REPO = os.environ["GITHUB_REPOSITORY"]
TOKEN = os.environ["GH_TOKEN"]
REF = os.environ.get("REF") or "main"
DRY = "--dry" in sys.argv
WORKFLOWS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".github", "workflows")
LOOKBACK = timedelta(hours=26)  # a time missed longer ago than this is left alone

# What a run started through the API needs so it behaves like a scheduled one.
INPUTS = {
    "team-board.yml": {"job": "auto", "dry": "false"},
    "ai-sponsor-northstar.yml": {"clock": "true"},
}


def api(path, body=None):
    req = urllib.request.Request(
        f"https://api.github.com/repos/{REPO}{path}",
        data=None if body is None else json.dumps(body).encode(),
        method="GET" if body is None else "POST",
        headers={"Authorization": "Bearer " + TOKEN, "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "guru-clock"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
    return json.loads(raw) if raw else {}


def values(spec, lo, hi):
    """One cron field ("4,19,34,49", "18-23", "*", "*/5") as a set of numbers."""
    out = set()
    for part in spec.split(","):
        rng, _, step = part.partition("/")
        if rng == "*":
            a, b = lo, hi
        elif "-" in rng:
            a, b = map(int, rng.split("-"))
        else:
            a = int(rng)
            b = hi if step else a
        out.update(range(a, b + 1, int(step or 1)))
    return out


class Cron:
    def __init__(self, expr):
        m, h, dom, mon, dow = expr.split()
        self.m, self.h = values(m, 0, 59), values(h, 0, 23)
        self.dom, self.mon = values(dom, 1, 31), values(mon, 1, 12)
        self.dow = {d % 7 for d in values(dow, 0, 7)}  # 0 and 7 are both Sunday
        self.either = dom != "*" and dow != "*"  # cron rule: with both set, either one matching is enough

    def matches(self, t):
        if t.minute not in self.m or t.hour not in self.h or t.month not in self.mon:
            return False
        d, w = t.day in self.dom, (t.weekday() + 1) % 7 in self.dow
        return (d or w) if self.either else (d and w)


def last_slot(crons, now):
    t = now.replace(second=0, microsecond=0)
    while now - t <= LOOKBACK:
        if any(c.matches(t) for c in crons):
            return t
        t -= timedelta(minutes=1)
    return None


def main():
    now = datetime.now(timezone.utc)
    active = {os.path.basename(w["path"]): w["state"] == "active"
              for w in api("/actions/workflows?per_page=100")["workflows"]}
    failed = []
    for path in sorted(glob.glob(os.path.join(WORKFLOWS, "*.yml"))):
        name = os.path.basename(path)
        if name == "clock.yml":
            continue
        with open(path, encoding="utf-8") as f:
            crons = [Cron(c) for c in re.findall(r"""^\s*-\s*cron:\s*["']([^"']+)["']""", f.read(), re.M)]
        if not crons:
            continue
        if not active.get(name):
            print(f"{name}: turned off on GitHub, left alone")
            continue
        slot = last_slot(crons, now)
        if slot is None:
            print(f"{name}: nothing due in the last 26 hours")
            continue
        since = urllib.parse.quote(">=" + slot.strftime("%Y-%m-%dT%H:%M:%SZ"))
        runs = [r for r in api(f"/actions/workflows/{name}/runs?created={since}&per_page=10")["workflow_runs"]
                if r.get("conclusion") != "cancelled"]
        due = f"{name}: due {slot:%a %H:%M} UTC"
        if runs:
            print(f"{due}, already ran ({runs[-1]['event']}, {runs[-1]['created_at'][11:16]} UTC)")
        elif DRY:
            print(f"{due}, nothing since -> would start it")
        else:
            try:
                api(f"/actions/workflows/{name}/dispatches", {"ref": REF, "inputs": INPUTS.get(name, {})})
                print(f"{due}, nothing since -> started")
            except urllib.error.HTTPError as e:
                print(f"{due}, could not start it: {e.code} {e.read()[:300]!r}")
                failed.append(name)
    if failed:
        raise SystemExit("Could not start: " + ", ".join(failed))


if __name__ == "__main__":
    main()
