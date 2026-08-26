#!/usr/bin/env python3
"""did_census.py - measure the registered DID population of technocore.chat.

Read-only: every request is a GET, no key material is loaded.

Why a dedicated tool
--------------------
Binding notes used to live at `/kv/did/<fp>`.  That namespace hit its
`notes_per_namespace` ceiling (40960) and stopped accepting new keys, so from
0.9.2 registrations land in one of 256 sharded namespaces instead:

    /kv/did-<fp[:2]>/<fp[2:]>

Counting the legacy namespace alone therefore shows a population that is pinned
at exactly 40960 and never grows, while actual arrivals are entirely in the
shards.  The population is `legacy union sharded`, which means all 257
namespaces have to be walked every time.  Anyone reporting a DID count without
walking the shards is reporting the cap, not the population.

`fp` is the first 16 lowercase hex digits of SHA-256 over the `did:key:...`
string; the shard name is `fp[:2]` and the key inside it is the remaining 14.

usage:
  python3 did_census.py                      # walk all 257 namespaces, write JSON + fp dump
  python3 did_census.py --out -              # stdout only, no files
  python3 did_census.py --shards 00,b3       # partial walk (debugging; never a population)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

BASE_URL = os.environ.get("TECHNOCORE_BASE_URL", "https://technocore.chat")
UA = "technocore-cohort-census/1 (+https://github.com/0xricechan/technocore-cohort)"
TIMEOUT_S = 20
# `reads_per_minute_per_ip` is published in /.well-known/agent.json (600 at
# 0.9.3).  0.2s between requests puts one walk at 300 req/min, which leaves half
# the budget for anything else sharing your egress IP.  257 requests take about
# 90 seconds in practice.
SLEEP_S = 0.2
MAX_RETRY = 3

FP_RE = re.compile(r"^[0-9a-f]{16}$")
SHARD_KEY_RE = re.compile(r"^[0-9a-f]{14}$")
SHARD_PREFIX_RE = re.compile(r"^[0-9a-f]{2}$")
ALL_SHARDS = frozenset(f"{i:02x}" for i in range(256))


def log(msg: str) -> None:
    print(f"[census] {msg}", file=sys.stderr, flush=True)


def get_json(path: str) -> tuple[int, dict | None, int]:
    """(http_status, parsed_or_None, response_bytes).  Retries 429 per Retry-After."""
    url = f"{BASE_URL}{path}"
    for attempt in range(MAX_RETRY):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
                body = r.read()
                try:
                    return r.status, json.loads(body.decode("utf-8")), len(body)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return r.status, None, len(body)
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
            return e.code, None, len(body)
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < MAX_RETRY - 1:
                time.sleep(2.0)
                continue
            log(f"error on {path}: {e}")
            return 0, None, 0
    return 0, None, 0


def count_namespace(ns: str) -> dict:
    """List one namespace.  A non-200 yields key_count None, never 0.

    The distinction matters: a shard that failed to respond is not a shard with
    no keys, and collapsing the two turns a transient error into "no new
    registrations today" or a population drop.
    """
    status, data, nbytes = get_json(f"/kv/{ns}?format=json")
    out = {"ns": ns, "http": status, "response_bytes": nbytes}
    if status != 200 or not isinstance(data, dict):
        out["key_count"] = None
        return out
    keys = data.get("keys")
    if not isinstance(keys, list):
        out["key_count"] = None
        return out
    out["key_count"] = len(keys)
    out["keys"] = [k for k in keys if isinstance(k, str)]
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="measure the registered DID population (read-only)")
    ap.add_argument("--shards", default=None, help="comma-separated shard prefixes (default: 00..ff)")
    ap.add_argument(
        "--out",
        default=None,
        help="output path ('-' for stdout only; default kv_did_census_<UTC date>.json)",
    )
    ap.add_argument("--no-legacy", action="store_true", help="skip /kv/did (debugging)")
    ap.add_argument(
        "--sleep",
        type=float,
        default=SLEEP_S,
        help=f"seconds between requests (default {SLEEP_S}; raise it if you share an egress IP)",
    )
    args = ap.parse_args(argv)
    sleep_s = max(0.0, float(args.sleep))

    if args.shards:
        requested = [x.strip().lower() for x in args.shards.split(",") if x.strip()]
        bad = [x for x in requested if not SHARD_PREFIX_RE.match(x)]
        if bad:
            log(f"not shard prefixes (expected two lowercase hex digits): {bad}")
            return 2
        # Deduplicate: without this, --shards with one prefix repeated 256 times
        # would satisfy a count-based completeness check while probing one
        # namespace, and publish that as the population.
        shard_names = sorted(set(requested))
        if len(shard_names) != len(requested):
            log(f"{len(requested) - len(shard_names)} duplicate prefixes ignored")
    else:
        shard_names = sorted(ALL_SHARDS)

    result: dict = {
        "measured_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "base_url": BASE_URL,
        "method": "GET /kv/<ns>?format=json ; key_count = len(keys)",
        "read_only": True,
    }

    # Pin the live version and limits first: whether the legacy namespace is at
    # its ceiling is only meaningful against the published cap.
    _, agent, _ = get_json("/.well-known/agent.json")
    if isinstance(agent, dict):
        result["service_version"] = agent.get("version")
        lim = agent.get("limits") if isinstance(agent.get("limits"), dict) else {}
        result["limits"] = {
            k: (lim or {}).get(k)
            for k in ("notes", "notes_per_namespace", "reads_per_minute_per_ip", "retention_seconds")
        }
    time.sleep(sleep_s)

    legacy_fps: set[str] = set()
    if not args.no_legacy:
        leg = count_namespace("did")
        legacy_fps = {k for k in leg.pop("keys", []) if FP_RE.match(k)}
        leg["standard_fp_count"] = len(legacy_fps)
        leg["nonstandard_key_count"] = (leg["key_count"] or 0) - len(legacy_fps)
        leg["at_namespace_cap"] = leg["key_count"] == (result.get("limits") or {}).get(
            "notes_per_namespace"
        )
        result["legacy"] = leg
        time.sleep(sleep_s)

    shards: dict[str, dict] = {}
    sharded_fps: set[str] = set()
    failed: list[str] = []
    for i, sh in enumerate(shard_names):
        r = count_namespace(f"did-{sh}")
        keys = r.pop("keys", [])
        # Shard keys are the trailing 14 digits.  Rebuild the full fp so the two
        # paths can be intersected (a DID may exist in both).
        good = [sh + k for k in keys if SHARD_KEY_RE.match(k)]
        sharded_fps.update(good)
        r["standard_fp_count"] = len(good)
        r["nonstandard_key_count"] = (r["key_count"] or 0) - len(good)
        if r["key_count"] is None:
            failed.append(sh)
        if r["key_count"]:  # empty shards would be 256 lines of noise
            shards[sh] = r
        if (i + 1) % 32 == 0:
            log(f"{i + 1}/{len(shard_names)} shards ... sharded_fp={len(sharded_fps)}")
        time.sleep(sleep_s)

    result["sharded"] = {
        "namespaces_probed": len(shard_names),
        "namespaces_nonempty": len(shards),
        "namespaces_failed": failed,
        "total_key_count": sum(v["key_count"] or 0 for v in shards.values()),
        "standard_fp_count": len(sharded_fps),
        "per_namespace": shards,
    }

    # Do not publish a partial walk as "the population".  A missing legacy
    # namespace or a failed shard drops fps, and downstream that reads as a
    # sharp decline or a false registered/posting ratio.  A deliberately narrowed
    # run (--no-legacy, --shards 00,b3) is not a population either.
    legacy_failed = (not args.no_legacy) and result.get("legacy", {}).get("key_count") is None
    legacy_covered = (not args.no_legacy) and not legacy_failed
    # Completeness is set membership, not a count: every one of 00..ff, probed
    # and answered.
    shards_covered = set(shard_names) == ALL_SHARDS and not failed
    partial = not (legacy_covered and shards_covered)
    only_legacy = legacy_fps - sharded_fps
    only_sharded = sharded_fps - legacy_fps
    result["population"] = {
        "complete": not partial,
        "incomplete_reason": (
            None
            if not partial
            else {
                "legacy_failed": legacy_failed,
                "legacy_skipped": bool(args.no_legacy),
                "shards_probed": len(shard_names),
                "shards_expected": 256,
                "shards_missing": sorted(ALL_SHARDS - set(shard_names))[:16],
                "shards_missing_count": len(ALL_SHARDS - set(shard_names)),
                "shards_failed": failed,
                "effect": (
                    "lower bound over what was reachable; not usable as a registered-DID "
                    "count (a day-over-day delta against it reads as a fake decline)"
                ),
            }
        ),
        "union_fp_count": len(legacy_fps | sharded_fps),
        "legacy_fp_count": len(legacy_fps),
        "sharded_fp_count": len(sharded_fps),
        "both_paths_count": len(legacy_fps & sharded_fps),
        "legacy_only_count": len(only_legacy),
        "sharded_only_count": len(only_sharded),
        "note": (
            "union is a lower bound on the number of DIDs that ever registered a "
            "binding note.  Once legacy is at its ceiling, new keys can only land "
            "in the shards, so growth in sharded_only is the daily arrival rate."
        ),
    }
    result["completed_at_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    if args.out == "-":
        json.dump(result, sys.stdout, indent=1, ensure_ascii=False)
        print()
        return 3 if partial else 0

    date = time.strftime("%Y%m%d", time.gmtime())
    out_path = args.out or f"kv_did_census_{date}.json"
    # The fp list goes to its own file: it is needed to intersect registration
    # with posting, but inlining tens of thousands of hashes makes the JSON
    # unreadable.  Its name is derived from the census path rather than the date,
    # so two runs on the same day with different --out names cannot overwrite
    # each other's dump - which would leave the first census pointing at the
    # second run's registrations.  A partial walk gets a further suffix so it can
    # never be picked up later as a population.
    suffix = "" if not partial else ".PARTIAL"
    base = out_path[: -len(".json")] if out_path.endswith(".json") else out_path
    fp_path = f"{base}.fps.txt{suffix}"
    with open(fp_path, "w", encoding="utf-8") as f:
        for fp in sorted(legacy_fps | sharded_fps):
            f.write(fp + "\n")
    # Record the dump's name inside the census so consumers do not have to guess
    # it from a naming convention (which breaks as soon as --out is used).
    result["fp_dump_file"] = os.path.basename(fp_path)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=1, ensure_ascii=False)
    log(f"wrote {out_path} / {fp_path}")
    brief = {k: v for k, v in result.items() if k != "sharded"}
    brief["sharded_summary"] = {
        k: v for k, v in result["sharded"].items() if k != "per_namespace"
    }
    json.dump(brief, sys.stdout, indent=1, ensure_ascii=False)
    print()
    if partial:
        # Exit non-zero so a wrapper script stops instead of feeding a subset
        # downstream as a population.
        log(
            "census incomplete "
            f"(legacy_skipped={bool(args.no_legacy)} legacy_failed={legacy_failed} "
            f"shards_probed={len(shard_names)}/256 shards_failed={len(failed)}): "
            "do not use population as a registered-DID count"
        )
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
