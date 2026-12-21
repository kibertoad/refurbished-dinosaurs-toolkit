"""One subchannel merged from several dumps of the same disc (convert --subchannel-from), and
redumper's reread of the sectors whose Q failed (rip --refine-subchannel)."""

from __future__ import annotations

import contextlib
import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synthetic import SyntheticDisc, disc_subchannel, iso_image, redumper_log, subchannel_entry, write_subcode

from dinorefurb_disc_archiver import backends, subchannel, tools
from dinorefurb_disc_archiver.cli import EXIT_FAILED, EXIT_OK, main
from dinorefurb_disc_archiver.cue import read_cue
from dinorefurb_disc_archiver.disc import DiscError
from dinorefurb_disc_archiver.pipeline import archive
from dinorefurb_disc_archiver.profile import BUILTIN_PROFILES


def silent_log(_: str) -> None:
    pass


def failing(entry: bytes, flip: int = 0x01) -> bytes:
    """``entry`` with its Q CRC broken by ``flip``, as a misread leaves it."""
    damaged = bytearray(entry)
    damaged[22] ^= flip
    return bytes(damaged)


def digests(folder: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.iterdir())}


class MergeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.dir = Path(self._temp.name)
        self.disc = SyntheticDisc(iso_image())
        self.sheets = [self.disc.write_split(self.dir / f"dump{n}" / "archival", "Synth") for n in (1, 2, 3)]
        parsed = read_cue(self.sheets[0])
        self.tracks = [(t.number, t.start, t.end) for t in parsed.tracks]
        self.total = parsed.total_sectors
        self.clean = disc_subchannel(self.tracks, self.total)
        # Ten sectors of track 3 whose Q gives addresses 40 sectors earlier, as a protection masters them.
        self.mark = self.tracks[2][1] + 160
        self.elsewhere = {lba: lba - 40 for lba in range(self.mark, self.mark + 10)}

    def tearDown(self) -> None:
        self._temp.cleanup()

    def entries(self, changes: dict[int, bytes]) -> bytes:
        out = bytearray(disc_subchannel(self.tracks, self.total, self.elsewhere))
        for lba, entry in changes.items():
            out[lba * 96 : (lba + 1) * 96] = entry
        return bytes(out)

    def track_of(self, lba: int) -> int:
        return next(n for n, start, end in self.tracks if start <= lba < end)

    def entry(self, lba: int) -> bytes:
        return subchannel_entry(lba, self.track_of(lba), self.elsewhere.get(lba))

    def convert(self, *others: Path, sheet: Path | None = None, formats: tuple[str, ...] = ("bincue-split",)) -> dict:  # type: ignore[type-arg]
        return archive(
            output=self.dir / "out",
            profile=BUILTIN_PROFILES["any"],
            log=silent_log,
            image=sheet or self.sheets[0],
            name="Synth",
            formats=list(formats),
            subchannel_from=list(others),
        )


class MergeTests(MergeTestCase):
    def test_a_sector_whose_q_fails_takes_the_entry_another_dump_read(self) -> None:
        audio = self.tracks[1][1] + 30
        write_subcode(self.sheets[0], self.entries({10: failing(self.entry(10)), audio: failing(self.entry(audio))}))
        write_subcode(self.sheets[1], self.entries({20: failing(self.entry(20))}))
        before = [digests(s.parent) for s in self.sheets[:2]]
        manifest = self.convert(self.sheets[1], formats=("bincue-split", "ccd"))
        expected = self.entries({20: self.entry(20)})
        self.assertEqual((self.dir / "out" / "bincue-split" / "Synth.sub").read_bytes(), expected)
        self.assertEqual((self.dir / "out" / "ccd" / "Synth.sub").read_bytes(), expected)
        record = manifest["source"]["subchannel"]
        self.assertEqual(record["status"], "merged")
        self.assertEqual((record["file"], record["layout"], record["firstSector"]), ("Synth.subcode", "redumper", -45150))
        self.assertEqual([t["crcFailing"] for t in record["tracks"]], [0, 0, 0])
        self.assertEqual([t["elsewhere"] for t in record["tracks"]], [0, 0, 10])
        merge = record["merge"]
        self.assertEqual([d["taken"] for d in merge["dumps"]], [self.total - 2, 2])
        self.assertEqual([d["cueSheet"] for d in merge["dumps"]], [self.sheets[0].as_posix(), self.sheets[1].as_posix()])
        self.assertEqual([[t["crcFailing"] for t in d["tracks"]] for d in merge["dumps"]], [[1, 1, 0], [1, 0, 0]])
        self.assertEqual((merge["unconfirmed"], merge["failingAlike"]), (0, 0))
        self.assertEqual(merge["dataSha256"], hashlib.sha256(b"".join(s.read_bytes() for s in sorted(self.sheets[0].parent.glob("*.bin")))).hexdigest())
        for identifier in ("bincue-split", "ccd"):
            output = next(o for o in manifest["outputs"] if o["format"] == identifier)
            self.assertEqual(output["verification"]["status"], "matched", output["verification"])
            self.assertIn("Synth.subcode merged with 1 other dump", " ".join(output["notes"]))
        # Neither dump's files changed.
        self.assertEqual([digests(s.parent) for s in self.sheets[:2]], before)

    def test_a_q_that_fails_alike_in_every_dump_is_kept_and_counted(self) -> None:
        alike = failing(self.entry(30))
        write_subcode(self.sheets[0], self.entries({30: alike, 31: failing(self.entry(31))}))
        write_subcode(self.sheets[1], self.entries({30: alike, 31: failing(self.entry(31), 0x02)}))
        merge = self.convert(self.sheets[1])["source"]["subchannel"]
        self.assertEqual(merge["tracks"][0]["crcFailing"], 2)
        self.assertEqual(merge["merge"]["failingAlike"], 1)
        self.assertEqual([d["taken"] for d in merge["merge"]["dumps"]], [self.total, 0])

    def test_a_q_giving_another_address_is_taken_only_when_a_second_dump_agrees(self) -> None:
        write_subcode(self.sheets[0], self.entries({self.mark: failing(self.entry(self.mark))}))
        write_subcode(self.sheets[1], self.entries({}))
        alone = self.convert(self.sheets[1])["source"]["subchannel"]
        self.assertEqual(alone["tracks"][2]["crcFailing"], 1)
        self.assertEqual(alone["merge"]["unconfirmed"], 1)
        write_subcode(self.sheets[2], self.entries({}))
        agreed = self.convert(self.sheets[1], self.sheets[2])["source"]["subchannel"]
        self.assertEqual((agreed["tracks"][2]["crcFailing"], agreed["tracks"][2]["elsewhere"]), (0, 10))
        self.assertEqual(agreed["merge"]["unconfirmed"], 0)
        self.assertEqual([d["taken"] for d in agreed["merge"]["dumps"]], [self.total - 1, 1, 0])

    def test_qs_with_a_good_crc_that_differ_are_refused(self) -> None:
        # The second dump read a marked sector in place, the first as the protection mastered it.
        write_subcode(self.sheets[0], self.entries({}))
        write_subcode(self.sheets[1], self.entries({self.mark: subchannel_entry(self.mark, 3)}))
        with self.assertRaises(subchannel.SubchannelMergeRefused) as caught:
            self.convert(self.sheets[1])
        self.assertEqual(caught.exception.conflicts, [self.mark])
        self.assertIn(
            f"1 sectors have Q frames with a good CRC that differ between the dumps (sectors {self.mark})", str(caught.exception)
        )
        self.assertFalse((self.dir / "out" / "bincue-split").exists())

    def test_a_dump_with_other_sectors_is_refused(self) -> None:
        # The same tracks, and one byte of the data track's user data read otherwise.
        other = self.sheets[1]
        data = other.parent / "Synth (Track 1).bin"
        changed = bytearray(data.read_bytes())
        changed[2352 * 20 + 100] ^= 0xFF
        data.write_bytes(bytes(changed))
        write_subcode(self.sheets[0], self.entries({}))
        write_subcode(other, self.entries({}))
        with self.assertRaisesRegex(subchannel.SubchannelMergeRefused, "differ from those of Synth.cue"):
            self.convert(other)

    def test_a_dump_with_other_tracks_is_refused(self) -> None:
        other = SyntheticDisc(iso_image(), audio_lengths=[80, 121]).write_split(self.dir / "other", "Synth")
        write_subcode(self.sheets[0], self.entries({}))
        disc = read_cue(other)
        write_subcode(other, disc_subchannel([(t.number, t.start, t.end) for t in disc.tracks], disc.total_sectors))
        with self.assertRaisesRegex(subchannel.SubchannelMergeRefused, "are not those of Synth.cue"):
            self.convert(other)

    def test_a_dump_without_a_subchannel_file_is_refused(self) -> None:
        write_subcode(self.sheets[0], self.entries({}))
        with self.assertRaisesRegex(subchannel.SubchannelMergeRefused, "no subchannel file read from the disc was taken beside"):
            self.convert(self.sheets[1])
        with self.assertRaisesRegex(subchannel.SubchannelMergeRefused, "beside Synth.cue"):
            self.convert(self.sheets[0], sheet=self.sheets[1])

    def test_the_same_dump_twice_is_refused(self) -> None:
        write_subcode(self.sheets[0], self.entries({}))
        with self.assertRaisesRegex(subchannel.SubchannelMergeRefused, "is given twice"):
            self.convert(self.sheets[0])

    def test_a_merge_needs_a_dump_made_before(self) -> None:
        with self.assertRaisesRegex(DiscError, "convert the dump with the others given"):
            archive(output=self.dir / "out", profile=BUILTIN_PROFILES["any"], log=silent_log, drive="E:", subchannel_from=[self.sheets[1]])

    def test_convert_merges_and_prints_the_counts(self) -> None:
        write_subcode(self.sheets[0], self.entries({10: failing(self.entry(10))}))
        write_subcode(self.sheets[1], self.entries({}))
        out, err = io.StringIO(), io.StringIO()
        arguments = ["convert", "--input", str(self.sheets[0]), "--subchannel-from", str(self.sheets[1]), "--output", str(self.dir / "out")]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([*arguments, "--format", "bincue-split", "--accept-personal-use"])
        self.assertEqual(code, EXIT_OK, err.getvalue())
        self.assertIn("subchannel: merged from 2 dumps, Q failing its CRC in 0 sectors (each dump alone: 1, 0)", out.getvalue())

    def test_convert_exits_failed_on_a_refused_merge(self) -> None:
        write_subcode(self.sheets[0], self.entries({}))
        err = io.StringIO()
        arguments = ["convert", "--input", str(self.sheets[0]), "--subchannel-from", str(self.sheets[1]), "--output", str(self.dir / "out")]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = main([*arguments, "--accept-personal-use"])
        self.assertEqual(code, EXIT_FAILED)
        self.assertIn("no subchannel file read from the disc was taken beside", err.getvalue())


class SubchannelRefineTests(unittest.TestCase):
    """``backends.refine_subchannel``, with the program runs recorded instead of made."""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.dir = Path(self._temp.name)
        self.log = self.dir / "Game.log"
        self.calls: list[list[str]] = []

    def tearDown(self) -> None:
        self._temp.cleanup()

    def refine(self, dump_log: str, extra: tuple[str, ...] = (), data_errors: dict | None = None, corrected: int | None = 7) -> dict:  # type: ignore[type-arg]
        self.log.write_text(dump_log)

        def run(command: list[str], log: object, cwd: Path | None = None) -> None:
            self.calls.append([str(c) for c in command[1:]])
            if command[1] == "refine" and corrected is not None:
                with self.log.open("a") as appended:
                    appended.write(f"correction statistics: \n  SCSI: 0 samples\n  C2: 0 samples\n  Q: {corrected} sectors\n")

        with mock.patch.object(tools, "require_tool", return_value=Path("redumper")), mock.patch.object(tools, "run", run):
            return backends.refine_subchannel("E:", self.dir, "Game", silent_log, list(extra), 5, data_errors)

    def test_redumper_rereads_failing_qs_and_splits_again(self) -> None:
        record = self.refine(redumper_log(in_database=False, configured_order="DATA_C2_SUB", detected_order="DATA_SUB_C2"))
        self.assertEqual(record, {"retries": 5, "status": "refined", "corrected": 7})
        refine, split = self.calls
        self.assertEqual(refine[:2], ["refine", "--drive=E:"])
        for argument in ("--refine-subchannel", "--retries=5", "--speed=8", "--drive-sector-order=DATA_SUB_C2", "--image-name=Game"):
            self.assertIn(argument, refine)
        self.assertEqual(split[0], "split")
        self.assertIn("--overwrite", split)

    def test_arguments_given_to_the_backend_come_last(self) -> None:
        self.refine(redumper_log(), extra=("--speed=4",))
        self.assertNotIn("--speed=8", self.calls[0])
        self.assertEqual(self.calls[0][-1], "--speed=4")
        self.assertEqual(self.calls[1][-1], "--speed=4")

    def test_a_log_without_the_statistics_leaves_the_count_unknown(self) -> None:
        self.assertIsNone(self.refine(redumper_log(), corrected=None)["corrected"])

    def test_remaining_data_errors_skip_it(self) -> None:
        record = self.refine(redumper_log(), data_errors={"sectors": 3})
        self.assertEqual(record["status"], "skipped")
        self.assertIn("3 sectors still have data errors", record["reason"])
        self.assertEqual(self.calls, [])

    def test_the_count_of_rereads_is_bounded(self) -> None:
        backends.check_subchannel_retries(backends.SUBCHANNEL_RETRIES_MAX)
        for wrong in (-1, backends.SUBCHANNEL_RETRIES_MAX + 1):
            with self.assertRaises(DiscError):
                backends.check_subchannel_retries(wrong)

    def test_it_needs_a_drive_and_redumper(self) -> None:
        with self.assertRaisesRegex(DiscError, "needs a drive"):
            archive(output=self.dir / "out", profile=BUILTIN_PROFILES["any"], log=silent_log, image=self.dir / "x.cue", subchannel_retries=3)
        with (
            mock.patch.object(backends, "choose_backend", return_value=backends.backend_by_id("cdrdao")),
            mock.patch.object(backends, "rip") as rip,
            self.assertRaisesRegex(DiscError, "only redumper reads the subchannel again"),
        ):
            archive(output=self.dir / "out", profile=BUILTIN_PROFILES["any"], log=silent_log, drive="E:", subchannel_retries=3)
        rip.assert_not_called()


if __name__ == "__main__":
    unittest.main()
