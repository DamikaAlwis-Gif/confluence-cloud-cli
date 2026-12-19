import importlib.util
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "confluence_tool.py"
spec = importlib.util.spec_from_file_location("confluence_tool", MODULE_PATH)
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


class HostValidationTests(unittest.TestCase):
    def test_valid_cloud_hostname(self):
        with mock.patch.dict(os.environ, {"CONFLUENCE_HOST": "example.atlassian.net"}, clear=True):
            self.assertEqual(tool.host(), "example.atlassian.net")

    def test_legacy_hostname_and_scheme_are_accepted_then_normalised(self):
        with mock.patch.dict(os.environ, {"JIRA_HOST": "https://Example.Atlassian.net/"}, clear=True):
            self.assertEqual(tool.host(), "example.atlassian.net")

    def test_rejects_host_with_path_port_userinfo_or_single_label(self):
        bad_values = [
            "example.atlassian.net/wiki",
            "example.atlassian.net:443",
            "user@example.atlassian.net",
            "localhost",
            "",
        ]
        for value in bad_values:
            with (
                self.subTest(value=value),
                mock.patch.dict(os.environ, {"CONFLUENCE_HOST": value}, clear=True),
                self.assertRaises(SystemExit),
            ):
                tool.host()


class CredentialSelectionTests(unittest.TestCase):
    def test_explicit_empty_primary_token_selects_browser_backend(self):
        with mock.patch.dict(
            os.environ,
            {"CONFLUENCE_TOKEN": "", "JIRA_TOKEN": "legacy-token"},
            clear=True,
        ):
            self.assertEqual(tool.credential_token(), "")

    def test_legacy_token_used_when_primary_absent(self):
        with mock.patch.dict(os.environ, {"JIRA_TOKEN": "legacy-token"}, clear=True):
            self.assertEqual(tool.credential_token(), "legacy-token")


class WriteGateTests(unittest.TestCase):
    def test_default_is_dry_run(self):
        plan = tool.write_gate({}, "operation", {"x": 1})
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["would_execute"], {"x": 1})

    def test_exact_booleans_are_required(self):
        with self.assertRaises(SystemExit):
            tool.write_gate({"dry_run": False}, "operation", {})
        plan = tool.write_gate({"dry_run": "false", "confirm_write": True}, "operation", {})
        self.assertTrue(plan["dry_run"])
        with self.assertRaises(SystemExit):
            tool.write_gate({"dry_run": False, "confirm_write": "true"}, "operation", {})
        self.assertIsNone(tool.write_gate({"dry_run": False, "confirm_write": True}, "operation", {}))


class RetryPolicyTests(unittest.TestCase):
    def test_reads_retry_but_writes_do_not(self):
        self.assertEqual(tool.retry_attempts("GET"), tool.MAX_ATTEMPTS)
        self.assertEqual(tool.retry_attempts("HEAD"), tool.MAX_ATTEMPTS)
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            with self.subTest(method=method):
                self.assertEqual(tool.retry_attempts(method), 1)
                self.assertIn("may or may not have been applied", tool.write_outcome_uncertain(method))


class EncodingTests(unittest.TestCase):
    def test_path_segments_encode_slashes(self):
        self.assertEqual(tool.quote_path_segment("a/b"), "a%2Fb")
        self.assertEqual(tool.quote_path_segment("../../x"), "..%2F..%2Fx")


class OutputSecurityTests(unittest.TestCase):
    def test_download_output_is_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "nested" / "file.bin"
            written = Path(tool.write_output(str(output), b"content"))
            self.assertEqual(written.read_bytes(), b"content")
            self.assertEqual(stat.S_IMODE(written.stat().st_mode), 0o600)

    def test_download_output_refuses_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            target.write_bytes(b"target")
            link = Path(tmp) / "link"
            link.symlink_to(target)
            with self.assertRaises(SystemExit):
                tool.write_output(str(link), b"replacement")
            self.assertEqual(target.read_bytes(), b"target")


class DownloadPathValidationTests(unittest.TestCase):
    def test_rejects_traversal_and_non_path_urls(self):
        bad_paths = [
            "/download/../secret",
            "/download/%2e%2e/secret",
            "https://example.atlassian.net/download/attachments/1/a.png",
            "/download/attachments/1/a.png?x=1",
            "/download/attachments//a.png",
        ]
        for value in bad_paths:
            with self.subTest(value=value), self.assertRaises(SystemExit):
                tool.op_confluence_download_attachment(
                    object(), {"download_path": value, "output": "out.bin"}
                )



    def test_preserves_percent_encoding_when_downloading(self):
        class Response:
            content = b"download"

            def __init__(self):
                self.headers = {"content-disposition": "", "content-type": "application/octet-stream"}

        class Backend:
            def __init__(self):
                self.path = None

            def request(self, method, path, operation):
                self.path = path
                return Response()

        backend = Backend()
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "file name?.bin"
            result = tool.op_confluence_download_attachment(
                backend,
                {
                    "download_path": "/download/attachments/1/file%20name%3F.bin",
                    "output": str(output),
                },
            )
            self.assertEqual(result["size"], 8)
        self.assertEqual(backend.path, "/download/attachments/1/file%20name%3F.bin")


class PropertyPlanningTests(unittest.TestCase):
    class MissingPropertyBackend:
        def get_json(self, path, params, operation):
            raise tool.OperationError("missing", 404)

        def write_json(self, *args):
            raise AssertionError("dry-run must not write")

    class ExistingPropertyBackend:
        def get_json(self, path, params, operation):
            return {"value": "narrow", "version": {"number": 3}}

        def write_json(self, *args):
            raise AssertionError("dry-run must not write")

    def test_create_property_plan_is_explicit(self):
        result = tool.op_confluence_set_property(
            self.MissingPropertyBackend(),
            {"page_id": "123", "key": "layout", "value": "full-width"},
        )
        plan = result["would_execute"]
        self.assertEqual(plan["action"], "create")
        self.assertEqual(plan["method"], "POST")
        self.assertNotIn("version", plan["payload"])

    def test_update_property_plan_includes_next_version(self):
        result = tool.op_confluence_set_property(
            self.ExistingPropertyBackend(),
            {"page_id": "123", "key": "layout", "value": "full-width"},
        )
        plan = result["would_execute"]
        self.assertEqual(plan["action"], "update")
        self.assertEqual(plan["method"], "PUT")
        self.assertEqual(plan["payload"]["version"]["number"], 4)


class BrowserProfilePermissionTests(unittest.TestCase):
    def test_rejects_group_or_world_access(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o750)
            with self.assertRaises(SystemExit):
                tool.require_private_directory(tmp, "test profile")

    def test_accepts_owner_only_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            tool.require_private_directory(tmp, "test profile")


if __name__ == "__main__":
    unittest.main()
