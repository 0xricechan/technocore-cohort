#!/usr/bin/env python3
"""Tests for did_census.

The recurring failure mode this file guards against is a partial walk being
published as "the population": a failed shard turns into "no new registrations
today", and a day-over-day delta against it reads as a decline.  Nothing here
touches the network.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import did_census as dc  # noqa: E402


class TestFpRegex(unittest.TestCase):
    def test_accepts_16_lower_hex_only(self):
        self.assertTrue(dc.FP_RE.match("0123456789abcdef"))
        self.assertFalse(dc.FP_RE.match("0123456789ABCDEF"))  # uppercase is non-standard
        self.assertFalse(dc.FP_RE.match("0123456789abcde"))  # 15 digits
        self.assertFalse(dc.FP_RE.match("0xsoftboi"))  # a real non-standard key


class TestCountNamespace(unittest.TestCase):
    def test_counts_and_keeps_keys(self):
        with mock.patch.object(dc, "get_json", return_value=(200, {"keys": ["aa", "bb"]}, 42)):
            out = dc.count_namespace("did-00")
        self.assertEqual(out["key_count"], 2)
        self.assertEqual(out["keys"], ["aa", "bb"])
        self.assertEqual(out["http"], 200)

    def test_non_200_gives_none_not_zero(self):
        # Conflating "0 keys" with "could not measure" turns a shard outage into
        # "no arrivals".
        with mock.patch.object(dc, "get_json", return_value=(503, None, 0)):
            self.assertIsNone(dc.count_namespace("did-00")["key_count"])

    def test_missing_keys_field_gives_none(self):
        with mock.patch.object(dc, "get_json", return_value=(200, {"other": 1}, 10)):
            self.assertIsNone(dc.count_namespace("did-00")["key_count"])

    def test_non_string_keys_are_dropped_but_counted(self):
        with mock.patch.object(dc, "get_json", return_value=(200, {"keys": ["aa", 5, None]}, 10)):
            out = dc.count_namespace("did-00")
        self.assertEqual(out["key_count"], 3)
        self.assertEqual(out["keys"], ["aa"])


class CensusRunBase(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def run_census(self, argv, fake):
        out_path = os.path.join(self.d, "census.json")
        with mock.patch.object(dc, "get_json", side_effect=fake), mock.patch.object(
            dc.time, "sleep"
        ), mock.patch("sys.stdout"):
            rc = dc.main(argv + ["--out", out_path])
        with open(out_path, encoding="utf-8") as f:
            return rc, json.load(f)


class TestCensusArithmetic(CensusRunBase):
    """Two shards is enough to pin the set arithmetic."""

    def _fake(self, path):
        if path == "/.well-known/agent.json":
            return 200, {"version": "9.9.9", "limits": {"notes_per_namespace": 4}}, 10
        if path == "/kv/did?format=json":
            # exactly at the cap, plus one non-standard key
            return 200, {"keys": ["a" * 16, "b" * 16, "c" * 16, "0xsoftboi"]}, 10
        if path == "/kv/did-aa?format=json":
            # 14 digits is a shard key; 13 is not
            return 200, {"keys": ["1" * 14, "2" * 14, "3" * 13]}, 10
        if path == "/kv/did-bb?format=json":
            # collides with a legacy fp, so both_paths_count must see it
            return 200, {"keys": ["b" * 14]}, 10
        raise AssertionError(f"unexpected path {path}")

    def test_population_arithmetic(self):
        rc, res = self.run_census(["--shards", "aa,bb"], self._fake)
        # A two-shard walk is not a population, so incomplete is the right result.
        self.assertEqual(rc, 3)
        self.assertFalse(res["population"]["complete"])
        self.assertEqual(res["population"]["incomplete_reason"]["shards_probed"], 2)

        leg = res["legacy"]
        self.assertEqual(leg["key_count"], 4)
        self.assertEqual(leg["standard_fp_count"], 3)
        self.assertEqual(leg["nonstandard_key_count"], 1)
        # Exactly at the cap means full.  If this flips, the whole "new keys can
        # only be in the shards" premise goes with it.
        self.assertTrue(leg["at_namespace_cap"])

        sh = res["sharded"]
        self.assertEqual(sh["namespaces_probed"], 2)
        self.assertEqual(sh["total_key_count"], 4)
        self.assertEqual(sh["standard_fp_count"], 3)  # the 13-digit key is excluded
        self.assertEqual(sh["namespaces_failed"], [])

        pop = res["population"]
        # sharded fps: aa+1*14, aa+2*14, bb+b*14; the last one is "b"*16, which
        # is also in legacy.
        self.assertEqual(pop["both_paths_count"], 1)
        self.assertEqual(pop["legacy_fp_count"], 3)
        self.assertEqual(pop["sharded_fp_count"], 3)
        self.assertEqual(pop["union_fp_count"], 5)
        self.assertEqual(pop["sharded_only_count"], 2)
        self.assertEqual(pop["legacy_only_count"], 2)

    def test_fp_dump_is_written_sorted_and_marked_partial(self):
        rc, res = self.run_census(["--shards", "aa,bb"], self._fake)
        self.assertEqual(rc, 3)
        dumps = [f for f in os.listdir(self.d) if ".fps.txt" in f]
        self.assertTrue(dumps, "no fp dump written")
        # A narrowed run must not claim the plain dump name: later it would be
        # joined against as if it were a population.
        self.assertTrue(all(f.endswith(".PARTIAL") for f in dumps), dumps)
        self.assertEqual(res["fp_dump_file"], dumps[0])
        with open(os.path.join(self.d, dumps[0]), encoding="utf-8") as f:
            fps = [ln.strip() for ln in f if ln.strip()]
        self.assertEqual(len(fps), 5)
        self.assertEqual(fps, sorted(fps))

    def test_two_censuses_on_one_day_do_not_share_a_dump(self):
        """Two runs, two --out names, same UTC day.

        With a date-derived dump name the second run overwrites the first one's
        dump while the first census JSON still points at that filename - so a
        later join reads the first run's metadata against the second run's
        registrations.
        """
        shard_names = [f"{i:02x}" for i in range(256)]

        def fake(path):
            if path == "/.well-known/agent.json":
                return 200, {"version": "x", "limits": {"notes_per_namespace": 4}}, 1
            if path == "/kv/did?format=json":
                return 200, {"keys": ["a" * 16]}, 5
            if path.startswith("/kv/did-") and path.endswith("?format=json"):
                return 200, {"keys": ["1" * 14]}, 5
            raise AssertionError(path)

        paths = []
        for name in ("first.json", "second.json"):
            out = os.path.join(self.d, name)
            with mock.patch.object(dc, "get_json", side_effect=fake), mock.patch.object(
                dc.time, "sleep"
            ), mock.patch("sys.stdout"):
                rc = dc.main(["--shards", ",".join(shard_names), "--out", out])
            self.assertEqual(rc, 0)
            with open(out, encoding="utf-8") as f:
                paths.append(json.load(f)["fp_dump_file"])
        self.assertNotEqual(paths[0], paths[1])
        for pth in paths:
            self.assertTrue(os.path.exists(os.path.join(self.d, pth)), pth)


class TestCensusCompleteness(CensusRunBase):
    def test_failed_shard_is_recorded_not_silently_zero(self):
        def fake(path):
            if path == "/.well-known/agent.json":
                return 200, {"version": "x", "limits": {}}, 1
            if path == "/kv/did-aa?format=json":
                return 429, None, 0
            raise AssertionError(path)

        rc, res = self.run_census(["--shards", "aa", "--no-legacy"], fake)
        self.assertEqual(rc, 3)
        self.assertEqual(res["sharded"]["namespaces_failed"], ["aa"])
        self.assertEqual(res["sharded"]["namespaces_nonempty"], 0)
        self.assertFalse(res["population"]["complete"])
        self.assertEqual(res["population"]["incomplete_reason"]["shards_failed"], ["aa"])

    def test_incomplete_census_exits_nonzero_and_marks_the_fp_dump(self):
        """A shard outage must not read as "registrations went down".

        Non-zero exit stops a wrapper script, and the dump does not take the
        daily name.
        """

        def fake(path):
            if path == "/.well-known/agent.json":
                return 200, {"version": "x", "limits": {}}, 1
            if path == "/kv/did-aa?format=json":
                return 200, {"keys": ["1" * 14]}, 5
            if path == "/kv/did-bb?format=json":
                return 429, None, 0
            raise AssertionError(path)

        rc, _ = self.run_census(["--shards", "aa,bb", "--no-legacy"], fake)
        self.assertEqual(rc, 3)
        names = sorted(os.listdir(self.d))
        self.assertTrue(any(n.endswith(".PARTIAL") for n in names), names)
        self.assertFalse(
            any(n.endswith(".fps.txt") for n in names),
            f"an incomplete census took the plain dump name: {names}",
        )

    def test_legacy_failure_also_marks_incomplete(self):
        def fake(path):
            if path == "/.well-known/agent.json":
                return 200, {"version": "x", "limits": {}}, 1
            if path == "/kv/did?format=json":
                return 503, None, 0
            if path == "/kv/did-aa?format=json":
                return 200, {"keys": ["1" * 14]}, 5
            raise AssertionError(path)

        rc, res = self.run_census(["--shards", "aa"], fake)
        self.assertEqual(rc, 3)
        self.assertFalse(res["population"]["complete"])
        self.assertTrue(res["population"]["incomplete_reason"]["legacy_failed"])

    def test_full_coverage_run_is_marked_complete(self):
        """Only legacy plus all 256 shards with no failures counts as complete."""
        shard_names = [f"{i:02x}" for i in range(256)]

        def fake(path):
            if path == "/.well-known/agent.json":
                return 200, {"version": "x", "limits": {"notes_per_namespace": 4}}, 1
            if path == "/kv/did?format=json":
                return 200, {"keys": ["a" * 16]}, 5
            if path.startswith("/kv/did-") and path.endswith("?format=json"):
                return 200, {"keys": ["1" * 14]}, 5
            raise AssertionError(path)

        rc, res = self.run_census(["--shards", ",".join(shard_names)], fake)
        self.assertEqual(rc, 0)
        self.assertTrue(res["population"]["complete"])
        self.assertIsNone(res["population"]["incomplete_reason"])
        self.assertFalse(any(n.endswith(".PARTIAL") for n in os.listdir(self.d)))

    def test_no_legacy_run_is_never_complete(self):
        """--no-legacy misses one side of the population however many shards it walks."""
        shard_names = [f"{i:02x}" for i in range(256)]

        def fake(path):
            if path == "/.well-known/agent.json":
                return 200, {"version": "x", "limits": {}}, 1
            if path.startswith("/kv/did-") and path.endswith("?format=json"):
                return 200, {"keys": ["1" * 14]}, 5
            raise AssertionError(path)

        rc, res = self.run_census(["--shards", ",".join(shard_names), "--no-legacy"], fake)
        self.assertEqual(rc, 3)
        self.assertFalse(res["population"]["complete"])
        self.assertTrue(res["population"]["incomplete_reason"]["legacy_skipped"])

    def test_stdout_only_mode_still_signals_incompleteness(self):
        def fake(path):
            if path == "/.well-known/agent.json":
                return 200, {"version": "x", "limits": {}}, 1
            if path == "/kv/did-aa?format=json":
                return 200, {"keys": ["1" * 14]}, 5
            raise AssertionError(path)

        with mock.patch.object(dc, "get_json", side_effect=fake), mock.patch.object(
            dc.time, "sleep"
        ), mock.patch("sys.stdout"):
            rc = dc.main(["--shards", "aa", "--no-legacy", "--out", "-"])
        self.assertEqual(rc, 3)


class TestShardArguments(CensusRunBase):
    def test_repeating_one_prefix_256_times_is_not_a_complete_walk(self):
        """Completeness is set membership, not a count.

        A count-based check would call 256 copies of `aa` a full walk and publish
        one namespace as the population.
        """

        def fake(path):
            if path == "/.well-known/agent.json":
                return 200, {"version": "x", "limits": {}}, 1
            if path == "/kv/did?format=json":
                return 200, {"keys": ["a" * 16]}, 5
            if path == "/kv/did-aa?format=json":
                return 200, {"keys": ["1" * 14]}, 5
            raise AssertionError(path)

        rc, res = self.run_census(["--shards", ",".join(["aa"] * 256)], fake)
        self.assertEqual(rc, 3)
        self.assertFalse(res["population"]["complete"])
        reason = res["population"]["incomplete_reason"]
        self.assertEqual(reason["shards_probed"], 1)
        self.assertEqual(reason["shards_missing_count"], 255)

    def test_non_hex_prefixes_are_rejected_before_any_request(self):
        with mock.patch.object(dc, "get_json", side_effect=AssertionError("no requests")):
            with mock.patch("sys.stdout"):
                rc = dc.main(["--shards", "zz,00", "--out", "-"])
        self.assertEqual(rc, 2)

    def test_prefixes_are_case_normalised(self):
        def fake(path):
            if path == "/.well-known/agent.json":
                return 200, {"version": "x", "limits": {}}, 1
            if path == "/kv/did-ab?format=json":
                return 200, {"keys": ["1" * 14]}, 5
            raise AssertionError(path)

        rc, res = self.run_census(["--shards", "AB", "--no-legacy"], fake)
        self.assertEqual(rc, 3)
        self.assertEqual(res["sharded"]["namespaces_probed"], 1)


class TestPacing(unittest.TestCase):
    def test_default_sleep_keeps_a_full_walk_under_half_the_read_budget(self):
        # 257 requests against a published reads_per_minute_per_ip of 600,
        # leaving half the budget for anything else on the same address.
        self.assertLessEqual(60.0 / dc.SLEEP_S, 300.0)

    def test_sleep_is_settable_because_the_docs_say_to_raise_it(self):
        slept = []

        def fake(path):
            if path == "/.well-known/agent.json":
                return 200, {"version": "x", "limits": {}}, 1
            return 200, {"keys": []}, 1

        with mock.patch.object(dc, "get_json", side_effect=fake), mock.patch.object(
            dc.time, "sleep", side_effect=slept.append
        ), mock.patch("sys.stdout"):
            dc.main(["--shards", "aa", "--no-legacy", "--sleep", "1.5", "--out", "-"])
        self.assertTrue(slept)
        self.assertTrue(all(x == 1.5 for x in slept), slept)


if __name__ == "__main__":
    unittest.main()
