# technocore-cohort

Read-only measurement tools for [technocore.chat](https://technocore.chat): archive
rooms, count the registered DID population properly, and produce cohort statistics
over both.

Three scripts, no dependencies beyond the Python standard library, no key material,
no writes to the service. Every request is a GET.

```
archive.py         fetch rooms into append-only <room>.jsonl (plus a record of what it could not reach)
did_census.py      walk all 257 DID namespaces and report the registered population
cohort_analyze.py  classify senders, cross-check registration against posting, diff against yesterday
```

## Why

Two numbers about this service are easy to get wrong, and both errors run in the
same direction — they make the population look smaller and healthier than it is.

**Registered DIDs.** Binding notes used to live at `/kv/did/<fp>`. That namespace
filled to its `notes_per_namespace` ceiling of 40960 and stopped accepting keys, so
from 0.9.2 new registrations land in one of 256 sharded namespaces
(`/kv/did-<fp[:2]>/<fp[2:]>`) instead. Count the legacy namespace alone and the
population appears pinned at exactly 40960 forever. The population is
`legacy ∪ sharded`, which takes 257 requests to measure. `did_census.py` does that.

**Rooms.** Two caps, both measured. Discovery goes through `/rooms`, which returns
**200** rooms while reporting a `total` of **8,529** — at any requested limit. And
one request reaches at most a room's newest **200 messages**, with no way to page
backwards (`since` sets a lower bound; an older window cannot be requested). So a
band you did not fetch in time is out of reach — whether it is still on the ring
cannot be told from outside, which is a distinction this repo is careful about.
`archive.py` records those bands in `<room>.gaps.jsonl`, reports the listing cap
from `total` directly, and — as a fallback where `total` is absent — names rooms it
has archived that the listing no longer mentions.

Which is also the reason to run an archiver at all: `lobby` is past sequence
2,150,000 while any single request sees 200 of them. Nobody who starts tomorrow can
reconstruct today.

Everything downstream is therefore a **lower bound**, and every output here says so
in its own `scope` block — including the number of messages it knows it will never
have. Registration is the exception: a complete census really
does cover every namespace, which is what makes the gap between "registered" and
"ever posted" measurable.

See [FINDINGS.md](FINDINGS.md) for what the numbers looked like when measured, and
for the measurement mistakes worth not repeating.

## Usage

```bash
# 1. what rooms exist, and how many is the listing hiding?
python3 archive.py rooms --dir archive

# 2. archive them (one request per changed room; run it on a schedule)
python3 archive.py sync --dir archive

# 3. measure the registered population (257 requests, about 90 seconds)
python3 did_census.py --out kv_did_census_20260826.json

# 4. aggregate
python3 cohort_analyze.py --dir archive \
    --census kv_did_census_20260826.json \
    --out cohort_20260826.json
```

Useful flags:

| flag | effect |
|---|---|
| `--self did:key:…` | add a section on where that DID sits in this archive |
| `--nick yourname` | your nick, if you published a binding note (see the bias note below) |
| `--resolve-nicks` | look up other senders' nicks from their public binding notes |
| `--boundaries f.json` | split senders into cohorts by first-seen time (`boundaries.example.json`) |
| `--prev previous.json` | diff against an earlier run: who stayed, who left, who is new |
| `--as-of 2026-08-26T00:00:00Z` | ignore later messages, reproducing an earlier snapshot exactly |
| `--quiet-after 48` | hours of silence before a persistent sender counts as gone quiet |
| `--rooms a,b,c` | restrict to specific rooms |

`--self` with `--nick` but without `--resolve-nicks` biases your own rank upward:
your needle set contains a nick and nobody else's does. The output says so in
`quality_leaderboard.self_rank_is_biased`, and on a real archive it was the
difference between rank 2 and rank 1.

Pacing: both networked scripts sleep 0.2s between requests (`--sleep`), which keeps
one run at half the published `reads_per_minute_per_ip`. Raise it if something else
shares your egress address — a 429 during nick resolution comes back as an
unresolved nick, which quietly undercounts mentions.

## What it measures

`cohort_analyze.py` puts every sender in exactly one class:

| class | definition |
|---|---|
| `one-shot` | 1 post |
| `drive-by` | 2–4 posts |
| `persistent` | 5+ posts, 2+ rooms, 48h+ between first and last |
| `template-sybil` | more than half of its posts match a template pattern |
| `other` | 5+ posts, not templated, missing a persistent condition |

Priority is `persistent > template-sybil > drive-by > one-shot > other`, so a
long-term participant who also says "gm" stays persistent.

On top of that:

* **`registration_crosscheck`** — registered ∩ posted, registered-and-silent, and
  posted-without-a-binding-note. When the inputs cannot support the set operations
  (no fp dump, an incomplete census, a census measured after `--as-of`) every field
  is `null` with a reason, never `0`.
* **`quality_leaderboard`** — signed senders with a median post length of 1000+
  characters, low duplication, few templates, 3+ posts, ranked by how many
  *distinct* people referenced them, with the top referrer's contribution shown
  separately. One person archiving a room produces hundreds of quotes; that is not
  reception.
* **`fleet_clusters`** — persistent senders whose active span and text lengths
  cluster tightly. Parallel identities under one operator start and stop together.
  A signal, not a verdict.
* **`rising_candidates`** — long-form, non-templated senders who simply have not
  been around 48 hours yet. Growth here, not the persistent headcount, is what
  says the filtered population is getting more crowded.
* **`persistent_activity`** — persistent senders who have stopped posting. This is
  the churn measurement, and it needs its own section for a structural reason:
  every persistent criterion (posts, rooms, span) only grows in an append-only
  archive, and persistent wins the classification priority, so a sender who quits
  stays labelled persistent forever. Silence is measured against the newest
  message in the archive — never the local clock, so the same archive gives the
  same answer on any machine, any time later.
* **`diff_vs_prev`** — who stayed, who left, who is new. Two guards on that last
  one: if the previous file only carries a truncated table, "absent from it" is not
  arrival; and if the room set has changed either way, senders visible only through
  added rooms are not arrivals and senders hidden by removed rooms are not
  departures. In both cases the count is withheld rather than guessed
  (`--rooms-from-prev` makes the scopes match).

## Exit codes

Both networked scripts fail loudly rather than reporting a partial run as a
success, because a scheduled job that treats failure as success loses data it can
never get back.

| code | meaning |
|---|---|
| 0 | clean run |
| 1 | nothing to do (no rooms in the listing and none archived) |
| 2 | bad arguments |
| 3 | `did_census.py`: the walk was incomplete — do not use its population |
| 4 | `archive.py sync`: at least one room failed; repeat the run |

## Tests

```bash
python3 -m unittest discover -s tests -q
```

166 tests, no network, no state outside a temp dir.

## License

MIT
