"""Exercise the conflict report with isolated packages and real Python imports."""

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import venv

from installer_support import conflict_distributions, probe_import, venv_program


HELPER = Path(__file__).resolve().parents[1] / "installer_support.py"


def make_environment(root):
    venv.EnvBuilder(with_pip=False).create(root)
    python = venv_program(root, "python")
    site = Path(subprocess.check_output(
        [python, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True
    ).strip())
    return python, site


def register_distribution(site, name):
    metadata = site / (name.replace("-", "_") + "-1.0.dist-info")
    metadata.mkdir()
    (metadata / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n")
    return metadata


class ConflictImportTests(unittest.TestCase):
    def test_onnxruntime_import_uses_installed_gpu_wheel(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            python, site = make_environment(root)
            report = root / "uv-check.txt"
            command = [python, "-I", HELPER, "check-conflict-imports", report]
            register_distribution(site, "inference")
            (site / "inference.py").write_text("get_model = None\n")
            report.write_text("The package `inference` requires `onnxruntime>=1.0`, but it's not installed\n")
            missing = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(missing.returncode, 1)
            self.assertIn("FAIL  onnxruntime - distribution is missing", missing.stdout)

            register_distribution(site, "onnxruntime-gpu")
            module = site / "onnxruntime.py"
            module.write_text("InferenceSession = object\n")
            passed = subprocess.check_output(command, text=True)
            self.assertIn("PASS  onnxruntime-gpu 1.0 (from onnxruntime import InferenceSession)", passed)
            self.assertIn("2 passed, 0 failed", passed)

            # Both wheel names can occur in a report. Probe the actual build once.
            with report.open("a") as out:
                out.write("The package `inference` requires `onnxruntime-gpu>=2`, but `1.0` is installed\n")
            module.write_text("raise OSError('broken runtime')\n")
            broken = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(broken.returncode, 1)
            self.assertIn("OSError: broken runtime", broken.stdout)
            self.assertIn("1 passed, 1 failed", broken.stdout)

    def test_cpu_wheel_cannot_stand_in_for_missing_gpu_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            python, site = make_environment(root)
            register_distribution(site, "onnxruntime")
            (site / "onnxruntime.py").write_text("InferenceSession = object\n")
            register_distribution(site, "inference-gpu")
            (site / "inference.py").write_text("get_model = None\n")
            report = root / "uv-check.txt"
            report.write_text("The package `inference-gpu` requires `onnxruntime-gpu`, but it's not installed\n")
            result = subprocess.run([python, "-I", HELPER, "check-conflict-imports", report],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn("FAIL  onnxruntime-gpu - distribution is missing", result.stdout)

    def test_comfy_imports_follow_installed_packages_on_reruns(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            python, site = make_environment(root)
            command = [python, "-I", HELPER, "check-comfy-imports"]
            initial = subprocess.check_output(command, text=True)
            self.assertIn("SKIP  comfy-aimdo - not installed", initial)

            resources = ("comfyui-workflow-templates", "comfyui-embedded-docs")
            for name in resources:
                self.assertIn(f"SKIP  {name} - not installed", initial)
                register_distribution(site, name)
                (site / (name.replace("-", "_") + ".py")).write_text("raise ImportError('broken resource')\n")
            for name in ("comfy_aimdo", "transformers"):
                register_distribution(site, name)
                (site / name).mkdir()
            # A namespace import alone succeeds even when the real module is broken.
            control = site / "comfy_aimdo/control.py"
            control.write_text("raise OSError('incompatible library')\n")
            (site / "transformers/__init__.py").write_text("AutoTokenizer = object\n")
            failed = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(failed.returncode, 1)
            self.assertIn("FAIL  comfy-aimdo 1.0 (import comfy_aimdo.control)", failed.stdout)
            self.assertIn("incompatible library", failed.stdout)
            self.assertIn("PASS  transformers 1.0 (from transformers import AutoTokenizer)", failed.stdout)
            control.write_text("")
            for name in resources:
                module = name.replace("-", "_")
                self.assertIn(f"FAIL  {name} 1.0 (import {module})", failed.stdout)
                (site / (module + ".py")).write_text("")
            repaired = subprocess.check_output(command, text=True)
            for name in ("comfy-aimdo", *resources):
                self.assertIn(f"PASS  {name} 1.0", repaired)

    def test_package_names_come_from_conflict_lines(self):
        report = [
            "Using Python 3.12.10 environment at: /some/venv",
            "The package `Owner_lib` requires `Pillow[extra]>=2 ; python_full_version < '4'`, but `1` is installed",
            "The package `owner.lib` requires `PILLOW<2`, but it's not installed",
            "The package `decord` was built for a different platform",
            "The package `old` requires Python >=3.15, but `3.12.10` is installed",
        ]
        self.assertEqual(conflict_distributions(report), ["decord", "old", "owner-lib", "pillow"])
        self.assertEqual(conflict_distributions(["All installed packages are compatible"]), [])

    def test_timeout_is_reported(self):
        with patch("installer_support.IMPORT_PROBE", "import time\ntime.sleep(5)"):
            self.assertEqual(probe_import("slow_module", timeout=0.1), "timed out after 0.1s")

    def test_real_imports_cover_shared_namespaces_missing_and_crashing_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            python, site = make_environment(root / "env")

            def install(name, files):
                folder = register_distribution(site, name)
                (folder / "RECORD").write_text("".join(f"{path},,\n" for path in files))
                for relative, code in files.items():
                    path = site / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(code)

            count = root / "imports"
            shared = {"inference/__init__.py": f"with open({str(count)!r}, 'a') as f: f.write('x')\nget_model = None\n"}
            install("inference", shared)
            install("inference-gpu", shared)
            install("pillow", {"PIL/Image.py": ""})
            install("namespace-example", {"shared/actual/__init__.py": "raise OSError('binary mismatch')"})
            install("broken", {"broken.py": "import os\nos._exit(7)"})
            install("meta", {})
            report = root / "uv-check.txt"
            report.write_text(
                "The package `inference-gpu` requires `pillow==2`, but `1.0` is installed\n"
                "The package `inference` requires `pillow<1`, but `1.0` is installed\n"
                "The package `namespace-example` requires `absent-lib`, but it's not installed\n"
                "The package `broken` was built for a different platform\n"
                "The package `meta` requires Python >=3.15, but `3.12` is installed\n", encoding="utf-8-sig",
            )
            result = subprocess.run(
                [str(python), str(HELPER), "check-conflict-imports", str(report)],
                capture_output=True, text=True, check=False, timeout=30,
            )
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("PASS  inference-gpu 1.0 (from inference import get_model)", result.stdout)
            self.assertEqual(count.read_text(), "x")
            self.assertIn("PASS  pillow 1.0 (import PIL.Image)", result.stdout)
            self.assertIn("FAIL  namespace-example 1.0 (import shared.actual) - exit 1 - OSError: binary mismatch", result.stdout)
            self.assertIn("FAIL  absent-lib - distribution is missing", result.stdout)
            self.assertIn("FAIL  broken 1.0 (import broken) - exit 7", result.stdout)
            self.assertIn("SKIP  meta 1.0", result.stdout)
            self.assertIn("3 passed, 3 failed, 1 skipped", result.stdout)
