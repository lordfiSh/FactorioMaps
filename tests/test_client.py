"""Exercise the actual log-reader process with a failing standalone client."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import updateLib


@unittest.skipIf(os.name == "nt", "The test client uses a POSIX shebang")
class ClientExitTest(unittest.TestCase):
    def runClient(self, commands):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            (home / "saves").mkdir()
            (home / "saves/world.zip").touch()
            mod = home / "mods/FactorioMaps"
            (mod / "web/lib").mkdir(parents=True)
            (mod / "web/lib/VERSION").write_text(str(updateLib.CURRENTVERSION))
            root = Path(__file__).resolve().parents[1]
            for filename in ("auto.py", "crop.py", "zoom.py", "ref.py", "progress.py", "updateLib.py"):
                shutil.copy(root / filename, mod)
            if (root / "mozjpeg").is_dir():
                (mod / "mozjpeg").symlink_to(root / "mozjpeg", target_is_directory=True)

            game = home / "factorio"
            game.write_text(
                f"#!{sys.executable}\n"
                "print('   0.000 2026-12-31 16:13:29; Factorio 2.1.17 (build 87315, linux64, full)', flush=True)\n"
                + commands, encoding="utf-8"
            )
            game.chmod(0o755)
            # A leaked pipe writer would leave the parent blocked in cleanup.
            # Bound the whole command, including both subprocesses.
            result = subprocess.run(
                [sys.executable, "auto.py", "--factorio", str(game), "--no-update", "--dayonly", "world"],
                cwd=mod, env=dict(os.environ, FACTORIO_USER_DIR=str(home)), timeout=15,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Disabling FactorioMaps mod", result.stdout)
            return result.stderr

    def test_dependency_dialog_is_terminated_and_the_reason_survives(self):
        message = self.runClient(
            "import time\n"
            "print('   2.827 Failed to load mods:')\n"
            "print('• better-victory-screen')\n"
            "print('    • Dependency base >= 2.1.20 is not satisfied (active: base 2.1.17)', flush=True)\n"
            "time.sleep(20)\n"
        )
        self.assertIn("better-victory-screen", message)
        self.assertIn("Dependency base >= 2.1.20 is not satisfied", message)

    def test_exit_without_a_fatal_log_line_does_not_wait_for_latest_txt(self):
        message = self.runClient("raise SystemExit(42)\n")
        self.assertIn("Factorio exited (code 42)", message)
