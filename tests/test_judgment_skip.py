"""Ordinary monitoring skips judgment when the registered model lane is blocked."""
from __future__ import annotations

import contextlib
import io
import json
from datetime import timedelta
from unittest import mock

from test_050_integration import FakeLlm, ROUTES_OK, StrictCtx, models
from test_main_final_paths import T0, Workspace, pipeline_main

from proactive_pilot import evaluator as evaluator_mod
from proactive_pilot import preparation as preparation_mod
from proactive_pilot import responsibilities as responsibilities_mod
from proactive_pilot.fixtures import fixture_results


class JudgmentSkipTests(Workspace):
    def setUp(self):
        super().setUp()
        self.policy = self.root / "policy.json"
        self.policy.write_text(json.dumps({
            "feeds_enabled": False,
            "obligations_enabled": False,
        }), encoding="utf-8")
        results = fixture_results("healthy_empty", self.store.clock)
        sources = mock.patch.object(pipeline_main, "default_sources", return_value=[
            lambda result=result: result for result in results
        ])
        sources.start()
        self.addCleanup(sources.stop)
        self.llm = FakeLlm()
        self.addCleanup(self.assertEqual, self.llm.calls, [])
        self._register_lane(allowed=False)

    def _register_lane(self, *, allowed):
        self.ctx = StrictCtx(settings=ROUTES_OK, llm=self.llm, fail_strict=not allowed)
        return models.register_configured_models(self.ctx, auxiliary_reader=lambda _key: {})

    def _run(self, *flags, evaluator=None):
        args = pipeline_main.build_parser().parse_args([
            "--run", "--state-dir", str(self.store.root), "--policy", str(self.policy),
            "--preferences", str(self.root / "preferences.json"),
            "--seeded-clock", T0.isoformat(), *flags,
        ])
        args.native_ctx = self.ctx
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = pipeline_main.run_once(args, evaluator=evaluator)
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_blocked_lane_skips_without_constructing_evaluator(self):
        with mock.patch.object(evaluator_mod, "NativeLlmEvaluator",
                               side_effect=AssertionError("evaluator constructed")) as evaluator:
            rc, stdout, _ = self._run()
        evaluator.assert_not_called()
        self.assertEqual((rc, stdout), (0, ""))

    def test_blocked_lane_still_upgrades_legacy_context_fingerprint(self):
        # Seed a legacy inference for the very same evidence. The unchanged
        # evidence skip runs before the blocked-lane judgment skip, so it can
        # still add the missing context fingerprint to this record.
        self.assertEqual(self._run("--no-model")[0], 0)
        state = self.store.load_notify_state(strict=True)
        state["last_inference"].pop("context")
        self.store.save("notify_state.json", state)
        before = self.store.load_notify_state(strict=True)["last_inference"]

        self.assertEqual(self._run()[0], 0)

        after = self.store.load_notify_state(strict=True)["last_inference"]
        self.assertTrue(after["context"])
        self.assertEqual({k: v for k, v in after.items() if k != "context"}, before)

    def test_blocked_lane_still_emits_deterministic_ready_notice(self):
        (self.root / "user_config.json").write_text(json.dumps({
            "schema": 1,
            "version": 1,
            "preparation": {
                "enabled": True,
                "scopes": ["conversation"],
                "source_consent": False,
                "mode": "prepare_private",
            },
        }), encoding="utf-8")
        rec = responsibilities_mod.create(
            self.store, desired_outcome="Prepare the briefing",
            acceptance_criterion="Briefing is ready",
            provenance={"kind": "user_commitment", "source_ref": "conversation:s1",
                        "conversation_ref": "conversation:s1", "at": T0.isoformat()},
            due_at=(T0 - timedelta(minutes=1)).isoformat(),
            evidence_refs=["conversation:s1"],
            facts=[{"ref": "conversation:s1", "text": "Prepare it",
                    "provenance": "conversation", "observed_at": T0.isoformat()}])
        claim = responsibilities_mod.claim_due(self.store, now=T0)
        preparation_mod.write_artifact(
            self.store, responsibility_id=rec["id"],
            claim_token=claim["claim_token"], generation=claim["generation"],
            source_version=claim["source_version"],
            title="Private briefing", content="Draft [[ref: conversation:s1]]",
            evidence_refs=["conversation:s1"],
            artifact_root=self.root / "artifacts", gate_fn=lambda: True, now=T0)

        rc, stdout, stderr = self._run()

        self.assertEqual(rc, 0)
        self.assertIn("Prepare the briefing", stdout)
        self.assertIn("acceptance note", stdout)
        self.assertNotIn("judgment skipped", stderr)

    def test_blocked_lane_writes_one_stderr_diagnostic_without_host_error(self):
        registration = self._register_lane(allowed=False)
        host_error = registration["error"]
        self.assertIn("registry lookup failed", host_error)

        rc, stdout, stderr = self._run()

        self.assertEqual((rc, stdout), (0, ""))
        self.assertEqual(stderr, "[secretary] judgment skipped: model lane unavailable\n")
        self.assertNotIn(host_error, stderr)

    def test_allowed_lane_still_evaluates(self):
        self._register_lane(allowed=True)
        evaluator = mock.Mock(spec=evaluator_mod.FakeEvaluator)
        evaluator.evaluate.return_value = evaluator_mod.EvaluatorResult("silence")

        self.assertEqual(self._run(evaluator=evaluator), (0, "", ""))

        evaluator.evaluate.assert_called_once()

    def test_fixture_and_no_model_paths_are_untouched(self):
        initial_state = self.store.load_notify_state(strict=True)
        for flags in (("--fixture", "healthy_empty"), ("--no-model",)):
            with self.subTest(flags=flags):
                self.store.save("notify_state.json", initial_state)
                self.assertEqual(self._run(*flags), (0, "", ""))
                state = self.store.load_notify_state(strict=True)
                self.assertEqual(state["last_inference"]["action"], "silence")
