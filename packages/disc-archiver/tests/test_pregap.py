"""The first track's pregap before sector 0, which redumper's split writes as ``(Track 0).bin``."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synthetic import SyntheticDisc, iso_image
from test_redump import dat_xml, rom_xml, run

from dinorefurb_disc_archiver import backends, pregap
from dinorefurb_disc_archiver.cli import EXIT_OK
from dinorefurb_disc_archiver.pipeline import MANIFEST_NAME, archive, file_hashes
from dinorefurb_disc_archiver.profile import BUILTIN_PROFILES

# 72 sectors, LBA -72 to -1, as redumper wrote for a SafeDisc 2.80 disc. Not zero, so a copy
# that wrote zeros in its place would differ.
SECTORS = 72
LEAD = bytes((i * 7 + 3) % 251 for i in range(SECTORS * 2352))


class PregapTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.dir = Path(self._temp.name)
        # A redumper dump: the split .bin/.cue named after the image name, and the pregap file
        # beside them under the same name.
        self.sheet = SyntheticDisc(iso_image()).write_split(self.dir / "archival", "disc")
        self.lead = self.dir / "archival" / "disc (Track 0).bin"
        self.lead.write_bytes(LEAD)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def convert(self, *extra: str, sheet: Path | None = None, output: str = "out") -> tuple[int, str, dict]:  # type: ignore[type-arg]
        out = self.dir / output
        code, text, err = run(
            "convert", "--input", str(sheet or self.sheet), "--output", str(out), "--name", "My Game",
            "--accept-personal-use", *extra,
        )
        self.assertEqual(code, EXIT_OK, text + err)
        return code, text, json.loads((out / MANIFEST_NAME).read_text(encoding="utf-8"))

    def reference_dat(self, split: Path) -> Path:
        """A DAT listing the bincue-split copy's cue sheet and track files, as Redump lists them:
        no pregap file."""
        tracks = sorted(p for p in split.glob("My Game (Track *).bin") if "(Track 0)" not in p.name)
        roms = [rom_xml(split / "My Game.cue")] + [rom_xml(t) for t in tracks]
        dat = self.dir / "redump.dat"
        dat.write_text(dat_xml({"My Game": roms}), encoding="utf-8")
        return dat

    def test_the_pregap_file_is_kept_in_bincue_split_under_the_copys_name(self) -> None:
        _, _, manifest = self.convert("--format", "bincue-split")
        copy = self.dir / "out" / "bincue-split" / "My Game (Track 0).bin"
        self.assertEqual(copy.read_bytes(), LEAD)
        self.assertFalse((self.dir / "out" / "bincue-split" / "disc (Track 0).bin").exists())
        split = manifest["outputs"][0]
        self.assertEqual(
            split["firstTrackPregap"],
            {"file": "bincue-split/My Game (Track 0).bin", "sectors": SECTORS, "first": -SECTORS, "origin": "disc (Track 0).bin"},
        )
        # Listed with its hashes like every other file of the copy.
        entry = next(f for f in split["files"] if f["path"] == "bincue-split/My Game (Track 0).bin")
        self.assertEqual(entry, file_hashes(copy, self.dir / "out"))
        self.assertEqual(entry["size"], SECTORS * 2352)
        verification = split["verification"]
        self.assertEqual(verification["status"], "matched")
        self.assertIn("the first track's pregap before sector 0, in My Game (Track 0).bin", verification["compared"])
        self.assertTrue(any("LBA -72 to -1" in note for note in split["notes"]))
        self.assertEqual(
            manifest["source"]["firstTrackPregap"],
            {"file": "disc (Track 0).bin", "size": SECTORS * 2352, "sectors": SECTORS, "first": -SECTORS},
        )

    def test_a_format_without_a_place_for_it_says_so_and_names_the_copy_that_holds_it(self) -> None:
        _, _, manifest = self.convert("--format", "bincue-split", "--format", "bincue")
        bincue = next(o for o in manifest["outputs"] if o["format"] == "bincue")
        self.assertNotIn("firstTrackPregap", bincue)
        self.assertTrue(any("first track's pregap" in n and "bincue-split/My Game (Track 0).bin holds it" in n for n in bincue["notes"]))
        self.assertEqual(bincue["verification"]["status"], "matched")

    def test_a_rip_without_one_is_unchanged(self) -> None:
        self.lead.unlink()
        _, _, manifest = self.convert("--format", "bincue-split")
        split = manifest["outputs"][0]
        self.assertIsNone(split["firstTrackPregap"])
        self.assertIsNone(manifest["source"]["firstTrackPregap"])
        self.assertEqual(
            sorted(Path(f["path"]).name for f in split["files"]),
            ["My Game (Track 1).bin", "My Game (Track 2).bin", "My Game (Track 3).bin", "My Game.cue"],
        )
        self.assertFalse(any("pregap before sector 0" in n for n in split["notes"]))
        self.assertFalse(any("(Track 0)" in c for c in split["verification"]["compared"]))

    def test_the_dat_comparison_leaves_it_out_and_still_matches(self) -> None:
        _, _, first = self.convert("--format", "bincue-split")
        dat = self.reference_dat(self.dir / "out" / "bincue-split")
        _, out, manifest = self.convert("--format", "iso", "--dat", str(dat), output="again")
        report = manifest["redump"]
        self.assertEqual(report["status"], "matched", report)
        self.assertEqual([f["kind"] for f in report["files"]], ["cueSheet", "track", "track", "track"])
        self.assertNotIn("(Track 0)", " ".join(str(f["path"]) for f in report["files"]))
        self.assertEqual(
            report["firstTrackPregap"], {"path": "bincue-split/My Game (Track 0).bin", "size": SECTORS * 2352, "sectors": SECTORS}
        )
        self.assertIn("redump: matched", out)
        self.assertEqual(first["outputs"][0]["files"], next(o for o in manifest["outputs"] if o["format"] == "bincue-split")["files"])

    def test_check_with_a_dat_reports_it_beside_a_matched_copy(self) -> None:
        self.convert("--format", "bincue-split")
        split = self.dir / "out" / "bincue-split"
        code, out, err = run("check", "--input", str(split / "My Game.cue"), "--dat", str(self.reference_dat(split)))
        self.assertEqual(code, EXIT_OK, err)
        result = json.loads(out)
        self.assertEqual(result["redump"]["status"], "matched")
        self.assertEqual(len(result["redump"]["files"]), 4)
        self.assertEqual(result["redump"]["firstTrackPregap"], {"path": "My Game (Track 0).bin", "size": SECTORS * 2352, "sectors": SECTORS})
        self.assertEqual(
            result["firstTrackPregap"], {"file": "My Game (Track 0).bin", "size": SECTORS * 2352, "sectors": SECTORS, "first": -SECTORS}
        )

    def test_check_without_one_reports_none(self) -> None:
        self.lead.unlink()
        self.convert("--format", "bincue-split")
        split = self.dir / "out" / "bincue-split"
        code, out, _ = run("check", "--input", str(split / "My Game.cue"), "--dat", str(self.reference_dat(split)))
        self.assertEqual(code, EXIT_OK)
        result = json.loads(out)
        self.assertEqual(result["redump"]["status"], "matched")
        self.assertIsNone(result["redump"]["firstTrackPregap"])
        self.assertIsNone(result["firstTrackPregap"])

    def test_check_against_the_manifest_compares_it_without_deciding_the_identification(self) -> None:
        self.convert("--format", "bincue-split")
        out = self.dir / "out"
        sheet, manifest = out / "bincue-split" / "My Game.cue", out / MANIFEST_NAME
        code, text, _ = run("check", "--input", str(sheet), "--manifest", str(manifest))
        self.assertEqual(code, EXIT_OK)
        result = json.loads(text)["manifest"]
        self.assertTrue(result["identified"])
        self.assertEqual(
            result["firstTrackPregap"],
            {"status": "matched", "file": "My Game (Track 0).bin", "manifestFile": "bincue-split/My Game (Track 0).bin"},
        )
        lead = out / "bincue-split" / "My Game (Track 0).bin"
        lead.write_bytes(bytes(len(LEAD)))
        code, text, _ = run("check", "--input", str(sheet), "--manifest", str(manifest))
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(json.loads(text)["manifest"]["firstTrackPregap"]["status"], "differs")
        lead.unlink()
        code, text, _ = run("check", "--input", str(sheet), "--manifest", str(manifest))
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(json.loads(text)["manifest"]["firstTrackPregap"]["status"], "missing")

    def test_check_against_the_manifest_logs_a_damaged_or_dropped_file(self) -> None:
        # The exit code leaves the file out, so the log is where a damaged transfer shows.
        self.convert("--format", "bincue-split")
        out = self.dir / "out"
        sheet, manifest = out / "bincue-split" / "My Game.cue", out / MANIFEST_NAME
        _, _, err = run("check", "--input", str(sheet), "--manifest", str(manifest))
        self.assertNotIn("pregap:", err)
        lead = out / "bincue-split" / "My Game (Track 0).bin"
        lead.write_bytes(bytes(len(LEAD)))
        code, _, err = run("check", "--input", str(sheet), "--manifest", str(manifest))
        self.assertEqual(code, EXIT_OK)
        self.assertIn("pregap: My Game (Track 0).bin differs from the manifest's bincue-split/My Game (Track 0).bin", err)
        lead.unlink()
        code, _, err = run("check", "--input", str(sheet), "--manifest", str(manifest))
        self.assertEqual(code, EXIT_OK)
        self.assertIn("no such file is beside My Game.cue", err)

    def test_check_of_a_copy_with_no_place_for_it_says_so_against_the_manifest(self) -> None:
        # A CloneCD copy has no place for the file, so it has not lost one.
        self.convert("--format", "bincue-split", "--format", "ccd")
        out = self.dir / "out"
        code, text, _ = run("check", "--input", str(out / "ccd" / "My Game.ccd"), "--manifest", str(out / MANIFEST_NAME))
        self.assertEqual(code, EXIT_OK)
        result = json.loads(text)["manifest"]
        self.assertTrue(result["identified"])
        self.assertEqual(result["firstTrackPregap"], {"status": "notHeld", "manifestFile": "bincue-split/My Game (Track 0).bin"})

    def rip_with_redumper(self, written: bytes | None) -> tuple[dict, list[str]]:  # type: ignore[type-arg]
        """A rip by a stand-in redumper into folders where an earlier dump left "Game (Track 0).bin"
        (zeros, dated 2001), which writes that file with ``written`` this time, or not at all."""
        out = self.dir / "drive"
        left = out / "archival" / "Game (Track 0).bin"
        left.parent.mkdir(parents=True)
        left.write_bytes(bytes(len(LEAD)))
        os.utime(left, ns=(1_000_000_000_000_000_000, 1_000_000_000_000_000_000))

        def rip(backend: backends.Backend, drive: str, directory: Path, name: str, log: object, extra: object) -> backends.Dump:
            sheet = SyntheticDisc(iso_image()).write_split(directory, name)
            if written is not None:
                (directory / f"{name} (Track 0).bin").write_bytes(written)
            return backends.Dump(sheet)

        logged: list[str] = []
        with (
            mock.patch.object(backends, "choose_backend", return_value=backends.backend_by_id("redumper")),
            mock.patch.object(backends, "rip", rip),
        ):
            manifest = archive(
                output=out, profile=BUILTIN_PROFILES["any"], log=logged.append, drive="E:", name="Game", backend="redumper",
                formats=["bincue-split"],
            )
        return manifest, logged

    def test_a_pregap_file_redumper_left_unchanged_is_an_earlier_dumps(self) -> None:
        # A rerun with --overwrite whose drive reads nothing before sector 0 writes no pregap file.
        manifest, logged = self.rip_with_redumper(None)
        self.assertIsNone(manifest["source"]["firstTrackPregap"])
        self.assertIsNone(manifest["outputs"][0]["firstTrackPregap"])
        self.assertFalse((self.dir / "drive" / "bincue-split" / "Game (Track 0).bin").exists())
        self.assertTrue((self.dir / "drive" / "archival" / "Game (Track 0).bin").is_file())
        self.assertIn("pregap: Game (Track 0).bin beside the dump was not written by this run of", " ".join(logged))

    def test_a_pregap_file_redumper_wrote_again_is_taken(self) -> None:
        manifest, logged = self.rip_with_redumper(LEAD)
        self.assertEqual(manifest["source"]["firstTrackPregap"]["file"], "Game (Track 0).bin")
        self.assertEqual((self.dir / "drive" / "bincue-split" / "Game (Track 0).bin").read_bytes(), LEAD)
        self.assertNotIn("not written by this run", " ".join(logged))

    def test_redumpers_two_digit_name_is_taken(self) -> None:
        self.lead.rename(self.lead.with_name("disc (Track 00).bin"))
        _, _, manifest = self.convert("--format", "bincue-split")
        self.assertEqual(manifest["source"]["firstTrackPregap"]["file"], "disc (Track 00).bin")
        # Three tracks: the copy numbers its files with one digit, and the pregap file the same way.
        self.assertTrue((self.dir / "out" / "bincue-split" / "My Game (Track 0).bin").is_file())

    def test_a_file_of_partial_sectors_is_not_taken(self) -> None:
        self.lead.write_bytes(LEAD[:-1])
        code, text, err = run(
            "convert", "--input", str(self.sheet), "--output", str(self.dir / "out"), "--name", "My Game",
            "--format", "bincue-split", "--accept-personal-use",
        )
        self.assertEqual(code, EXIT_OK, err)
        self.assertIn("pregap: disc (Track 0).bin is not read", text + err)
        manifest = json.loads((self.dir / "out" / MANIFEST_NAME).read_text(encoding="utf-8"))
        self.assertIsNone(manifest["outputs"][0]["firstTrackPregap"])
        self.assertFalse((self.dir / "out" / "bincue-split" / "My Game (Track 0).bin").exists())

    def test_the_copy_numbers_it_as_its_track_files(self) -> None:
        self.assertEqual(pregap.file_name("Game", 1), "Game (Track 0).bin")
        self.assertEqual(pregap.file_name("Game", 9), "Game (Track 0).bin")
        self.assertEqual(pregap.file_name("Game", 10), "Game (Track 00).bin")


if __name__ == "__main__":
    unittest.main()
