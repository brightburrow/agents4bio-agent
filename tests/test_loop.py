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
    def setUp(self) -> None:
        # Mock RegistryResolver so mocked run_loop tests pass cleanly on fresh clones
        # without requiring vendor/Agents4Bio or the downloaded SQLite registry index.
        self._resolver_patcher = mock.patch.object(
            a4b_loop.a4b_builder, "RegistryResolver", return_value=mock.MagicMock()
        )
        self._resolver_patcher.start()

    def tearDown(self) -> None:
        self._resolver_patcher.stop()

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
        # Self-contained synthetic repo so this test passes identically on fresh clones and in CI
        # regardless of whether vendor/Agents4Bio is cloned or upstream has advanced.
        playbooks = {
            "curate": "# Curate playbook v0.4\n",
            "review": "# Review playbook v0.4\n",
            "rerun": "# Rerun playbook v0.4\n",
        }
        import hashlib
        shas = {k: hashlib.sha256(v.encode("utf-8")).hexdigest() for k, v in playbooks.items()}

        def fake_prov(mode: str, _cfg=None, *, commit: str = "a" * 40) -> dict:
            return {"a4b_version": "0.1.0", "commit": commit, "content": playbooks[mode]}

        with tempfile.TemporaryDirectory() as td:
            fake_repo = Path(td) / "Agents4Bio"
            fake_repo.mkdir()
            pin_base = {
                "a4b_version": "0.1.0",
                "registry_version": "2026.12.test",
                "playbook_sha256": dict(shas),
                "playbooks": {"curate": "a" * 40, "review": "a" * 40, "rerun": "a" * 40},
            }
            with mock.patch.object(a4b_env, "resolve_repo_dir", return_value=fake_repo), \
                 mock.patch.object(a4b_env, "read_registry_version", return_value="2026.12.test"), \
                 mock.patch.object(a4b_env, "get_playbook_provenance", side_effect=lambda m, c=None: fake_prov(m, c, commit="a" * 40)):
                cur = a4b_env.check_upstream_pin(pin_override=pin_base)
            self.assertTrue(cur["ok"], msg=f"Matching pin should pass: {cur}")
            self.assertIn("curate", cur.get("playbook_sha256") or {})

            # Simulate upstream HEAD commit advancing while playbook content SHA-256 stays identical -> STILL OK!
            with mock.patch.object(a4b_env, "resolve_repo_dir", return_value=fake_repo), \
                 mock.patch.object(a4b_env, "read_registry_version", return_value="2026.12.test"), \
                 mock.patch.object(a4b_env, "get_playbook_provenance", side_effect=lambda m, c=None: fake_prov(m, c, commit="b" * 40)):
                rep_ok = a4b_env.check_upstream_pin(pin_override=pin_base)
            self.assertTrue(rep_ok["ok"], msg=f"Identical playbook content must pass even if commit differs: {rep_ok}")

            # Simulate an actual playbook content edit -> MUST report UPSTREAM_CHANGED!
            fake_pin_diff_content = {
                **pin_base,
                "playbook_sha256": {**shas, "curate": "deadbeef" * 8},
            }
            with mock.patch.object(a4b_env, "resolve_repo_dir", return_value=fake_repo), \
                 mock.patch.object(a4b_env, "read_registry_version", return_value="2026.12.test"), \
                 mock.patch.object(a4b_env, "get_playbook_provenance", side_effect=lambda m, c=None: fake_prov(m, c, commit="b" * 40)):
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
        pin_ok = {"ok": True, "registry_index_ready": True, "status": "OK", "diffs": []}
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "stop"
            st = Path(td) / "status.json"

            # 1. Budget cap stops after 2 mocked curates ($0.60 each >= $1.00 budget)
            calls = []
            dry_seq = iter([
                {"kind": "curate", "pmcid": "PMC9100001", "lease_id": ""},
                {"kind": "curate", "pmcid": "PMC9100002", "lease_id": ""},
                {"kind": "curate", "pmcid": "PMC9100003", "lease_id": ""},
            ])
            def fake_curate(pmcid, **_kw):
                calls.append(pmcid)
                return {
                    "status": "passed", "check_rc": 0, "claims_count": 10,
                    "completeness": {"word_count": 4000},
                    "metrics": {"est_api_usd": 0.60},
                }

            with mock.patch.object(a4b_env, "check_upstream_pin", return_value=pin_ok), \
                 mock.patch.object(a4b_loop, "pick_dry_run_target", side_effect=lambda *_a, **_kw: next(dry_seq, None)), \
                 mock.patch.object(run_a4b, "run_curate_one", side_effect=fake_curate), \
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
            fail_seq = iter([
                {"kind": "curate", "pmcid": "PMC9100011", "lease_id": ""},
                {"kind": "curate", "pmcid": "PMC9100012", "lease_id": ""},
                {"kind": "curate", "pmcid": "PMC9100013", "lease_id": ""},
            ])
            def fake_fail(_pmcid, **_kw):
                return {"status": "reader_error", "check_rc": 1, "last_feedback": "quota", "metrics": {"est_api_usd": 0.0}}

            with mock.patch.object(a4b_env, "check_upstream_pin", return_value=pin_ok), \
                 mock.patch.object(a4b_loop, "pick_dry_run_target", side_effect=lambda *_a, **_kw: next(fail_seq, None)), \
                 mock.patch.object(run_a4b, "run_curate_one", side_effect=fake_fail), \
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
        pin_ok = {"ok": True, "registry_index_ready": True, "status": "OK", "diffs": []}
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "stop_requested"
            st = Path(td) / "status.json"
            sf.write_text("stop\n", encoding="utf-8")
            with mock.patch.object(a4b_env, "check_upstream_pin", return_value=pin_ok), \
                 mock.patch.object(run_a4b, "LocalServerSession") as mock_srv:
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
                 mock.patch.object(a4b_loop, "release_lease", side_effect=lambda lid, reason, *_a, **_kw: released.append((lid, reason))), \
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
            with mock.patch.object(a4b_env, "check_upstream_pin", return_value=pin_ok), \
                 mock.patch.object(a4b_loop, "pick_dry_run_target", return_value={"kind": "curate", "pmcid": "PMC9100021", "lease_id": ""}), \
                 mock.patch.object(run_a4b, "run_curate_one", side_effect=fake_gate), \
                 mock.patch.object(run_a4b, "LocalServerSession") as mock_srv:
                mock_srv.return_value.__enter__.return_value = None
                mock_srv.return_value.__exit__.return_value = None
                res = a4b_loop.run_loop(
                    cfg=cfg, curate_backend="gemini_handoff", only_kind="curate", max_consecutive_failures=3,
                    dry_run=True, stop_file=sf, status_file=st, log=lambda _m: None,
                )
            self.assertEqual(res["stop_reason"], "gemini_handoff_human_gate")
            self.assertEqual(len(calls), 1)

        # 3. Mid-run SECRET_BLOCKED also halts immediately on failure #1
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "stop"
            st = Path(td) / "status.json"
            calls = []
            def fake_secret(pmcid, **_kw):
                calls.append(pmcid)
                return {"status": "reader_secret_blocked", "check_rc": 1, "last_feedback": "secret detected", "metrics": {"est_api_usd": 0.0}}
            with mock.patch.object(a4b_env, "check_upstream_pin", return_value=pin_ok), \
                 mock.patch.object(a4b_loop, "pick_dry_run_target", return_value={"kind": "curate", "pmcid": "PMC9100022", "lease_id": ""}), \
                 mock.patch.object(run_a4b, "run_curate_one", side_effect=fake_secret), \
                 mock.patch.object(run_a4b, "LocalServerSession") as mock_srv:
                mock_srv.return_value.__enter__.return_value = None
                mock_srv.return_value.__exit__.return_value = None
                res = a4b_loop.run_loop(
                    cfg=cfg, curate_backend="gemini_handoff", only_kind="curate", max_consecutive_failures=3,
                    dry_run=True, stop_file=sf, status_file=st, log=lambda _m: None,
                )
            self.assertEqual(res["stop_reason"], "gemini_handoff_secret_blocked")
            self.assertEqual(len(calls), 1)

    def test_loop_lock_rejects_concurrent_instance(self):
        cfg = {
            **a4b_env.load_config(),
            "owner_approved": True,
            "github_login": "tester",
            "github_user_id": 12345,
        }
        with tempfile.TemporaryDirectory() as td:
            lf = Path(td) / "loop.lock"
            sf = Path(td) / "stop"
            st = Path(td) / "status.json"
            fd = a4b_loop._acquire_loop_lock(lf)
            try:
                with self.assertRaises(RuntimeError) as ctx:
                    a4b_loop.run_loop(
                        cfg=cfg, only_kind="curate", dry_run=True,
                        stop_file=sf, status_file=st, lock_file=lf, log=lambda _m: None,
                    )
                self.assertIn("Another loop instance is already running", str(ctx.exception))
            finally:
                a4b_loop._release_loop_lock(fd)

    def test_lease_heartbeat_does_not_clamp_short_leases_upward(self):
        hb_short = a4b_loop.LeaseHeartbeat("lease1234", Path("."), {}, beat_every_s=120, log=lambda _m: None)
        self.assertEqual(hb_short.interval_s, 60.0)
        hb_90 = a4b_loop.LeaseHeartbeat("lease1234", Path("."), {}, beat_every_s=90, log=lambda _m: None)
        self.assertEqual(hb_90.interval_s, 30.0)
        hb_600 = a4b_loop.LeaseHeartbeat("lease1234", Path("."), {}, beat_every_s=600, log=lambda _m: None)
        self.assertEqual(hb_600.interval_s, 300.0)

        # Consecutive beat failure tracking
        logs: list[str] = []
        with mock.patch.object(a4b_loop, "_run", return_value=(1, "", "desk down")):
            hb_short._beat_once()
            hb_short._beat_once()
        self.assertEqual(hb_short.errors, 2)
        self.assertEqual(hb_short.consecutive_errors, 2)

        # beat_and_release_lease rejects non-numeric PR number
        cmds: list[list[str]] = []
        def fake_run(cmd, **_kw):
            cmds.append(cmd)
            return (0, "", "")
        with mock.patch.object(a4b_loop, "_run", side_effect=fake_run):
            ok = a4b_loop.beat_and_release_lease("lease1234", "not-a-number", Path("."), {}, log=logs.append)
        self.assertFalse(ok)
        self.assertFalse(any("--pr" in c for c in cmds))
        self.assertTrue(any("release" in c for c in cmds))

    def test_pre_push_staleness_abort_and_orphan_remote_branch_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            body = repo / "body.md"
            body.write_text("body\n", encoding="utf-8")

            # 1. Pre-push aborts if upstream/main modified claims.yaml during review
            def fake_stale_run(cmd, **_kw):
                if cmd[:3] == ["git", "add", "papers/PMC9000/PMC9000001/reviews/tester.yaml"]:
                    return (0, "", "")
                if cmd[:3] == ["git", "diff", "--cached"]:
                    return (0, "papers/PMC9000/PMC9000001/reviews/tester.yaml\n", "")
                if cmd[:2] == ["git", "commit"]:
                    return (0, "", "")
                if cmd[:3] == ["git", "fetch", "upstream"]:
                    return (0, "", "")
                if cmd[:3] == ["git", "diff", "--name-only"]:
                    return (0, "papers/PMC9000/PMC9000001/claims.yaml\n", "")
                raise AssertionError(f"Unexpected command after staleness: {cmd}")

            with mock.patch.object(a4b_loop, "_run", side_effect=fake_stale_run):
                ok, url, err, _ts = a4b_loop._commit_push_open_pr(
                    repo=repo, branch="review-PMC9000001", mode="review", pmcid="PMC9000001",
                    login="tester", title="claim review", body_path=body,
                    add_path="papers/PMC9000/PMC9000001/reviews/tester.yaml",
                    last_pr_ts=0.0, pr_spacing_s=0, stop_file=repo / "stop", log=lambda _m: None,
                )
            self.assertFalse(ok)
            self.assertEqual(url, "")
            self.assertIn("stale_target:", err)
            self.assertIn("claims.yaml", err)

            # 2. If git push succeeds and gh pr create fails, orphaned remote branch is deleted
            seen_cmds: list[list[str]] = []
            def fake_pr_fail(cmd, **_kw):
                seen_cmds.append(cmd)
                if cmd[:2] == ["git", "add"] or cmd[:2] == ["git", "commit"] or cmd[:3] == ["git", "fetch", "upstream"]:
                    return (0, "", "")
                if cmd[:3] == ["git", "diff", "--cached"]:
                    return (0, "papers/PMC9000/PMC9000001/reviews/tester.yaml\n", "")
                if cmd[:3] == ["git", "diff", "--name-only"]:
                    return (0, "", "")
                if cmd[:3] == ["gh", "pr", "list"]:
                    return (0, "[]", "")
                if cmd[:3] == ["git", "push", "-u"]:
                    return (0, "", "")
                if cmd[:3] == ["gh", "pr", "create"]:
                    return (1, "", "secondary rate limit")
                if cmd[:4] == ["git", "push", "origin", "--delete"]:
                    return (0, "", "")
                return (0, "", "")

            with mock.patch.object(a4b_loop, "_run", side_effect=fake_pr_fail):
                ok2, _url2, err2, _ts2 = a4b_loop._commit_push_open_pr(
                    repo=repo, branch="review-PMC9000001", mode="review", pmcid="PMC9000001",
                    login="tester", title="claim review", body_path=body,
                    add_path="papers/PMC9000/PMC9000001/reviews/tester.yaml",
                    last_pr_ts=0.0, pr_spacing_s=0, stop_file=repo / "stop", log=lambda _m: None,
                )
            self.assertFalse(ok2)
            self.assertIn("deleted orphaned remote branch", err2)
            self.assertTrue(any(c[:4] == ["git", "push", "origin", "--delete"] for c in seen_cmds))

    def test_stop_requested_during_pr_spacing_does_not_fail_or_block_lease(self):
        cfg = {
            **a4b_env.load_config(),
            "owner_approved": True,
            "github_login": "tester",
            "github_user_id": 12345,
        }
        pin_ok = {"ok": True, "registry_index_ready": True, "status": "OK", "diffs": []}
        released: list[tuple[str, str]] = []
        cleaned: list[str] = []
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "stop"
            st = Path(td) / "status.json"
            body = Path(td) / "pr_body.md"
            body.write_text("ok\n", encoding="utf-8")

            with mock.patch.object(a4b_loop, "check_git_remotes"), \
                 mock.patch.object(a4b_env, "check_upstream_pin", return_value=pin_ok), \
                 mock.patch.object(a4b_loop, "sync_upstream_main", return_value=True), \
                 mock.patch.object(a4b_loop, "_run", return_value=(0, "", "")), \
                 mock.patch.object(a4b_loop, "lease_from_desk", return_value={
                     "pmcid": "PMC9000123", "title": "T", "lease_id": "lease9999",
                     "beat_every": 600, "kind": "curate", "playbook_formatted": "curate @ sha",
                 }), \
                 mock.patch.object(run_a4b, "run_curate_one", return_value={
                     "status": "passed", "check_rc": 0, "claims_count": 5,
                     "pr_body_path": str(body), "completeness": {"word_count": 3000},
                     "metrics": {"est_api_usd": 0.1},
                 }), \
                 mock.patch.object(a4b_loop, "_commit_push_open_pr", return_value=(False, "", "stop_requested during PR spacing", 0.0)), \
                 mock.patch.object(a4b_loop, "release_lease", side_effect=lambda lid, reason, *_a, **_kw: released.append((lid, reason)) or True), \
                 mock.patch.object(a4b_loop, "cleanup_branch", side_effect=lambda _r, br: cleaned.append(br)), \
                 mock.patch.object(run_a4b, "LocalServerSession") as mock_srv:
                mock_srv.return_value.__enter__.return_value = None
                mock_srv.return_value.__exit__.return_value = None
                res = a4b_loop.run_loop(
                    cfg=cfg, curate_backend="agy", only_kind="curate", dry_run=False,
                    stop_file=sf, status_file=st, lock_file=Path(td) / "loop.lock", log=lambda _m: None,
                )
            self.assertEqual(res["stop_reason"], "stop_requested")
            self.assertEqual(res["failed"], 0)
            self.assertEqual(res["consecutive_failures"], 0)
            self.assertEqual(cleaned, [])
            self.assertEqual(released, [("lease9999", "declined")])

    def test_pick_local_eligible_target_uses_yaml_and_contributor_id(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            # Same numeric contributor_id under a different login -> MUST be skipped
            p1 = repo / "papers" / "PMC9000" / "PMC9000011"
            p1.mkdir(parents=True)
            (p1 / "paper.yaml").write_text(
                'access_status: "open_access_reuse"\nprovenance:\n  contributor: "oldlogin"\n  contributor_id: 4242\n',
                encoding="utf-8",
            )
            # Prefix-matching login ("brightburrow2") with different id -> MUST remain eligible
            p2 = repo / "papers" / "PMC9000" / "PMC9000010"
            p2.mkdir(parents=True)
            (p2 / "paper.yaml").write_text(
                'access_status: "open_access_reuse"\nprovenance:\n  contributor: "brightburrow2"\n  contributor_id: 9999\n',
                encoding="utf-8",
            )
            cand = a4b_loop.pick_local_eligible_target(
                "review", repo, "brightburrow", set(), uid=4242, check_open_prs=False
            )
            self.assertIsNotNone(cand)
            self.assertEqual(cand["pmcid"], "PMC9000010")

            # Existing review matching reviewer_id -> MUST skip
            (p2 / "reviews").mkdir()
            (p2 / "reviews" / "oldlogin.yaml").write_text(
                'provenance:\n  reviewer: "oldlogin"\n  reviewer_id: 4242\n', encoding="utf-8"
            )
            self.assertIsNone(
                a4b_loop.pick_local_eligible_target(
                    "review", repo, "brightburrow", set(), uid=4242, check_open_prs=False
                )
            )

    def test_has_open_pr_for_tight_matching_and_limit_100(self):
        seen_cmds: list[list[str]] = []
        prs = [
            {"title": "PMC1234567: A systematic review of telomere shortening", "headRefName": "curate-PMC1234567"},
        ]
        def fake_run(cmd, **_kw):
            seen_cmds.append(cmd)
            return (0, json.dumps(prs), "")
        with mock.patch.object(a4b_loop, "_run", side_effect=fake_run):
            self.assertFalse(a4b_loop._has_open_pr_for("PMC1234567", "review"))
        self.assertIn("--limit", seen_cmds[0])
        self.assertIn("100", seen_cmds[0])

        prs_audit = [
            {"title": "PMC1234567: independent audit", "headRefName": "alice-PMC1234567"},
        ]
        with mock.patch.object(a4b_loop, "_run", return_value=(0, json.dumps(prs_audit), "")):
            self.assertTrue(a4b_loop._has_open_pr_for("PMC1234567", "review"))

        prs_second_check = [
            {"title": "PMC1234567: second check", "headRefName": "bob-PMC1234567"},
        ]
        with mock.patch.object(a4b_loop, "_run", return_value=(0, json.dumps(prs_second_check), "")):
            self.assertTrue(a4b_loop._has_open_pr_for("PMC1234567", "review"))

        prs_claimed_ref = [
            {"number": 10, "state": "OPEN", "isDraft": False, "updatedAt": "2026-12-20T00:00:00Z",
             "title": "Add paper", "headRefName": "curate-PMC1234567"},
        ]
        with mock.patch.object(a4b_loop, "_run", return_value=(0, json.dumps(prs_claimed_ref), "")):
            self.assertTrue(a4b_loop._is_paper_claimed_or_merged("PMC1234567"))

    def test_transient_failure_retried_before_blacklisting(self):
        cfg = {
            **a4b_env.load_config(),
            "owner_approved": True,
            "github_login": "tester",
            "github_user_id": 12345,
        }
        pin_ok = {"ok": True, "registry_index_ready": True, "status": "OK", "diffs": []}
        attempted: list[str] = []

        def fake_curate(pmcid, **_kw):
            attempted.append(pmcid)
            if len(attempted) == 1:
                return {"status": "reader_timeout", "check_rc": 1, "last_feedback": "timed out", "metrics": {"est_api_usd": 0.0}}
            return {
                "status": "passed", "check_rc": 0, "claims_count": 3,
                "completeness": {"word_count": 2000}, "metrics": {"est_api_usd": 0.05},
            }

        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "stop"
            st = Path(td) / "status.json"
            target = {"pmcid": "PMC9000555", "title": "T", "lease_id": "", "beat_every": 600, "kind": "curate", "playbook_formatted": ""}
            def fake_pick(_kind, _repo, _login, seen_pmcids, **_kw):
                return None if "PMC9000555" in seen_pmcids else target
            with mock.patch.object(a4b_env, "check_upstream_pin", return_value=pin_ok), \
                 mock.patch.object(a4b_loop, "pick_dry_run_target", side_effect=fake_pick), \
                 mock.patch.object(run_a4b, "run_curate_one", side_effect=fake_curate), \
                 mock.patch.object(run_a4b, "LocalServerSession") as mock_srv:
                mock_srv.return_value.__enter__.return_value = None
                mock_srv.return_value.__exit__.return_value = None
                res = a4b_loop.run_loop(
                    cfg=cfg, only_kind="curate", max_units=1, max_consecutive_failures=3,
                    dry_run=True, stop_file=sf, status_file=st, lock_file=Path(td) / "loop.lock",
                    log=lambda _m: None,
                )
        self.assertEqual(attempted, ["PMC9000555", "PMC9000555"])
        self.assertEqual(res["stop_reason"], "max_units_reached")
        self.assertEqual(res["completed"], 1)
        self.assertEqual(res["consecutive_failures"], 0)


if __name__ == "__main__":
    unittest.main()
