import contextlib
import io
import os
import stat
import struct
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from scientific_method_engine import ghidra_patch
from scientific_method_engine.ghidra_patch import ORIGINALS, PATCHES, apply_hunks, parse_patch, patch_ghidra

DIFF = """--- a/one.txt
+++ b/one.txt
@@ -2,3 +2,3 @@ context
 b
--- old
+++ new
 d
@@ -6 +6,2 @@
 f
+g
--- a/two.txt
+++ b/two.txt
@@ -1 +1 @@
-x
+y
"""


class PatchTextTest(unittest.TestCase):
    def test_hunks_apply_at_the_lines_they_name(self):
        hunks = parse_patch(DIFF)
        self.assertEqual(list(hunks), ["one.txt", "two.txt"])
        self.assertEqual(apply_hunks("a\nb\n-- old\nd\ne\nf\n", hunks["one.txt"], "one.txt"), "a\nb\n++ new\nd\ne\nf\ng\n")
        self.assertEqual(apply_hunks("x\n", hunks["two.txt"], "two.txt"), "y\n")

    def test_a_line_that_differs_or_moved_is_refused(self):
        hunks = parse_patch(DIFF)["one.txt"]
        for text in ("a\nb\n-- other\nd\ne\nf\n", "0\na\nb\n-- old\nd\ne\nf\n", "a\nb\n"):
            with self.assertRaisesRegex(ValueError, "does not fit one.txt at line"):
                apply_hunks(text, hunks, "one.txt")

    def test_a_hunk_with_other_counts_than_it_declares_is_refused(self):
        head = "--- a/one.txt\n+++ b/one.txt\n@@ -1,2 +1,2 @@\n"
        for lines, message in ((" a\n", "fewer lines than it declares"), (" a\n+b\n", "fewer lines than it declares"),
                               (" a\n+b\n+c\n-d\n", "more lines than it declares"),
                               (" a\n b\n+c\n", "Unexpected line"), (" a\n\n", "Unexpected line in a hunk"),
                               (" a\n-b\n+c\n\\ No newline at end of file\n", "Unexpected line")):
            with self.subTest(lines=lines), self.assertRaisesRegex(ValueError, message):
                parse_patch(head + lines)
        with self.assertRaisesRegex(ValueError, "Unexpected line in the patch"):
            parse_patch("@@ -1 +1 @@\n-a\n+b\n")

    def test_the_last_line_of_a_hunk_can_look_like_a_file_name(self):
        hunks = parse_patch("--- a/one.txt\n+++ b/one.txt\n@@ -1 +1,2 @@\n a\n+++ b/two\n@@ -3 +4 @@\n--- a/x\n+y\n")
        self.assertEqual(apply_hunks("a\nb\n-- a/x\n", hunks["one.txt"], "one.txt"), "a\n++ b/two\nb\ny\n")

    def test_a_hunk_without_old_lines_goes_after_the_line_it_names(self):
        hunks = parse_patch("--- a/one.txt\n+++ b/one.txt\n@@ -1,0 +2 @@\n+b\n")
        self.assertEqual(apply_hunks("a\nc\n", hunks["one.txt"], "one.txt"), "a\nb\nc\n")

    def test_the_shipped_patch_names_the_files_it_was_made_for(self):
        hunks = parse_patch((PATCHES / "real-mode-cs.patch").read_text("utf-8"))
        self.assertEqual(set(hunks), set(ORIGINALS))


class ToolTest(unittest.TestCase):
    def test_a_tool_that_does_not_end_is_stopped_with_the_programs_it_started(self):
        with tempfile.TemporaryDirectory() as folder:
            ticks = Path(folder) / "ticks"
            child = f"import time\nwhile True:\n open({str(ticks)!r}, 'a').write('x')\n time.sleep(.05)"
            parent = f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {child!r}])"
            with mock.patch.object(ghidra_patch, "TOOL_TIMEOUT", 3), \
                    self.assertRaisesRegex(ValueError, "Waiting did not end within 3 seconds"):
                ghidra_patch._run([sys.executable, "-c", parent], "Waiting")
            time.sleep(.5)
            before = ticks.stat().st_size
            time.sleep(.5)
            self.assertGreater(before, 0)
            self.assertEqual(ticks.stat().st_size, before)

    def test_a_failing_tool_is_an_error_with_its_output(self):
        with self.assertRaisesRegex(ValueError, "Trying failed with exit code 3:\nwhy"):
            ghidra_patch._run([sys.executable, "-c", "print('why'); raise SystemExit(3)"], "Trying")

    def test_read_only_files_are_deleted(self):
        folder = Path(tempfile.mkdtemp())
        (folder / "sub").mkdir()
        (folder / "sub/file").write_bytes(b"")
        (folder / "sub/file").chmod(stat.S_IREAD)
        (folder / "sub").chmod(stat.S_IREAD | stat.S_IEXEC)
        ghidra_patch._delete(folder)
        self.assertFalse(folder.exists())

    def test_a_folder_that_cannot_be_deleted_is_named(self):
        errors = io.StringIO()
        with mock.patch.object(ghidra_patch.shutil, "rmtree", side_effect=PermissionError("in use")), \
                mock.patch.object(ghidra_patch.time, "sleep"), contextlib.redirect_stderr(errors):
            ghidra_patch._delete(Path("left"))
        self.assertRegex(errors.getvalue(), "Could not delete left, .*: in use")


class PatchGhidraTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.release = self.root / "release"
        self.write("Ghidra/application.properties", "application.version=12.2\napplication.java.min=25\n")
        for name in ORIGINALS:
            if name.startswith("source/"):
                source = self.release / ghidra_patch.SOURCE_ZIP
                source.parent.mkdir(parents=True)
                with zipfile.ZipFile(source, "w") as archive:
                    archive.writestr(ghidra_patch.SOURCE, "changed\n")
            else:
                self.write(name, "changed\n")
        for tool in ("javac", "javac.exe"):
            path = self.root / "jdk/bin" / tool
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"")

    def write(self, name, text):
        path = self.release / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, "utf-8")

    def refuse(self, message, output="out", java_home="jdk"):
        before = sorted(self.root.rglob("*"))
        with mock.patch.object(ghidra_patch.shutil, "copytree", side_effect=AssertionError("copied")), \
                self.assertRaisesRegex(ValueError, message):
            patch_ghidra(self.release, self.root / output, self.root / java_home)
        self.assertEqual(sorted(self.root.rglob("*")), before)

    def test_a_release_with_other_files_is_refused(self):
        self.refuse("SymbolicPropogator.java is not the file of the Ghidra 12.2 release")

    def test_another_version_is_refused(self):
        self.write("Ghidra/application.properties", "application.version=12.3\n")
        self.refuse("The patch is for Ghidra 12.2, and .* is 12.3")

    def test_a_folder_that_is_not_ghidra_is_refused(self):
        (self.release / "Ghidra/application.properties").unlink()
        self.refuse("is not a Ghidra release")

    def test_an_existing_output_and_one_inside_the_release_are_refused(self):
        (self.root / "there").mkdir()
        self.refuse("already exists", "there")
        self.refuse("cannot be inside the release", "release/copy")

    def test_an_output_that_reaches_the_release_through_a_link_is_refused(self):
        self.link(self.root / "link", self.release)
        self.refuse("cannot be inside the release", "link/copy")

    def test_an_output_path_that_ghidra_cannot_take_is_refused(self):
        for name in ("a(b", "a)b", "a,b", "a;b", "a&b", "a^b", "a%b", "a!b", "a'b", "a#b", "a$b", "\u00e9"):
            with self.subTest(name=name):
                self.refuse("can have only ASCII letters", name)

    def test_a_release_that_has_another_patch_is_refused(self):
        self.write("Ghidra/patch/README.txt", "")
        self.write("Ghidra/patch/other.jar", "")
        self.refuse("Ghidra/patch already has other.jar")

    def test_a_java_home_without_javac_is_refused(self):
        with mock.patch.object(ghidra_patch, "patched_files", return_value={}):
            self.refuse("Set JAVA_HOME to a JDK 25 or later; it needs javac", java_home="jre")

    def test_an_older_jdk_is_refused(self):
        for version, name in (("javac 21.0.12", "21"), ("javac 1.8.0_402", "1"), ("", "unknown")):
            with self.subTest(version=version), \
                    mock.patch.object(ghidra_patch, "patched_files", return_value={}), \
                    mock.patch.object(ghidra_patch, "_run", return_value=version):
                self.refuse(f"Set JAVA_HOME to a JDK 25 or later; .* is {name}$")

    @unittest.skipUnless(os.name == "nt", "launch.bat runs on Windows")
    def test_a_java_home_that_launch_bat_cannot_take_is_refused(self):
        (self.root / "jdk").rename(self.root / "j;dk")
        with mock.patch.object(ghidra_patch, "patched_files", return_value={}):
            self.refuse("cannot take ; . ! or a non-ASCII letter in JAVA_HOME", java_home="j;dk")

    def link(self, path, target):
        try:
            path.symlink_to(target, target_is_directory=target.is_dir())
        except OSError as error:
            self.skipTest(f"This account cannot make links: {error}")

    def patch(self, log):
        """Run the command with stand-ins for the tools, whose check prints ``log``."""
        calls = {}

        def run(arguments, what, environment=None):
            calls[what] = ([str(a) for a in arguments], environment)
            if what == "Asking javac for its version":
                return "javac 26.0.1\n"
            if what == "Checking the copy":
                self.assertTrue(Path(arguments[arguments.index("-scriptPath") + 1], ghidra_patch.CHECK).is_file())
                return log
            return ""

        files = {f"source/{ghidra_patch.SOURCE}": "source\n", f"{ghidra_patch.LANGUAGES}/ia.sinc": "patched\n"}
        (self.release / "Ghidra/patch").mkdir(exist_ok=True)
        with mock.patch.object(ghidra_patch, "patched_files", return_value=files), \
                mock.patch.object(ghidra_patch, "_run", side_effect=run):
            return patch_ghidra(self.release, self.root / "out", self.root / "jdk"), calls

    def test_a_failed_check_leaves_no_output(self):
        (self.release / "Ghidra/patch").mkdir()
        before = sorted(self.root.rglob("*"))
        # The second log is a compile error, which quotes the line that prints the result.
        for log in ("ERROR the check failed", 'ERROR the check failed\n println("The real-mode CS patch works.");'):
            with self.subTest(log=log), self.assertRaisesRegex(ValueError, "failed its check:\nERROR the check failed"):
                self.patch(log)
            self.assertEqual(sorted(self.root.rglob("*")), before)
        self.assertEqual((self.release / ghidra_patch.LANGUAGES / "ia.sinc").read_text("utf-8"), "changed\n")

    PASSED = "INFO  CheckRealModeCs.java> The real-mode CS patch works. (GhidraScript)"

    def test_a_copy_that_passes_its_check_gets_its_name(self):
        label, calls = self.patch(self.PASSED)
        self.assertEqual(label, "ghidra-12.2-with-ghidra-pr9703-0edf3a0b1b")
        self.assertEqual((self.root / "out" / ghidra_patch.LANGUAGES / "ia.sinc").read_text("utf-8"), "patched\n")
        self.assertEqual([p.name for p in self.root.iterdir() if "partial" in p.name], [])
        for what in ("Compiling the x86 languages", "Checking the copy"):
            environment = calls[what][1]
            self.assertEqual(environment["PATH"].split(os.pathsep)[0], str(self.root / "jdk/bin"))
            for name in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
                self.assertIn("out.partial-", environment[name])

    def test_a_file_that_is_a_link_in_the_release_is_not_written_through(self):
        language = self.release / ghidra_patch.LANGUAGES / "ia.sinc"
        original = self.root / "original.sinc"
        language.rename(original)
        self.link(language, original)
        self.patch(self.PASSED)
        self.assertEqual(original.read_text("utf-8"), "changed\n")
        self.assertEqual((self.root / "out" / ghidra_patch.LANGUAGES / "ia.sinc").read_text("utf-8"), "patched\n")


class TestProgramTest(unittest.TestCase):
    def test_the_program_is_an_mz_file_with_a_second_code_segment(self):
        data = ghidra_patch.test_program()
        signature, tail, pages, relocations, header = struct.unpack_from("<2s4H", data)
        self.assertEqual((signature, relocations, header), (b"MZ", 1, 2))
        self.assertEqual((pages - 1) * 512 + (tail or 512), len(data))
        # The relocated word is the segment of the far call.
        self.assertEqual(struct.unpack_from("<2H", data, 0x1C), (3, 0))
        self.assertEqual(struct.unpack_from("<BHH", data, 0x20), (0x9A, 0, 0x10))


if __name__ == "__main__":
    unittest.main()
