"""Regression tests with disposable interpreters, offline wheels and mock commands."""

import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import venv
from zipfile import ZipFile

from installer_support import ONNX_CPU, ONNX_GPU, onnx_policy, venv_program

ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")
UV = shutil.which("uv")
LINUX = sys.platform.startswith("linux") and shutil.which("bash")


def wheel(root, name, files=None, version="1.0"):
    """Build an offline wheel, optionally sharing import paths with other distributions."""
    stem = name.replace("-", "_") + "-" + version
    info = stem + ".dist-info"
    contents = {
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        **(files or {}),
    }
    contents[f"{info}/RECORD"] = "".join(f"{f},,\n" for f in [*contents, f"{info}/RECORD"])
    with ZipFile(root / f"{stem}-py3-none-any.whl", "w") as archive:
        for path, content in contents.items():
            archive.writestr(path, content)


class SafetyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.base = self.root / "AI"
        self.envdir = self.base / "comfy_env"
        venv.EnvBuilder(with_pip=False).create(self.envdir)
        self.python = venv_program(self.envdir, "python")
        self.env = dict(os.environ, HOME=str(self.root), SHELL="/bin/bash", UV_NO_INDEX="1", UV_OFFLINE="1",
                        UV_FIND_LINKS=str(self.root), UV_CACHE_DIR=str(self.root / "cache"),
                        PIP_NO_INDEX="1", PIP_FIND_LINKS=str(self.root), COMFY_TEST_VENV=str(self.envdir))
        self.settings = (ROOT / "config").read_text(encoding="utf-8").split("\n[packages]\n")[0]
        self.settings = self.settings.replace("INSTALL_COMFYUI_FRONTEND=true", "INSTALL_COMFYUI_FRONTEND=false")
        self.settings = re.sub(r"(?m)^DEFAULT_COMFYUI_VERSION=.*$", "DEFAULT_COMFYUI_VERSION=0.48.0", self.settings)
        self.checkout = self.base / "ComfyUI_0.48.0"
        self.checkout.mkdir()
        for filename in ("install_comfy_env.sh", "install_comfy_env_win.ps1", "installer_support.py"):
            shutil.copyfile(ROOT / filename, self.root / filename)

    def installer(self, windows):
        test_base = r"D:\AI" if windows and os.name != "nt" else str(self.base)
        self.settings = re.sub(r"(?m)^BASE_PATH=.*$", lambda _: f"BASE_PATH={test_base}", self.settings)
        if not windows:
            self.command = ["bash", "install_comfy_env.sh"]
            return
        script = self.root / "install_comfy_env_win.ps1"
        if os.name != "nt":
            script = self.root / "driver.ps1"
            script.write_text('New-PSDrive D FileSystem $PSScriptRoot | Out-Null\n'
                              '& "$PSScriptRoot/install_comfy_env_win.ps1"\nexit $LASTEXITCODE\n')
            scripts = self.envdir / "Scripts"
            scripts.mkdir()
            (scripts / "python.exe").symlink_to(self.python)
            (scripts / "Activate.ps1").write_text(
                '$env:VIRTUAL_ENV = $env:COMFY_TEST_VENV\n'
                '$env:PATH = (Join-Path $env:VIRTUAL_ENV bin) + [IO.Path]::PathSeparator + $env:PATH\n'
            )
        self.command = [POWERSHELL, "-NoProfile", "-File", str(script)]

    def invoke(self, steps, pins="", backend="cpu", success=True):
        settings = re.sub(r"(?m)^PYTORCH_WHEEL_VARIANT=.*$", f"PYTORCH_WHEEL_VARIANT={backend}", self.settings)
        (self.root / "config").write_text(settings + "\n[packages]\n" + pins + "\n", encoding="utf-8")
        return self.run_installer(f"s\n{steps}\ny\n", success)

    def run_installer(self, answers, success=True):
        result = subprocess.run(self.command, cwd=self.root, env=self.env, input=answers,
                                capture_output=True, text=True, errors="replace", timeout=45)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def check_release_pins(self, windows):
        self.installer(windows)
        self.settings = self.settings.replace("INSTALL_COMFYUI_FRONTEND=false", "INSTALL_COMFYUI_FRONTEND=true")
        self.settings = self.settings.replace("MANAGE_PYTORCH=true", "MANAGE_PYTORCH=false")
        self.settings = re.sub(r"(?m)^(SYMLINK_\w+)=true$", r"\1=false", self.settings)

        def git(*args):
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
                           cwd=self.checkout, env=self.env, check=True, capture_output=True)

        git("init")
        requirements = self.checkout / "requirements.txt"
        requirements.write_text("comfyui-frontend-package==1.0\ncomfy-aimdo==1.0\ncomfy-kitchen==1.0\n")
        git("add", "requirements.txt")
        git("commit", "-m", "selected release")
        git("tag", "v0.48.0")
        requirements.write_text("comfyui-frontend-package==2.0\ncomfy-aimdo==2.0\n")
        git("commit", "-am", "initially checked out")
        for name in ("comfyui-frontend-package", "comfy-aimdo"):
            for version in ("1.0", "2.0"):
                wheel(self.root, name, version=version)
        preserve = "comfy-kitchen=-"
        log = self.invoke("5,10,11", preserve)
        self.assertIn("Inherited ComfyUI frontend 1.0", log)
        self.assertTrue(list(self.envdir.rglob("comfyui_frontend_package-1.0.dist-info")))
        self.assertTrue(list(self.envdir.rglob("comfy_aimdo-1.0.dist-info")))
        self.assertFalse(list(self.envdir.rglob("comfy_kitchen-*.dist-info")))

        # A node-only rerun must respect the release. A separate pinning run
        # must re-read the checkout, including changes to non-frontend packages.
        node = self.checkout / "custom_nodes" / "Example"
        node.mkdir(parents=True, exist_ok=True)
        (node / "requirements.txt").write_text("comfy-aimdo==2.0\n")
        self.invoke("8", preserve)
        self.assertTrue(list(self.envdir.rglob("comfy_aimdo-1.0.dist-info")))
        requirements.write_text("comfyui-frontend-package==1.0\ncomfy-aimdo==2.0\n")
        self.settings = self.settings.replace("DEFAULT_FRONTEND_VERSION=inherit", "DEFAULT_FRONTEND_VERSION=2.0")
        self.invoke("5", preserve)
        self.assertTrue(list(self.envdir.rglob("comfyui_frontend_package-2.0.dist-info")))
        self.assertTrue(list(self.envdir.rglob("comfy_aimdo-2.0.dist-info")))
        self.settings = self.settings.replace("DEFAULT_FRONTEND_VERSION=2.0", "DEFAULT_FRONTEND_VERSION=")
        requirements.write_text("comfyui-frontend-package==1.0\ncomfy-aimdo==1.0\n")
        self.invoke("11", preserve)
        self.assertTrue(list(self.envdir.rglob("comfyui_frontend_package-1.0.dist-info")))
        self.assertTrue(list(self.envdir.rglob("comfy_aimdo-1.0.dist-info")))

        # Switch to an existing checkout in Easy mode without step 5. The
        # pip-free environment must enforce active pins again on the Skip run.
        selected = self.base / "ComfyUI_0.50.0"
        selected.mkdir()
        (selected / "requirements.txt").write_text(
            "comfyui-frontend-package==2.0 ; python_version >= '3'\n"
            "comfy-aimdo==2.0 ; python_version >= '3'\n"
            "comfy-aimdo==1.0 ; python_version < '3'\n"
            "exact-lib==1.0,!=2.0\noptional-lib==2.*\n"
        )
        wheel(self.root, "exact-lib")
        defaults = [""] * (2 if windows else 3)  # Linux also prompts for the toolkit.
        answers = ["e", "0.50.0", *defaults, "inherit", *([""] * 8), "11", "y", "y"]
        self.run_installer("\n".join(answers) + "\n")
        saved = (self.root / "config").read_text()
        self.assertIn("DEFAULT_COMFYUI_VERSION=0.50.0\n", saved)
        self.assertIn("DEFAULT_FRONTEND_VERSION=inherit\n", saved)
        self.run_installer("s\n11\ny\n")
        for package in ("comfyui_frontend_package-2.0", "comfy_aimdo-2.0", "exact_lib-1.0"):
            self.assertTrue(list(self.envdir.rglob(package + ".dist-info")), package)
        self.assertFalse(list(self.envdir.rglob("pip-*.dist-info")))
        self.assertFalse(list(self.envdir.rglob("packaging-*.dist-info")))

    @unittest.skipUnless(LINUX and UV and shutil.which("git"), "Linux, git and uv required")
    def test_linux_release_pins(self):
        self.check_release_pins(False)

    @unittest.skipUnless(POWERSHELL and UV and shutil.which("git"), "PowerShell, git and uv required")
    def test_windows_release_pins(self):
        self.check_release_pins(True)

    def check_offline_release_audit(self, windows):
        self.installer(windows)
        self.settings = self.settings.replace("INSTALL_COMFYUI_FRONTEND=false", "INSTALL_COMFYUI_FRONTEND=true")
        site = Path(subprocess.check_output(
            [self.python, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True
        ).strip())
        for module in ("torch", "torchvision", "torchaudio", "kornia"):
            (site / f"{module}.py").touch()
        wheel(self.root, "comfyui-frontend-package", {"comfyui_frontend_package/__init__.py": ""})
        subprocess.run([UV, "pip", "install", "--python", self.python, "comfyui-frontend-package"],
                       env=self.env, check=True, capture_output=True)
        (self.checkout / "requirements.txt").write_text(
            "comfyui-frontend-package==1.0 ; python_version >= '3'\n"
            "absent-package>=2 ; python_version < '3'\n"
        )
        healthy = self.invoke("13")
        self.assertIn("Inherited ComfyUI frontend 1.0", healthy)
        self.assertIn("Run completed", healthy)
        self.assertNotIn("Run completed with warnings", healthy)

        # The only change is the missing checkout. A clean pip check must not
        # hide a skipped release comparison in the final summary.
        self.checkout.rename(self.base / "other-checkout")
        log = self.invoke("13")
        self.assertIn("Offline and missing", log)
        self.assertIn("pip check is clean after curated repair", log)
        self.assertIn("Run completed with warnings", log)

        self.settings = self.settings.replace("DEFAULT_COMFYUI_VERSION=0.48.0", "DEFAULT_COMFYUI_VERSION=inherit")
        log = self.invoke("13")
        self.assertIn("Skipping the ComfyUI release comparison", log)
        self.assertIn("Run completed with warnings", log)
        self.assertNotIn("vinherit", log)
        self.assertNotIn("ComfyUI_inherit", log)
        self.assertIn("DEFAULT_COMFYUI_VERSION", self.invoke("11", success=False))

    @unittest.skipUnless(LINUX and UV, "Linux Bash and uv required")
    def test_linux_offline_release_audit(self):
        self.check_offline_release_audit(False)

    @unittest.skipUnless(POWERSHELL and UV, "PowerShell and uv required")
    def test_windows_offline_release_audit(self):
        self.check_offline_release_audit(True)

    def check_runtime(self, windows):
        self.installer(windows)
        other = self.root / "unrelated"
        venv.EnvBuilder(with_pip=False).create(other)
        self.env["UV_PYTHON"] = str(venv_program(other, "python"))
        for name, provider in [(ONNX_CPU, "CPUExecutionProvider"), (ONNX_GPU, "CUDAExecutionProvider")]:
            wheel(self.root, name, {"onnxruntime/__init__.py":
                                    f"def get_available_providers(): return ['{provider}']\n"})
        wheel(self.root, "node-test")
        node = self.checkout / "custom_nodes" / "Example"
        node.mkdir(parents=True)
        (node / "requirements.txt").write_text("node-test\nonnxruntime-gpu\n")
        pins = "onnxruntime==1.0\nonnxruntime-gpu==1.0"
        # Start with a legacy dual install. Uninstalling one wheel removes their shared module.
        for name in (ONNX_CPU, ONNX_GPU):
            subprocess.run([UV, "pip", "install", "--python", self.python, name],
                           check=True, capture_output=True, env=self.env)
        self.invoke("10", pins)
        self.invoke("8", pins)
        # A new backend selection in a node-only run must wait for step 4, 10 or 11.
        self.invoke("8", pins, backend="cu130")
        self.assertFalse(list(other.rglob("*.dist-info")))
        self.assertTrue(list(self.envdir.rglob("node_test-*.dist-info")))
        self.assertFalse(list(self.envdir.rglob("onnxruntime_gpu-*.dist-info")))
        probe = [self.python, "-I", ROOT / "installer_support.py", "check-onnx"]
        self.assertIn("CPUExecutionProvider", subprocess.check_output(probe, text=True))
        self.invoke("10", "onnxruntime=-\nonnxruntime-gpu==1.0", backend="cu130")
        self.assertIn("CPUExecutionProvider", subprocess.check_output(probe, text=True))
        # A failed dry run must not remove the only working runtime.
        self.invoke("10", pins.replace("gpu==1.0", "gpu==2.0"), backend="cu130", success=False)
        self.assertIn("CPUExecutionProvider", subprocess.check_output(probe, text=True))
        self.invoke("10", pins, backend="cu130")
        self.assertFalse(list(self.envdir.rglob("onnxruntime-*.dist-info")))
        self.assertIn("CUDAExecutionProvider", subprocess.check_output(probe, text=True))
        self.assertFalse(list(other.rglob("*.dist-info")))

    @unittest.skipUnless(LINUX and UV, "Linux Bash and uv required")
    def test_linux_runtime_switch_and_uv_isolation(self):
        self.check_runtime(False)

    @unittest.skipUnless(POWERSHELL and UV, "PowerShell and uv required")
    def test_windows_runtime_switch_and_uv_isolation(self):
        self.check_runtime(True)

    def test_runtime_selection(self):
        builds = {ONNX_CPU, ONNX_GPU}
        self.assertEqual(onnx_policy("rocm", builds, set(), set()), ONNX_CPU)
        self.assertEqual(onnx_policy("nvidia", {ONNX_CPU}, set(), set()), ONNX_CPU)
        self.assertIsNone(onnx_policy("cpu", set(), {ONNX_CPU}, set()))
        self.assertIsNone(onnx_policy("nvidia", set(), builds, builds))

    @unittest.skipUnless(LINUX, "Linux Bash required")
    def test_disabled_nodes_in_shared_directory(self):
        self.installer(False)
        nodes = self.base / "custom_nodes"
        (nodes / ".disabled/One").mkdir(parents=True)
        (nodes / "Two.disabled").mkdir()
        (self.checkout / "custom_nodes").symlink_to(nodes)
        (self.root / "custom-nodes.txt").write_text("https://example.invalid/x/One.git\nhttps://example.invalid/x/Two.git\n")
        git = self.envdir / "bin/git"
        git.write_text('#!/bin/sh\necho "unexpected git invocation"\nexit 1\n')
        git.chmod(0o755)
        output = self.invoke("7")
        self.assertNotIn("unexpected git invocation", output)
        self.assertIn("One untouched", output)
        self.assertIn("Two.disabled untouched", output)

    def check_step_one(self, windows):
        self.installer(windows)
        # A Python-only run never needs the release API, including when offline.
        self.settings = self.settings.replace("DEFAULT_COMFYUI_VERSION=0.48.0", "DEFAULT_COMFYUI_VERSION=inherit")
        bindir = self.root / "pyenv/bin"
        bindir.mkdir(parents=True)
        self.env.update(PYENV_ROOT=str(bindir.parent), PATH=str(bindir) + os.pathsep + self.env["PATH"])
        for name, script in {
            "pyenv": 'case "$1" in versions) echo ' + platform.python_version() +
                     ';; which) echo "' + sys.executable + '";; init|local|rehash) exit 0;; *) exit 20;; esac',
            "pip": 'echo "unexpected outer pip"; exit 21',
        }.items():
            program = bindir / name
            program.write_text("#!/bin/sh\n" + script + "\n")
            program.chmod(0o755)
        self.settings = re.sub(r"(?m)^PYTHON_VERSION=.*$", "PYTHON_VERSION=3.12.999", self.settings)
        self.assertIn("uses Python", self.invoke("1", success=False))
        self.assertFalse(list(self.envdir.rglob("pip-*.dist-info")))
        self.settings = self.settings.replace("3.12.999", platform.python_version())
        wheel(self.root, "uv")
        self.assertNotIn("unexpected outer pip", self.invoke("1"))
        self.assertTrue(list(self.envdir.rglob("uv-1.0.dist-info")))

    @unittest.skipUnless(LINUX, "Linux Bash required")
    def test_linux_step_one_checks_venv_before_bootstrap(self):
        self.check_step_one(False)

    @unittest.skipUnless(LINUX and POWERSHELL, "PowerShell and the Linux pyenv stub required")
    def test_powershell_step_one_checks_venv_before_bootstrap(self):
        self.check_step_one(True)
