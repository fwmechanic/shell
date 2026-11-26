import contextlib
import io
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock


REPO = Path(__file__).resolve().parent


class EbookPipelineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.work = self.root / "books"
        self.work.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = dict(os.environ, HOME=str(self.home))

    def write(self, name, contents):
        path = self.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
        return path

    def run_command(self, *args):
        result = subprocess.run(
            args, cwd=self.work, env=self.env, text=True, capture_output=True, timeout=15
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def qf(self, *args):
        return self.run_command("perl", str(REPO / "qf"), *args)

    def rename_pdf(self, name, year=2024):
        rename_file = runpy.run_path(str(REPO / "pdf_rename_with_copyright_year"))["rename_file"]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rename_file(str(self.work / name), year)

    def test_qf_only_removes_equal_content(self):
        different = self.write("Book name.pdf", "AAAA")
        target = self.write("Book.name.pdf", "BBBB")
        medtype = self.write("Other name.medtype.pdf", "an edition")
        medtype_target = self.write("Other.name.medtype.pdf", "a different edition")
        duplicate = self.write("Same name.epub", "same data")
        copy = self.write("Same.name.epub", "same data")
        self.qf()
        self.assertEqual(different.read_text(), "AAAA")
        self.assertEqual(target.read_text(), "BBBB")
        self.assertEqual(medtype.read_text(), "an edition")
        self.assertEqual(medtype_target.read_text(), "a different edition")
        self.assertFalse(duplicate.exists())
        self.assertEqual(copy.read_text(), "same data")

    def test_qf_passes_directory_names_literally(self):
        unrelated = self.write("Books/Other name.pdf", "other")
        self.write("My Books[1]/Book name.pdf", "requested")
        self.qf("My Books[1]")
        self.assertTrue(unrelated.is_file())
        self.assertEqual((self.work / "My Books[1]/Book.name.pdf").read_text(), "requested")

    def test_qf_limits_year_inference_to_the_same_directory(self):
        unrelated = self.write("a/Book.epub", "an unrelated edition")
        self.write("b/Book.2024.medtype.pdf", "converted edition")
        self.write("b/Book.epub", "source edition")
        self.qf("a", "b")
        self.assertTrue(unrelated.is_file())
        self.assertEqual((self.work / "b/Book.2024.epub").read_text(), "source edition")

    def test_qf_previews_the_final_name_and_its_collisions(self):
        original = self.write("Book title.epub", "original edition")
        competing = self.write("Book_title.epub", "a different edition")
        self.write("Book.title.2024.medtype.pdf", "converted edition")
        target = self.work / "Book.title.2024.epub"
        preview = self.qf("-n")
        self.assertIn("move.new ./Book.title.2024.epub", preview)
        self.assertIn("move blocked ./Book_title.epub -> ./Book.title.2024.epub", preview)
        self.assertTrue(original.is_file())
        self.assertFalse(target.exists())
        self.assertFalse((self.home / "qf_mv.log").exists())
        self.qf()
        self.assertEqual(target.read_text(), "original edition")
        self.assertTrue(competing.is_file())

    def test_qf_leaves_another_editions_pdf_stem_alone(self):
        source = self.write("Book.epub", "source edition")
        pdf = self.write("Book.medtype.pdf", "converted edition")
        self.write("Book.2024.mobi", "different edition")
        self.qf()
        self.assertTrue(source.is_file())
        self.assertTrue(pdf.is_file())
        self.assertFalse((self.work / "Book.2024.medtype.pdf").exists())

    def test_qf_keeps_paired_ebook_and_pdf_on_either_kind_of_collision(self):
        originals = {
            "Book.epub": "first edition",
            "Book.medtype.pdf": "first edition PDF",
            "Book.2024.medtype.pdf": "different PDF",
            "Novel title.epub": "first edition",
            "Novel title.medtype.pdf": "first edition PDF",
            "Novel.title.epub": "different edition",
        }
        for name, contents in originals.items():
            self.write(name, contents)
        self.qf()
        self.assertEqual({p.name: p.read_text() for p in self.work.iterdir()}, originals)

    def test_qf_moves_a_pair_and_preserves_historical_year_inference(self):
        self.write("Book title.epub", "source edition")
        self.write("Book title.medtype.pdf", "converted edition")
        self.write("History.epub", "historical source")
        self.write("History.1900.medtype.pdf", "historical PDF")
        self.qf()
        self.assertEqual((self.work / "Book.title.epub").read_text(), "source edition")
        self.assertEqual((self.work / "Book.title.medtype.pdf").read_text(), "converted edition")
        self.assertEqual((self.work / "History.1900.epub").read_text(), "historical source")

    def test_qf_rolls_back_a_cancelled_pair_and_stops(self):
        source = self.write("A book.epub", "source edition")
        pdf = self.write("A book.medtype.pdf", "converted edition")
        later = self.write("B book.pdf", "next file")
        real_mv = shutil.which("mv")
        stub = self.root / "mv"
        stub.write_text('#!/usr/bin/env bash\n'
                        'if [[ "$3" == *medtype.pdf ]]; then exit 130; fi\n'
                        'exec "$QF_TEST_MV" "$@"\n')
        stub.chmod(0o755)
        self.env["QF_TEST_MV"] = real_mv
        self.env["PATH"] = os.pathsep.join((str(self.root), self.env["PATH"]))
        result = subprocess.run(
            ["perl", str(REPO / "qf")], cwd=self.work, env=self.env,
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertTrue(source.is_file())
        self.assertTrue(pdf.is_file())
        self.assertTrue(later.is_file())
        self.assertFalse((self.work / "A.book.epub").exists())

    def test_qf_recursive_scan_prunes_opt_out_directories(self):
        self.write("a/Book name.pdf", "rename this")
        canonical = self.write("a/Other.name.pdf", "keep this")
        self.write("b/.qfno", "")
        untouched = self.write("b/child/Book name.pdf", "leave this")
        self.qf("-r", ".")
        self.assertTrue((self.work / "a/Book.name.pdf").is_file())
        self.assertTrue(canonical.is_file())
        self.assertTrue(untouched.is_file())

    def test_pdf_rename_checks_all_ebook_formats_at_destination(self):
        source = self.write("Book.epub", "source edition")
        pdf = self.write("Book.medtype.pdf", "converted edition")
        occupied = self.write("Book.2024.mobi", "different edition")
        self.rename_pdf(pdf.name)
        self.assertTrue(source.is_file())
        self.assertTrue(pdf.is_file())
        self.assertEqual(occupied.read_text(), "different edition")
        self.assertFalse((self.work / "Book.2024.medtype.pdf").exists())

    def test_pdf_rename_preserves_the_identifier_and_date_components(self):
        self.write("Manual.12345.05.pdf", "manual")
        self.rename_pdf("Manual.12345.05.pdf")
        self.assertEqual((self.work / "Manual.12345.05.2024.pdf").read_text(), "manual")
        self.write("Book.2020.05.07.epub", "source edition")
        self.write("Book.2020.05.07.medtype.pdf", "converted edition")
        self.rename_pdf("Book.2020.05.07.medtype.pdf")
        self.assertEqual((self.work / "Book.2024.05.07.epub").read_text(), "source edition")
        self.assertEqual((self.work / "Book.2024.05.07.medtype.pdf").read_text(), "converted edition")

    def test_pdf_rename_preserves_distinct_extension_cases(self):
        uppercase = self.write("Book.2024.PDF", "uppercase")
        lowercase = self.work / "Book.2024.pdf"
        if lowercase.exists():
            self.rename_pdf(uppercase.name)
            self.assertIn(lowercase.name, os.listdir(self.work))
        else:
            lowercase.write_text("lowercase")
            self.rename_pdf(uppercase.name)
            self.assertEqual(uppercase.read_text(), "uppercase")
            self.assertEqual(lowercase.read_text(), "lowercase")

    def test_pdf_rename_rolls_back_a_late_move_failure(self):
        source = self.write("Book.epub", "source edition")
        pdf = self.write("Book.medtype.pdf", "converted edition")
        rename_file = runpy.run_path(str(REPO / "pdf_rename_with_copyright_year"))["rename_file"]
        move_file = rename_file.__globals__["move_file"]

        def fail_pdf_move(old, new):
            if Path(old) == pdf:
                raise OSError("simulated rename failure")
            move_file(old, new)

        with mock.patch.dict(rename_file.__globals__, move_file=fail_pdf_move):
            with self.assertRaisesRegex(OSError, "simulated rename failure"):
                rename_file(str(pdf), 2024)
        self.assertTrue(source.is_file())
        self.assertTrue(pdf.is_file())
        self.assertFalse((self.work / "Book.2024.epub").exists())

    def test_pdf_rename_rolls_back_an_interrupted_move(self):
        source = self.write("Book.epub", "source edition")
        pdf = self.write("Book.medtype.pdf", "converted edition")
        rename_file = runpy.run_path(str(REPO / "pdf_rename_with_copyright_year"))["rename_file"]
        move_file = rename_file.__globals__["move_file"]

        def interrupt_after_move(old, new):
            move_file(old, new)
            if Path(old) == pdf:
                raise KeyboardInterrupt

        with mock.patch.dict(rename_file.__globals__, move_file=interrupt_after_move):
            with self.assertRaises(KeyboardInterrupt):
                rename_file(str(pdf), 2024)
        self.assertTrue(source.is_file())
        self.assertTrue(pdf.is_file())
        self.assertFalse((self.work / "Book.2024.epub").exists())
        self.assertFalse((self.work / "Book.2024.medtype.pdf").exists())

    def test_ep_and_touch_use_the_same_symlink_timestamp(self):
        source = self.write("source.epub", "edition")
        link = self.work / "Book.epub"
        try:
            link.symlink_to(source.name)
            future = time.time() + 3600
            os.utime(link, (future, future), follow_symlinks=False)
        except (NotImplementedError, OSError):
            self.skipTest("setting symlink timestamps requires filesystem support")
        converter = self.root / "ebook-convert"
        converter.write_text('#!/usr/bin/env bash\nif [[ "$1" == --version ]]; then\n'
                             '  echo "fixture 1"\nelse\n  cp -- "$1" "$2"\nfi\n')
        converter.chmod(0o755)
        self.env["PATH"] = os.pathsep.join((str(self.root), str(REPO), self.env["PATH"]))
        args = ("bash", str(REPO / "ep"), link.name)
        self.assertIn("creating:", self.run_command(*args))
        self.assertIn("skipping:", self.run_command(*args))
        os.utime(source, (future, future))
        self.assertIn("touching future srcfnm", self.run_command(*args))
        self.assertIn("skipping:", self.run_command(*args))


if __name__ == "__main__":
    unittest.main()
