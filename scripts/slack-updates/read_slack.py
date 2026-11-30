"""Reads the team's Slack work channels once a day and turns what people said into
short work items (who, which product, what, done / doing / blocked / planned) for the
2-week report, the monthly overview and the this-week dashboard.

WHY (30 Nov 2026). The team moved off ClickUp. Tasks now live on the Slack Team board,
but much of the real work is only ever said in chat ("shipped X", "blocked on Y").
Mariam: "we need to start getting info from Slack instead of ClickUp at this point."

WHAT IT KEEPS. Only the extracted items, never message text: the report pages and this
repo are public. Claude is told to leave out money, personal matters, member or customer
details, hiring and pay, and credentials, and to mark anything borderline private (counted,
never named). Bot posts (alerts, the Team board bot) are skipped.

HOW. A read-only Slack app "Team Updates" (its own app, one bot per job) reads the channels
below since the last successful run (at most 3 days back), thread replies included. One
Claude call turns the batch into items. The "read until" marker only moves forward after
a successful run, so a failed day is picked up the next day.

Needs SLACK_UPDATES_TOKEN and ANTHROPIC_API_KEY. "--dry" reads Slack only and prints what
it would send (message counts per channel), with no Claude call and no file written.
"""

import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

OUT_DIR = next((a for a in sys.argv[1:] if not a.startswith("--")), ".")
DRY = "--dry" in sys.argv
DATA_FILE = os.path.join(OUT_DIR, "slack-updates-data.json")
WORKSPACE = "https://standupeightx.slack.com"
TZ = dt.timezone(dt.timedelta(hours=-5), "Cancun")
KEEP_DAYS = 35
MAX_LOOKBACK_H = 72
MODEL = "claude-opus-5-5"

# Team work channels. #realtime-alerts added on Mariam's ask (30 Nov 2026): its alert posts
# come from bots and are skipped, so only what people write there is read. Left out on
# purpose: the other alert channels, lead channels (phone numbers), private pair channels,
# #ops-ambar (Matt's personal admin), #meetings-fathom (call summaries). Change this list
# only with Mariam. The bot must be added to a channel (channel details > Agents & apps).
CHANNELS = {
    "conscious-labs": "C0C56FCPSDS",
    "conscious-ai": "C07S9C4Q1N3",
    "ai-sponsor": "C0B2BEYJBAN",
    "ai-sponsor-marketing": "C0BT8TH35GX",
    "eng-ai-product": "C0B365QE3SP",
    "qa-guru": "C0BF7HWC31P",
    "rekindle-ai": "C0ARX270YR4",
    "drm-ai": "C0ARSPER17V",
    "marketing-ciza": "C0BVBPGUDUL",
    "upwork-growth-lab": "C0BPJ79GMBQ",
    "team-board": "C0CH3MMN469",
    "realtime-alerts": "C0CANT8BT17",
}
PRODUCTS = ["AI Sponsor", "QA Guru", "DRM", "Rekindle", "Rebuild", "Upwork OS", "Conscious Labs",
            "Company Brain", "Marketing", "Operations", "Other"]
SKIP_SUBTYPES = {"channel_join", "channel_leave", "channel_topic", "channel_purpose", "channel_name",
                 "bot_message", "pinned_item", "unpinned_item", "bot_add", "bot_remove"}

SLACK_TOKEN = os.environ.get("SLACK_UPDATES_TOKEN", "").strip()
if not SLACK_TOKEN:
    sys.exit("SLACK_UPDATES_TOKEN is not set")


# ---------------------------------------------------------------- Slack

def slack(method, **params):
    url = f"https://slack.com/api/{method}?" + urllib.parse.urlencode(params)
    for i in range(5):
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + SLACK_TOKEN})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                d = json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(int(e.headers.get("Retry-After", "5")) + 1)
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if i == 4:
                raise
            time.sleep(3 * (i + 1))
            continue
        return d
    return {"ok": False, "error": "rate_limited"}


_names = {}


def name_of(user_id, msg=None):
    if not user_id:
        return "Someone"
    if user_id in _names:
        return _names[user_id]
    d = slack("users.info", user=user_id)
    name = None
    if d.get("ok"):
        p = d["user"].get("profile", {})
        name = p.get("real_name") or p.get("display_name") or d["user"].get("name")
    if not name and msg:
        p = msg.get("user_profile") or {}
        name = p.get("real_name") or p.get("display_name")
    _names[user_id] = name or user_id
    return _names[user_id]


def clean(text):
    text = re.sub(r"<@([A-Z0-9]+)(\|[^>]*)?>", lambda m: "@" + name_of(m.group(1)), text or "")
    text = re.sub(r"<#[A-Z0-9]+\|([^>]*)>", r"#\1", text)
    text = re.sub(r"<!(channel|here|everyone)>", r"@\1", text)
    text = re.sub(r"<(https?://[^|>]+)\|([^>]+)>", r"\2", text)
    text = re.sub(r"<(https?://[^>]+)>", r"\1", text)
    return text.strip()[:2000]


def is_person(m):
    return not m.get("bot_id") and m.get("subtype") not in SKIP_SUBTYPES and m.get("user")


def link(cid, ts, thread_ts=None):
    url = f"{WORKSPACE}/archives/{cid}/p{ts.replace('.', '')}"
    return url + (f"?thread_ts={thread_ts}&cid={cid}" if thread_ts and thread_ts != ts else "")


def read_channel(name, cid, oldest):
    """Messages by people since `oldest`, thread replies included. None if the bot can't read it."""
    out, cursor, parents = [], None, []
    while True:
        params = {"channel": cid, "oldest": f"{oldest:.6f}", "limit": 200}
        if cursor:
            params["cursor"] = cursor
        d = slack("conversations.history", **params)
        if not d.get("ok"):
            print(f"  #{name}: cannot read ({d.get('error')})")
            return None
        for m in d.get("messages", []):
            if is_person(m):
                out.append((m, None))
            if m.get("reply_count"):
                parents.append(m["ts"])
        cursor = (d.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            break
    # threads whose parent is older than the window but got new replies are missed by
    # conversations.history; catch the common case by also scanning the last week's parents
    d = slack("conversations.history", channel=cid, oldest=f"{oldest - 7 * 86400:.6f}", latest=f"{oldest:.6f}", limit=200)
    if d.get("ok"):
        parents += [m["ts"] for m in d.get("messages", []) if m.get("reply_count") and float(m.get("latest_reply", 0)) > oldest]
    for pts in dict.fromkeys(parents):
        r = slack("conversations.replies", channel=cid, ts=pts, oldest=f"{oldest:.6f}", limit=200)
        for m in r.get("messages", []) if r.get("ok") else []:
            if m["ts"] != pts and float(m["ts"]) > oldest and is_person(m):
                out.append((m, pts))
    out.sort(key=lambda x: float(x[0]["ts"]))
    return out


# ---------------------------------------------------------------- Claude

SYSTEM = f"""You turn a day of a small company's Slack work chat into short work items for a team progress report.

The report is a public web page, so it must only ever show work, in plain words.

For each concrete piece of work someone did, is doing, is blocked on, or was asked to do, write one item:
- ref: the [m..] id of the message the item comes from (the clearest one if several)
- person: who does or did the work, written as the name appears in the chat. When someone asks another person to do something, the person is the one asked.
- product: one of {", ".join(PRODUCTS)}. Use Other only when none fits.
- item: what the work is, at most 15 words, plain English, no quotes from the chat, no names of customers or members.
- status: done (finished or shipped), doing (in progress), blocked (waiting or stuck), planned (agreed or asked for, not started).
- private: true when the item touches money amounts, pay, hiring or firing, someone's health or personal life, a customer's or member's personal details, passwords or keys, legal matters. Still write a neutral item line for it.

Skip greetings, thanks, questions without an answer, opinions, ideas nobody took on, and anything you are unsure about. Do not invent work that is not in the chat. Several messages about the same piece of work become one item. If there is no work in the chat, return an empty list."""

SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "ref": {"type": "string"},
                    "person": {"type": "string"},
                    "product": {"type": "string", "enum": PRODUCTS},
                    "item": {"type": "string"},
                    "status": {"type": "string", "enum": ["done", "doing", "blocked", "planned"]},
                    "private": {"type": "boolean"},
                },
                "required": ["ref", "person", "product", "item", "status", "private"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["items"],
    "additionalProperties": False,
}


def extract(transcript):
    import anthropic  # only needed when Claude is actually called

    client = anthropic.Anthropic()  # ANTHROPIC_API_KEY from the environment
    try:
        resp = client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",  # a policy decline is re-run on a fallback model inside the same call
            system=SYSTEM,
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}},
            messages=[{"role": "user", "content": transcript}],
        )
    except anthropic.AuthenticationError:
        sys.exit("Claude refused the API key. Check ANTHROPIC_API_KEY.")
    except anthropic.RateLimitError:
        sys.exit("Claude rate limit or spend limit reached; tomorrow's run picks this day up.")
    except anthropic.APIStatusError as e:
        sys.exit(f"Claude API error {e.status_code}: {e.message}")
    except anthropic.APIConnectionError:
        sys.exit("Could not reach the Claude API.")
    if resp.stop_reason == "refusal":
        sys.exit("Claude declined this batch (refusal); nothing written, the next run retries it.")
    if resp.stop_reason == "max_tokens":
        sys.exit("Claude's answer was cut off (max_tokens); nothing written.")
    text = next(b.text for b in resp.content if b.type == "text")
    u = resp.usage
    usage = {"model": resp.model, "input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
             "est_usd": round(u.input_tokens * 4e-6 + u.output_tokens * 20e-6, 4)}
    print(f"Claude ({resp.model}): {u.input_tokens} in, {u.output_tokens} out, about ${usage['est_usd']}")
    return json.loads(text)["items"], usage


# ---------------------------------------------------------------- main

def main():
    try:
        data = json.load(open(DATA_FILE, encoding="utf-8"))
    except FileNotFoundError:
        data = {"items": [], "runs": []}
    now = time.time()
    oldest = max(float(data.get("read_until") or 0), now - MAX_LOOKBACK_H * 3600) if data.get("read_until") \
        else now - 24 * 3600

    refs, lines, readable, unreadable = {}, [], [], []
    for name, cid in CHANNELS.items():
        msgs = read_channel(name, cid, oldest)
        if msgs is None:
            unreadable.append(name)
            continue
        readable.append(name)
        if not msgs:
            continue
        lines.append(f"\n### #{name}")
        for m, thread in msgs:
            ref = f"m{len(refs) + 1}"
            refs[ref] = (name, cid, m["ts"], thread)
            when = dt.datetime.fromtimestamp(float(m["ts"]), TZ).strftime("%a %d %b %H:%M")
            reply = f" (reply in a thread)" if thread else ""
            lines.append(f"[{ref}] {when} {name_of(m.get('user'), m)}{reply}: {clean(m.get('text'))}")
        print(f"  #{name}: {len(msgs)} messages")

    print(f"Read {len(readable)} channels, {len(refs)} messages since "
          f"{dt.datetime.fromtimestamp(oldest, TZ):%d %b %H:%M} Cancun. Not readable: {', '.join(unreadable) or 'none'}")
    if not readable:
        sys.exit("The bot can read none of the channels. Invite it with /invite @Team Updates.")
    if DRY:
        print("Dry run: no Claude call, nothing written.")
        return

    usage = None
    if refs:
        items, usage = extract("\n".join(lines))
        known = {i["id"] for i in data["items"]}
        added = 0
        for it in items:
            src = refs.get(it["ref"])
            if not src:
                continue
            name, cid, ts, thread = src
            iid = ts + "-" + hashlib.sha1(it["item"].encode()).hexdigest()[:8]
            if iid in known:
                continue
            data["items"].append({
                "id": iid, "date": dt.datetime.fromtimestamp(float(ts), TZ).date().isoformat(),
                "person": it["person"], "product": it["product"], "item": it["item"].strip(),
                "status": it["status"], "private": it["private"], "channel": name, "link": link(cid, ts, thread),
            })
            added += 1
        print(f"Added {added} work items")

    cutoff = (dt.datetime.now(TZ).date() - dt.timedelta(days=KEEP_DAYS)).isoformat()
    data["items"] = sorted((i for i in data["items"] if i["date"] >= cutoff), key=lambda i: (i["date"], i["id"]))
    data["read_until"] = now
    data["updated"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    data["channels"] = {"read": readable, "not_readable": unreadable}
    data["runs"] = (data.get("runs") or [])[-29:] + [{"at": data["updated"], "messages": len(refs), "usage": usage}]
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print(f"Wrote {DATA_FILE}: {len(data['items'])} items kept")


if __name__ == "__main__":
    main()
