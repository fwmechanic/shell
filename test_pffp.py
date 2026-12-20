import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO = Path(__file__).resolve().parent


class PrefixCutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("ffprobe") or not shutil.which("ffmpeg"):
            raise unittest.SkipTest("FFmpeg and ffprobe required")
        encoders = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"],
                                           text=True, timeout=10)
        if " libx264 " not in encoders:
            raise unittest.SkipTest("libx264 required for B-frame fixtures")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cwd = Path(temp.name)
        self.bin = self.cwd / "bin"
        self.bin.mkdir()
        self.env = dict(os.environ, PATH=os.pathsep.join((str(self.bin), str(REPO), os.environ["PATH"])))

    def command(self, *args, success=True):
        result = subprocess.run(args, cwd=self.cwd, env=self.env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        self.assertFalse(list(self.cwd.rglob(".pffp-*")))
        return result

    def video(self, name, *, audio=True, offset=0, gop=100, duration=10, bframes=3):
        args = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                f"testsrc2=size=160x90:rate=25:duration={duration}"]
        if audio:
            args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}", "-c:a", "aac"]
        self.command(*args, "-c:v", "libx264", "-threads", "2", "-g", str(gop), "-sc_threshold", "0",
                     "-bf", str(bframes), "-output_ts_offset", str(offset), "./" + name)

    def packets(self, file, stream="v:0"):
        result = self.command("ffprobe", "-v", "error", "-select_streams", stream, "-show_packets",
                              "-show_entries", "packet=flags,pts_time,data_hash", "-show_data_hash",
                              "sha256", "-of", "json", "./" + file)
        return json.loads(result.stdout)["packets"]

    def assert_cut(self, original, output, expected):
        start = next(i for i, p in enumerate(original)
                     if float(p["pts_time"]) == expected and "K" in p["flags"])
        packets = self.packets(output)
        self.assertIn("K", packets[0]["flags"])
        self.assertAlmostEqual(float(packets[0]["pts_time"]), 0, delta=0.04)
        # Check every compressed video packet, including the tail of the file.
        self.assertEqual([p["data_hash"] for p in packets],
                         [p["data_hash"] for p in original[start:]])

    def test_wrapper_cuts_on_both_sides_without_audio_preroll(self):
        for ext in ("mkv", "mp4"):
            source, output = "in." + ext, "out." + ext
            self.video(source)
            original = self.packets(source)
            audio = self.packets(source, "a:0")
            for requested, expected in (("00:05", 4), ("00:07", 8)):
                with self.subTest(ext=ext, requested=requested):
                    self.command("vidpfxrmv", source, requested)
                    self.assert_cut(original, output, expected)
                    first_audio = self.packets(output, "a:0")[0]
                    self.assertAlmostEqual(float(first_audio["pts_time"]), 0, delta=0.04)
                    self.assertIn(first_audio["data_hash"],
                                  [p["data_hash"] for p in audio
                                   if abs(float(p["pts_time"]) - expected) < 0.04])

    def test_zero_exact_and_tied_keyframes_without_b_frames(self):
        self.video("in.mkv", audio=False, bframes=0)
        original = self.packets("in.mkv")
        for requested, expected in ((0, 0), (1, 0), (4, 4), (6, 8)):
            with self.subTest(requested=requested):
                self.command("pffp", "--if=in.mkv", f"--tm={requested}", "rp")
                self.assert_cut(original, "out.mkv", expected)

    def assert_points(self, result, requested, *rows):
        lines = result.stdout.splitlines()
        first = lines.index("Lossless cut points for " + requested) + 1
        verified = next(i for i, line in enumerate(lines) if line.startswith("Verified keyframe"))
        self.assertEqual([line.split() for line in lines[first:verified]], [row.split() for row in rows])
        self.assertEqual(result.stdout.count("<-- selected"), 1)

    def test_default_cut_point_display_includes_exact_match_and_both_neighbors(self):
        self.video("in.mkv", audio=False)
        result = self.command("vidpfxrmv", "in.mkv", "00:04")
        self.assert_points(result, "00:00:04.000",
                           "Before 00:00:00.000 -4.000 s",
                           "Exact 00:00:04.000 0.000 s <-- selected",
                           "After 00:00:08.000 +4.000 s")

    def test_cut_point_display_at_file_boundaries(self):
        self.video("in.mkv", audio=False)
        result = self.command("vidpfxrmv", "in.mkv", "00:00")
        self.assert_points(result, "00:00:00.000",
                           "Before none found within 80 s",
                           "Exact 00:00:00.000 0.000 s <-- selected",
                           "After 00:00:04.000 +4.000 s")
        result = self.command("vidpfxrmv", "in.mkv", "00:09.012345")
        self.assert_points(result, "00:00:09.012345",
                           "Before 00:00:08.000 -1.012345 s <-- selected",
                           "After none found within 80 s")

    def test_expand_search_to_show_the_farther_cut_point_once(self):
        self.video("in.mkv", audio=False, gop=250, duration=12)
        for request, before, after in [
            ("00:01", "-1.000 s <-- selected", "+9.000 s"),
            ("00:09", "-9.000 s", "+1.000 s <-- selected"),
        ]:
            with self.subTest(request=request):
                result = self.command("vidpfxrmv", "in.mkv", request)
                self.assert_points(result, "00:" + request + ".000",
                                   "Before 00:00:00.000 " + before,
                                   "After 00:00:10.000 " + after)

    def test_nonzero_timestamp_origin_long_gop_and_literal_filenames(self):
        name = "-Sam's $clip.mkv"
        self.video(name, audio=False, offset=20, gop=350, duration=16)
        (self.cwd / "result").mkdir()
        result = self.command("pffp", "--if=" + name, "--tm=7.25", "--of=result/-cut file", "rp")
        self.assert_points(result, "00:00:07.250",
                           "Before 00:00:00.000 -7.250 s",
                           "After 00:00:14.000 +6.750 s <-- selected")
        self.assertIn("Verified keyframe at 00:00:14.000", result.stdout)
        self.assert_cut(self.packets(name), "result/-cut file.mkv", 34)

    def test_tie_at_both_edges_of_the_search_window(self):
        self.video("in.mkv", audio=False, gop=250, duration=12)
        result = self.command("vidpfxrmv", "in.mkv", "00:05")
        self.assert_points(result, "00:00:05.000",
                           "Before 00:00:00.000 -5.000 s",
                           "After 00:00:10.000 +5.000 s <-- selected")
        self.assert_cut(self.packets("in.mkv"), "out.mkv", 10)

    def test_first_video_is_copied_even_if_the_second_is_default(self):
        self.video("in.mkv")
        self.command("ffmpeg", "-v", "error", "-i", "in.mkv", "-f", "lavfi", "-i",
                     "testsrc2=size=320x180:rate=25:duration=10", "-map", "0:v", "-map", "0:a",
                     "-map", "1:v", "-c", "copy", "-c:v:1", "libx264", "-threads", "2",
                     "-g", "100", "-sc_threshold", "0", "-disposition:v:0", "0",
                     "-disposition:v:1", "default", "two.mkv")
        self.command("vidpfxrmv", "two.mkv", "00:07")
        self.assert_cut(self.packets("in.mkv"), "out.mkv", 8)
        self.assertTrue(self.packets("out.mkv", "a:0"))

    def test_multi_file_output_cannot_replace_a_working_playlist(self):
        self.video("in.mp4")
        self.command("ffmpeg", "-v", "error", "-i", "in.mp4", "-c", "copy", "-hls_list_size",
                     "0", "in.m3u8")
        playlist = self.cwd / "out.m3u8"
        playlist.write_text("previous")
        result = self.command("vidpfxrmv", "in.m3u8", "00:05", success=False)
        self.assertIn("single output file", result.stderr)
        self.assertEqual(playlist.read_text(), "previous")

    def test_rejects_wrong_key_packet_even_when_ffmpeg_succeeds(self):
        self.video("in.mkv")
        out = self.cwd / "out.mkv"
        out.write_bytes(b"old")
        ffmpeg = self.bin / "ffmpeg"
        ffmpeg.write_text('#!/bin/bash\ncp -- in.mkv "${!#}"\n')
        ffmpeg.chmod(0o755)
        result = self.command("pffp", "--if=in.mkv", "--tm=7", "rp", "o2i", "pr", success=False)
        self.assertIn("does not match", result.stderr)
        self.assertNotIn("step[2]", result.stdout)
        self.assertEqual(out.read_bytes(), b"old")

    def test_probe_and_copy_failures_preserve_existing_output(self):
        out = self.cwd / "out.mp4"
        out.write_bytes(b"old")
        (self.cwd / "invalid.mp4").write_bytes(b"invalid")
        self.command("vidpfxrmv", "invalid.mp4", "00:05", success=False)
        self.video("in.mp4")
        ffmpeg = self.bin / "ffmpeg"
        ffmpeg.write_text('#!/bin/bash\necho partial > "${!#}"\nexit 1\n')
        ffmpeg.chmod(0o755)
        self.command("vidpfxrmv", "in.mp4", "00:05", success=False)
        self.assertEqual(out.read_bytes(), b"old")

    def test_refuses_to_replace_input_or_its_alias(self):
        source = self.cwd / "in.mp4"
        self.video(source.name)
        original = source.read_bytes()
        os.link(source, self.cwd / "out.mp4")
        for output in ("in.mp4", "out.mp4"):
            self.command("pffp", "--if=in.mp4", "--of=" + output, "--tm=7", "rp", success=False)
            self.assertTrue(os.path.samefile(source, self.cwd / output))
            self.assertEqual(source.read_bytes(), original)
