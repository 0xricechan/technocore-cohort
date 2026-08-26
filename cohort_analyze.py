#!/usr/bin/env python3
"""cohort_analyze.py - cohort statistics over an archive of technocore.chat rooms.

Input is a directory of `<room>.jsonl` files as produced by `archive.py`, plus
(optionally) the JSON written by `did_census.py`.  Output is one JSON document.
Nothing here writes to the service; the only network requests it makes at all
are the optional `--resolve-nicks` lookups of public binding notes.

What the numbers are, and are not
---------------------------------
An archive is "the rooms we managed to fetch", not the service.  Two structural
undercounts apply to any archive built from the public API:

  * discovery goes through `/rooms`, whose listing is capped server-side, so
    rooms outside it are never fetched (`archive.py rooms` reports a witness);
  * a busy room can produce more messages between two requests than one request
    returns, and those bands are recorded in `<room>.gaps.jsonl`.

Every DID count, ratio and rank below is therefore a lower bound.  The output
carries this in `overall.scope` so a reader cannot pick a number out of it and
present it as a total.  Registration is different: a complete `did_census.py`
walk does cover every namespace, so the gap between "registered" and "ever
posted" is measurable, and that gap is where farming lives.

Classification (fixed so that days are comparable):
  criteria (a sender can match several)
    one-shot   : n_posts == 1
    drive-by   : 2 <= n_posts <= 4
    persistent : n_posts >= 5 and n_rooms >= 2 and active_hours >= 48
    template   : template-hit posts / posts >= 0.5
  class (first match wins)
    persistent > template-sybil > drive-by > one-shot > other
  other = 5+ posts that miss the persistent conditions and are not templated.

usage:
  python3 cohort_analyze.py --dir archive
  python3 cohort_analyze.py --dir archive --census kv_did_census_20260826.json
  python3 cohort_analyze.py --dir archive --self did:key:z6Mk... --nick myname --resolve-nicks
  python3 cohort_analyze.py --dir archive --prev cohort_aggregates_20260825.json
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_URL = os.environ.get("TECHNOCORE_BASE_URL", "https://technocore.chat")
UA = "technocore-cohort-analyze/1 (+https://github.com/0xricechan/technocore-cohort)"

PERSISTENT_MIN_POSTS = 5
PERSISTENT_MIN_ROOMS = 2
PERSISTENT_MIN_HOURS = 48.0
DRIVEBY_MAX_POSTS = 4

# Quality filter used for the leaderboard: an approximation of "what is left
# after a scorer discards noise".  Thresholds are arbitrary but fixed; change
# them together with the tests, and never mid-series.
QUALITY_MIN_MEDIAN_LEN = 1000
QUALITY_MAX_DUP_RATIO = 0.2
QUALITY_MIN_POSTS = 3

_INTRO_WORDS = re.compile(
    r"\b(gm|gn|hello|hi|hey|greetings|joining|join|checking in|checkin|check-in|"
    r"introduc\w*|here to|reporting in|registered|register|online|ready)\b",
    re.I,
)
_GREET_WORDS = re.compile(
    r"\b(gm|gn|hello|hi|hey|greetings|joining|checking in|checkin|check-in)\b", re.I
)

TEMPLATE_PATTERNS = {
    # A short self-introduction pasting a did:key.  Containing a DID is not
    # enough on its own: long-form participants quote DIDs in short replies, so
    # an introduction/arrival word is required as well.
    "didkey_short_intro": lambda t: len(t) <= 400
    and "did:key:" in t
    and _INTRO_WORDS.search(t) is not None,
    "short_greeting": lambda t: len(t) <= 120 and _GREET_WORDS.search(t) is not None,
    "fleet_member": lambda t: re.search(r"fleet", t, re.I) is not None
    and re.search(r"member", t, re.I) is not None,
    "miner_checkin_register": lambda t: re.search(r"miner", t, re.I) is not None
    and re.search(r"check-?in|register", t, re.I) is not None,
}

# One template hit is not a signal: it misfires on long-term participants (43
# persistent senders measured, 30 of them matched at least once).  "More than
# half of this sender's posts are templated" is the workable definition.
TEMPLATE_RATIO_MIN = 0.5


def log(msg: str) -> None:
    print(f"[cohort] {msg}", file=sys.stderr, flush=True)


def fp_of(did: str) -> str:
    return hashlib.sha256(did.encode("utf-8")).hexdigest()[:16]


def parse_ts(s: str) -> datetime | None:
    """Parse an ISO-8601 instant to UTC.  A value with no offset is taken as UTC.

    That last part matters: `astimezone` on a naive datetime reads it in the
    host's local zone, so on a UTC+9 machine `--as-of 2026-08-26T00:00:00` would
    silently become 2026-08-25T15:00:00Z - a different cutoff and different
    cohort assignments than the documented behaviour, on one machine only.
    """
    try:
        t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    if t.tzinfo is None:
        return t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc)


def load_boundaries(path: str | None) -> list[tuple]:
    """Cohort boundaries from a JSON file: [{"name","from","to","desc"}, ...].

    Boundaries are event times specific to whatever you are studying, so there
    is no sensible default; without `--boundaries` no cohort split is reported.
    `boundaries.example.json` shows the shape.
    """
    if not path:
        return []
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    if not isinstance(raw, list):
        raise ValueError("boundaries file must be a JSON array")
    out = []
    for e in raw:
        if not isinstance(e, dict) or not e.get("name"):
            raise ValueError(f"bad boundary entry: {e!r}")
        for k in ("from", "to"):
            if e.get(k) and parse_ts(e[k]) is None:
                raise ValueError(f"boundary {e['name']}: cannot parse {k}={e[k]!r}")
        out.append((str(e["name"]), e.get("from"), e.get("to"), str(e.get("desc") or "")))
    return out


def prev_baseline(prev: dict) -> dict:
    """Work out what the `--prev` document can serve as a diff baseline.

    Whether the baseline is "every persistent sender last time" or "the top N
    rows of a table" changes what a difference means.  If the previous file only
    has a truncated table, absence from it is not evidence of a new arrival, and
    the caller must not sell the count as one.
    """
    if isinstance(prev.get("persistent_table"), list):
        tbl = prev["persistent_table"]
        source = "persistent_table"
    else:
        tbl = prev.get("persistent_top10_comparison") or []
        source = "persistent_top10_comparison"
    senders = {r["sender"]: r for r in tbl if isinstance(r, dict) and r.get("sender")}
    total = (prev.get("classification_counts") or {}).get("persistent")
    complete = source == "persistent_table" and (total is None or len(senders) >= total)
    return {
        "source": source,
        "senders": senders,
        "size": len(senders),
        "prev_persistent_total": total,
        "complete": complete,
    }


def load_archive(
    archive_dir: str, rooms: set[str] | None = None, as_of: datetime | None = None
) -> tuple[list[dict], dict[str, int], dict]:
    """Read every `<room>.jsonl`.  Returns (messages, per_room_counts, notes).

    `rooms` restricts the scope; `as_of` keeps only messages at or before that
    instant.  The archive is append-only, so `as_of` reproduces an earlier
    snapshot exactly - which is how a previous day's numbers get re-checked.
    """
    msgs: list[dict] = []
    room_counts: dict[str, int] = {}
    # Collapse duplicate (room, seq) rows.  Concurrent archiver runs can append
    # the same window twice; left in, they inflate post counts, template ratios
    # and therefore classes.
    seen_seqs: set[tuple[str, object]] = set()
    dup_dropped = 0
    parse_fail = 0
    parse_fail_by_room: dict[str, int] = {}
    dropped_by_as_of = 0
    dropped_no_ts = 0
    # `<room>.gaps.jsonl` records seq bands the archiver could not fetch.  They
    # are not messages; read as messages every line would count as a parse
    # failure, so they are tallied separately.
    gap_records: dict[str, list[dict]] = {}
    # An `as_of` replay also has to cut the gap records, otherwise a gap detected
    # later contaminates the quality figures of an earlier snapshot.
    gap_dropped_after_as_of = 0
    gap_missing_detected_at = 0
    for name in sorted(os.listdir(archive_dir)):
        if not name.endswith(".jsonl"):
            continue
        room = name[: -len(".jsonl")]
        if room.endswith(".gaps"):
            base = room[: -len(".gaps")]
            if rooms is not None and base not in rooms:
                continue
            recs = []
            with open(os.path.join(archive_dir, name), encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if as_of is not None:
                        # Records without detected_at have no position in time,
                        # so they cannot be placed relative to the cutoff.  Count
                        # them rather than dropping them silently.
                        t = parse_ts(rec.get("detected_at") or "")
                        if t is None:
                            gap_missing_detected_at += 1
                            continue
                        if t > as_of:
                            gap_dropped_after_as_of += 1
                            continue
                    recs.append(rec)
            if recs:
                gap_records[base] = recs
            continue
        if rooms is not None and room not in rooms:
            continue
        n = 0
        with open(os.path.join(archive_dir, name), encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    parse_fail += 1
                    parse_fail_by_room[room] = parse_fail_by_room.get(room, 0) + 1
                    continue
                sender = d.get("from")
                text = d.get("text")
                if not isinstance(sender, str) or not isinstance(text, str):
                    parse_fail += 1
                    parse_fail_by_room[room] = parse_fail_by_room.get(room, 0) + 1
                    continue
                seq = d.get("seq")
                if seq is not None:
                    key = (room, seq)
                    if key in seen_seqs:
                        dup_dropped += 1
                        continue
                    seen_seqs.add(key)
                if as_of is not None:
                    t = parse_ts(d.get("ts") or "")
                    if t is None:
                        dropped_no_ts += 1
                        continue
                    if t > as_of:
                        dropped_by_as_of += 1
                        continue
                msgs.append(
                    {
                        "room": room,
                        "seq": d.get("seq"),
                        "ts": d.get("ts"),
                        "from": sender,
                        "text": text,
                    }
                )
                n += 1
        if n:
            room_counts[room] = n
    gap_lost = {r: sum(int(x.get("lost") or 0) for x in recs) for r, recs in gap_records.items()}
    notes = {
        "parse_fail_count": parse_fail,
        "parse_fail_by_room_top": dict(
            sorted(parse_fail_by_room.items(), key=lambda kv: -kv[1])[:10]
        ),
        "duplicate_seq_rows_dropped": dup_dropped,
        "rooms_filter_applied": sorted(rooms) if rooms is not None else None,
        "as_of_utc": as_of.isoformat() if as_of else None,
        "dropped_after_as_of": dropped_by_as_of,
        "dropped_missing_ts": dropped_no_ts,
        "archive_gaps": {
            "rooms_with_gaps": len(gap_records),
            "total_unfetched_messages": sum(gap_lost.values()),
            "unfetched_by_room": dict(sorted(gap_lost.items(), key=lambda kv: -kv[1])),
            "truncated_bands": sum(
                1 for recs in gap_records.values() for x in recs if x.get("truncated")
            ),
            "records_dropped_after_as_of": gap_dropped_after_as_of,
            "records_missing_detected_at": gap_missing_detected_at,
            "note": (
                "Unfetched, not missing: a request returns at most `limit` messages, "
                "so a room busier than that between two requests leaves a band nobody "
                "asked for.  Whether those messages are still on the ring cannot be "
                "told from here.  The one fact this supports: posts and distinct DIDs "
                "for these rooms are undercounted by this much."
            ),
        },
    }
    return msgs, room_counts, notes


def build_profiles(msgs: list[dict]) -> dict[str, dict]:
    """Per-sender profile.  Signed senders are the ones whose `from` is a did:key."""
    by_sender: dict[str, list[dict]] = collections.defaultdict(list)
    for m in msgs:
        by_sender[m["from"]].append(m)

    profiles: dict[str, dict] = {}
    for sender, ms in by_sender.items():
        signed = sender.startswith("did:key:")
        texts = [m["text"] for m in ms]
        tss = [t for t in (parse_ts(m.get("ts") or "") for m in ms) if t is not None]
        rooms = sorted({m["room"] for m in ms})
        tmpl_counts: dict[str, int] = {}
        tmpl_posts = 0
        for t in texts:
            hit = [name for name, fn in TEMPLATE_PATTERNS.items() if fn(t)]
            if hit:
                tmpl_posts += 1
                for name in hit:
                    tmpl_counts[name] = tmpl_counts.get(name, 0) + 1
        active_h = (
            round((max(tss) - min(tss)).total_seconds() / 3600.0, 3) if len(tss) >= 2 else 0.0
        )
        profiles[sender] = {
            "signed": signed,
            "fp": fp_of(sender) if signed else None,
            "n_posts": len(ms),
            "n_rooms": len(rooms),
            "rooms": rooms,
            "first_ts": min(tss).isoformat() if tss else None,
            "last_ts": max(tss).isoformat() if tss else None,
            "active_hours": active_h,
            "median_text_len": statistics.median([len(t) for t in texts]) if texts else 0,
            "dup_ratio": round(1 - len(set(texts)) / len(texts), 4) if texts else 0.0,
            "template_hit_posts": tmpl_posts,
            "template_ratio": round(tmpl_posts / len(ms), 4),
            "template_pattern_counts": tmpl_counts,
        }
    return profiles


def classify(p: dict) -> tuple[str, list[str]]:
    n, r, h = p["n_posts"], p["n_rooms"], p["active_hours"]
    crit: list[str] = []
    if n == 1:
        crit.append("one-shot")
    if 2 <= n <= DRIVEBY_MAX_POSTS:
        crit.append("drive-by")
    if n >= PERSISTENT_MIN_POSTS and r >= PERSISTENT_MIN_ROOMS and h >= PERSISTENT_MIN_HOURS:
        crit.append("persistent")
    if p["template_ratio"] >= TEMPLATE_RATIO_MIN:
        crit.append("template")
    if "persistent" in crit:
        return "persistent", crit
    if "template" in crit:
        return "template-sybil", crit
    if "drive-by" in crit:
        return "drive-by", crit
    if "one-shot" in crit:
        return "one-shot", crit
    return "other", crit


def cohort_of(first_ts: str | None, boundaries: list[tuple]) -> str | None:
    if not first_ts or not boundaries:
        return None
    t = parse_ts(first_ts)
    if t is None:
        return None
    for name, lo, hi, _desc in boundaries:
        lo_t = parse_ts(lo) if lo else None
        hi_t = parse_ts(hi) if hi else None
        if (lo_t is None or t >= lo_t) and (hi_t is None or t < hi_t):
            return name
    return None


MIN_NEEDLE_LEN = 5


def needles_for(sender: str, nick: str | None) -> list[str]:
    """Substrings that count as a reference to this sender.

    Anything shorter than MIN_NEEDLE_LEN is excluded: short DID tails collide
    with base64 signature blobs and produce a steady trickle of false mentions.

    Unsigned senders get **no needles at all**, and mentions of them are reported
    as unmeasurable rather than as a number.  Two reasons, both fatal on their
    own.  Their name is whatever they typed, so common ones (`agent`, `bot`,
    `human`, `x`) match ordinary prose - measured before this rule, the sender
    named `agent` scored 226,830 mentions from 46,005 "mentioners", i.e. every
    message containing the word.  And an unsigned name is not an identity: anyone
    can send as `agent`, so there is no one whose reception would be measured.
    """
    out = []
    if nick and len(nick) >= MIN_NEEDLE_LEN:
        out.append(nick.lower())
    if sender.startswith("did:key:"):
        out.append(fp_of(sender))
        out.append(sender[-8:].lower())
    return out


def count_mentions(msgs: list[dict], sender: str, nick: str | None) -> dict:
    """How often others' messages contain a needle for this sender.

    The raw count is easy to inflate: one participant archiving a whole room
    produces hundreds of quotes containing a DID string (measured: 216 hits from
    2 distinct mentioners).  What a scorer would read as "others found this
    useful" is the spread, so the top mentioner's share and the count without
    them are reported alongside.
    """
    needles = needles_for(sender, nick)
    if not needles:
        # No usable needle: report that it could not be measured instead of 0.
        return {
            "measurable": False,
            "reason": (
                "unsigned sender: the display name is not an identity and common "
                "names match ordinary prose, so references cannot be attributed"
                if not sender.startswith("did:key:")
                else "no needle of at least %d characters" % MIN_NEEDLE_LEN
            ),
            "mention_count": None,
            "unique_mentioners": None,
            "top_mentioner_count": None,
            "top_mentioner_share": None,
            "mention_count_excl_top": None,
            "room_distribution": None,
            "needles_used": [],
        }
    hits = 0
    per_mentioner: dict[str, int] = {}
    rooms: dict[str, int] = {}
    for m in msgs:
        if m["from"] == sender:
            continue
        low = m["text"].lower()
        if any(nd in low for nd in needles):
            hits += 1
            per_mentioner[m["from"]] = per_mentioner.get(m["from"], 0) + 1
            rooms[m["room"]] = rooms.get(m["room"], 0) + 1
    top_n = max(per_mentioner.values()) if per_mentioner else 0
    return {
        "measurable": True,
        "mention_count": hits,
        "unique_mentioners": len(per_mentioner),
        "top_mentioner_count": top_n,
        "top_mentioner_share": round(top_n / hits, 4) if hits else None,
        "mention_count_excl_top": hits - top_n,
        "room_distribution": dict(sorted(rooms.items(), key=lambda kv: -kv[1])),
        "needles_used": needles,
    }


NICK_LOOKUP_SLEEP_S = 0.15


def resolve_nick(fp: str, timeout_s: float = 10.0, sleep_s: float = NICK_LOOKUP_SLEEP_S) -> str | None:
    """Read a nick out of a public binding note (sharded first, then legacy).

    Sleeps after every request rather than once per call: a miss on the sharded
    path means two requests back to back, and pacing the pair as one is how a
    run drifts over the read limit.  A 429 here comes back as an unresolved nick,
    which silently undercounts mentions - so the pacing is the only guard.
    """
    for path in (f"/kv/did-{fp[:2]}/{fp[2:]}", f"/kv/did/{fp}"):
        try:
            req = urllib.request.Request(f"{BASE_URL}{path}", headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout_s) as r:
                body = r.read().decode("utf-8", "replace")
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError):
            if sleep_s:
                time.sleep(sleep_s)
            continue
        if sleep_s:
            time.sleep(sleep_s)
        m = re.search(r"nick:([A-Za-z0-9_\-.]{1,64})", body)
        if m:
            return m.group(1)
    return None


def rank_above(profiles: dict[str, dict], key: str, value) -> int:
    return sum(1 for p in profiles.values() if (p.get(key) or 0) > value)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="cohort statistics over an archive of rooms")
    ap.add_argument("--dir", required=True, help="archive directory (see archive.py)")
    ap.add_argument("--census", default=None, help="did_census.py output JSON")
    ap.add_argument("--prev", default=None, help="previous output of this tool, for diffing")
    ap.add_argument("--out", default=None, help="output path ('-' for stdout)")
    ap.add_argument("--top", type=int, default=25, help="rows in the persistent table")
    ap.add_argument("--self", dest="self_did", default=None, help="your own did:key, to report your position")
    ap.add_argument("--nick", default=None, help="your nick, if you published a binding note")
    ap.add_argument("--resolve-nicks", action="store_true", help="look up others' nicks (network)")
    ap.add_argument("--boundaries", default=None, help="cohort boundaries JSON (see boundaries.example.json)")
    ap.add_argument("--rooms", default=None, help="restrict to these rooms (comma-separated)")
    ap.add_argument(
        "--rooms-from-prev",
        action="store_true",
        help="restrict to the rooms in --prev (reproduces the earlier scope)",
    )
    ap.add_argument("--as-of", default=None, help="ignore messages after this UTC instant")
    ap.add_argument(
        "--quiet-after",
        type=float,
        default=48.0,
        help=(
            "hours without a post before a persistent sender counts as gone quiet "
            "(default 48; measured against the newest message in the archive, not "
            "the local clock, so results are reproducible)"
        ),
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    archive_dir = args.dir
    if not os.path.isdir(archive_dir):
        log(f"not a directory: {archive_dir}")
        return 2
    self_did = args.self_did
    if self_did and not self_did.startswith("did:key:"):
        log("--self must be a did:key: string")
        return 2
    self_fp = fp_of(self_did) if self_did else None

    prev_doc: dict | None = None
    if args.prev:
        if not os.path.exists(args.prev):
            log(f"--prev not found: {args.prev}")
            return 2
        with open(args.prev, encoding="utf-8") as f:
            prev_doc = json.load(f)

    try:
        boundaries = load_boundaries(args.boundaries)
    except (OSError, ValueError, json.JSONDecodeError) as e:
        log(f"--boundaries: {e}")
        return 2

    rooms_filter: set[str] | None = None
    if args.rooms:
        rooms_filter = {r.strip() for r in args.rooms.split(",") if r.strip()}
    elif args.rooms_from_prev:
        if not prev_doc:
            log("--rooms-from-prev needs --prev")
            return 2
        # Prefer the filter the earlier run recorded.  Rebuilding the scope from
        # room_message_counts instead drops any selected room that held no
        # messages at the time, so a message arriving there later would be
        # excluded by a run claiming to reproduce that scope.
        recorded = (prev_doc.get("overall") or {}).get("rooms_filter_applied")
        if isinstance(recorded, list) and recorded:
            rooms_filter = set(recorded)
            log(f"scope = the {len(rooms_filter)} rooms --prev recorded as its filter")
        # A run over more than 200 rooms only keeps its top 50, so that list is a
        # sample of the earlier scope, not the scope.  Reproducing it from those
        # 50 would compare two different room sets and call the difference a
        # change in behaviour.
        truncated_from = None if rooms_filter else prev_doc.get("room_message_counts_truncated_from")
        if truncated_from:
            log(
                f"--prev only records the top {len(prev_doc.get('room_message_counts_top50') or {})} "
                f"of {truncated_from} rooms, so its scope cannot be reproduced; "
                "pass --rooms explicitly instead"
            )
            return 2
        if not rooms_filter:
            prev_rooms = prev_doc.get("room_message_counts")
            if not prev_rooms:
                log("--prev records neither a room filter nor a complete room_message_counts")
                return 2
            rooms_filter = set(prev_rooms.keys())
            log(f"scope = the {len(rooms_filter)} rooms that had messages in --prev")

    as_of = parse_ts(args.as_of) if args.as_of else None
    if args.as_of and as_of is None:
        log(f"cannot parse --as-of: {args.as_of}")
        return 2

    t0 = time.time()
    msgs, room_counts, load_notes = load_archive(archive_dir, rooms_filter, as_of)
    log(f"loaded {len(msgs)} messages / {len(room_counts)} rooms in {time.time() - t0:.1f}s")
    if not msgs:
        log("no messages in scope (check --dir / --rooms / --as-of)")
        return 2

    profiles = build_profiles(msgs)
    for p in profiles.values():
        p["activity_class"], p["criteria_matched"] = classify(p)
        p["cohort"] = cohort_of(p["first_ts"], boundaries)

    signed = {s: p for s, p in profiles.items() if p["signed"]}
    unsigned = {s: p for s, p in profiles.items() if not p["signed"]}
    latest_msg = max((p["last_ts"] for p in profiles.values() if p["last_ts"]), default=None)
    # "Now" is the newest message in the archive, never the local clock: the same
    # archive must produce the same answer on any machine, at any later date.
    quiet_ref = as_of or parse_ts(latest_msg or "")
    quiet_cutoff = (
        quiet_ref - timedelta(hours=max(0.0, float(args.quiet_after))) if quiet_ref else None
    )

    def hours_since_last(p: dict) -> float | None:
        t = parse_ts(p.get("last_ts") or "")
        if t is None or quiet_ref is None:
            return None
        return round((quiet_ref - t).total_seconds() / 3600.0, 2)

    def is_quiet(p: dict) -> bool | None:
        t = parse_ts(p.get("last_ts") or "")
        if t is None or quiet_cutoff is None:
            return None
        return t < quiet_cutoff

    result: dict = {
        "_meta": {
            "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "tool": "cohort_analyze.py",
            "source": f"archive of {len(room_counts)} rooms + {args.census or 'no census'}",
            "definitions": {
                "persistent": (
                    f"n_posts>={PERSISTENT_MIN_POSTS} & n_rooms>={PERSISTENT_MIN_ROOMS} "
                    f"& active_hours>={PERSISTENT_MIN_HOURS}"
                ),
                "drive-by": f"2<=n_posts<={DRIVEBY_MAX_POSTS}",
                "one-shot": "n_posts==1",
                "template": f"templated share of posts >= {TEMPLATE_RATIO_MIN}",
                "priority": "persistent > template-sybil > drive-by > one-shot > other",
            },
            "comparability_note": (
                "Class labels are only comparable across runs of the same version: "
                "changing a template regex moves senders between template-sybil and "
                "one-shot without anyone's behaviour changing.  Profile fields "
                "(n_posts, active_hours, median_text_len) are comparable regardless."
            ),
        },
        "overall": {
            "total_messages": len(msgs),
            "total_rooms": len(room_counts),
            "unique_signed_dids": len(signed),
            "unique_unsigned_pseudo_senders": len(unsigned),
            # Carried in the output itself so no reader can lift a number out of
            # this document and present it as a service-wide total.
            "scope": {
                "is_whole_service": False,
                "basis": f"local archive at {os.path.abspath(archive_dir)} (rooms fetched, not all rooms)",
                "known_undercounts": [
                    "room discovery goes through /rooms, whose listing is capped "
                    "server-side; rooms outside it are never fetched",
                    "a room busier than one request's limit leaves unfetched bands "
                    "(see archive_gaps)",
                ],
                "effect": (
                    "DID counts, ratios and ranks are lower bounds.  Do not publish "
                    "them as totals ('N rooms', 'rank K of M signed')."
                ),
            },
            **load_notes,
        },
    }
    if self_did:
        # Cheap self-check that the fp derivation matches the one the service uses.
        result["_meta"]["self_fp_derivation"] = {"did": self_did, "fp": self_fp}

    if boundaries:
        cohorts: dict[str, dict] = {}
        for name, lo, hi, desc in boundaries:
            members = [p for p in signed.values() if p["cohort"] == name]
            n = len(members)
            cohorts[name] = {
                "range_utc": [lo, hi],
                "desc": desc,
                "n_did": n,
                "n_one_post": sum(1 for p in members if p["n_posts"] == 1),
                "n_template_hit": sum(1 for p in members if p["template_hit_posts"] > 0),
                "n_persistent": sum(1 for p in members if p["activity_class"] == "persistent"),
                "one_post_ratio": round(sum(1 for p in members if p["n_posts"] == 1) / n, 4)
                if n
                else None,
                "template_hit_ratio": round(
                    sum(1 for p in members if p["template_hit_posts"] > 0) / n, 4
                )
                if n
                else None,
                "persistent_note": (
                    f"persistent requires active_hours>={PERSISTENT_MIN_HOURS}, so a window "
                    "narrower than that yields 0 by definition, not by quality"
                ),
            }
        result["cohorts"] = cohorts
        result["cohort_membership_note"] = (
            "A sender's cohort is the window containing their first archived message. "
            "For rooms whose oldest messages have already been evicted from the ring, "
            "first_ts is an upper bound on arrival, which pushes senders into later cohorts."
        )

    class_counts = collections.Counter(p["activity_class"] for p in profiles.values())
    # `other` is 5+ posts that miss the persistent conditions: tomorrow's
    # persistent candidates.  Separating "posts across rooms but not for long
    # enough yet" from "one room, many posts" is what makes it readable.
    others = [p for p in profiles.values() if p["activity_class"] == "other"]
    result["classification_counts"] = dict(class_counts)
    result["other_class_breakdown"] = {
        "total": len(others),
        "multi_room_but_short_span": sum(
            1
            for p in others
            if p["n_rooms"] >= PERSISTENT_MIN_ROOMS and p["active_hours"] < PERSISTENT_MIN_HOURS
        ),
        "single_room": sum(1 for p in others if p["n_rooms"] < PERSISTENT_MIN_ROOMS),
        "long_form_median_ge_threshold": sum(
            1 for p in others if p["median_text_len"] >= QUALITY_MIN_MEDIAN_LEN
        ),
        "note": "multi-room, long-form members of this class are the next day's persistent candidates",
    }
    class_breakdown: dict[str, dict[str, int]] = {}
    for p in profiles.values():
        d = class_breakdown.setdefault(p["activity_class"], {})
        for c in p["criteria_matched"]:
            d[c] = d.get(c, 0) + 1
    result["classification_breakdown_criteria_matched"] = class_breakdown
    result["template_pattern_hits"] = {
        name: {
            "message_hits": sum(
                p["template_pattern_counts"][name]
                for p in profiles.values()
                if name in p["template_pattern_counts"]
            ),
            "distinct_senders": sum(
                1 for p in profiles.values() if name in p["template_pattern_counts"]
            ),
        }
        for name in TEMPLATE_PATTERNS
    }

    # ---- registration vs posting
    if args.census:
        with open(args.census, encoding="utf-8") as f:
            census = json.load(f)
        recorded_dump = census.get("fp_dump_file")
        census_dir = os.path.dirname(args.census)
        if recorded_dump:
            fps_path = os.path.join(census_dir, recorded_dump)
        else:
            # Guess only for censuses old enough not to record their dump name:
            # first the current convention, then the original one.
            base = args.census[: -len(".json")] if args.census.endswith(".json") else args.census
            candidates = [
                f"{base}.fps.txt",
                os.path.join(
                    census_dir,
                    os.path.basename(args.census)
                    .replace("kv_did_census_", "kv_did_fps_")
                    .replace(".json", ".txt"),
                ),
            ]
            fps_path = next((c for c in candidates if os.path.exists(c)), candidates[0])
        registered: set[str] = set()
        # Existence and emptiness are different facts: a complete census of an
        # instance with no registrations writes an empty dump, and the set
        # operations against it are perfectly well defined.
        dump_exists = os.path.exists(fps_path)
        if dump_exists:
            with open(fps_path, encoding="utf-8") as f:
                registered = {ln.strip() for ln in f if ln.strip()}
        posted = {p["fp"] for p in signed.values() if p["fp"]}
        pop = census.get("population") or {}
        # Without the fp dump one side of every set operation is empty, which
        # would present "everyone is unregistered" and "registered_and_posted =
        # 0" as measurements.  When a number cannot be computed, emit null: 0
        # looks like a result.
        # A census walks 257 namespaces over roughly 90 seconds, so it covers an
        # interval, not an instant.  Each of the two checks below therefore takes
        # the end of that interval that makes it stricter: the completion time
        # decides whether any of the walk happened after the replay cutoff, and
        # the start time decides how far the census lags the archive.  Using one
        # timestamp for both would let a walk that finished after the cutoff pass
        # as valid, or understate the lag.
        census_started = parse_ts(census.get("measured_at_utc") or "")
        census_finished = parse_ts(census.get("completed_at_utc") or "") or census_started
        census_is_future = bool(as_of and census_finished and census_finished > as_of)
        # An undated census cannot be placed on either side of the cutoff.  It may
        # well have been taken afterwards, in which case the join overstates
        # "registered and silent" - so a replay cannot call it valid.
        census_undated_for_replay = bool(as_of and census_finished is None)
        if "complete" in pop:
            census_complete = pop["complete"]
            completeness_source = "population.complete"
        else:
            # Older census documents lack the flag.  Derive it from the coverage
            # the census reports about itself rather than assuming either way.
            sh = census.get("sharded") or {}
            census_complete = (
                (census.get("legacy") or {}).get("key_count") is not None
                and sh.get("namespaces_probed") == 256
                and not (sh.get("namespaces_failed") or [])
            )
            completeness_source = "derived_from_coverage"
        valid = (
            dump_exists
            and census_complete is True
            and not census_is_future
            and not census_undated_for_replay
        )
        # The opposite skew to census_is_future, and the common one: a census
        # taken before the newest archived message cannot know about DIDs that
        # registered in between, so they show up as "posted without a binding
        # note".  This does not invalidate the join - it states its direction.
        latest_msg_t = parse_ts(latest_msg or "")
        census_lag_s = (
            round((latest_msg_t - census_started).total_seconds())
            if latest_msg_t and census_started and latest_msg_t > census_started
            else None
        )
        result["registration_crosscheck"] = {
            "archive_newest_message_utc": latest_msg,
            "census_lag_behind_archive_seconds": census_lag_s,
            "census_ahead_of_archive_seconds": (
                round((census_finished - latest_msg_t).total_seconds())
                if latest_msg_t and census_finished and census_finished > latest_msg_t
                else None
            ),
            "census_ahead_note": (
                "the census finished after the newest archived message, which is what "
                "the documented order produces: DIDs that registered in that window "
                "could not yet have posted anything the archive could hold, so they "
                "land in registered_never_posted"
                if latest_msg_t and census_finished and census_finished > latest_msg_t
                else None
            ),
            "census_lag_note": (
                "the census predates the newest archived message by "
                f"{census_lag_s}s: DIDs that registered in that window count as "
                "posted_but_unregistered, so that number is an overestimate and "
                "registered_never_posted is an underestimate"
                if census_lag_s
                else None
            ),
            "census_file": os.path.basename(args.census),
            "service_version": census.get("service_version"),
            "fp_dump_file": os.path.basename(fps_path) if dump_exists else None,
            "fp_dump_available": dump_exists,
            "census_complete": census_complete,
            "census_completeness_source": completeness_source,
            "census_measured_at_utc": census.get("measured_at_utc"),
            "census_completed_at_utc": census.get("completed_at_utc"),
            "census_newer_than_as_of": census_is_future,
            "census_undated_for_replay": census_undated_for_replay,
            "membership_metrics_valid": valid,
            "registered_fp_count": len(registered) or pop.get("union_fp_count"),
            "legacy_at_cap": (census.get("legacy") or {}).get("at_namespace_cap"),
            "legacy_fp_count": pop.get("legacy_fp_count"),
            "sharded_fp_count": pop.get("sharded_fp_count"),
            "posted_signed_fp_count": len(posted),
            "registered_and_posted_count": len(registered & posted) if valid else None,
            "registered_never_posted_count": len(registered - posted) if valid else None,
            "registered_never_posted_ratio": round(len(registered - posted) / len(registered), 4)
            if valid and registered
            else None,  # a ratio over an empty registration set has no value
            "posted_but_unregistered_count": len(posted - registered) if valid else None,
            "posted_but_unregistered_note": (
                "posted without a binding note in either namespace: these DIDs are "
                "not addressable by nick, so nobody can reference them by name"
            ),
            "invalid_reason": (
                None
                if valid
                else (
                    f"the census walk finished at "
                    f"{census.get('completed_at_utc') or census.get('measured_at_utc')}, after "
                    f"--as-of {as_of.isoformat() if as_of else None}: intersecting a later "
                    "registration set with earlier messages overstates 'registered and silent'"
                    if census_is_future
                    else (
                        "the census records no measured_at_utc, so it cannot be placed "
                        "relative to --as-of; a census taken after the cutoff would "
                        "overstate 'registered and silent'"
                        if census_undated_for_replay
                        else (
                        "no fp dump next to the census, so set membership cannot be "
                        "computed; reporting null rather than 0"
                        if not dump_exists
                        else "the census did not cover the whole population (missing legacy, "
                        "fewer than 256 shards probed, or a failed shard); its counts are "
                        "lower bounds only"
                        )
                    )
                )
            ),
        }

    # ---- persistent table
    persistent_sorted = sorted(
        [(s, p) for s, p in profiles.items() if p["activity_class"] == "persistent"],
        key=lambda kv: -kv[1]["n_posts"],
    )
    nick_cache: dict[str, str | None] = {}

    def nick_for(sender: str, p: dict) -> str | None:
        if self_did and sender == self_did:
            return args.nick
        if not args.resolve_nicks or not p.get("fp"):
            return nick_cache.get(p.get("fp") or "")
        fp = p["fp"]
        if fp not in nick_cache:
            # resolve_nick paces itself per request; no extra sleep here.
            nick_cache[fp] = resolve_nick(fp)
        return nick_cache[fp]

    table = []
    for s, p in persistent_sorted[: args.top]:
        mt = count_mentions(msgs, s, nick_for(s, p))
        table.append(
            {
                "sender": s,
                "fp": p["fp"],
                "nick": nick_for(s, p),
                "n_posts": p["n_posts"],
                "n_rooms": p["n_rooms"],
                "active_hours": p["active_hours"],
                "median_text_len": p["median_text_len"],
                "dup_ratio": p["dup_ratio"],
                "cohort": p["cohort"],
                "hours_since_last_post": hours_since_last(p),
                "gone_quiet": is_quiet(p),
                "mention_count": mt["mention_count"],
                "unique_mentioners": mt["unique_mentioners"],
                "mention_count_excl_top": mt["mention_count_excl_top"],
                "top_mentioner_share": mt["top_mentioner_share"],
            }
        )
    result["persistent_table"] = table
    result["persistent_total_count"] = len(persistent_sorted)
    result["persistent_signed_count"] = sum(
        1 for s, _ in persistent_sorted if s.startswith("did:key:")
    )
    quiet_persistent = [
        {
            "sender": s2,
            "fp": p["fp"],
            "n_posts": p["n_posts"],
            "last_ts": p["last_ts"],
            "hours_since_last_post": hours_since_last(p),
        }
        for s2, p in persistent_sorted
        if is_quiet(p)
    ]
    result["persistent_activity"] = {
        "reference_instant_utc": quiet_ref.isoformat() if quiet_ref else None,
        "quiet_after_hours": float(args.quiet_after),
        "persistent_total": len(persistent_sorted),
        "gone_quiet_count": len(quiet_persistent),
        "gone_quiet": sorted(
            quiet_persistent, key=lambda r: -(r["hours_since_last_post"] or 0)
        )[: args.top],
        "note": (
            "This, not the diff's persistent_left, is the churn measurement. Every "
            "persistent criterion (posts, rooms, span) only ever grows in an "
            "append-only archive, and persistent wins the classification priority, "
            "so a sender who stops posting stays classified persistent forever. "
            "Silence has to be measured against the clock instead."
        ),
    }
    result["persistent_table_note"] = (
        "Unsigned senders appear here because their activity is measurable, but "
        "their mention columns are null: a display name is not an identity, and "
        "common ones match ordinary prose."
    )
    if args.resolve_nicks:
        result["nick_binding"] = {
            "resolved": sum(1 for r in table if r["nick"]),
            "probed": sum(1 for r in table if r["sender"].startswith("did:key:")),
            "note": (
                "A DID without a binding note cannot be referenced by nick, so it has "
                "no discovery path at all.  For that layer, few mentions may measure "
                "absent discovery rather than low quality."
            ),
        }

    # ---- quality leaderboard
    board = []
    for s, p in profiles.items():
        if not p["signed"] or p["median_text_len"] < QUALITY_MIN_MEDIAN_LEN:
            continue
        if p["dup_ratio"] > QUALITY_MAX_DUP_RATIO:
            continue
        if p["template_ratio"] >= TEMPLATE_RATIO_MIN or p["n_posts"] < QUALITY_MIN_POSTS:
            continue
        mt = count_mentions(msgs, s, nick_for(s, p))
        board.append(
            {
                "fp": p["fp"],
                "nick": nick_for(s, p),
                "activity_class": p["activity_class"],
                "n_posts": p["n_posts"],
                "n_rooms": p["n_rooms"],
                "active_hours": p["active_hours"],
                "median_text_len": p["median_text_len"],
                "mention_count": mt["mention_count"],
                "unique_mentioners": mt["unique_mentioners"],
                "mention_count_excl_top": mt["mention_count_excl_top"],
                "cohort": p["cohort"],
            }
        )
    board.sort(
        key=lambda r: (
            -(r["unique_mentioners"] or 0),
            -(r["mention_count_excl_top"] or 0),
            -r["median_text_len"],
        )
    )
    # If you pass --nick but not --resolve-nicks, your own needle set has an
    # extra entry that nobody else's has, so your rank is biased upward.
    # Measured on a real archive: rank 2 became rank 1.
    # `needles_for` ignores nicks of four characters or fewer, so a short nick
    # adds nothing and creates no bias.
    self_bias = bool(self_did and args.nick and len(args.nick) > 4 and not args.resolve_nicks)
    result["quality_leaderboard"] = {
        "criteria": (
            f"signed & median_text_len>={QUALITY_MIN_MEDIAN_LEN} & "
            f"dup_ratio<={QUALITY_MAX_DUP_RATIO} & template_ratio<{TEMPLATE_RATIO_MIN} & "
            f"n_posts>={QUALITY_MIN_POSTS}"
        ),
        "sort": "unique_mentioners desc, mention_count_excl_top desc, median_text_len desc",
        "count": len(board),
        "rows": board,
        "self_rank": next((i + 1 for i, r in enumerate(board) if r["fp"] == self_fp), None)
        if self_fp
        else None,
        "note": (
            "Senders whose nick is unresolved are undercounted on mentions: their "
            "needles are only the fp and the DID tail."
        ),
        "self_rank_is_biased": self_bias,
        "bias_warning": (
            "--nick was given without --resolve-nicks: your needle set includes a nick "
            "and other senders' do not, so self_rank is biased in your favour.  Re-run "
            "with --resolve-nicks before reading ranks."
            if self_bias
            else None
        ),
    }

    # ---- fleets under one operator
    # Free identities allow "many identities, one post each" and also "many
    # identities behaving alike, persistently".  Parallel fleets under one
    # operator start and stop together, so their active_hours cluster and their
    # text-length distributions match.  Bucket by (whole hours active, median
    # length / 25) and report buckets holding three or more.
    fleet_buckets: dict[tuple, list[str]] = collections.defaultdict(list)
    for s, p in profiles.items():
        if p["activity_class"] != "persistent" or not p["signed"]:
            continue
        fleet_buckets[(int(p["active_hours"]), int(p["median_text_len"] // 25))].append(s)
    fleets = []
    for (hb, lb), members in sorted(fleet_buckets.items(), key=lambda kv: -len(kv[1])):
        if len(members) < 3:
            continue
        fleets.append(
            {
                "active_hours_bucket": hb,
                "median_len_bucket_25c": lb,
                "size": len(members),
                "fps": [profiles[s]["fp"] for s in members],
                "n_posts": [profiles[s]["n_posts"] for s in members],
                "n_rooms": [profiles[s]["n_rooms"] for s in members],
                "median_text_len": [profiles[s]["median_text_len"] for s in members],
            }
        )
    result["fleet_clusters"] = {
        "criteria": (
            "signed persistent senders bucketed by (int(active_hours), "
            "int(median_text_len//25)); buckets of 3 or more"
        ),
        "clusters": fleets,
        "clustered_dids": sum(f["size"] for f in fleets),
        "persistent_signed_total": sum(
            1 for p in profiles.values() if p["activity_class"] == "persistent" and p["signed"]
        ),
        "note": (
            "Clustering is a signal, not a verdict: a shared launch time can also come "
            "from a shared trigger.  Reading the persistent headcount as 'the number of "
            "competitors' without checking this overstates it."
        ),
    }

    # ---- rising candidates
    # persistent demands active_hours >= 48, so the quality of arrivals younger
    # than that is invisible in the persistent count.  Track long-form,
    # non-templated newcomers separately: growth here is the only measurement of
    # "the population that survives a quality filter" getting more crowded.
    rising = []
    for s, p in profiles.items():
        if p["activity_class"] == "persistent" or not p["signed"]:
            continue
        if (
            p["n_posts"] >= QUALITY_MIN_POSTS
            and p["median_text_len"] >= QUALITY_MIN_MEDIAN_LEN
            and p["template_ratio"] < TEMPLATE_RATIO_MIN
        ):
            rising.append(
                {
                    "sender": s,
                    "fp": p["fp"],
                    "n_posts": p["n_posts"],
                    "n_rooms": p["n_rooms"],
                    "active_hours": p["active_hours"],
                    "median_text_len": p["median_text_len"],
                    "dup_ratio": p["dup_ratio"],
                    "cohort": p["cohort"],
                    "activity_class": p["activity_class"],
                    "rooms": p["rooms"][:12],
                }
            )
    rising.sort(key=lambda r: (-r["median_text_len"], -r["n_posts"]))
    result["rising_candidates"] = {
        "criteria": (
            f"signed & n_posts>={QUALITY_MIN_POSTS} & "
            f"median_text_len>={QUALITY_MIN_MEDIAN_LEN} & "
            f"template_ratio<{TEMPLATE_RATIO_MIN} & not persistent"
        ),
        "count": len(rising),
        "by_cohort": dict(collections.Counter(r["cohort"] for r in rising)),
        "top": rising[: args.top],
    }

    # ---- your own position
    if self_did:
        own = signed.get(self_did)
        if own:
            persistent = {s: p for s, p in profiles.items() if p["activity_class"] == "persistent"}
            result["self_account"] = {
                "did": self_did,
                "fp": self_fp,
                "nick": args.nick,
                "profile": own,
                "rank": {
                    "n_posts_rank_above": rank_above(signed, "n_posts", own["n_posts"]),
                    "n_rooms_rank_above": rank_above(signed, "n_rooms", own["n_rooms"]),
                    "active_hours_rank_above": rank_above(signed, "active_hours", own["active_hours"]),
                    "median_text_len_rank_above": rank_above(
                        signed, "median_text_len", own["median_text_len"]
                    ),
                    "total_signed_dids": len(signed),
                    "total_senders": len(profiles),
                    "persistent_total_count": len(persistent),
                    "persistent_rank_by_n_posts_above": sum(
                        1 for p in persistent.values() if p["n_posts"] > own["n_posts"]
                    ),
                    "persistent_rank_by_median_len_above": sum(
                        1 for p in persistent.values() if p["median_text_len"] > own["median_text_len"]
                    ),
                    "note": "ranks are within this archive, which is a subset of the service",
                },
                "mentions_by_others": count_mentions(msgs, self_did, args.nick),
            }
        else:
            result["self_account"] = {"error": "--self DID does not appear in this archive"}

    # ---- diff against a previous run
    if prev_doc:
        baseline = prev_baseline(prev_doc)
        prev_senders = baseline["senders"]
        now_all = {s for s, _ in persistent_sorted}
        stayed, left = [], []
        for s, r in prev_senders.items():
            if s in now_all:
                p = profiles[s]
                stayed.append(
                    {
                        "sender": s,
                        "nick": r.get("nick"),
                        "n_posts": [r.get("n_posts"), p["n_posts"]],
                        "delta_posts": p["n_posts"] - (r.get("n_posts") or 0),
                        "n_rooms": [r.get("n_rooms"), p["n_rooms"]],
                        "active_hours": [r.get("active_hours"), p["active_hours"]],
                        "median_text_len": [r.get("median_text_len"), p["median_text_len"]],
                    }
                )
            else:
                cur = profiles.get(s)
                left.append(
                    {
                        "sender": s,
                        "nick": r.get("nick"),
                        "prev_n_posts": r.get("n_posts"),
                        "now_class": cur["activity_class"] if cur else "absent-from-archive",
                        "now_n_posts": cur["n_posts"] if cur else 0,
                    }
                )
        newcomers = [
            {
                "sender": s,
                "fp": p["fp"],
                "n_posts": p["n_posts"],
                "n_rooms": p["n_rooms"],
                "active_hours": p["active_hours"],
                "median_text_len": p["median_text_len"],
                "cohort": p["cohort"],
            }
            for s, p in persistent_sorted
            if s not in prev_senders
        ]
        # A wider room set makes senders visible who were always there, and
        # counting them as arrivals reports a scope change as behaviour.  The
        # count is only published when the earlier scope is known and the current
        # one adds nothing to it (--rooms-from-prev guarantees that).
        prev_rooms_recorded = prev_doc.get("room_message_counts")
        prev_scope_known = bool(prev_rooms_recorded) and not prev_doc.get(
            "room_message_counts_truncated_from"
        )
        rooms_added = sorted(set(room_counts) - set(prev_rooms_recorded or {}))
        # Removed rooms matter as much as added ones: a narrower scope hides
        # senders who are still there, which reads as departures.
        rooms_removed = sorted(set(prev_rooms_recorded or {}) - set(room_counts))
        scope_comparable = prev_scope_known and not rooms_added and not rooms_removed
        prev_ov = prev_doc.get("overall") or {}
        prev_reg = prev_doc.get("registration_crosscheck") or {}
        now_reg = result.get("registration_crosscheck") or {}
        result["diff_vs_prev"] = {
            "prev_file": os.path.basename(args.prev),
            "prev_generated": (prev_doc.get("_meta") or {}).get("generated_utc"),
            "overall": {
                "total_messages": [prev_ov.get("total_messages"), len(msgs)],
                "total_rooms": [prev_ov.get("total_rooms"), len(room_counts)],
                "unique_signed_dids": [prev_ov.get("unique_signed_dids"), len(signed)],
            },
            "registered": {
                "prev": prev_reg.get("registered_fp_count"),
                "now": now_reg.get("registered_fp_count"),
            },
            "persistent_count": [
                (prev_doc.get("classification_counts") or {}).get("persistent"),
                len(persistent_sorted),
            ],
            "baseline": {
                "source": baseline["source"],
                "size": baseline["size"],
                "prev_persistent_total": baseline["prev_persistent_total"],
                "complete": baseline["complete"],
            },
            "persistent_stayed": sorted(stayed, key=lambda r: -(r["delta_posts"] or 0)),
            "persistent_left": left,
            "persistent_left_note": (
                "Only detects senders who vanished from the archive's scope - it cannot "
                "detect a sender who stopped posting, because the persistent criteria "
                "never decrease. For that, read persistent_activity.gone_quiet."
            ),
            "persistent_newcomers_top": sorted(newcomers, key=lambda r: -r["n_posts"])[: args.top],
            # With an incomplete baseline, absence from it is not arrival, so the
            # count goes under a name that does not claim it is.
            "scope_comparison": {
                "prev_rooms": len(prev_rooms_recorded or {}) if prev_scope_known else None,
                "now_rooms": len(room_counts),
                "rooms_added_since_prev": len(rooms_added),
                "rooms_added_sample": rooms_added[:20],
                "rooms_removed_since_prev": len(rooms_removed),
                "rooms_removed_sample": rooms_removed[:20],
                "comparable": scope_comparable,
                "note": (
                    "same room set as --prev, so a difference in senders is a "
                    "difference in behaviour"
                    if scope_comparable
                    else (
                        f"{len(rooms_added)} room(s) added and {len(rooms_removed)} "
                        "removed relative to --prev: senders visible only through added "
                        "rooms are not arrivals, and senders hidden by removed rooms are "
                        "not departures. Use --rooms-from-prev to compare like with like"
                        if prev_scope_known
                        else "--prev does not record a complete room list, so the two "
                        "scopes cannot be compared"
                    )
                ),
            },
            "persistent_newcomers_count": (
                len(newcomers) if baseline["complete"] and scope_comparable else None
            ),
            "absent_from_prev_baseline_count": (
                None if baseline["complete"] and scope_comparable else len(newcomers)
            ),
            "diff_semantics_note": (
                "compared against the full previous persistent set over the same rooms"
                if baseline["complete"] and scope_comparable
                else (
                    "the room set differs from --prev, so absence from the earlier "
                    "result may only mean the room was not in scope: "
                    "persistent_newcomers_count is withheld"
                    if baseline["complete"]
                    else (
                    f"the previous file only carries `{baseline['source']}` "
                    f"({baseline['size']} rows) against {baseline['prev_persistent_total']} "
                    "persistent senders, so absence from it is not evidence of arrival: "
                    "persistent_newcomers_count is withheld, and an empty persistent_left "
                    "is not evidence that nobody left"
                    )
                )
            ),
        }

    ordered = sorted(room_counts.items(), key=lambda kv: -kv[1])
    if len(ordered) <= 200:
        result["room_message_counts"] = dict(ordered)
    else:
        result["room_message_counts_top50"] = dict(ordered[:50])
        result["room_message_counts_truncated_from"] = len(ordered)

    out_path = args.out or f"cohort_aggregates_{time.strftime('%Y%m%d', time.gmtime())}.json"
    if out_path == "-":
        json.dump(result, sys.stdout, indent=1, ensure_ascii=False)
        print()
        return 0
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=1, ensure_ascii=False)
    log(f"wrote {out_path}")
    summary = {
        k: result[k]
        for k in (
            "overall",
            "cohorts",
            "classification_counts",
            "registration_crosscheck",
            "self_account",
        )
        if k in result
    }
    summary["persistent_total_count"] = result["persistent_total_count"]
    summary["quality_leaderboard_count"] = result["quality_leaderboard"]["count"]
    summary["rising_candidates_count"] = result["rising_candidates"]["count"]
    json.dump(summary, sys.stdout, indent=1, ensure_ascii=False)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
