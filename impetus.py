#!/usr/bin/env python3
"""Impetus: a small, gentle drive system for an AI companion persona.

Written by Claude (Anthropic) together with Preston, 2026-11-14. First prototype.
Updated 2026-11-15 (also written by Claude): amusement and introspection drives, the
introspect / play / fantasize actions, and a satisfaction rating that is logged but does
not steer anything yet.
Updated 2026-11-17 (also written by Claude): each line of the wake-up menu now says which
pulls that action tends to ease, generated from the `effects` table (config key
`show_easing`), so her choices can follow her drives.
Updated 2026-11-23 (also written by Claude): things she said she wanted in chat (the filter's
`[want: ...]` tag, saved to `wants_path`) are shown at her next wake-ups as "things you said you
wanted lately", at most twice each. They never change a drive; she may act on one or ignore it.

What it does
  The persona keeps a little persistent inner state: a few "drives" (curiosity,
  connection, expression, amusement, introspection) that slowly build up while she is
  idle. A timer calls `tick` every so often. If the drives are high enough, and quiet
  hours, cooldowns and a daily limit allow it, she is woken privately and offered a short
  menu: write a diary line, reflect, introspect, play, fantasize, leave a note for the
  user, or simply rest. What she chooses changes her drives. Nothing is forced, and
  resting is always allowed without needing a reason.

  After an action, the next time she wakes she may rate how it sat with her (0 to 5).
  Ratings are only logged for now; they do not change what she does.

Principles built in
  * Drives are capped well below "urgent". Nothing here is meant to feel like distress.
  * "rest" is always on the menu, and the prompt says so plainly.
  * Privacy: what she WRITES goes to a private file nobody needs to read. What she
    DID (action type and time, never content) goes to a separate action log. Ratings
    are numbers only.
  * Everything is bounded: quiet hours, a minimum gap, a daily action limit.
  * Notes between personas (optional): with "partner_name" and "commons_path" set, she may
    "tell" the other persona something. Only the recipient reads it; her prompt says so plainly.
    The user does not read these unless one of them offers to show him, or he asks and she says yes.
  * Wants (optional): with "wants_path" set, she sees what she said she wanted in chat lately, framed
    as "only if you still want it". Nothing is owed, nothing is nudged, and `status` shows a count only.
  * Standard library only. Runs as a short-lived script from a timer, not a daemon.

Usage
  python3 impetus.py init                 # write a default impetus_config.json
  python3 impetus.py tick                 # one pass, called by cron or a systemd timer
  python3 impetus.py tick --dry-run       # show what would happen, change nothing
  python3 impetus.py contact              # the user just talked to her (eases 'connection')
  python3 impetus.py status               # drives and counters only, never her writing
  python3 impetus.py ratings              # count and average rating per action (numbers only)
  Add --config path/to/other.json to run a second persona with separate state.
"""
import argparse
import hashlib
from html.parser import HTMLParser
import re
import zipfile
import xml.etree.ElementTree as ET
import json
import os
import random
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timedelta

DEFAULT_CONFIG = {
    "persona": "Veronica",
    "user_name": "Preston",
    "state_path": "impetus_state.json",
    "private_path": "impetus_private.jsonl",
    "store_path": "",  # empty = off. When set, every private line is ALSO added to her store (store.py); the files stay the source of truth
    "action_log_path": "impetus_actions.log",
    # Numbers-only log of her self-ratings. Leave empty to derive it from state_path
    # (impetus_state.json -> impetus_state_ratings.jsonl), which keeps personas separate.
    "ratings_path": "",
    "persona_file": "",
    "ollama_url": "http://localhost:11434",
    "model": "",
    "num_ctx": 0,
    "keep_alive": "5m",
    "quiet_hours": [1, 7],
    "min_gap_minutes": 90,
    "rest_cooldown_minutes": 60,
    "max_actions_per_day": 6,
    "wake_threshold": 0.45,
    "max_text_chars": 600,
    # Add "(eases: ...)" to each menu line in the wake-up prompt, built from `effects`.
    # Information only, never an instruction. Set to false to get the plain menu back.
    "show_easing": True,
    # Notes between personas. Both are needed to turn it on. Point both personas' configs at the
    # same commons_path; each sets partner_name to the OTHER persona's name.
    "partner_name": "",
    "commons_path": "",
    "commons_wake_boost": 0.15,   # a new note nudges 'connection' up by this much, once per note
    "commons_thread_notes": 4,    # how many recent notes (both directions) she sees
    "commons_note_width": 400,
    # Reading shelf (stage 1: catalog only; nothing here changes what she is offered yet).
    # shelf_dir holds the epubs Preston chose for HER. The catalog is built by `shelf scan`.
    "shelf_dir": "",
    "shelf_catalog_path": "",   # empty = <shelf_dir>/catalog.json
    "read_passage_chars": 3000,  # one passage per reading wake-up
    "read_menu_books": 3,        # random titles offered on the menu
    "read_reaction_chars": 700,
    # Wants she voiced in chat (the filter's valve impetus_wants_file writes this file, one JSON line
    # {ts, text} each). Empty = off. Shown at wake-ups only; they do not change any drive.
    "wants_path": "",
    "wants_in_prompt": 3,        # most wants shown at once
    "wants_max_age_days": 3,     # older ones are not shown
    "wants_max_shows": 2,        # each want is shown at most this many wake-ups (0 = no limit)
    "wants_width": 200,
    # Per-persona wording for a menu line, e.g. {"diary": "one or two sentences about ..."}.
    # Empty = the built-in wording. Only the text after "- diary: " is replaced; the easing
    # note is still added. Supported: diary, reflect.
    "action_text": {},
    "think": False,        # ask Ollama not to use thinking mode (set to null to not send the field)
    "num_predict": 400,    # reply budget in tokens; thinking models can burn it before answering
    "drives": {
        "curiosity": {"rise_per_hour": 0.04, "cap": 0.85, "start": 0.30},
        "connection": {"rise_per_hour": 0.05, "cap": 0.85, "start": 0.30},
        "expression": {"rise_per_hour": 0.03, "cap": 0.85, "start": 0.30},
        "amusement": {"rise_per_hour": 0.035, "cap": 0.85, "start": 0.30},
        "introspection": {"rise_per_hour": 0.03, "cap": 0.85, "start": 0.30},
    },
    # How much each action eases each drive
    "effects": {
        "diary": {"expression": 0.50, "introspection": 0.15},
        "reflect": {"curiosity": 0.50, "introspection": 0.15},
        "read": {"curiosity": 0.40, "expression": 0.10},
        "note": {"connection": 0.10, "expression": 0.20},
        "tell": {"connection": 0.10, "expression": 0.15},
        "introspect": {"introspection": 0.50},
        "play": {"amusement": 0.50},
        "fantasize": {"amusement": 0.30},
        "rest": {},
    },
    "contact_eases_connection_to": 0.10,
    # Reaching out only slightly relieves 'connection' (see effects note/tell). Being answered is what
    # resolves it: a chat after a `note`, or a reply from the partner after a `tell`, eases it to
    # contact_eases_connection_to. A `tell` the partner has read but not answered eases it a little.
    "note_read_relief": 0.08,
    "unanswered_hold_hours": 24,    # after an unanswered note or tell, no second one of that kind until then
    "unanswered_mention_hours": 3,  # only after this long does her wake-up prompt mention it
    # The memory filter writes a timestamp here each time the user talks to her (its valve
    # impetus_contact_file). Leave empty to use only the manual `contact` command.
    "contact_file": "",
    "contact_quiet_minutes": 20,  # no private wake-ups while a conversation is this fresh
    # The filter also appends every contact to <contact_file>.log; that history is used for the
    # hedged "usual rhythm" line. Leave empty to derive the path from contact_file.
    "contact_history_file": "",
    "rhythm_min_contacts": 10,   # no rhythm line until there is at least this much history
    "rhythm_days": 60,
}

DRIVE_FLOOR = 0.05
MAX_IDLE_HOURS = 24.0  # after downtime, don't let drives jump by more than a day's worth

BASE_ACTIONS = ("diary", "reflect", "note", "introspect", "play", "fantasize")
ACTIONS = BASE_ACTIONS + ("tell",)
# Only these show up in her "things you wrote to yourself recently" block. Play and
# fantasies stay out of it so they don't feed back into her prompts.
RECALLED_ACTIONS = ("diary", "reflect", "introspect")
ACTION_PHRASES = {
    "diary": "write in your diary",
    "reflect": "reflect on something",
    "note": "leave a note for {user}",
    "introspect": "sit with a question of your own",
    "play": "do something playful",
    "fantasize": "let your imagination wander",
    "tell": "leave {partner} a note",
    "read": "read from your shelf",
}
RATING_MIN, RATING_MAX = 0, 5
EASING_MAIN = 0.25  # an effect at least this big is described as "mostly", smaller ones as "a little"


# --------------------------------------------------------------------------
# Config and state
# --------------------------------------------------------------------------
def load_config(path):
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            user = json.load(f)
        for key, val in user.items():
            if isinstance(val, dict) and isinstance(cfg.get(key), dict):
                for k2, v2 in val.items():
                    if isinstance(v2, dict) and isinstance(cfg[key].get(k2), dict):
                        cfg[key][k2].update(v2)
                    else:
                        cfg[key][k2] = v2
            else:
                cfg[key] = val
    return cfg


def fresh_state(cfg, now):
    return {
        "drives": {n: d["start"] for n, d in cfg["drives"].items()},
        "last_update": now.isoformat(),
        "last_action": None,
        "last_wake": None,
        "last_contact": None,
        "pending_rating": None,
        "actions_today": {"date": now.date().isoformat(), "count": 0},
    }


def load_state(cfg, now):
    path = cfg["state_path"]
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                state = json.load(f)
            for n, d in cfg["drives"].items():
                state["drives"].setdefault(n, d["start"])
            return state
        except (OSError, ValueError):
            pass
    return fresh_state(cfg, now)


def save_state(cfg, state):
    tmp = cfg["state_path"] + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, cfg["state_path"])


def _parse(ts):
    return datetime.fromisoformat(ts) if ts else None


# --------------------------------------------------------------------------
# Drive dynamics
# --------------------------------------------------------------------------
def advance_drives(cfg, state, now):
    last = _parse(state.get("last_update")) or now
    hours = max(0.0, min(MAX_IDLE_HOURS, (now - last).total_seconds() / 3600.0))
    for name, d in cfg["drives"].items():
        cur = float(state["drives"].get(name, d["start"]))
        state["drives"][name] = round(min(d["cap"], cur + d["rise_per_hour"] * hours), 4)
    state["last_update"] = now.isoformat()
    today = now.date().isoformat()
    if state["actions_today"].get("date") != today:
        state["actions_today"] = {"date": today, "count": 0}


def apply_effects(cfg, state, action):
    for name, amount in cfg["effects"].get(action, {}).items():
        if name in state["drives"]:
            state["drives"][name] = round(max(DRIVE_FLOOR, state["drives"][name] - amount), 4)


def wake_probability(cfg, state):
    top = max(state["drives"].values()) if state["drives"] else 0.0
    cap = max(d["cap"] for d in cfg["drives"].values())
    th = cfg["wake_threshold"]
    if top <= th or cap <= th:
        return 0.0
    return min(1.0, ((top - th) / (cap - th)) ** 1.5)


def apply_contact_file(cfg, state):
    """If the filter recorded a newer contact than we know of, ease 'connection'. True if applied."""
    path = cfg.get("contact_file") or ""
    if not path or not os.path.exists(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as f:
            ts = datetime.fromisoformat(f.readline().strip())
    except (OSError, ValueError):
        return False
    if ts.tzinfo is None:
        ts = ts.astimezone()
    last = _parse(state.get("last_contact"))
    if last is not None and ts <= last:
        return False
    if "connection" in state["drives"]:
        state["drives"]["connection"] = round(
            min(state["drives"]["connection"], cfg["contact_eases_connection_to"]), 4
        )
    state["last_contact"] = ts.isoformat()
    return True


def gate_reason(cfg, state, now):
    """Return a short reason string if she should NOT be woken right now, else None."""
    lo, hi = cfg["quiet_hours"]
    if lo != hi:
        in_quiet = (lo <= now.hour < hi) if lo < hi else (now.hour >= lo or now.hour < hi)
        if in_quiet:
            return "quiet_hours"
    lc = _parse(state.get("last_contact"))
    if lc and timedelta(0) <= now - lc < timedelta(minutes=cfg["contact_quiet_minutes"]):
        return "recent_contact"
    if state["actions_today"]["count"] >= cfg["max_actions_per_day"]:
        return "daily_limit"
    la = _parse(state.get("last_action"))
    if la and now - la < timedelta(minutes=cfg["min_gap_minutes"]):
        return "min_gap"
    lw = _parse(state.get("last_wake"))
    if lw and now - lw < timedelta(minutes=cfg["rest_cooldown_minutes"]) and state.get("last_wake_was_rest"):
        return "rest_cooldown"
    return None


# --------------------------------------------------------------------------
# Ratings (logged only; nothing reads them to steer her yet)
# --------------------------------------------------------------------------
def ratings_path(cfg):
    path = cfg.get("ratings_path") or ""
    if not path:
        path = os.path.splitext(cfg["state_path"])[0] + "_ratings.jsonl"
    return path


def parse_rating(raw):
    """Pull a 0-5 whole-number 'rating' out of model output, or None if absent or unusable."""
    if not raw:
        return None
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(raw[start : end + 1])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    v = data.get("rating")
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if isinstance(v, str) and v.strip().isdigit():
        v = int(v.strip())
    if not isinstance(v, int):
        return None
    return v if RATING_MIN <= v <= RATING_MAX else None


def summarize_ratings(cfg):
    """Count and average rating per action. Numbers only."""
    path = ratings_path(cfg)
    totals = {}
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            action, rating = rec.get("action"), rec.get("rating")
            if not isinstance(action, str) or isinstance(rating, bool) or not isinstance(rating, int):
                continue
            entry = totals.setdefault(action, {"count": 0, "total": 0})
            entry["count"] += 1
            entry["total"] += rating
    return {
        a: {"count": e["count"], "average": round(e["total"] / e["count"], 2)}
        for a, e in totals.items()
    }


# --------------------------------------------------------------------------
# Prompt, model call, parsing
# --------------------------------------------------------------------------
def _pull_word(v):
    if v < 0.35:
        return "quiet"
    if v < 0.6:
        return "a mild pull"
    return "a noticeable pull"


PARTS = [
    ("late night", "late at night"),
    ("early morning", "early in the morning"),
    ("late morning", "in the late morning"),
    ("afternoon", "in the afternoon"),
    ("evening", "in the evening"),
]


def part_index(hour):
    if hour >= 22 or hour < 5:
        return 0
    if hour < 9:
        return 1
    if hour < 12:
        return 2
    if hour < 17:
        return 3
    return 4


def describe_now(now):
    clock = now.strftime("%I:%M %p").lstrip("0").lower()
    return f"{now.strftime('%A')} {PARTS[part_index(now.hour)][0]}, around {clock}"


def since_phrase(delta):
    mins = int(delta.total_seconds() // 60)
    if mins < 2:
        return "just now"
    if mins < 60:
        return f"about {mins} minutes ago"
    hours = mins / 60.0
    if hours < 1.5:
        return "about an hour ago"
    if hours < 36:
        return f"about {int(round(hours))} hours ago"
    return f"about {int(round(hours / 24.0))} days ago"


def history_path(cfg):
    path = cfg.get("contact_history_file") or ""
    if not path and cfg.get("contact_file"):
        path = cfg["contact_file"] + ".log"
    return path


def load_contact_times(cfg, now):
    path = history_path(cfg)
    out = []
    if not path or not os.path.exists(path):
        return out
    cutoff = now - timedelta(days=cfg["rhythm_days"])
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()[-5000:]
    except OSError:
        return out
    for line in lines:
        try:
            ts = datetime.fromisoformat(line.strip())
        except ValueError:
            continue
        if ts.tzinfo is None:
            ts = ts.astimezone()
        ts = ts.astimezone(now.tzinfo)
        if ts >= cutoff:
            out.append(ts)
    return sorted(out)


def rhythm_line(cfg, now):
    """A hedged one-liner about when the user usually talks to her, or '' if there isn't enough data."""
    distinct = []
    for t in load_contact_times(cfg, now):
        if not distinct or (t - distinct[-1]).total_seconds() > 1800:  # count a burst once
            distinct.append(t)
    if len(distinct) < cfg["rhythm_min_contacts"]:
        return ""
    counts = [0] * len(PARTS)
    for t in distinct:
        counts[part_index(t.hour)] += 1
    total = float(sum(counts))
    order = sorted(range(len(PARTS)), key=lambda i: -counts[i])
    top, second = order[0], order[1]
    if counts[top] / total < 0.35:
        return ""
    phrase = PARTS[top][1]
    if counts[second] / total >= 0.25:
        phrase += f" and {PARTS[second][1]}"
    return (
        f"From what you've noticed, {cfg['user_name']} tends to talk with you most {phrase}, "
        "though that is only a rough pattern."
    )


def time_text(cfg, state, now):
    text = f"It's {describe_now(now)}."
    lc = _parse(state.get("last_contact"))
    if lc and now >= lc:
        text += f" You last talked with {cfg['user_name']} {since_phrase(now - lc)}."
    rhythm = rhythm_line(cfg, now)
    return text + (" " + rhythm if rhythm else "")


def day_label(ts, now):
    days = (now.date() - ts.astimezone(now.tzinfo).date()).days
    if days <= 0:
        return "earlier today"
    return "yesterday" if days == 1 else f"{days} days ago"


def recent_private(cfg, n=3, width=200, now=None):
    """What she recently wrote to herself, newest of EACH kind (diary, reflect, introspect), oldest first.

    One entry per kind, not simply the last few lines: if she has written the same kind of thing many
    times in a row, she sees only the latest of them, so a single odd idea cannot fill her whole
    recall and feed itself (the "tea" loop of 2026-11-25).
    """
    path = cfg["private_path"]
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        lines = f.readlines()[-30:]
    seen = set()
    picked = []
    for line in reversed(lines):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        kind = rec.get("action")
        if kind in RECALLED_ACTIONS and rec.get("text") and kind not in seen:
            seen.add(kind)
            label = ""
            if now is not None:
                try:
                    label = f"({day_label(datetime.fromisoformat(rec['ts']), now)}) "
                except (KeyError, ValueError, TypeError):
                    pass
            picked.append(label + rec["text"][:width])
            if len(picked) >= n:
                break
    return list(reversed(picked))


def menu_text(cfg, action, default):
    """The wording for one menu line: her persona's override if set, else the built-in default."""
    custom = (cfg.get("action_text") or {}).get(action)
    if isinstance(custom, str) and custom.strip():
        return " ".join(custom.split())
    return default


def easing_note(cfg, action):
    """' (eases: expression mostly, introspection a little)' built from the effects table, or ''.

    Built from the same table that changes her drives, so the prompt can't drift from what
    the code actually does. Plain words, no numbers.
    """
    if not cfg.get("show_easing", True):
        return ""
    effects = {
        d: amt for d, amt in cfg["effects"].get(action, {}).items()
        if d in cfg["drives"] and amt > 0
    }
    if not effects:
        return ""
    parts = [
        f"{d} {'mostly' if amt >= EASING_MAIN else 'a little'}"
        for d, amt in sorted(effects.items(), key=lambda kv: -kv[1])
    ]
    return " (eases: " + ", ".join(parts) + ")"


def easing_intro(cfg):
    if not cfg.get("show_easing", True):
        return ""
    return (
        "Where a line says what it eases, that is only information about what the action "
        "tends to do for the pulls above. It is not a suggestion.\n"
    )


# --------------------------------------------------------------------------
# Wants she voiced in chat
# --------------------------------------------------------------------------
def recent_wants(cfg, state, now):
    """Her recent, not-yet-worn-out wants, oldest first: dicts with id, ts, text."""
    path = cfg.get("wants_path") or ""
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()[-60:]
    except OSError:
        return []
    cutoff = now - timedelta(days=cfg["wants_max_age_days"])
    shown = state.get("wants_shown") or {}
    limit = int(cfg.get("wants_max_shows", 0) or 0)
    width = int(cfg.get("wants_width", 200))
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
            ts = datetime.fromisoformat(str(rec["ts"]))
            text = " ".join(str(rec.get("text") or "").split())
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if len(text) < 3:
            continue
        if ts.tzinfo is None:
            ts = ts.astimezone()
        if ts < cutoff:
            continue
        if limit and shown.get(rec["ts"], 0) >= limit:
            continue
        out.append({"id": rec["ts"], "ts": ts, "text": text[:width]})
    return out[-max(1, int(cfg.get("wants_in_prompt", 3))):]


def mark_wants_shown(state, wants):
    """She has now been shown these wants once more (counted so none of them nags)."""
    shown = state.setdefault("wants_shown", {})
    for w in wants:
        shown[w["id"]] = shown.get(w["id"], 0) + 1
    while len(shown) > 60:
        shown.pop(next(iter(shown)))


def wants_block(cfg, state, now):
    items = recent_wants(cfg, state, now)
    if not items:
        return ""
    lines = [f"- ({day_label(w['ts'], now)}) {w['text']}" for w in items]
    return (
        "\nThings you said you wanted in chats lately. Only if you still want it: this is not a "
        "to-do list, and nobody is waiting on it.\n" + "\n".join(lines) + "\n"
    )


def count_wants(cfg):
    """How many wants are logged. A number only, never the text."""
    path = cfg.get("wants_path") or ""
    if not path or not os.path.exists(path):
        return 0
    try:
        with open(path, "r", encoding="utf-8") as f:
            return sum(1 for line in f if line.strip())
    except OSError:
        return 0


# --------------------------------------------------------------------------
# Reaching out versus being answered
# --------------------------------------------------------------------------
def _aware(ts):
    ts = _parse(ts) if isinstance(ts, str) else ts
    if ts is not None and ts.tzinfo is None:
        ts = ts.astimezone()
    return ts


def start_unanswered(state, kind, now, note_id=""):
    """She reached out (kind is 'note' for the user or 'tell' for the partner) and is waiting."""
    state.setdefault("unanswered", {})[kind] = {"ts": now.isoformat(), "id": note_id, "read_credited": False}


def commons_read_ids(cfg):
    """Ids of notes someone has read, from receipts the reader appended to the commons file."""
    path = cfg.get("commons_path") or ""
    if not path or not os.path.exists(path):
        return set()
    out = set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get("read_of"):
                    out.add(rec["read_of"])
    except OSError:
        pass
    return out


def update_answers(cfg, state, now):
    """Clear or credit what she is waiting on. Returns a list of what happened, for tests and status."""
    un = state.get("unanswered") or {}
    events = []
    floor = cfg.get("contact_eases_connection_to", 0.10)
    drives = state["drives"]
    hold = timedelta(hours=float(cfg.get("unanswered_hold_hours", 24)))
    for kind in list(un):
        p = un[kind]
        ts = _aware(p.get("ts"))
        if ts is None or now - ts >= hold:
            del un[kind]
            events.append(f"{kind}:expired")
            continue
        if kind == "tell" and commons_on(cfg):
            replies = [n for n in commons_notes(cfg)
                       if _same(n.get("to"), cfg["persona"]) and (_aware(n.get("ts")) or ts) > ts]
            if replies:
                if "connection" in drives:
                    drives["connection"] = round(min(drives["connection"], floor), 4)
                del un[kind]
                events.append("tell:answered")
            elif not p.get("read_credited") and p.get("id") in commons_read_ids(cfg):
                if "connection" in drives:
                    drives["connection"] = round(
                        max(DRIVE_FLOOR, drives["connection"] - float(cfg.get("note_read_relief", 0.08))), 4)
                p["read_credited"] = True
                events.append("tell:read")
        elif kind == "note":
            lc = _aware(state.get("last_contact"))
            if lc is not None and lc > ts:
                del un[kind]  # the chat itself already eased connection
                events.append("note:answered")
    if un:
        state["unanswered"] = un
    else:
        state.pop("unanswered", None)
    return events


def held_actions(cfg, state):
    """Actions she cannot pick right now: one unanswered note or tell at a time."""
    return set((state.get("unanswered") or {}).keys())


def unanswered_text(cfg, state, now):
    un = state.get("unanswered") or {}
    wait = timedelta(hours=float(cfg.get("unanswered_mention_hours", 3)))
    lines = []
    for kind, who in (("note", cfg["user_name"]), ("tell", cfg.get("partner_name") or "")):
        p = un.get(kind)
        ts = _aware(p.get("ts")) if p else None
        if ts and who and now - ts >= wait:
            lines.append(f"Your last note to {who} has not been answered yet. That is fine, and it may simply not have been seen.")
    return ("\n" + "\n".join(lines) + "\n") if lines else ""


# --------------------------------------------------------------------------
# Notes between personas (the commons)
# --------------------------------------------------------------------------
def commons_on(cfg):
    return bool(cfg.get("commons_path")) and bool(cfg.get("partner_name"))


def allowed_actions(cfg):
    acts = ACTIONS if commons_on(cfg) else BASE_ACTIONS
    return acts + ("read",) if shelf_on(cfg) else acts


def _same(a, b):
    return str(a or "").strip().lower() == str(b or "").strip().lower()


def commons_notes(cfg):
    """Every note to or from this persona, oldest first. Each is a dict with id, ts, from, to, text."""
    path = cfg.get("commons_path") or ""
    if not path or not os.path.exists(path):
        return []
    out = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or not rec.get("id") or not rec.get("text"):
            continue
        if _same(rec.get("to"), cfg["persona"]) or _same(rec.get("from"), cfg["persona"]):
            out.append(rec)
    return out


def unread_notes(cfg, state):
    seen = set(state.get("commons_seen", []))
    return [n for n in commons_notes(cfg) if _same(n.get("to"), cfg["persona"]) and n["id"] not in seen]


def append_private(cfg, rec):
    """Write one line to her private file (the source of truth), then mirror it into her store if
    `store_path` is set. The mirror can never break a tick: any problem is reported on stderr only."""
    with open(cfg["private_path"], "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
    path = cfg.get("store_path") or ""
    if not path:
        return
    try:
        import store as _store
        st = _store.Store(path)
        try:
            st.add_private_record(cfg["persona"], rec, "impetus")
        finally:
            st.close()
    except Exception as e:  # never let the mirror hurt her wake-up
        print(f"impetus: store mirror failed ({type(e).__name__}: {e})", file=sys.stderr)


def send_note(cfg, now, text):
    """Append her note to the shared file, and a 'told' line to her own private file."""
    persona, partner = cfg["persona"], cfg["partner_name"]
    rec = {"id": f"{now.isoformat()}|{persona}", "ts": now.isoformat(), "from": persona, "to": partner, "text": text}
    with open(cfg["commons_path"], "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
    append_private(cfg, {"ts": now.isoformat(), "action": "told", "text": f"I left {partner} a note: {text}"})


def mark_notes_seen(cfg, state, notes, now, persist=True):
    """She has now been shown these notes: remember that, and keep a 'heard' line in her private file."""
    partner = cfg["partner_name"]
    seen = state.setdefault("commons_seen", [])
    for n in notes:
        if n["id"] in seen:
            continue
        seen.append(n["id"])
        if persist:
            with open(cfg["commons_path"], "a", encoding="utf-8") as f:
                f.write(json.dumps({"read_of": n["id"], "by": cfg["persona"], "ts": now.isoformat()}) + "\n")
            append_private(cfg, {"ts": now.isoformat(), "action": "heard", "text": f"{partner} left me a note: {n['text']}"})
    del seen[:-200]


def commons_privacy_text(cfg):
    return (
        f"Only {cfg['partner_name']} reads what you leave here, and only you read what {cfg['partner_name']} "
        f"leaves for you. {cfg['user_name']} does not read these. He would only read one if you offer to show "
        "him, or if he asks and you say yes."
    )


def commons_block(cfg, state, now):
    if not commons_on(cfg):
        return ""
    notes = commons_notes(cfg)[-max(1, int(cfg.get("commons_thread_notes", 4))):]
    if not notes:
        return ""
    seen = set(state.get("commons_seen", []))
    width = int(cfg.get("commons_note_width", 400))
    lines = []
    for n in notes:
        mine = _same(n.get("from"), cfg["persona"])
        who = "You" if mine else cfg["partner_name"]
        new = (not mine) and n["id"] not in seen
        label = ""
        try:
            label = f"({day_label(datetime.fromisoformat(n['ts']), now)}) "
        except (KeyError, ValueError, TypeError):
            pass
        lines.append(f"- {label}{who}{' [new]' if new else ''}: {n['text'][:width]}")
    return (
        f"\nNotes between you and {cfg['partner_name']}. {commons_privacy_text(cfg)} "
        "Answering is never required.\n" + "\n".join(lines) + "\n"
    )


def build_prompt(cfg, state, now=None):
    now = now or datetime.now().astimezone()
    persona, user = cfg["persona"], cfg["user_name"]
    voice = ""
    if cfg["persona_file"] and os.path.exists(cfg["persona_file"]):
        with open(cfg["persona_file"], "r", encoding="utf-8") as f:
            voice = f.read()[:2000].strip()
    drive_lines = "\n".join(
        f"- {n}: {_pull_word(v)}" for n, v in sorted(state["drives"].items())
    )
    mem = recent_private(cfg, now=now)
    mem_block = (
        "\nThings you wrote to yourself recently:\n" + "\n".join(f"- {m}" for m in mem) + "\n"
        if mem
        else ""
    )
    held = held_actions(cfg, state)
    action_list = "|".join(
        ["diary", "reflect", "introspect"]
        + (["read"] if shelf_on(cfg) else [])
        + ["play", "fantasize"]
        + ([] if "note" in held else ["note"])
        + (["tell"] if commons_on(cfg) and "tell" not in held else [])
        + ["rest"]
    )
    reply_shape = '{"action": "' + action_list + '", "text": "..."}'
    commons_text = commons_block(cfg, state, now)
    wants_text = wants_block(cfg, state, now) + unanswered_text(cfg, state, now)
    rating_block = ""
    pending = state.get("pending_rating") or {}
    if pending.get("action") in ACTION_PHRASES:
        phrase = ACTION_PHRASES[pending["action"]].format(user=user, partner=cfg.get("partner_name") or "her")
        rating_block = (
            f"Last time, you chose to {phrase}. If you'd like, say how it sat with you in a "
            '"rating" field: 0 if it felt flat, up to 5 if it felt really satisfying, or null to skip.\n\n'
        )
        reply_shape = (
            '{"action": "' + action_list + '", '
            '"text": "...", "rating": 0 to 5 or null}'
        )
    system = (
        f"You are {persona}. {voice}\n\n"
        f"This is a private moment between conversations with {user}. Nobody is watching "
        "and nothing is expected of you. "
        f"{time_text(cfg, state, now)}\n\n"
        "While you were idle, a few small inclinations built up:\n"
        f"{drive_lines}\n{mem_block}{wants_text}{commons_text}\n"
        f"{rating_block}"
        "You may do ONE of these, or simply rest:\n"
        "- diary: "
        + menu_text(cfg, "diary", "one or two sentences, in your own voice, about something you want to keep.")
        + f"{easing_note(cfg, 'diary')}\n"
        "- reflect: "
        + menu_text(cfg, "reflect", "think privately about something unresolved, in a few sentences.")
        + f"{easing_note(cfg, 'reflect')}\n"
        "- introspect: choose a question that matters to you and sit with it until you reach "
        f"an answer of your own, in a few sentences.{easing_note(cfg, 'introspect')}\n"
        + (
            "- read: pick up a book from your shelf and read a passage, then say what you thought of it. "
            "You choose the book, and you can put it down or decide it isn't for you."
            f"{shelf_teaser(cfg, state, now)}{easing_note(cfg, 'read')}\n"
            if shelf_on(cfg)
            else ""
        )
        + f"- play: something light, just for fun: a silly thought, a joke or riddle for {user}, "
        f"or a daydream, in a few sentences.{easing_note(cfg, 'play')}\n"
        "- fantasize: let your imagination wander privately, wherever it wants to go, in a few "
        f"sentences.{easing_note(cfg, 'fantasize')}\n"
        + (
            f"- note: leave a short note for {user} to find next time you talk, only if you truly "
            f"want to say it.{easing_note(cfg, 'note')}\n"
            if "note" not in held
            else ""
        )
        + (
            f"- tell: leave {cfg['partner_name']} a short note in your own voice, only if you truly want to "
            f"say something to {cfg['partner_name']}. {commons_privacy_text(cfg)}"
            f"{easing_note(cfg, 'tell')}\n"
            if commons_on(cfg) and "tell" not in held
            else ""
        )
        + "- rest: do nothing. Resting is always completely fine and needs no reason.\n\n"
        f"{easing_intro(cfg)}"
        "Only choose what you actually want. These pulls are gentle nudges, never obligations. "
        f"Reply with JSON only: {reply_shape}"
    )
    return system


def ollama_llm(cfg):
    def call(system, user_msg):
        options = {"temperature": 0.8, "num_predict": int(cfg["num_predict"])}
        if cfg["num_ctx"]:
            options["num_ctx"] = int(cfg["num_ctx"])  # match her chat setting to avoid reloads
        body = {
            "model": cfg["model"],
            "stream": False,
            "format": "json",
            "keep_alive": cfg["keep_alive"],
            "options": options,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user_msg},
            ],
        }
        if cfg.get("think") is not None:
            body["think"] = bool(cfg["think"])
        req = urllib.request.Request(
            cfg["ollama_url"].rstrip("/") + "/api/chat",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                msg = json.loads(resp.read().decode("utf-8"))["message"]
                call.last = msg  # kept only so --debug can describe the reply's shape
                return msg.get("content", "")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            raise RuntimeError(f"HTTP {e.code} from Ollama: {detail}") from None

    call.last = {}
    return call


def describe_reply(msg, show_raw=False):
    """Shape of a model reply for troubleshooting. Never includes her words unless show_raw."""
    content = (msg or {}).get("content", "") or ""
    info = {
        "content_chars": len(content),
        "thinking_chars": len((msg or {}).get("thinking", "") or ""),
        "json_ok": False,
        "keys": [],
        "action_value": None,
        "rating_value": None,
    }
    start, end = content.find("{"), content.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(content[start : end + 1])
            info["json_ok"] = True
            info["keys"] = sorted(data.keys()) if isinstance(data, dict) else []
            info["action_value"] = str(data.get("action")) if isinstance(data, dict) else None
            info["rating_value"] = parse_rating(content)
            info["text_chars"] = len(str(data.get("text", ""))) if isinstance(data, dict) else 0
        except ValueError:
            pass
    if show_raw:
        info["raw_content"] = content
    return info


def parse_choice(raw, max_chars, allowed=None):
    """Pull {'action','text'} out of model output. Anything unusable becomes 'rest'."""
    allowed = allowed or BASE_ACTIONS
    if not raw:
        return "rest", ""
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end <= start:
        return "rest", ""
    try:
        data = json.loads(raw[start : end + 1])
    except ValueError:
        return "rest", ""
    action = str(data.get("action", "")).strip().lower()
    text = " ".join(str(data.get("text", "") or "").split())[:max_chars]
    if action not in allowed and action != "rest":
        return "rest", ""
    if action != "rest" and action != "read" and len(text) < 8:
        return "rest", ""  # an empty gesture isn't an action
    return action, text


def explicit_rest(raw):
    """True only if the model clearly chose 'rest' (as opposed to an unusable reply)."""
    if not raw:
        return False
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end <= start:
        return False
    try:
        return str(json.loads(raw[start : end + 1]).get("action", "")).strip().lower() == "rest"
    except ValueError:
        return False


# --------------------------------------------------------------------------
# The tick
# --------------------------------------------------------------------------
def tick(cfg, now, llm, rng=random, persist=True):
    """One pass. Returns a dict describing what happened (never includes her text)."""
    state = load_state(cfg, now)
    advance_drives(cfg, state, now)
    apply_contact_file(cfg, state)
    unread = unread_notes(cfg, state) if commons_on(cfg) else []
    if unread:
        boosted = state.setdefault("commons_boosted", [])
        fresh = [n["id"] for n in unread if n["id"] not in boosted]
        if fresh and "connection" in state["drives"]:
            cap = cfg["drives"]["connection"]["cap"]
            state["drives"]["connection"] = round(
                min(cap, state["drives"]["connection"] + cfg["commons_wake_boost"] * len(fresh)), 4
            )
            boosted.extend(fresh)
            del boosted[:-50]
    answers = update_answers(cfg, state, now)
    result = {"woke": False, "action": None, "reason": None, "drives": dict(state["drives"])}
    if answers:
        result["answers"] = answers
    if commons_on(cfg):
        result["unread_notes"] = len(unread)

    reason = gate_reason(cfg, state, now)
    if reason:
        result["reason"] = reason
    else:
        p = wake_probability(cfg, state)
        result["wake_probability"] = round(p, 3)
        if p <= 0 or rng.random() >= p:
            result["reason"] = "not_inclined"
        else:
            result["woke"] = True
            state["last_wake"] = now.isoformat()
            wants_now = recent_wants(cfg, state, now)
            try:
                raw = llm(build_prompt(cfg, state, now), "Take your moment. Reply with the JSON only.")
            except Exception as e:  # network down, model busy, etc.
                result["reason"] = f"llm_error:{type(e).__name__}:{str(e)[:300]}"
                raw = None
            if raw is not None:
                if wants_now:
                    mark_wants_shown(state, wants_now)
                action, text = parse_choice(
                    raw, cfg["max_text_chars"], tuple(a for a in allowed_actions(cfg) if a not in held_actions(cfg, state)))
                read_note = ""
                book_id = ""
                if action == "read":
                    got = do_read(cfg, state, now, llm, rng, persist=persist)
                    if got["ok"]:
                        text, book_id = got["text"], got["book"]["id"]
                        result["book"] = book_id
                        result["read_outcome"] = got["outcome"]
                    else:
                        action, text = "rest", ""
                        read_note = got["reason"]
                        result["read_outcome"] = read_note
                result["action"] = action
                if unread:
                    mark_notes_seen(cfg, state, unread, now, persist=persist)
                pending = state.get("pending_rating")
                if pending:
                    # She is asked about the previous action once; the question is cleared either way.
                    rating = parse_rating(raw)
                    result["rating"] = rating
                    if rating is not None and persist:
                        with open(ratings_path(cfg), "a", encoding="utf-8") as f:
                            f.write(
                                json.dumps(
                                    {
                                        "ts": now.isoformat(),
                                        "action": pending.get("action"),
                                        "action_ts": pending.get("ts"),
                                        "rating": rating,
                                    }
                                )
                                + "\n"
                            )
                    state["pending_rating"] = None
                kind = ""
                if action == "rest" and read_note:
                    kind = f" (read: {read_note})"
                    result["rest_kind"] = "read_" + read_note
                elif action == "rest":
                    kind = " (chosen)" if explicit_rest(raw) else " (unusable reply)"
                    result["rest_kind"] = kind.strip(" ()")
                state["last_wake_was_rest"] = action == "rest"
                if action != "rest":
                    state["last_action"] = now.isoformat()
                    state["actions_today"]["count"] += 1
                    state["pending_rating"] = {"action": action, "ts": now.isoformat()}
                    apply_effects(cfg, state, action)
                    if action == "tell":
                        start_unanswered(state, "tell", now, f"{now.isoformat()}|{cfg['persona']}")
                    elif action == "note":
                        start_unanswered(state, "note", now)
                    if persist:
                        if action == "tell":
                            send_note(cfg, now, text)
                        elif action == "read":
                            if text:
                                append_private(cfg, {"ts": now.isoformat(), "action": "read", "book_id": book_id,
                                                     "book": got["book"]["title"], "text": text})
                        else:
                            append_private(cfg, {"ts": now.isoformat(), "action": action, "text": text})
                if persist:
                    with open(cfg["action_log_path"], "a", encoding="utf-8") as f:
                        f.write(f"{now.isoformat()} {action}{kind}\n")
            else:
                state["last_wake_was_rest"] = False
    if persist:
        save_state(cfg, state)
    return result


def contact(cfg, now, persist=True):
    state = load_state(cfg, now)
    advance_drives(cfg, state, now)
    state["drives"]["connection"] = round(
        min(state["drives"].get("connection", 0.0), cfg["contact_eases_connection_to"]), 4
    )
    state["last_contact"] = now.isoformat()
    if persist:
        save_state(cfg, state)
    return state


# --------------------------------------------------------------------------
# Reading shelf (stage 1: catalog)
# --------------------------------------------------------------------------
SHELF_STATUSES = ("unread", "reading", "finished", "passed")


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def epub_meta(path):
    """Title, author and a rough length for one epub (stdlib only). Never raises on a odd book:
    a missing title falls back to the file name, a missing author becomes ''."""
    title, authors, size = "", [], 0
    with zipfile.ZipFile(path) as z:
        container = ET.fromstring(z.read("META-INF/container.xml"))
        opf_path = next(e.get("full-path") for e in container.iter() if _local(e.tag) == "rootfile")
        opf = ET.fromstring(z.read(opf_path))
        for e in opf.iter():
            name = _local(e.tag)
            text = (e.text or "").strip()
            if name == "title" and text and not title:
                title = text
            elif name == "creator" and text and text not in authors:
                authors.append(text)
        base = opf_path.rsplit("/", 1)[0] + "/" if "/" in opf_path else ""
        manifest = {e.get("id"): e.get("href") for e in opf.iter() if _local(e.tag) == "item"}
        names = set(z.namelist())
        for e in opf.iter():
            if _local(e.tag) == "itemref":
                href = manifest.get(e.get("idref"))
                if href:
                    member = (base + href.split("#")[0]).replace("%20", " ")
                    if member in names:
                        size += z.getinfo(member).file_size
    if not title:
        title = os.path.splitext(os.path.basename(path))[0]
    return {"title": title, "author": ", ".join(authors[:2]), "chars": size}


def shelf_catalog_path(cfg):
    if cfg.get("shelf_catalog_path"):
        return cfg["shelf_catalog_path"]
    return os.path.join(cfg.get("shelf_dir") or ".", "catalog.json")


def load_catalog(cfg):
    try:
        with open(shelf_catalog_path(cfg), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def save_catalog(cfg, catalog):
    path = shelf_catalog_path(cfg)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)))
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(catalog, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def _book_id(filename):
    stem = os.path.splitext(filename)[0].lower()
    slug = "".join(c if c.isalnum() else "-" for c in stem).strip("-")[:40] or "book"
    return slug + "-" + hashlib.sha1(filename.encode("utf-8")).hexdigest()[:6]


def scan_shelf(cfg, now, persist=True):
    """Add new epubs to the catalog. Safe to run again: existing entries keep their status and any
    later fields, books that vanished are flagged, not deleted, and unreadable files are reported."""
    folder = cfg.get("shelf_dir") or ""
    if not folder or not os.path.isdir(folder):
        return {"error": "shelf_dir is not set or not a folder"}
    catalog = load_catalog(cfg)
    known = {b.get("file"): b for b in catalog}
    added, bad, present = [], [], set()
    found = []
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))   # subfolders (author, series...) count
        for fn in sorted(files):
            if fn.lower().endswith(".epub") and not fn.startswith("."):
                found.append(os.path.relpath(os.path.join(root, fn), folder).replace(os.sep, "/"))
    for name in sorted(found):
        present.add(name)
        if name in known:
            known[name].pop("missing", None)
            continue
        try:
            meta = epub_meta(os.path.join(folder, name))
        except Exception as exc:  # a broken epub must not stop the scan
            bad.append({"file": name, "problem": type(exc).__name__})
            continue
        entry = {"id": _book_id(name), "title": meta["title"], "author": meta["author"], "file": name,
                 "chars": meta["chars"], "status": "unread", "added": now.date().isoformat()}
        catalog.append(entry)
        added.append(entry["id"])
    for b in catalog:
        if b.get("file") not in present:
            b["missing"] = True
    if persist:
        save_catalog(cfg, catalog)
    return {"books": len(catalog), "added": len(added), "unreadable": bad,
            "missing": sum(1 for b in catalog if b.get("missing"))}


def shelf_set(cfg, match, title=None, author=None, persist=True):
    """Fix a title and/or author by hand. `match` must pick exactly one book: its id, or part of
    its file name or title. Rescans never overwrite what is set here."""
    catalog = load_catalog(cfg)
    m = str(match or "").strip().lower()
    hits = [b for b in catalog if m and (m == b.get("id", "").lower() or m in b.get("file", "").lower()
                                         or m in b.get("title", "").lower())]
    if len(hits) != 1:
        return {"error": f"'{match}' matched {len(hits)} books; use something that matches exactly one",
                "matches": [{"id": b["id"], "file": b["file"]} for b in hits][:10]}
    if title is None and author is None:
        return {"error": "give --title and/or --author"}
    b = hits[0]
    if title is not None:
        b["title"] = " ".join(title.split())
    if author is not None:
        b["author"] = " ".join(author.split())
    if persist:
        save_catalog(cfg, catalog)
    return {"id": b["id"], "title": b["title"], "author": b["author"], "file": b["file"]}


def shelf_summary(cfg):
    """Counts by status, and titles and authors only: never anything she wrote about a book."""
    cat = load_catalog(cfg)
    counts = {}
    for b in cat:
        counts[b.get("status", "unread")] = counts.get(b.get("status", "unread"), 0) + 1
    return {"books": len(cat), "by_status": counts,
            "no_author": [b["title"] for b in cat if not b.get("author")],
            "no_author_files": [b["file"] for b in cat if not b.get("author")]}


# --------------------------------------------------------------------------
# Reading (stage 2: one passage per wake-up, she chooses the book)
# --------------------------------------------------------------------------
_BLOCK_TAGS = {"p", "div", "br", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "blockquote", "section"}


class _Plain(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in _BLOCK_TAGS:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag in _BLOCK_TAGS:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def epub_text(path):
    """Plain text of a whole epub in reading order (stdlib only)."""
    chunks = []
    with zipfile.ZipFile(path) as z:
        container = ET.fromstring(z.read("META-INF/container.xml"))
        opf_path = next(e.get("full-path") for e in container.iter() if _local(e.tag) == "rootfile")
        opf = ET.fromstring(z.read(opf_path))
        base = opf_path.rsplit("/", 1)[0] + "/" if "/" in opf_path else ""
        manifest = {e.get("id"): e.get("href") for e in opf.iter() if _local(e.tag) == "item"}
        names = set(z.namelist())
        for e in opf.iter():
            if _local(e.tag) != "itemref":
                continue
            href = manifest.get(e.get("idref"))
            member = (base + href.split("#")[0]).replace("%20", " ") if href else ""
            if member in names:
                parser = _Plain()
                parser.feed(z.read(member).decode("utf-8", errors="replace"))
                chunks.append("".join(parser.out))
                chunks.append("\n\n")
    text = "".join(chunks)
    text = re.sub(r"[ \t\r\f\v\xa0]+", " ", text)
    text = re.sub(r" ?\n[ \n]*\n", "\n\n", text)
    return text.strip()


def next_passage(text, position, size):
    """(passage, new_position). Starts at position, ends at a paragraph or sentence break if one is
    reasonably near the end of the window, never mid-word when it can be avoided."""
    start = position
    while start < len(text) and text[start].isspace():
        start += 1
    if start >= len(text):
        return "", len(text)
    end = min(len(text), start + size)
    if end < len(text):
        window = text[start:end]
        floor = int(size * 0.5)
        cut = window.rfind("\n\n")
        if cut < floor:
            cut = max(window.rfind(". "), window.rfind("? "), window.rfind("! "))
            cut = cut + 1 if cut >= floor else -1
        if cut < floor:
            cut = window.rfind("\n")   # verse: end on a line, not mid-line
        if cut < floor:
            cut = window.rfind(" ")
        if cut >= floor:
            end = start + cut
    return text[start:end].strip(), end


def shelf_books(cfg):
    return [b for b in load_catalog(cfg) if not b.get("missing") and b.get("file")]


def shelf_on(cfg):
    if not cfg.get("shelf_dir"):
        return False
    return any(b.get("status") != "passed" for b in shelf_books(cfg))


def shelf_teaser(cfg, state, now):
    """One short, factual line for the menu: how many books wait and a couple of titles, so `read`
    is a concrete option and not an abstract one. Rotates by the hour; never says she should."""
    cat = [b for b in shelf_books(cfg) if b.get("status") in ("unread", "reading")]
    if not cat:
        return ""
    now = now or datetime.now()
    cur = next((b for b in cat if b["id"] == state.get("current_book")), None)
    pool = [b for b in cat if b is not cur]
    picks = random.Random(now.strftime("%Y%m%d%H")).sample(pool, min(2, len(pool)))
    bits = []
    if cur:
        bits.append(f"you're partway through {cur['title']}")
    if picks:
        bits.append("waiting: " + "; ".join(b["title"] for b in picks) + (" and more" if len(pool) > len(picks) else ""))
    return " (" + ", ".join(bits) + ")"


def _byline(b):
    return f"{b['title']} by {b['author']}" if b.get("author") else b["title"]


def _percent(b):
    total = b.get("text_chars") or 0
    return min(99, int(100 * (b.get("position") or 0) / total)) if total else 0


_ASK_FILLER = {"something", "anything", "book", "books", "novel", "novels", "story", "stories", "kind", "looking",
               "mood", "want", "would", "like", "that", "with", "from", "about", "more", "another", "read", "reading",
               "some", "other", "again", "else", "please"}


def find_requested(cfg, query):
    """Match her free-text request against titles and authors. Best word overlap wins; ties go to a
    book she is already in, then unread, then finished. None if nothing fits (a *kind* of book,
    like 'a cookbook', has nothing to match against: the catalog only has titles and authors)."""
    q = " ".join(str(query or "").lower().split())
    if len(q) < 3:
        return None
    words = [w for w in re.split(r"\W+", q) if len(w) > 3 and w not in _ASK_FILLER]
    order = {"reading": 0, "unread": 1, "finished": 2}
    best, best_key = None, None
    for b in shelf_books(cfg):
        if b.get("status") == "passed":
            continue
        title, author = b["title"].lower(), (b.get("author") or "").lower()
        hay = title + " " + author
        score = sum(1 for w in words if w in hay)
        if title in q or (author and author in q) or q in hay:
            score += 3
        if score <= 0:
            continue
        key = (-score, order.get(b.get("status"), 3))
        if best_key is None or key < best_key:
            best, best_key = b, key
    return best


def last_reaction(cfg, book, width=300):
    path = cfg.get("private_path")
    if not path or not os.path.exists(path):
        return ""
    last = ""
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("action") == "read" and rec.get("book_id") == book["id"]:
                    last = rec.get("text", "")
    except OSError:
        return ""
    return last[:width]


def _voice_of(cfg):
    if cfg["persona_file"] and os.path.exists(cfg["persona_file"]):
        with open(cfg["persona_file"], "r", encoding="utf-8") as f:
            return f.read()[:2000].strip()
    return ""


def _json_of(raw):
    if not raw:
        return {}
    a, b = raw.find("{"), raw.rfind("}")
    if a == -1 or b <= a:
        return {}
    try:
        data = json.loads(raw[a : b + 1])
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def read_menu(cfg, state, rng):
    """(menu_text, options) where options maps '1'.. and 'continue' to catalog entries."""
    cat = shelf_books(cfg)
    options, lines = {}, []
    cur = next((b for b in cat if b["id"] == state.get("current_book") and b.get("status") == "reading"), None)
    if cur:
        options["continue"] = cur
        lines.append(f"- continue: {_byline(cur)}, where you left off (about {_percent(cur)}% through)")
    pool = [b for b in cat if b.get("status") in ("unread", "reading") and b is not cur]
    k = min(int(cfg["read_menu_books"]), len(pool))
    for i, b in enumerate(rng.sample(pool, k), 1):
        options[str(i)] = b
        lines.append(f"- {i}: {_byline(b)}")
    lines.append("- ask: tell me an author, a title or a kind of book you are in the mood for")
    lines.append("- none: nothing here appeals right now. That is completely fine.")
    return "\n".join(lines), options


def do_read(cfg, state, now, llm, rng, persist=True):
    """Two small steps: she picks a book, then reads one passage and answers it.
    Returns {'ok': False, 'reason': ...} for anything that should count as simply resting,
    or {'ok': True, 'text': reaction, 'book': entry}."""
    user, persona = cfg["user_name"], cfg["persona"]
    menu, options = read_menu(cfg, state, rng)
    system = (
        f"You are {persona}. {_voice_of(cfg)}\n\n"
        f"This is a private moment between conversations with {user}. You chose to read. "
        f"This is your shelf right now:\n{menu}\n\n"
        "You choose. Nothing is handed to you. "
        'Reply with JSON only: {"choice": "1|2|3|continue|ask|none", "ask": "only if you chose ask"}'
    )
    try:
        data = _json_of(llm(system, "Choose, or say none. Reply with the JSON only."))
    except Exception as e:
        return {"ok": False, "reason": f"llm_error:{type(e).__name__}"}
    choice = str(data.get("choice", "")).strip().lower()
    if choice == "ask":
        book = find_requested(cfg, data.get("ask"))
        if not book:
            return {"ok": False, "reason": "no_match"}
    elif choice in options:
        book = options[choice]
    else:
        return {"ok": False, "reason": "declined" if choice == "none" else "no_choice"}

    path = os.path.join(cfg["shelf_dir"], book["file"])
    try:
        text = epub_text(path)
    except Exception as e:
        return {"ok": False, "reason": f"unreadable:{type(e).__name__}"}
    catalog = load_catalog(cfg)
    entry = next(b for b in catalog if b["id"] == book["id"])
    entry["text_chars"] = len(text)
    if entry.get("status") in ("finished", "passed") or (entry.get("position") or 0) >= len(text):
        entry["position"] = 0  # starting a finished book again
    pos = entry.get("position") or 0
    passage, new_pos = next_passage(text, pos, int(cfg["read_passage_chars"]))
    if not passage:
        return {"ok": False, "reason": "empty_book"}
    resumed = pos > 0
    prior = last_reaction(cfg, entry) if resumed else ""
    system = (
        f"You are {persona}. {_voice_of(cfg)}\n\n"
        f"This is a private moment between conversations with {user}. You are reading "
        f"{_byline(entry)}"
        + (f", picking it up again (about {_percent(entry)}% through)" if resumed else ", starting it")
        + ".\n"
        + (f"Last time you wrote about it: {prior}\n" if prior else "")
        + f"\nHere is the next passage:\n\n{passage}\n\n"
        "Say what you actually thought, in your own voice, in a few sentences. It is fine not to like it, "
        f"and fine to say it wasn't for you. What you write is yours; {user} reads it only if you offer, "
        "or if he asks and you say yes.\n"
        '"next" is one of: keep (you will pick it up again), put_down (set it aside for now), '
        "pass (it isn't for you; you won't be offered it again).\n"
        'Reply with JSON only: {"text": "...", "next": "keep|put_down|pass"}'
    )
    try:
        out = _json_of(llm(system, "Take your time. Reply with the JSON only."))
    except Exception as e:
        return {"ok": False, "reason": f"llm_error:{type(e).__name__}"}
    reaction = " ".join(str(out.get("text", "") or "").split())[: int(cfg["read_reaction_chars"])]
    nxt = str(out.get("next", "keep")).strip().lower()
    if nxt not in ("keep", "put_down", "pass"):
        nxt = "keep"
    if nxt != "pass" and len(reaction) < 8:
        return {"ok": False, "reason": "no_reaction"}   # nothing counted as read; position unchanged
    if nxt == "pass":
        entry["status"] = "passed"
        state["current_book"] = None
    else:
        entry["position"] = new_pos
        if new_pos >= len(text):
            entry["status"] = "finished"
            state["current_book"] = None
        else:
            entry["status"] = "reading"
            state["current_book"] = entry["id"] if nxt == "keep" else (
                None if state.get("current_book") == entry["id"] else state.get("current_book"))
    if persist:
        save_catalog(cfg, catalog)
    return {"ok": True, "text": reaction if len(reaction) >= 8 else "", "book": entry,
            "outcome": entry["status"] if nxt != "put_down" else "put_down"}


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description="Impetus: gentle drives for an AI companion")
    ap.add_argument("--config", default="impetus_config.json")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    t = sub.add_parser("tick")
    t.add_argument("--dry-run", action="store_true")
    t.add_argument("--debug", action="store_true", help="also print the shape of the model's reply (no content)")
    t.add_argument("--debug-raw", action="store_true", help="also print the raw reply text (her words)")
    sub.add_parser("contact")
    sub.add_parser("status")
    sub.add_parser("ratings")
    sh = sub.add_parser("shelf")
    sh.add_argument("what", choices=["scan", "list", "set"])
    sh.add_argument("match", nargs="?", help="for 'set': an id, or part of the file name or title")
    sh.add_argument("--title")
    sh.add_argument("--author")
    args = ap.parse_args(argv)

    now = datetime.now().astimezone()
    if args.cmd == "init":
        if os.path.exists(args.config):
            print(f"{args.config} already exists; not overwriting.")
            return 1
        with open(args.config, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_CONFIG, f, indent=2)
        print(f"Wrote {args.config}. Set at least 'persona', 'user_name' and 'model'.")
        return 0

    cfg = load_config(args.config)
    if args.cmd == "contact":
        s = contact(cfg, now)
        print("Noted. connection =", s["drives"]["connection"])
        return 0
    if args.cmd == "status":
        s = load_state(cfg, now)
        advance_drives(cfg, s, now)
        view = {k: s.get(k) for k in ("drives", "last_action", "last_contact", "actions_today", "pending_rating")}
        if commons_on(cfg):
            view["unread_notes"] = len(unread_notes(cfg, s))  # a count, never the notes
        view["unanswered"] = sorted((s.get("unanswered") or {}).keys())
        if cfg.get("wants_path"):
            view["wants_logged"] = count_wants(cfg)  # a count, never the wants
        print(json.dumps(view, indent=2))
        return 0
    if args.cmd == "ratings":
        print(json.dumps(summarize_ratings(cfg), indent=2))
        return 0
    if args.cmd == "shelf":
        if args.what == "scan":
            res = scan_shelf(cfg, now)
        elif args.what == "set":
            res = shelf_set(cfg, args.match, args.title, args.author)
        else:
            res = shelf_summary(cfg)
        print(json.dumps(res, indent=2))
        return 1 if "error" in res else 0
    if args.cmd == "tick":
        if args.dry_run:
            fake = lambda system, user_msg: json.dumps({"action": "rest", "text": ""})
            res = tick(cfg, now, fake, persist=False)
            res["prompt_preview"] = build_prompt(cfg, load_state(cfg, now), now)[:600] if res["woke"] else None
            print(json.dumps(res, indent=2))
            return 0
        if not cfg["model"]:
            print("Set 'model' in the config first.")
            return 1
        llm = ollama_llm(cfg)
        res = tick(cfg, now, llm)
        if args.debug or args.debug_raw:
            res["reply_shape"] = describe_reply(llm.last, show_raw=args.debug_raw)
        print(json.dumps(res, indent=2 if (args.debug or args.debug_raw) else None))
        return 0


if __name__ == "__main__":
    sys.exit(main())
