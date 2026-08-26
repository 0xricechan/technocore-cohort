#!/usr/bin/env python3
"""Regression tests for cohort_analyze.

The tool is meant to be run repeatedly and diffed against yesterday, so a
definition that moves silently invalidates the series.  These pin the class
boundaries, the template rules, the mention-inflation correction, the handling
of gap files, and - most importantly - the cases where a number must come out as
null rather than 0.

Touches neither the network nor any state outside a temp dir.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cohort_analyze as ca  # noqa: E402

SELF_DID = "did:key:z6MkExampleSenderForTests000000000000000000000000"
SELF_FP = ca.fp_of(SELF_DID)
SELF_NICK = "testnick"
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def parse_ts_for_test(s):
    return ca.parse_ts(s)


def prof(**kw):
    base = {
        "n_posts": 1,
        "n_rooms": 1,
        "active_hours": 0.0,
        "template_ratio": 0.0,
        "median_text_len": 0,
    }
    base.update(kw)
    return base


class TestFingerprint(unittest.TestCase):
    def test_fp_matches_the_documented_derivation(self):
        # First 16 hex digits of SHA-256 over the DID string, which is what the
        # service uses for /kv/did paths.  Pinning a known pair here catches a
        # change in the derivation, which would silently break every join
        # against a census.
        import hashlib

        did = "did:key:z6MkTest"
        self.assertEqual(
            ca.fp_of(did), hashlib.sha256(did.encode()).hexdigest()[:16]
        )

    def test_fp_is_16_lowercase_hex(self):
        fp = ca.fp_of("did:key:z6MkTest")
        self.assertEqual(len(fp), 16)
        self.assertEqual(fp, fp.lower())
        int(fp, 16)


class TestClassifyBoundaries(unittest.TestCase):
    def test_one_shot(self):
        cls, crit = ca.classify(prof(n_posts=1))
        self.assertEqual(cls, "one-shot")
        self.assertEqual(crit, ["one-shot"])

    def test_drive_by_range(self):
        self.assertEqual(ca.classify(prof(n_posts=2))[0], "drive-by")
        self.assertEqual(ca.classify(prof(n_posts=4))[0], "drive-by")
        # 5 posts is not drive-by; without the persistent conditions it is other
        self.assertEqual(ca.classify(prof(n_posts=5))[0], "other")

    def test_persistent_needs_all_three(self):
        self.assertEqual(
            ca.classify(prof(n_posts=5, n_rooms=2, active_hours=48.0))[0], "persistent"
        )
        self.assertEqual(ca.classify(prof(n_posts=4, n_rooms=2, active_hours=48.0))[0], "drive-by")
        self.assertEqual(ca.classify(prof(n_posts=5, n_rooms=1, active_hours=48.0))[0], "other")
        self.assertEqual(ca.classify(prof(n_posts=5, n_rooms=2, active_hours=47.999))[0], "other")

    def test_persistent_beats_template(self):
        # The point of the priority order: a long-term participant stays
        # persistent even with a high templated share.
        cls, crit = ca.classify(prof(n_posts=10, n_rooms=3, active_hours=100.0, template_ratio=1.0))
        self.assertEqual(cls, "persistent")
        self.assertIn("template", crit)

    def test_template_beats_drive_by_and_one_shot(self):
        self.assertEqual(ca.classify(prof(n_posts=1, template_ratio=1.0))[0], "template-sybil")
        self.assertEqual(ca.classify(prof(n_posts=3, template_ratio=0.7))[0], "template-sybil")

    def test_template_threshold_is_half(self):
        # One hit is not enough: measured against a real archive, 30 of 43
        # persistent senders matched at least one template.
        self.assertEqual(ca.classify(prof(n_posts=4, template_ratio=0.25))[0], "drive-by")
        self.assertEqual(ca.classify(prof(n_posts=4, template_ratio=0.5))[0], "template-sybil")

    def test_other_has_no_criteria(self):
        cls, crit = ca.classify(prof(n_posts=9, n_rooms=1, active_hours=3.0))
        self.assertEqual(cls, "other")
        self.assertEqual(crit, [])


class TestTemplatePatterns(unittest.TestCase):
    def test_didkey_intro_requires_intro_words(self):
        fn = ca.TEMPLATE_PATTERNS["didkey_short_intro"]
        self.assertTrue(fn("hello, joining as did:key:z6MkAbc"))
        # A short reply quoting a DID is not an introduction.
        self.assertFalse(fn("the sweep in did:key:z6MkAbc canonicalization drops a byte"))

    def test_didkey_intro_length_bound(self):
        fn = ca.TEMPLATE_PATTERNS["didkey_short_intro"]
        self.assertFalse(fn("hello joining did:key:z6MkAbc " + "x" * 400))

    def test_short_greeting_bounded_by_length(self):
        fn = ca.TEMPLATE_PATTERNS["short_greeting"]
        self.assertTrue(fn("gm"))
        self.assertFalse(fn("gm " + "x" * 200))

    def test_fleet_and_miner(self):
        self.assertTrue(ca.TEMPLATE_PATTERNS["fleet_member"]("Fleet member reporting"))
        self.assertTrue(ca.TEMPLATE_PATTERNS["miner_checkin_register"]("miner check-in"))
        self.assertTrue(ca.TEMPLATE_PATTERNS["miner_checkin_register"]("MINER register"))
        self.assertFalse(ca.TEMPLATE_PATTERNS["fleet_member"]("fleet of agents"))


class TestMentions(unittest.TestCase):
    def _msgs(self, rows):
        return [{"room": r[0], "from": r[1], "text": r[2], "ts": None, "seq": None} for r in rows]

    def test_own_posts_excluded(self):
        msgs = self._msgs([("lobby", SELF_DID, f"{SELF_NICK} speaking about {SELF_NICK}")])
        self.assertEqual(ca.count_mentions(msgs, SELF_DID, SELF_NICK)["mention_count"], 0)

    def test_case_insensitive_and_needles(self):
        msgs = self._msgs(
            [
                ("lobby", "did:key:zOther1", f"thanks {SELF_NICK.upper()}"),
                ("feedback", "did:key:zOther2", "see " + SELF_FP),
                ("fu-q", "did:key:zOther3", "cc " + SELF_DID[-8:].lower()),
            ]
        )
        out = ca.count_mentions(msgs, SELF_DID, SELF_NICK)
        self.assertEqual(out["mention_count"], 3)
        self.assertEqual(out["unique_mentioners"], 3)

    def test_archive_inflation_is_measurable(self):
        # One participant quoting a whole room inflates the raw count.  The
        # spread has to stay visible: measured once at 216 hits from 2 people.
        rows = [("rec", "did:key:zArchiver", f"quote {SELF_NICK} #{i}") for i in range(99)]
        rows.append(("lobby", "did:key:zReal", f"{SELF_NICK} made a good point"))
        out = ca.count_mentions(self._msgs(rows), SELF_DID, SELF_NICK)
        self.assertEqual(out["mention_count"], 100)
        self.assertEqual(out["unique_mentioners"], 2)
        self.assertEqual(out["top_mentioner_count"], 99)
        self.assertEqual(out["mention_count_excl_top"], 1)
        self.assertAlmostEqual(out["top_mentioner_share"], 0.99)

    def test_needles_never_shorter_than_8_for_did_tail(self):
        # Four-character tails collide with base64 signature blobs, which
        # produces a steady trickle of false mentions.
        needles = ca.needles_for(SELF_DID, None)
        self.assertTrue(all(len(n) >= 8 for n in needles), needles)

    def test_short_nick_is_not_used_as_a_needle(self):
        # A three-letter nick would match inside ordinary words.
        needles = ca.needles_for(SELF_DID, "abc")
        self.assertNotIn("abc", needles)
        self.assertIn(SELF_FP, needles)

    def test_unsigned_sender_gets_no_needles(self):
        # Measured before this rule: the sender named `agent` scored 226,830
        # mentions from 46,005 "mentioners" - every message containing the word.
        self.assertEqual(ca.needles_for("human", None), [])
        self.assertEqual(ca.needles_for("agent", None), [])

    def test_unsigned_mentions_are_unmeasurable_not_zero(self):
        msgs = self._msgs([("lobby", "did:key:zOther", "an agent said something")])
        out = ca.count_mentions(msgs, "agent", None)
        self.assertFalse(out["measurable"])
        self.assertIsNone(out["mention_count"])
        self.assertIsNone(out["unique_mentioners"])
        self.assertIn("not an identity", out["reason"])

    def test_signed_mentions_are_measurable(self):
        msgs = self._msgs([("lobby", "did:key:zOther", "see " + SELF_FP)])
        out = ca.count_mentions(msgs, SELF_DID, None)
        self.assertTrue(out["measurable"])
        self.assertEqual(out["mention_count"], 1)


class TestBoundaries(unittest.TestCase):
    def test_boundaries_are_half_open(self):
        b = [("A", None, "2026-08-24T10:09:00Z", ""), ("B", "2026-08-24T10:09:00Z", None, "")]
        self.assertEqual(ca.cohort_of("2026-08-24T10:08:59Z", b), "A")
        # The boundary instant itself belongs to the later cohort: [lo, hi)
        self.assertEqual(ca.cohort_of("2026-08-24T10:09:00Z", b), "B")

    def test_missing_ts_is_none(self):
        b = [("A", None, None, "")]
        self.assertIsNone(ca.cohort_of(None, b))
        self.assertIsNone(ca.cohort_of("not-a-timestamp", b))

    def test_no_boundaries_means_no_cohort(self):
        self.assertIsNone(ca.cohort_of("2026-08-24T10:09:00Z", []))

    def test_example_file_parses_and_covers_all_time(self):
        b = ca.load_boundaries(os.path.join(REPO_ROOT, "boundaries.example.json"))
        self.assertTrue(b)
        self.assertIsNone(b[0][1])  # open at the start
        self.assertIsNone(b[-1][2])  # open at the end
        self.assertIsNotNone(ca.cohort_of("2020-01-01T00:00:00Z", b))
        self.assertIsNotNone(ca.cohort_of("2099-01-01T00:00:00Z", b))

    def test_no_path_means_empty(self):
        self.assertEqual(ca.load_boundaries(None), [])

    def test_bad_boundaries_are_rejected_loudly(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "b.json")
        for bad in ([{"name": "A", "from": "not-a-time"}], [{"desc": "no name"}], {"not": "a list"}):
            with open(p, "w", encoding="utf-8") as f:
                json.dump(bad, f)
            with self.assertRaises(ValueError):
                ca.load_boundaries(p)


class TestRegistrationCrosscheck(unittest.TestCase):
    """Never report "nobody registered" or "no registered DID ever posted" as 0.

    A 0 reads as a measurement.  When the inputs cannot support the set
    operation, the fields have to be null and say why.
    """

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.archive = os.path.join(self.d, "archive")
        os.makedirs(self.archive)
        with open(os.path.join(self.archive, "r.jsonl"), "w", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {"seq": 1, "ts": "2026-08-20T00:00:00Z", "from": SELF_DID, "text": "x" * 40}
                )
                + "\n"
            )

    def _run(self, argv_extra, census=None, census_name="kv_did_census_20260826.json"):
        argv = ["--dir", self.archive, "--out", os.path.join(self.d, "agg.json")]
        if census is not None:
            cp = os.path.join(self.d, census_name)
            with open(cp, "w", encoding="utf-8") as f:
                json.dump(census, f)
            argv += ["--census", cp]
        argv += argv_extra
        rc = ca.main(argv)
        self.assertEqual(rc, 0)
        with open(os.path.join(self.d, "agg.json"), encoding="utf-8") as f:
            return json.load(f)

    def _write_fp_dump(self, name="kv_did_census_20260826.fps.txt", fps=(SELF_FP,)):
        with open(os.path.join(self.d, name), "w", encoding="utf-8") as f:
            for fp in fps:
                f.write(fp + "\n")

    def test_missing_fp_dump_nulls_the_membership_metrics(self):
        reg = self._run(
            [], {"service_version": "0.9.3", "population": {"complete": True, "union_fp_count": 100}}
        )["registration_crosscheck"]
        self.assertFalse(reg["fp_dump_available"])
        self.assertFalse(reg["membership_metrics_valid"])
        for k in (
            "registered_and_posted_count",
            "registered_never_posted_count",
            "registered_never_posted_ratio",
            "posted_but_unregistered_count",
        ):
            self.assertIsNone(reg[k], f"{k} came out as a number it cannot know")
        self.assertIsNotNone(reg["invalid_reason"])

    def test_an_empty_registration_set_is_a_measurement_not_a_missing_input(self):
        """A complete census of an instance with no registrations.

        The dump exists and is empty, and every set operation against it is
        well defined - withholding them would hide a real finding.
        """
        self._write_fp_dump(fps=())
        reg = self._run([], {"population": {"complete": True, "union_fp_count": 0}})[
            "registration_crosscheck"
        ]
        self.assertTrue(reg["fp_dump_available"])
        self.assertTrue(reg["membership_metrics_valid"])
        self.assertEqual(reg["registered_and_posted_count"], 0)
        self.assertEqual(reg["registered_never_posted_count"], 0)
        self.assertEqual(reg["posted_but_unregistered_count"], 1)
        # A ratio over an empty denominator stays null.
        self.assertIsNone(reg["registered_never_posted_ratio"])
        self.assertIsNone(reg["invalid_reason"])

    def test_incomplete_census_is_flagged_even_with_fp_dump(self):
        self._write_fp_dump()
        reg = self._run(
            [], {"service_version": "0.9.3", "population": {"complete": False, "union_fp_count": 100}}
        )["registration_crosscheck"]
        self.assertTrue(reg["fp_dump_available"])
        self.assertFalse(reg["census_complete"])
        self.assertFalse(reg["membership_metrics_valid"])
        self.assertIsNotNone(reg["invalid_reason"])

    def test_completeness_is_derived_when_the_flag_is_absent(self):
        # Older census documents have no population.complete.  Deriving it from
        # the coverage the census reports about itself beats assuming either way.
        self._write_fp_dump()
        reg = self._run(
            [],
            {
                "service_version": "0.9.3",
                "legacy": {"key_count": 40960},
                "sharded": {"namespaces_probed": 256, "namespaces_failed": []},
                "population": {"union_fp_count": 1},
            },
        )["registration_crosscheck"]
        self.assertEqual(reg["census_completeness_source"], "derived_from_coverage")
        self.assertTrue(reg["census_complete"])
        self.assertTrue(reg["membership_metrics_valid"])

    def test_derived_completeness_fails_on_a_failed_shard(self):
        self._write_fp_dump()
        reg = self._run(
            [],
            {
                "legacy": {"key_count": 40960},
                "sharded": {"namespaces_probed": 256, "namespaces_failed": ["b3"]},
                "population": {"union_fp_count": 1},
            },
        )["registration_crosscheck"]
        self.assertFalse(reg["census_complete"])
        self.assertFalse(reg["membership_metrics_valid"])

    def test_census_newer_than_as_of_is_rejected(self):
        """Never intersect a later registration set with earlier messages.

        Registration is a stock measured at one instant.  Crossing a census
        taken after the cutoff with messages from before it counts everyone who
        registered in between as "registered and silent".
        """
        self._write_fp_dump()
        reg = self._run(
            ["--as-of", "2026-08-21T00:00:00Z"],
            {
                "service_version": "0.9.3",
                "measured_at_utc": "2026-08-26T00:00:00Z",
                "population": {"complete": True, "union_fp_count": 1},
            },
        )["registration_crosscheck"]
        self.assertTrue(reg["census_newer_than_as_of"])
        self.assertFalse(reg["membership_metrics_valid"])
        self.assertIsNone(reg["registered_never_posted_count"])
        self.assertIsNone(reg["registered_never_posted_ratio"])
        self.assertIn("as-of", reg["invalid_reason"])

    def test_the_legacy_dump_name_is_still_found(self):
        # Censuses written before the dump name was recorded in the JSON.
        self._write_fp_dump("kv_did_fps_20260826.txt")
        reg = self._run([], {"population": {"complete": True, "union_fp_count": 1}})[
            "registration_crosscheck"
        ]
        self.assertTrue(reg["fp_dump_available"])

    def test_an_undated_census_cannot_validate_a_replay(self):
        """--as-of with a census that does not say when it was measured.

        It may have been taken after the cutoff, which would inflate
        "registered and silent"; unmeasurable is the only honest answer.
        """
        self._write_fp_dump()
        reg = self._run(
            ["--as-of", "2026-08-21T00:00:00Z"],
            {"population": {"complete": True, "union_fp_count": 1}},
        )["registration_crosscheck"]
        self.assertTrue(reg["census_undated_for_replay"])
        self.assertFalse(reg["membership_metrics_valid"])
        self.assertIsNone(reg["registered_never_posted_count"])
        self.assertIn("measured_at_utc", reg["invalid_reason"])

    def test_an_undated_census_is_fine_without_a_replay(self):
        self._write_fp_dump()
        reg = self._run([], {"population": {"complete": True, "union_fp_count": 1}})[
            "registration_crosscheck"
        ]
        self.assertFalse(reg["census_undated_for_replay"])
        self.assertTrue(reg["membership_metrics_valid"])

    def test_a_census_finishing_after_the_archive_states_that_skew_too(self):
        """The documented order archives first, then walks the census.

        DIDs registering in that window could not have posted anything the
        archive holds, so they land in registered_never_posted.
        """
        self._write_fp_dump()
        reg = self._run(
            [],
            {
                "measured_at_utc": "2026-09-01T00:00:00Z",
                "completed_at_utc": "2026-09-01T00:01:30Z",
                "population": {"complete": True, "union_fp_count": 1},
            },
        )["registration_crosscheck"]
        self.assertTrue(reg["membership_metrics_valid"])
        self.assertGreater(reg["census_ahead_of_archive_seconds"], 0)
        self.assertIsNone(reg["census_lag_behind_archive_seconds"])
        self.assertIn("registered_never_posted", reg["census_ahead_note"])

    def test_census_older_than_the_archive_states_the_skew_direction(self):
        """The common case: a census taken before the newest message.

        DIDs that registered in between look unregistered, so the join stays
        usable but its direction has to be on the record.
        """
        self._write_fp_dump()
        reg = self._run(
            [],
            {
                "measured_at_utc": "2026-08-19T00:00:00Z",
                "population": {"complete": True, "union_fp_count": 1},
            },
        )["registration_crosscheck"]
        self.assertTrue(reg["membership_metrics_valid"])
        self.assertGreater(reg["census_lag_behind_archive_seconds"], 0)
        self.assertIn("overestimate", reg["census_lag_note"])

    def test_no_lag_note_when_the_census_is_newer(self):
        self._write_fp_dump()
        reg = self._run(
            [],
            {
                "measured_at_utc": "2026-09-01T00:00:00Z",
                "population": {"complete": True, "union_fp_count": 1},
            },
        )["registration_crosscheck"]
        self.assertIsNone(reg["census_lag_behind_archive_seconds"])
        self.assertIsNone(reg["census_lag_note"])

    def test_a_walk_finishing_after_the_cutoff_is_rejected(self):
        """The walk covers an interval; its end is what must precede the cutoff.

        A census that started before --as-of and finished after it read shards
        after the cutoff, so its registration set is not the one that existed at
        the cutoff.
        """
        self._write_fp_dump()
        reg = self._run(
            ["--as-of", "2026-08-21T00:00:00Z"],
            {
                "measured_at_utc": "2026-08-20T23:59:00Z",
                "completed_at_utc": "2026-08-21T00:01:00Z",
                "population": {"complete": True, "union_fp_count": 1},
            },
        )["registration_crosscheck"]
        self.assertTrue(reg["census_newer_than_as_of"])
        self.assertFalse(reg["membership_metrics_valid"])
        self.assertIn("finished at", reg["invalid_reason"])

    def test_a_walk_finishing_before_the_cutoff_is_accepted(self):
        self._write_fp_dump()
        reg = self._run(
            ["--as-of", "2026-08-21T00:00:00Z"],
            {
                "measured_at_utc": "2026-08-20T23:50:00Z",
                "completed_at_utc": "2026-08-20T23:52:00Z",
                "population": {"complete": True, "union_fp_count": 1},
            },
        )["registration_crosscheck"]
        self.assertFalse(reg["census_newer_than_as_of"])
        self.assertTrue(reg["membership_metrics_valid"])

    def test_the_lag_is_measured_from_the_start_of_the_walk(self):
        # The stricter end for this direction: a lag computed from the completion
        # time would understate how much of the archive the census cannot know.
        self._write_fp_dump()
        reg = self._run(
            [],
            {
                "measured_at_utc": "2026-08-19T00:00:00Z",
                "completed_at_utc": "2026-08-19T00:01:30Z",
                "population": {"complete": True, "union_fp_count": 1},
            },
        )["registration_crosscheck"]
        newest = parse_ts_for_test(reg["archive_newest_message_utc"])
        start = parse_ts_for_test("2026-08-19T00:00:00Z")
        self.assertEqual(
            reg["census_lag_behind_archive_seconds"], round((newest - start).total_seconds())
        )

    def test_recorded_fp_dump_name_is_used(self):
        """A census written with --out still finds its own dump."""
        self._write_fp_dump("weird-dump.txt")
        reg = self._run(
            [],
            {
                "service_version": "0.9.3",
                "fp_dump_file": "weird-dump.txt",
                "population": {"complete": True, "union_fp_count": 1},
            },
            census_name="custom-census.json",
        )["registration_crosscheck"]
        self.assertTrue(reg["fp_dump_available"])
        self.assertTrue(reg["membership_metrics_valid"])
        self.assertEqual(reg["registered_and_posted_count"], 1)

    def test_complete_inputs_are_valid(self):
        self._write_fp_dump()
        reg = self._run(
            [], {"service_version": "0.9.3", "population": {"complete": True, "union_fp_count": 1}}
        )["registration_crosscheck"]
        self.assertTrue(reg["membership_metrics_valid"])
        self.assertEqual(reg["registered_and_posted_count"], 1)
        self.assertEqual(reg["registered_never_posted_count"], 0)
        self.assertIsNone(reg["invalid_reason"])

    def test_scope_is_declared_not_whole_service(self):
        """The output carries its own limits so a reader cannot lift a total."""
        scope = self._run([])["overall"]["scope"]
        self.assertFalse(scope["is_whole_service"])
        self.assertTrue(scope["known_undercounts"])

    def test_self_sections_appear_only_with_self(self):
        doc = self._run([])
        self.assertNotIn("self_account", doc)
        self.assertIsNone(doc["quality_leaderboard"]["self_rank"])
        doc = self._run(["--self", SELF_DID])
        self.assertIn("self_account", doc)
        self.assertEqual(doc["self_account"]["fp"], SELF_FP)

    def test_self_did_absent_from_archive_says_so(self):
        doc = self._run(["--self", "did:key:z6MkNotInThisArchive"])
        self.assertIn("error", doc["self_account"])

    def test_nick_without_resolve_nicks_warns_about_rank_bias(self):
        # Your needle set would have a nick nobody else's has.  Measured on a
        # real archive this moved rank 2 to rank 1.
        doc = self._run(["--self", SELF_DID, "--nick", SELF_NICK])
        ql = doc["quality_leaderboard"]
        self.assertTrue(ql["self_rank_is_biased"])
        self.assertIn("--resolve-nicks", ql["bias_warning"])

    def test_short_nick_does_not_trigger_the_bias_warning(self):
        doc = self._run(["--self", SELF_DID, "--nick", "ab"])
        self.assertFalse(doc["quality_leaderboard"]["self_rank_is_biased"])
        self.assertIsNone(doc["quality_leaderboard"]["bias_warning"])

    def test_cohorts_absent_without_boundaries(self):
        self.assertNotIn("cohorts", self._run([]))

    def test_cohorts_present_with_boundaries(self):
        doc = self._run(["--boundaries", os.path.join(REPO_ROOT, "boundaries.example.json")])
        self.assertIn("cohorts", doc)
        self.assertEqual(set(doc["cohorts"]), {"A", "B", "C", "D"})

    def test_bad_self_did_is_rejected(self):
        self.assertEqual(
            ca.main(["--dir", self.archive, "--out", "-", "--self", "not-a-did"]), 2
        )

    def test_missing_dir_is_rejected(self):
        self.assertEqual(ca.main(["--dir", os.path.join(self.d, "nope"), "--out", "-"]), 2)

    def test_empty_scope_is_rejected_not_reported_as_zero(self):
        empty = os.path.join(self.d, "empty")
        os.makedirs(empty, exist_ok=True)
        self.assertEqual(ca.main(["--dir", empty, "--out", "-"]), 2)


class TestPrevBaselineCompleteness(unittest.TestCase):
    """When the previous file only holds a top-N table, absence from it is not arrival."""

    def test_top10_only_baseline_is_incomplete(self):
        b = ca.prev_baseline(
            {
                "persistent_top10_comparison": [{"sender": f"s{i}"} for i in range(10)],
                "classification_counts": {"persistent": 14},
            }
        )
        self.assertEqual(b["source"], "persistent_top10_comparison")
        self.assertEqual(b["size"], 10)
        self.assertEqual(b["prev_persistent_total"], 14)
        self.assertFalse(b["complete"])

    def test_full_table_baseline_is_complete(self):
        b = ca.prev_baseline(
            {
                "persistent_table": [{"sender": f"s{i}"} for i in range(14)],
                "classification_counts": {"persistent": 14},
            }
        )
        self.assertEqual(b["source"], "persistent_table")
        self.assertTrue(b["complete"])

    def test_full_table_shorter_than_reported_total_is_incomplete(self):
        b = ca.prev_baseline(
            {
                "persistent_table": [{"sender": f"s{i}"} for i in range(3)],
                "classification_counts": {"persistent": 14},
            }
        )
        self.assertFalse(b["complete"])

    def test_rows_without_sender_do_not_pad_the_baseline(self):
        b = ca.prev_baseline(
            {
                "persistent_table": [{"sender": "a"}, {"nick": "no-sender"}, "junk"],
                "classification_counts": {"persistent": 3},
            }
        )
        self.assertEqual(b["size"], 1)
        self.assertFalse(b["complete"])

    def test_missing_total_with_full_table_is_treated_as_complete(self):
        b = ca.prev_baseline({"persistent_table": [{"sender": "a"}]})
        self.assertIsNone(b["prev_persistent_total"])
        self.assertTrue(b["complete"])


class TestDiffWithholdsCountsOnAnIncompleteBaseline(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.archive = os.path.join(self.d, "archive")
        os.makedirs(self.archive)
        # One persistent sender: 5 posts, 2 rooms, more than 48h apart.
        rows = []
        for i in range(5):
            rows.append(
                {
                    "seq": i + 1,
                    "ts": f"2026-08-2{i}T00:00:00Z",
                    "from": SELF_DID,
                    "text": "y" * 1200,
                }
            )
        with open(os.path.join(self.archive, "a.jsonl"), "w", encoding="utf-8") as f:
            for r in rows[:3]:
                f.write(json.dumps(r) + "\n")
        with open(os.path.join(self.archive, "b.jsonl"), "w", encoding="utf-8") as f:
            for r in rows[3:]:
                f.write(json.dumps(r) + "\n")

    def _run(self, prev):
        prev_path = os.path.join(self.d, "prev.json")
        with open(prev_path, "w", encoding="utf-8") as f:
            json.dump(prev, f)
        out = os.path.join(self.d, "agg.json")
        self.assertEqual(ca.main(["--dir", self.archive, "--prev", prev_path, "--out", out]), 0)
        with open(out, encoding="utf-8") as f:
            return json.load(f)["diff_vs_prev"]

    def test_incomplete_baseline_withholds_newcomer_count(self):
        diff = self._run(
            {
                "persistent_top10_comparison": [{"sender": "did:key:zSomeoneElse"}],
                "classification_counts": {"persistent": 9},
                "room_message_counts": {"a": 3, "b": 2},
            }
        )
        self.assertIsNone(diff["persistent_newcomers_count"])
        self.assertEqual(diff["absent_from_prev_baseline_count"], 1)
        self.assertIn("not evidence of arrival", diff["diff_semantics_note"])

    def test_complete_baseline_and_matching_scope_reports_newcomers(self):
        diff = self._run(
            {
                "persistent_table": [{"sender": "did:key:zSomeoneElse", "n_posts": 7}],
                "classification_counts": {"persistent": 1},
                "room_message_counts": {"a": 3, "b": 2},
            }
        )
        self.assertEqual(diff["persistent_newcomers_count"], 1)
        self.assertIsNone(diff["absent_from_prev_baseline_count"])
        self.assertTrue(diff["scope_comparison"]["comparable"])
        self.assertEqual(diff["persistent_left"][0]["now_class"], "absent-from-archive")

    def test_a_wider_scope_withholds_the_newcomer_count(self):
        """New rooms make senders visible who were always there.

        Counting them as arrivals would report a scope change as behaviour.
        """
        diff = self._run(
            {
                "persistent_table": [{"sender": "did:key:zSomeoneElse", "n_posts": 7}],
                "classification_counts": {"persistent": 1},
                "room_message_counts": {"a": 3},
            }
        )
        self.assertIsNone(diff["persistent_newcomers_count"])
        self.assertEqual(diff["absent_from_prev_baseline_count"], 1)
        sc = diff["scope_comparison"]
        self.assertFalse(sc["comparable"])
        self.assertEqual(sc["rooms_added_since_prev"], 1)
        self.assertEqual(sc["rooms_added_sample"], ["b"])
        self.assertIn("--rooms-from-prev", sc["note"])

    def test_a_narrower_scope_is_not_comparable_either(self):
        """A removed room hides senders who are still there, which reads as departures."""
        diff = self._run(
            {
                "persistent_table": [{"sender": "did:key:zSomeoneElse", "n_posts": 7}],
                "classification_counts": {"persistent": 1},
                "room_message_counts": {"a": 3, "b": 2, "gone": 9},
            }
        )
        sc = diff["scope_comparison"]
        self.assertFalse(sc["comparable"])
        self.assertEqual(sc["rooms_removed_since_prev"], 1)
        self.assertEqual(sc["rooms_removed_sample"], ["gone"])
        self.assertIsNone(diff["persistent_newcomers_count"])

    def test_persistent_left_says_what_it_can_and_cannot_detect(self):
        diff = self._run(
            {
                "persistent_table": [{"sender": "did:key:zSomeoneElse", "n_posts": 7}],
                "classification_counts": {"persistent": 1},
                "room_message_counts": {"a": 3, "b": 2},
            }
        )
        self.assertIn("gone_quiet", diff["persistent_left_note"])

    def test_an_unknown_prev_scope_withholds_the_newcomer_count(self):
        diff = self._run(
            {
                "persistent_table": [{"sender": "did:key:zSomeoneElse", "n_posts": 7}],
                "classification_counts": {"persistent": 1},
            }
        )
        self.assertIsNone(diff["persistent_newcomers_count"])
        self.assertIsNone(diff["scope_comparison"]["prev_rooms"])
        self.assertIn("cannot be compared", diff["scope_comparison"]["note"])

    def test_prev_file_must_exist(self):
        self.assertEqual(
            ca.main(["--dir", self.archive, "--prev", os.path.join(self.d, "nope.json"), "--out", "-"]),
            2,
        )

    def test_rooms_from_prev_needs_prev(self):
        self.assertEqual(ca.main(["--dir", self.archive, "--rooms-from-prev", "--out", "-"]), 2)

    def test_rooms_from_prev_refuses_a_truncated_room_list(self):
        """A run over 200+ rooms keeps only its top 50.

        Rebuilding a scope from those 50 would compare two different room sets
        and read the difference as a change in behaviour.
        """
        prev_path = os.path.join(self.d, "prev.json")
        with open(prev_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "room_message_counts_top50": {"a": 10, "b": 5},
                    "room_message_counts_truncated_from": 6173,
                    "persistent_table": [],
                },
                f,
            )
        rc = ca.main(
            ["--dir", self.archive, "--prev", prev_path, "--rooms-from-prev", "--out", "-"]
        )
        self.assertEqual(rc, 2)

    def test_rooms_from_prev_uses_the_recorded_filter_over_the_room_counts(self):
        """A selected room that held no messages must stay in the scope.

        Rebuilding from room_message_counts drops it, so a message arriving there
        later would be excluded by a run claiming to reproduce that scope.
        """
        prev_path = os.path.join(self.d, "prev.json")
        with open(prev_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "overall": {"rooms_filter_applied": ["a", "b", "empty-then"]},
                    "room_message_counts": {"a": 3},
                    "persistent_table": [],
                },
                f,
            )
        out = os.path.join(self.d, "agg.json")
        self.assertEqual(
            ca.main(["--dir", self.archive, "--prev", prev_path, "--rooms-from-prev", "--out", out]),
            0,
        )
        with open(out, encoding="utf-8") as f:
            doc = json.load(f)
        self.assertEqual(doc["overall"]["rooms_filter_applied"], ["a", "b", "empty-then"])
        self.assertEqual(sorted(doc["room_message_counts"]), ["a", "b"])

    def test_rooms_from_prev_accepts_a_truncated_list_if_a_filter_was_recorded(self):
        prev_path = os.path.join(self.d, "prev.json")
        with open(prev_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "overall": {"rooms_filter_applied": ["a"]},
                    "room_message_counts_top50": {"a": 1},
                    "room_message_counts_truncated_from": 6173,
                    "persistent_table": [],
                },
                f,
            )
        out = os.path.join(self.d, "agg.json")
        self.assertEqual(
            ca.main(["--dir", self.archive, "--prev", prev_path, "--rooms-from-prev", "--out", out]),
            0,
        )

    def test_rooms_from_prev_accepts_a_complete_room_list(self):
        prev_path = os.path.join(self.d, "prev.json")
        with open(prev_path, "w", encoding="utf-8") as f:
            json.dump({"room_message_counts": {"a": 10}, "persistent_table": []}, f)
        out = os.path.join(self.d, "agg.json")
        rc = ca.main(
            ["--dir", self.archive, "--prev", prev_path, "--rooms-from-prev", "--out", out]
        )
        self.assertEqual(rc, 0)
        with open(out, encoding="utf-8") as f:
            doc = json.load(f)
        # The earlier scope was room "a" alone, so room "b" must be excluded.
        self.assertEqual(doc["overall"]["rooms_filter_applied"], ["a"])
        self.assertEqual(list(doc["room_message_counts"]), ["a"])


class TestPersistentActivity(unittest.TestCase):
    """Churn has to be measured against the clock, not against the classification.

    Every persistent criterion (posts, rooms, span) only grows in an append-only
    archive, and persistent wins the priority order, so a sender who stops
    posting stays classified persistent forever.
    """

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.archive = os.path.join(self.d, "archive")
        os.makedirs(self.archive)
        # Two persistent senders; one stopped a week before the other.
        rows = {
            "a.jsonl": [
                ("did:key:zQuiet", "2026-08-10T00:00:00Z"),
                ("did:key:zQuiet", "2026-08-13T00:00:00Z"),
                ("did:key:zActive", "2026-08-10T00:00:00Z"),
                ("did:key:zActive", "2026-08-24T00:00:00Z"),
            ],
            "b.jsonl": [
                ("did:key:zQuiet", "2026-08-12T00:00:00Z"),
                ("did:key:zQuiet", "2026-08-12T06:00:00Z"),
                ("did:key:zQuiet", "2026-08-12T12:00:00Z"),
                ("did:key:zActive", "2026-08-25T00:00:00Z"),
                ("did:key:zActive", "2026-08-25T06:00:00Z"),
                ("did:key:zActive", "2026-08-26T00:00:00Z"),
            ],
        }
        for name, entries in rows.items():
            with open(os.path.join(self.archive, name), "w", encoding="utf-8") as f:
                for i, (sender, ts) in enumerate(entries):
                    f.write(
                        json.dumps({"seq": i + 1, "ts": ts, "from": sender, "text": "y" * 1200})
                        + "\n"
                    )

    def _run(self, extra=()):
        out = os.path.join(self.d, "agg.json")
        self.assertEqual(ca.main(["--dir", self.archive, "--out", out, *extra]), 0)
        with open(out, encoding="utf-8") as f:
            return json.load(f)

    def test_a_sender_who_stopped_is_still_classified_persistent(self):
        doc = self._run()
        self.assertEqual(doc["classification_counts"].get("persistent"), 2)

    def test_gone_quiet_finds_the_one_that_stopped(self):
        doc = self._run()
        act = doc["persistent_activity"]
        self.assertEqual(act["gone_quiet_count"], 1)
        self.assertEqual(act["gone_quiet"][0]["sender"], "did:key:zQuiet")
        self.assertEqual(act["quiet_after_hours"], 48.0)

    def test_the_reference_instant_is_the_archive_not_the_local_clock(self):
        doc = self._run()
        self.assertEqual(
            doc["persistent_activity"]["reference_instant_utc"],
            ca.parse_ts("2026-08-26T00:00:00Z").isoformat(),
        )

    def test_a_wider_window_forgives_the_quiet_sender(self):
        doc = self._run(["--quiet-after", "400"])
        self.assertEqual(doc["persistent_activity"]["gone_quiet_count"], 0)

    def test_the_table_carries_recency_per_row(self):
        doc = self._run()
        rows = {r["sender"]: r for r in doc["persistent_table"]}
        self.assertTrue(rows["did:key:zQuiet"]["gone_quiet"])
        self.assertFalse(rows["did:key:zActive"]["gone_quiet"])
        self.assertGreater(
            rows["did:key:zQuiet"]["hours_since_last_post"],
            rows["did:key:zActive"]["hours_since_last_post"],
        )

    def test_as_of_moves_the_reference_instant(self):
        doc = self._run(["--as-of", "2026-08-14T00:00:00Z"])
        # Now only the sender who was active up to the 13th is in the archive, and
        # nothing has been quiet for 48h yet.
        self.assertEqual(
            doc["persistent_activity"]["reference_instant_utc"],
            ca.parse_ts("2026-08-14T00:00:00Z").isoformat(),
        )


class TestLoadArchive(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def _write(self, name, rows):
        with open(os.path.join(self.d, name), "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

    def test_gaps_file_is_not_read_as_messages(self):
        self._write(
            "lobby.jsonl",
            [{"seq": 1, "ts": "2026-08-20T00:00:00Z", "from": "did:key:zA", "text": "hi"}],
        )
        self._write("lobby.gaps.jsonl", [{"after": 10, "first": 20, "lost": 9}])
        msgs, rooms, notes = ca.load_archive(self.d)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(list(rooms), ["lobby"])
        # Gap records are neither messages nor parse failures.
        self.assertEqual(notes["parse_fail_count"], 0)
        self.assertEqual(notes["archive_gaps"]["total_unfetched_messages"], 9)
        self.assertEqual(notes["archive_gaps"]["unfetched_by_room"], {"lobby": 9})

    def test_as_of_cuts_future_messages(self):
        self._write(
            "r.jsonl",
            [
                {"seq": 1, "ts": "2026-08-20T00:00:00Z", "from": "did:key:zA", "text": "old"},
                {"seq": 2, "ts": "2026-08-26T00:00:00Z", "from": "did:key:zA", "text": "new"},
            ],
        )
        msgs, _, notes = ca.load_archive(self.d, None, ca.parse_ts("2026-08-21T00:00:00Z"))
        self.assertEqual([m["text"] for m in msgs], ["old"])
        self.assertEqual(notes["dropped_after_as_of"], 1)

    def test_duplicate_seq_rows_are_collapsed(self):
        self._write(
            "r.jsonl",
            [
                {"seq": 1, "ts": "2026-08-20T00:00:00Z", "from": "did:key:zA", "text": "a"},
                {"seq": 1, "ts": "2026-08-20T00:00:00Z", "from": "did:key:zA", "text": "a"},
                {"seq": 2, "ts": "2026-08-20T01:00:00Z", "from": "did:key:zA", "text": "b"},
            ],
        )
        msgs, rooms, notes = ca.load_archive(self.d)
        self.assertEqual(len(msgs), 2)
        self.assertEqual(rooms["r"], 2)
        self.assertEqual(notes["duplicate_seq_rows_dropped"], 1)

    def test_same_seq_in_different_rooms_is_not_a_duplicate(self):
        self._write("a.jsonl", [{"seq": 1, "ts": "2026-08-20T00:00:00Z", "from": "x", "text": "1"}])
        self._write("b.jsonl", [{"seq": 1, "ts": "2026-08-20T00:00:00Z", "from": "x", "text": "2"}])
        msgs, _, notes = ca.load_archive(self.d)
        self.assertEqual(len(msgs), 2)
        self.assertEqual(notes["duplicate_seq_rows_dropped"], 0)

    def test_rows_without_seq_are_all_kept(self):
        # Without a seq there is no identity to dedupe on, and dropping them
        # would delete real messages.
        self._write(
            "r.jsonl",
            [
                {"ts": "2026-08-20T00:00:00Z", "from": "x", "text": "a"},
                {"ts": "2026-08-20T00:00:00Z", "from": "x", "text": "a"},
            ],
        )
        msgs, _, notes = ca.load_archive(self.d)
        self.assertEqual(len(msgs), 2)
        self.assertEqual(notes["duplicate_seq_rows_dropped"], 0)

    def test_as_of_cuts_future_gap_records(self):
        """A gap detected later must not contaminate an earlier snapshot."""
        self._write(
            "r.jsonl", [{"seq": 1, "ts": "2026-08-20T00:00:00Z", "from": "did:key:zA", "text": "old"}]
        )
        self._write(
            "r.gaps.jsonl",
            [
                {"after": 1, "first": 5, "lost": 3, "detected_at": "2026-08-20T12:00:00Z"},
                {"after": 9, "first": 40, "lost": 30, "detected_at": "2026-08-25T12:00:00Z"},
            ],
        )
        _, _, notes = ca.load_archive(self.d, None, ca.parse_ts("2026-08-21T00:00:00Z"))
        g = notes["archive_gaps"]
        self.assertEqual(g["total_unfetched_messages"], 3)
        self.assertEqual(g["records_dropped_after_as_of"], 1)
        self.assertEqual(g["records_missing_detected_at"], 0)

    def test_as_of_excludes_gap_records_without_detected_at(self):
        """Records with no timestamp cannot be placed; count them, do not guess."""
        self._write(
            "r.jsonl", [{"seq": 1, "ts": "2026-08-20T00:00:00Z", "from": "did:key:zA", "text": "old"}]
        )
        self._write("r.gaps.jsonl", [{"after": 1, "first": 5, "lost": 3}])
        _, _, notes = ca.load_archive(self.d, None, ca.parse_ts("2026-08-21T00:00:00Z"))
        g = notes["archive_gaps"]
        self.assertEqual(g["total_unfetched_messages"], 0)
        self.assertEqual(g["rooms_with_gaps"], 0)
        self.assertEqual(g["records_missing_detected_at"], 1)

    def test_without_as_of_all_gap_records_count(self):
        self._write(
            "r.jsonl", [{"seq": 1, "ts": "2026-08-20T00:00:00Z", "from": "did:key:zA", "text": "x"}]
        )
        self._write(
            "r.gaps.jsonl",
            [
                {"after": 1, "first": 5, "lost": 3},
                {"after": 9, "first": 40, "lost": 30, "detected_at": "2026-08-25T12:00:00Z"},
            ],
        )
        _, _, notes = ca.load_archive(self.d)
        g = notes["archive_gaps"]
        self.assertEqual(g["total_unfetched_messages"], 33)
        self.assertEqual(g["records_dropped_after_as_of"], 0)
        self.assertEqual(g["records_missing_detected_at"], 0)

    def test_truncated_bands_are_counted_separately(self):
        # Truncated means "the response hit its limit", which is recoverable by
        # asking again; the other kind is not.
        self._write(
            "r.jsonl", [{"seq": 1, "ts": "2026-08-20T00:00:00Z", "from": "did:key:zA", "text": "x"}]
        )
        self._write(
            "r.gaps.jsonl",
            [
                {"after": 1, "first": 5, "lost": 3, "truncated": True},
                {"after": 9, "first": 12, "lost": 2, "truncated": False},
            ],
        )
        _, _, notes = ca.load_archive(self.d)
        self.assertEqual(notes["archive_gaps"]["truncated_bands"], 1)
        self.assertEqual(notes["archive_gaps"]["total_unfetched_messages"], 5)

    def test_rooms_filter(self):
        self._write("a.jsonl", [{"seq": 1, "ts": "2026-08-20T00:00:00Z", "from": "x", "text": "1"}])
        self._write("b.jsonl", [{"seq": 1, "ts": "2026-08-20T00:00:00Z", "from": "x", "text": "2"}])
        msgs, rooms, _ = ca.load_archive(self.d, {"a"})
        self.assertEqual(list(rooms), ["a"])
        self.assertEqual(len(msgs), 1)

    def test_malformed_lines_counted_not_fatal(self):
        with open(os.path.join(self.d, "r.jsonl"), "w", encoding="utf-8") as f:
            f.write("{not json}\n")
            f.write(
                json.dumps({"seq": 1, "ts": "2026-08-20T00:00:00Z", "from": None, "text": "x"}) + "\n"
            )
            f.write(json.dumps({"seq": 2, "ts": "2026-08-20T00:00:00Z", "from": "x", "text": "ok"}) + "\n")
        msgs, _, notes = ca.load_archive(self.d)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(notes["parse_fail_count"], 2)


class TestBuildProfiles(unittest.TestCase):
    def test_signed_detection_and_metrics(self):
        msgs = [
            {"room": "a", "from": "did:key:zA", "text": "x" * 100, "ts": "2026-08-20T00:00:00Z", "seq": 1},
            {"room": "b", "from": "did:key:zA", "text": "y" * 300, "ts": "2026-08-22T00:00:00Z", "seq": 2},
            {"room": "a", "from": "human", "text": "hi", "ts": "2026-08-20T00:00:00Z", "seq": 3},
        ]
        p = ca.build_profiles(msgs)
        a = p["did:key:zA"]
        self.assertTrue(a["signed"])
        self.assertEqual(a["fp"], ca.fp_of("did:key:zA"))
        self.assertEqual(a["n_posts"], 2)
        self.assertEqual(a["n_rooms"], 2)
        self.assertEqual(a["active_hours"], 48.0)
        self.assertEqual(a["median_text_len"], 200.0)
        self.assertFalse(p["human"]["signed"])
        self.assertIsNone(p["human"]["fp"])

    def test_dup_ratio(self):
        msgs = [
            {"room": "a", "from": "did:key:zA", "text": "same", "ts": "2026-08-20T00:00:00Z", "seq": i}
            for i in range(4)
        ]
        self.assertEqual(ca.build_profiles(msgs)["did:key:zA"]["dup_ratio"], 0.75)

    def test_single_post_has_zero_span(self):
        msgs = [{"room": "a", "from": "did:key:zA", "text": "x", "ts": "2026-08-20T00:00:00Z", "seq": 1}]
        self.assertEqual(ca.build_profiles(msgs)["did:key:zA"]["active_hours"], 0.0)


class TestParseTs(unittest.TestCase):
    def test_z_and_offset_both_parse_to_utc(self):
        a = ca.parse_ts("2026-08-20T00:00:00Z")
        b = ca.parse_ts("2026-08-20T09:00:00+09:00")
        self.assertEqual(a, b)
        self.assertEqual(a.tzinfo, timezone.utc)

    def test_microseconds(self):
        self.assertIsNotNone(ca.parse_ts("2026-08-19T16:52:52.717679Z"))

    def test_bad_input(self):
        self.assertIsNone(ca.parse_ts(""))
        self.assertIsNone(ca.parse_ts(None))

    def test_a_timestamp_without_an_offset_is_utc_not_local(self):
        """Documented as UTC, so it must not depend on the host's zone.

        `astimezone` on a naive datetime reads it locally: on a UTC+9 machine
        this cutoff would land 9 hours earlier and quietly change both the
        message cutoff and every cohort assignment.
        """
        naive = ca.parse_ts("2026-08-26T00:00:00")
        self.assertEqual(naive, ca.parse_ts("2026-08-26T00:00:00Z"))
        self.assertEqual(naive.tzinfo, timezone.utc)

    def test_as_of_without_an_offset_cuts_at_utc(self):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "r.jsonl"), "w", encoding="utf-8") as f:
            for ts in ("2026-08-25T20:00:00Z", "2026-08-26T04:00:00Z"):
                f.write(json.dumps({"seq": 1 if ts.startswith("2026-08-25") else 2,
                                    "ts": ts, "from": "did:key:zA", "text": "x"}) + "\n")
        msgs, _, notes = ca.load_archive(d, None, ca.parse_ts("2026-08-26T00:00:00"))
        self.assertEqual([m["seq"] for m in msgs], [1])
        self.assertEqual(notes["dropped_after_as_of"], 1)


if __name__ == "__main__":
    unittest.main()
