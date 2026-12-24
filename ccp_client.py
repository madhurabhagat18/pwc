import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlparse

import requests
from dotenv import load_dotenv


class CcpApiError(RuntimeError):
    pass


class CcpJobTimeout(CcpApiError):
    def __init__(self, job_id, timeout):
        self.job_id = str(job_id)
        self.timeout = timeout
        super().__init__(
            f"Timed out waiting for CCP job {self.job_id} after {timeout:g} seconds"
        )


class CcpJobFailed(CcpApiError):
    def __init__(self, job_id, status, detail=""):
        self.job_id = str(job_id)
        self.status = status
        message = f"CCP job ended with status {status} (job {self.job_id})"
        if detail:
            message = f"{message}: {detail}"
        super().__init__(message)


@dataclass(frozen=True)
class CcpSettings:
    jobs_url: str
    client_id: str = ""
    client_secret: str = field(default="", repr=False)
    token_url: str = ""
    status_url: str = ""
    result_url: str = ""
    auth_mode: str = "headers"
    client_id_header: str = "X-Client-Id"
    client_secret_header: str = "X-Client-Secret"
    file_field: str = "file"
    poll_interval: float = 2
    timeout: float = 120

    @classmethod
    def from_env(cls):
        load_dotenv(Path(__file__).resolve().with_name(".env"), override=True)
        return cls(
            jobs_url=os.getenv("CCP_JOBS_URL", "").strip(),
            client_id=os.getenv("CCP_CLIENT_ID", "").strip(),
            client_secret=os.getenv("CCP_CLIENT_SECRET", ""),
            token_url=os.getenv("CCP_TOKEN_URL", "").strip(),
            status_url=os.getenv("CCP_STATUS_URL", "").strip(),
            result_url=os.getenv("CCP_RESULT_URL", "").strip(),
            auth_mode=os.getenv("CCP_AUTH_MODE", "headers").strip().lower(),
            client_id_header=os.getenv("CCP_CLIENT_ID_HEADER", "X-Client-Id").strip(),
            client_secret_header=os.getenv(
                "CCP_CLIENT_SECRET_HEADER", "X-Client-Secret"
            ).strip(),
            file_field=os.getenv("CCP_FILE_FIELD", "file").strip(),
            poll_interval=float(os.getenv("CCP_POLL_INTERVAL_SECONDS", "2")),
            timeout=float(os.getenv("CCP_TIMEOUT_SECONDS", "120")),
        )


class CcpClient:
    SUCCESS_STATES = {"SUCCESS", "SUCCEEDED", "COMPLETED", "DONE"}
    FAILURE_STATES = {"FAILED", "ERROR", "CANCELLED"}

    def __init__(self, settings: CcpSettings, session=None):
        self.settings = settings
        self.session = session or requests.Session()

    def _request_json(self, method, url, headers=None, auth=None, **kwargs):
        try:
            response = self.session.request(
                method,
                url,
                headers=headers,
                auth=auth,
                timeout=self.settings.timeout,
                **kwargs,
            )
        except requests.RequestException as exc:
            raise CcpApiError(f"CCP request failed ({type(exc).__name__})") from None

        if not 200 <= response.status_code < 300:
            raise CcpApiError(f"CCP returned HTTP {response.status_code}")
        location = response.headers.get("Location")
        if response.status_code in {202, 204} and not response.content:
            return {"_ccp_location": location} if location else {}
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError):
            raise CcpApiError("CCP returned an invalid JSON response") from None
        if not isinstance(payload, dict):
            raise CcpApiError("CCP response must be a JSON object")
        return payload

    def _auth(self):
        settings = self.settings
        if settings.token_url:
            if not settings.client_id or not settings.client_secret:
                raise CcpApiError(
                    "Set CCP_CLIENT_ID and CCP_CLIENT_SECRET to use CCP_TOKEN_URL"
                )
            token_response = self._request_json(
                "POST",
                settings.token_url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": settings.client_id,
                    "client_secret": settings.client_secret,
                },
            )
            token = token_response.get("access_token")
            if not isinstance(token, str) or not token:
                raise CcpApiError("CCP token response did not contain an access_token")
            return {"Authorization": f"Bearer {token}"}, None

        if settings.auth_mode == "none":
            return {}, None
        if not settings.client_id or not settings.client_secret:
            raise CcpApiError(
                "Configure CCP_CLIENT_ID and CCP_CLIENT_SECRET, or set CCP_AUTH_MODE=none"
            )
        if settings.auth_mode == "basic":
            return {}, (settings.client_id, settings.client_secret)
        if settings.auth_mode == "headers":
            if not settings.client_id_header or not settings.client_secret_header:
                raise CcpApiError("CCP client credential header names cannot be empty")
            return {
                settings.client_id_header: settings.client_id,
                settings.client_secret_header: settings.client_secret,
            }, None
        raise CcpApiError("CCP_AUTH_MODE must be 'headers', 'basic', or 'none'")

    @staticmethod
    def _find_value(payload, names):
        if isinstance(payload, dict):
            for name in names:
                if name in payload and payload[name] is not None:
                    return payload[name]
            for value in payload.values():
                found = CcpClient._find_value(value, names)
                if found is not None:
                    return found
        elif isinstance(payload, list):
            for value in payload:
                found = CcpClient._find_value(value, names)
                if found is not None:
                    return found
        return None

    @staticmethod
    def _extract_result(payload):
        candidate = payload
        for _ in range(8):
            if isinstance(candidate, dict) and "summary" in candidate and "rows" in candidate:
                return candidate
            if not isinstance(candidate, dict):
                return None
            next_candidate = None
            for key in (
                "json", "payload", "result", "output", "variables", "data"
            ):
                value = candidate.get(key)
                if isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except json.JSONDecodeError:
                        continue
                if isinstance(value, dict):
                    next_candidate = value
                    break
            if next_candidate is None:
                return None
            candidate = next_candidate
        return None

    @staticmethod
    def _job_endpoint(configured_url, default_url, job_id):
        if not configured_url:
            return f"{default_url.rstrip('/')}/{quote(str(job_id), safe='')}"
        if "{job_id}" in configured_url:
            return configured_url.format(job_id=quote(str(job_id), safe=""))
        return f"{configured_url.rstrip('/')}/{quote(str(job_id), safe='')}"

    def submit_and_wait(
        self, filename, file_bytes, content_type, progress=None, on_job_created=None
    ):
        if not self.settings.jobs_url:
            raise CcpApiError("Set CCP_JOBS_URL before submitting a file")
        if not self.settings.file_field:
            raise CcpApiError("CCP_FILE_FIELD cannot be empty")

        headers, auth = self._auth()
        if progress:
            progress("Submitting normalized file")
        submitted = self._request_json(
            "POST",
            self.settings.jobs_url,
            headers=headers,
            auth=auth,
            files={
                self.settings.file_field: (
                    filename,
                    file_bytes,
                    content_type or "application/octet-stream",
                )
            },
        )
        result = self._extract_result(submitted)
        if result is not None:
            return result

        job_id = self._find_value(
            submitted,
            (
                "job_id", "jobId", "jobID", "id", "run_id", "runId",
                "task_id", "taskId", "execution_id", "executionId",
            ),
        )
        location = submitted.get("_ccp_location")
        if job_id is None and location:
            status_endpoint = urljoin(self.settings.jobs_url, str(location))
            job_id = unquote(urlparse(status_endpoint).path.rstrip("/").rsplit("/", 1)[-1])
        elif job_id is not None:
            status_endpoint = self._job_endpoint(
                self.settings.status_url, self.settings.jobs_url, job_id
            )
        else:
            field_paths = self._field_paths(submitted)
            details = f"; response fields: {', '.join(field_paths)}" if field_paths else ""
            raise CcpApiError(
                "CCP submit response contained neither a result nor a recognized job ID"
                f"{details}"
            )

        if on_job_created:
            on_job_created(str(job_id), status_endpoint)
        return self._poll_for_job(
            job_id, status_endpoint, progress, headers, auth
        )

    def wait_for_job(self, job_id, progress=None, status_endpoint=None):
        if not self.settings.jobs_url:
            raise CcpApiError("Set CCP_JOBS_URL before checking a CCP job")
        headers, auth = self._auth()
        endpoint = status_endpoint or self._job_endpoint(
            self.settings.status_url, self.settings.jobs_url, job_id
        )
        return self._poll_for_job(job_id, endpoint, progress, headers, auth)

    @staticmethod
    def _overall_status(payload):
        sources = [payload]
        for key in ("data", "job"):
            value = payload.get(key)
            if isinstance(value, dict):
                sources.insert(0, value)

        for source in sources:
            completed = source.get("isCompleted")
            if isinstance(completed, bool):
                if not completed:
                    return "RUNNING"
                return "FAILED" if source.get("success") is False else "SUCCESS"

        for source in sources:
            status = source.get("status") or source.get("state")
            if status is not None:
                return str(status).strip().upper()
        for source in sources:
            status_code = source.get("statusCode")
            if isinstance(status_code, str):
                normalized = status_code.strip().upper()
                if normalized in CcpClient.SUCCESS_STATES | CcpClient.FAILURE_STATES:
                    return normalized
        return ""

    @staticmethod
    def _failure_detail(payload):
        detail_keys = {
            "error", "errors", "message", "reason", "detail", "description",
            "failurereason", "failuremessage", "errormessage",
            "errordescription", "exception", "exceptionmessage", "statusmessage",
        }
        details = []

        def visit(value, depth=0):
            if depth > 8 or len(details) >= 10:
                return
            if isinstance(value, dict):
                for key, item in value.items():
                    normalized_key = str(key).casefold().replace("_", "")
                    if normalized_key in detail_keys:
                        if isinstance(item, (dict, list)):
                            visit(item, depth + 1)
                        elif isinstance(item, (str, int, float)) and not isinstance(item, bool):
                            text = " ".join(str(item).split())
                            if text and text not in details:
                                details.append(text)
                    elif isinstance(item, (dict, list)):
                        visit(item, depth + 1)
            elif isinstance(value, list):
                for item in value[:10]:
                    visit(item, depth + 1)

        visit(payload)
        return "; ".join(details)[:500]

    def _poll_for_job(self, job_id, status_endpoint, progress, headers, auth):
        deadline = time.monotonic() + self.settings.timeout
        while True:
            if progress:
                progress(f"Checking CCP job {job_id}")
            status_response = self._request_json(
                "GET", status_endpoint, headers=headers, auth=auth
            )
            normalized_status = self._overall_status(status_response)
            if normalized_status in self.FAILURE_STATES:
                raise CcpJobFailed(
                    job_id,
                    normalized_status,
                    self._failure_detail(status_response),
                )
            result = self._extract_result(status_response)
            if result is not None and (
                normalized_status in self.SUCCESS_STATES or not normalized_status
            ):
                return result

            if normalized_status in self.SUCCESS_STATES:
                result_url = self._find_value(
                    status_response, ("result_url", "resultUrl")
                )
                if result_url:
                    result_endpoint = urljoin(self.settings.jobs_url, str(result_url))
                elif self.settings.result_url:
                    result_endpoint = self._job_endpoint(
                        self.settings.result_url, self.settings.jobs_url, job_id
                    )
                else:
                    raise CcpApiError(
                        "CCP job completed but its result was not included and "
                        "CCP_RESULT_URL is not configured"
                    )
                result_response = self._request_json(
                    "GET", result_endpoint, headers=headers, auth=auth
                )
                result = self._extract_result(result_response)
                if result is None:
                    raise CcpApiError("CCP result response did not contain summary and rows")
                return result

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CcpJobTimeout(job_id, self.settings.timeout)
            time.sleep(min(self.settings.poll_interval, remaining))

    @staticmethod
    def _field_paths(payload, prefix="", depth=0):
        paths = []
        if not isinstance(payload, dict) or depth >= 3:
            return paths
        for key, value in payload.items():
            if key == "_ccp_location":
                continue
            path = f"{prefix}.{key}" if prefix else str(key)
            paths.append(path)
            if isinstance(value, dict):
                paths.extend(CcpClient._field_paths(value, path, depth + 1))
            if len(paths) >= 20:
                return paths[:20]
        return paths
