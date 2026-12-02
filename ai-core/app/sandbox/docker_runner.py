import json
import hashlib
import shlex
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import docker
from docker.errors import DockerException

from app.config import get_settings
from app.models import SandboxResult

# The sandbox must answer before urlopen gives up. Keep this much of the HTTP
# timeout for serialising and sending the response.
SANDBOX_RESPONSE_MARGIN_SECONDS = 30
# The sandbox rejects shorter deadlines (deadlineSeconds ge=60).
SANDBOX_MIN_DEADLINE_SECONDS = 60


class SandboxRunner:
    def __init__(self) -> None:
        self.settings = get_settings()

    def run_repository(
        self,
        repository_url: str,
        branch: str | None = None,
        commit_sha: str | None = None,
        patch_diff: str | None = None,
        chaos_mode: str | None = None,
        deployment_profile: str | None = None,
        request_id: str | None = None,
        target_users: int | None = None,
        repository_patches: dict[str, dict[str, str]] | None = None,
        repository_commits: dict[str, str] | None = None,
        validation_yaml: str | None = None,
    ) -> SandboxResult:
        """Clone and smoke-test an existing repository.

        When SANDBOX_BASE_URL is configured, delegate to the external sandbox HTTP service.
        Otherwise, fall back to the local Docker SDK sandbox.

        patch_diff가 있으면 clone 직후 적용한다. 재검증 라운드에서 Refiner가 만든
        누적 diff를 넣는 경로이며, 사용자 레포에는 절대 push하지 않는다.
        """
        if self.settings.sandbox_base_url:
            return self._run_repository_via_http(
                repository_url, branch, commit_sha, patch_diff, chaos_mode, deployment_profile, request_id,
                target_users, repository_patches, repository_commits,
                validation_yaml,
            )
        if validation_yaml is not None:
            return SandboxResult(exit_code=None,
                stderr='Uploaded validation configuration requires the external Sandbox HTTP service.',
                infra_error='sandbox_configuration_unsupported')
        if repository_patches or repository_commits:
            raise RuntimeError('Multi-repository patches require the external Sandbox HTTP service.')
        if validation_yaml:
            raise RuntimeError("validation_yaml requires the external sandbox service")
        if not self.settings.local_sandbox_enabled:
            # layer-1 기능이 layer-2 샌박으로 이관됐다. 로컬 Docker 경로는 기본 비활성화이며
            # SANDBOX_BASE_URL 없이 조용히 로컬로 떨어지지 않게 명시적으로 막는다.
            raise RuntimeError(
                "Local Docker sandbox is disabled (local_sandbox_enabled=false). "
                "Set SANDBOX_BASE_URL to use the layer-2 sandbox service, or enable "
                "local_sandbox_enabled for the offline Docker fallback."
            )
        return self._run_repository_via_local_docker(repository_url, branch, commit_sha, patch_diff)

    def _run_repository_via_http(
        self,
        repository_url: str,
        branch: str | None = None,
        commit_sha: str | None = None,
        patch_diff: str | None = None,
        chaos_mode: str | None = None,
        deployment_profile: str | None = None,
        request_id: str | None = None,
        target_users: int | None = None,
        repository_patches: dict[str, dict[str, str]] | None = None,
        repository_commits: dict[str, str] | None = None,
        validation_yaml: str | None = None,
    ) -> SandboxResult:
        started_at = time.monotonic()
        endpoint = _join_url(self.settings.sandbox_base_url or "", self.settings.sandbox_repository_path)
        payload = {
            # Server-facing schema.
            "repositoryUrl": repository_url,
            "branch": branch,
            "commitSha": commit_sha,
            # Snake-case aliases for sandbox implementations that follow the AI Core API style.
            "repository_url": repository_url,
            "commit_sha": commit_sha,
        }
        if patch_diff:
            payload["patchDiff"] = patch_diff
            payload["patch_diff"] = patch_diff
        if repository_patches:
            payload['repositoryPatches'] = repository_patches
        if repository_commits:
            payload['repositoryCommits'] = repository_commits
        if chaos_mode:
            payload["chaosMode"] = chaos_mode
        if deployment_profile:
            payload["deploymentProfile"] = deployment_profile
        if validation_yaml is not None:
            from app.repository.validation_configuration import configuration_text
            payload['validationYaml'] = configuration_text(validation_yaml)
        if request_id:
            payload["requestId"] = request_id
        if target_users:
            payload["targetUsers"] = target_users
        preparation_timeout = getattr(self.settings, 'sandbox_preparation_timeout_seconds', None)
        if preparation_timeout is not None:
            payload['preparationTimeoutSeconds'] = preparation_timeout
        preparation_retries = getattr(self.settings, 'sandbox_preparation_max_retries', 0)
        if preparation_retries:
            payload['maxPreparationRetries'] = preparation_retries
        if getattr(self.settings, 'sandbox_retry_downloads', False):
            payload['retryDownloads'] = True
        phase_timeouts = getattr(self.settings, 'sandbox_phase_timeouts', {})
        if phase_timeouts:
            payload['phaseTimeouts'] = phase_timeouts
        # Tell the sandbox how long we will wait, so it skips what cannot finish
        # instead of running on after we have given up (and holding its lock).
        payload["deadlineSeconds"] = max(
            SANDBOX_MIN_DEADLINE_SECONDS,
            int(self.settings.sandbox_http_timeout_seconds) - SANDBOX_RESPONSE_MARGIN_SECONDS,
        )
        request = Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        if validation_yaml is not None:
            request.add_header('X-Validation-Config-Sha256', hashlib.sha256(payload['validationYaml'].encode('utf-8')).hexdigest())
        waited = 0
        while True:
            try:
                return self._post_to_sandbox(request, endpoint, started_at)
            except HTTPError as exc:
                if exc.code != 409:
                    raise
                if waited >= self.settings.sandbox_busy_max_wait_seconds:
                    return SandboxResult(
                        exit_code=None,
                        stderr=f"Sandbox stayed busy with another request for {waited}s: {endpoint}",
                        infra_error="sandbox_busy",
                        duration_ms=_duration_ms(started_at),
                    )
                interval = self.settings.sandbox_busy_retry_interval_seconds
                time.sleep(interval)
                waited += interval

    def _post_to_sandbox(self, request: Request, endpoint: str, started_at: float) -> SandboxResult:
        """Send one request. A 409 is raised to the caller, which waits and retries."""
        try:
            with urlopen(request, timeout=self.settings.sandbox_http_timeout_seconds) as response:
                body = response.read().decode("utf-8", errors="replace")
                result = _sandbox_result_from_response(body, started_at)
                expected = request.get_header('X-validation-config-sha256')
                actual = result.source.get('configuration_input', {})
                if expected and not result.infra_error and (not isinstance(actual, dict) or actual.get('uploaded_sha256') != expected):
                    return SandboxResult(exit_code=None,
                        stderr='Sandbox did not confirm that the uploaded validation.yaml was applied. Check the Sandbox deployment version.',
                        infra_error='uploaded_configuration_not_applied', duration_ms=_duration_ms(started_at))
                return result
        except HTTPError as exc:
            if exc.code == 409:
                raise
            body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            if exc.code == 422 and request.get_header('X-validation-config-sha256'):
                try:
                    detail = json.loads(body).get('detail', [])
                    messages = [item.get('msg', 'Invalid configuration') for item in detail if isinstance(item, dict)] if isinstance(detail, list) else [str(detail)]
                except (ValueError, AttributeError):
                    messages = ['Uploaded configuration was rejected.']
                return SandboxResult(exit_code=None, stderr='Invalid uploaded validation.yaml: ' + '; '.join(messages)[:1500],
                    infra_error='uploaded_configuration_invalid', duration_ms=_duration_ms(started_at))
            return SandboxResult(
                exit_code=None,
                stderr=f"Sandbox HTTP error {exc.code} from {endpoint}: {body or exc.reason}",
                infra_error="sandbox_http_error",
                duration_ms=_duration_ms(started_at),
            )
        except URLError as exc:
            return SandboxResult(
                exit_code=None,
                stderr=f"Sandbox connection error from {endpoint}: {exc.reason}",
                infra_error="sandbox_unreachable",
                duration_ms=_duration_ms(started_at),
            )
        except TimeoutError:
            return SandboxResult(
                exit_code=None,
                stderr=f"Sandbox HTTP request timed out after {self.settings.sandbox_http_timeout_seconds}s: {endpoint}",
                infra_error="sandbox_request_timeout",
                timed_out=True,
                duration_ms=_duration_ms(started_at),
            )

    def _run_repository_via_local_docker(
        self,
        repository_url: str,
        branch: str | None = None,
        commit_sha: str | None = None,
        patch_diff: str | None = None,
    ) -> SandboxResult:
        started_at = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="codereferee-repo-") as tmp:
            workdir = Path(tmp)
            patch_path = ""
            if patch_diff:
                # 컨테이너에는 /workspace가 read-only로 마운트되므로 여기서 미리 써둔다.
                (workdir / PATCH_FILENAME).write_text(patch_diff, encoding="utf-8")
                patch_path = PATCH_CONTAINER_PATH
            script_path = workdir / "validate_repository.sh"
            script_path.write_text(
                _repository_validation_script(repository_url, branch, commit_sha, patch_path), encoding="utf-8"
            )

            try:
                client = docker.from_env()
                container = client.containers.run(
                    image=self.settings.sandbox_image,
                    command=["sh", "/workspace/validate_repository.sh"],
                    detach=True,
                    network_disabled=False,
                    mem_limit=self.settings.sandbox_memory_limit,
                    nano_cpus=self.settings.sandbox_nano_cpus,
                    pids_limit=self.settings.sandbox_pids_limit,
                    read_only=False,
                    volumes={str(workdir): {"bind": "/workspace", "mode": "ro"}},
                    working_dir="/workspace",
                )
                try:
                    wait_result = container.wait(timeout=self.settings.sandbox_timeout_seconds)
                    exit_code = int(wait_result.get("StatusCode", 1))
                    timed_out = False
                except Exception:
                    container.kill()
                    exit_code = None
                    timed_out = True

                logs = container.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")
                container.remove(force=True)
                report, clean_logs = _extract_sandbox_report(logs)
                return SandboxResult(
                    exit_code=exit_code,
                    stdout=clean_logs if exit_code == 0 else "",
                    stderr="" if exit_code == 0 else clean_logs,
                    timed_out=timed_out,
                    duration_ms=_duration_ms(started_at),
                    sandbox_report=report,
                )
            except DockerException as exc:
                return SandboxResult(
                    exit_code=None,
                    stderr=f"Docker repository sandbox error: {exc}",
                    infra_error="docker_daemon_unreachable",
                    duration_ms=_duration_ms(started_at),
                )


def _sandbox_result_from_response(body: str, started_at: float) -> SandboxResult:
    try:
        data = json.loads(body) if body else {}
    except json.JSONDecodeError:
        return SandboxResult(exit_code=0, stdout=body, duration_ms=_duration_ms(started_at))

    exit_code = data.get("exit_code", data.get("exitCode"))
    timed_out = bool(data.get("timed_out", data.get("timedOut", False)))
    duration_ms = int(data.get("duration_ms", data.get("durationMillis", _duration_ms(started_at))) or 0)
    stdout = str(data.get("stdout", data.get("log", "")) or "")
    stderr = str(data.get("stderr", data.get("errorMessage", "")) or "")
    server_started = bool(data.get("server_started", data.get("serverStarted", False)))
    server_url = data.get("server_url", data.get("serverUrl"))
    http_status = data.get("http_status", data.get("httpStatus"))
    browser_loaded = bool(data.get("browser_loaded", data.get("browserLoaded", False)))
    page_title = data.get("page_title", data.get("pageTitle"))
    run_command = data.get("run_command", data.get("runCommand"))
    service_check_attempted = _explicit_bool(data, "service_check_attempted", "serviceCheckAttempted")
    browser_check_attempted = _explicit_bool(data, "browser_check_attempted", "browserCheckAttempted")
    observation_status = data.get("observation_status", data.get("observationStatus"))
    reported_infra_error = data.get("infra_error", data.get("infraError"))
    schema_version = data.get("schema_version", data.get("schemaVersion"))
    probe_transport = data.get("probe_transport", data.get("probeTransport"))

    if "isExecutable" in data and exit_code is None:
        exit_code = 0 if data.get("isExecutable") else 1
    if "executable" in data and exit_code is None:
        exit_code = 0 if data.get("executable") else 1

    if exit_code is None and not stderr:
        exit_code = 0

    return SandboxResult(
        exit_code=exit_code,
        stdout=stdout if exit_code == 0 else stdout,
        stderr=stderr,
        timed_out=timed_out,
        duration_ms=duration_ms,
        server_started=server_started,
        server_url=str(server_url) if server_url else None,
        http_status=int(http_status) if http_status is not None else None,
        browser_loaded=browser_loaded,
        page_title=str(page_title) if page_title else None,
        run_command=run_command if isinstance(run_command, list) else None,
        service_check_attempted=(
            service_check_attempted
            if service_check_attempted is not None
            else _infer_service_check_attempted(server_started, server_url, http_status, run_command)
        ),
        browser_check_attempted=(
            browser_check_attempted
            if browser_check_attempted is not None
            else _infer_browser_check_attempted(browser_loaded, page_title, http_status, server_started, server_url, run_command)
        ),
        schema_version=str(schema_version) if schema_version else None,
        probe_transport=str(probe_transport) if probe_transport else None,
        baseline=_json_object(data.get("baseline")),
        metrics=_json_object(data.get("metrics")),
        chaos_observation=_json_object(data.get("chaos_observation", data.get("chaosObservation"))),
        source=_json_object(data.get("source")),
        sandbox_report=_json_object(data.get("sandbox_report", data.get("sandboxReport"))),
        observation_status=str(observation_status) if observation_status else None,
        stopped_at=str(data["stoppedAt"]) if data.get("stoppedAt") else None,
        infra_error=(
            str(reported_infra_error)
            if reported_infra_error
            else _infra_error_from_observation(observation_status)
        ),
    )


# 스크립트 본문은 f-string이 아니다. 셸의 중괄호를 그대로 쓰기 위함이며,
# 저장소 URL 등 동적 값은 앞쪽 헤더에서 셸 변수로만 주입한다.
_VALIDATION_BODY = """
STACK="unknown"
# 레포가 검증 방법을 선언했는가. 선언이 없으면 테스트 명령을 우리가 추측한 것이고,
# 추측이 틀려서 난 실패를 레포 탓으로 돌리면 안 된다. 판정이 이 값을 본다.
DECLARED="false"
DECLARED_TEST=""
DECLARED_TEST_DEPS=""
OUTCOME="error"
FAILED_STEP="none"
EXIT_CODE=1
STEPS=""
TEST_REPORT="null"

now_ms() { date +%s%3N 2>/dev/null || echo 0; }

# trap으로 걸어두면 중간에 exit해도 구조화 결과가 반드시 마지막 줄에 남는다.
emit_result() {
  printf '\n[CodeReferee:RESULT] {"schema_version":"sandbox-result.v1","detected_stack":"%s","outcome":"%s","failed_step":"%s","exit_code":%s,"verification_declared":%s,"test_report":%s,"steps":[%s]}\n' \
    "$STACK" "$OUTCOME" "$FAILED_STEP" "$EXIT_CODE" "$DECLARED" "$TEST_REPORT" "$STEPS"
}
trap emit_result EXIT

run_step() {
  _name=$1
  shift
  _start=$(now_ms)
  "$@"
  _rc=$?
  _dur=$(( $(now_ms) - _start ))
  if [ -n "$STEPS" ]; then STEPS="$STEPS,"; fi
  STEPS="$STEPS$(printf '{"name":"%s","exit_code":%s,"duration_ms":%s}' "$_name" "$_rc" "$_dur")"
  if [ "$_rc" -ne 0 ]; then
    FAILED_STEP="$_name"
    EXIT_CODE="$_rc"
    OUTCOME="failure"
    exit "$_rc"
  fi
}

prepare_sandbox() {
  command -v git >/dev/null 2>&1 && return 0
  # DEBIAN_FRONTEND 없이 apt를 돌리면 debconf 경고가 stderr를 채워
  # 실제 실패 원인이 evidence에 묻힌다.
  export DEBIAN_FRONTEND=noninteractive
  apt-get update >/dev/null || return $?
  apt-get install -y --no-install-recommends git ca-certificates >/dev/null || return $?
  rm -rf /var/lib/apt/lists/*
}

clone_repository() {
  git clone --depth 1 $BRANCH_CLAUSE "$REPO_URL" /tmp/repository || return $?
  cd /tmp/repository || return $?
  [ -n "$COMMIT_SHA" ] || { fetch_release_tags; return 0; }
  # --depth 1 클론에는 해당 커밋이 없을 수 있어 먼저 받아둔다.
  git fetch --depth 1 origin "$COMMIT_SHA" >/dev/null 2>&1 || true
  git checkout "$COMMIT_SHA" || return $?
  fetch_release_tags
}

fetch_release_tags() {
  # 얕은 clone에는 태그가 없어 setuptools-scm·hatch-vcs가 버전을 0.1.dev1로 계산한다.
  # python-attrs/attrs의 버전 테스트가 그래서 깨졌다. 이 커밋에 붙은 태그만 받는다.
  _head=$(git rev-parse HEAD)
  git ls-remote --tags origin 2>/dev/null | while read -r _sha _ref; do
    [ "$_sha" = "$_head" ] || continue
    _tag=${_ref#refs/tags/}
    _tag=${_tag%"^{}"}
    git fetch --depth 1 origin "+refs/tags/$_tag:refs/tags/$_tag" >/dev/null 2>&1 || true
  done
  return 0
}

apply_patch() {
  [ -n "$PATCH_FILE" ] || return 0
  [ -f "$PATCH_FILE" ] || { echo "Patch file not found: $PATCH_FILE"; return 88; }
  # 적용 불가능한 diff는 빌드 전에 걸러낸다. 검증 시간의 대부분이 smoke 단계라
  # 여기서 막으면 가장 비싼 구간을 통째로 건너뛴다.
  git apply --check "$PATCH_FILE" || return $?
  git apply "$PATCH_FILE"
  echo "[CodeReferee] patch applied"
}

detect_stack() {
  if [ -f pyproject.toml ] || [ -f setup.py ] || [ -f requirements.txt ]; then STACK="python"
  elif [ -f build.gradle ] || [ -f settings.gradle ] || [ -f gradlew ]; then STACK="gradle"
  elif [ -f pom.xml ] || [ -f mvnw ]; then STACK="maven"
  elif [ -f package.json ]; then STACK="node"
  else
    echo "No supported project manifest found"
    return 86
  fi
  echo "detected_stack=$STACK"
}

read_declaration() {
  # Kubernetes 샌드박스가 이미 이 파일로 배포 프로필을 고른다. 1층도 같은 파일을 읽으면
  # 두 층의 입력이 하나가 된다. 단순한 key: value만 읽는다. PyYAML을 이미지에 넣지 않는다.
  [ -f .codereferee/validation.yaml ] || return 0
  DECLARED_TEST=$(sed -n 's/^test:[[:space:]]*//p' .codereferee/validation.yaml | head -1 | tr -d '\\042\\047')
  DECLARED_TEST_DEPS=$(sed -n 's/^testDependencies:[[:space:]]*//p' .codereferee/validation.yaml | head -1 | tr -d '\\042\\047')
  if [ -n "$DECLARED_TEST" ]; then
    DECLARED="true"
    echo "declared_test=$DECLARED_TEST"
  fi
  return 0
}

install_conventional_test_dependencies() {
  # 선언이 없으면 흔한 자리에서 처음 찾은 하나만 설치한다. 정상 레포 30개 중 14개가 테스트 전용
  # 의존성이 없어 판정 불가였다. 추측한 자리이므로 실패해도 단계를 실패시키지 않는다.
  for _f in requirements/tests.txt requirements/test.txt requirements-test.txt requirements-tests.txt \
            test-requirements.txt tests/requirements.txt requirements-dev.txt requirements/dev.txt; do
    if [ -f "$_f" ]; then
      echo "test_dependencies=$_f"
      python -m pip install --disable-pip-version-check --break-system-packages -r "$_f" >/dev/null \
        || echo "test dependencies from $_f could not be installed"
      return 0
    fi
  done
  [ -f pyproject.toml ] || return 0
  _reqs=$(mktemp)
  python - > "$_reqs" <<'PY' || return 0
import tomllib
try:
    with open("pyproject.toml", "rb") as handle:
        data = tomllib.load(handle)
except Exception:
    raise SystemExit(0)
names = ("tests", "test", "testing", "dev")
groups = data.get("dependency-groups") or {}

def expand(name, seen):
    found = []
    for item in groups.get(name) or []:
        if isinstance(item, str):
            found.append(item)
        elif isinstance(item, dict) and item.get("include-group") not in seen:
            found.extend(expand(item["include-group"], seen | {name}))
    return found

extras = (data.get("project") or {}).get("optional-dependencies") or {}
for name in names:
    if name in groups:
        print("group " + name)
        print(chr(10).join(expand(name, set())))
        break
else:
    for name in names:
        if name in extras:
            print("extra " + name)
            break
PY
  _kind=$(head -1 "$_reqs")
  case "$_kind" in
    "group "*)
      echo "test_dependencies=dependency-groups.${_kind#group }"
      tail -n +2 "$_reqs" > "$_reqs.txt"
      python -m pip install --disable-pip-version-check --break-system-packages -r "$_reqs.txt" >/dev/null \
        || echo "test dependencies from dependency-groups.${_kind#group } could not be installed"
      ;;
    "extra "*)
      echo "test_dependencies=optional-dependencies.${_kind#extra }"
      python -m pip install --disable-pip-version-check --break-system-packages ".[${_kind#extra }]" >/dev/null \
        || echo "test dependencies from optional-dependencies.${_kind#extra } could not be installed"
      ;;
  esac
  return 0
}

install_dependencies() {
  case "$STACK" in
    python)
      # requirements.txt만 보면 pyproject.toml 레포에는 아무것도 설치되지 않는다. 그러면 pytest가
      # 패키지를 import하지 못해 수집 단계에서 깨지고, 멀쩡한 레포가 test_failure로 나간다.
      if [ -f requirements.txt ]; then
        python -m pip install --disable-pip-version-check --break-system-packages -r requirements.txt >/dev/null || return $?
      fi
      if [ -f pyproject.toml ] || [ -f setup.py ]; then
        python -m pip install --disable-pip-version-check --break-system-packages . >/dev/null || return $?
      fi
      # 테스트 전용 의존성은 선언된 자리가 프로젝트마다 달라 자동으로 알 수 없다.
      # 레포가 알려주면 그대로 설치한다.
      if [ -n "$DECLARED_TEST_DEPS" ] && [ -f "$DECLARED_TEST_DEPS" ]; then
        python -m pip install --disable-pip-version-check --break-system-packages -r "$DECLARED_TEST_DEPS" >/dev/null || return $?
      else
        install_conventional_test_dependencies
      fi
      ;;
    node)
      command -v npm >/dev/null 2>&1 || { echo "Node toolchain is not available in the sandbox image"; return 87; }
      if [ -f package-lock.json ]; then npm ci; else npm install; fi
      ;;
    *)
      # gradle/maven은 의존성 해결이 test 단계에 포함된다.
      return 0
      ;;
  esac
}

compile_sources() {
  # 문법 오류를 테스트 실패와 다른 단계로 남긴다. 같은 smoke 안에 있으면 판정이 로그에서
  # SyntaxError를 찾아야 했다. 선언이 있으면 선언된 명령만 돌린다는 약속이라 건너뛴다.
  [ "$STACK" = "python" ] && [ -z "$DECLARED_TEST" ] || return 0
  # 테스트 데이터와 템플릿은 일부러 Python이 아닌 파일을 .py로 둔다(psf/black의 tests/data,
  # cookiecutter의 {{ }} 경로). 테스트 코드의 문법 오류는 pytest 수집에서 드러난다.
  python -m compileall -q -x '(^|/)(tests?|testing)/|[{][{]' .
}

summarize_test_reports() {
  # Maven(surefire)과 Gradle은 같은 JUnit XML을 남긴다. 종료 코드만으로는 "테스트가 0건"과
  # "테스트는 통과했는데 다른 모듈 빌드가 깨짐"(google/gson)을 가를 수 없다.
  TEST_REPORT=$(python3 - 2>/dev/null <<'PY'
import glob, json
import xml.etree.ElementTree as ET
files = [f for f in glob.glob("**/TEST-*.xml", recursive=True) if "surefire-reports" in f or "test-results" in f]
tests = failed = 0
for path in files:
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        continue
    for suite in ([root] if root.tag == "testsuite" else root.iter("testsuite")):
        tests += int(suite.get("tests") or 0)
        failed += int(suite.get("failures") or 0) + int(suite.get("errors") or 0)
print(json.dumps({"files": len(files), "tests": tests, "failed": failed}, separators=(",", ":")))
PY
  )
  [ -n "$TEST_REPORT" ] || TEST_REPORT="null"
}

finish_jvm_tests() {
  _build_rc=$1
  summarize_test_reports
  [ "$_build_rc" -eq 0 ] || return "$_build_rc"
  case "$TEST_REPORT" in
    *'"tests":0,'*) echo "No tests to verify: the build ran no tests"; return 89 ;;
  esac
  return 0
}

run_smoke_test() {
  # 선언이 있으면 추측하지 않는다. 멀티모듈 순서나 브라우저 제외처럼 우리가 알 수 없는
  # 것을 레포가 알려줄 수 있는 유일한 자리다.
  if [ -n "$DECLARED_TEST" ]; then
    sh -c "$DECLARED_TEST"
    return $?
  fi
  case "$STACK" in
    python)
      # 컴파일이 되는 것과 동작이 검증된 것은 다르다. 테스트가 없으면 통과로 끝내지 않는다.
      # 테스트 위치는 pytest가 레포 설정까지 읽어 찾는다. tqdm처럼 패키지 안에 두는 레포가 있다.
      python -m pip install --disable-pip-version-check --break-system-packages pytest >/dev/null || return $?
      python -m pytest -q
      _pytest_rc=$?
      # pytest의 5는 "모은 테스트가 없음"이다. tests 디렉터리만 있고 테스트가 없는 경우라 89와 같다.
      [ "$_pytest_rc" -eq 5 ] || return "$_pytest_rc"
      # pytest 기본 규칙(test_*.py)은 unittest 형식의 tests/test.py를 못 모은다(micheles/decorator).
      # unittest도 아무것도 돌리지 못하면 5로 끝낸다.
      for _dir in tests test; do
        [ -d "$_dir" ] || continue
        echo "pytest collected none; trying unittest in $_dir"
        python -m unittest discover -s "$_dir" -p 'test*.py'
        _unittest_rc=$?
        [ "$_unittest_rc" -eq 5 ] || return "$_unittest_rc"
      done
      echo "No tests to verify: pytest collected none"
      return 89
      ;;
    gradle)
      [ -x ./gradlew ] || { echo "Repository has no Gradle wrapper (./gradlew)"; return 87; }
      ./gradlew test --no-daemon
      finish_jvm_tests $?
      ;;
    maven)
      if [ -x ./mvnw ]; then ./mvnw -B test
      elif command -v mvn >/dev/null 2>&1; then mvn -B test
      else echo "No Maven wrapper and no system mvn"; return 87; fi
      finish_jvm_tests $?
      ;;
    node)
      # --if-present는 test 스크립트가 없으면 아무것도 하지 않고 성공으로 끝낸다.
      # 테스트가 하나도 없는 레포가 합격으로 나오므로 먼저 존재를 확인한다.
      node -e 'const s=(require("./package.json").scripts||{});process.exit(s.test?0:1)' \
        || { echo "package.json has no test script to verify"; return 89; }
      # test가 브라우저 테스트와 lint까지 잇는 레포가 있다(debug-js/debug). Node 전용 테스트를
      # 따로 이름 붙여 두었으면 그것이 샌드박스에서 검증할 수 있는 범위다.
      if node -e 'process.exit((require("./package.json").scripts||{})["test:node"]?0:1)'; then
        npm run test:node
      else
        npm test
      fi
      ;;
  esac
}

echo "[CodeReferee] preparing sandbox"
run_step prepare prepare_sandbox
echo "[CodeReferee] cloning repository"
run_step clone clone_repository
echo "[CodeReferee] applying patch if present"
run_step patch apply_patch
echo "[CodeReferee] detecting project stack"
run_step detect detect_stack
echo "[CodeReferee] reading validation declaration"
run_step declaration read_declaration
echo "[CodeReferee] compiling sources"
run_step compile compile_sources
echo "[CodeReferee] installing dependencies"
run_step dependencies install_dependencies
echo "[CodeReferee] running smoke validation"
run_step smoke run_smoke_test

OUTCOME="success"
FAILED_STEP="none"
EXIT_CODE=0
echo "[CodeReferee] repository smoke validation completed"
exit 0
"""


# 스크립트가 쓰는 종료 코드. 사용자 레포의 결함과 "검증할 것이 없음"을 구분한다.
NO_MANIFEST_EXIT_CODE = 86
UNSUPPORTED_STACK_EXIT_CODE = 87
PATCH_MISSING_EXIT_CODE = 88
NOTHING_TO_VERIFY_EXIT_CODE = 89

PATCH_FILENAME = "repository.patch"
PATCH_CONTAINER_PATH = f"/workspace/{PATCH_FILENAME}"


def _repository_validation_script(
    repository_url: str,
    branch: str | None,
    commit_sha: str | None,
    patch_file: str = "",
) -> str:
    branch_clause = f"--branch {branch}" if branch else ""
    header = (
        "#!/bin/sh\n"
        # set -e는 쓰지 않는다. 각 단계의 exit code를 기록해야 하므로
        # run_step이 직접 반환값을 받아 처리한다.
        "set -u\n"
        f"REPO_URL={shlex.quote(repository_url)}\n"
        f"BRANCH_CLAUSE={shlex.quote(branch_clause)}\n"
        f"COMMIT_SHA={shlex.quote(commit_sha or '')}\n"
        f"PATCH_FILE={shlex.quote(patch_file)}\n"
    )
    return header + _VALIDATION_BODY


RESULT_SENTINEL = "[CodeReferee:RESULT] "


def _extract_sandbox_report(logs: str) -> tuple[dict[str, Any], str]:
    """구조화 결과 줄을 분리해 돌려주고, 로그 본문에서는 제거한다.

    Judge는 이 구조화 결과로 판정하고 로그 전문은 보지 않는 것이 계약이다.
    """
    report: dict[str, Any] = {}
    kept: list[str] = []
    for line in logs.splitlines():
        if line.startswith(RESULT_SENTINEL):
            try:
                parsed = json.loads(line[len(RESULT_SENTINEL) :])
            except json.JSONDecodeError:
                kept.append(line)
                continue
            if isinstance(parsed, dict):
                report = parsed
        else:
            kept.append(line)
    return report, "\n".join(kept).strip()


def _join_url(base_url: str, path: str) -> str:
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"


def _explicit_bool(data: dict, snake_key: str, camel_key: str) -> bool | None:
    if snake_key in data:
        return bool(data[snake_key])
    if camel_key in data:
        return bool(data[camel_key])
    return None


def _infer_service_check_attempted(
    server_started: bool, server_url: object, http_status: object, run_command: object
) -> bool:
    return bool(server_started or server_url or http_status is not None or run_command)


def _infer_browser_check_attempted(
    browser_loaded: bool,
    page_title: object,
    http_status: object,
    server_started: bool,
    server_url: object,
    run_command: object,
) -> bool:
    return bool(
        browser_loaded
        or page_title
        or (http_status is not None and _infer_service_check_attempted(server_started, server_url, http_status, run_command))
    )


OBSERVED = "observed"
INFRASTRUCTURE_ERROR = "infrastructure_error"


def _infra_error_from_observation(observation_status: object) -> str | None:
    """Sandbox가 "관측 불가"라고 밝히면 기존 infra_error 흐름으로 넘긴다.

    2026-09 Sandbox 팀과의 합의:
    - observed             → exitCode로 판정 (0=복구 성공, 1=복구 실패). timedOut이 함께 와도 FAILED다.
    - infrastructure_error → exitCode는 null이고 판정 자체가 불가능하다. ERROR로 간다.

    timedOut만으로 판단하지 않는 것이 핵심이다. 같은 timedOut이라도
    observed면 복구 관측 시간 초과(코드 결함), infrastructure_error면 Sandbox 실행 실패다.
    """
    if observation_status == INFRASTRUCTURE_ERROR:
        return "sandbox_observation_unavailable"
    return None


def _json_object(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _duration_ms(started_at: float) -> int:
    return int((time.monotonic() - started_at) * 1000)


sandbox_runner = SandboxRunner()
