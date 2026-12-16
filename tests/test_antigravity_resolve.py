"""Resolve Google desktop archives without contacting the release service."""

import contextlib
import io
import json
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


RESOLVER = Path(__file__).resolve().parents[1] / "plugins" / "antigravity-app" / "resolve.py"


class AntigravityResolverTests(unittest.TestCase):
    def resolve(self, arch, releases):
        out = io.StringIO()
        with patch.object(sys, "argv", [str(RESOLVER), arch]), contextlib.redirect_stdout(out), \
                patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(releases).encode())):
            runpy.run_path(str(RESOLVER), run_name="__main__")
        return json.loads(out.getvalue())

    def test_latest_linux_archives(self):
        releases = [
            {"version": "2.41.1", "execution_id": "6030960702128128"},
            {"version": "2.9.0", "execution_id": "1"},
            {"version": 3.41, "execution_id": "2"},
            {"version": "9.0.0", "execution_id": "../other"},
        ]
        for arch, folder in [("amd64", "linux-x64"), ("arm64", "linux-arm")]:
            with self.subTest(arch=arch):
                self.assertEqual(self.resolve(arch, releases), {
                    "version": "2.41.1",
                    "url": "https://storage.googleapis.com/antigravity-public/antigravity-hub/"
                           f"2.41.1-6030960702128128/{folder}/Antigravity.tar.gz",
                })

    def test_future_major_version(self):
        result = self.resolve("amd64", [{"version": "2.99.1", "execution_id": "1"},
                                        {"version": "3.41.0", "execution_id": 2}])
        self.assertEqual(result["version"], "3.41.0")
        self.assertIn("/3.41.0-2/", result["url"])

    def test_no_valid_build(self):
        with self.assertRaisesRegex(SystemExit, "no release listed"):
            self.resolve("amd64", [None, {"version": "3.41.0-beta", "execution_id": 1}])
