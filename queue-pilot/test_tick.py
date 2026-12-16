from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3
import unittest

from admission import Admission, Rejected
from fixture_profile import PROFILE
from github_queue import repo_path, snapshot
from read_app import Reader
from tick import poll_tick

NOW = 1735732800
BASE = repo_path(PROFILE)
RUNS = f"{BASE}/actions/workflows/{PROFILE.workflow_id}/runs"
EXACT_A = f"{BASE}/actions/runs/3"
JOBS_A = f"{EXACT_A}/attempts/1/jobs?per_page=100"


class Tick(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.db"
        self.admission = Admission(self.path, PROFILE)
        self.addCleanup(self.admission.db.close)
        self.repo = {"id": PROFILE.repository_id, "full_name": PROFILE.full_name, "private": True}
        self.runs = {
            i: {"id": i, "workflow_id": PROFILE.workflow_id, "run_attempt": 1,
                "event": "workflow_dispatch", "head_branch": PROFILE.branch, "head_sha": PROFILE.head_sha,
                "repository": self.repo, "head_repository": self.repo,
                "created_at": "2025-01-01T01:00:00Z", "status": "in_progress"}
            for i in (3, 4)
        }
        self.jobs = {
            i: [{"id": i * 10 + j, "run_id": i, "head_sha": PROFILE.head_sha, "name": f"slot-{j}",
                 "status": "queued", "labels": [PROFILE.runner_label], "runner_id": 0}
                for j in range(1, 5)]
            for i in self.runs
        }
        self.requests = []
        self.clock_value = NOW

    def get(self, path):
        self.requests.append(path)
        if path == BASE:
            return self.repo
        if path.startswith(RUNS + "?"):
            visible = [run for run in self.runs.values() if run["status"] != "completed"]
            return {"total_count": len(visible), "workflow_runs": visible}
        for number, run in self.runs.items():
            if path == f"{BASE}/actions/runs/{number}":
                return run
            if path == f"{BASE}/actions/runs/{number}/attempts/1/jobs?per_page=100":
                jobs = self.jobs[number]
                return {"total_count": len(jobs), "jobs": jobs}
        raise AssertionError(path)

    def poll(self, get=None, *, not_before=NOW - 86400):
        return poll_tick(self.admission, get or self.get, not_before=not_before,
                         clock=lambda: self.clock_value)

    def complete_a(self):
        self.runs[3]["status"] = "completed"
        for job in self.jobs[3]:
            job.update(status="completed", runner_id=None)

    def a_states(self):
        return dict(self.admission.db.execute("SELECT job, state FROM jobs WHERE run=3"))

    def test_duplicate_discovery_keeps_same_reservations_and_global_capacity(self):
        first = self.poll()
        self.assertEqual([offer.job_id for offer in first], [31, 32, 33, 34])
        self.assertEqual(sum("attempts/1" in req for req in self.requests), 2)
        self.assertTrue(all(offer.vcpu == 8 for offer in first))
        self.assertEqual(self.poll(), first)

    def test_later_invalid_snapshot_makes_no_partial_reservations(self):
        self.jobs[4].pop()
        with self.assertRaises(ValueError):
            self.poll()
        self.assertEqual(self.admission.db.execute("SELECT count(*) FROM jobs").fetchone(), (0,))

    def test_store_error_rolls_back_entire_tick(self):
        for job in self.jobs[3][1:]:
            job.update(status="in_progress", runner_id=1)
        self.admission.db.executescript("""
            CREATE TRIGGER fail_second_run BEFORE INSERT ON jobs
            WHEN NEW.run = 4 BEGIN
                SELECT RAISE(ABORT, 'test write failure');
            END;
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.poll()
        self.assertEqual(self.admission.db.execute("SELECT count(*) FROM jobs").fetchone(), (0,))

    def test_tick_revalidates_first_snapshot_after_other_reads(self):
        def slow_get(path):
            result = self.get(path)
            if "/runs/4/attempts/" in path:
                self.clock_value += 9
            elif path.endswith("/runs/4"):
                self.clock_value += 9
            return result
        with self.assertRaises(Rejected):
            self.poll(slow_get)
        self.assertEqual(self.admission.db.execute("SELECT count(*) FROM jobs").fetchone(), (0,))

    def test_assignment_cancels_unclaimed_reservation_and_reuses_capacity(self):
        first = self.poll()
        self.jobs[3][0].update(status="in_progress", runner_id=1)
        second = self.poll()
        self.assertEqual(second[:3], first[1:])
        self.assertEqual(second[3].job_id, 41)
        self.assertNotIn(first[0], second)

    def test_terminal_observation_blocks_late_poll_and_survives_reopen(self):
        successor = Admission(self.path, PROFILE)
        self.addCleanup(successor.db.close)
        self.assertEqual(successor.db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
        next_runs = []
        old_clock = NOW

        def newer_get(path):
            result = self.get(path)
            if path.startswith(RUNS + "?"):
                return {"total_count": 1, "workflow_runs": [self.runs[3]]}
            return result

        def delayed_get(path):
            nonlocal old_clock
            result = deepcopy(self.get(path))
            if path.startswith(RUNS + "?"):
                return {"total_count": 1, "workflow_runs": [self.runs[3]]}
            if path == JOBS_A:
                self.complete_a()
                next_runs.append(poll_tick(successor, newer_get, not_before=NOW - 86400,
                                            clock=lambda: NOW + 1))
                old_clock = NOW + 1
            return result

        self.assertEqual(poll_tick(self.admission, delayed_get, not_before=NOW - 86400,
                                   clock=lambda: old_clock), ())
        self.assertEqual(next_runs, [()])
        self.assertEqual(self.a_states(), {})
        successor.db.close()
        self.admission.db.close()
        self.admission = Admission(self.path, PROFILE)
        self.addCleanup(self.admission.db.close)
        # Deliberately replay a still-fresh, exact old view with no new terminal read.
        self.runs[3]["status"] = "in_progress"
        for row in self.jobs[3]:
            row.update(status="queued", runner_id=0)
        self.clock_value = NOW + 1
        self.assertEqual([offer.job_id for offer in self.poll()], [41, 42, 43, 44])
        self.assertEqual(self.a_states(), {})

    def test_unverified_terminal_evidence_does_not_write_fence(self):
        self.poll()
        self.complete_a()

        def truncated_get(path):
            if path == JOBS_A:
                return {"total_count": 4, "jobs": self.jobs[3][:-1]}
            return self.get(path)

        self.assertEqual(self.poll(truncated_get), ())
        self.assertEqual(self.admission.db.execute("SELECT * FROM terminal_runs").fetchall(), [])
        self.assertEqual(self.a_states(), dict.fromkeys(range(31, 35), "reserved"))

    def test_terminal_run_missing_from_discovery_releases_capacity_for_next_run(self):
        def request(method, path, key, payload, cap, timeout):
            self.assertEqual(method, "GET")
            self.assertIsNone(payload)
            return 200, bytearray(json.dumps(self.get(path)), "utf-8")

        reader = Reader(PROFILE, request, None, lambda: self.clock_value)
        # Exercise the allowlisted GETs with synthetic, already-scoped reader state.
        reader.token, reader.expires = bytearray(b"fixture"), NOW + 300
        self.addCleanup(reader.close)
        self.assertEqual([offer.job_id for offer in self.poll(reader.get)], [31, 32, 33, 34])
        self.complete_a()
        self.requests.clear()

        self.assertEqual([offer.job_id for offer in self.poll(reader.get)], [41, 42, 43, 44])
        self.assertEqual(self.requests.count(EXACT_A), 1)
        self.assertEqual(self.requests.count(JOBS_A), 1)
        self.assertEqual(self.a_states(), dict.fromkeys(range(31, 35), "cancelled"))

    def test_invalid_missing_run_evidence_keeps_reservations(self):
        self.poll()
        self.complete_a()
        bad_replies = (
            (EXACT_A, dict(self.runs[3], id=4)),
            (EXACT_A, dict(self.runs[3], run_attempt=2)),
            (EXACT_A, dict(self.runs[3], head_repository=dict(self.repo, private=False))),
            (EXACT_A, dict(self.runs[3], status="in_progress")),
            (JOBS_A, {"total_count": 4, "jobs": self.jobs[3][:3]}),
            (JOBS_A, {"total_count": 4, "jobs": [
                dict(self.jobs[3][0], name=[]), *self.jobs[3][1:]]}),
            (JOBS_A, {"total_count": 4, "jobs": [
                dict(self.jobs[3][0], status="in_progress", runner_id=1), *self.jobs[3][1:]]}),
        )
        for route, reply in bad_replies:
            with self.subTest(route=route, reply=reply):
                self.requests.clear()

                def get(path):
                    if path == route:
                        self.requests.append(path)
                        return reply
                    return self.get(path)

                self.assertEqual(self.poll(get), ())
                self.assertIn(route, self.requests)
                self.assertEqual(self.a_states(), dict.fromkeys(range(31, 35), "reserved"))

    def test_moved_activation_watermark_prevents_release(self):
        self.poll()
        self.complete_a()
        self.runs[4]["created_at"] = "2025-01-01T02:00:00Z"
        self.requests.clear()

        self.assertEqual(self.poll(not_before=NOW - 10 * 3600), ())
        self.assertIn(EXACT_A, self.requests)
        self.assertNotIn(JOBS_A, self.requests)
        self.assertEqual(self.a_states(), dict.fromkeys(range(31, 35), "reserved"))

    def test_terminal_evidence_preserves_claimed_and_uncertain_tickets(self):
        first = self.poll()
        exact = snapshot(self.get, 3, profile=PROFILE, not_before=NOW - 86400, clock=lambda: NOW)
        self.assertTrue(self.admission.claim(first[0], exact, NOW))
        self.admission.recover()
        self.assertTrue(self.admission.claim(first[1], exact, NOW))
        self.complete_a()

        self.assertEqual([offer.job_id for offer in self.poll()], [41, 42])
        self.assertEqual(self.a_states(),
                         {31: "uncertain", 32: "claimed", 33: "cancelled", 34: "cancelled"})

    def test_four_missing_reserved_runs_are_each_checked_once(self):
        for run_id in (5, 6):
            self.runs[run_id] = dict(self.runs[4], id=run_id)
            self.jobs[run_id] = [dict(job, id=run_id * 10 + j, run_id=run_id)
                                 for j, job in enumerate(self.jobs[4], 1)]
        for jobs in self.jobs.values():
            for job in jobs[1:]:
                job.update(status="in_progress", runner_id=1)
        self.assertEqual([offer.run_id for offer in self.poll()], [3, 4, 5, 6])
        self.requests.clear()
        for run in self.runs.values():
            run["status"] = "completed"
        for jobs in self.jobs.values():
            for job in jobs:
                job.update(status="completed", runner_id=None)

        self.assertEqual(self.poll(), ())
        self.assertEqual(self.requests[3:], [
            path for run_id in (3, 4, 5, 6)
            for path in (f"{BASE}/actions/runs/{run_id}",
                         f"{BASE}/actions/runs/{run_id}/attempts/1/jobs?per_page=100")])
        self.assertEqual(self.admission.db.execute(
            "SELECT count(*) FROM jobs WHERE state='cancelled'").fetchone(), (4,))

    def test_store_error_rolls_back_terminal_release_and_new_reservations(self):
        first = self.poll()
        self.complete_a()
        self.admission.db.executescript("""
            CREATE TRIGGER fail_second_offer BEFORE INSERT ON jobs
            WHEN NEW.job = 42 BEGIN
                SELECT RAISE(ABORT, 'test write failure');
            END;
        """)

        with self.assertRaises(sqlite3.IntegrityError):
            self.poll()
        self.assertEqual(self.admission.db.execute("SELECT * FROM terminal_runs").fetchall(), [])
        self.assertEqual(self.admission.db.execute(
            "SELECT ticket, state FROM jobs ORDER BY job").fetchall(),
            [(offer.ticket, "reserved") for offer in first])

    def test_empty_discovery_does_not_infer_terminal_state(self):
        reserved = self.poll()
        self.runs.clear()
        self.requests.clear()

        def unavailable(path):
            if path == EXACT_A:
                self.requests.append(path)
                raise TimeoutError("fixture has no exact reply")
            return self.get(path)

        self.assertEqual(self.poll(unavailable), ())
        self.assertEqual(self.requests.count(EXACT_A), 1)
        self.assertNotIn(JOBS_A, self.requests)
        active = self.admission.db.execute("SELECT ticket FROM jobs WHERE state='reserved'").fetchall()
        self.assertEqual({ticket for ticket, in active}, {offer.ticket for offer in reserved})


if __name__ == "__main__":
    unittest.main()
