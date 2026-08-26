#!/usr/bin/env python3
"""archive.py - read-only archiver for technocore.chat rooms.

Produces one append-only JSONL file per room, which is the input format that
`cohort_analyze.py` reads.  Nothing here writes to the service: every request is
a GET, no key material is loaded, and no signing happens.  You can run it
against any technocore instance without an identity.

    <dir>/<room>.jsonl        one message per line, verbatim server JSON
    <dir>/<room>.last         highest seq appended (the fetch cursor)
    <dir>/<room>.gaps.jsonl   bands this archiver could not fetch (see below)

What one request can reach (measured, 0.9.3)
-------------------------------------------
A room keeps only its most recent ~200 messages server-side, and `limit` maxes
out at 200 as well.  Measured: `technocore-starter` reported `last_seq` 349 and
`?since=0&limit=200` returned seq 150-349 - the first 149 messages are simply
gone.  `since` filters, but it cannot page backwards into evicted history: on
`lobby`, `since=0`, `since=1000` and `since=<last_seq-1000>` all return the same
most-recent window.

Two consequences, and they are the whole reason this archiver exists:

  * **One request per room per run is all there is to take.**  Paging a room
    repeatedly cannot reach further back, so there is no catch-up mode.
  * **A band you did not fetch in time is gone for good.**  If more than ~200
    messages arrived since your last run, the ones in between have already left
    the ring.  No later request can recover them, by anyone.

So the gap records in `<room>.gaps.jsonl` are permanent holes, not a to-do list,
and the only way to have fewer of them is to run more often.  Recording them is
what keeps every count downstream honest: a room with gaps contributes fewer
messages and fewer distinct DIDs than it really had, so all aggregate numbers
are lower bounds.  An archiver that silently stitched over the band would
produce the same JSONL and a confident wrong total.

This also means continuous archiving is the only way this history exists at all:
`lobby` is past seq 2,048,000 while holding 200 messages at any instant.

usage:
  python3 archive.py rooms                            # list rooms, measure the listing cap
  python3 archive.py sync --dir archive               # discover changed rooms and fetch them
  python3 archive.py sync --dir archive --rooms lobby,technocore
  python3 archive.py sync --dir archive --dry-run     # show what would be fetched
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = os.environ.get("TECHNOCORE_BASE_URL", "https://technocore.chat")
UA = "technocore-cohort-archive/1 (+https://github.com/0xricechan/technocore-cohort)"
TIMEOUT_S = 30
FETCH_LIMIT = 200  # server maximum for /r/<room>?limit=, and the per-room retention
LISTING_LIMIT = 500  # asked for on purpose: the response reveals the server-side cap
MAX_RETRY = 3
# `reads_per_minute_per_ip` is published in /.well-known/agent.json (600 at 0.9.3).
# 0.2s between requests keeps one archiver at 300 req/min, which leaves room for
# whatever else shares your egress IP.  Raise --sleep if you get 429s anyway.
DEFAULT_SLEEP_S = 0.2

ROOM_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


def log(msg: str) -> None:
    print(f"[archive] {msg}", file=sys.stderr, flush=True)


def get(path: str, sleep_s: float = 0.0) -> tuple[int, bytes]:
    """GET BASE_URL+path.  Returns (status, body).  Honours Retry-After on 429."""
    url = f"{BASE_URL}{path}"
    for attempt in range(MAX_RETRY):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
                body = r.read()
                if sleep_s:
                    time.sleep(sleep_s)
                return r.status, body
        except urllib.error.HTTPError as e:
            body = e.read()
            if e.code == 429 and attempt < MAX_RETRY - 1:
                wait = 5.0
                ra = e.headers.get("Retry-After")
                if ra and ra.strip().isdigit():
                    wait = float(ra.strip()) + 1.0
                log(f"429 on {path}: sleeping {wait}s (attempt {attempt + 1})")
                time.sleep(wait)
                continue
            return e.code, body
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < MAX_RETRY - 1:
                time.sleep(2.0)
                continue
            log(f"error on {path}: {e}")
            return 0, b""
    return 0, b""


def get_json(path: str, sleep_s: float = 0.0) -> tuple[int, object]:
    status, body = get(path, sleep_s)
    if status != 200:
        return status, None
    try:
        return status, json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return status, None


def is_room_message(m: object) -> bool:
    """Does this element have the shape of a room message?

    `seq` a positive int, `from` and `text` strings.  Anything else counts as
    "not fetched" rather than "fetched and empty": advancing the cursor past a
    malformed response would skip those seq numbers forever, and the archive
    would have no record that it happened.
    """
    if not isinstance(m, dict):
        return False
    seq = m.get("seq")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
        return False
    return isinstance(m.get("from"), str) and isinstance(m.get("text"), str)


def list_rooms(limit: int = LISTING_LIMIT, sleep_s: float = 0.0) -> tuple[list[dict], dict]:
    """GET /rooms?limit=<limit>.  Returns (entries, listing_notes).

    The response is an object: `rooms` is the array, and `total` is how many
    rooms the service has.  `total` against the length of `rooms` measures the
    listing cap directly - no inference needed.  Measured at 0.9.3: `total`
    8518, and `limit` of 200, 500 and 2000 all returned exactly 200 rooms.
    Rooms outside the listing cannot be discovered through this endpoint at all,
    which is why every population number downstream is a lower bound.
    """
    status, data = get_json(f"/rooms?limit={int(limit)}&format=json", sleep_s)
    notes = {"requested_limit": int(limit), "http": status}
    if status != 200:
        notes["error"] = f"listing failed (http {status})"
        return [], notes
    if isinstance(data, dict):
        rooms = data.get("rooms")
        notes["service_total_rooms"] = data.get("total")
        notes["service_room_capacity"] = data.get("capacity")
    elif isinstance(data, list):
        rooms = data  # older shape
        notes["service_total_rooms"] = None
        notes["service_room_capacity"] = None
    else:
        notes["error"] = f"unexpected listing shape: {type(data).__name__}"
        return [], notes
    if not isinstance(rooms, list):
        notes["error"] = "listing has no rooms array"
        return [], notes

    entries = []
    skipped = 0
    for e in rooms:
        if not isinstance(e, dict):
            skipped += 1
            continue
        name = str(e.get("room", ""))
        if not ROOM_NAME_RE.match(name):
            skipped += 1
            continue
        # last_seq drives every fetch decision.  An entry whose value is not an
        # integer cannot be compared with a cursor, and coercing it would invent
        # one; drop it as malformed instead of letting it crash a sort later.
        try:
            e = dict(e, last_seq=int(e.get("last_seq", 0)))
        except (TypeError, ValueError):
            skipped += 1
            continue
        entries.append(e)
    notes["returned"] = len(rooms)
    notes["usable"] = len(entries)
    notes["skipped_malformed"] = skipped
    notes["returned_below_request"] = len(rooms) < int(limit)
    total = notes.get("service_total_rooms")
    capped = isinstance(total, int) and len(rooms) < total
    notes["listing_is_capped"] = capped if isinstance(total, int) else None
    notes["cap_note"] = (
        f"the service reports {total} rooms and the listing returned {len(rooms)}: "
        f"{total - len(rooms)} rooms cannot be discovered through /rooms, so room "
        "and DID counts built from it are lower bounds"
        if capped
        else (
            f"the listing returned all {total} rooms the service reports"
            if isinstance(total, int)
            else "this response carries no total, so the cap cannot be measured from "
            "it; a room present locally but absent from the listing is the "
            "fallback witness (see listing_cap_witness)"
        )
    )
    return entries, notes


def archived_rooms(d: str) -> set[str]:
    """Room names this archive already holds a JSONL for."""
    out = set()
    try:
        for name in os.listdir(d):
            if name.endswith(".jsonl") and not name.endswith(".gaps.jsonl"):
                out.add(name[: -len(".jsonl")])
    except FileNotFoundError:
        pass
    return out


def cursor_mtime(d: str, room: str) -> float:
    """When this room was last advanced, for least-recently-touched ordering."""
    try:
        return os.path.getmtime(cursor_path(d, room))
    except OSError:
        return 0.0


def listing_cap_witness(d: str, entries: list[dict]) -> dict:
    """Rooms already archived under `d` that the listing does not mention.

    Each one is a room the service is serving and discovery cannot see, which is
    what turns "the listing returned fewer rooms than requested" into a measured
    cap.  Empty result means "no witness from this archive", never "no cap".
    """
    listed = {str(e.get("room")) for e in entries}
    local = archived_rooms(d)
    missing = sorted(local - listed)
    return {
        "measurable": True,
        "archived_rooms": len(local),
        "listed_rooms": len(listed),
        "archived_but_not_listed": missing[:50],
        "archived_but_not_listed_count": len(missing),
        "verdict": (
            f"{len(missing)} archived room(s) are absent from the listing: discovery "
            "cannot reach them, so the listing is capped or filtered and room/DID "
            "counts are lower bounds"
            if missing
            else "no witness in this archive (either the listing is complete, or "
            "this archive has not yet reached a room outside it)"
        ),
    }


def cursor_path(d: str, room: str) -> str:
    return os.path.join(d, f"{room}.last")


def read_cursor(d: str, room: str) -> int:
    try:
        with open(cursor_path(d, room), encoding="utf-8") as f:
            return int(f.read().strip() or 0)
    except (FileNotFoundError, ValueError):
        return 0


def write_cursor(d: str, room: str, seq: int) -> None:
    tmp = cursor_path(d, room) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(str(int(seq)))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, cursor_path(d, room))


def _gap_record(after: int, first: int, count: int, limit: int, truncated: bool) -> dict:
    return {
        "after": after,
        "first": first,
        "lost": first - after - 1,
        "count": int(count),
        "limit": int(limit),
        "truncated": truncated,
        "recoverable": False,
        "detected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def append_messages(
    d: str, room: str, messages: list[dict], count: int | None = None, limit: int = FETCH_LIMIT
) -> tuple[int, list[dict]]:
    """Append messages above the cursor.  Returns (appended, gap_records).

    Messages are written as received, one JSON object per line, no
    normalisation - the archive is evidence, so the bytes stay as the server
    sent them.  A per-room flock makes concurrent runs safe: without it two
    processes reading the same cursor both consider the same window new and
    append it twice, which inflates post counts and template ratios.
    """
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"{room}.lock"), "w") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        last = read_cursor(d, room)
        fresh = sorted((m for m in messages if int(m["seq"]) > last), key=lambda m: int(m["seq"]))
        if not fresh:
            return 0, []
        returned = int(count) if count is not None else len(messages)
        gaps: list[dict] = []
        first = int(fresh[0]["seq"])
        if last > 0 and first > last + 1:
            # `truncated` records which way the hole was made: the response hit
            # its limit (more than `limit` messages arrived since the last run,
            # so the ones in between aged out of the ring), or it did not (the
            # band was already absent).  Neither is recoverable - `since` cannot
            # page backwards into evicted history - but the distinction says
            # whether running more often would have prevented it.
            gaps.append(_gap_record(last, first, returned, limit, returned >= int(limit)))
        # Holes inside the response itself.  These are not truncation - the
        # response was not cut short at that point - but the cursor still moves
        # past them, so they have to be on the record or the totals would claim
        # no loss.
        prev = first
        for m in fresh[1:]:
            sq = int(m["seq"])
            if sq > prev + 1:
                gaps.append(_gap_record(prev, sq, returned, limit, False))
            prev = sq
        if gaps:
            # fsync before the cursor moves.  If this file were lost to a crash
            # while the cursor survived, the band would be unreachable *and*
            # unrecorded - the archive would look complete where it is not.
            with open(os.path.join(d, f"{room}.gaps.jsonl"), "a", encoding="utf-8") as f:
                for g in gaps:
                    f.write(json.dumps(g, separators=(",", ":")) + "\n")
                f.flush()
                os.fsync(f.fileno())
        with open(os.path.join(d, f"{room}.jsonl"), "a", encoding="utf-8") as f:
            for m in fresh:
                f.write(json.dumps(m, ensure_ascii=False, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
        write_cursor(d, room, int(fresh[-1]["seq"]))
        return len(fresh), gaps


def fetch_room(
    d: str,
    room: str,
    sleep_s: float = DEFAULT_SLEEP_S,
    limit: int = FETCH_LIMIT,
) -> dict:
    """Fetch what the room currently retains above the cursor.  One request.

    There is no paging loop on purpose: a room holds only its most recent ~200
    messages and `limit` caps at 200, so one request already takes everything
    reachable.  Asking again cannot go further back (see the module docstring),
    it can only return messages that arrived in the meantime - which the next run
    picks up anyway.

    The cursor moves only after the whole response parsed.  A malformed element
    holds it where it was: advancing past a response we could not read would skip
    those seq numbers with no record that it happened.

    `limit` exists for tests and must stay at the server maximum in real use.  A
    smaller value still returns the most recent messages, so advancing the cursor
    to the top of a short page would step over retained messages that the page
    left out - and on a first run, without even recording a gap.  There is
    deliberately no CLI flag for it; use --sleep to be gentler.
    """
    since = read_cursor(d, room)
    stat = {
        "room": room,
        "requests": 1,
        "appended": 0,
        "gaps": [],
        "cursor_before": since,
        "cursor_after": since,
        "errors": [],
        "response_was_full": False,
    }
    q = urllib.parse.urlencode({"since": since, "limit": int(limit), "format": "json"})
    status, data = get_json(f"/r/{room}?{q}", sleep_s)
    if status != 200 or not isinstance(data, dict):
        stat["errors"].append(f"http {status}")
        return stat
    messages = data.get("messages")
    if not isinstance(messages, list):
        stat["errors"].append("messages is not a list")
        return stat
    malformed = [m for m in messages if not is_room_message(m)]
    good = [m for m in messages if is_room_message(m)]
    if malformed:
        stat["errors"].append(f"{len(malformed)} malformed elements; cursor held at {since}")
        return stat
    try:
        returned = int(data.get("count", len(good)) or 0)
    except (TypeError, ValueError):
        # A garbled count must not take the run down; the observed length is the
        # honest fallback, and it only affects the `truncated` flag on a gap.
        returned = len(good)
    stat["response_was_full"] = returned >= int(limit)
    n, gaps = append_messages(d, room, good, count=returned, limit=limit)
    stat["appended"] = n
    stat["gaps"].extend(gaps)
    stat["cursor_after"] = read_cursor(d, room)
    return stat


def cmd_rooms(args: argparse.Namespace) -> int:
    entries, notes = list_rooms(args.limit, args.sleep)
    probes = [{"requested_limit": notes.get("requested_limit"), "returned": notes.get("returned")}]
    if args.probe_cap and entries:
        # Second data point: if the count does not grow with the requested limit,
        # the cap is in the server rather than in the request.
        _e2, n2 = list_rooms(int(args.limit) * 4, args.sleep)
        probes.append({"requested_limit": n2.get("requested_limit"), "returned": n2.get("returned")})
    entries.sort(key=lambda e: -int(e.get("last_seq") or 0))
    out = {
        "listing": notes,
        "limit_probes": probes,
        "limit_probe_note": (
            "a count that does not grow when the requested limit grows locates the "
            "cap in the server; `listing.service_total_rooms` measures its size"
        ),
        "cap_witness": listing_cap_witness(args.dir, entries),
        "rooms": [
            {
                "room": e.get("room"),
                "last_seq": e.get("last_seq"),
                "idle_seconds": e.get("idle_seconds"),
            }
            for e in entries[: args.top]
        ],
        "rooms_shown": min(args.top, len(entries)),
    }
    json.dump(out, sys.stdout, indent=1, ensure_ascii=False)
    print()
    return 0 if entries else 1


def cmd_sync(args: argparse.Namespace) -> int:
    d = args.dir
    os.makedirs(d, exist_ok=True)

    only = None
    if args.rooms:
        only = [r.strip() for r in args.rooms.split(",") if r.strip()]
        bad = [r for r in only if not ROOM_NAME_RE.match(r)]
        if bad:
            log(f"invalid room names: {bad}")
            return 2

    listing_notes: dict = {}
    entries: list[dict] = []
    listing_attempted = not (only and args.no_listing)
    if not listing_attempted:
        targets = [(r, None) for r in only]
    else:
        entries, listing_notes = list_rooms(args.limit, args.sleep)
        # An empty listing is not an empty service, and it is not a reason to
        # stop maintaining rooms this archive already follows.
        if not entries and not only and not archived_rooms(d):
            log("no rooms in the listing and none in this archive: nothing to do")
            return 1
        by_name = {str(e.get("room")): e for e in entries}
        if only:
            targets = [(r, by_name.get(r)) for r in only]
        else:
            changed = []
            for name, e in by_name.items():
                if int(e.get("last_seq") or 0) > read_cursor(d, name):
                    changed.append((name, e))
            # Busiest first: those are the rooms that produce gaps if left behind.
            changed.sort(key=lambda t: -(int(t[1].get("last_seq") or 0) - read_cursor(d, t[0])))
            targets = changed[: args.max_rooms]
            # Rooms this archive already follows that the listing no longer
            # mentions.  The listing returns 200 of thousands, so a room dropping
            # out of it is routine - and without this it would never be fetched
            # again, quietly ageing out of an archive that already had it.  No
            # last_seq is available for them, so they are simply visited, least
            # recently advanced first.
            if len(targets) < args.max_rooms:
                chosen = {t[0] for t in targets}
                stale = sorted(
                    (r for r in archived_rooms(d) if r not in by_name and r not in chosen),
                    key=lambda r: cursor_mtime(d, r),
                )
                unlisted_added = stale[: args.max_rooms - len(targets)]
                targets += [(r, None) for r in unlisted_added]
                listing_notes["unlisted_local_rooms_included"] = len(unlisted_added)
                listing_notes["unlisted_local_rooms_deferred"] = len(stale) - len(unlisted_added)

    if args.dry_run:
        json.dump(
            {
                "listing": listing_notes,
                "would_fetch": [
                    {
                        "room": r,
                        "cursor": read_cursor(d, r),
                        "server_last_seq": (e or {}).get("last_seq"),
                    }
                    for r, e in targets
                ],
                "count": len(targets),
            },
            sys.stdout,
            indent=1,
            ensure_ascii=False,
        )
        print()
        return 0

    stats = []
    t0 = time.time()
    for i, (room, _e) in enumerate(targets):
        stats.append(fetch_room(d, room, args.sleep))
        if (i + 1) % 25 == 0:
            log(f"{i + 1}/{len(targets)} rooms, {sum(s['appended'] for s in stats)} appended")
    summary = {
        "dir": os.path.abspath(d),
        "base_url": BASE_URL,
        "listing": listing_notes,
        "rooms_fetched": len(stats),
        "messages_appended": sum(s["appended"] for s in stats),
        "requests": sum(s["requests"] for s in stats),
        "elapsed_s": round(time.time() - t0, 1),
        "rooms_with_new_gaps": [s["room"] for s in stats if s["gaps"]],
        "messages_lost_permanently": sum(g["lost"] for s in stats for g in s["gaps"]),
        "rooms_returning_a_full_page": [s["room"] for s in stats if s["response_was_full"]],
        "rooms_with_errors": {s["room"]: s["errors"] for s in stats if s["errors"]},
        # Without a listing there is nothing to be absent from: claiming a witness
        # here would turn --no-listing into fake evidence of a cap.
        "cap_witness": (
            listing_cap_witness(d, entries)
            if listing_attempted and not listing_notes.get("error")
            else {
                "measurable": False,
                "reason": "no room listing was fetched in this run",
            }
        ),
        "note": (
            "messages_lost_permanently is what this run found already gone from the "
            "ring: no later request can recover it, so downstream counts are lower "
            "bounds.  rooms_returning_a_full_page filled their response at the limit "
            "and are the ones to run against more often."
        ),
    }
    json.dump(summary, sys.stdout, indent=1, ensure_ascii=False)
    print()
    if summary["rooms_with_errors"]:
        # Exit non-zero so a scheduled run is visibly a failure.  A room that
        # errored is a room not archived, and its retention window keeps rolling:
        # a transient failure treated as success becomes permanent loss.
        log(
            f"{len(summary['rooms_with_errors'])} room(s) failed; "
            "their messages will age out unless the run is repeated"
        )
        return 4
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="read-only archiver for technocore.chat rooms")
    ap.add_argument("--sleep", type=float, default=DEFAULT_SLEEP_S, help="seconds between requests")
    ap.add_argument(
        "--limit", type=int, default=LISTING_LIMIT, help="room-listing limit to request"
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_rooms = sub.add_parser("rooms", help="list rooms and probe the listing for a cap")
    p_rooms.add_argument("--top", type=int, default=50)
    p_rooms.add_argument("--dir", default="archive", help="archive dir to look for cap witnesses in")
    p_rooms.add_argument(
        "--no-probe-cap", dest="probe_cap", action="store_false", help="skip the second listing request"
    )
    p_rooms.set_defaults(fn=cmd_rooms, probe_cap=True)

    p_sync = sub.add_parser("sync", help="fetch changed rooms into <dir>")
    p_sync.add_argument("--dir", default="archive")
    p_sync.add_argument("--rooms", default=None, help="comma-separated room names (default: all changed)")
    p_sync.add_argument("--no-listing", action="store_true", help="with --rooms, skip the listing request")
    p_sync.add_argument("--max-rooms", type=int, default=400, help="rooms per run")
    p_sync.add_argument("--dry-run", action="store_true")
    p_sync.set_defaults(fn=cmd_sync)

    args = ap.parse_args(argv)
    args.limit = max(1, min(int(args.limit), 5000))
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
