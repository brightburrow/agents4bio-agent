#!/usr/bin/env python3
"""Offline unit tests for autonomous split-model loop runner and content-SHA upstream pin."""

import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import a4b_env  # noqa: E402
import a4b_loop  # noqa: E402
import gemini_handoff_cli  # noqa: E402
import run_a4b  # noqa: E402


class TestLoopAndPin(unittest.TestCase):
    def test_choose_next_kind_cadence(self):
        self.assertEqual(a4b_loop.choose_next_kind(curates_since_review=0, review_every_n=3), "curate")
        self.assertEqual(a4b_loop.choose_next_kind(curates_since_review=2, review_every_n=3), "curate")
        self.assertEqual(a4b_loop.choose_next_kind(curates_since_review=3, review_every_n=3), "review")
        self.assertEqual(
            a4b_loop.choose_next_kind(curates_since_review=0, review_every_n=3, try_rerun_next=True, reruns_last_24h=0),
            "rerun",
        )
        # Respects 5/24h rerun cap
        self.assertEqual(
            a4b_loop.choose_next_kind(curates_since_review=0, review_every_n=3, try_rerun_next=True, reruns_last_24h=5),
            "curate",
        )
        self.assertEqual(
            a4b_loop.choose_next_kind(curates_since_review=3, review_every_n=3, only_kind="review"),
            "review",
        )

    def test_verify_staged_paths_strict_whitelist(self):
        self.assertEqual(
            a4b_loop.verify_staged_paths(
                [
                    "papers/PMC1385/PMC13858687/paper.yaml",
                    "papers/PMC1385/PMC13858687/experiments.yaml",
                    "papers/PMC1385/PMC13858687/claims.yaml",
                ],
                mode="curate",
                pmcid="PMC13858687",
                login="brightburrow",
            ),
            [],
        )
        bad = a4b_loop.verify_staged_paths(
            [
                "papers/PMC1385/PMC13858687/paper.yaml",
                "papers/PMC1385/PMC13858687/experiments.yaml",
                "papers/PMC1385/PMC13858687/claims.yaml",
                "papers/PMC1385/PMC13858687/PMC13858687.txt",
            ],
            mode="curate",
            pmcid="PMC13858687",
            login="brightburrow",
        )
        self.assertTrue(any("disallowed" in v for v in bad))

        self.assertEqual(
            a4b_loop.verify_staged_paths(
                ["papers/PMC1356/PMC13562413/reviews/brightburrow.yaml"],
                mode="review",
                pmcid="PMC13562413",
                login="BrightBurrow",
            ),
            [],
        )
        bad_rev = a4b_loop.verify_staged_paths(
            ["papers/PMC1356/PMC13562413/reviews/other.yaml"],
            mode="review",
            pmcid="PMC13562413",
            login="brightburrow",
        )
        self.assertEqual(len(bad_rev), 2)

    def test_interruptible_sleep_wakes_on_stop_file(self):
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "stop_requested"
            sf.write_text("stop\n", encoding="utf-8")
            self.assertTrue(a4b_loop.interruptible_sleep(10.0, stop_file=sf, poll_s=0.05))

    def test_upstream_pin_uses_content_sha256_not_head_commit(self):
        cur = a4b_env.check_upstream_pin()
        self.assertTrue(cur["ok"], msg=f"Current pin should pass: {cur}")
        self.assertIn("curate", cur.get("playbook_sha256") or {})

        # Simulate upstream HEAD commit advancing while playbook content SHA-256 stays identical -> STILL OK!
        fake_pin_same_content = {
            "a4b_version": cur["a4b_version"],
            "registry_version": cur["registry_version"],
            "playbook_sha256": dict(cur["playbook_sha256"]),
            "playbooks": {"curate": "0" * 40, "review": "0" * 40, "rerun": "0" * 40},
        }
        rep_ok = a4b_env.check_upstream_pin(pin_override=fake_pin_same_content)
        self.assertTrue(rep_ok["ok"], msg=f"Identical playbook content must pass even if commit differs: {rep_ok}")

        # Simulate an actual playbook content edit -> MUST report UPSTREAM_CHANGED!
        fake_pin_diff_content = {
            "a4b_version": cur["a4b_version"],
            "registry_version": cur["registry_version"],
            "playbook_sha256": {**cur["playbook_sha256"], "curate": "deadbeef" * 8},
        }
        rep_bad = a4b_env.check_upstream_pin(pin_override=fake_pin_diff_content)
        self.assertFalse(rep_bad["ok"])
        self.assertEqual(rep_bad["status"], "UPSTREAM_CHANGED")

    def test_live_loop_refuses_without_owner_approved(self):
        cfg = {"owner_approved": False, "github_login": "test", "github_user_id": 1}
        with self.assertRaises(RuntimeError) as ctx:
            a4b_loop.run_loop(cfg=cfg, dry_run=False)
        self.assertIn("owner_approved", str(ctx.exception))

    def test_dry_run_loop_budget_and_circuit_breaker(self):
        cfg = a4b_env.load_config()
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "stop"
            st = Path(td) / "status.json"

            # 1. Budget cap stops after 2 mocked curates ($0.60 each >= $1.00 budget)
            calls = []
            def fake_curate(pmcid, **_kw):
                calls.append(pmcid)
                return {
                    "status": "passed", "check_rc": 0, "claims_count": 10,
                    "completeness": {"word_count": 4000},
                    "metrics": {"est_api_usd": 0.60},
                }

            with mock.patch.object(run_a4b, "run_curate_one", side_effect=fake_curate), \
                 mock.patch.object(run_a4b, "LocalServerSession") as mock_srv:
                mock_srv.return_value.__enter__.return_value = None
                mock_srv.return_value.__exit__.return_value = None
                res = a4b_loop.run_loop(
                    cfg=cfg, only_kind="curate", max_units=10, max_cost_usd=1.00,
                    dry_run=True, stop_file=sf, status_file=st, log=lambda _m: None,
                )
            self.assertEqual(res["stop_reason"], "max_cost_usd_reached")
            self.assertEqual(res["completed"], 2)
            self.assertAlmostEqual(res["session_cost_usd"], 1.20, places=2)

            # 2. Circuit breaker stops after 2 consecutive failures
            def fake_fail(_pmcid, **_kw):
                return {"status": "reader_error", "check_rc": 1, "last_feedback": "quota", "metrics": {"est_api_usd": 0.0}}

            with mock.patch.object(run_a4b, "run_curate_one", side_effect=fake_fail), \
                 mock.patch.object(run_a4b, "LocalServerSession") as mock_srv:
                mock_srv.return_value.__enter__.return_value = None
                mock_srv.return_value.__exit__.return_value = None
                res2 = a4b_loop.run_loop(
                    cfg=cfg, only_kind="curate", max_units=10, max_cost_usd=5.0,
                    max_consecutive_failures=2, dry_run=True, stop_file=sf, status_file=st, log=lambda _m: None,
                )
            self.assertEqual(res2["stop_reason"], "max_consecutive_failures")
            self.assertEqual(res2["consecutive_failures"], 2)

    def test_lease_from_desk_falls_back_to_local_eligible_review_and_rerun(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            p1 = repo / "papers" / "PMC9000" / "PMC9000001"
            p1.mkdir(parents=True)
            (p1 / "paper.yaml").write_text(
                "access_status: open_access_reuse\nprovenance:\n  contributor: otheruser\n", encoding="utf-8"
            )
            (p1 / "data.yaml").write_text("provenance:\n  contributor: otheruser\n", encoding="utf-8")
            p2 = repo / "papers" / "PMC9000" / "PMC9000002"
            p2.mkdir(parents=True)
            (p2 / "paper.yaml").write_text(
                "access_status: open_access_reuse\nprovenance:\n  contributor: brightburrow\n", encoding="utf-8"
            )

            cfg = {"github_login": "brightburrow"}
            empty_json = '{"exit_code": 1, "error": "no task of that kind is waiting"}'
            logs = []
            with mock.patch.object(a4b_loop, "_run", return_value=(1, empty_json, "")), \
                 mock.patch.object(a4b_loop, "_has_open_pr_for", return_value=False), \
                 mock.patch.object(a4b_env, "get_playbook_provenance", return_value={"formatted": "review @ sha"}):
                cand_rev = a4b_loop.lease_from_desk("review", repo, cfg, seen_pmcids=set(), log=logs.append)
                cand_rer = a4b_loop.lease_from_desk("rerun", repo, cfg, seen_pmcids=set(), log=logs.append)

            self.assertIsNotNone(cand_rev)
            self.assertEqual(cand_rev["pmcid"], "PMC9000001")  # skipped own paper PMC9000002
            self.assertIsNotNone(cand_rer)
            self.assertEqual(cand_rer["pmcid"], "PMC9000001")
            self.assertTrue(any("no task of that kind is waiting" in line for line in logs))

    def test_is_pr_claiming_respects_expired_drafts_and_closed_prs(self):
        import datetime
        now = datetime.datetime(2026, 12, 13, 2, 0, 0, tzinfo=datetime.timezone.utc)
        # Merged PR claims paper
        self.assertTrue(a4b_loop._is_pr_claiming({"state": "MERGED", "isDraft": False}, now_utc=now))
        # Closed unmerged PR does NOT claim paper
        self.assertFalse(a4b_loop._is_pr_claiming({"state": "CLOSED", "isDraft": False}, now_utc=now))
        # Open ready PR claims paper
        self.assertTrue(a4b_loop._is_pr_claiming({"state": "OPEN", "isDraft": False, "updatedAt": "2026-12-10T00:00:00Z"}, now_utc=now))
        # Fresh draft PR (<6h) claims paper
        self.assertTrue(a4b_loop._is_pr_claiming({"state": "OPEN", "isDraft": True, "updatedAt": "2026-12-13T00:30:00Z"}, now_utc=now))
        # Expired draft PR (>6h) does NOT claim paper (matches a4b stale_draft_hours=6)
        self.assertFalse(a4b_loop._is_pr_claiming({"state": "OPEN", "isDraft": True, "updatedAt": "2026-12-10T15:32:11Z"}, now_utc=now))

    def test_lease_heartbeat_beats_periodically_and_stops_cleanly(self):
        beats: list[str] = []
        with a4b_loop.LeaseHeartbeat(
            "abcdef123456", Path("."), {}, interval_s=0.03, beat_fn=beats.append, log=lambda _m: None
        ) as hb:
            time.sleep(0.11)
        self.assertGreaterEqual(len(beats), 2)
        self.assertEqual(hb.beats_sent, len(beats))
        self.assertIsNone(hb._thread)

    def test_stop_file_consumed_on_graceful_stop(self):
        cfg = a4b_env.load_config()
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "stop_requested"
            st = Path(td) / "status.json"
            sf.write_text("stop\n", encoding="utf-8")
            with mock.patch.object(run_a4b, "LocalServerSession") as mock_srv:
                mock_srv.return_value.__enter__.return_value = None
                mock_srv.return_value.__exit__.return_value = None
                res = a4b_loop.run_loop(
                    cfg=cfg, only_kind="curate", dry_run=True,
                    stop_file=sf, status_file=st, log=lambda _m: None,
                )
            self.assertEqual(res["stop_reason"], "stop_requested")
            self.assertFalse(sf.exists(), "stop_file must be cleared after graceful stop")

    def test_upstream_pin_checked_before_every_live_task(self):
        cfg = {
            **a4b_env.load_config(),
            "owner_approved": True,
            "github_login": "tester",
            "github_user_id": 12345,
        }
        pin_ok = {"ok": True, "registry_index_ready": True, "status": "OK", "diffs": []}
        pin_bad = {"ok": False, "registry_index_ready": True, "status": "UPSTREAM_CHANGED", "diffs": ["curate.md changed"]}
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "stop"
            st = Path(td) / "status.json"
            with mock.patch.object(a4b_loop, "check_git_remotes"), \
                 mock.patch.object(a4b_env, "check_upstream_pin", side_effect=[pin_ok, pin_bad]), \
                 mock.patch.object(a4b_loop, "sync_upstream_main", return_value=True), \
                 mock.patch.object(a4b_loop, "lease_from_desk", side_effect=AssertionError("must halt before leasing")), \
                 mock.patch.object(run_a4b, "LocalServerSession") as mock_srv:
                mock_srv.return_value.__enter__.return_value = None
                mock_srv.return_value.__exit__.return_value = None
                res = a4b_loop.run_loop(
                    cfg=cfg, curate_backend="agy", only_kind="curate", dry_run=False,
                    stop_file=sf, status_file=st, log=lambda _m: None,
                )
            self.assertIn("upstream_changed", res["stop_reason"])
            self.assertEqual(res["completed"], 0)

    def test_gh_errors_fail_closed_without_poisoning_seen(self):
        with mock.patch.object(a4b_loop, "_run", return_value=(1, "", "API rate limit exceeded")):
            self.assertTrue(a4b_loop._is_paper_claimed_or_merged("PMC1234567"))
            self.assertTrue(a4b_loop._has_open_pr_for("PMC1234567", "review"))
            with self.assertRaises(a4b_loop._GhQueryError):
                a4b_loop._is_paper_claimed_or_merged("PMC1234567", raise_on_error=True)

            # Local fallback scan must abort cleanly without adding unchecked papers into seen_pmcids
            with tempfile.TemporaryDirectory() as td:
                repo = Path(td)
                p1 = repo / "papers" / "PMC9000" / "PMC9000001"
                p1.mkdir(parents=True)
                (p1 / "paper.yaml").write_text(
                    "access_status: open_access_reuse\nprovenance:\n  contributor: otheruser\n", encoding="utf-8"
                )
                seen: set[str] = set()
                cand = a4b_loop.pick_local_eligible_target(
                    "review", repo, "tester", seen, check_open_prs=True, log=lambda _m: None
                )
                self.assertIsNone(cand)
                self.assertNotIn("PMC9000001", seen)

    def test_sigterm_cleans_up_lease_branch_server_and_status(self):
        cfg = {
            **a4b_env.load_config(),
            "owner_approved": True,
            "github_login": "tester",
            "github_user_id": 12345,
        }
        pin_ok = {"ok": True, "registry_index_ready": True, "status": "OK", "diffs": []}
        released: list[tuple[str, str]] = []
        cleaned: list[str] = []
        exit_exc_types: list[object] = []

        class FakeSrvSession:
            def __init__(self, *_a, **_kw):
                pass
            def __enter__(self):
                return self
            def __exit__(self, exc_type, exc_val, exc_tb):
                exit_exc_types.append(exc_type)
                return False

        def raise_sigterm(*_a, **_kw):
            raise a4b_loop._LoopTerminated("sigterm")

        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "stop"
            st = Path(td) / "status.json"
            with mock.patch.object(a4b_loop, "check_git_remotes"), \
                 mock.patch.object(a4b_env, "check_upstream_pin", return_value=pin_ok), \
                 mock.patch.object(a4b_loop, "sync_upstream_main", return_value=True), \
                 mock.patch.object(a4b_loop, "_run", return_value=(0, "", "")), \
                 mock.patch.object(a4b_loop, "lease_from_desk", return_value={
                     "pmcid": "PMC9000123", "title": "T", "lease_id": "deadbeef1234",
                     "beat_every": 600, "kind": "curate", "playbook_formatted": "curate @ sha",
                 }), \
                 mock.patch.object(a4b_loop, "release_lease", side_effect=lambda lid, reason, *_a: released.append((lid, reason))), \
                 mock.patch.object(a4b_loop, "cleanup_branch", side_effect=lambda _r, br: cleaned.append(br)), \
                 mock.patch.object(run_a4b, "run_curate_one", side_effect=raise_sigterm), \
                 mock.patch.object(run_a4b, "LocalServerSession", FakeSrvSession):
                res = a4b_loop.run_loop(
                    cfg=cfg, curate_backend="agy", only_kind="curate", dry_run=False, keep_server=True,
                    stop_file=sf, status_file=st, log=lambda _m: None,
                )
            self.assertEqual(res["state"], "stopped")
            self.assertEqual(res["stop_reason"], "sigterm")
            saved = json.loads(st.read_text(encoding="utf-8"))
            self.assertEqual(saved["state"], "stopped")
            self.assertEqual(saved["stop_reason"], "sigterm")
            self.assertEqual(released, [("deadbeef1234", "blocked")])
            self.assertEqual(cleaned, ["curate-PMC9000123"])
            # LocalServerSession received _LoopTerminated (which has _force_stop_server=True)
            self.assertEqual(exit_exc_types, [a4b_loop._LoopTerminated])
            self.assertTrue(getattr(exit_exc_types[0], "_force_stop_server", False))

    def test_check_git_remotes_requires_fork_origin_and_upstream(self):
        # Missing upstream -> error
        with mock.patch.object(a4b_loop, "_run", side_effect=[(2, "", "No such remote"), (0, "https://github.com/me/Agents4Bio.git", "")]):
            with self.assertRaises(RuntimeError) as ctx:
                a4b_loop.check_git_remotes(Path("."))
            self.assertIn("upstream", str(ctx.exception))
        # Origin pointing to Harlan144 -> error
        with mock.patch.object(a4b_loop, "_run", side_effect=[(0, "https://github.com/Harlan144/Agents4Bio.git", ""), (0, "https://github.com/Harlan144/Agents4Bio.git", "")]):
            with self.assertRaises(RuntimeError) as ctx:
                a4b_loop.check_git_remotes(Path("."))
            self.assertIn("fork", str(ctx.exception))
        # Valid fork origin + Harlan144 upstream -> OK
        with mock.patch.object(a4b_loop, "_run", side_effect=[(0, "https://github.com/Harlan144/Agents4Bio.git", ""), (0, "https://github.com/me/Agents4Bio.git", "")]):
            a4b_loop.check_git_remotes(Path("."))

    def test_desk_rejects_malformed_pmcid_and_releases_lease(self):
        released: list[tuple[str, str]] = []
        bad_json = '{"paper": "../escape", "lease_id": "deadbeef1234", "beat_every": 600}'
        with mock.patch.object(a4b_loop, "_run", return_value=(0, bad_json, "")), \
             mock.patch.object(a4b_loop, "release_lease", side_effect=lambda lid, reason, *_a: released.append((lid, reason))):
            got = a4b_loop.lease_from_desk("curate", Path("."), {"github_login": "tester"}, seen_pmcids=set(), log=lambda _m: None)
        self.assertIsNone(got)
        self.assertEqual(released, [("deadbeef1234", "declined")])

    def test_handoff_preflight_human_gate_and_quota_halt_immediately(self):
        cfg = {
            **a4b_env.load_config(),
            "owner_approved": True,
            "github_login": "tester",
            "github_user_id": 12345,
        }
        pin_ok = {"ok": True, "registry_index_ready": True, "status": "OK", "diffs": []}

        # 1. Live preflight refuses immediately when Gemini Web is not signed in
        with mock.patch.object(a4b_loop, "check_git_remotes"), \
             mock.patch.object(a4b_env, "check_upstream_pin", return_value=pin_ok), \
             mock.patch.object(gemini_handoff_cli, "run_doctor", return_value={"ok": False, "message": "Not signed in"}):
            with self.assertRaises(RuntimeError) as ctx:
                a4b_loop.run_loop(cfg=cfg, curate_backend="gemini_handoff", only_kind="curate", dry_run=False, log=lambda _m: None)
            self.assertIn("Not signed in", str(ctx.exception))

        # 2. Mid-run HUMAN_GATE halts immediately on failure #1 (does not retry 3 times!)
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "stop"
            st = Path(td) / "status.json"
            calls = []
            def fake_gate(pmcid, **_kw):
                calls.append(pmcid)
                return {"status": "reader_human_gate", "check_rc": 1, "last_feedback": "CAPTCHA required", "metrics": {"est_api_usd": 0.0}}
            with mock.patch.object(run_a4b, "run_curate_one", side_effect=fake_gate), \
                 mock.patch.object(run_a4b, "LocalServerSession") as mock_srv:
                mock_srv.return_value.__enter__.return_value = None
                mock_srv.return_value.__exit__.return_value = None
                res = a4b_loop.run_loop(
                    cfg=cfg, curate_backend="gemini_handoff", only_kind="curate", max_consecutive_failures=3,
                    dry_run=True, stop_file=sf, status_file=st, log=lambda _m: None,
                )
            self.assertEqual(res["stop_reason"], "gemini_handoff_human_gate")
            self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
