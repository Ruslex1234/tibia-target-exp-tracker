#!/usr/bin/env python3
"""
Charm and bounty point tracker.

Once a day, looks a character up in its world's charm points and bounty
points highscores (and the global ones). Discord hears about it only when the
character is on a server highscore and something changed since the last run:
the points or a rank. Not on the highscores means no message at all.
"""

import json
import os
import time
import urllib.parse
from pathlib import Path
from typing import Dict, List, Optional

from track_exp import TIBIADATA_API_BASE, character_link, http_json

CHARACTERS = [n.strip() for n in os.environ.get("POINTS_CHARACTERS", "Monlex").split(",") if n.strip()]
CATEGORIES = {"charmpoints": "Charm Points", "bountypoints": "Bounty Points"}
POINTS_JSON_PATH = "points.json"
# Goes to the trolls channel; never falls back to the target (WEBHOOK) channel
WEBHOOK_URL = os.environ.get("WEBHOOK_POINTS") or os.environ.get("WEBHOOK_TROLL", "")

# category -> world -> {"entries": [...], "next_page": int, "total_pages": int|None}
_cache: Dict = {}


class LookupError_(Exception):
    """A highscore page could not be fetched; the run keeps the old data."""


def _fetch_page(world: str, category: str, page: int) -> Dict:
    url = f"{TIBIADATA_API_BASE}/highscores/{urllib.parse.quote(world)}/{category}/all/{page}"
    try:
        data = (http_json(url) or {}).get("highscores")
    except Exception as e:
        raise LookupError_(f"{world} {category} page {page}: {e}")
    if not data:
        raise LookupError_(f"{world} {category} page {page}: empty response")
    time.sleep(0.3)
    return data


def find_rank(name: str, world: str, category: str, stop_below: Optional[int] = None) -> Optional[Dict]:
    """Find a character on one highscore list ("all" = global).

    Pages are sorted by points, so with stop_below set the scan ends as soon
    as a page drops under that value: the character can't be further down.
    """
    state = _cache.setdefault(category, {}).setdefault(world, {"entries": [], "next_page": 1, "total_pages": None})
    wanted = name.lower()

    def hit():
        return next((e for e in state["entries"] if (e.get("name") or "").lower() == wanted), None)

    while not hit():
        if state["total_pages"] is not None and state["next_page"] > state["total_pages"]:
            break
        if stop_below is not None and state["entries"] and state["entries"][-1].get("value", 0) < stop_below:
            break
        data = _fetch_page(world, category, state["next_page"])
        state["entries"] += data.get("highscore_list") or []
        state["total_pages"] = (data.get("highscore_page") or {}).get("total_pages", 0)
        state["next_page"] += 1

    entry = hit()
    if not entry:
        return None
    return {"value": entry.get("value", 0), "rank": entry.get("rank", 0)}


def lookup(name: str, world: str) -> Dict:
    """Current points and ranks for every category. Raises LookupError_ on API trouble."""
    result = {}
    for category in CATEGORIES:
        server = find_rank(name, world, category)
        if not server:
            result[category] = None
            continue
        # Anyone in the global top 1000 is in their own world's top 1000,
        # so the global list is only worth scanning after a server hit.
        world_hit = find_rank(name, "all", category, stop_below=server["value"])
        result[category] = {
            "value": server["value"],
            "server_rank": server["rank"],
            "global_rank": world_hit["rank"] if world_hit else None,
        }
    return result


def rank_text(old: Optional[int], new: Optional[int]) -> str:
    """'#720 → #696 (↑24)', 'not ranked → #696'."""
    before = f"#{old}" if old else "not ranked"
    after = f"#{new}" if new else "not ranked"
    text = f"{before} → {after}"
    if old and new and old != new:
        text += f" ({'↑' if old > new else '↓'}{abs(old - new)})"
    return text


def points_text(old: Optional[int], new: int) -> str:
    """'900 → 961 (+61)', 'not ranked → 961'."""
    if old is None:
        return f"not ranked → {new:,}"
    text = f"{old:,} → {new:,}"
    if old != new:
        text += f" ({new - old:+,})"
    return text


def build_embed(name: str, world: str, changes: List) -> Dict:
    fields = []
    for category, new, old in changes:
        old = old or {}
        lines = [
            f"**{world} Rank:** {rank_text(old.get('server_rank'), new['server_rank'])}",
            f"**Points:** {points_text(old.get('value'), new['value'])}",
        ]
        if new.get("global_rank") or old.get("global_rank"):
            lines.insert(1, f"**Global Rank:** {rank_text(old.get('global_rank'), new.get('global_rank'))}")
        fields.append({"name": CATEGORIES[category], "value": "\n".join(lines), "inline": False})
    return {
        "title": "🏅 Highscore points changed",
        "description": f"{character_link(name)} · {world}",
        "color": 15844367,  # Gold
        "fields": fields,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
    }


def load() -> Dict:
    if not Path(POINTS_JSON_PATH).exists():
        return {}
    with open(POINTS_JSON_PATH, encoding="utf-8") as f:
        return json.load(f)


def main():
    stored = load()
    updated = dict(stored)

    for requested in CHARACTERS:
        print(f"\nProcessing: {requested}")
        old = stored.get(requested, {})
        try:
            char = (http_json(f"{TIBIADATA_API_BASE}/character/{urllib.parse.quote(requested)}") or {})
            char = char.get("character", {}).get("character", {})
        except Exception as e:
            print(f"  ⚠ Character lookup failed: {e}")
            char = {}
        name = char.get("name") or old.get("name") or requested
        world = char.get("world") or old.get("world")
        if not world:
            print("  ✗ Unknown world, skipping")
            continue

        try:
            current = lookup(name, world)
        except LookupError_ as e:
            print(f"  ✗ {e}; keeping last known data")
            continue

        changes = []
        for category, label in CATEGORIES.items():
            new, prev = current[category], (old.get("categories") or {}).get(category)
            if not new:
                print(f"  {label}: not on the {world} highscores")
                continue
            print(f"  {label}: {new['value']:,} · {world} #{new['server_rank']} · global "
                  f"{'#' + str(new['global_rank']) if new['global_rank'] else 'not ranked'}")
            if new != prev:
                changes.append((category, new, prev))

        updated[requested] = {
            "name": name,
            "world": world,
            "categories": current,
            "last_updated": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
        }

        if not changes:
            print("  ✓ Nothing to report")
            continue
        if not WEBHOOK_URL:
            print("  ⚠ No webhook configured, skipping Discord message")
            continue
        try:
            http_json(WEBHOOK_URL, payload={"embeds": [build_embed(name, world, changes)]})
            print(f"  ✓ Sent Discord message ({len(changes)} change(s))")
        except Exception as e:
            print(f"  ✗ Discord message failed: {e}")

    with open(POINTS_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(updated, f, indent=2, ensure_ascii=False)
    print(f"\n✓ Saved {POINTS_JSON_PATH}")


if __name__ == "__main__":
    main()
