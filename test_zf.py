import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from zipfile import ZipFile


REPO = Path(__file__).resolve().parent


class ZfTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / "_output"
        self.saved = self.root / "_consumed"
        self.env = dict(os.environ, PATH=f"{REPO}{os.pathsep}{os.environ['PATH']}")

    def zf(self, *names, success=True):
        result = subprocess.run(
            [REPO / "zf", *names], cwd=self.root, env=self.env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0 if success else 1, result.stdout + result.stderr)
        self.assertEqual(list(self.output.glob(".zf.*")), [])

    def write(self, name, data=b"audio"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def archive(self, name):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with ZipFile(path, "w") as archive:
            archive.writestr("old/track.mp3", b"audio")
        return path.read_bytes()

    def after_command(self, tool, command):
        # Run the real command, then simulate a concurrent change.
        wrapper = self.write("bin/" + tool, (
            '#!/usr/bin/env bash\nset -e\nexport PATH="$ORIGINAL_PATH"\n'
            + tool + ' "$@"\n' + command + '\n'
        ).encode())
        wrapper.chmod(0o755)
        self.env.update(ORIGINAL_PATH=self.env["PATH"], ROOT=str(self.root),
                        PATH=str(wrapper.parent) + os.pathsep + self.env["PATH"])

    def test_batch_collision_preserves_both_payloads_and_failure_status(self):
        first = self.write("Book: Part.mp3", b"first")
        second = self.write("Book:Part.mp3", b"second")
        third = self.write("Other.mp3")
        self.zf(first.name, second.name, third.name, success=False)
        with ZipFile(self.output / "Book-Part.zip") as archive:
            self.assertEqual(archive.read("Book-Part/Book-Part.mp3"), b"first")
        self.assertFalse(first.exists())
        self.assertEqual(second.read_bytes(), b"second")
        self.assertTrue((self.output / "Other.zip").is_file())

    def test_existing_saved_archive_and_dangling_rename_target(self):
        old = self.write("_consumed/A-B.zip", b"old")
        original = self.archive("A:B.zip")
        self.zf("A:B.zip", success=False)
        self.assertEqual(old.read_bytes(), b"old")
        self.assertEqual((self.root / "A:B.zip").read_bytes(), original)
        self.assertFalse((self.output / "A-B.zip").exists())
        target = self.root / "A-B.mp3"
        target.symlink_to("missing")
        source = self.write("A:B.mp3")
        self.zf(source.name, success=False)
        self.assertTrue(target.is_symlink())
        self.assertEqual(source.read_bytes(), b"audio")

    def test_nested_archives_preserve_original_and_flatten_output(self):
        for name, stem in [("sub/Book.zip", "Book"), ("sub/:J.R.R. Tolkien.zip", "-JRR Tolkien")]:
            original = self.archive(name)
            source = self.root / name
            self.zf(name if stem == "Book" else source)
            self.assertFalse(source.exists())
            self.assertEqual((self.saved / (stem + ".zip")).read_bytes(), original)
            with ZipFile(self.output / (stem + ".zip")) as archive:
                self.assertEqual(archive.read(f"{stem}/track.mp3"), b"audio")
                self.assertNotIn("old/track.mp3", archive.namelist())

    def test_neighboring_files_are_never_working_files(self):
        keep = self.write("z1d_A-B/keep")
        other = self.write("A-B.zip", b"unrelated")
        self.write("A:B.mp3")
        self.zf("A:B.mp3")
        self.assertEqual(keep.read_bytes(), b"audio")
        self.assertEqual(other.read_bytes(), b"unrelated")
        self.assertTrue((self.output / "A-B.zip").is_file())

    def test_leading_dash_in_media_directory_and_archive_names(self):
        for name, stem in [(":Book.mp3", "-Book"), ("-Song.mp3", "-Song"), ("-.mp3", "-")]:
            self.write(name)
            self.zf(name)
            with ZipFile(self.output / (stem + ".zip")) as archive:
                self.assertEqual(archive.read(f"{stem}/{stem}.mp3"), b"audio")
                self.assertIn(f"{stem}/SHA1SUMS", archive.namelist())

    def test_failed_extraction_leaves_original_name_in_place(self):
        source = self.write("Bad: ZIP.zip", b"invalid")
        self.zf(source.name, success=False)
        self.assertEqual(source.read_bytes(), b"invalid")
        self.assertEqual(list(self.output.iterdir()), [])

    def test_archive_symlink_is_not_moved_away_from_target(self):
        original = self.archive("Book.zip")
        link = self.root / "Link.zip"
        link.symlink_to("Book.zip")
        self.zf(link.name, success=False)
        self.assertEqual(link.read_bytes(), original)
        self.assertEqual(list(self.saved.iterdir()), [])

    def test_single_dash_member_is_hashed_as_a_file(self):
        with ZipFile(self.root / "Book.zip", "w") as archive:
            archive.writestr("-", b"track")
        self.zf("Book.zip")
        with ZipFile(self.output / "Book.zip") as archive:
            self.assertIn(hashlib.sha1(b"track").hexdigest(), archive.read("Book/SHA1SUMS").decode())

    def test_output_collision_during_packaging_restores_original(self):
        original = self.archive("A:B.zip")
        self.after_command("z1d", 'printf competing > "$ROOT/_output/A-B.zip"')
        self.zf("A:B.zip", success=False)
        self.assertEqual((self.output / "A-B.zip").read_bytes(), b"competing")
        self.assertEqual((self.root / "A:B.zip").read_bytes(), original)
        self.assertEqual(list(self.saved.iterdir()), [])

    def test_save_collision_during_packaging_aborts_publication(self):
        original = self.archive("A:B.zip")
        self.after_command("z1d", 'mkdir "$ROOT/_consumed/A-B.zip"')
        self.zf("A:B.zip", success=False)
        self.assertEqual(list((self.saved / "A-B.zip").iterdir()), [])
        self.assertEqual((self.root / "A:B.zip").read_bytes(), original)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_replaced_media_is_not_deleted(self):
        source = self.write("Book.mp3")
        self.after_command("z1d", 'printf new > "$ROOT/new" && mv -- "$ROOT/new" "$ROOT/Book.mp3"')
        self.zf(source.name, success=False)
        self.assertEqual(source.read_bytes(), b"new")
        self.assertEqual(list(self.output.iterdir()), [])

    def test_replacement_during_publication_is_not_deleted(self):
        source = self.write("Book.mp3")
        self.after_command("mv", '''
if [[ ${!#} == "$ROOT/_output/Book.zip" ]]; then
    printf new > "$ROOT/new"
    mv -- "$ROOT/new" "$ROOT/Book.mp3"
fi''')
        self.zf(source.name, success=False)
        self.assertEqual(source.read_bytes(), b"new")
        with ZipFile(self.output / "Book.zip") as archive:
            self.assertEqual(archive.read("Book/Book.mp3"), b"audio")
        self.assertEqual(list(self.root.glob(".zf.*")), [])
