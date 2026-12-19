import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from zipfile import ZipFile


REPO = Path(__file__).resolve().parent
FILTER = "mv_calibre_junk"  # spelling-ok
JUNK = "_calibre_junk"  # spelling-ok


class LiteralPathTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.bin = self.root / "bin"
        self.cwd = self.root / "work"
        self.home = self.root / "home"
        self.previous = self.root / "previous"
        for path in [self.bin, self.cwd, self.home, self.previous]:
            path.mkdir()
        self.env = dict(
            PATH=os.pathsep.join([str(self.bin), str(REPO), os.environ["PATH"]]),
            HOME=str(self.home), OLDPWD=str(self.previous), CDPATH=str(self.home),
            GIT_CONFIG_NOSYSTEM="1", LC_ALL="C",
        )

    def stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/bash\n" + body + "\n")
        path.chmod(0o755)

    def command(self, *args, success=True):
        p = subprocess.run(args, cwd=self.cwd, env=self.env, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=15)
        self.assertEqual(p.returncode == 0, success, p.stdout + p.stderr)
        return p.stdout

    def archive(self, name):
        with ZipFile(self.cwd / name, "w") as z:
            z.writestr("folder/track.epub", b"book")
            z.writestr("junk.txt", b"discard")
        return (self.cwd / name).read_bytes()

    def test_eb_cleans_only_the_new_extraction_directory(self):
        self.stub(FILTER, f"mkdir {JUNK}")
        sentinels = [self.home, self.previous, self.cwd, self.home / "Book"]
        for where in sentinels:
            (where / JUNK).mkdir(parents=True)
            (where / JUNK / "keep").write_text("keep")
            (where / "keep.txt").write_text("keep")
        for stem in ["-P", "-L", "-", "-Book", "Book"]:
            name = stem + ".zip"
            original = self.archive(name)
            self.command("eb", "--", name)
            self.assertEqual((self.cwd / (stem + ".epub")).read_bytes(), b"book")
            self.assertEqual((self.cwd / "_consumed" / name).read_bytes(), original)
            self.assertFalse((self.cwd / stem).exists())
        for where in sentinels:
            self.assertEqual((where / "keep.txt").read_text(), "keep")
            self.assertEqual((where / JUNK / "keep").read_text(), "keep")

    def test_eb_does_not_follow_existing_directory_symlinks(self):
        self.archive("Book.zip")
        (self.cwd / "Book").symlink_to(self.home, target_is_directory=True)
        (self.home / "keep.txt").write_text("keep")
        self.command("eb", "./Book.zip", success=False)
        self.assertTrue((self.cwd / "Book.zip").exists())
        self.assertEqual((self.home / "keep.txt").read_text(), "keep")

    def test_eb_can_extract_an_epub_without_the_optional_filter(self):
        self.stub(FILTER, "exit 1")
        self.archive("Book.zip")
        self.command("eb", "Book.zip")
        self.assertEqual((self.cwd / "Book.epub").read_bytes(), b"book")

    def test_eb_handles_literal_wildcards_and_reports_failed_batch_items(self):
        self.stub(FILTER, "exit 0")
        self.archive("*.zip")
        with ZipFile(self.cwd / "Other.zip", "w") as z:
            z.writestr("other.pdf", b"other")
        self.command("eb", "missing.zip", "./*.zip", success=False)
        self.assertTrue((self.cwd / "*.epub").is_file())
        self.assertFalse((self.cwd / "*.pdf").exists())
        self.assertTrue((self.cwd / "Other.zip").exists())

    def sandbox(self, project, success=True):
        (self.cwd / "-plan").write_text("plan")
        (self.cwd / "-L").mkdir(exist_ok=True)
        return self.command("claude-sandbox-persistent.sh", "-plan", "-L", project, success=success)

    def test_launcher_uses_requested_paths_and_only_initializes_empty_repos(self):
        self.stub("podman", '''
case "$1" in
    build) cat >/dev/null ;;
    container) exit 1 ;;
    run) printf '%s\\n' "$@" > mounts ;;
    *) exit 2 ;;
esac''')
        project = self.cwd / "-P"
        project.mkdir()
        (project / "keep").touch()
        self.sandbox("-P")
        self.assertFalse((project / ".git").exists())
        args = (self.cwd / "mounts").read_text().splitlines()
        self.assertIn(f"{project}:/workspace/new-implementation-repo:rw", args)
        self.assertIn(f"{self.cwd}/-L:/workspace/current-implementation:ro", args)
        self.assertIn(f"{self.cwd}/-plan:/workspace/CLAUDE.md:ro", args)
        self.sandbox("-")
        self.assertTrue((self.cwd / "-/.git").is_dir())

    def test_launcher_stops_on_listing_failure(self):
        self.stub("find", "exit 1")
        self.stub("podman", "touch invoked")
        self.sandbox("new", success=False)
        self.assertFalse((self.cwd / "new/.git").exists())
        self.assertFalse((self.cwd / "invoked").exists())

    def test_launcher_checks_saved_mounts_before_reuse(self):
        self.stub("podman", '''
case "$1 $2" in
    "build "*) cat >/dev/null ;;
    "container exists") exit 0 ;;
    "container inspect")
        case "$4" in
            *CLAUDE.md*) echo "$PWD/-plan/" ;;
            *current-implementation*) echo "$PWD/-L/" ;;
            *new-implementation-repo*) echo "$PROJECT/" ;;
            *.current-impl-diffs*) echo "$PWD/.current-impl-diffs-new/" ;;
            *claude-phase*) echo "$PWD/.claude-state-new.json/" ;;
            *) exit 1 ;;
        esac ;;
    "ps "*) exit 0 ;;
    *) echo "$1" > action ;;
esac''')
        self.env["PROJECT"] = str(self.home)
        self.sandbox("new", success=False)
        self.assertFalse((self.cwd / "action").exists())
        self.env["PROJECT"] = str(self.cwd / "new")
        self.sandbox("new")
        self.assertEqual((self.cwd / "action").read_text().strip(), "start")

    @unittest.skipUnless(shutil.which("git-lfs"), "requires Git LFS")
    def test_lfs_restores_only_the_named_files_and_preserves_later_edits(self):
        self.command("git", "init", "-q")
        self.command("git", "lfs", "install", "--local")
        (self.cwd / ".gitattributes").write_text("*.dat filter=lfs diff=lfs merge=lfs -text\n")
        names = ["*.dat", "-Book.dat", " spaced.dat", "mixed.dat", "Å.dat"]
        for name in names + ["Other.dat", "spaced.dat"]:
            (self.cwd / name).write_text("original")
        self.command("git", "add", ".")
        self.command("git", "-c", "user.name=test", "-c", "user.email=test@local",
                     "commit", "-qm", "test")
        # Stage ordinary Git blobs with exactly the content of the LFS objects.
        self.command("git", "--literal-pathspecs", "-c", "filter.lfs.process=",
                     "-c", "filter.lfs.clean=cat", "-c", "filter.lfs.required=false",
                     "add", "--renormalize", "--", *names)
        edits = ["Other.dat", "spaced.dat", "mixed.dat"]
        for name in edits:
            (self.cwd / name).write_text("edited")
        self.command("git-restore-lfs")
        self.assertEqual(self.command("git", "diff", "--cached", "--name-only"), "")
        for name in edits:
            self.assertEqual((self.cwd / name).read_text(), "edited")

    @unittest.skipUnless(shutil.which("git-lfs"), "requires Git LFS")
    def test_lfs_quoted_filename_cannot_select_another_file(self):
        self.command("git", "init", "-q")
        self.command("git", "lfs", "install", "--local")
        (self.cwd / ".gitattributes").write_text("*.dat filter=lfs diff=lfs merge=lfs -text\n")
        unusual = self.cwd / "a\tb.dat"
        other = self.cwd / r'"a\tb.dat"'
        unusual.write_text("original")
        other.write_text("other")
        self.command("git", "add", ".")
        self.command("git", "-c", "user.name=test", "-c", "user.email=test@local",
                     "commit", "-qm", "test")
        self.command("git", "-c", "filter.lfs.process=", "-c", "filter.lfs.clean=cat",
                     "-c", "filter.lfs.required=false", "add", "--renormalize", "--", unusual.name)
        other.write_text("staged edit")
        self.command("git", "add", "--", other.name)
        self.command("git-restore-lfs", success=False)
        self.assertEqual(self.command("git", "show", ":" + other.name), "staged edit")
        self.cwd = self.cwd / "sub"
        self.cwd.mkdir()
        self.command("git-restore-lfs", success=False)
        self.assertEqual(self.command("git", "show", ":" + other.name), "staged edit")
        self.assertEqual(other.read_text(), "staged edit")

    def test_lfs_failure_does_not_fall_through_to_worktree_restore(self):
        self.stub("git", '''
if [[ $1 == -c ]]; then shift 2; fi
case "$1" in
    lfs) printf 'Objects to be committed:\\n\\tfile (LFS: a -> Git: a)\\nObjects not staged for commit:\\n\\tfile (LFS: a -> File: a)\\n' ;;
    status) exit 0 ;;
    *) echo "$*" >> attempts; exit 1 ;;
esac''')
        self.command("git-restore-lfs", success=False)
        self.assertEqual((self.cwd / "attempts").read_text().splitlines(),
                         ["--literal-pathspecs restore --staged -- file"])
