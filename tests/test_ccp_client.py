import unittest
from unittest.mock import Mock, patch

from ccp_client import CcpClient, CcpJobTimeout, CcpSettings
from reconciliation import validate_ccp


def response(payload, status_code=200, headers=None, content=b"response"):
    result = Mock()
    result.status_code = status_code
    result.headers = headers or {}
    result.content = content
    result.json.return_value = payload
    return result


def result_payload():
    return {
        "summary": {
            "total_rows": 0,
            "clean": 0,
            "overspend": 0,
            "underspend": 0,
            "mismatched_date": 0,
            "unable_to_determine": 0,
        },
        "rows": [],
    }


class CcpClientTests(unittest.TestCase):
    def setUp(self):
        self.settings = CcpSettings(
            jobs_url="https://ccp.example/jobs",
            client_id="test-client",
            client_secret="test-secret",
        )
        self.session = Mock()
        self.client = CcpClient(self.settings, self.session)

    def test_submit_returns_synchronous_wrapped_result(self):
        payload = result_payload()
        self.session.request.return_value = response({"payload": {"json": payload}})

        result = self.client.submit_and_wait("master.csv", b"csv", "text/csv")

        self.assertEqual(result, payload)
        args, kwargs = self.session.request.call_args
        self.assertEqual(args[:2], ("POST", self.settings.jobs_url))
        self.assertEqual(kwargs["files"]["file"], ("master.csv", b"csv", "text/csv"))
        self.assertEqual(kwargs["headers"]["X-Client-Id"], "test-client")
        self.assertEqual(kwargs["headers"]["X-Client-Secret"], "test-secret")

    def test_async_job_polls_and_fetches_wrapped_result(self):
        payload = result_payload()
        self.session.request.side_effect = [
            response({"data": {"job_id": "job-42"}}),
            response({"status": "RUNNING"}),
            response({"status": "COMPLETED", "result_url": "/results/job-42"}),
            response({"json": payload}),
        ]
        client = CcpClient(
            CcpSettings(
                jobs_url=self.settings.jobs_url,
                client_id=self.settings.client_id,
                client_secret=self.settings.client_secret,
                poll_interval=0,
            ),
            self.session,
        )

        result = client.submit_and_wait("master.csv", b"csv", "text/csv")

        self.assertEqual(result, payload)
        self.assertEqual(
            [call.args[0] for call in self.session.request.call_args_list],
            ["POST", "GET", "GET", "GET"],
        )
        self.assertEqual(
            self.session.request.call_args_list[-1].args[1],
            "https://ccp.example/results/job-42",
        )

    def test_async_job_accepts_camel_case_job_id(self):
        payload = result_payload()
        self.session.request.side_effect = [
            response({"data": {"jobId": "job-43"}}),
            response(payload),
        ]

        result = self.client.submit_and_wait("master.csv", b"csv", "text/csv")

        self.assertEqual(result, payload)
        self.assertEqual(
            self.session.request.call_args_list[1].args[1],
            "https://ccp.example/jobs/job-43",
        )

    def test_async_job_accepts_location_header_without_response_body(self):
        payload = result_payload()
        self.session.request.side_effect = [
            response(
                None,
                status_code=202,
                headers={"Location": "/jobs/job-44"},
                content=b"",
            ),
            response(payload),
        ]

        result = self.client.submit_and_wait("master.csv", b"csv", "text/csv")

        self.assertEqual(result, payload)
        self.assertEqual(
            self.session.request.call_args_list[1].args[1],
            "https://ccp.example/jobs/job-44",
        )

    def test_polling_uses_overall_completion_and_unwraps_output(self):
        payload = result_payload()
        self.session.request.side_effect = [
            response({"job_id": "job-45"}),
            response({
                "statusCode": 200,
                "data": {
                    "isCompleted": False,
                    "success": False,
                    "nodes": [{"status": "SUCCESS"}, {"status": "EXECUTING"}],
                },
            }),
            response({
                "statusCode": 200,
                "data": {
                    "isCompleted": True,
                    "success": True,
                    "output": {"variables": {"payload": payload}},
                },
            }),
        ]
        client = CcpClient(
            CcpSettings(
                jobs_url=self.settings.jobs_url,
                client_id=self.settings.client_id,
                client_secret=self.settings.client_secret,
                poll_interval=0,
            ),
            self.session,
        )

        result = client.submit_and_wait("master.csv", b"csv", "text/csv")

        self.assertEqual(validate_ccp(result), payload)
        self.assertEqual(self.session.request.call_count, 3)

    def test_oauth_client_credentials_token_is_used_for_submission(self):
        payload = result_payload()
        self.session.request.side_effect = [
            response({"access_token": "temporary-token"}),
            response({"json": payload}),
        ]
        client = CcpClient(
            CcpSettings(
                jobs_url=self.settings.jobs_url,
                client_id="test-client",
                client_secret="test-secret",
                token_url="https://ccp.example/oauth/token",
            ),
            self.session,
        )

        result = client.submit_and_wait("master.csv", b"csv", "text/csv")

        self.assertEqual(result, payload)
        token_call, submit_call = self.session.request.call_args_list
        self.assertEqual(token_call.args[:2], ("POST", "https://ccp.example/oauth/token"))
        self.assertEqual(token_call.kwargs["data"]["grant_type"], "client_credentials")
        self.assertEqual(
            submit_call.kwargs["headers"]["Authorization"], "Bearer temporary-token"
        )

    def test_failed_job_reports_terminal_status(self):
        self.session.request.side_effect = [
            response({"job_id": "job-7"}),
            response({"status": "FAILED"}),
        ]

        with self.assertRaisesRegex(RuntimeError, "CCP job ended with status FAILED"):
            self.client.submit_and_wait("master.csv", b"csv", "text/csv")

    def test_failed_job_includes_server_failure_detail(self):
        self.session.request.side_effect = [
            response({"job_id": "job-8"}),
            response({
                "status": "FAILED",
                "data": {
                    "error": {"message": "Input validation failed: missing delivery_source"}
                },
            }),
        ]

        with self.assertRaisesRegex(
            RuntimeError,
            "job-8.*Input validation failed: missing delivery_source",
        ):
            self.client.submit_and_wait("master.csv", b"csv", "text/csv")

    def test_timeout_preserves_job_id_for_resume(self):
        self.session.request.side_effect = [
            response({"job_id": "job-timeout"}),
            response({"status": "RUNNING"}),
        ]
        client = CcpClient(
            CcpSettings(
                jobs_url=self.settings.jobs_url,
                client_id=self.settings.client_id,
                client_secret=self.settings.client_secret,
                timeout=1,
                poll_interval=0,
            ),
            self.session,
        )

        with patch("ccp_client.time.monotonic", side_effect=[0, 2]):
            with self.assertRaises(CcpJobTimeout) as raised:
                client.submit_and_wait("master.csv", b"csv", "text/csv")

        self.assertEqual(raised.exception.job_id, "job-timeout")


if __name__ == "__main__":
    unittest.main()
