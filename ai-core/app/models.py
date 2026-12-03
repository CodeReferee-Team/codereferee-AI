from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, HttpUrl, field_validator
from app.repository.validation_configuration import configuration_text


class JobStatus(StrEnum):
    queued = "queued"
    running = "running"
    success = "success"
    failed = "failed"
    # CodeReferee 인프라 문제로 판정 불가. 사용자 레포 결함(failed)과 절대 섞지 않는다.
    error = "error"


class RepositoryValidationRequest(BaseModel):
    repository_url: HttpUrl
    branch: str | None = None
    commit_sha: str | None = None
    request_id: str | None = None
    chaos_mode: str | None = None
    deployment_profile: str | None = None
    validation_yaml: str | None = Field(default=None, max_length=65536)

    _validation_yaml_text = field_validator('validation_yaml')(configuration_text)
    # 요청자가 예상하는 동시 사용자 수. 부하 결과를 Fail로 올릴 수 있는 유일한 기준이다.
    target_users: int | None = Field(default=None, ge=1, le=500)
    max_retries: int | None = Field(default=None, ge=0, le=10)


class CreateValidationResponse(BaseModel):
    job_id: str
    status: JobStatus


class SandboxResult(BaseModel):
    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    duration_ms: int = 0
    server_started: bool = False
    server_url: str | None = None
    http_status: int | None = None
    browser_loaded: bool = False
    page_title: str | None = None
    run_command: list[str] | None = None
    infra_error: str | None = None
    service_check_attempted: bool = Field(default=False, exclude=True)
    browser_check_attempted: bool = Field(default=False, exclude=True)
    schema_version: str | None = None
    probe_transport: str | None = None
    baseline: dict[str, Any] = Field(default_factory=dict)
    metrics: dict[str, Any] = Field(default_factory=dict)
    chaos_observation: dict[str, Any] = Field(default_factory=dict)
    source: dict[str, Any] = Field(default_factory=dict)
    sandbox_report: dict[str, Any] = Field(default_factory=dict)
    # Sandbox가 관측에 성공했는지 스스로 밝히는 값 (observed | infrastructure_error).
    # exitCode만으로는 "복구 실패"와 "관측 불가"를 구분할 수 없어 2026-09 합의로 추가됐다.
    observation_status: str | None = None
    # 인프라 오류로 끝났을 때 샌드박스가 밝힌 멈춘 곳 (deploy | smoke | scenario:<chaosMode>).
    stopped_at: str | None = None

    @property
    def configuration_candidates(self) -> list[dict[str, Any]]:
        candidates = self.sandbox_report.get("configuration_candidates", [])
        if not isinstance(candidates, list):
            return []
        return [candidate for candidate in candidates if isinstance(candidate, dict)]

    @property
    def sandbox_summary(self) -> str:
        """구조화 결과의 한 줄 요약.

        baseline/metrics/chaos_observation을 dict 그대로 로그에 붙이면
        실제 stdout/stderr가 밀려나고 같은 내용이 evidence마다 중복된다.
        원본은 각 필드에 그대로 남아 있으므로 여기서는 요약만 만든다.
        """
        report = self.sandbox_report
        if not report:
            return ""
        parts = [f"stack={report.get('detected_stack')}", f"outcome={report.get('outcome')}"]
        failed_step = report.get("failed_step")
        if failed_step and failed_step != "none":
            parts.append(f"failed_step={failed_step}")
        steps = report.get("steps") or []
        if isinstance(steps, list) and steps:
            rendered = ",".join(
                f"{step.get('name')}:{step.get('exit_code')}({step.get('duration_ms')}ms)"
                for step in steps
                if isinstance(step, dict)
            )
            parts.append(f"steps={rendered}")
        return " ".join(parts)

    @property
    def failed_step_log(self) -> str:
        failed = self.sandbox_report.get('failed_step')
        steps = self.sandbox_report.get('steps')
        if not isinstance(failed, str) or not isinstance(steps, list):
            return ''
        parts = []
        for step in steps:
            if not isinstance(step, dict) or step.get('name') != failed:
                continue
            for stream in ('stdout', 'stderr'):
                value = step.get(stream)
                if isinstance(value, str) and value.strip():
                    parts.append(stream + ':\n' + value.strip())
        return '\n'.join(parts)

    @property
    def log(self) -> str:
        step_log = self.failed_step_log
        parts = [step_log] if step_log else []
        parts += [
            f"exit_code={self.exit_code}",
            f"timed_out={self.timed_out}",
            f"duration_ms={self.duration_ms}",
            f"server_started={self.server_started}",
            f"server_url={self.server_url}",
            f"http_status={self.http_status}",
            f"browser_loaded={self.browser_loaded}",
            f"page_title={self.page_title}",
        ]
        if self.schema_version:
            parts.append(f"schema_version={self.schema_version}")
        if self.probe_transport:
            parts.append(f"probe_transport={self.probe_transport}")
        if self.observation_status:
            parts.append(f"observation_status={self.observation_status}")
        if self.sandbox_summary:
            parts.append(f"sandbox={self.sandbox_summary}")
        parts += ["stdout:", self.stdout.strip(), "stderr:", self.stderr.strip()]
        return "\n".join(parts)


class RepositoryPreflightReport(BaseModel):
    repository_url: str
    infra_error: str | None = None
    cloneable: bool = False
    executable: bool = False
    resolved_commit_sha: str | None = None
    detected_stack: str | None = None
    build_command: str | None = None
    test_command: str | None = None
    run_command: str | None = None
    reason: str = ""
    evidence: list[str] = Field(default_factory=list)


class SLI(BaseModel):
    availability_percent: float | None = None
    p95_latency_ms: float | None = None
    p99_latency_ms: float | None = None
    error_rate: float | None = None
    throughput_rps: float | None = None


class SLO(BaseModel):
    availability_percent_min: float | None = None
    p95_latency_ms_max: float | None = None
    p99_latency_ms_max: float | None = None
    error_rate_max: float | None = None
    throughput_rps_min: float | None = None
    # 자원 지표 임계값. 담을 자리가 없으면 pydantic이 조용히 버려서, sandbox가 보낸
    # CPU 96%와 데이터셋의 상한 80%가 둘 다 있는데도 판정이 비교하지 못했다.
    # 기본값은 두지 않는다. 근거 없는 상한으로 Fail을 내면 안 되므로 운영자가 정해야 발동한다.
    cpu_usage_percent_max: float | None = None
    memory_usage_ratio_max: float | None = None
    restart_count_max: float | None = None
    db_connection_errors_max: float | None = None
    redis_connection_errors_max: float | None = None
    request_count_min: float | None = None


# 선언된 SLO가 없을 때의 대체값이다. 목표값이 아니다.
#
# 지연 30초는 "빌드가 멈추지 않았다" 수준의 느슨한 선이지 서비스 지연 목표가 아니다.
# 정책 문서 3절 표(p95 300ms)는 운영자나 평가 데이터셋이 선언해 보내는 값이고, 이쪽은
# 선언이 없을 때 호출이 깨지지 않게 두는 자리다. 둘을 합치면 선언하지 않은 레포 전부에
# 300ms 목표가 붙어 대부분이 불합격한다.
#
# 지연은 선언된 SLO가 있을 때만 판정한다. 빌드가 멈춘 경우는 timed_out이 따로 잡는다.
# 자원 지표에 기본값을 두지 않은 것과 같은 원칙이다. docs/judge-policy.md 6.4.
DEFAULT_SLO = SLO(
    availability_percent_min=99.9,
    p95_latency_ms_max=30000.0,
    p99_latency_ms_max=60000.0,
    error_rate_max=0.01,
    throughput_rps_min=0.01,
)


class ErrorBudget(BaseModel):
    allowed_error_rate: float | None = None
    observed_error_rate: float | None = None
    budget_remaining_percent: float | None = None


class ChaosObservation(BaseModel):
    scenario: str | None = None
    target: str | None = None
    duration_sec: int | None = None
    recovered: bool | None = None
    recovery_time_sec: float | None = None


class SREMetrics(BaseModel):
    sli: SLI = Field(default_factory=SLI)
    slo: SLO = Field(default_factory=SLO)
    error_budget: ErrorBudget = Field(default_factory=ErrorBudget)
    chaos: ChaosObservation = Field(default_factory=ChaosObservation)


class AgentState(BaseModel):
    job_id: str
    request_id: str | None = None
    repository_url: str
    branch: str | None = None
    requested_commit_sha: str | None = None
    chaos_mode: str | None = None
    deployment_profile: str | None = None
    validation_yaml: str | None = Field(default=None, max_length=65536)

    _validation_yaml_text = field_validator('validation_yaml')(configuration_text)
    target_users: int | None = None
    resolved_commit_sha: str | None = None
    validation_plan: dict[str, Any] = Field(default_factory=dict)
    preflight_report: RepositoryPreflightReport | None = None
    execution_result: SandboxResult | None = None
    judge_report: dict[str, Any] = Field(default_factory=dict)
    critic_feedback: dict[str, Any] = Field(default_factory=dict)
    refiner_report: dict[str, Any] = Field(default_factory=dict)
    metrics: dict[str, Any] = Field(default_factory=dict)
    # Refiner가 고칠 파일의 현재 내용. evidence에만 쓰고 백엔드 result 이벤트나 SQLite에는
    # 넣지 않는다. 소스 전문이 응답 페이로드에 실려 나가면 안 된다.
    source_files: dict[str, str] = Field(default_factory=dict)
    sre_metrics: SREMetrics = Field(default_factory=SREMetrics)
    error_count: int = 0
    # 재검증 라운드별 기록. Refiner diff를 적용해 다시 돌린 결과를 남긴다.
    refine_rounds: list[dict[str, Any]] = Field(default_factory=list)
    status: JobStatus = JobStatus.queued
    events: list[str] = Field(default_factory=list)
    # 검증마다 생성하는 사람용 PDF 추천 리포트 경로. 메일 첨부 등에서 서버가 읽는다.
    report_pdf_path: str | None = None


class RepositoryValidationResponse(BaseModel):
    request_id: str | None = None
    job_id: str
    status: JobStatus
    repository_url: str
    branch: str | None = None
    commit_sha: str | None = None
    validation_plan: dict[str, Any]
    preflight_report: RepositoryPreflightReport | None
    execution_result: SandboxResult | None
    judge_report: dict[str, Any]
    critic_feedback: dict[str, Any]
    refiner_report: dict[str, Any]
    metrics: dict[str, Any]
    sre_metrics: SREMetrics = Field(default_factory=SREMetrics)
    configuration_candidates: list[dict[str, Any]] = Field(default_factory=list)
    events: list[str]
    report_pdf_path: str | None = None


class JobResponse(RepositoryValidationResponse):
    error_count: int
