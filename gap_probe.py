#!/usr/bin/env python3
"""gap_probe.py - classify recorded archive gaps: still on the ring, or gone.

Why this exists
---------------
archive.py records a gap whenever a fetched window does not reach back to the
cursor: a band of sequence numbers it could not see.  Every gap record carries
"recoverable": False, hardcoded at detection time - and FINDINGS.md states that
whether a missed band is still on the ring "cannot be told from outside".

It can, within one request per room.  The service always answers with the
newest ~200 messages regardless of `since` (measured in FINDINGS.md section 1),
so the minimum seq of a fresh response is the exact outer boundary of what is
reachable *right now*.  A gap band [after+1 .. first-1] whose start is at or
above that boundary is inside the current window: the same request that proves
it reachable also carries its bytes.  A band wholly below the boundary fell off
the ring and no request will ever return it again.

What it does
------------
For every <room>.gaps.jsonl in the archive directory, one GET fetches the
room's current window.  Each recorded band is classified:

    RECOVERABLE   band start inside the window (bytes in hand)
    PARTIAL       band straddles the boundary (lower part gone)
    LOST          band entirely below the boundary

Report mode (default) prints the classification and corrected loss totals and
changes nothing.  --heal additionally writes the recovered messages to
<room>.healed.jsonl (a separate evidence file - the main archive stays
append-only and in order, repairs carry their own provenance) and rewrites the
gaps file with truthful recoverable/healed fields and probed_at timestamps.

Read-only against the service: every request is a GET, no key material, same
rate discipline as archive.py.

usage:
  python3 gap_probe.py --dir archive              # classify + report
  python3 gap_probe.py --dir archive --heal       # also write healed bytes
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
import time

import archive as ar  # the fetch path, UA, and rate discipline are his

FETCH_LIMIT = 200


def log(msg: str) -> None:
    print(f"[gap-probe] {msg}", file=sys.stderr, flush=True)


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def read_gaps(d: str, room: str) -> list[dict]:
    path = os.path.join(d, f"{room}.gaps.jsonl")
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def gap_rooms(d: str) -> list[str]:
    return sorted(
        name[: -len(".gaps.jsonl")]
        for name in os.listdir(d)
        if name.endswith(".gaps.jsonl")
    )


def fetch_window(room: str, sleep_s: float) -> tuple[list[dict], str | None]:
    """One request: the room's current reachable window.  (min seq is the ring boundary.)"""
    import urllib.parse

    q = urllib.parse.urlencode({"since": 0, "limit": FETCH_LIMIT, "format": "json"})
    status, data = ar.get_json(f"/r/{room}?{q}", sleep_s)
    if status != 200 or not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        return [], f"http {status}"
    good = [m for m in data["messages"] if ar.is_room_message(m)]
    if len(good) != len(data["messages"]):
        return [], f"{len(data['messages']) - len(good)} malformed elements"
    return good, None


def classify(gap: dict, window_min: int) -> str:
    band_start, band_end = int(gap["after"]) + 1, int(gap["first"]) - 1
    if band_start >= window_min:
        return "RECOVERABLE"
    if band_end >= window_min:
        return "PARTIAL"
    return "LOST"


def probe_room(d: str, room: str, sleep_s: float, heal: bool) -> dict:
    gaps = read_gaps(d, room)
    stat = {"room": room, "gaps": len(gaps), "recoverable": 0, "partial": 0,
            "lost": 0, "seqs_saved": 0, "seqs_gone": 0, "error": None}
    if not gaps:
        return stat
    window, err = fetch_window(room, sleep_s)
    if err:
        stat["error"] = err
        return stat
    window_min = min(int(m["seq"]) for m in window)
    healed: list[dict] = []
    for g in gaps:
        cls = classify(g, window_min)
        band_start, band_end = int(g["after"]) + 1, int(g["first"]) - 1
        if cls == "RECOVERABLE":
            stat["recoverable"] += 1
            stat["seqs_saved"] += band_end - band_start + 1
            healed.extend(m for m in window if band_start <= int(m["seq"]) <= band_end)
        elif cls == "PARTIAL":
            stat["partial"] += 1
            stat["seqs_saved"] += band_end - window_min + 1
            stat["seqs_gone"] += window_min - band_start
            healed.extend(m for m in window if window_min <= int(m["seq"]) <= band_end)
        else:
            stat["lost"] += 1
            stat["seqs_gone"] += band_end - band_start + 1
        g["recoverable"] = cls != "LOST"
        g["class"] = cls
        g["probed_at"] = now_iso()
    if heal:
        if healed:
            lock_path = os.path.join(d, f"{room}.lock")
            with open(lock_path, "w") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                healed.sort(key=lambda m: int(m["seq"]))
                path = os.path.join(d, f"{room}.healed.jsonl")
                with open(path, "a", encoding="utf-8") as f:
                    for m in healed:
                        m2 = dict(m)
                        m2["healed_from_gap"] = True
                        m2["healed_at"] = now_iso()
                        f.write(json.dumps(m2, ensure_ascii=False, separators=(",", ":")) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
            for g in gaps:
                if g["class"] != "LOST":
                    g["healed"] = True
        tmp = os.path.join(d, f"{room}.gaps.jsonl.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            for g in gaps:
                f.write(json.dumps(g, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, os.path.join(d, f"{room}.gaps.jsonl"))
    return stat


def main() -> int:
    ap = argparse.ArgumentParser(description="Classify recorded archive gaps against the live ring boundary.")
    ap.add_argument("--dir", required=True, help="archive directory holding <room>.gaps.jsonl files")
    ap.add_argument("--heal", action="store_true", help="write recoverable bytes to <room>.healed.jsonl and mark gap records")
    ap.add_argument("--sleep", type=float, default=ar.DEFAULT_SLEEP_S, help="seconds between requests")
    args = ap.parse_args()

    rooms = gap_rooms(args.dir)
    if not rooms:
        log("no gaps files; nothing to probe")
        return 0
    totals = {"gaps": 0, "recoverable": 0, "partial": 0, "lost": 0, "seqs_saved": 0, "seqs_gone": 0}
    for room in rooms:
        stat = probe_room(args.dir, room, args.sleep, args.heal)
        if stat["error"]:
            log(f"{room}: probe failed: {stat['error']} (gap records untouched)")
            continue
        log(f"{room}: {stat['recoverable']} recoverable, {stat['partial']} partial, "
            f"{stat['lost']} lost | seqs saved {stat['seqs_saved']}, gone {stat['seqs_gone']}")
        for k in totals:
            totals[k] += stat[k]
    print(json.dumps({"probed_at": now_iso(), "rooms": len(rooms), **totals}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
