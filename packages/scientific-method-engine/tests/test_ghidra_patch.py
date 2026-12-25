import struct
import tempfile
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

    def test_a_hunk_with_fewer_lines_than_it_declares_is_refused(self):
        with self.assertRaisesRegex(ValueError, "has 1 old lines and declares 2"):
            parse_patch("--- a/one.txt\n+++ b/one.txt\n@@ -1,2 +1,2 @@\n a\n")

    def test_the_shipped_patch_names_the_files_it_was_made_for(self):
        hunks = parse_patch((PATCHES / "real-mode-cs.patch").read_text("utf-8"))
        self.assertEqual(set(hunks), set(ORIGINALS))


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
        with self.assertRaisesRegex(ValueError, message):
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

    def test_a_java_home_without_javac_is_refused(self):
        self.refuse("Set JAVA_HOME to a JDK 25 or later", java_home="jre")

    def test_a_failed_check_leaves_no_output(self):
        def run(arguments, what, environment=None):
            return "ERROR the check failed" if what == "Checking the copy" else ""

        files = {f"source/{ghidra_patch.SOURCE}": "source\n", f"{ghidra_patch.LANGUAGES}/ia.sinc": "patched\n"}
        (self.release / "Ghidra/patch").mkdir()
        before = sorted(self.root.rglob("*"))
        with mock.patch.object(ghidra_patch, "patched_files", return_value=files), \
                mock.patch.object(ghidra_patch, "_run", side_effect=run), \
                self.assertRaisesRegex(ValueError, "failed its check:\nERROR the check failed"):
            patch_ghidra(self.release, self.root / "out", self.root / "jdk")
        self.assertEqual(sorted(self.root.rglob("*")), before)
        self.assertEqual((self.release / ghidra_patch.LANGUAGES / "ia.sinc").read_text("utf-8"), "changed\n")

    def test_a_copy_that_passes_its_check_gets_its_name(self):
        def run(arguments, what, environment=None):
            return "The real-mode CS patch works." if what == "Checking the copy" else ""

        files = {f"source/{ghidra_patch.SOURCE}": "source\n", f"{ghidra_patch.LANGUAGES}/ia.sinc": "patched\n"}
        (self.release / "Ghidra/patch").mkdir()
        with mock.patch.object(ghidra_patch, "patched_files", return_value=files), \
                mock.patch.object(ghidra_patch, "_run", side_effect=run):
            label = patch_ghidra(self.release, self.root / "out", self.root / "jdk")
        self.assertEqual(label, "ghidra-12.2-with-ghidra-pr9703-0edf3a0b1b")
        self.assertEqual((self.root / "out" / ghidra_patch.LANGUAGES / "ia.sinc").read_text("utf-8"), "patched\n")
        self.assertEqual([p.name for p in self.root.iterdir() if "partial" in p.name], [])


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
