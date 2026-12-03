import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.agents import source_context
from app.agents.nodes import critic_node, judge_node, planner_node, refiner_node
from app.events import result_event
from app.models import AgentState, JobStatus, RepositoryPreflightReport, SandboxResult
from app.repository.preflight import _normalize_github_url
from app.storage.sqlite_store import SQLiteJobStore, SQLitePatchStore
from app.agents.evidence import build_evidence_packet, summarize_metrics
from app.sandbox.docker_runner import _extract_sandbox_report, _sandbox_result_from_response
from app.workflow.repository_validation import (
    _sre_metrics_from_execution,
    execute_repository_validation,
    enqueue_repository_validation,
    process_next_repository_validation,
    to_response,
)
from app.models import RepositoryValidationRequest


def _chaos_failure() -> SandboxResult:
    """카오스에서 복구하지 못한 관측. 안정성 Fail이라 Critic/Refiner와 패치 루프가 돈다.

    준비 단계 실패(테스트 실패 등)는 2026-10-21부터 판정 불가라 루프를 타지 않는다(judge-policy 3.0절).
    """
    return SandboxResult(
        exit_code=0, stderr="pod did not recover", duration_ms=5000, observation_status="observed",
        metrics={"availability": 0.99, "error_rate": 0.01, "p95_latency_ms": 20.0, "recovery_seconds": 3.42},
        chaos_observation={"type": "pod_kill", "recovered": False},
        baseline={"metrics": {"availability": 1.0, "p95_latency_ms": 12.0}},
    )


class RepositoryValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        # attach_source_files가 실제 clone을 시도하면 단위 테스트가 네트워크에 의존한다.
        self._collect = patch.object(source_context, "collect", return_value={})
        self._collect.start()
        self.addCleanup(self._collect.stop)

    def test_planner_builds_repository_validation_plan(self) -> None:
        state = AgentState(job_id="test", repository_url="https://github.com/example/project.git")
        result = planner_node(state)
        self.assertTrue(result.validation_plan["objective"].startswith("Validate an existing GitHub repository"))
        self.assertIn("cloneability", result.validation_plan["validation_scope"])

    def test_judge_fails_uncloneable_repository_before_sandbox(self) -> None:
        state = AgentState(
            job_id="test",
            repository_url="https://github.com/example/missing.git",
            preflight_report=RepositoryPreflightReport(
                repository_url="https://github.com/example/missing.git",
                cloneable=False,
                executable=False,
                reason="Repository or requested ref is not reachable.",
                evidence=["not found"],
            ),
        )
        result = judge_node(state)
        self.assertEqual(result.status, JobStatus.failed)
        self.assertEqual(result.error_count, 1)
        self.assertIn("not reachable", result.judge_report["reason"])

    def test_critic_and_refiner_return_remediation_report_not_code(self) -> None:
        state = AgentState(
            job_id="test",
            repository_url="https://github.com/example/project.git",
            preflight_report=RepositoryPreflightReport(
                repository_url="https://github.com/example/project.git",
                cloneable=True,
                executable=True,
                reason="reachable",
            ),
            execution_result=SandboxResult(exit_code=87, stderr="No Gradle wrapper in sandbox image"),
        )
        state = judge_node(state)
        state = critic_node(state)
        state = refiner_node(state)
        self.assertEqual(state.status, JobStatus.failed)
        self.assertIn("patch_guidance", state.refiner_report)
        self.assertIn("recommended_action", state.critic_feedback)


    def test_enqueue_repository_validation_pushes_redis_payload(self) -> None:
        class FakeQueue:
            def __init__(self) -> None:
                self.payloads = []

            def enqueue(self, payload):
                self.payloads.append(payload)
                return len(self.payloads)

        queue = FakeQueue()
        state = enqueue_repository_validation(
            RepositoryValidationRequest(
                repository_url="https://github.com/CodeReferee-Team/codereferee-AI",
                branch="main",
                request_id="req-queue",
                chaos_mode="litmus_pod_delete",
                deployment_profile="quickbyte-demo",
            ),
            queue=queue,
        )
        self.assertEqual(state.status, JobStatus.queued)
        self.assertEqual(len(queue.payloads), 1)
        self.assertEqual(queue.payloads[0]["taskId"], state.job_id)
        self.assertEqual(queue.payloads[0]["repositoryUrl"], "https://github.com/CodeReferee-Team/codereferee-AI")
        self.assertEqual(queue.payloads[0]["branch"], "main")
        self.assertEqual(queue.payloads[0]["chaosMode"], "litmus_pod_delete")
        self.assertEqual(queue.payloads[0]["deploymentProfile"], "quickbyte-demo")

    def test_process_next_passes_chaos_targeting_to_sandbox(self) -> None:
        class FakeQueue:
            def dequeue(self, *, block=False, timeout=0):
                return {
                    "taskId": "job-chaos",
                    "repositoryUrl": "https://github.com/example/project",
                    "branch": "main",
                    "commitSha": None,
                    "chaosMode": "litmus_pod_delete",
                    "validationYaml": "version: 1\nservice:\n  port: 8080\n",
                }

            def publish(self, event):
                return 1

        report = RepositoryPreflightReport(
            repository_url="https://github.com/example/project.git",
            cloneable=True,
            executable=True,
        )
        with patch("app.workflow.repository_validation.repository_preflight_runner.run", return_value=report), patch(
            "app.workflow.repository_validation.sandbox_runner.run_repository",
            return_value=SandboxResult(exit_code=0),
        ) as sandbox_run:
            process_next_repository_validation(queue=FakeQueue())

        sandbox_run.assert_called_once_with(
            "https://github.com/example/project.git",
            branch="main",
            commit_sha=None,
            chaos_mode="litmus_pod_delete",
            request_id="job-chaos",
            validation_yaml="version: 1\nservice:\n  port: 8080\n",
        )

    def test_process_next_repository_validation_dequeues_and_runs_preflight_failure(self) -> None:
        class FakeQueue:
            def __init__(self) -> None:
                self.published = []
                self.payload = {
                    "taskId": "job-queue",
                    "repositoryUrl": "https://github.com/example/missing",
                    "branch": None,
                    "commitSha": None,
                    "submittedAt": "2026-05-26T10:00:00",
                }

            def dequeue(self, *, block=False, timeout=0):
                self.block = block
                self.timeout = timeout
                payload = self.payload
                self.payload = None
                return payload

            def publish(self, event):
                self.published.append(event)
                return len(self.published)

        fake_report = RepositoryPreflightReport(
            repository_url="https://github.com/example/missing.git",
            cloneable=False,
            executable=False,
            reason="Repository or requested ref is not reachable.",
            evidence=["not found"],
        )
        queue = FakeQueue()
        with patch("app.workflow.repository_validation.repository_preflight_runner.run", return_value=fake_report), patch(
            "app.workflow.repository_validation.sandbox_runner.run_repository"
        ) as sandbox_run:
            state = process_next_repository_validation(queue=queue, block=True, timeout=0)

        sandbox_run.assert_not_called()
        self.assertTrue(queue.block)
        self.assertEqual(queue.timeout, 0)
        self.assertIsNotNone(state)
        assert state is not None
        self.assertEqual(state.job_id, "job-queue")
        self.assertEqual(state.request_id, "job-queue")
        self.assertEqual(state.status, JobStatus.failed)
        self.assertIn("Queue: payload schema=server", state.events)
        self.assertIn("Queue: repository validation dequeued", state.events)
        self.assertIn("Preflight: failed", state.events)
        self.assertFalse(state.metrics["sandbox_executed"])

    def test_process_next_repository_validation_runs_sandbox_after_preflight_passes(self) -> None:
        class FakeQueue:
            published: list = []

            def dequeue(self, *, block=False, timeout=0):
                return {
                    "taskId": "job-pass",
                    "repositoryUrl": "https://github.com/example/project",
                    "branch": "main",
                    "commitSha": None,
                    "submittedAt": "2026-05-26T10:00:00",
                }

            def publish(self, event):
                self.published.append(event)
                return len(self.published)

        fake_report = RepositoryPreflightReport(
            repository_url="https://github.com/example/project.git",
            cloneable=True,
            executable=True,
            resolved_commit_sha="a" * 40,
            reason="Repository ref is reachable.",
            evidence=["reachable"],
        )
        fake_result = SandboxResult(exit_code=0, stdout="ok", duration_ms=100)

        with patch("app.workflow.repository_validation.repository_preflight_runner.run", return_value=fake_report), patch(
            "app.workflow.repository_validation.sandbox_runner.run_repository", return_value=fake_result
        ) as sandbox_run:
            state = process_next_repository_validation(queue=FakeQueue(), block=True, timeout=0)

        self.assertIsNotNone(state)
        assert state is not None
        sandbox_run.assert_called_once_with(
            "https://github.com/example/project.git", branch="main", commit_sha="a" * 40, request_id="job-pass"
        )
        self.assertIn("Preflight: passed", state.events)
        self.assertTrue(state.metrics["preflight_passed"])
        self.assertTrue(state.metrics["sandbox_executed"])

    def test_environment_limit_is_error_not_code_defect(self) -> None:
        # verification_environment_unsupported는 "검증을 못 한 것"이지 레포 결함이 아니다.
        # 코드 결함 FAILED가 아니라 판정 불가 ERROR여야 하고, Critic/Refiner를 타지 않아야 한다.
        class FakeQueue:
            published: list = []
            def dequeue(self, *, block=False, timeout=0):
                return {"taskId": "job-env", "repositoryUrl": "https://github.com/example/project",
                        "branch": "main", "commitSha": None, "submittedAt": "2026-05-26T10:00:00"}
            def publish(self, event):
                self.published.append(event); return len(self.published)

        fake_report = RepositoryPreflightReport(
            repository_url="https://github.com/example/project.git", cloneable=True, executable=True,
            resolved_commit_sha="a" * 40, reason="reachable", evidence=["reachable"])
        # 선언 없는 python smoke가 pytest 수집오류(exit 2)로 끝남 -> 환경 한계
        env_result = SandboxResult(
            exit_code=2, duration_ms=100,
            sandbox_report={"detected_stack": "python", "failed_step": "smoke", "outcome": "failure", "exit_code": 2, "steps": []})

        with patch("app.workflow.repository_validation.repository_preflight_runner.run", return_value=fake_report), patch(
            "app.workflow.repository_validation.sandbox_runner.run_repository", return_value=env_result):
            state = process_next_repository_validation(queue=FakeQueue(), block=True, timeout=0)

        assert state is not None
        self.assertEqual(state.judge_report.get("reason_category"), "verification_environment_unsupported")
        self.assertEqual(state.status, JobStatus.error)  # 코드 결함 FAILED 아님
        self.assertFalse(state.critic_feedback)  # Critic 건너뜀(기본 빈 값 유지)

    def test_to_response_exposes_commit_metrics_and_sre_metrics(self) -> None:
        state = AgentState(
            job_id="test",
            repository_url="https://github.com/example/project.git",
            resolved_commit_sha="a" * 40,
            metrics={"exit_code": 0, "timed_out": False},
        )
        state.sre_metrics.sli.availability_percent = 100.0
        response = to_response(state, request_id="req-1")
        self.assertEqual(response.request_id, "req-1")
        self.assertEqual(response.commit_sha, "a" * 40)
        self.assertEqual(response.metrics["exit_code"], 0)
        self.assertEqual(response.sre_metrics.sli.availability_percent, 100.0)

    def test_to_response_exposes_configuration_candidates(self) -> None:
        candidates = [{"service": "server", "ports": [8080], "selectable": True}]
        state = AgentState(
            job_id="target-required",
            repository_url="https://github.com/example/project.git",
            status=JobStatus.failed,
            execution_result=SandboxResult(
                exit_code=89,
                sandbox_report={
                    "configuration_required": True,
                    "configuration_candidates": candidates,
                },
            ),
        )

        response = to_response(state)

        self.assertEqual(response.configuration_candidates, candidates)

    def test_result_event_exposes_configuration_candidates(self) -> None:
        candidates = [{"service": "server", "ports": [8080], "selectable": True}]
        state = AgentState(
            job_id="target-required",
            repository_url="https://github.com/example/project.git",
            status=JobStatus.failed,
            execution_result=SandboxResult(
                exit_code=89,
                sandbox_report={"configuration_candidates": candidates},
            ),
        )

        self.assertEqual(result_event(state)["configuration_candidates"], candidates)

    def test_sqlite_patch_store_records_validation_and_patch_suggestion(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SQLitePatchStore(Path(tmpdir) / "codereferee.sqlite3")
            state = AgentState(
                job_id="sqlite-job",
                repository_url="https://github.com/example/project.git",
                branch="main",
                resolved_commit_sha="b" * 40,
                status=JobStatus.failed,
                judge_report={"status": "Fail", "reason_category": "latency_slo_violation"},
                critic_feedback={
                    "issue": "Repository failed SLO validation.",
                    "root_cause": "p95 latency exceeded SLO.",
                },
                refiner_report={
                    "patch_guidance": ["Add timeout budgets."],
                    "risk": "medium",
                },
            )
            run_id = store.save_validation_run(state)
            patch_id = store.save_patch_suggestion(run_id=run_id, state=state)
            self.assertGreater(run_id, 0)
            self.assertGreater(patch_id, 0)

    def test_response_serializes_for_backend_result_queue(self) -> None:
        state = AgentState(
            job_id="job-output",
            request_id="request-output",
            repository_url="https://github.com/example/project.git",
            status=JobStatus.success,
        )
        payload = to_response(state, request_id=state.request_id).model_dump(mode="json")
        self.assertEqual(payload["request_id"], "request-output")
        self.assertEqual(payload["job_id"], "job-output")
        self.assertEqual(payload["status"], "success")

    def test_sandbox_http_response_exposes_server_smoke(self) -> None:
        result = _sandbox_result_from_response(
            '{"exitCode":0,"durationMillis":10,"serverStarted":true,"serverUrl":"http://127.0.0.1:3000/",'
            '"httpStatus":200,"browserLoaded":true,"pageTitle":"Demo","runCommand":["npm","run","start"]}',
            started_at=0,
        )
        self.assertTrue(result.server_started)
        self.assertEqual(result.server_url, "http://127.0.0.1:3000/")
        self.assertEqual(result.http_status, 200)
        self.assertTrue(result.browser_loaded)
        self.assertEqual(result.page_title, "Demo")
        self.assertEqual(result.run_command, ["npm", "run", "start"])

    class FakeOutputQueue:
        def __init__(self) -> None:
            self.events: list[dict] = []

        def publish(self, event: dict) -> int:
            self.events.append(event)
            return len(self.events)

    def _run_with_output(self, preflight, sandbox_result, *, request_id="req-1"):
        state = AgentState(
            job_id="job-1", request_id=request_id, repository_url="https://github.com/example/project.git"
        )
        output = self.FakeOutputQueue()
        with patch(
            "app.workflow.repository_validation.repository_preflight_runner.run", return_value=preflight
        ), patch(
            "app.workflow.repository_validation.sandbox_runner.run_repository", return_value=sandbox_result
        ), patch("app.workflow.repository_validation.record_validation_artifacts"):
            state = execute_repository_validation(state, output_queue=output)
        return state, output.events

    def test_emits_progress_steps_then_single_result(self) -> None:
        _, events = self._run_with_output(
            self._reachable_preflight(), SandboxResult(exit_code=0, stdout="ok", duration_ms=100)
        )
        steps = [e["step"] for e in events if e["type"] == "progress"]
        results = [e for e in events if e["type"] == "result"]
        self.assertEqual(steps, ["PREFLIGHT", "BASELINE", "JUDGING"])
        self.assertEqual(len(results), 1)
        self.assertIs(events[-1], results[0])  # result 뒤에는 어떤 이벤트도 오지 않는다

    def test_result_event_matches_server_contract(self) -> None:
        _, events = self._run_with_output(
            self._reachable_preflight(), SandboxResult(exit_code=0, stdout="ok", duration_ms=100)
        )
        result = events[-1]
        self.assertEqual(result["type"], "result")
        self.assertEqual(result["request_id"], "req-1")
        self.assertEqual(result["job_id"], "job-1")
        self.assertEqual(result["status"], "success")
        for key in (
            "repository_url", "branch", "commit_sha", "validation_plan", "preflight_report",
            "execution_result", "judge_report", "critic_feedback", "refiner_report", "metrics", "events",
        ):
            self.assertIn(key, result)

    def test_stability_failure_reports_status_fail(self) -> None:
        _, events = self._run_with_output(self._reachable_preflight(), _chaos_failure())
        self.assertEqual(events[-1]["status"], "fail")
        self.assertTrue(events[-1]["critic_feedback"])

    def test_infra_error_reports_status_error_without_judging_progress(self) -> None:
        _, events = self._run_with_output(
            self._reachable_preflight(),
            SandboxResult(exit_code=None, stderr="docker down", infra_error="docker_daemon_unreachable"),
        )
        self.assertEqual(events[-1]["status"], "error")
        self.assertNotIn("JUDGING", [e["step"] for e in events if e["type"] == "progress"])

    def test_chaos_progress_is_reported_only_when_chaos_ran(self) -> None:
        chaos_result = SandboxResult(
            exit_code=0,
            duration_ms=5000,
            metrics={"availability": 0.99, "recovery_seconds": 2.0},
            baseline={"metrics": {"p95_latency_ms": 12.0}},
            chaos_observation={"type": "pod_kill", "recovered": True},
        )
        _, events = self._run_with_output(self._reachable_preflight(), chaos_result)
        self.assertEqual(
            [e["step"] for e in events if e["type"] == "progress"],
            ["PREFLIGHT", "BASELINE", "CHAOS", "JUDGING"],
        )

    def test_no_events_without_request_id(self) -> None:
        _, events = self._run_with_output(
            self._reachable_preflight(), SandboxResult(exit_code=0, duration_ms=10), request_id=None
        )
        self.assertEqual(events, [])

    def test_job_survives_across_store_instances(self) -> None:
        # API와 worker는 별도 프로세스다. 한쪽이 저장한 job을 다른 쪽이 읽을 수 있어야 한다.
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Path(tmpdir) / "codereferee.sqlite3"
            writer = SQLiteJobStore(db)
            writer.save(
                AgentState(
                    job_id="cross-process",
                    request_id="req-1",
                    repository_url="https://github.com/example/project.git",
                    status=JobStatus.success,
                    events=["Workflow: repository validation started"],
                )
            )
            reader = SQLiteJobStore(db)
            loaded = reader.get("cross-process")
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.status, JobStatus.success)
            self.assertEqual(loaded.request_id, "req-1")
            self.assertEqual(loaded.events, ["Workflow: repository validation started"])

    def test_job_store_returns_none_for_unknown_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertIsNone(SQLiteJobStore(Path(tmpdir) / "db.sqlite3").get("missing"))

    def test_job_store_overwrites_previous_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SQLiteJobStore(Path(tmpdir) / "db.sqlite3")
            state = AgentState(job_id="j", repository_url="https://github.com/example/p.git")
            store.save(state)
            state.status = JobStatus.error
            store.save(state)
            loaded = store.get("j")
            assert loaded is not None
            self.assertEqual(loaded.status, JobStatus.error)

    @staticmethod
    def _run_workflow(preflight: RepositoryPreflightReport, sandbox_result: SandboxResult | None) -> AgentState:
        state = AgentState(job_id="infra", repository_url="https://github.com/example/project.git")
        with patch(
            "app.workflow.repository_validation.repository_preflight_runner.run", return_value=preflight
        ), patch(
            "app.workflow.repository_validation.sandbox_runner.run_repository", return_value=sandbox_result
        ), patch("app.workflow.repository_validation.record_validation_artifacts"):
            return execute_repository_validation(state)

    @staticmethod
    def _reachable_preflight() -> RepositoryPreflightReport:
        return RepositoryPreflightReport(
            repository_url="https://github.com/example/project.git",
            cloneable=True,
            executable=True,
            reason="reachable",
        )

    def test_infra_failure_is_error_not_user_code_failure(self) -> None:
        result = SandboxResult(
            exit_code=None,
            stderr="Docker repository sandbox error: cannot connect to the Docker daemon",
            infra_error="docker_daemon_unreachable",
        )
        state = self._run_workflow(self._reachable_preflight(), result)
        self.assertEqual(state.status, JobStatus.error)
        self.assertEqual(state.judge_report, {})
        self.assertEqual(state.critic_feedback, {})
        self.assertEqual(state.refiner_report, {})

    def test_stability_failure_stays_failed(self) -> None:
        state = self._run_workflow(self._reachable_preflight(), _chaos_failure())
        self.assertEqual(state.status, JobStatus.failed)
        self.assertNotEqual(state.judge_report, {})

    def test_preflight_infra_failure_is_error(self) -> None:
        preflight = RepositoryPreflightReport(
            repository_url="https://github.com/example/project.git",
            reason="git is not installed on the AI core host, so repository intake cannot be verified.",
            infra_error="git_not_installed",
        )
        state = self._run_workflow(preflight, None)
        self.assertEqual(state.status, JobStatus.error)
        self.assertEqual(state.judge_report, {})

    def test_chaos_without_baseline_is_error(self) -> None:
        result = SandboxResult(
            exit_code=0,
            duration_ms=5000,
            metrics={"availability": 0.75},
            chaos_observation={"type": "pod_kill", "recovered": True},
        )
        state = self._run_workflow(self._reachable_preflight(), result)
        self.assertEqual(state.status, JobStatus.error)
        self.assertTrue(any("chaos_evidence_missing" in event for event in state.events))

    def test_aborted_chaos_experiment_is_error(self) -> None:
        result = SandboxResult(
            exit_code=0,
            duration_ms=5000,
            metrics={"availability": 0.99, "recovery_seconds": 2.0},
            baseline={"metrics": {"p95_latency_ms": 12.0}},
            chaos_observation={"type": "pod_kill", "recovered": True, "aborted": True},
        )
        state = self._run_workflow(self._reachable_preflight(), result)
        self.assertEqual(state.status, JobStatus.error)
        self.assertTrue(any("chaos_experiment_aborted" in event for event in state.events))

    @staticmethod
    def _chaos_state(job_id: str, **metrics_overrides) -> AgentState:
        metrics = {"availability": 0.99, "error_rate": 0.01, "p95_latency_ms": 20.0, "recovery_seconds": 3.42}
        metrics.update(metrics_overrides.pop("metrics", {}))
        observation = {"type": "pod_kill", "recovered": True}
        observation.update(metrics_overrides.pop("chaos_observation", {}))
        return AgentState(
            job_id=job_id,
            repository_url="https://github.com/example/project.git",
            preflight_report=RepositoryPreflightReport(
                repository_url="https://github.com/example/project.git",
                cloneable=True,
                executable=True,
                reason="reachable",
            ),
            execution_result=SandboxResult(
                exit_code=0,
                duration_ms=5000,
                metrics=metrics,
                chaos_observation=observation,
                baseline={"metrics": {"p95_latency_ms": 12.0}},
                source={"fixture": "fixture-api", "real_execution_observed": True},
            ),
        )

    def test_judge_fails_when_chaos_experiment_never_recovered(self) -> None:
        state = judge_node(self._chaos_state("not-recovered", chaos_observation={"recovered": False}))
        self.assertEqual(state.status, JobStatus.failed)
        self.assertEqual(state.judge_report["reason_category"], "chaos_not_recovered")

    def test_judge_fails_when_chaos_downtime_exhausts_error_budget(self) -> None:
        # 99.9% 목표의 월간 허용 불가용 시간은 2,592초다. 그보다 긴 복구는 버짓 소진이다.
        state = judge_node(self._chaos_state("budget-out", metrics={"recovery_seconds": 3000.0}))
        self.assertEqual(state.status, JobStatus.failed)
        self.assertEqual(state.judge_report["reason_category"], "chaos_error_budget_exhausted")

    def test_judge_passes_with_warning_when_chaos_burns_significant_budget(self) -> None:
        # 버짓의 20%(518.4초)를 넘지만 소진은 아니다. 판정은 Pass, 경고만 남긴다.
        state = judge_node(self._chaos_state("budget-warn", metrics={"recovery_seconds": 900.0}))
        self.assertEqual(state.status, JobStatus.success)
        self.assertIn("chaos_error_budget_significant_burn", state.metrics["policy_warnings"])

    def test_judge_passes_with_warning_when_latency_degrades_against_baseline(self) -> None:
        state = judge_node(self._chaos_state("latency-warn", metrics={"p95_latency_ms": 2009.0}))
        self.assertEqual(state.status, JobStatus.success)
        self.assertIn("chaos_latency_degraded", state.metrics["policy_warnings"])

    def test_judge_passes_clean_chaos_run_without_warnings(self) -> None:
        state = judge_node(self._chaos_state("clean"))
        self.assertEqual(state.status, JobStatus.success)
        self.assertEqual(state.metrics.get("policy_warnings", []), [])

    def test_judge_fails_measured_slo_violation_without_chaos(self) -> None:
        state = self._chaos_state("slo-violation", metrics={"error_rate": 0.05, "availability": 1.0})
        state.execution_result.chaos_observation = {}
        state = judge_node(state)
        self.assertEqual(state.status, JobStatus.failed)
        self.assertEqual(state.judge_report["reason_category"], "error_rate_slo_violation")

    def test_judge_does_not_apply_slo_to_estimated_metrics(self) -> None:
        # 실측값이 없으면 duration_ms가 p95 대용으로 쓰인다. 여기에 SLO를 걸면 느린 빌드가 전부 Fail이 된다.
        state = AgentState(
            job_id="slow-build",
            repository_url="https://github.com/example/project.git",
            preflight_report=RepositoryPreflightReport(
                repository_url="https://github.com/example/project.git",
                cloneable=True,
                executable=True,
                reason="reachable",
            ),
            execution_result=SandboxResult(exit_code=0, duration_ms=60000),
        )
        state = judge_node(state)
        self.assertEqual(state.status, JobStatus.success)

    def test_sre_metrics_prefer_measured_chaos_values_over_estimates(self) -> None:
        state = AgentState(
            job_id="chaos-measured",
            repository_url="https://github.com/example/project.git",
            execution_result=SandboxResult(
                exit_code=0,
                duration_ms=5000,
                metrics={
                    "availability": 0.75,
                    "error_rate": 0.25,
                    "p95_latency_ms": 2009,
                    "recovery_seconds": 3.42,
                },
                chaos_observation={"type": "pod_kill", "recovered": True},
                source={"fixture": "fixture-api", "real_execution_observed": True},
            ),
        )
        sre = _sre_metrics_from_execution(state)
        self.assertEqual(sre.sli.availability_percent, 75.0)
        self.assertEqual(sre.sli.error_rate, 0.25)
        self.assertEqual(sre.sli.p95_latency_ms, 2009.0)
        self.assertEqual(sre.error_budget.observed_error_rate, 0.25)
        self.assertEqual(sre.chaos.scenario, "pod_kill")
        self.assertEqual(sre.chaos.target, "fixture-api")
        self.assertTrue(sre.chaos.recovered)
        self.assertEqual(sre.chaos.recovery_time_sec, 3.42)

    def test_sre_metrics_fall_back_to_estimates_without_measurements(self) -> None:
        state = AgentState(
            job_id="chaos-estimated",
            repository_url="https://github.com/example/project.git",
            execution_result=SandboxResult(exit_code=0, duration_ms=5000),
        )
        sre = _sre_metrics_from_execution(state)
        self.assertEqual(sre.sli.availability_percent, 100.0)
        self.assertEqual(sre.sli.error_rate, 0.0)
        self.assertEqual(sre.sli.p95_latency_ms, 5000.0)
        self.assertEqual(sre.chaos.scenario, "smoke_validation")
        self.assertEqual(sre.chaos.target, "repository_sandbox")

    def test_sandbox_http_response_preserves_chaos_evidence(self) -> None:
        result = _sandbox_result_from_response(
            '{"exitCode":0,"schemaVersion":"chaos-v1","probeTransport":"kubectl_port_forward",'
            '"baseline":{"metrics":{"availability":1.0}},'
            '"metrics":{"availability":0.75,"recovery_seconds":3.2},'
            '"chaos_observation":{"type":"pod_kill","recovered":true},'
            '"source":{"real_execution_observed":true,"fixture":"fixture-api"}}',
            started_at=0,
        )
        self.assertEqual(result.schema_version, "chaos-v1")
        self.assertEqual(result.probe_transport, "kubectl_port_forward")
        self.assertEqual(result.metrics["recovery_seconds"], 3.2)
        self.assertEqual(result.chaos_observation["type"], "pod_kill")
        self.assertTrue(result.source["real_execution_observed"])

    def test_sandbox_http_response_preserves_infrastructure_status(self) -> None:
        result = _sandbox_result_from_response(
            '{"exitCode":null,"observationStatus":"infrastructure_error",'
            '"infraError":"sandbox_execution_timeout","timedOut":true}',
            started_at=0,
        )
        self.assertEqual(result.observation_status, "infrastructure_error")
        self.assertEqual(result.infra_error, "sandbox_execution_timeout")
        self.assertTrue(result.timed_out)

    def test_normalize_github_url_accepts_public_https_repo(self) -> None:
        self.assertEqual(
            _normalize_github_url("https://github.com/CodeReferee-Team/codereferee-AI"),
            "https://github.com/CodeReferee-Team/codereferee-AI.git",
        )
        self.assertIsNone(_normalize_github_url("git@github.com:CodeReferee-Team/codereferee-AI.git"))


class SandboxResultContractTests(unittest.TestCase):
    """샌드박스 결과 JSON 계약: Judge는 로그 전문이 아니라 이 구조화 결과로 판정한다."""

    def _failed_result(self) -> SandboxResult:
        logs = (
            "[CodeReferee] preparing sandbox\n"
            "[CodeReferee] cloning repository\n"
            "fatal: Remote branch no-such-branch not found\n"
            '[CodeReferee:RESULT] {"schema_version":"sandbox-result.v1","detected_stack":"unknown",'
            '"outcome":"failure","failed_step":"clone","exit_code":128,'
            '"steps":[{"name":"prepare","exit_code":0,"duration_ms":1},'
            '{"name":"clone","exit_code":128,"duration_ms":524}]}'
        )
        report, clean = _extract_sandbox_report(logs)
        return SandboxResult(exit_code=128, stderr=clean, sandbox_report=report)

    def test_extract_sandbox_report_removes_sentinel_line_from_logs(self) -> None:
        result = self._failed_result()
        self.assertEqual(result.sandbox_report["failed_step"], "clone")
        self.assertEqual(result.sandbox_report["steps"][1]["exit_code"], 128)
        # 센티널 줄은 로그 본문에 남지 않아야 중복 노출이 생기지 않는다.
        self.assertNotIn("CodeReferee:RESULT", result.stderr)
        self.assertIn("Remote branch no-such-branch not found", result.stderr)

    def test_malformed_sentinel_is_kept_as_plain_log(self) -> None:
        report, clean = _extract_sandbox_report("[CodeReferee:RESULT] not-json\nother line")
        self.assertEqual(report, {})
        self.assertIn("not-json", clean)

    def test_sandbox_summary_is_one_line(self) -> None:
        summary = self._failed_result().sandbox_summary
        self.assertIn("failed_step=clone", summary)
        self.assertIn("clone:128(524ms)", summary)
        self.assertNotIn("\n", summary)

    def test_judge_reason_is_a_sentence_not_a_log_dump(self) -> None:
        state = AgentState(
            job_id="t",
            repository_url="https://github.com/example/project.git",
            preflight_report=RepositoryPreflightReport(
                repository_url="https://github.com/example/project.git", cloneable=True, executable=True
            ),
            execution_result=self._failed_result(),
        )
        state = judge_node(state)
        reason = state.judge_report["reason"]
        self.assertEqual(state.status, JobStatus.failed)
        self.assertIn("clone", reason)
        self.assertLess(len(reason), 200)
        # 스택을 모를 때 "unknown"을 문장에 넣으면 진단이 모호해진다.
        self.assertNotIn("unknown", reason.casefold())
        # 로그 전문이 evidence에 통째로 들어가면 Critic 프롬프트가 중복으로 비대해진다.
        self.assertTrue(all(len(item) <= 500 for item in state.judge_report["evidence"]))

    def test_evidence_packet_trims_unbounded_chaos_observation(self) -> None:
        metrics = {
            "exit_code": 0,
            "chaos_observation": {
                "type": "pod_kill",
                "kubernetes_events": [{"reason": "Scheduled", "message": "m" * 100} for _ in range(60)],
                "replacement_logs": "line\n" * 500,
            },
        }
        trimmed = summarize_metrics(metrics)["chaos_observation"]
        # LLM 패킷에서는 대용량 노이즈를 통째로 뺀다(개수만 남긴다). 7B가 신호를 놓치지 않게.
        self.assertEqual(trimmed["kubernetes_events_total"], 60)
        self.assertNotIn("kubernetes_events", trimmed)
        self.assertNotIn("replacement_logs", trimmed)
        # 원본은 건드리지 않는다. Backend로는 전문이 그대로 가야 한다.
        self.assertEqual(len(metrics["chaos_observation"]["kubernetes_events"]), 60)


class ObservationStatusContractTests(unittest.TestCase):
    """2026-09 Sandbox 팀 합의: exitCode만으로는 복구 실패와 관측 불가를 구분할 수 없다.

    핵심은 timedOut만으로 판단하지 않는 것이다. 같은 timedOut이라도
    observed면 복구 관측 시간 초과(코드 결함)이고, infrastructure_error면 Sandbox 실행 실패다.
    """

    def _parse(self, **fields) -> SandboxResult:
        return _sandbox_result_from_response(json.dumps(fields), started_at=0)

    def test_observed_success_is_not_an_infra_error(self) -> None:
        result = self._parse(observationStatus="observed", exitCode=0)
        self.assertEqual(result.observation_status, "observed")
        self.assertIsNone(result.infra_error)

    def test_observed_failure_is_not_an_infra_error(self) -> None:
        self.assertIsNone(self._parse(observationStatus="observed", exitCode=1).infra_error)

    def test_observed_timeout_stays_a_code_failure(self) -> None:
        # 합의: observed + timedOut → exitCode 1, FAILED. ERROR로 새면 안 된다.
        result = self._parse(observationStatus="observed", exitCode=1, timedOut=True)
        self.assertTrue(result.timed_out)
        self.assertIsNone(result.infra_error)

    def test_infrastructure_error_becomes_infra_error(self) -> None:
        result = self._parse(observationStatus="infrastructure_error", exitCode=None, timedOut=True)
        self.assertEqual(result.observation_status, "infrastructure_error")
        self.assertEqual(result.infra_error, "sandbox_observation_unavailable")

    def test_snake_case_field_is_accepted(self) -> None:
        self.assertEqual(self._parse(observation_status="observed").observation_status, "observed")

    def test_infrastructure_error_skips_judgement_and_reports_error(self) -> None:
        fake_preflight = RepositoryPreflightReport(
            repository_url="https://github.com/example/project.git", cloneable=True, executable=True
        )
        broken = SandboxResult(
            exit_code=None,
            timed_out=True,
            observation_status="infrastructure_error",
            infra_error="sandbox_observation_unavailable",
        )
        state = AgentState(job_id="infra", repository_url="https://github.com/example/project")

        class SilentQueue:
            def publish(self, event):
                return 1

        with patch(
            "app.workflow.repository_validation.repository_preflight_runner.run", return_value=fake_preflight
        ), patch("app.workflow.repository_validation.sandbox_runner.run_repository", return_value=broken):
            state = execute_repository_validation(state, output_queue=SilentQueue())

        self.assertEqual(state.status, JobStatus.error)
        # 멀쩡한 사용자 코드를 두고 Critic이 고칠 곳을 찾게 두면 안 된다.
        self.assertEqual(state.judge_report, {})
        self.assertEqual(state.critic_feedback, {})
        self.assertEqual(state.refiner_report, {})


class RecordingQueue:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def publish(self, event):
        self.events.append(event)
        return 1

    def steps(self, step: str) -> list[dict]:
        return [e for e in self.events if e.get("type") == "progress" and e.get("step") == step]


class RefinementLoopTests(unittest.TestCase):
    """Refiner diff를 적용해 재검증하는 루프.

    유저 레포에는 절대 push하지 않고, diff는 샌드박스 안에서만 적용된다.
    """

    PREFLIGHT = RepositoryPreflightReport(
        repository_url="https://github.com/example/project.git", cloneable=True, executable=True
    )

    def _refiner_returning(self, diff):
        def _node(state):
            state.refiner_report = {
                "summary": "fix the failing build",
                "patch_guidance": ["apply the diff"],
                "verification_steps": ["re-run validation"],
                "risk": "medium",
                "patch_diff": diff,
            }
            return state

        return _node

    def _run(self, sandbox_results, diff, *, chaos_mode=None, deployment_profile=None):
        queue = RecordingQueue()
        state = AgentState(
            job_id="refine",
            request_id="refine",
            repository_url="https://github.com/example/project",
            chaos_mode=chaos_mode,
            deployment_profile=deployment_profile,
        )
        pending = list(sandbox_results)
        calls: list[dict] = []

        def _sandbox(repository_url, branch=None, commit_sha=None, patch_diff=None, **kwargs):
            calls.append({"patch_diff": patch_diff, **kwargs})
            return pending.pop(0)

        with patch(
            "app.workflow.repository_validation.repository_preflight_runner.run", return_value=self.PREFLIGHT
        ), patch("app.workflow.repository_validation.sandbox_runner.run_repository", side_effect=_sandbox), patch(
            "app.workflow.repository_validation.refiner_node", side_effect=self._refiner_returning(diff)
        ):
            state = execute_repository_validation(state, output_queue=queue)
        return state, queue, calls

    def test_no_diff_means_no_refinement_round(self) -> None:
        # LLM이 없으면 결정적 fallback이 diff를 만들지 못한다. 기존 동작이 유지돼야 한다.
        state, queue, calls = self._run([_chaos_failure()], diff=None)
        self.assertEqual(state.status, JobStatus.failed)
        self.assertEqual(state.refine_rounds, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(queue.steps("REFINING"), [])
        self.assertIn("Refine: no patch diff produced, refinement loop stopped", state.events)

    def test_a_working_patch_is_recorded_without_changing_the_verdict(self) -> None:
        """패치가 통과해도 제출된 커밋의 판정은 바뀌지 않는다.

        패치를 적용해 통과한 것은 "이 변경이면 고쳐진다"는 증거이고, 제출된 코드가 통과한 것이
        아니다. 심사 서비스가 "우리가 고쳐줬으니 합격"이라고 내보내면 심사가 아니게 된다.
        검증된 패치는 refiner_report에, 통과 사실은 metrics.patch_verified에 남는다.
        """
        state, queue, calls = self._run(
            [_chaos_failure(), SandboxResult(exit_code=0, stdout="ok")],
            diff="--- a/x\n+++ b/x\n",
        )
        self.assertEqual(state.status, JobStatus.failed)
        self.assertTrue(state.metrics["patch_verified"])
        self.assertTrue(
            any("verdict for the submitted commit is unchanged" in event for event in state.events)
        )
        self.assertEqual(len(state.refine_rounds), 1)
        self.assertEqual(state.refine_rounds[0]["before_judge_status"], "Fail")
        self.assertEqual(state.refine_rounds[0]["after_judge_status"], "Pass")
        # 재검증 호출에만 diff가 실려야 한다. 최초 실행은 원본 코드를 봐야 한다.
        self.assertIsNone(calls[0]["patch_diff"])
        self.assertEqual(calls[1]["patch_diff"], "--- a/x\n+++ b/x\n")

    def test_refinement_rerun_keeps_chaos_target_contract(self) -> None:
        _, _, calls = self._run(
            [_chaos_failure(), SandboxResult(exit_code=0, stdout="ok")],
            diff="--- a/x\n+++ b/x\n",
            chaos_mode="litmus_pod_delete",
            deployment_profile="quickbyte-demo",
        )

        self.assertEqual(calls[1]["chaos_mode"], "litmus_pod_delete")
        self.assertEqual(calls[1]["deployment_profile"], "quickbyte-demo")
        self.assertEqual(calls[1]["request_id"], "refine")

    def test_refining_progress_carries_round_and_max_rounds(self) -> None:
        _, queue, _ = self._run(
            [_chaos_failure(), SandboxResult(exit_code=0, stdout="ok")],
            diff="--- a/x\n+++ b/x\n",
        )
        refining = queue.steps("REFINING")
        self.assertEqual(len(refining), 1)
        self.assertEqual(refining[0]["round"], 1)
        self.assertEqual(refining[0]["max_rounds"], 3)

    def test_loop_stops_after_max_rounds_when_patch_never_works(self) -> None:
        failures = [_chaos_failure() for _ in range(4)]
        state, queue, calls = self._run(failures, diff="--- a/x\n+++ b/x\n")
        self.assertEqual(state.status, JobStatus.failed)
        self.assertEqual(len(state.refine_rounds), 3)
        self.assertEqual(len(queue.steps("REFINING")), 3)
        self.assertEqual(len(calls), 4)  # 최초 1회 + 재검증 3회

    def test_oversized_diff_is_rejected_before_rerunning(self) -> None:
        huge = "x" * 1_000_001
        state, queue, calls = self._run([_chaos_failure()], diff=huge)
        self.assertEqual(state.status, JobStatus.failed)
        self.assertEqual(len(calls), 1)
        self.assertEqual(queue.steps("REFINING"), [])
        self.assertTrue(any("patch diff too large" in event for event in state.events))

    def test_infra_error_during_rerun_keeps_the_submitted_verdict(self) -> None:
        """재검증 중의 인프라 오류가 이미 내린 판정을 지우지 않는다.

        제출된 커밋은 판정이 끝났다. 그 뒤 선택적인 재검증 단계에서 우리 sandbox가 실패한 것이므로
        ERROR로 보고하면 "판정할 수 없었다"는 거짓이 된다. 오류는 이벤트와 라운드 기록에 남는다.
        """
        state, _, _ = self._run(
            [
                _chaos_failure(),
                SandboxResult(exit_code=None, infra_error="sandbox_observation_unavailable"),
            ],
            diff="--- a/x\n+++ b/x\n",
        )
        self.assertEqual(state.status, JobStatus.failed)
        self.assertFalse(state.metrics["patch_verified"])
        self.assertEqual(state.refine_rounds[-1]["after_judge_status"], None)
        self.assertTrue(any("hit infra error" in event for event in state.events))


class CumulativePatchTests(unittest.TestCase):
    """두 번째 라운드부터 Refiner는 앞 패치가 적용된 파일을 보고 그 위에 얹을 diff를 쓴다.

    샌드박스는 제출된 커밋에 패치를 적용하므로 그 diff만 보내면 맞지 않는다. 실서버에서 겪었다
    (2026-10-23, 레플리카 1개 레포). 2라운드 패치가 적용되지 않아 patch 단계에서 멈췄고,
    리포트의 Critic과 Refiner는 레포의 안정성 대신 "CI 패치가 어긋났다"를 설명했다.
    """

    PREFLIGHT = RefinementLoopTests.PREFLIGHT
    FIRST = "--- a/v.yaml\n+++ b/v.yaml\n@@ -1 +1 @@\n-replicas: 1\n+replicas: 2\n"
    SECOND = "--- a/v.yaml\n+++ b/v.yaml\n@@ -1 +1 @@\n-replicas: 2\n+replicas: 3\n"

    def _run(self, sandbox_results, diffs):
        state = AgentState(job_id="cumulative", request_id="cumulative",
                           repository_url="https://github.com/example/project")
        pending = list(sandbox_results)
        remaining_diffs = list(diffs)
        calls: list[str | None] = []
        collected: list[str | None] = []

        def _sandbox(repository_url, branch=None, commit_sha=None, patch_diff=None, **kwargs):
            calls.append(patch_diff)
            return pending.pop(0)

        def _refiner(state):
            state.refiner_report = {
                "summary": f"round {len(calls)}", "patch_guidance": ["apply"],
                "verification_steps": ["rerun"], "risk": "low",
                "patch_diff": remaining_diffs.pop(0) if remaining_diffs else None,
            }
            return state

        def _collect(url, paths, **kwargs):
            collected.append(kwargs.get("applied_patch"))
            return {"v.yaml": "replicas: 1\n"}

        with patch("app.workflow.repository_validation.repository_preflight_runner.run",
                   return_value=self.PREFLIGHT), \
                patch("app.workflow.repository_validation.sandbox_runner.run_repository", side_effect=_sandbox), \
                patch("app.workflow.repository_validation.refiner_node", side_effect=_refiner), \
                patch.object(source_context, "collect", side_effect=_collect):
            state = execute_repository_validation(state, output_queue=RecordingQueue())
        return state, calls, collected

    def test_the_second_round_sends_both_patches(self) -> None:
        _, calls, _ = self._run(
            [_chaos_failure(), _chaos_failure(), SandboxResult(exit_code=0, stdout="ok")],
            [self.FIRST, self.SECOND],
        )
        self.assertEqual(calls[1], self.FIRST)
        self.assertEqual(calls[2], self.FIRST + self.SECOND)

    def test_source_files_are_read_with_everything_applied_so_far(self) -> None:
        _, _, collected = self._run(
            [_chaos_failure(), _chaos_failure(), _chaos_failure(), _chaos_failure()],
            [self.FIRST, self.SECOND, self.SECOND],
        )
        # 최초 실행 뒤에는 아무것도 적용되지 않았고, 그다음부터는 누적이다.
        self.assertEqual(collected[:3], [None, self.FIRST, self.FIRST + self.SECOND])

    def test_the_cumulative_patch_really_applies_with_git(self) -> None:
        import subprocess
        import tempfile

        with tempfile.TemporaryDirectory() as repo:
            Path(repo, "v.yaml").write_text("replicas: 1\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            applied = subprocess.run(["git", "apply", "--check", "-"], cwd=repo,
                                     input=self.FIRST + self.SECOND, text=True,
                                     capture_output=True)
            self.assertEqual(applied.returncode, 0, applied.stderr)
            alone = subprocess.run(["git", "apply", "--check", "-"], cwd=repo, input=self.SECOND,
                                   text=True, capture_output=True)
            self.assertNotEqual(alone.returncode, 0)

    def test_a_patch_that_does_not_apply_stops_the_loop_and_keeps_the_last_analysis(self) -> None:
        not_applied = SandboxResult(
            exit_code=1, stderr="error: patch failed: v.yaml:1",
            sandbox_report={"schema_version": "sandbox-result.v1", "outcome": "failed", "failed_step": "patch"},
        )
        state, calls, _ = self._run(
            [_chaos_failure(), _chaos_failure(), not_applied],
            [self.FIRST, self.SECOND, self.SECOND],
        )
        self.assertEqual(len(calls), 3)
        self.assertEqual(state.status, JobStatus.failed)
        self.assertEqual(state.judge_report["status"], "Fail")
        # 리포트에 남는 분석은 레포를 실제로 돌려본 마지막 라운드의 것이다. 적용되지 않은 패치를
        # 수정안으로 내보내지 않고, 샌드박스에서 실제로 적용된 마지막 패치를 남긴다.
        self.assertEqual(state.refiner_report["summary"], "round 2")
        self.assertEqual(state.refiner_report["patch_diff"], self.FIRST)
        self.assertTrue(any("did not apply" in event for event in state.events))
        self.assertEqual(state.refine_rounds[-1]["failed_step"], "patch")

    def test_the_suggestion_left_after_the_last_round_is_cumulative(self) -> None:
        # 라운드를 다 쓰면 마지막 Refiner의 diff는 실행되지 않은 채 리포트에 남는다. 그것도
        # 제출된 커밋에 적용할 수 있어야 한다. 실서버에서 "replicas: 4 → 6"만 남았다(2026-10-23).
        THIRD = "--- a/v.yaml\n+++ b/v.yaml\n@@ -1 +1 @@\n-replicas: 3\n+replicas: 4\n"
        FOURTH = "--- a/v.yaml\n+++ b/v.yaml\n@@ -1 +1 @@\n-replicas: 4\n+replicas: 5\n"
        state, calls, _ = self._run(
            [_chaos_failure() for _ in range(4)],
            [self.FIRST, self.SECOND, THIRD, FOURTH],
        )
        self.assertEqual(len(calls), 4)
        self.assertEqual(state.refiner_report["patch_diff"], self.FIRST + self.SECOND + THIRD + FOURTH)

    def test_the_reported_patch_is_cumulative(self) -> None:
        state, _, _ = self._run(
            [_chaos_failure(), _chaos_failure(), SandboxResult(exit_code=0, stdout="ok")],
            [self.FIRST, self.SECOND],
        )
        self.assertTrue(state.metrics["patch_verified"])
        self.assertEqual(state.refiner_report["patch_diff"], self.FIRST + self.SECOND)


if __name__ == "__main__":
    unittest.main()
