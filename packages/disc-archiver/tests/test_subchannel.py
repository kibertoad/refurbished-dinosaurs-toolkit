"""The subchannel read from the disc: redumper's .subcode beside a dump's cue sheet, carried into
the bincue-split copy's .sub and the CloneCD image, and refused when it is not the disc's."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synthetic import SyntheticCdExtra, SyntheticDisc, disc_subchannel, interleave, iso_image, write_subcode

from dinorefurb_disc_archiver import backends, ccd, pipeline, redump, subchannel
from dinorefurb_disc_archiver.cli import main
from dinorefurb_disc_archiver.cue import read_cue
from dinorefurb_disc_archiver.formats import FormatUnavailable, write_format
from dinorefurb_disc_archiver.pipeline import MANIFEST_NAME, archive, fingerprint, open_source, verify_output
from dinorefurb_disc_archiver.profile import BUILTIN_PROFILES


def silent_log(_: str) -> None:
    pass


def tracks_of(sheet: Path) -> tuple[list[tuple[int, int, int]], int]:
    disc = read_cue(sheet)
    return [(t.number, t.start, t.end) for t in disc.tracks], disc.total_sectors


class DeinterleaveTests(unittest.TestCase):
    def test_the_transposition_matches_the_bit_by_bit_layout(self) -> None:
        entries = os.urandom(96 * 37)
        self.assertEqual(subchannel.deinterleave(interleave(entries)), entries)

    def test_a_chunk_of_part_of_an_entry_is_refused(self) -> None:
        with self.assertRaises(subchannel.DiscError):
            subchannel.deinterleave(bytes(95))


class SubchannelTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.dir = Path(self._temp.name)
        self.sheet = SyntheticDisc(iso_image()).write_split(self.dir / "archival", "Synth")
        self.tracks, self.total = tracks_of(self.sheet)
        # Ten sectors of track 3 whose Q gives addresses 40 sectors earlier, as a protection masters them.
        start = self.tracks[2][1] + 160
        self.elsewhere = {lba: lba - 40 for lba in range(start, start + 10)}
        self.entries = disc_subchannel(self.tracks, self.total, self.elsewhere)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def convert(self, sheet: Path, *formats: str, output: str = "out") -> dict:  # type: ignore[type-arg]
        return archive(
            output=self.dir / output, profile=BUILTIN_PROFILES["any"], log=silent_log, image=sheet, name="Synth", formats=list(formats)
        )

    @staticmethod
    def output(manifest: dict, identifier: str) -> dict:  # type: ignore[type-arg]
        return next(o for o in manifest["outputs"] if o["format"] == identifier)


class CarriedSubchannelTests(SubchannelTestCase):
    def test_bincue_split_carries_redumpers_subcode_deinterleaved_from_sector_0(self) -> None:
        write_subcode(self.sheet, self.entries)
        manifest = self.convert(self.sheet, "bincue-split")
        sub = self.dir / "out" / "bincue-split" / "Synth.sub"
        self.assertEqual(sub.read_bytes(), self.entries)
        split = self.output(manifest, "bincue-split")
        self.assertEqual(
            split["subchannel"],
            {"file": "bincue-split/Synth.sub", "layout": "deinterleaved", "sectors": self.total, "covers": "disc", "origin": "read"},
        )
        entry = next(f for f in split["files"] if f["path"] == "bincue-split/Synth.sub")
        self.assertEqual(entry["sha256"], hashlib.sha256(self.entries).hexdigest())
        verification = split["verification"]
        self.assertEqual(verification["status"], "matched", verification)
        self.assertIn("the subchannel read from the disc, in Synth.sub", verification["compared"])
        source = manifest["source"]["subchannel"]
        self.assertEqual(
            {k: source[k] for k in ("file", "layout", "firstSector", "sectors", "status")},
            {"file": "Synth.subcode", "layout": "redumper", "firstSector": -45150, "sectors": 45150 + self.total + 100, "status": "read"},
        )
        self.assertEqual([t["elsewhere"] for t in source["tracks"]], [0, 0, 10])
        self.assertEqual([t["inPlace"] for t in source["tracks"]], [end - start - (10 if n == 3 else 0) for n, start, end in self.tracks])
        self.assertEqual([t["crcFailing"] for t in source["tracks"]], [0, 0, 0])

    def test_the_bincue_split_sub_is_read_back_when_the_copy_is_converted(self) -> None:
        write_subcode(self.sheet, self.entries)
        self.convert(self.sheet, "bincue-split")
        again = self.convert(self.dir / "out" / "bincue-split" / "Synth.cue", "bincue-split", output="again")
        self.assertEqual((self.dir / "again" / "bincue-split" / "Synth.sub").read_bytes(), self.entries)
        self.assertEqual(again["source"]["subchannel"]["layout"], "deinterleaved")
        self.assertEqual(again["source"]["subchannel"]["firstSector"], 0)
        self.assertEqual(self.output(again, "bincue-split")["verification"]["status"], "matched")

    def test_the_clonecd_image_uses_the_subchannel_read_from_the_disc(self) -> None:
        write_subcode(self.sheet, self.entries)
        manifest = self.convert(self.sheet, "ccd")
        self.assertEqual((self.dir / "out" / "ccd" / "Synth.sub").read_bytes(), self.entries)
        copy = self.output(manifest, "ccd")
        self.assertEqual(copy["subchannel"]["origin"], "read")
        self.assertIn("holds the subchannel read from the disc (Synth.subcode)", " ".join(copy["notes"]))
        self.assertNotIn("generated", " ".join(copy["notes"]))
        self.assertEqual(copy["verification"]["status"], "matched", copy["verification"])
        self.assertIn("the subchannel read from the disc, in Synth.sub", copy["verification"]["compared"])

    def test_formats_without_a_place_for_it_say_so(self) -> None:
        write_subcode(self.sheet, self.entries)
        manifest = self.convert(self.sheet, "bincue", "bincue-split")
        bincue = self.output(manifest, "bincue")
        self.assertEqual(bincue["verification"]["status"], "partial")
        self.assertIn("the subchannel read from the disc, which the bincue copy does not carry", bincue["verification"]["notCompared"])
        self.assertIn("bincue-split/Synth.sub holds it.", " ".join(bincue["notes"]))
        self.assertFalse(any(p.suffix == ".sub" for p in (self.dir / "out" / "bincue").iterdir()))

    def test_without_a_subchannel_file_nothing_changes(self) -> None:
        manifest = self.convert(self.sheet, "bincue-split", "ccd", "bincue")
        self.assertIsNone(manifest["source"]["subchannel"])
        self.assertIsNone(self.output(manifest, "bincue-split")["subchannel"])
        self.assertFalse((self.dir / "out" / "bincue-split" / "Synth.sub").exists())
        self.assertEqual(self.output(manifest, "ccd")["subchannel"]["origin"], "generated")
        self.assertEqual(self.output(manifest, "bincue")["verification"]["status"], "matched")

    def test_a_damaged_sub_in_the_copy_is_a_difference(self) -> None:
        write_subcode(self.sheet, self.entries)
        with open_source(self.sheet, self.dir, silent_log) as disc:
            output = write_format("bincue-split", disc, self.dir / "copy", "Synth", silent_log)
            sub = self.dir / "copy" / "Synth.sub"
            damaged = bytearray(sub.read_bytes())
            damaged[96 * 5 + 40] ^= 0xFF  # an R-W byte, so the Qs still place the sectors
            sub.write_bytes(bytes(damaged))
            result = verify_output(output, disc, fingerprint(disc), self.dir, silent_log)
        self.assertIn("Synth.sub differs from the subchannel read from the disc", result.differences)

    def test_a_multisession_disc_keeps_the_gap_in_the_sub_and_leaves_it_out_of_the_image(self) -> None:
        extra = SyntheticCdExtra()
        sheet = extra.write_split(self.dir / "extra", "Synth")
        tracks, total = tracks_of(sheet)
        entries = disc_subchannel(tracks, total)
        write_subcode(sheet, entries)
        manifest = self.convert(sheet, "bincue-split", "ccd")
        self.assertEqual((self.dir / "out" / "bincue-split" / "Synth.sub").read_bytes(), entries)
        held = b"".join(entries[start * 96 : end * 96] for _, start, end in tracks)
        self.assertEqual((self.dir / "out" / "ccd" / "Synth.sub").read_bytes(), held)
        for identifier in ("bincue-split", "ccd"):
            self.assertEqual(self.output(manifest, identifier)["verification"]["differences"], [], identifier)

    def test_the_redump_comparison_leaves_the_sub_out(self) -> None:
        write_subcode(self.sheet, self.entries)
        manifest = self.convert(self.sheet, "bincue-split")
        split = self.output(manifest, "bincue-split")
        with mock.patch.object(redump, "compare", return_value={}) as compare:
            pipeline._redump(None, self.dir / "out", [split], [], read_cue(self.sheet))  # type: ignore[arg-type]
        sheet, _, tracks, _ = compare.call_args.args[1:]
        self.assertEqual(sheet["path"], "bincue-split/Synth.cue")
        self.assertEqual([t["path"] for t in tracks], [f"bincue-split/Synth (Track {n}).bin" for n in (1, 2, 3)])


class RefusedSubchannelTests(SubchannelTestCase):
    def refused(self, manifest: dict) -> dict:  # type: ignore[type-arg]
        record = manifest["source"]["subchannel"]
        self.assertEqual(record["status"], "refused", record)
        self.assertFalse((self.dir / "out" / "bincue-split" / "Synth.sub").exists())
        self.assertEqual(self.output(manifest, "ccd")["subchannel"]["origin"], "generated")
        return record

    def test_a_file_of_part_of_an_entry_is_refused(self) -> None:
        path = write_subcode(self.sheet, self.entries)
        path.write_bytes(path.read_bytes() + b"\x00")
        record = self.refused(self.convert(self.sheet, "bincue-split", "ccd"))
        self.assertIn("not whole 96-byte entries", record["reason"])
        self.assertEqual((record["file"], record["layout"], record["firstSector"], record["sectors"]), ("Synth.subcode", "redumper", -45150, None))

    def test_a_file_that_stops_before_the_lead_out_is_refused(self) -> None:
        path = self.sheet.with_suffix(".subcode")
        path.write_bytes(bytes(96 * 45150) + interleave(self.entries[: 96 * (self.total - 1)]))
        record = self.refused(self.convert(self.sheet, "bincue-split", "ccd"))
        self.assertIn("before the disc's last lead-out", record["reason"])
        self.assertEqual((record["firstSector"], record["sectors"]), (-45150, 45150 + self.total - 1))

    def test_a_deinterleaved_file_named_as_redumpers_is_refused(self) -> None:
        self.sheet.with_suffix(".subcode").write_bytes(bytes(96 * 45150) + self.entries + bytes(9600))
        record = self.refused(self.convert(self.sheet, "bincue-split", "ccd"))
        self.assertEqual(record["reason"], "no Q with a good CRC gives the address of its own sector")

    def test_a_file_shifted_by_some_sectors_is_refused(self) -> None:
        # The lead-in one sector short: every Q gives the address of the sector after its own.
        self.sheet.with_suffix(".subcode").write_bytes(bytes(96 * 45149) + interleave(self.entries) + bytes(9600))
        record = self.refused(self.convert(self.sheet, "bincue-split", "ccd"))
        self.assertIn("give another sector's address", record["reason"])

    def test_a_track_whose_qs_all_give_other_addresses_is_refused(self) -> None:
        number, start, end = self.tracks[1]
        entries = disc_subchannel(self.tracks, self.total, {lba: lba + 1000 for lba in range(start, end)})
        write_subcode(self.sheet, entries)
        record = self.refused(self.convert(self.sheet, "bincue-split", "ccd"))
        self.assertEqual(record["reason"], f"every addressed Q of track {number} gives another sector's address")

    def test_a_sub_generated_from_the_table_of_contents_is_refused(self) -> None:
        # A CloneCD copy's generated .sub put beside a cue sheet passes the Q check.
        tracks = read_cue(self.sheet).tracks
        generated = b"".join(ccd.subchannel(t, lba) for t in tracks for lba in range(t.start, t.end))
        self.sheet.with_suffix(".sub").write_bytes(generated)
        manifest = self.convert(self.sheet, "bincue-split", "ccd")
        self.assertIn("generated from the table of contents", self.refused(manifest)["reason"])
        self.assertEqual(self.output(manifest, "ccd")["subchannel"]["origin"], "generated")

    def test_a_subcode_like_the_generated_one_is_carried(self) -> None:
        # A disc without marks can hold just what the table of contents gives.
        tracks = read_cue(self.sheet).tracks
        generated = b"".join(ccd.subchannel(t, lba) for t in tracks for lba in range(t.start, t.end))
        write_subcode(self.sheet, generated)
        split = self.output(self.convert(self.sheet, "bincue-split"), "bincue-split")
        self.assertEqual(split["subchannel"]["origin"], "read")
        self.assertEqual(split["verification"]["status"], "matched", split["verification"])

    def test_a_refused_subcode_gives_way_to_a_sub_beside_it(self) -> None:
        self.sheet.with_suffix(".subcode").write_bytes(bytes(96))
        self.sheet.with_suffix(".sub").write_bytes(self.entries)
        manifest = self.convert(self.sheet, "bincue-split")
        self.assertEqual(manifest["source"]["subchannel"]["file"], "Synth.sub")
        others = manifest["source"]["subchannel"]["otherRefused"]
        self.assertEqual([(o["file"], o["status"]) for o in others], [("Synth.subcode", "refused")])
        self.assertEqual((self.dir / "out" / "bincue-split" / "Synth.sub").read_bytes(), self.entries)

    def test_a_subchannel_file_beside_another_backends_dump_is_not_read(self) -> None:
        # A .subcode left by an earlier redumper copy into the same folders, beside a cdrdao dump.
        def rip(backend: backends.Backend, drive: str, directory: Path, name: str, log: object, extra: object) -> backends.Dump:
            sheet = SyntheticDisc(iso_image()).write_split(directory, name)
            write_subcode(sheet, self.entries)
            return backends.Dump(sheet)

        logged: list[str] = []
        with (
            mock.patch.object(backends, "choose_backend", return_value=backends.backend_by_id("cdrdao")),
            mock.patch.object(backends, "rip", rip),
        ):
            manifest = archive(
                output=self.dir / "out", profile=BUILTIN_PROFILES["any"], log=logged.append, drive="E:", name="Synth",
                backend="cdrdao", formats=["bincue-split", "ccd"],
            )
        self.assertIsNone(manifest["source"]["subchannel"])  # type: ignore[index]
        self.assertFalse((self.dir / "out" / "bincue-split" / "Synth.sub").exists())
        self.assertEqual(self.output(manifest, "ccd")["subchannel"]["origin"], "generated")
        self.assertIn("Synth.subcode beside the dump was not written by", " ".join(logged))
        self.assertIn("a later convert or check of Synth.cue could take it", " ".join(logged))

    def test_a_sub_left_beside_redumpers_dump_is_not_read(self) -> None:
        # redumper writes no .sub, so one beside its dump was left by an earlier copy.
        def rip(backend: backends.Backend, drive: str, directory: Path, name: str, log: object, extra: object) -> backends.Dump:
            sheet = SyntheticDisc(iso_image()).write_split(directory, name)
            sheet.with_suffix(".subcode").write_bytes(bytes(96))
            sheet.with_suffix(".sub").write_bytes(self.entries)
            return backends.Dump(sheet)

        logged: list[str] = []
        with (
            mock.patch.object(backends, "choose_backend", return_value=backends.backend_by_id("redumper")),
            mock.patch.object(backends, "rip", rip),
        ):
            manifest = archive(
                output=self.dir / "out", profile=BUILTIN_PROFILES["any"], log=logged.append, drive="E:", name="Synth",
                backend="redumper", formats=["bincue-split", "ccd"],
            )
        self.assertEqual(self.refused(manifest)["file"], "Synth.subcode")
        self.assertIn("Synth.sub beside the dump was not written by", " ".join(logged))

    def test_the_note_names_only_the_copies_written(self) -> None:
        write_subcode(self.sheet, self.entries)
        real = pipeline.write_format

        def write(identifier: str, *args: object) -> object:
            if identifier == "ccd":
                raise FormatUnavailable("not this time")
            return real(identifier, *args)  # type: ignore[arg-type]

        with mock.patch.object(pipeline, "write_format", write):
            manifest = self.convert(self.sheet, "bincue", "ccd")
        notes = " ".join(self.output(manifest, "bincue")["notes"])
        self.assertNotIn("ccd/Synth.sub", notes)
        self.assertIn("No copy written here holds it", notes)

    def test_check_reports_the_subchannel_it_took(self) -> None:
        write_subcode(self.sheet, self.entries)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = main(["check", "--input", str(self.sheet)])
        self.assertEqual(code, 0)
        record = json.loads(out.getvalue())["subchannel"]
        self.assertEqual((record["file"], record["status"]), ("Synth.subcode", "read"))

    def test_the_manifest_on_disk_records_it(self) -> None:
        write_subcode(self.sheet, self.entries)
        self.convert(self.sheet, "bincue-split")
        written = json.loads((self.dir / "out" / MANIFEST_NAME).read_text())
        self.assertEqual(written["source"]["subchannel"]["status"], "read")


if __name__ == "__main__":
    unittest.main()
