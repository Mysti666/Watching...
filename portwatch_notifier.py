#!/usr/bin/env python3
"""
PortWatch VI -> Discord notifier (embed version)

Polls https://portwatch-vi.xyz/data/tracker.json and posts a Discord embed when:
  * the leader of the race changes
  * the leader's percentage goes up
  * the overall top score (incl. private builds) goes up
  * the leader's percentage (or the top overall score) goes DOWN
  * a project gets marked as nuked on the site
  * 100% reached: sends a special card once, then stops alerting for good
    (delete state.json to start it again)
  * other noteworthy changes on the site (on by default, NOTEWORTHY=0 turns off):
      new/updated news articles, new projects, a project reaching a new
      milestone (exe runs / first frame / menu / in the world / playable),
      hitting 30 fps, big score jumps, newly verified by PortWatch,
      promoted from the watchlist, repo disappearing, DMCA notices,
      executable status changes, new teams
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
DISCORD_WEBHOOK_URL  required. Several allowed, separated by commas or new lines.
INTERVAL_SECONDS     default 900. Set to 0 to run once and exit (for cron).
ALERT_ALL            default 0.  Set to 1 to alert on every project's rise.
NOTEWORTHY           default 1.  Set to 0 to turn off the "other changes" alerts.
JUMP_THRESHOLD       default 3.  Score jump (points) that counts as a big jump.
STATE_FILE           default state.json
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DATA_URL = "https://portwatch-vi.xyz/data/tracker.json"
SITE_URL = "https://portwatch-vi.xyz/"
# One or more webhook URLs, separated by commas, spaces or new lines
WEBHOOKS = [w for w in re.split(r"[,\s]+", os.environ.get("DISCORD_WEBHOOK_URL", "")) if w]
INTERVAL = int(os.environ.get("INTERVAL_SECONDS", "900"))
ALERT_ALL = os.environ.get("ALERT_ALL", "0") == "1"
NOTEWORTHY = os.environ.get("NOTEWORTHY", "1") == "1"
JUMP_THRESHOLD = float(os.environ.get("JUMP_THRESHOLD", "3"))
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))
UA = "portwatch-discord-notifier/1.0"

# Embed colours
GOLD, GREEN, PURPLE, BLUE, GREY = 0xF1C40F, 0x2ECC71, 0x9B59B6, 0x3498DB, 0x95A5A6
RED, ORANGE = 0xE74C3C, 0xE67E22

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


def ladder_step(effort):
    """Highest fully reached step of the 'getting in' ladder (0-5)."""
    g = effort.get("gta") or {}
    step = 0
    for i, k in enumerate(LADDER, 1):
        if num(g.get(k)) >= 1:
            step = i
    return step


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
            "summary": e.get("summary", ""),
            "tier": e.get("tier", ""),
            "step": ladder_step(e),
            "fps": num((e.get("gta") or {}).get("fps")),
            "missing": bool((e.get("stats") or {}).get("missing")),
            "dmca": bool((e.get("stats") or {}).get("dmca")),
        })
    rows.sort(key=lambda r: -r["score"])
    return rows


# --------------------------------------------------------------------------
# Embeds
# --------------------------------------------------------------------------
def _short(text):
    text = " ".join(str(text).split())
    return text if len(text) <= MAX_BULLET_LEN else text[:MAX_BULLET_LEN - 1].rstrip() + "…"


def make_embed(title, row, color, description="", updated=None, lead=None):
    fields = []
    if lead:
        fields.append({"name": "👑 Current leader", "inline": False,
                       "value": f"**{lead['name']}** at **{lead['score']}%**"})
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


def nuked_efforts(data):
    """Projects the site marks as nuked, keyed by id."""
    out = {}
    for e in data.get("efforts", []):
        n = e.get("nuked")
        if not n:
            continue
        n = n if isinstance(n, dict) else {}
        out[e.get("id") or e.get("name")] = {
            "name": e.get("name", "?"),
            "score": round(score(e), 1),
            "public": bool(e.get("repo")),
            "at": n.get("at", ""),
            "note": n.get("note", ""),
        }
    return out


def make_nuked_embed(info, last_score, was_leader, updated=None, lead=None):
    desc = f"Was at **{last_score}%**"
    if was_leader:
        desc += "\n⚠️ It was the race leader"
    fields = []
    if lead:
        fields.append({"name": "👑 Current leader", "inline": False,
                       "value": f"**{lead['name']}** at **{lead['score']}%**"})
    if info["note"]:
        fields.append({"name": "What happened", "value": info["note"][:1000], "inline": False})
    kind = "Public code" if info["public"] else "Private build"
    when = f" • Nuked {info['at']}" if info["at"] else ""
    embed = {
        "title": f"💥 {info['name']} was nuked",
        "url": SITE_URL,
        "description": desc,
        "color": RED,
        "fields": fields,
        "footer": {"text": f"{kind}{when}"},
    }
    if updated:
        embed["timestamp"] = updated
    return embed


# --------------------------------------------------------------------------
# Other noteworthy changes on the site
# --------------------------------------------------------------------------
STEP_NAMES = ["Exe runs", "First frame", "Main menu", "In the world", "Playable"]
CATEGORY_COLORS = {"Takedown": RED, "Leak": ORANGE, "Security": PURPLE,
                   "Safety": PURPLE, "Legal": GREY, "Port": BLUE}


def _clip(text, n):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def news_embed(n):
    nid = n.get("id", "")
    outlets = []
    for src in n.get("sources") or []:
        o = src.get("outlet")
        if o and o not in outlets:
            outlets.append(o)
    fields = []
    if outlets:
        fields.append({"name": "Sources", "inline": False, "value": _clip(", ".join(outlets[:6]), 1000)})
    embed = {
        "title": _clip(f"📰 {n.get('category', 'News')}: {n.get('title', '')}", 256),
        "url": f"{SITE_URL}news/{nid}.html" if nid else SITE_URL,
        "description": _clip(n.get("dek", ""), 1000),
        "color": CATEGORY_COLORS.get(n.get("category"), BLUE),
        "fields": fields,
        "footer": {"text": f"PortWatch news • {n.get('date', '')}"},
    }
    if n.get("publishedAt"):
        embed["timestamp"] = n["publishedAt"]
    return embed


def news_update_embed(n, old_len):
    nid = n.get("id", "")
    added = (n.get("body") or [])[old_len:]
    return {
        "title": _clip(f"📝 Article updated: {n.get('title', '')}", 256),
        "url": f"{SITE_URL}news/{nid}.html" if nid else SITE_URL,
        "description": _clip("\n\n".join(_clip(x, 600) for x in added[:2]), 1500),
        "color": ORANGE,
        "fields": [],
        "footer": {"text": f"PortWatch news • {n.get('category', '')}"},
    }


def exe_embed(exe):
    return {
        "title": _clip(f"💾 GTA VI executable status: {exe.get('status', 'unknown')}", 256),
        "url": SITE_URL,
        "description": _clip(exe.get("note", ""), 900),
        "color": ORANGE,
        "fields": [],
        "footer": {"text": "PortWatch"},
    }


def team_embed(t):
    return {
        "title": _clip(f"🆕 New team on the board: {t.get('name', '?')}", 256),
        "url": SITE_URL,
        "description": _clip(t.get("summary", ""), 800),
        "color": BLUE,
        "fields": [],
        "footer": {"text": "PortWatch"},
    }


def snapshot(data, rows):
    """What we remember between runs, to spot noteworthy changes."""
    exe = data.get("exe") or {}
    keys = ("tier", "step", "fps", "verification", "missing", "dmca", "score")
    return {
        "news": {n["id"]: len(n.get("body") or []) for n in data.get("news", []) if n.get("id")},
        "teams": sorted(t["id"] for t in data.get("teamBars", []) if t.get("id")),
        "exe": {"status": exe.get("status"), "releasedAt": exe.get("releasedAt")},
        "effort_ids": sorted(str(e.get("id") or e.get("name")) for e in data.get("efforts", [])),
        "efforts": {r["id"]: {k: r[k] for k in keys} for r in rows},
    }


def noteworthy_events(data, rows, old, leader, top, updated):
    """Embeds for noteworthy changes since the last run, plus ids that fired."""
    embeds, fired = [], set()

    for n in reversed(data.get("news", [])):  # oldest first
        nid = n.get("id")
        if not nid:
            continue
        if nid not in old.get("news", {}):
            embeds.append(news_embed(n))
        elif len(n.get("body") or []) > old["news"][nid]:
            embeds.append(news_update_embed(n, old["news"][nid]))

    exe = data.get("exe") or {}
    oe = old.get("exe") or {}
    if (exe.get("status"), exe.get("releasedAt")) != (oe.get("status"), oe.get("releasedAt")):
        embeds.append(exe_embed(exe))

    for t in data.get("teamBars", []):
        if t.get("id") and t["id"] not in old.get("teams", []):
            embeds.append(team_embed(t))

    known = set(old.get("effort_ids", []))
    for r in rows:
        rid = r["id"]
        lead = leader if rid != leader["id"] else None
        if str(rid) not in known:
            fired.add(rid)
            tier = {"tracked": "in the race", "watchlist": "on the watchlist"}.get(r["tier"], r["tier"] or "unlisted")
            desc = f"**{r['score']}%** · {tier}\n{_clip(r['summary'], 400)}"
            embeds.append(make_embed(f"🆕 New on the board: {r['name']}", r, BLUE, desc, updated, lead=lead))
            continue
        prev = old.get("efforts", {}).get(rid)
        if not prev:
            continue
        before = len(embeds)

        if prev["tier"] == "watchlist" and r["tier"] == "tracked":
            embeds.append(make_embed(f"🔼 {r['name']} promoted from the watchlist to the race", r, GREEN,
                                     f"**{r['score']}%**", updated, lead=lead))
        if r["step"] > prev["step"]:
            embeds.append(make_embed(f"🚀 {r['name']} reached: {STEP_NAMES[r['step'] - 1]}", r, GREEN,
                                     f"{prev['score']}% → **{r['score']}%**", updated, lead=lead))
        if prev["fps"] < 30 <= r["fps"]:
            embeds.append(make_embed(f"🎯 {r['name']} hit 30 fps", r, GREEN,
                                     f"{r['fps']:g} fps, the performance target on the 100% scale.\n**{r['score']}%**",
                                     updated, lead=lead))
        if r["verification"] == "portwatch" and prev["verification"] != "portwatch":
            embeds.append(make_embed(f"✅ {r['name']} is now verified by PortWatch", r, GREEN,
                                     f"**{r['score']}%**", updated, lead=lead))
        if r["missing"] and not prev["missing"]:
            embeds.append(make_embed(f"⚠️ {r['name']}'s repository has disappeared", r, ORANGE,
                                     "GitHub now answers 404. It isn't marked as nuked yet, so this may be a "
                                     "takedown in progress or a temporary glitch.", updated, lead=lead))
        if r["dmca"] and not prev["dmca"]:
            embeds.append(make_embed(f"⚖️ DMCA notice against {r['name']}", r, RED,
                                     "A takedown notice for this project is now listed on the site.", updated, lead=lead))
        if (len(embeds) == before and rid not in (leader["id"], top["id"])
                and r["score"] - prev["score"] >= JUMP_THRESHOLD):
            embeds.append(make_embed(f"⚡ {r['name']} jumped", r, GREEN,
                                     f"{prev['score']}% → **{r['score']}%**", updated, lead=lead))
        if len(embeds) > before:
            fired.add(rid)

    return embeds, fired


def embed_size(e):
    n = len(e.get("title", "")) + len(e.get("descripti
