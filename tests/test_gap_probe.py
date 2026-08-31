#!/usr/bin/env python3
"""Tests for gap_probe.py.

What is pinned here is the boundary logic, because that is the whole tool: the
minimum seq of a fresh window response is the only external evidence for whether
a recorded band can still be fetched, and classifying it wrong lies in both
directions - a LOST band marked recoverable sends the archiver chasing ghosts,
a recoverable band marked LOST throws away bytes that were still in reach.
Nothing here touches the network.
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

import gap_probe as gp  # noqa: E402


def msg(seq):
    return {"seq": seq, "ts": "2026-08-20T00:00:00Z", "from": "did:key:zA", "text": "x"}


def gap(after, first, **kw):
    g = {"after": after, "first": first, "lost": first - after - 1, "count": 200,
         "limit": 200, "truncated": True, "recoverable": False,
         "detected_at": "2026-08-20T00:00:00Z"}
    g.update(kw)
    return g


class TestClassify(unittest.TestCase):
    # band is [after+1 .. first-1]; window_min is the ring boundary

    def test_band_fully_inside_window_is_recoverable(self):
        # window covers seqs 100..299; band 150..159 is entirely in reach
        self.assertEqual(gp.classify(gap(149, 160), 100), "RECOVERABLE")

    def test_band_start_exactly_on_boundary_is_recoverable(self):
        self.assertEqual(gp.classify(gap(99, 160), 100), "RECOVERABLE")

    def test_band_straddling_boundary_is_partial(self):
        # band 50..149 with boundary at 100: 50..99 gone, 100..149 in reach
        self.assertEqual(gp.classify(gap(49, 150), 100), "PARTIAL")

    def test_band_one_below_boundary_is_partial_not_lost(self):
        # band ends exactly AT the boundary: that single seq is still in reach
        self.assertEqual(gp.classify(gap(49, 101), 100), "PARTIAL")

    def test_band_entirely_below_boundary_is_lost(self):
        self.assertEqual(gp.classify(gap(49, 99), 100), "LOST")

    def test_band_far_below_boundary_is_lost(self):
        self.assertEqual(gp.classify(gap(10, 50), 100), "LOST")


class TestProbeRoom(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir)

    def write_gaps(self, room, gaps):
        with open(os.path.join(self.dir, f"{room}.gaps.jsonl"), "w", encoding="utf-8") as f:
            for g in gaps:
                f.write(json.dumps(g) + "\n")

    def test_report_counts_and_marks_nothing_without_heal(self):
        self.write_gaps("lobby", [gap(149, 160), gap(10, 50)])
        window = [msg(s) for s in range(100, 300)]
        with mock.patch.object(gp, "fetch_window", return_value=(window, None)):
            stat = gp.probe_room(self.dir, "lobby", 0.0, heal=False)
        self.assertEqual((stat["recoverable"], stat["partial"], stat["lost"]), (1, 0, 1))
        self.assertEqual(stat["seqs_saved"], 10)
        self.assertEqual(stat["seqs_gone"], 39)
        # report mode is read-only against the archive, not just the service
        raw = open(os.path.join(self.dir, "lobby.gaps.jsonl")).read()
        self.assertNotIn("probed_at", raw)

    def test_heal_writes_recovered_bytes_with_provenance(self):
        self.write_gaps("lobby", [gap(149, 160)])
        window = [msg(s) for s in range(100, 300)]
        with mock.patch.object(gp, "fetch_window", return_value=(window, None)):
            stat = gp.probe_room(self.dir, "lobby", 0.0, heal=True)
        self.assertEqual(stat["seqs_saved"], 10)
        healed = [json.loads(l) for l in open(os.path.join(self.dir, "lobby.healed.jsonl"))]
        self.assertEqual([m["seq"] for m in healed], list(range(150, 160)))
        self.assertTrue(all(m["healed_from_gap"] for m in healed))
        # healed file is in seq order even if the window arrived unordered
        gaps = [json.loads(l) for l in open(os.path.join(self.dir, "lobby.gaps.jsonl"))]
        self.assertTrue(gaps[0]["recoverable"])
        self.assertTrue(gaps[0]["healed"])
        self.assertEqual(gaps[0]["class"], "RECOVERABLE")

    def test_fetch_failure_touches_nothing(self):
        self.write_gaps("lobby", [gap(149, 160)])
        before = open(os.path.join(self.dir, "lobby.gaps.jsonl")).read()
        with mock.patch.object(gp, "fetch_window", return_value=([], "http 429")):
            stat = gp.probe_room(self.dir, "lobby", 0.0, heal=True)
        self.assertEqual(stat["error"], "http 429")
        self.assertEqual(open(os.path.join(self.dir, "lobby.gaps.jsonl")).read(), before)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "lobby.healed.jsonl")))

    def test_no_gaps_file_is_a_noop(self):
        stat = gp.probe_room(self.dir, "quiet-room", 0.0, heal=True)
        self.assertEqual(stat["gaps"], 0)


if __name__ == "__main__":
    unittest.main()
