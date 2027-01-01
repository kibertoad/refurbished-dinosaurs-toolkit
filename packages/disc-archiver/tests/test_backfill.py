"""backfill-pregap: a rip made before the archiver kept the first track's pregap file gets it in place."""

from __future__ import annotations

import copy
import difflib
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synthetic import SyntheticDisc, iso_image, redumper_log
from test_redump import dat_xml, rom_xml, run

from dinorefurb_disc_archiver import backends, backfill
from dinorefurb_disc_archiver.cli import EXIT_MISMATCH, EXIT_OK, EXIT_USAGE
from dinorefurb_disc_archiver.notice import NOTICE_FILENAME
from dinorefurb_disc_archiver.pipeline import MANIFEST_NAME, archive
from dinorefurb_disc_archiver.profile import BUILTIN_PROFILES

# Built once: an ISO holds the time it was made, so two of them differ when the clock ticks between.
ISO = iso_image()
SECTORS = 72
LEAD = bytes((i * 5 + 1) % 253 for i in range(SECTORS * 2352))
LEAD_IN = f"warning: lead-in contains non-zero data (session: 1, sectors: {SECTORS}/{SECTORS})"
COPY = "bincue-split/Game (Track 0).bin"


def stand_in_rip(
    out: Path,
    dat: Path | None,
    log_lines: tuple[str, ...] = (LEAD_IN,),
    lead: bytes | None = LEAD,
    disc: SyntheticDisc | None = None,
    suffix: str = " (Track 0).bin",
) -> dict:  # type: ignore[type-arg]
    """A reference rip by a stand-in redumper that writes ``lead`` as the pregap file (named with
    ``suffix``) and a log whose split step logs ``log_lines``. Returns the manifest, as this
    version writes it."""

    def rip(backend: backends.Backend, drive: str, directory: Path, name: str, log: object, extra: object) -> backends.Dump:
        sheet = (disc or SyntheticDisc(ISO)).write_split(directory, name)
        if lead is not None:
            (directory / f"{name}{suffix}").write_bytes(lead)
        (directory / f"{name}.log").write_text(redumper_log(write_offset=0, extra_lines=log_lines), encoding="utf-8")
        return backends.Dump(sheet)

    with (
        mock.patch.object(backends, "choose_backend", return_value=backends.backend_by_id("redumper")),
        mock.patch.object(backends, "rip", rip),
    ):
        return archive(
            output=out, profile=BUILTIN_PROFILES["any"], log=lambda _: None, drive="E:", name="Game", backend="redumper",
            formats=["bincue-split", "iso"], dat=dat,
        )


def without_read(manifest: dict) -> dict:  # type: ignore[type-arg]
    """``manifest`` without what the drive found in the pregap, which ``backfill-pregap-read`` adds
    (see test_pregapread)."""
    old = copy.deepcopy(manifest)
    old["source"].pop("firstTrackPregapRead", None)
    for output in old["outputs"]:
        output.pop("firstTrackPregapRead", None)
    return old


def older(manifest: dict) -> dict:  # type: ignore[type-arg]
    """``manifest`` as an archiver before 4.16.0 wrote it: no trace of the pregap file."""
    old = without_read(manifest)
    split = next(o for o in old["outputs"] if o["format"] == "bincue-split")
    split["files"] = [f for f in split["files"] if f["path"] != COPY]
    split["notes"] = [n for n in split["notes"] if not n.startswith("Game (Track 0).bin holds")]
    split["verification"]["compared"] = [c for c in split["verification"]["compared"] if "pregap before sector 0" not in c]
    del split["firstTrackPregap"]
    for output in old["outputs"]:
        output["notes"] = [n for n in output["notes"] if "first track's pregap" not in n or output is split]
    del old["source"]["firstTrackPregap"]
    del old["redump"]["firstTrackPregap"]
    return old


def crlf(manifest: dict, ascii_only: bool = True) -> bytes:  # type: ignore[type-arg]
    """The manifest as the archiver writes it on Windows."""
    return (json.dumps(manifest, indent=2, ensure_ascii=ascii_only) + "\n").replace("\n", "\r\n").encode("utf-8")


class BackfillTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.dir = Path(self._temp.name)
        # A DAT listing the copy's cue sheet and tracks, as Redump does: written from the same
        # synthetic disc the stand-in dumps.
        listed = SyntheticDisc(ISO).write_split(self.dir / "listed", "Game")
        roms = [rom_xml(listed)] + [rom_xml(p) for p in sorted(listed.parent.glob("Game (Track *).bin"))]
        self.dat = self.dir / "redump.dat"
        self.dat.write_text(dat_xml({"Game": roms}), encoding="utf-8")
        self.root = self.dir / "rips"
        self.rip = self.root / "Game (1999)"
        self.current = without_read(stand_in_rip(self.rip, self.dat))
        self.current_text = json.dumps(self.current, indent=2) + "\n"
        self.make_older()

    def tearDown(self) -> None:
        self._temp.cleanup()

    def make_older(self, folder: Path | None = None) -> bytes:
        """Turn the rip at ``folder`` into one an archiver before 4.16.0 made."""
        folder = folder or self.rip
        current = json.loads((folder / MANIFEST_NAME).read_text(encoding="utf-8"))
        (folder / COPY).unlink()
        data = crlf(older(current))
        (folder / MANIFEST_NAME).write_bytes(data)
        return data

    def backfill(self, *extra: str, path: Path | None = None) -> tuple[int, dict, str]:  # type: ignore[type-arg]
        code, text, err = run("backfill-pregap", "--input", str(path or self.root), *extra)
        return code, json.loads(text) if text else {}, err

    def add(self, *extra: str, path: Path | None = None) -> tuple[int, dict, str]:  # type: ignore[type-arg]
        return self.backfill("--add", "--accept-personal-use", *extra, path=path)

    def test_the_report_finds_the_rip_and_reads_only(self) -> None:
        before = (self.rip / MANIFEST_NAME).read_bytes()
        code, report, err = self.backfill()
        self.assertEqual(code, EXIT_MISMATCH)
        [entry] = report["rips"]
        self.assertEqual(entry["status"], "missing")
        self.assertEqual(entry["source"], "archival/Game (Track 0).bin")
        self.assertEqual(entry["copy"], COPY)
        self.assertIn("Game (1999): missing: archival/Game (Track 0).bin is not in bincue-split/", err)
        self.assertEqual((self.rip / MANIFEST_NAME).read_bytes(), before)
        self.assertFalse((self.rip / COPY).exists())

    def test_add_writes_what_a_rip_by_this_version_records_and_nothing_else(self) -> None:
        before = (self.rip / MANIFEST_NAME).read_bytes()
        code, report, err = self.add()
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual(report["rips"][0]["result"], "added")
        self.assertEqual((self.rip / COPY).read_bytes(), LEAD)
        after = (self.rip / MANIFEST_NAME).read_bytes()
        # The line endings stay CRLF throughout.
        self.assertEqual(after.count(b"\n"), after.count(b"\r\n"))
        manifest = json.loads(after)
        updates = manifest.pop("inPlaceUpdates")
        # Every field and its place, as the rip by this version wrote them.
        self.assertEqual(json.dumps(manifest, indent=2) + "\n", self.current_text)
        [record] = updates
        self.assertEqual(record["change"], "firstTrackPregap")
        self.assertEqual(record["copy"], COPY)
        self.assertEqual(record["source"]["path"], "archival/Game (Track 0).bin")
        self.assertEqual(record["source"]["size"], len(LEAD))
        self.assertIn("source.firstTrackPregap", record["fields"])
        self.assertIn("redump.firstTrackPregap", record["fields"])
        self.assertIn("outputs[iso].notes", record["fields"])
        # Each old line is kept. A line gains at most the comma before a new item, and an empty
        # list opens to take its first item.
        old_lines, new_lines = before.decode().splitlines(), after.decode().splitlines()
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False).get_opcodes():
            if tag in ("replace", "delete"):
                for old_line in old_lines[i1:i2]:
                    opened = old_line.rstrip(",")[:-1] if old_line.rstrip(",").endswith("[]") else None
                    self.assertTrue(
                        old_line + "," in new_lines[j1:j2] or opened in new_lines[j1:j2], f"{tag}: {old_line!r}"
                    )

    def test_the_result_passes_check_against_the_manifest_and_the_dat(self) -> None:
        self.assertEqual(self.add()[0], EXIT_OK)
        code, text, err = run(
            "check", "--input", str(self.rip / "bincue-split" / "Game.cue"), "--manifest", str(self.rip / MANIFEST_NAME),
            "--dat", str(self.dat),
        )
        self.assertEqual(code, EXIT_OK, err)
        result = json.loads(text)
        self.assertTrue(result["manifest"]["identified"])
        self.assertEqual(result["manifest"]["firstTrackPregap"]["status"], "matched")
        self.assertEqual(result["redump"]["status"], "matched")

    def test_a_second_run_finds_it_complete_and_changes_nothing(self) -> None:
        self.assertEqual(self.add()[0], EXIT_OK)
        after = (self.rip / MANIFEST_NAME).read_bytes()
        code, report, _ = self.add()
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(report["rips"][0]["status"], "complete")
        self.assertEqual(report["rips"][0]["result"], "unchanged")
        self.assertEqual((self.rip / MANIFEST_NAME).read_bytes(), after)

    def test_a_rip_by_this_version_is_complete(self) -> None:
        other = self.root / "Later (2001)"
        stand_in_rip(other, self.dat)
        code, report, _ = self.backfill(path=other)
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(report["rips"][0]["status"], "complete")

    def test_a_copy_already_in_bincue_split_is_recorded_without_copying(self) -> None:
        shutil.copyfile(self.rip / "archival" / "Game (Track 0).bin", self.rip / COPY)
        self.assertEqual(self.backfill()[1]["rips"][0]["status"], "notInManifest")
        code, report, err = self.add()
        self.assertEqual(code, EXIT_OK, err)
        self.assertFalse(report["rips"][0]["copied"])
        manifest = json.loads((self.rip / MANIFEST_NAME).read_text(encoding="utf-8"))
        manifest.pop("inPlaceUpdates")
        self.assertEqual(json.dumps(manifest, indent=2) + "\n", self.current_text)

    def test_the_dry_run_writes_nothing(self) -> None:
        before = (self.rip / MANIFEST_NAME).read_bytes()
        (self.rip / NOTICE_FILENAME).unlink()
        code, report, err = self.backfill("--add", "--dry-run")
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual(report["rips"][0]["result"], "wouldAdd")
        self.assertEqual(report["rips"][0]["noticesWritten"], [NOTICE_FILENAME])
        self.assertEqual((self.rip / MANIFEST_NAME).read_bytes(), before)
        self.assertFalse((self.rip / COPY).exists())
        self.assertFalse((self.rip / NOTICE_FILENAME).exists())

    def test_a_missing_notice_is_written(self) -> None:
        (self.rip / NOTICE_FILENAME).unlink()
        self.assertEqual(self.backfill()[1]["rips"][0]["noticesMissing"], [NOTICE_FILENAME])
        self.assertEqual(self.add()[0], EXIT_OK)
        self.assertTrue((self.rip / NOTICE_FILENAME).is_file())

    def test_a_manifest_with_unescaped_characters_keeps_them(self) -> None:
        manifest = json.loads((self.rip / MANIFEST_NAME).read_text(encoding="utf-8"))
        manifest["source"]["handFilled"] = {"title": "Die Übermacht"}
        (self.rip / MANIFEST_NAME).write_bytes(crlf(manifest, ascii_only=False))
        self.assertEqual(self.add()[0], EXIT_OK)
        self.assertIn("Die Übermacht".encode(), (self.rip / MANIFEST_NAME).read_bytes())

    def test_a_manifest_with_lf_line_endings_keeps_them(self) -> None:
        data = (self.rip / MANIFEST_NAME).read_bytes().replace(b"\r\n", b"\n")
        (self.rip / MANIFEST_NAME).write_bytes(data)
        self.assertEqual(self.add()[0], EXIT_OK)
        self.assertNotIn(b"\r", (self.rip / MANIFEST_NAME).read_bytes())

    def test_mixed_line_endings_are_kept_line_by_line(self) -> None:
        # CRLF lines with a final "}" ended by LF, as a hand edit leaves them, and then no final newline.
        data = (self.rip / MANIFEST_NAME).read_bytes()
        for ending in (b"}\n", b"}"):
            (self.rip / COPY).unlink(missing_ok=True)
            (self.rip / MANIFEST_NAME).write_bytes(data[: -len(b"}\r\n")] + ending)
            self.assertEqual(self.add()[0], EXIT_OK)
            after = (self.rip / MANIFEST_NAME).read_bytes()
            self.assertTrue(after.endswith(b"]\r\n" + ending), after[-20:])
            self.assertEqual(after.count(b"\n") - after.count(b"\r\n"), ending.count(b"\n"))

    def test_add_needs_the_notice_accepted(self) -> None:
        code, _, err = self.backfill("--add")
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("--accept-personal-use", err)
        self.assertFalse((self.rip / COPY).exists())

    def test_dry_run_alone_is_a_usage_error(self) -> None:
        self.assertEqual(self.backfill("--dry-run")[0], EXIT_USAGE)

    def assert_refused(self, reason: str, status: str = "problem", path: Path | None = None) -> None:
        before = (self.rip / MANIFEST_NAME).read_bytes()
        copy_before = (self.rip / COPY).read_bytes() if (self.rip / COPY).exists() else None
        code, report, err = self.add(path=path)
        self.assertEqual(code, EXIT_MISMATCH, err)
        entry = report["rips"][0]
        self.assertEqual(entry["status"], status)
        self.assertIn(reason, (entry["reason"] or "") + (entry.get("refusal") or ""))
        self.assertEqual((self.rip / MANIFEST_NAME).read_bytes(), before)
        self.assertEqual((self.rip / COPY).read_bytes() if (self.rip / COPY).exists() else None, copy_before)

    def test_a_manifest_that_records_another_pregap_is_refused(self) -> None:
        manifest = json.loads((self.rip / MANIFEST_NAME).read_text(encoding="utf-8"))
        split = manifest["outputs"][0]
        split["files"].append({"path": COPY, "size": len(LEAD), "sha256": "0" * 64})
        split["firstTrackPregap"] = {"file": COPY, "sectors": SECTORS, "first": -SECTORS, "origin": "Game (Track 0).bin"}
        (self.rip / MANIFEST_NAME).write_bytes(crlf(manifest))
        (self.rip / COPY).write_bytes(LEAD)
        self.assert_refused("differs from the file the manifest records")

    def test_a_copy_that_differs_from_archivals_is_refused(self) -> None:
        (self.rip / COPY).write_bytes(bytes(len(LEAD)))
        self.assert_refused("differs from archival's Game (Track 0).bin")

    def test_a_file_of_partial_sectors_is_refused(self) -> None:
        (self.rip / "archival" / "Game (Track 0).bin").write_bytes(LEAD[:-1])
        self.assert_refused("not whole 2352-byte sectors")

    def test_a_file_redumpers_log_does_not_mention_is_refused(self) -> None:
        log = self.rip / "archival" / "Game.log"
        log.write_text(log.read_text(encoding="utf-8").replace(LEAD_IN, ""), encoding="utf-8")
        self.assert_refused("does not say the lead-in held data")

    def test_a_file_an_earlier_split_left_is_refused(self) -> None:
        # A later run split the dump again and found no data before sector 0.
        log = self.rip / "archival" / "Game.log"
        log.write_text(log.read_text(encoding="utf-8") + redumper_log(write_offset=0), encoding="utf-8")
        self.assert_refused("the last split in Game.log does not say the lead-in held data")

    def test_a_file_of_another_size_than_redumper_logged_is_refused(self) -> None:
        (self.rip / "archival" / "Game (Track 0).bin").write_bytes(LEAD[: 10 * 2352])
        self.assert_refused("holds 10 sectors, and redumper's log says the lead-in held 72")

    def test_a_dump_by_another_backend_is_refused(self) -> None:
        manifest = json.loads((self.rip / MANIFEST_NAME).read_text(encoding="utf-8"))
        manifest["source"]["backend"] = "cdrdao"
        (self.rip / MANIFEST_NAME).write_bytes(crlf(manifest))
        self.assert_refused("records no redumper dump from a drive")

    def test_a_rip_whose_archiver_left_the_file_out_is_refused(self) -> None:
        # 4.16.0 and later record null when redumper did not write the file in that dump.
        manifest = json.loads((self.rip / MANIFEST_NAME).read_text(encoding="utf-8"))
        manifest["source"] = backfill._insert(manifest["source"], "firstTrackPregap", None, ("dpm", "subchannel"))
        (self.rip / MANIFEST_NAME).write_bytes(crlf(manifest))
        self.assert_refused("did not take archival's Game (Track 0).bin")

    def test_a_manifest_not_laid_out_by_the_archiver_is_refused(self) -> None:
        manifest = json.loads((self.rip / MANIFEST_NAME).read_text(encoding="utf-8"))
        (self.rip / MANIFEST_NAME).write_text(json.dumps(manifest, indent=4) + "\n", encoding="utf-8", newline="\n")
        self.assert_refused("is not laid out as the archiver writes a manifest", status="missing")

    def test_a_rip_without_a_bincue_split_copy_is_refused_alone_and_skipped_in_a_folder(self) -> None:
        other = self.root / "Plain (1998)"
        stand_in_rip(other, None)
        manifest = json.loads((other / MANIFEST_NAME).read_text(encoding="utf-8"))
        manifest["outputs"] = [o for o in manifest["outputs"] if o["format"] != "bincue-split"]
        (other / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        code, report, _ = self.add(path=other)
        self.assertEqual(code, EXIT_MISMATCH)
        self.assertEqual(report["rips"][0]["status"], "notReference")
        # In a folder of rips it is listed and left alone, and the others are settled.
        code, report, err = self.add()
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual({e["folder"]: e["status"] for e in report["rips"]}, {str(other): "notReference", str(self.rip): "missing"})
        self.assertEqual((self.rip / COPY).read_bytes(), LEAD)

    def test_a_rip_without_a_pregap_file_is_none(self) -> None:
        other = self.root / "Quiet (1996)"
        stand_in_rip(other, self.dat, log_lines=(), lead=None)
        code, report, _ = self.backfill(path=other)
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(report["rips"][0]["status"], "none")

    def test_a_copy_of_ten_tracks_gets_the_two_digit_name(self) -> None:
        other = self.root / "Long (1997)"
        disc = SyntheticDisc(ISO, audio_lengths=[20] * 9, pregap=10)
        current = stand_in_rip(other, None, disc=disc, suffix=" (Track 00).bin")
        self.assertEqual(current["outputs"][0]["firstTrackPregap"]["file"], "bincue-split/Game (Track 00).bin")
        (other / "bincue-split" / "Game (Track 00).bin").unlink()
        stripped = copy.deepcopy(current)
        split = stripped["outputs"][0]
        split["files"] = [f for f in split["files"] if f["path"] != "bincue-split/Game (Track 00).bin"]
        split["notes"] = [n for n in split["notes"] if not n.startswith("Game (Track 00).bin holds")]
        split["verification"]["compared"] = [c for c in split["verification"]["compared"] if "pregap before sector 0" not in c]
        del split["firstTrackPregap"]
        for output in stripped["outputs"][1:]:
            output["notes"] = [n for n in output["notes"] if "first track's pregap" not in n]
        del stripped["source"]["firstTrackPregap"]
        (other / MANIFEST_NAME).write_bytes(crlf(stripped))
        code, report, err = self.add(path=other)
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual(report["rips"][0]["copy"], "bincue-split/Game (Track 00).bin")
        manifest = json.loads((other / MANIFEST_NAME).read_text(encoding="utf-8"))
        manifest.pop("inPlaceUpdates")
        self.assertEqual(manifest, current)

    def test_a_folder_without_rips_is_an_error(self) -> None:
        (self.dir / "empty").mkdir()
        code, _, err = self.backfill(path=self.dir / "empty")
        self.assertEqual(code, 1)
        self.assertIn("holds no rip-manifest.json", err)


if __name__ == "__main__":
    unittest.main()
