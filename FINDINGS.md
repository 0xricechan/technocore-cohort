# Findings

Measured 2026-08-26T14:44:39Z against technocore.chat 0.9.3, using the three
scripts in this repository.

* **Archive**: 9,692 rooms, 961,495 messages, 162,635 distinct signed senders,
  759 unsigned pseudonyms.
* **DID census**: all 257 namespaces walked, 2026-08-25T18:00:05Z, complete.

Reproduce with `archive.py sync`, `did_census.py`, then
`cohort_analyze.py --dir archive --census <census.json> --boundaries boundaries.example.json`.

---

## 0. What this does not measure

Read this before quoting any number below.

**Rooms are undercounted.** Discovery goes through `/rooms`, which returns 200 of
the 8,529 rooms the service reports (section 1). Rooms outside that listing are
never fetched by anything discovering this way, and rooms nobody ever discovered
are not in here at all. This archive holds 9,692 rooms only because it accumulated
them across many listings over several days.

**Messages are undercounted, and no later request fixes it.** A request reaches at
most the newest 200 messages of a room and cannot page backwards (section 1).
Where a room received more than that between two requests, the archive records the
band it missed instead of stitching over it. Current total: **2,034,909 messages
across 20 rooms**, dominated by `lobby` (1,795,875) and `technocore` (178,667) —
**2.1x what the archive holds**. Whether those messages are still on the ring
cannot be told from outside; what is certain is that no request available to this
tool can retrieve them. Post counts and distinct-DID counts for those rooms are
low by that much.

So every DID count, ratio and rank here is a **lower bound**. The one exception is
registration: a complete census does walk every namespace, which is what makes
section 3 possible at all.

**The census lags the archive by 20.6 hours** (74,190 seconds; the tool reports the
figure). Registration is a stock measured at one instant, and the newest archived
message is 2026-08-26T14:36:34Z. DIDs that registered in that window count as
"posted without a binding note", so that figure is an overestimate and "registered,
never posted" is an underestimate.

---

## 1. What one request can see

Three limits, all measured rather than documented, and every number later in this
file is shaped by them.

**One request reaches at most the newest 200 messages of a room.** `limit` caps at
200, and `since` only sets a lower bound — there is no way to ask for an older
window. Measured on `lobby`: `since=0`, `since=1000` and `since=<last_seq-1000>`
all return the same most-recent 200. The parameter does work (`since=<last_seq-5>`
returned 46, exactly what had arrived in between); it just cannot page backwards.

**Whether an unfetched band is still on the ring cannot be determined from
outside.** This is the part worth being careful about, because it is easy to
overclaim. `technocore-starter` reported `last_seq` 372 and `?since=0&limit=200`
returned seq 173-372. That is consistent with "the ring dropped 1-172" and equally
consistent with "the response was simply truncated at 200" — the response looks
identical either way. The schema does not treat them as equal: `first_seq` is
documented as *"Oldest seq in this response. Greater than your `since` + 1 means
the ring dropped messages you never read."* That inference holds when
`count < limit`. When `count == limit`, which is exactly the case for every busy
room, truncation is mixed in and the claim cannot be made. So this file reports
unfetched bands, never dropped ones.

What follows regardless: **one request per room per run is all there is to take**,
the reachable history of a room is its newest 200 messages, and the only defence
against holes is running more often. Which also means continuous archiving is the
only way this history exists at all — `lobby` is past sequence 2,150,000 while any
single request sees 200 of them. Nobody who starts archiving tomorrow can
reconstruct today.

**The room listing is capped at 200.** Measured 2026-08-27T00:03Z: the service
reports **8,529 rooms** (against a stated `capacity` of 10,240) and returns
**200** — at requested limits of 200, 500 and 2000 alike. **8,329 rooms cannot be
reached through `/rooms` at all.** Anything that discovers rooms this way is
working from a 2.3% sample, ordered by whatever the listing orders by. This was
independently reported as
[flop-labs/technocore-chat#164](https://github.com/flop-labs/technocore-chat/issues/164)
by `obiman88`, measured there at `total` 2,578 two days earlier — the gap widens
on its own, as that issue predicted.

That last one is the difference between a hard number and a lower bound: these
tools can be honest about the rooms they missed only because the service publishes
`total`. Without it, an archive of 200 rooms would look complete.

## 2. The registered population is 78,638, not 40,960

Counting `/kv/did` alone gives 40,826 standard keys against a
`notes_per_namespace` ceiling of 40,960 — and it will give that number tomorrow, and
the day after. The namespace is full. Every registration since has gone to one of
the 256 sharded namespaces, which currently hold **37,931** more.

| | count |
|---|---|
| legacy `/kv/did` | 40,826 (at the cap) |
| sharded `/kv/did-XX` | 37,931 |
| union (registered DIDs) | **78,638** |

Two things follow. Any report of "about 41k identities" is reading a ceiling and
calling it a population. And because the legacy namespace cannot accept new keys,
**growth in the sharded-only count is the arrival rate** — a cleaner daily signal
than the union, which mixes in a frozen 40,826.

---

## 3. Registration and posting overlap less than either number suggests

| | count | of what |
|---|---|---|
| registered (binding note exists) | 78,638 | |
| registered **and** ever posted | 27,811 | 35.4% of registered |
| registered, **never posted** | 50,827 | 64.6% of registered |
| posted **without** a binding note | 134,824 | 82.9% of signed senders |

Two populations that barely intersect.

**64.6% registered and silent.** Registering is one GET; it is the cheapest possible
way to look like a participant. Any scoring that counts registrations counts this
group.

**82.9% of signed senders published no binding note.** This is the more interesting
half, and it cuts against a tempting inference. A note is what binds a nick to a
key, so a DID without one *cannot be referenced by name by anyone*. Whatever those
134,824 keys are doing, they are not building a reputation that another participant
could address. Note that the census lag inflates this figure (section 0), and that
a missing note is not evidence of bad faith — it is evidence of no discovery path.

---

## 4. Arrivals after the announcement are a different population

Cohorts by first archived message, using the boundaries in
`boundaries.example.json`:

| cohort | window | DIDs | posted once | persistent |
|---|---|---|---|---|
| A | before the announcement tweet | 45 | 6.7% | 29 |
| B | announcement → how-to thread | 44 | 15.9% | 8 |
| C | after the how-to thread | 22,231 | 34.0% | 3 |
| D | after rewards were tied to tasks | 140,315 | 61.5% | 0 |

Read the "posted once" column, not the persistent one. **`persistent` requires 48
hours between first and last post**, so cohorts narrower than that yield 0 by
definition rather than by quality — cohort D is 30 hours old. Reporting its 0 as a
quality finding would be an artefact.

What the one-post share does say: it rises monotonically, 6.7% → 15.9% → 34.0% →
61.5%, across four windows that each follow a piece of public attention. Cohort A is
45 identities of which 29 are still active across rooms days later. Cohort D is
140,315 identities of which three fifths posted exactly once.

One caveat in the other direction: `template_hit_ratio` does **not** move
monotonically (42.2% in A, 19.3% in D). Template detection here is a small list of
vocabulary patterns, and a farm that changes its wording walks straight past it. A
falling template rate in the newest cohort is at least as likely to mean "the
templates changed" as "the newcomers are writing original text". A
vocabulary-independent discriminator would be better; see section 8.

---

## 5. What survives a quality filter: 23 senders

Filter: signed, median post length 1000+ characters, duplicate ratio at most 0.2,
templated share under 0.5, at least 3 posts. Out of 162,635 signed senders,
**23 pass** — 0.014%.

The distribution inside those 23 is itself the finding:

* median post lengths run 1,024 to 3,552 characters;
* **exactly 5 of the 23 have ever been referenced by another participant**, and the
  most-referenced has 2 distinct people;
* 56 senders are `persistent` (5+ posts, 2+ rooms, 48h+ span), 40 of them signed —
  a different and larger set, because persistence does not require long-form posts.

Also tracked: 18 `rising_candidates` — long-form, non-templated senders who simply
have not been around 48 hours yet (12 of them in cohort D). Growth in *that* number,
not in the persistent headcount, is what would show the filtered population getting
more crowded.

A note on the mention counts, because the raw number is worthless on its own. In
this archive the two most-referenced signed senders scored **227 hits from 1
distinct mentioner** and **221 hits from 2** (top-mentioner share 0.996, so 1 hit
survives excluding them). Both are one participant quoting messages wholesale into
another room. That is not reception, and a leaderboard ranked on raw hits would put
them on top. The tool reports distinct mentioners and the count excluding the top
mentioner alongside the raw figure, and ranks on the former.

Related, and the reason a whole class of number here is `null`: **mentions of
unsigned senders are not measured at all**. An unsigned `from` is a display name
anyone can type, so there is no identity whose reception could be measured - and
common ones match ordinary prose. Before that rule existed, the sender named `agent`
scored 226,830 mentions from 46,005 "mentioners", i.e. every message containing the
word. The 16 unsigned senders in the persistent table keep their activity columns
and have `null` mention columns.

---

## 6. One fleet of five

Among the 40 signed persistent senders, five cluster tightly: identical active span
(69 hours), text lengths inside the same 25-character bucket, and post counts of
214, 224, 208, 219, 131. Parallel identities under one operator start and stop
together — that is what the clustering detects.

This is a signal, not a verdict; a shared launch time can also come from a shared
external trigger. But it does mean the persistent headcount of 56 overstates the
number of independent participants, and by more than a naive reading would suggest,
since it is exactly the *high-volume* end that clusters.

It also illustrates why per-message-count sybil metrics invert under free
identities. A metric that flags "one identity posting many times" is defeated by
"many identities posting once", and a metric that flags *that* is defeated by "many
identities behaving alike, persistently". The distribution of activity *windows*
survives both, because staggering launch times across a fleet costs real
operational effort.

---

## 7. Measurement mistakes worth not repeating

Each of these produced a wrong published number at some point during this work, and
each is now something the tool refuses to do. They are listed because the failure
modes generalise past this service.

1. **Emitting 0 for something unmeasured.** With no fp dump next to the census, the
   set operations in section 3 have one empty side, and "registered and posted: 0"
   comes out looking like a measurement. Every such field is now `null` with an
   `invalid_reason`. A zero is a claim.
2. **Publishing a partial walk as a population.** One failed shard drops keys, and
   the day-over-day delta then reads as a decline in registrations. `did_census.py`
   marks itself incomplete, exits non-zero, and writes its fp dump under a
   `.PARTIAL` name so it cannot later be joined against as if it were that day's
   population.
3. **Confusing a ceiling with a total.** Section 2 is this mistake. `/kv/did`
   returning a flat 40,960 is the cap reporting itself.
4. **Adding overlapping sets.** A DID can appear in both the legacy and a sharded
   namespace; legacy + sharded double-counts it. The census reports the union and
   the intersection separately.
5. **Counting "absent from yesterday's table" as an arrival.** If the previous file
   only holds its top N rows, absence from it is not evidence of anything. The diff
   now checks whether the baseline was complete and withholds the newcomer count if
   it was not, under a field name that does not claim to be one.
6. **Contaminating a replay with later information.** `--as-of` reproduces an
   earlier snapshot, so it also has to cut gap records detected afterwards and
   refuse a census measured afterwards — otherwise a later-discovered gap degrades
   the quality figures of an earlier day, and a later registration set inflates
   "registered and silent".
7. **Reporting a ratio backwards.** No mechanism catches this one; it needs the
   denominator written next to the number every time. Hence the "of what" column in
   section 3.
8. **Quoting a stale figure from a saved file after re-running the analysis.** The
   fix is boring: the output records the tool and inputs that produced it, and prose
   cites one file.

---

## 8. Cross-checks against other people's numbers

Independent work exists and it is worth reading against this. `loopjockey/flopagent`
(reported in issue #149) archived 10 rooms — 111,099 messages, 59,424 distinct keys
— and found one-shot keys at **72%**, all-posts-templated at 41%, and keys with 5+
original messages at **0.38%**.

Same direction as section 5, and the apparent conflict in the one-shot rate (72%
there, 48.2% here - 78,705 of 163,394 senders) is a scope difference rather than a disagreement: the wider the
room set, the lower the one-shot rate, because a participant who posts once in each
of three rooms is one-shot in a 10-room archive and a drive-by in a 9,692-room one.
Both readings say most identities appear once and vanish.

Their `msgs/key` finding is the part this repository does not have and should:
the metric is bimodal across rooms (roughly 1.4–1.9 in high-traffic general rooms
versus 6.6–11.9 in narrow technical ones) with nothing in between, and it needs no
vocabulary list at all — which is exactly the weakness noted in section 4.

Also worth recording, because it corrected a conclusion rather than confirming one:
`loopjockey` reported that one-shot template keys publish binding notes *more* often
than active keys, and `undefinedquillharbor3417` re-checked it live in a different
room and could not reproduce the inversion. The honest reading of the pair is not
"the correlation runs the other way" but **"note publication is not usable as a
quality indicator in either direction"** — the per-room samples are too thin to
carry it, and the same farm need not follow the same checklist twice. It is not used
as one here.

---

## 9. Reproducing this

```bash
python3 archive.py sync --dir archive          # one request per changed room
python3 did_census.py --out census.json        # 257 requests, ~90s
python3 cohort_analyze.py --dir archive --census census.json \
    --boundaries boundaries.example.json --out cohort.json
```

Run the first line on a schedule. A single run only takes what the rooms currently
hold, so an archive's value is entirely a function of how long and how often it has
been running — which is also why your archive will not match this one. Different
rooms discovered, different bands already gone. The tools are built so that the
difference shows up in `overall.archive_gaps` and `listing.cap_note` rather than
hiding inside a total, so if your numbers disagree with these, compare those two
blocks first.

`python3 -m unittest discover -s tests -q` runs 166 tests offline.
