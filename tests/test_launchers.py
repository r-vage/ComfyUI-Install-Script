"""Run step 12 in temporary shell profiles, then invoke the generated commands."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import venv


ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")


class LauncherTests(unittest.TestCase):
    def exercise_launchers(self, windows):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "AI's files"
            venv_dir = base / "comfy_env"
            venv.EnvBuilder(with_pip=False).create(venv_dir)
            python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            site = Path(subprocess.check_output(
                [str(python), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True
            ).strip())
            # Capture the real command lines without starting ComfyUI or installing a package.
            recorder = (
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "with Path(os.environ['COMFY_TEST_CALLS']).open('a') as out:\n"
                "    print(json.dumps(sys.argv[1:]), file=out)\n"
            )
            (site / "uv.py").write_text(recorder + "sys.exit(int(os.environ.get('COMFY_PIN_EXIT', 0)))\n")
            checkout = base / "ComfyUI_0.46.0"
            checkout.mkdir()
            (checkout / "main.py").write_text(recorder)

            scripts = root / "installer"
            scripts.mkdir()
            name = "install_comfy_env_win.ps1" if windows else "install_comfy_env.sh"
            shutil.copy(ROOT / name, scripts / name)
            shutil.copy(ROOT / "installer_support.py", scripts)
            settings = (ROOT / "config").read_text(encoding="utf-8")
            calls = root / "calls"
            env = dict(os.environ, COMFY_TEST_CALLS=str(calls), COMFY_TEST_VENV=str(venv_dir))
            profile_dir = root / "profiles"
            profile_dir.mkdir()
            if windows:
                script = root / "run.ps1"
                base_value = str(base) if os.name == "nt" else "D:\\" + base.name
                startup = "" if os.name == "nt" else "New-PSDrive D FileSystem $PSScriptRoot | Out-Null\n"
                if os.name != "nt":
                    win_bin = venv_dir / "Scripts"
                    win_bin.mkdir()
                    (win_bin / "python.exe").symlink_to(python)
                    (win_bin / "Activate.ps1").write_text(
                        "$env:VIRTUAL_ENV = $env:COMFY_TEST_VENV\n"
                        "$env:PATH = (Join-Path $env:VIRTUAL_ENV bin) + [IO.Path]::PathSeparator + $env:PATH\n"
                    )
                profile = profile_dir / "profile.ps1"
                unrelated = "$MySetting = 123\nfunction KeepMe {\n    'important'\n}\n"
                original = "function comfy1 { 'old' }\n" + unrelated
                profile.write_text(original, encoding="utf-8")
                startup += (
                    "$PROFILE = Join-Path $PSScriptRoot 'profiles/current.ps1'\n"
                    "$PROFILE | Add-Member NoteProperty CurrentUserAllHosts (Join-Path $PSScriptRoot 'profiles/profile.ps1')\n"
                )
                script.write_text(startup + "& (Join-Path $PSScriptRoot 'installer/" + name + "')\nexit $LASTEXITCODE\n")
                install = [POWERSHELL, "-NoProfile", "-File", str(script)]
                session = startup.replace("$PSScriptRoot", "$env:COMFY_TEST_ROOT")
                launch = [POWERSHELL, "-NoProfile", "-Command", session
                          + ". $PROFILE.CurrentUserAllHosts\ncomfy1 --runtime 'extra value'\nexit $LASTEXITCODE"]
                launch_file = [POWERSHELL, "-NoProfile", "-Command", session
                               + "& $env:COMFY_TEST_LAUNCHER --runtime 'extra value'\nexit $LASTEXITCODE"]
                env["COMFY_TEST_ROOT"] = str(root)
                standalone = [base / name for name in ("comfy1.ps1", "comfy1.bat", "envact.bat")]
            else:
                base_value = str(base)
                env.update(HOME=str(profile_dir), SHELL="/bin/bash")
                profile = profile_dir / ".bashrc"
                profile.write_text("alias comfy='echo older checkout'\nalias comfy1=old_wrapper\nalias python=false\n")
                zsh_profile = profile_dir / ".zshrc"
                zsh_profile.write_text("alias python=false\n")
                fish_profile = profile_dir / ".config/fish/config.fish"
                fish_profile.parent.mkdir(parents=True)
                fish_profile.touch()
                install = ["bash", str(scripts / name)]
                launch = ["bash", "--noprofile", "--norc", "-O", "expand_aliases", "-c",
                          'source "$1"\ncomfy1 --runtime "extra value"', "alias-test", str(profile)]
                standalone = [base / "start_comfy1.sh"]
                launch_file = [str(standalone[0]), "--runtime", "extra value"]

            env["COMFY_TEST_LAUNCHER"] = str(standalone[0])
            for key, value in {
                "BASE_PATH": base_value, "DEFAULT_ALIAS": "comfy1", "DEFAULT_COMFYUI_VERSION": "0.46.0",
                "DEFAULT_FRONTEND_VERSION": "1.59.6", "INSTALL_COMFYUI_FRONTEND": "true",
                "PIN_FRONTEND_VERSION_IN_ALIAS": "true", "CREATE_LAUNCHER_FILES": "true",
                "PYTORCH_VERSION": "2.10.0", "PYTORCH_WHEEL_VARIANT": "cpu",
                "COMFYUI_LAUNCH_ARGS": "--label \"artist's work\" '$literal'",
            }.items():
                settings = re.sub(rf"^{key}=.*$", lambda _: f"{key}={value}", settings, flags=re.M)
            config = scripts / "config"
            expected_args = ["--cpu", "--label", "artist's work", "$literal", "--runtime", "extra value"]
            pin_python = base_value + r"\comfy_env\Scripts\python.exe" if windows else str(python)
            expected_pin = ["pip", "install", "-q", "--no-deps", "--python", pin_python,
                            "comfyui-frontend-package==1.59.6"]

            def generate(options, success=True, answers="s\n12\ny\n"):
                config.write_text(options, encoding="utf-8")
                result = subprocess.run(install, cwd=root, env=env, input=answers,
                                        capture_output=True, text=True, errors="replace", timeout=30)
                self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
                if success:
                    summary = result.stdout.split("Available start methods for the configured checkout:")[-1]
                    [manual] = [line for line in summary.splitlines() if "python main.py " in line]
                    self.assertEqual(manual.count("--cpu"), int("PYTORCH_WHEEL_VARIANT=cpu" in options))
                    self.assertIn("'$literal'", manual)

            def invoke(command, pin_exit=0):
                calls.write_text("")
                result = subprocess.run(command, cwd=root, env=dict(env, COMFY_PIN_EXIT=str(pin_exit)),
                                        capture_output=True, text=True, errors="replace", timeout=30)
                self.assertEqual(result.returncode, pin_exit, result.stdout + result.stderr)
                return [json.loads(line) for line in calls.read_text().splitlines()]

            off = settings.replace("CREATE_LAUNCHER_FILES=true", "CREATE_LAUNCHER_FILES=false")
            generate(off)
            self.assertFalse(any(file.exists() for file in standalone))
            self.assertIn(expected_pin[-1], profile.read_text(encoding="utf-8-sig"))
            self.assertEqual(invoke(launch), [expected_pin, expected_args])
            self.assertEqual(invoke(launch, pin_exit=23), [expected_pin])
            if windows:
                self.assertIn(unrelated, profile.read_text(encoding="utf-8-sig"))
                [backup] = profile_dir.glob("profile.ps1.comfy-*.bak")
                self.assertEqual(backup.read_text(encoding="utf-8"), original)
            else:
                self.assertIn("alias comfy1='source ", profile.read_text())
                self.assertIn("alias comfy='echo older checkout'", profile.read_text())
                self.assertIn(expected_pin[-1], fish_profile.read_text())
                if shutil.which("fish"):
                    shell = ["fish", "--no-config", "-c", 'source "$argv[1]"; comfy1 --runtime "extra value"', str(fish_profile)]
                    self.assertEqual(invoke(shell), [expected_pin, expected_args])
                if shutil.which("zsh"):
                    # Parse the invocation after the profile has defined its alias, as at a prompt.
                    invocation = root / "invoke.zsh"
                    invocation.write_text("comfy1 --runtime 'extra value'\n")
                    shell = ["zsh", "-f", "-c", 'source "$1" && source "$2"', "alias-test", str(zsh_profile), str(invocation)]
                    self.assertEqual(invoke(shell), [expected_pin, expected_args])

            # Missing key in an older config has the same behavior as true.
            generate(settings.replace("CREATE_LAUNCHER_FILES=true\n", ""))
            self.assertTrue(all(file.is_file() for file in standalone))
            self.assertEqual(invoke(launch_file), [expected_pin, expected_args])
            self.assertEqual(invoke(launch_file, pin_exit=23), [expected_pin])
            saved = [file.read_bytes() for file in standalone]
            generate(off.replace("PIN_FRONTEND_VERSION_IN_ALIAS=true", "PIN_FRONTEND_VERSION_IN_ALIAS=false"))
            self.assertEqual([file.read_bytes() for file in standalone], saved)
            self.assertEqual(invoke(launch), [expected_args])
            generate(off.replace("COMFYUI_LAUNCH_ARGS=", "COMFYUI_LAUNCH_ARGS=--cpu "))
            self.assertEqual(invoke(launch), [expected_pin, expected_args])
            before = profile.read_bytes()
            generate(off.replace("COMFYUI_LAUNCH_ARGS=", "COMFYUI_LAUNCH_ARGS=--highvram "), False)
            self.assertEqual(profile.read_bytes(), before)
            generate(off.replace("PYTORCH_WHEEL_VARIANT=cpu", "PYTORCH_WHEEL_VARIANT=cu130"))
            self.assertEqual(invoke(launch), [expected_pin, expected_args[1:]])

            requirements = checkout / "requirements.txt"
            requirements.write_text(
                "ComfyUI_frontend_package == 7.8.9 ; python_version >= '3'  # checkout pin\n"
                "comfyui-frontend-package==6.5.4 ; python_version < '3'\n", encoding="utf-8-sig")
            inherit = settings.replace("DEFAULT_FRONTEND_VERSION=1.59.6", "DEFAULT_FRONTEND_VERSION=inherit")
            # Switch from a manual version in Easy mode. The launcher gets the
            # exact version but the saved config should follow future releases.
            previous = settings.replace("DEFAULT_COMFYUI_VERSION=0.46.0", "DEFAULT_COMFYUI_VERSION=0.45.0")
            defaults = "\n\n0.46.0\n" + "\n" * (2 if windows else 3)  # Linux also asks about the CUDA toolkit.
            generate(previous, answers=defaults + "inherit\n\ncomfy1\n" + "\n" * 6 + "12\ny\ny\n")
            saved_config = config.read_text(encoding="utf-8")
            self.assertIn("DEFAULT_FRONTEND_VERSION=inherit\n", saved_config)
            self.assertIn("DEFAULT_COMFYUI_VERSION=0.46.0\n", saved_config)
            resolved_pin = [*expected_pin[:-1], "comfyui-frontend-package==7.8.9"]
            self.assertEqual(invoke(launch), [resolved_pin, expected_args])
            self.assertEqual(invoke(launch_file), [resolved_pin, expected_args])
            requirements.write_text("comfyui-frontend-package==8.0.0\n")
            generate(inherit.replace("DEFAULT_FRONTEND_VERSION=inherit\n", ""))
            self.assertEqual(invoke(launch)[0][-1], "comfyui-frontend-package==8.0.0")

            # Only the disposable environment sees this simulated GitHub endpoint.
            # Each run must look up the latest release once and save the policy.
            for key in ("UV_OFFLINE", "PIP_NO_INDEX", "UV_NO_INDEX"):
                env.pop(key, None)
            lookups = root / "latest-lookups"
            env.update(TEST_LOOKUPS=str(lookups), TEST_TAG="v0.46.0")
            (site / "sitecustomize.py").write_text(
                "import io, json, os, urllib.request\n"
                "def latest(url, timeout):\n"
                "    assert url.endswith('/ComfyUI/releases/latest')\n"
                "    with open(os.environ['TEST_LOOKUPS'], 'a') as log: log.write('x')\n"
                "    data = dict(tag_name=os.environ['TEST_TAG'], draft=False, prerelease=False)\n"
                "    response = io.BytesIO(json.dumps(data).encode())\n"
                "    response.status, response.headers = 200, {}\n"
                "    return response\n"
                "urllib.request.urlopen = latest\n"
            )
            answers = defaults.replace("0.46.0", "inherit") + "inherit\n\ncomfy1\n" + "\n" * 6 + "12\ny\ny\n"
            generate(settings, answers=answers)
            automatic = config.read_text(encoding="utf-8")
            self.assertIn("DEFAULT_COMFYUI_VERSION=inherit\n", automatic)
            self.assertIn("DEFAULT_FRONTEND_VERSION=inherit\n", automatic)
            self.assertEqual(invoke(launch_file)[0][-1], "comfyui-frontend-package==8.0.0")
            env["TEST_TAG"] = "v0.47.0"
            newer = base / "ComfyUI_0.47.0"
            newer.mkdir()
            (newer / "requirements.txt").write_text("comfyui-frontend-package==8.1.0\n")
            (newer / "main.py").write_text(recorder)
            generate(automatic)
            self.assertEqual(invoke(launch_file)[0][-1], "comfyui-frontend-package==8.1.0")
            self.assertIn("ComfyUI_0.47.0", standalone[0].read_text(encoding="utf-8-sig"))
            before = [file.read_bytes() for file in [profile, *standalone]]
            env["TEST_TAG"] = "v0.48.0"  # No local checkout for this tag.
            generate(automatic, False)
            env["UV_OFFLINE"] = "1"
            generate(automatic, False)
            self.assertEqual([file.read_bytes() for file in [profile, *standalone]], before)
            self.assertEqual(lookups.read_text(), "xxx")

            requirements.write_text("comfyui-frontend-package>=9.0.0\n")
            before = [file.read_bytes() for file in [profile, *standalone]]
            generate(inherit, False)
            self.assertEqual([file.read_bytes() for file in [profile, *standalone]], before)
            generate(inherit.replace("PIN_FRONTEND_VERSION_IN_ALIAS=true", "PIN_FRONTEND_VERSION_IN_ALIAS=false"))
            self.assertEqual(invoke(launch), [expected_args])
            generate(inherit.replace("INSTALL_COMFYUI_FRONTEND=true", "INSTALL_COMFYUI_FRONTEND=false"))
            self.assertEqual(invoke(launch_file), [expected_args])
            if windows:
                self.assertIn(unrelated, profile.read_text(encoding="utf-8-sig"))
                for unsafe in (b"function comfy1 {\n", b"function comfy1 {}\nfunction Comfy1 {}\n"):
                    profile.write_bytes(unsafe)
                    generate(off, False)
                    self.assertEqual(profile.read_bytes(), unsafe)

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bash"), "Linux Bash required")
    def test_bash(self):
        self.exercise_launchers(False)

    @unittest.skipUnless(POWERSHELL, "PowerShell required")
    def test_powershell(self):
        self.exercise_launchers(True)
