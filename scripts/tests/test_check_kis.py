"""Offline command checks. No access to DPAPI, network, server or phone."""
from contextlib import redirect_stderr, redirect_stdout
from importlib.util import module_from_spec, spec_from_file_location
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import httpx


spec = spec_from_file_location("check_kis", Path(__file__).resolve().parents[1] / "check-kis.py")
cli = module_from_spec(spec)
spec.loader.exec_module(cli)


class ApprovalCheck(unittest.TestCase):
    def invoke(self, args=("--https-only",), *, error=None, status=200):
        output, calls = io.StringIO(), []

        def respond(request):
            calls.append(request)
            return httpx.Response(status, json={"approval_key": "fixture-approval"},
                                  headers={"Location": "https://example.invalid/redirect"})

        real_client = httpx.AsyncClient
        with (patch.object(cli, "read_keys", return_value=("fixture-key", "fixture-secret"),
                           side_effect=error) as read,
              patch.object(cli.httpx, "AsyncClient", side_effect=lambda **kw:
                           real_client(transport=httpx.MockTransport(respond), **kw)) as client,
              patch("stocksleep.kis._PinnedConnection") as websocket,
              redirect_stdout(output), redirect_stderr(output)):
            exit_code = cli.main(list(args))
        websocket.assert_not_called()
        self.assertNotIn("fixture-", output.getvalue())
        if calls:
            client.assert_called_once_with(timeout=10.0, trust_env=False, follow_redirects=False)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0].method, "POST")
            self.assertEqual(str(calls[0].url), "https://openapi.koreainvestment.com:9443/oauth2/Approval")
            self.assertEqual(json.loads(calls[0].content), {"appkey": "fixture-key",
                             "secretkey": "fixture-secret", "grant_type": "client_credentials"})
        else:
            client.assert_not_called()
        return exit_code, output.getvalue(), read.call_count, len(calls)

    def test_explicit_flag_only(self):
        for args in [(), ("--https",), ("--https-only", "--live")]:
            code, _, reads, calls = self.invoke(args)
            self.assertEqual((code, reads, calls), (2, 0, 0))

    def test_approval_discarded(self):
        code, output, reads, calls = self.invoke()
        self.assertEqual((code, reads, calls), (0, 1, 1))
        self.assertEqual(json.loads(output)["outcome"], "approval_received")

    def test_no_redirect_or_retry(self):
        for status in (307, 403, 503):
            code, output, reads, calls = self.invoke(status=status)
            self.assertEqual((code, reads, calls), (1, 1, 1))
            self.assertEqual(json.loads(output)["outcome"], f"kis_approval_http_{status}")

    def test_safe_errors(self):
        for exc, expected in ((cli.CredentialError, "saved_credentials_unavailable"),
                              (cli.ProviderError, "provider_error"), (RuntimeError, "check_failed")):
            code, output, reads, calls = self.invoke(error=exc("fixture-private"))
            self.assertEqual((code, reads, calls), (1, 1, 0))
            self.assertEqual(json.loads(output)["outcome"], expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
