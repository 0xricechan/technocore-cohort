#!/usr/bin/env python3
"""Tests for archive.py.

The archive is the evidence every other number rests on, so what is pinned here
is mostly about not lying: never advance the cursor past a response that was not
fully parsed, never append the same window twice, and always record a band that
could not be fetched.  Nothing here touches the network.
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

import archive as ar  # noqa: E402


def msg(seq, text="hello", sender="did:key:zA", ts="2026-08-20T00:00:00Z"):
    return {"seq": seq, "ts": ts, "from": sender, "text": text}


class TestIsRoomMessage(unittest.TestCase):
    def test_accepts_a_well_formed_message(self):
        self.assertTrue(ar.is_room_message(msg(1)))

    def test_rejects_non_dict(self):
        for bad in ("string", 5, None, ["seq"]):
            self.assertFalse(ar.is_room_message(bad), bad)

    def test_rejects_bool_seq(self):
        # bool is an int in Python; True would sort and compare as seq 1.
        m = msg(1)
        m["seq"] = True
        self.assertFalse(ar.is_room_message(m))

    def test_rejects_string_seq(self):
        # Do not quietly coerce: the upstream type changing is itself the anomaly.
        m = msg(1)
        m["seq"] = "9"
        self.assertFalse(ar.is_room_message(m))

    def test_rejects_non_positive_seq(self):
        for s in (0, -1):
            m = msg(1)
            m["seq"] = s
            self.assertFalse(ar.is_room_message(m))

    def test_rejects_missing_or_wrongly_typed_from_and_text(self):
        m = msg(1)
        del m["from"]
        self.assertFalse(ar.is_room_message(m))
        m = msg(1)
        m["text"] = None
        self.assertFalse(ar.is_room_message(m))


class TestAppendMessages(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _lines(self, room="r"):
        with open(os.path.join(self.d, f"{room}.jsonl"), encoding="utf-8") as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    def test_appends_and_moves_the_cursor(self):
        n, gaps = ar.append_messages(self.d, "r", [msg(1), msg(2)], count=2)
        self.assertEqual(n, 2)
        self.assertEqual(gaps, [])
        self.assertEqual(ar.read_cursor(self.d, "r"), 2)
        self.assertEqual([m["seq"] for m in self._lines()], [1, 2])

    def test_replaying_the_same_window_appends_nothing(self):
        # Two concurrent runs both reading the same cursor would otherwise append
        # the window twice, which inflates post counts downstream.
        ar.append_messages(self.d, "r", [msg(1), msg(2)], count=2)
        n, _ = ar.append_messages(self.d, "r", [msg(1), msg(2)], count=2)
        self.assertEqual(n, 0)
        self.assertEqual(len(self._lines()), 2)

    def test_messages_are_stored_verbatim(self):
        # The archive is evidence; extra fields and exact text must survive.
        m = msg(1, text="line\n\nwith  spaces")
        m["sig"] = "abc"
        ar.append_messages(self.d, "r", [m], count=1)
        stored = self._lines()[0]
        self.assertEqual(stored, m)

    def test_out_of_order_input_is_sorted(self):
        ar.append_messages(self.d, "r", [msg(3), msg(1), msg(2)], count=3)
        self.assertEqual([m["seq"] for m in self._lines()], [1, 2, 3])
        self.assertEqual(ar.read_cursor(self.d, "r"), 3)

    def test_first_append_never_records_a_gap(self):
        # Starting at seq 500 is a fresh archive, not a missing 499 messages.
        _, gaps = ar.append_messages(self.d, "r", [msg(500)], count=1)
        self.assertEqual(gaps, [])
        self.assertFalse(os.path.exists(os.path.join(self.d, "r.gaps.jsonl")))

    def test_gap_is_recorded_with_truncated_true_when_the_page_was_full(self):
        ar.append_messages(self.d, "r", [msg(1)], count=1)
        _, gaps = ar.append_messages(self.d, "r", [msg(5)], count=200, limit=200)
        gap = gaps[0]
        self.assertEqual((gap["after"], gap["first"], gap["lost"]), (1, 5, 3))
        self.assertTrue(gap["truncated"])
        with open(os.path.join(self.d, "r.gaps.jsonl"), encoding="utf-8") as f:
            recs = [json.loads(ln) for ln in f if ln.strip()]
        self.assertEqual(len(recs), 1)
        self.assertIn("detected_at", recs[0])

    def test_gap_records_are_fsynced_before_the_cursor_moves(self):
        # If the gap file were lost to a crash the cursor survived, the band would
        # be unreachable *and* unrecorded: the archive would look complete.
        ar.append_messages(self.d, "r", [msg(1)], count=1)
        synced = []
        real = os.fsync
        with mock.patch.object(os, "fsync", side_effect=lambda fd: (synced.append(fd), real(fd))[1]):
            ar.append_messages(self.d, "r", [msg(5)], count=200, limit=200)
        # gaps file, messages file, and the cursor's temp file
        self.assertGreaterEqual(len(synced), 3)

    def test_gap_with_a_short_page_is_not_truncated(self):
        # A short page means the server had nothing more to give, so the band is
        # genuinely absent rather than cut off - a different thing entirely.
        ar.append_messages(self.d, "r", [msg(1)], count=1)
        _, gaps = ar.append_messages(self.d, "r", [msg(5)], count=1, limit=200)
        self.assertFalse(gaps[0]["truncated"])
        self.assertEqual(gaps[0]["lost"], 3)

    def test_contiguous_append_records_no_gap(self):
        ar.append_messages(self.d, "r", [msg(1)], count=1)
        _, gaps = ar.append_messages(self.d, "r", [msg(2)], count=1)
        self.assertEqual(gaps, [])

    def test_a_hole_inside_one_response_is_recorded(self):
        """Cursor 10, response [11, 13].

        The first row is contiguous so the leading-gap check passes, but the
        cursor still moves to 13 and 12 becomes unreachable.  Without this the
        totals would report no loss.
        """
        ar.append_messages(self.d, "r", [msg(10)], count=1)
        _, gaps = ar.append_messages(self.d, "r", [msg(11), msg(13)], count=2, limit=200)
        self.assertEqual(len(gaps), 1)
        self.assertEqual((gaps[0]["after"], gaps[0]["first"], gaps[0]["lost"]), (11, 13, 1))
        self.assertFalse(gaps[0]["truncated"])
        self.assertEqual(ar.read_cursor(self.d, "r"), 13)

    def test_a_leading_gap_and_an_internal_gap_are_both_recorded(self):
        ar.append_messages(self.d, "r", [msg(1)], count=1)
        _, gaps = ar.append_messages(self.d, "r", [msg(5), msg(9)], count=2, limit=200)
        self.assertEqual([(g["after"], g["first"]) for g in gaps], [(1, 5), (5, 9)])
        with open(os.path.join(self.d, "r.gaps.jsonl"), encoding="utf-8") as f:
            self.assertEqual(len([ln for ln in f if ln.strip()]), 2)

    def test_multiple_internal_holes_are_all_recorded(self):
        ar.append_messages(self.d, "r", [msg(1)], count=1)
        _, gaps = ar.append_messages(self.d, "r", [msg(2), msg(4), msg(7)], count=3, limit=200)
        self.assertEqual([g["lost"] for g in gaps], [1, 2])


class TestFetchRoom(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_one_request_per_call(self):
        """No paging: a room holds ~200 messages and limit caps at 200, so one
        request already takes everything reachable.  A second could only return
        newer arrivals, which the next run picks up anyway."""
        page = (200, {"messages": [msg(1), msg(2)], "count": 2})
        with mock.patch.object(ar, "get_json", return_value=page) as g:
            st = ar.fetch_room(self.d, "r", sleep_s=0, limit=2)
        self.assertEqual(g.call_count, 1)
        self.assertEqual(st["requests"], 1)
        self.assertEqual(st["appended"], 2)
        self.assertEqual(st["cursor_after"], 2)

    def test_a_full_response_is_flagged(self):
        # Filling the response at the limit means more arrived than one request
        # can carry, so the room needs visiting more often.
        page = (200, {"messages": [msg(1), msg(2)], "count": 2})
        with mock.patch.object(ar, "get_json", return_value=page):
            st = ar.fetch_room(self.d, "r", sleep_s=0, limit=2)
        self.assertTrue(st["response_was_full"])

    def test_a_short_response_is_not_flagged(self):
        page = (200, {"messages": [msg(1)], "count": 1})
        with mock.patch.object(ar, "get_json", return_value=page):
            st = ar.fetch_room(self.d, "r", sleep_s=0, limit=200)
        self.assertFalse(st["response_was_full"])

    def test_the_cursor_is_sent_as_since(self):
        ar.append_messages(self.d, "r", [msg(7)], count=1)
        seen = {}

        def fake(path, sleep_s=0.0):
            seen["path"] = path
            return 200, {"messages": [], "count": 0}

        with mock.patch.object(ar, "get_json", side_effect=fake):
            ar.fetch_room(self.d, "r", sleep_s=0)
        self.assertIn("since=7", seen["path"])

    def test_malformed_elements_hold_the_cursor(self):
        """Never advance past a response that could not be fully parsed.

        Advancing would skip those seq numbers permanently, with no record that
        anything was skipped.
        """
        ar.append_messages(self.d, "r", [msg(1)], count=1)
        bad = (200, {"messages": [msg(2), {"seq": 3, "from": None, "text": "x"}], "count": 2})
        with mock.patch.object(ar, "get_json", return_value=bad):
            st = ar.fetch_room(self.d, "r", sleep_s=0, limit=200)
        self.assertEqual(ar.read_cursor(self.d, "r"), 1)
        self.assertEqual(st["appended"], 0)
        self.assertTrue(any("malformed" in e for e in st["errors"]))

    def test_http_error_is_reported_not_swallowed(self):
        with mock.patch.object(ar, "get_json", return_value=(503, None)):
            st = ar.fetch_room(self.d, "r", sleep_s=0)
        self.assertEqual(st["appended"], 0)
        self.assertEqual(st["errors"], ["http 503"])

    def test_messages_not_a_list_is_reported(self):
        with mock.patch.object(ar, "get_json", return_value=(200, {"messages": "nope"})):
            st = ar.fetch_room(self.d, "r", sleep_s=0)
        self.assertIn("messages is not a list", st["errors"])

    def test_broken_count_falls_back_to_the_observed_length(self):
        page = (200, {"messages": [msg(1)], "count": "banana"})
        with mock.patch.object(ar, "get_json", return_value=page):
            st = ar.fetch_room(self.d, "r", sleep_s=0, limit=200)
        self.assertEqual(st["appended"], 1)

    def test_gaps_are_surfaced_in_the_stats(self):
        ar.append_messages(self.d, "r", [msg(1)], count=1)
        page = (200, {"messages": [msg(9)], "count": 1})
        with mock.patch.object(ar, "get_json", return_value=page):
            st = ar.fetch_room(self.d, "r", sleep_s=0, limit=200)
        self.assertEqual(len(st["gaps"]), 1)
        self.assertEqual(st["gaps"][0]["lost"], 7)
        self.assertFalse(st["gaps"][0]["recoverable"])


class TestListRooms(unittest.TestCase):
    def test_reads_the_object_shape_with_total(self):
        # Measured at 0.9.3: the response is an object, not an array.  Reading it
        # as an array made every listing look like a failure.
        body = {"rooms": [{"room": "lobby", "last_seq": 5}], "total": 8518, "capacity": 10240}
        with mock.patch.object(ar, "get_json", return_value=(200, body)):
            entries, notes = ar.list_rooms(500)
        self.assertEqual([e["room"] for e in entries], ["lobby"])
        self.assertEqual(notes["service_total_rooms"], 8518)
        self.assertEqual(notes["service_room_capacity"], 10240)

    def test_total_against_returned_measures_the_cap(self):
        body = {"rooms": [{"room": "lobby", "last_seq": 5}], "total": 8518}
        with mock.patch.object(ar, "get_json", return_value=(200, body)):
            _, notes = ar.list_rooms(500)
        self.assertTrue(notes["listing_is_capped"])
        self.assertIn("cannot be discovered", notes["cap_note"])

    def test_a_complete_listing_is_not_called_capped(self):
        body = {"rooms": [{"room": "lobby", "last_seq": 5}], "total": 1}
        with mock.patch.object(ar, "get_json", return_value=(200, body)):
            _, notes = ar.list_rooms(500)
        self.assertFalse(notes["listing_is_capped"])

    def test_without_a_total_the_cap_is_unknown_not_false(self):
        with mock.patch.object(ar, "get_json", return_value=(200, [{"room": "lobby", "last_seq": 1}])):
            entries, notes = ar.list_rooms(500)
        self.assertEqual([e["room"] for e in entries], ["lobby"])
        self.assertIsNone(notes["listing_is_capped"])
        self.assertIn("fallback witness", notes["cap_note"])

    def test_malformed_entries_are_skipped_and_counted(self):
        body = {
            "rooms": [
                {"room": "lobby", "last_seq": 5},
                {"room": "NOT VALID", "last_seq": 1},
                "junk",
                {"last_seq": 3},
            ],
            "total": 4,
        }
        with mock.patch.object(ar, "get_json", return_value=(200, body)):
            entries, notes = ar.list_rooms(500)
        self.assertEqual([e["room"] for e in entries], ["lobby"])
        self.assertEqual(notes["returned"], 4)
        self.assertEqual(notes["usable"], 1)
        self.assertEqual(notes["skipped_malformed"], 3)

    def test_a_nonnumeric_last_seq_is_malformed_not_a_crash(self):
        # last_seq drives every fetch decision; coercing a garbled one would
        # invent a cursor, and sorting on it used to raise.
        body = {"rooms": [{"room": "lobby", "last_seq": "unknown"}], "total": 1}
        with mock.patch.object(ar, "get_json", return_value=(200, body)):
            entries, notes = ar.list_rooms(500)
        self.assertEqual(entries, [])
        self.assertEqual(notes["skipped_malformed"], 1)

    def test_last_seq_is_normalised_to_an_int(self):
        body = {"rooms": [{"room": "lobby", "last_seq": "42"}], "total": 1}
        with mock.patch.object(ar, "get_json", return_value=(200, body)):
            entries, _ = ar.list_rooms(500)
        self.assertEqual(entries[0]["last_seq"], 42)

    def test_failure_is_an_error_not_an_empty_service(self):
        with mock.patch.object(ar, "get_json", return_value=(503, None)):
            entries, notes = ar.list_rooms(500)
        self.assertEqual(entries, [])
        self.assertIn("error", notes)

    def test_an_unexpected_shape_is_an_error(self):
        with mock.patch.object(ar, "get_json", return_value=(200, "surprise")):
            entries, notes = ar.list_rooms(500)
        self.assertEqual(entries, [])
        self.assertIn("unexpected listing shape", notes["error"])

    def test_rooms_command_survives_a_garbled_listing(self):
        body = {"rooms": [{"room": "lobby", "last_seq": "unknown"}], "total": 1}
        with mock.patch.object(ar, "get_json", return_value=(200, body)), mock.patch("sys.stdout"):
            rc = ar.main(["--sleep", "0", "rooms", "--dir", tempfile.mkdtemp(), "--no-probe-cap"])
        self.assertEqual(rc, 1)


class TestListingCapWitness(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _touch(self, name):
        with open(os.path.join(self.d, name), "w", encoding="utf-8") as f:
            f.write("")

    def test_a_room_we_archived_but_the_listing_omits_is_a_witness(self):
        self._touch("lobby.jsonl")
        self._touch("hidden.jsonl")
        w = ar.listing_cap_witness(self.d, [{"room": "lobby"}])
        self.assertEqual(w["archived_but_not_listed"], ["hidden"])
        self.assertEqual(w["archived_but_not_listed_count"], 1)
        self.assertIn("lower bounds", w["verdict"])

    def test_gaps_files_are_not_mistaken_for_rooms(self):
        self._touch("lobby.jsonl")
        self._touch("lobby.gaps.jsonl")
        w = ar.listing_cap_witness(self.d, [{"room": "lobby"}])
        self.assertEqual(w["archived_rooms"], 1)
        self.assertEqual(w["archived_but_not_listed"], [])

    def test_no_witness_is_not_a_claim_that_nothing_is_hidden(self):
        self._touch("lobby.jsonl")
        w = ar.listing_cap_witness(self.d, [{"room": "lobby"}])
        self.assertEqual(w["archived_but_not_listed_count"], 0)
        self.assertIn("no witness", w["verdict"])

    def test_missing_dir_does_not_raise(self):
        w = ar.listing_cap_witness(os.path.join(self.d, "nope"), [{"room": "lobby"}])
        self.assertEqual(w["archived_rooms"], 0)

    def test_no_listing_run_reports_no_witness_rather_than_a_false_one(self):
        # With --no-listing there is nothing to be absent from; claiming a
        # witness would turn the flag into fabricated evidence of a cap.
        ar.append_messages(self.d, "lobby", [msg(1)], count=1)
        out = []
        with mock.patch.object(ar, "get_json", return_value=(200, {"messages": [], "count": 0})), \
                mock.patch.object(sys, "stdout", mock.MagicMock(write=out.append)):
            rc = ar.main(
                ["--sleep", "0", "sync", "--dir", self.d, "--rooms", "lobby", "--no-listing"]
            )
        self.assertEqual(rc, 0)
        w = json.loads("".join(out))["cap_witness"]
        self.assertFalse(w["measurable"])
        self.assertIn("no room listing", w["reason"])


class TestSyncTargets(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_a_locally_known_room_missing_from_the_listing_is_still_fetched(self):
        """The listing returns 200 of thousands, so rooms drop out of it routinely.

        Without this the archive would stop following a room it already had, and
        the room would age out for good while cap_witness merely noted it.
        """
        ar.append_messages(self.d, "dropped", [msg(1)], count=1)
        listing = {"rooms": [{"room": "listed", "last_seq": 9}], "total": 8529}
        fetched = []

        def fake(path, sleep_s=0.0):
            if path.startswith("/rooms"):
                return 200, listing
            fetched.append(path.split("/r/")[1].split("?")[0])
            return 200, {"messages": [], "count": 0}

        with mock.patch.object(ar, "get_json", side_effect=fake), mock.patch("sys.stdout"):
            rc = ar.main(["--sleep", "0", "sync", "--dir", self.d])
        self.assertEqual(rc, 0)
        self.assertIn("dropped", fetched)
        self.assertIn("listed", fetched)

    def test_unlisted_rooms_respect_the_run_budget(self):
        for i in range(4):
            ar.append_messages(self.d, f"room{i}", [msg(1)], count=1)
        listing = {"rooms": [], "total": 8529}
        out = []

        def fake(path, sleep_s=0.0):
            if path.startswith("/rooms"):
                return 200, listing
            return 200, {"messages": [], "count": 0}

        with mock.patch.object(ar, "get_json", side_effect=fake), mock.patch.object(
            sys, "stdout", mock.MagicMock(write=out.append)
        ):
            ar.main(["--sleep", "0", "sync", "--dir", self.d, "--max-rooms", "2"])
        summary = json.loads("".join(out))
        self.assertEqual(summary["rooms_fetched"], 2)
        self.assertEqual(summary["listing"]["unlisted_local_rooms_included"], 2)
        self.assertEqual(summary["listing"]["unlisted_local_rooms_deferred"], 2)


class TestCli(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_there_is_no_flag_to_lower_the_fetch_limit(self):
        """A smaller page still returns the most recent messages.

        Advancing the cursor to the top of a short page would step over retained
        messages the page left out - and on a first run, with no gap recorded.
        So the knob does not exist; --sleep is the way to be gentler.
        """
        with self.assertRaises(SystemExit):
            with mock.patch("sys.stderr", mock.MagicMock()):
                ar.main(["--fetch-limit", "50", "sync", "--dir", self.d])

    def test_sync_always_requests_the_server_maximum(self):
        seen = {}

        def fake(path, sleep_s=0.0):
            seen["path"] = path
            return 200, {"messages": [], "count": 0}

        with mock.patch.object(ar, "get_json", side_effect=fake), mock.patch("sys.stdout"):
            ar.main(["--sleep", "0", "sync", "--dir", self.d, "--rooms", "lobby", "--no-listing"])
        self.assertIn(f"limit={ar.FETCH_LIMIT}", seen["path"])

    def test_invalid_room_names_are_rejected(self):
        rc = ar.main(["sync", "--dir", self.d, "--rooms", "Bad Name", "--no-listing"])
        self.assertEqual(rc, 2)

    def test_dry_run_makes_no_requests(self):
        with mock.patch.object(ar, "get_json", side_effect=AssertionError("no requests in dry run")):
            with mock.patch("sys.stdout"):
                rc = ar.main(
                    ["sync", "--dir", self.d, "--rooms", "lobby", "--no-listing", "--dry-run"]
                )
        self.assertEqual(rc, 0)

    def test_a_failed_room_makes_the_run_fail(self):
        """A room that errored is a room not archived.

        Its retention window keeps rolling, so a scheduled run that reports
        success turns a transient failure into permanent loss.
        """
        out = []
        with mock.patch.object(ar, "get_json", return_value=(503, None)), mock.patch.object(
            sys, "stdout", mock.MagicMock(write=out.append)
        ):
            rc = ar.main(
                ["--sleep", "0", "sync", "--dir", self.d, "--rooms", "lobby", "--no-listing"]
            )
        self.assertEqual(rc, 4)
        self.assertIn("lobby", json.loads("".join(out))["rooms_with_errors"])

    def test_a_clean_run_succeeds(self):
        out = []
        with mock.patch.object(
            ar, "get_json", return_value=(200, {"messages": [], "count": 0})
        ), mock.patch.object(sys, "stdout", mock.MagicMock(write=out.append)):
            rc = ar.main(
                ["--sleep", "0", "sync", "--dir", self.d, "--rooms", "lobby", "--no-listing"]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads("".join(out))["rooms_with_errors"], {})

    def test_sync_reports_unfetched_totals(self):
        ar.append_messages(self.d, "lobby", [msg(1)], count=1)
        page = (200, {"messages": [msg(9)], "count": 1})
        out = []
        with mock.patch.object(ar, "get_json", return_value=page), mock.patch.object(
            sys, "stdout", mock.MagicMock(write=out.append)
        ):
            rc = ar.main(
                ["--sleep", "0", "sync", "--dir", self.d, "--rooms", "lobby", "--no-listing"]
            )
        self.assertEqual(rc, 0)
        summary = json.loads("".join(out))
        self.assertEqual(summary["messages_lost_permanently"], 7)
        self.assertEqual(summary["rooms_with_new_gaps"], ["lobby"])


if __name__ == "__main__":
    unittest.main()
