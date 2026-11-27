#!/usr/bin/env python3
"""
PortWatch VI -> Discord notifier (embed version)

Polls https://portwatch-vi.xyz/data/tracker.json and posts a Discord embed when:
  * the leader of the race changes
  * the leader's percentage goes up
  * the overall top score (incl. private builds) goes up
  * (optional, ALERT_ALL=1) any tracked project's percentage goes up

No third-party packages needed (Python 3.8+).

Setup
-----
1. In Discord: Server Settings -> Integrations -> Webhooks -> New Webhook,
   pick a channel, copy the webhook URL.
2. PowerShell:  $env:DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."
3. python portwatch_notifier.py --test      # sends a test embed
4. python portwatch_notifier.py             # runs forever, polls every 15 min

Env vars
--------
DISCORD_WEBHOOK_URL  required
INTERVAL_SECONDS     default 900. Set to 0 to run once and exit (for cron).
ALERT_ALL            default 0.  Set to 1 to alert on every project's rise.
STATE_FILE           default state.json
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DATA_URL = "https://portwatch-vi.xyz/data/tracker.json"
SITE_URL = "https://portwatch-vi.xyz/"
WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
INTERVAL = int(os.environ.get("INTERVAL_SECONDS", "900"))
ALERT_ALL = os.environ.get("ALERT_ALL", "0") == "1"
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))
UA = "portwatch-discord-notifier/1.0"

# Embed colours
GOLD, GREEN, PURPLE, BLUE, GREY = 0xF1C40F, 0x2ECC71, 0x9B59B6, 0x3498DB, 0x95A5A6

MAX_BULLETS = 3       # bullets per section
MAX_BULLET_LEN = 160  # characters per bullet


# --------------------------------------------------------------------------
# Scoring: reproduces the site's published scale (see "How the progress bar
# works"). Getting in is a ladder to 50%, then four tracks fill the other 50%:
# story (35), rendering (25), performance (20, fps/30), stability (20).
# The tracks only count once the build is Playable.
# NOTE: this is a re-implementation; the site's own JS is the source of truth
# and tiny differences (e.g. groundwork weighting) are possible.
# --------------------------------------------------------------------------
LADDER = ("loads", "boots", "menu", "world", "playable")


def num(v):
    return float(v) if isinstance(v, (int, float)) else 0.0


def clip(v, lo=0.0, hi=1.0):
    return max(lo, min(hi, v))


def score(effort):
    g = effort.get("gta") or {}
    ladder = 10 * sum(clip(num(g.get(k))) for k in LADDER)

    if ladder == 0:  # no GTA VI milestone yet -> groundwork fills first 10%
        gw = effort.get("groundwork") or {}
        vals = [clip(num(v)) for v in gw.values()]
        ladder = 10 * (sum(vals) / len(vals)) if vals else 0.0

    tracks = 0.0
    if num(g.get("playable")) >= 1:
        tracks = (
            35 * clip(num(g.get("story")))
            + 25 * clip(num(g.get("render")))
            + 20 * clip(num(g.get("fps")) / 30)
            + 20 * clip(num(g.get("stability")))  # "unknown" counts as 0
        ) * 0.5
    return ladder + tracks


def rankings(data):
    rows = []
    for e in data.get("efforts", []):
        if e.get("nuked"):  # taken down, no longer counts on the board
            continue
        rows.append({
            "id": e.get("id") or e.get("name"),
            "name": e.get("name", "?"),
            "score": round(score(e), 1),
            "public": bool(e.get("repo")),
            "verification": e.get("verification", ""),
            "highlights": e.get("highlights") or [],
            "blockers": e.get("blockers") or [],
        })
    rows.sort(key=lambda r: -r["score"])
    return rows


# --------------------------------------------------------------------------
# Embeds
# --------------------------------------------------------------------------
def _short(text):
    text = " ".join(str(text).split())
    return text if len(text) <= MAX_BULLET_LEN else text[:MAX_BULLET_LEN - 1].rstrip() + "…"


def make_embed(title, row, color, description="", updated=None):
    fields = []
    if row["highlights"]:
        fields.append({"name": "✅ What works", "inline": False,
                       "value": "\n".join(f"• {_short(h)}" for h in row["highlights"][:MAX_BULLETS])})
    if row["blockers"]:
        fields.append({"name": "🚧 What's blocking", "inline": False,
                       "value": "\n".join(f"• {_short(b)}" for b in row["blockers"][:MAX_BULLETS])})

    verified = "Verified by PortWatch" if row["verification"] == "portwatch" else "Self-reported"
    kind = "Public code" if row["public"] else "Private build"
    embed = {
        "title": title,
        "url": SITE_URL,
        "description": description,
        "color": color,
        "fields": fields,
        "footer": {"text": f"{kind} • {verified}"},
    }
    if updated:
        embed["timestamp"] = updated  # ISO 8601 from the site's "updated" field
    return embed


# --------------------------------------------------------------------------
# I/O
# --------------------------------------------------------------------------
def fetch_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def send_discord(embeds):
    if not WEBHOOK:
        print("[no webhook set]", json.dumps(embeds, indent=2))
        return True
    body = json.dumps({"username": "PortWatch VI", "embeds": embeds}).encode()
    req = urllib.request.Request(
        WEBHOOK, data=body, method="POST",
        headers={"Content-Type": "application/json", "User-Agent": UA},
    )
    try:
        with urllib.request.urlopen(req, timeout=30):
            return True
    except urllib.error.HTTPError as exc:
        print(f"Discord post failed: {exc} {exc.read().decode(errors='ignore')}", file=sys.stderr)
    except urllib.error.URLError as exc:
        print(f"Discord post failed: {exc}", file=sys.stderr)
    return False


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return None


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2))


# --------------------------------------------------------------------------
# Main check
# --------------------------------------------------------------------------
def check_once():
    data = fetch_json(DATA_URL)
    updated = data.get("updated")
    rows = rankings(data)
    if not rows:
        print("No efforts found in tracker.json")
        return

    race = [r for r in rows if r["public"]]
    leader = race[0] if race else rows[0]  # race = public code only, like the site
    top = rows[0]                          # overall incl. private builds

    new_state = {
        "scores": {r["id"]: r["score"] for r in rows},
        "leader_id": leader["id"], "leader_score": leader["score"],
        "top_id": top["id"], "top_score": top["score"],
        "updated": updated,
    }
    old = load_state()

    if old is None:
        desc = f"Race leader at **{leader['score']}%**"
        if top["id"] != leader["id"]:
            desc += f"\nTop overall (incl. private): **{top['name']}** at **{top['score']}%**"
        embed = make_embed(f"👀 Now tracking PortWatch VI: {leader['name']} leads",
                           leader, BLUE, desc, updated)
        if send_discord([embed]):
            save_state(new_state)
        return

    embeds = []
    if leader["id"] != old.get("leader_id"):
        prev = next((r for r in rows if r["id"] == old.get("leader_id")), None)
        desc = f"**{leader['score']}%**"
        if prev:
            desc += f"\nOvertook **{prev['name']}** ({prev['score']}%)"
        embeds.append(make_embed(f"👑 New leader: {leader['name']}", leader, GOLD, desc, updated))
    elif leader["score"] > old.get("leader_score", 0):
        desc = f"{old['leader_score']}% → **{leader['score']}%**"
        embeds.append(make_embed(f"📈 {leader['name']} went up", leader, GREEN, desc, updated))

    if (top["id"] != leader["id"]
            and (top["id"] != old.get("top_id") or top["score"] > old.get("top_score", 0))):
        desc = f"**{top['score']}%**, the highest overall, but the code isn't public"
        embeds.append(make_embed(f"🔒 Top private build: {top['name']}", top, PURPLE, desc, updated))

    if ALERT_ALL:
        for r in rows:
            before = old.get("scores", {}).get(r["id"])
            if before is not None and r["score"] > before and r["id"] not in (leader["id"], top["id"]):
                embeds.append(make_embed(f"⬆️ {r['name']} went up", r, GREY,
                                         f"{before}% → **{r['score']}%**", updated))

    for e in embeds:  # one post per embed
        if not send_discord([e]):
            return  # don't save state, so we retry next time
    save_state(new_state)
    print(time.strftime("%H:%M:%S"), f"leader={leader['name']} {leader['score']}%",
          f"| {len(embeds)} alert(s)")


def main():
    if "--test" in sys.argv:
        demo = {"highlights": ["This is what a 'what works' bullet looks like"],
                "blockers": ["This is what a 'what's blocking' bullet looks like"],
                "public": True, "verification": "portwatch"}
        ok = send_discord([make_embed("✅ PortWatch notifier test", demo, BLUE,
                                      "If you can see this, the webhook works.")])
        sys.exit(0 if ok else 1)
    if not WEBHOOK:
        sys.exit("Set DISCORD_WEBHOOK_URL first (see the top of this file).")

    while True:
        try:
            check_once()
        except Exception as exc:  # keep running through network hiccups
            print(f"check failed: {exc}", file=sys.stderr)
        if INTERVAL <= 0:
            break
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
