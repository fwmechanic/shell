import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import wave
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

    def test_archive_check_does_not_repack_a_failed_listing(self):
        self.stub("zf", 'echo "$1" >> repacked')
        (self.cwd / "sub").mkdir()
        for name in ["-Book", "sub/-Book", "sub/Other"]:
            with ZipFile(self.cwd / (name + ".zip"), "w") as z:
                z.writestr("-Book/", b"")
                z.writestr("-Book/song.mp3", b"song")
        (self.cwd / "broken.zip").write_text("broken")
        with ZipFile(self.cwd / " Space.zip", "w") as z:
            z.writestr(" Space/", b"")
        self.command("abzipok", "broken.zip", "-Book.zip", "sub/-Book.zip", " Space.zip",
                     "sub/Other.zip", success=False)
        self.assertEqual((self.cwd / "repacked").read_text(), "sub/Other.zip\n")

    def test_7zwrap_keeps_switches_and_extracts_only_literal_names(self):
        for name, member in [("-Book.zip", "first"), ("*.zip", "second"), ("other.zip", "third")]:
            with ZipFile(self.cwd / name, "w") as z:
                z.writestr(member, b"payload")
        self.command("7zwrap", "x", "-y", "-Book.zip")
        self.command("7zwrap", "-y", "x", "-spd", "--", "*.zip")
        for name in ["first", "second"]:
            self.assertEqual((self.cwd / name).read_bytes(), b"payload")
        self.assertFalse((self.cwd / "third").exists())
        self.assertEqual({p.name for p in (self.cwd / "_consumed").iterdir()},
                         {"*.zip", "-Book.zip"})
        self.assertEqual(list(self.cwd.glob("*.err")), [])

    def test_7zwrap_and_mp3_propagate_batch_failures(self):
        self.stub("m3u", "touch playlist")
        (self.cwd / "-bad.rar").write_text("broken")
        with ZipFile(self.cwd / "ok.rar", "w") as z:
            z.writestr("song.mp3", b"song")
        self.command("mp3", success=False)
        self.assertFalse((self.cwd / "playlist").exists())
        self.assertTrue((self.cwd / "-bad.rar.err").is_file())
        self.assertTrue((self.cwd / "-bad.rar").is_file())
        self.assertTrue((self.cwd / "_consumed/ok.rar").is_file())

    def test_7zwrap_does_not_replace_a_consumed_file(self):
        self.archive("Book.zip")
        (self.cwd / "_consumed").mkdir()
        saved = self.cwd / "_consumed/Book.zip"
        saved.write_text("original")
        self.command("7zwrap", "x", "Book.zip", success=False)
        self.assertEqual(saved.read_text(), "original")
        self.assertTrue((self.cwd / "Book.zip").is_file())

    def test_archive_logs_do_not_overwrite_neighbors_or_extracted_files(self):
        with ZipFile(self.cwd / "-Book.zip", "w") as z:
            z.writestr("-Book.zip.out", b"member")
        (self.cwd / "-Book.zip.err").write_text("unrelated")
        self.command("7zwrap", "x", "-Book.zip")
        self.assertEqual((self.cwd / "-Book.zip.out").read_bytes(), b"member")
        self.assertEqual((self.cwd / "-Book.zip.err").read_text(), "unrelated")

    def test_7zx_processes_each_literal_rar_once(self):
        self.stub("7z", 'printf "%s\\n" "$*" >> calls')
        self.command("7zx")
        self.assertFalse((self.cwd / "calls").exists())
        (self.cwd / "*.rar").touch()
        (self.cwd / "-Book name.rar").touch()
        self.command("7zx")
        self.assertCountEqual((self.cwd / "calls").read_text().splitlines(),
                              ["x -spd -- ./*.rar", "x -spd -- ./-Book name.rar"])

    def test_tags_use_literal_names_in_lists_and_single_file_mode(self):
        (self.home / ".ctags").touch()
        (self.cwd / "-Zed.ts").write_text("export function testFn() {}\n")
        for tool in ["tagr", "tagts"]:
            self.command(tool)
            tags = (self.cwd / ".k_edit_tags").read_text()
            self.assertEqual(tags.count("testFn\t-Zed.ts\t"), 1)
        self.command("tagts", "one", "-Zed.ts")
        self.assertIn("testFn\t-Zed.ts\t", (self.cwd / ".k_edit_tags.original").read_text())

    def test_tags_preserve_the_index_on_ctags_or_background_failure(self):
        index = self.cwd / ".k_edit_tags"
        index.write_text("old index")
        (self.cwd / "source.ts").touch()
        self.stub("ctags", "exit 2")
        for tool in ["tagr", "tagts"]:
            self.command(tool, "true", success=False)
            self.assertEqual(index.read_text(), "old index")
            self.command(tool, success=False)
            self.assertEqual(index.read_text(), "old index")
        self.stub("ctags", "exit 0")
        self.stub("ts_tagger", "exit 3")
        self.command("tagts", success=False)
        self.assertEqual(index.read_text(), "old index")
        self.assertEqual(list(self.cwd.glob(".k_edit_tags.*")), [])

    def test_tagts_follows_linked_sdk_roots(self):
        (self.cwd / "app.ts").touch()
        (self.cwd / "node_modules").mkdir()
        sdk = self.root / "sdk"
        sdk.mkdir()
        (sdk / "library.ts").write_text("export function fromSdk() {}\n")
        (self.cwd / "node_modules/openai").symlink_to(sdk, target_is_directory=True)
        self.command("tagts")
        self.assertIn("fromSdk\tnode_modules/openai/library.ts", (self.cwd / ".k_edit_tags").read_text())

    def test_tags_reject_line_breaks_without_truncating_index(self):
        (self.home / ".ctags").touch()
        (self.cwd / "x\n-Zed.ts").touch()
        index = self.cwd / ".k_edit_tags"
        index.write_text("old index")
        for tool in ["tagr", "tagts"]:
            self.command(tool, success=False)
            self.assertEqual(index.read_text(), "old index")

    def test_schk_distinguishes_clean_lint_and_invocation_failures(self):
        self.stub("edittempsync", 'cat -- "$1"')
        path = self.cwd / "-Book.sh"
        path.write_text("#!/bin/bash\nexit 0\n")
        self.assertIn("clean:", self.command("schk", "-s", "bash", path.name))
        path.write_text("#!/bin/bash\necho $1\n")
        self.assertIn("SC2086", self.command("schk", path.name, success=False))
        self.assertNotIn("clean:", self.command("schk", "--bad-option", path.name, success=False))

    def test_audio_conversions_preserve_the_stem_and_report_failures(self):
        with wave.open(str(self.cwd / "-Book.wav"), "wb") as f:
            f.setparams((1, 2, 16000, 0, "NONE", ""))
            f.writeframes(bytes(3200))
        for tool, src, dest in [
            ("to_aac", "-Book.wav", "-Book.aac"),
            ("aactoaacADTS", "-Book.aac", "-Book.adts.aac"),
            ("to_16khzwav", "./-Book.wav", "-Book.16khz.wav"),
        ]:
            self.command(tool, "missing.wav", src, success=False)
            self.assertGreater((self.cwd / dest).stat().st_size, 0)
        self.assertEqual(list(self.cwd.glob(".*")), [])

    def test_audio_converters_refuse_to_write_through_input_aliases(self):
        self.stub("ffmpeg", "touch invoked")
        track = self.cwd / "audio.aac"
        track.write_bytes(b"original")
        (self.cwd / "audio.adts.aac").symlink_to(track)
        os.link(track, self.cwd / "audio.16khz.wav")
        for tool in ["to_aac", "aactoaacADTS", "to_16khzwav"]:
            self.command(tool, track.name, success=False)
        self.assertFalse((self.cwd / "invoked").exists())
        self.assertEqual(track.read_bytes(), b"original")

    def test_audio_input_is_a_filename_even_with_a_protocol_prefix(self):
        self.stub("ffmpeg", 'printf "%s" "$2" > input-name')
        (self.cwd / "file:audio.wav").touch()
        for tool in ["to_aac", "aactoaacADTS", "to_16khzwav"]:
            self.command(tool, "file:audio.wav")
            self.assertEqual((self.cwd / "input-name").read_text(), "./file:audio.wav")

    def start_rebase(self):
        self.env.update(GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@local",
                        GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="test@local",
                        GIT_SEQUENCE_EDITOR="edit-first")
        self.stub("edit-first", """sed -i '1s/^pick /edit /' "$1" """)
        self.command("git", "init", "-q")
        self.command("git", "commit", "-qm", "base", "--allow-empty")
        (self.cwd / "file").write_text("data")
        self.command("git", "add", "file")
        self.command("git", "commit", "-qm", "subject", "-m", "second paragraph")
        self.command("git", "rebase", "-i", "HEAD^")
        return self.command("git", "rev-parse", "HEAD").strip()

    def test_rebase_saves_message_and_note_before_reset(self):
        head = self.start_rebase()
        self.command("git-split-rebase-commit", "-message file")
        saved = (self.cwd / "-message file").read_text().strip()
        self.assertEqual(saved, "subject\n\nsecond paragraph")
        self.assertIn(saved, self.command("git", "notes", "show", head))
        self.assertEqual(self.command("git", "log", "-1", "--format=%s").strip(), "base")
        self.assertEqual((self.cwd / "file").read_text(), "data")

    def test_rebase_does_not_reset_if_the_file_or_note_cannot_be_saved(self):
        head = self.start_rebase()
        self.command("git-split-rebase-commit", "missing/file", success=False)
        self.command("git", "notes", "add", "-m", "existing", head)
        self.command("git-split-rebase-commit", "-message", success=False)
        self.assertEqual(self.command("git", "rev-parse", "HEAD").strip(), head)
        self.assertEqual(self.command("git", "notes", "show", head).strip(), "existing")

    def test_burniso_validates_before_write_and_stops_on_failure(self):
        # Only the regular test file stands in for a block device. No sudo commands run.
        self.env.update(ISO="-image.iso", DEV="-device")
        image = self.cwd / "-image.iso"
        device = self.cwd / "-device"
        image.touch()
        device.touch()
        self.stub("lsblk", 'echo "$DEV"')
        self.stub("sudo", 'echo "$*" >> calls; [[ $1 != "$FAIL" ]]')
        script = '''
test() {
    if [[ $1 == -b && $2 == "$DEV" ]]; then builtin test -f "$2"
    else builtin test "$@"; fi
}
source burniso
'''
        calls = self.cwd / "calls"
        self.command("bash", "-c", script, success=False)
        self.assertFalse(calls.exists())
        image.write_bytes(b"iso")
        self.env["FAIL"] = "dd"
        self.command("bash", "-c", script, success=False)
        self.assertEqual(calls.read_text().splitlines(), [f"dd if={image} of={device} bs=4M status=progress conv=fsync"])
        self.env["FAIL"] = ""
        self.command("bash", "-c", script)
        self.assertIn(f"cmp -n 3 -- {image} {device}", calls.read_text().splitlines())

    def test_installer_resolves_a_dash_leading_source(self):
        # Redirect both system paths into the fixture and intercept privileged tools.
        source = (REPO / "mirror4k-install-systemd").read_text()
        for target in ("/usr/local/bin", "/etc/systemd/system"):
            source = source.replace(target, str(self.cwd) + target)
        (self.cwd / "installer").write_text(source)
        (self.cwd / "--remove").write_text("requested script")
        self.env["INSTALLER_LOG_FILE"] = "-log"
        self.stub("id", "echo 0")
        self.stub("systemctl", 'echo "$*" >> actions')
        self.stub("install", '[[ $7 == -- ]] || exit 1; cp -- "$8" "$9"')
        self.command("bash", "installer", "--", "--remove")
        installed = self.cwd / "usr/local/bin/mirror4k"
        self.assertEqual(installed.read_text(), "requested script")
        self.assertNotIn("disable", (self.cwd / "actions").read_text())
        self.assertTrue((self.cwd / "-log").exists())
