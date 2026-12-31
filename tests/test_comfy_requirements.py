"""ComfyUI release selection without contacting a package index or GitHub."""

import io
import json
import os
from http.client import HTTPResponse
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from installer_support import latest_comfy_version, main, prepare_comfy, save_defaults


def http_response(body, headers=b"", status=b"200 OK"):
    # Exercise HTTPResponse.read(limit), including early EOF and broken chunks.
    sock = Mock()
    sock.makefile.return_value = io.BytesIO(b"HTTP/1.1 " + status + b"\r\n" + headers + b"\r\n" + body)
    response = HTTPResponse(sock)
    response.begin()
    return response


class ReleaseRequirementsTests(unittest.TestCase):
    def setUp(self):
        context = tempfile.TemporaryDirectory()
        self.addCleanup(context.cleanup)
        self.run = Path(context.name)
        self.checkout = self.run / "ComfyUI_0.50.0"
        self.requirements = self.checkout / "requirements.txt"

    def prepare(self, *steps, frontend="inherit"):
        prepare_comfy(self.checkout, "v0.50.0", self.run, frontend, *steps)

    def test_latest_release_and_remote_requirements_use_the_same_tag(self):
        release = {"tag_name": "v0.51.0", "prerelease": False, "draft": False}
        with patch.dict(os.environ, {}, clear=True), patch("installer_support.urlopen") as fetch:
            fetch.side_effect = [
                http_response(json.dumps(release).encode()),
                http_response(b"comfyui-frontend-package==2.1.0\ncomfy-aimdo==0.8.0\n"),
            ]
            self.assertEqual(main("latest-comfy", self.run), 0)
            resolved = (self.run / "comfy-version.txt").read_text()
            self.assertEqual(resolved, "0.51.0")
            prepare_comfy(self.run / f"ComfyUI_{resolved}", f"v{resolved}", self.run, "inherit", "11")
            self.assertEqual([call.args[0] for call in fetch.call_args_list], [
                "https://api.github.com/repos/Comfy-Org/ComfyUI/releases/latest",
                "https://raw.githubusercontent.com/Comfy-Org/ComfyUI/refs/tags/v0.51.0/requirements.txt",
            ])
            self.assertEqual((self.run / "frontend-version.txt").read_text(), "2.1.0")
            self.assertIn("comfy-aimdo==0.8.0", (self.run / "comfy-pins.txt").read_text())

    def test_latest_release_with_manual_frontend_still_enforces_other_pins(self):
        (self.run / "comfy-version.txt").write_text("0.50.0")
        with patch.dict(os.environ, {}, clear=True), patch("installer_support.urlopen") as fetch:
            fetch.side_effect = OSError("no response")
            with self.assertRaisesRegex(ValueError, "Cannot read ComfyUI"):
                self.prepare("11", frontend="1.2.3")
            fetch.side_effect = None
            fetch.return_value = http_response(b"comfyui-frontend-package==2.0\ncomfy-aimdo==0.6.2\n")
            self.prepare("11", frontend="1.2.3")
        self.assertEqual((self.run / "comfy-pins.txt").read_text(), "comfy-aimdo==0.6.2\n")
        self.assertFalse((self.run / "frontend-version.txt").exists())

    def test_latest_release_rejects_unusable_responses_and_respects_offline_mode(self):
        release = {"tag_name": "v0.51.0", "prerelease": False, "draft": False}
        with patch.dict(os.environ, {}, clear=True), patch("installer_support.urlopen") as fetch:
            os.environ["UV_OFFLINE"] = "1"
            with self.assertRaisesRegex(ValueError, "DEFAULT_COMFYUI_VERSION"):
                latest_comfy_version()
            fetch.assert_not_called()
            del os.environ["UV_OFFLINE"]
            for change in ({"draft": True}, {"prerelease": True}, {"tag_name": "main"},
                           {"tag_name": "v1.0.0-rc1"}, {"tag_name": "v1.0.0/../other"}, {"tag_name": None}):
                with self.subTest(change=change):
                    fetch.return_value = http_response(json.dumps(release | change).encode())
                    with self.assertRaisesRegex(ValueError, "DEFAULT_COMFYUI_VERSION"):
                        main("latest-comfy", self.run)
            self.assertFalse((self.run / "comfy-version.txt").exists())

    def test_exact_tag_when_no_checkout_and_no_lookup_for_unrelated_work(self):
        with patch.dict(os.environ, {}, clear=True), patch("installer_support.urlopen") as fetch:
            self.prepare("6")
            self.prepare("11", frontend="1.2.3")
            fetch.assert_not_called()
            fetch.return_value = http_response(
                b"comfyui-frontend-package==1.62.3\ncomfy-kitchen==0.2.45\n"
                b"comfy-future==0.1.1\nother-lib>=4.2\n"
            )
            self.prepare("10", "11", "13")
            fetch.assert_called_once_with(
                "https://raw.githubusercontent.com/Comfy-Org/ComfyUI/refs/tags/v0.50.0/requirements.txt",
                timeout=10,
            )
        self.assertEqual((self.run / "frontend-version.txt").read_text(), "1.62.3")
        self.assertIn("comfy-future==0.1.1", (self.run / "comfy-pins.txt").read_text())
        self.assertIn("other-lib>=4.2", (self.run / "comfy-constraints.txt").read_text())
        self.assertIn("other-lib>=4.2", (self.run / "comfy-audit.txt").read_text())
        self.assertFalse(self.checkout.exists())

    def test_incomplete_remote_response_never_supplies_pins(self):
        body = b"comfyui-frontend-package==1.62.3\ncomfyui-workflow"
        responses = [
            (body, b"Content-Length: 120\r\n", b"200 OK"),
            (b"80\r\n" + body, b"Transfer-Encoding: chunked\r\n", b"200 OK"),
            (body, f"Content-Length: {len(body)}\r\n".encode(), b"206 Partial Content"),
        ]
        with patch.dict(os.environ, {}, clear=True), patch("installer_support.urlopen") as fetch:
            for args in responses:
                with self.subTest(headers=args[1], status=args[2]):
                    fetch.return_value = http_response(*args)
                    with self.assertRaisesRegex(ValueError, "Cannot read ComfyUI"):
                        self.prepare("11")
                    fetch.return_value = http_response(*args)
                    self.prepare("13")
                    self.assertTrue((self.run / "comfy-warning").is_file())
                    (self.run / "comfy-warning").unlink()
                    self.assertEqual(list(self.run.iterdir()), [])

    def test_exact_pins_are_independent_of_order_and_wildcards(self):
        self.checkout.mkdir()
        self.requirements.write_text(
            "comfyui-frontend-package==2.0\n"
            "prefix==2.*\nfirst==1.0,!=2.0\nlast!=2.0,==1.0\n"
        )
        self.prepare("11", "13")
        managed = (self.run / "comfy-pins.txt").read_text().splitlines()
        self.assertEqual(len(managed), 3)
        for name, line in zip(("first", "last"), managed[1:]):
            self.assertEqual(set(line.removeprefix(name).split(",")), {"==1.0", "!=2.0"})
        self.assertIn("prefix==2.*", (self.run / "comfy-constraints.txt").read_text())
        self.assertEqual((self.run / "comfy-audit.txt").read_text(), "prefix==2.*\n")

    def test_missing_marker_parser_is_reported_instead_of_skipping_a_requirement(self):
        self.checkout.mkdir()
        self.requirements.write_text(
            "comfyui-frontend-package==2.0\ncomfy-aimdo==1.0 ; python_version >= '3'\n"
        )
        with patch("installer_support.requirement_parser", return_value=None):
            with self.assertRaisesRegex(ValueError, "Cannot evaluate the marker"):
                self.prepare("11")
            self.prepare("13")
            self.assertTrue((self.run / "comfy-warning").is_file())
            self.assertFalse((self.run / "comfy-pins.txt").exists())

    def test_checkout_markers_and_preservation(self):
        self.checkout.mkdir()
        self.requirements.write_text(
            "  ComfyUI_Frontend_Package == 2.0   # pin\n"
            "comfyui-frontend-package==1.5 ; python_version < '3'\n"
            "comfy_aimdo==0.7.1\ncomfy-kitchen==0.2.50\n"
            "comfy-angle\ncomfyui-embedded-docs==0.6.1\ntorch\ntokenizers>=0.22.2\n"
            "--extra-index-url https://example.invalid\n-r other.txt\n"
            "comfy-other @ https://example.invalid/example.whl\n",
            encoding="utf-8-sig",
        )
        (self.run / "excludes.txt").write_text("comfy-aimdo\ntorch\n")
        with patch("installer_support.urlopen") as fetch:
            self.prepare("11", "13")
            fetch.assert_not_called()
        self.assertEqual((self.run / "comfy-pins.txt").read_text().splitlines(), [
            "comfyui-frontend-package==2.0", "comfy-kitchen==0.2.50",
            "comfy-angle", "comfyui-embedded-docs==0.6.1",
        ])
        self.assertEqual((self.run / "comfy-audit.txt").read_text(), "tokenizers>=0.22.2\n")
        self.assertNotIn("comfy-aimdo", (self.run / "comfy-constraints.txt").read_text())

    def test_explicit_and_disabled_frontend_keep_other_release_pins(self):
        self.checkout.mkdir()
        self.requirements.write_text("comfyui-frontend-package==2.0\ncomfy-aimdo==0.7.1\n")
        for frontend, excluded in [("1.2.3", ""), ("inherit", "comfyui-frontend-package\n")]:
            (self.run / "excludes.txt").write_text(excluded)
            self.prepare("5", "11", frontend=frontend)
            self.assertFalse((self.run / "frontend-version.txt").exists())
            self.assertEqual((self.run / "comfy-pins.txt").read_text(), "comfy-aimdo==0.7.1\n")
            self.assertEqual((self.run / "comfy-constraints.txt").read_text(), "comfy-aimdo==0.7.1\n")

    def test_unusable_frontend_never_becomes_a_launcher_pin(self):
        self.checkout.mkdir()
        for line in ("", ">=1.2", "==1.*", "==1.0; echo unsafe", "==1.0\ncomfyui-frontend-package==2.0"):
            with self.subTest(line=line):
                self.requirements.write_text("comfyui-frontend-package" + line + "\n")
                with self.assertRaisesRegex(ValueError, "DEFAULT_FRONTEND_VERSION"):
                    self.prepare("12")
                self.assertFalse((self.run / "frontend-version.txt").exists())

    def test_offline_audit_can_continue_without_checkout_but_enforcement_needs_pin(self):
        with patch.dict(os.environ, UV_OFFLINE="1"), patch("installer_support.urlopen") as fetch:
            self.prepare("13")
            with self.assertRaisesRegex(ValueError, "step 5"):
                self.prepare("11")
            fetch.assert_not_called()
        self.checkout.mkdir()
        self.requirements.write_text("comfyui-frontend-package==1.0\nnot-a-real-comfy-dependency>=1\n")
        self.prepare("13")
        self.assertEqual(main("verify-audit", self.run), 1)

    def test_missing_frontend_setting_can_be_saved_without_freezing_inheritance(self):
        config = self.run / "config"
        original = b"[settings]\r\nDEFAULT_COMFYUI_VERSION=0.48.0\r\n"
        config.write_bytes(original)
        save_defaults(config, "linux", ["DEFAULT_FRONTEND_VERSION=inherit"])
        self.assertEqual(config.read_bytes(), original)
        save_defaults(config, "linux", ["DEFAULT_FRONTEND_VERSION=7.8.9", "DEFAULT_COMFYUI_VERSION=0.50.0"])
        self.assertEqual(config.read_bytes(), b"[settings]\r\nDEFAULT_FRONTEND_VERSION=7.8.9\r\n"
                                              b"DEFAULT_COMFYUI_VERSION=0.50.0\r\n")
