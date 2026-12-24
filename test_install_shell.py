import json
import os
import stat
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class Installation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "source tree"
        self.src.mkdir()
        self.prefix = self.root / "my tools"
        self.bin = self.prefix / "bin"
        for name in ("Makefile", "install_shell.py"):
            shutil.copy(Path(__file__).with_name(name), self.src)
        (self.src / "commands.txt").write_text("first\nsecond\n")
        for name in ("first", "second", "extra", "CCStmtP2tToCsv.pm", "poll_webcam.pm"):
            (self.src / name).write_text(name)

    def invoke(self, action="install", success=True):
        result = subprocess.run(["make", action, f"prefix={self.prefix}"],
                                cwd=self.src, capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return result.stderr

    def test_copies_modes_reinstall_and_removal(self):
        self.prefix.mkdir()
        (self.prefix / "local.commands").write_text("extra\n")
        self.invoke()
        self.invoke("verify")
        first = self.bin / "first"
        self.assertFalse(first.samefile(self.src / "first"))
        self.assertTrue(os.access(first, os.X_OK))
        self.assertFalse(os.access(self.bin / "CCStmtP2tToCsv.pm", os.X_OK))
        stamp = first.stat().st_mtime_ns
        self.invoke()
        self.assertEqual(first.stat().st_mtime_ns, stamp)
        (self.src / "first").write_text("new")
        self.assertEqual(first.read_text(), "first")
        self.invoke("verify", False)
        (self.src / "commands.txt").write_text("first\n")
        self.invoke()
        self.assertEqual(first.read_text(), "new")
        self.assertFalse((self.bin / "second").exists())
        self.assertTrue((self.bin / "extra").exists())
        (self.bin / "unrelated").touch()
        self.invoke("uninstall")
        self.invoke("uninstall")
        self.assertEqual(list(self.bin.iterdir()), [self.bin / "unrelated"])

    def test_collisions_fail_before_replacing_anything(self):
        self.bin.mkdir(parents=True)
        second = self.bin / "second"
        second.touch()
        self.invoke(success=False)
        self.assertFalse((self.bin / "first").exists())
        second.unlink()
        self.invoke()
        second.chmod(0o700)
        second.write_text("changed locally")
        (self.src / "first").write_text("updated")
        self.invoke(success=False)
        self.invoke("uninstall", False)
        self.assertEqual((self.bin / "first").read_text(), "first")
        self.assertEqual(second.read_text(), "changed locally")

    def test_upgrade_writable_install(self):
        self.invoke()
        notice = self.bin / "README"
        self.assertIn(str(self.src), notice.read_text())
        self.assertIn(str(self.prefix), notice.read_text())
        self.assertFalse((self.src / "README").exists())
        # Recreate the previous writable installation and its original manifest.
        record = self.prefix / "installed.json"
        old = json.loads(record.read_text())
        del old["README"]
        record.write_text(json.dumps(old))
        notice.unlink()
        for path in self.bin.iterdir():
            path.chmod(0o600 if path.suffix == ".pm" else 0o700)
        self.invoke("verify", False)
        self.invoke()
        self.invoke("verify")
        self.assertTrue(notice.is_file())
        for path in self.bin.iterdir():
            expected = 0o400 if path == notice or path.suffix == ".pm" else 0o500
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), expected, path.name)

    def test_protect_the_notice(self):
        self.bin.mkdir(parents=True)
        notice = self.bin / "README"
        notice.write_text("unrelated")
        self.invoke(success=False)
        self.assertEqual(notice.read_text(), "unrelated")
        notice.unlink()
        self.invoke()
        notice.chmod(0o600)
        notice.write_text("edited")
        self.invoke("verify", False)
        self.invoke(success=False)
        self.invoke("uninstall", False)
        self.assertEqual(notice.read_text(), "edited")
        self.assertTrue((self.bin / "first").exists())

    def test_reject_bad_sources_and_links(self):
        (self.src / "commands.txt").write_text("../first\n")
        self.invoke(success=False)
        (self.src / "commands.txt").write_text("first\n")
        self.bin.mkdir(parents=True, exist_ok=True)
        (self.bin / "first").symlink_to(self.root / "missing")
        self.invoke(success=False)
        self.assertTrue((self.bin / "first").is_symlink())

    def test_broken_local_list_cannot_retire_commands(self):
        self.prefix.mkdir()
        local = self.prefix / "local.commands"
        local.write_text("extra  # local only\n")
        self.invoke()
        local.unlink()
        local.symlink_to("missing")
        self.invoke(success=False)
        self.assertEqual((self.bin / "extra").read_text(), "extra")

    def test_resume_interrupted_install(self):
        self.invoke()
        (self.prefix / "installed.json").rename(self.prefix / ".pending.json")
        (self.bin / "first").unlink()
        self.invoke("verify", False)
        self.invoke()
        self.invoke("verify")
