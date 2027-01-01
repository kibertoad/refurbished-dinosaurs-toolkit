"""What the drive found in the first track's pregap, read from redumper's files and kept as ``.pregap.json``."""

from __future__ import annotations

import copy
import functools
import json
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

from synthetic import (
    DUMP_FIRST_LBA,
    DUMP_SAMPLES,
    SyntheticDisc,
    cd_edc,
    edc_sector,
    iso_image,
    redumper_log,
    scramble,
)
from test_redump import dat_xml, rom_xml, run

from dinorefurb_disc_archiver import backends, backfillread, dataerrors, pregapread
from dinorefurb_disc_archiver.cli import EXIT_MISMATCH, EXIT_OK, EXIT_USAGE
from dinorefurb_disc_archiver.cue import read_cue
from dinorefurb_disc_archiver.notice import NOTICE_FILENAME
from dinorefurb_disc_archiver.pipeline import MANIFEST_NAME, archive
from dinorefurb_disc_archiver.profile import BUILTIN_PROFILES

ISO = iso_image()
SKIP, C2, GOOD = 0, 1, 4
# The stand-in drive's read offset, as redumper_log gives it, and its first readable LBA.
READ_OFFSET = 6
START = -135
ZEROS = bytes(2048)
SAFEDISC = "protection: SafeDisc 00000001.TMP, C2: 598, gap range: 377-10376"
COPY = "bincue-split/Game.pregap.json"
Sector = tuple[bytes, int]


@functools.cache
def mode1(lba: int, user: bytes = ZEROS) -> bytes:
    return scramble(edc_sector(lba, user))


def mode2(lba: int, subheader: bytes, body: bytes, edc_at: int | None) -> bytes:
    """A scrambled mode 2 sector of ``subheader`` (twice) and ``body``, with an EDC at ``edc_at``."""
    sector = bytearray(edc_sector(lba, ZEROS)[:16] + bytes(2336))
    sector[15] = 2
    sector[16:24] = subheader * 2
    sector[24 : 24 + len(body)] = body
    if edc_at is not None:
        sector[edc_at : edc_at + 4] = cd_edc(bytes(sector[16:edc_at])).to_bytes(4, "little")
    return scramble(bytes(sector))


def empty(lba: int) -> Sector:
    return mode1(lba), GOOD


def write_dump(
    sheet: Path,
    pregap: Callable[[int], Sector] = empty,
    *,
    offset: int = 0,
    start: int = START,
    log: str | None = None,
    protection: str | None = None,
    sector0: bytes | None = None,
) -> None:
    """redumper's ``.scram``, ``.state`` and ``.log`` beside ``sheet``. ``pregap`` gives the bytes
    and state of each sector of the pregap; samples before those a dump from LBA ``start`` asks for
    stay zero and unread, as redumper leaves them. Written sparsely."""
    grid = (start - dataerrors.STATE_FIRST_LBA) * DUMP_SAMPLES - READ_OFFSET
    base = (-150 - dataerrors.STATE_FIRST_LBA) * DUMP_SAMPLES + offset
    sectors = [pregap(lba) for lba in range(-150, 0)] + [(mode1(0) if sector0 is None else sector0, GOOD), (mode1(1), GOOD)]
    data = bytearray(b"".join(raw for raw, _ in sectors))
    state = bytearray(b"".join(bytes([value]) * DUMP_SAMPLES for _, value in sectors))
    unasked = max(0, min(grid - base, len(state)))
    data[: unasked * 4] = bytes(unasked * 4)
    state[:unasked] = bytes(unasked)
    for suffix, content, scale in ((".scram", data, 4), (".state", state, 1)):
        with sheet.with_suffix(suffix).open("wb") as handle:
            handle.seek(base * scale)
            handle.write(content)
    lines = (*([protection] if protection else []),)
    text = redumper_log(pregap_start=start, write_offset=offset, extra_lines=lines) if log is None else log
    if protection:
        text = text.replace(protection, "*** PROTECTION (time check: 0s)\n\n" + protection)
    sheet.with_suffix(".log").write_text(text, encoding="utf-8")


def short_lead_in(test: unittest.TestCase) -> None:
    """Have the dump files of ``test`` start at LBA -300, so each does not take 100 MB of zeros."""
    patch = mock.patch.object(dataerrors, "STATE_FIRST_LBA", -300)
    patch.start()
    test.addCleanup(patch.stop)


class DumpTests(unittest.TestCase):
    """What redumper's files say."""

    def setUp(self) -> None:
        short_lead_in(self)
        self._temp = tempfile.TemporaryDirectory()
        self.dir = Path(self._temp.name)
        self.sheet = SyntheticDisc(ISO).write_split(self.dir, "Game")

    def tearDown(self) -> None:
        self._temp.cleanup()

    def ranges(self, sheet: Path | None = None) -> list[tuple[int, int, str]]:
        sheet = sheet or self.sheet
        return [(r.first, r.last, r.read) for r in pregapread.from_dump(sheet, read_cue(sheet)).ranges]

    def assert_unknown(self, reason: str) -> None:
        with self.assertRaises(pregapread.PregapReadUnknown) as caught:
            self.ranges()
        self.assertIn(reason, str(caught.exception))

    def test_empty_sectors_and_those_before_the_drives_start(self) -> None:
        write_dump(self.sheet)
        # The read offset puts the last 6 samples of LBA -136 into the first read, so it is partly read.
        self.assertEqual(self.ranges(), [(-150, -136, "notRead"), (-135, -1, "empty")])

    def test_the_files_start_at_redumpers_lead_in(self) -> None:
        with mock.patch.object(dataerrors, "STATE_FIRST_LBA", DUMP_FIRST_LBA):
            write_dump(self.sheet)
            self.assertEqual(self.ranges(), [(-150, -136, "notRead"), (-135, -1, "empty")])

    def test_the_write_offset_moves_the_sectors(self) -> None:
        # At -12 samples the drive's first read starts 6 samples into LBA -135.
        write_dump(self.sheet, offset=-12)
        self.assertEqual(self.ranges(), [(-150, -135, "notRead"), (-134, -1, "empty")])
        write_dump(self.sheet, offset=222)
        self.assertEqual(self.ranges(), [(-150, -136, "notRead"), (-135, -1, "empty")])

    def test_data_failed_and_damaged_sectors(self) -> None:
        def sector(lba: int) -> Sector:
            if lba in (-72, -50):
                return mode1(lba, b"\x01" * 2048), GOOD
            if lba == -40:
                return bytes(2352), SKIP
            if lba == -30:
                return mode1(lba), C2
            return empty(lba)

        write_dump(self.sheet, sector)
        self.assertEqual(
            self.ranges()[1:],
            [
                (-135, -73, "empty"), (-72, -72, "data"), (-71, -51, "empty"), (-50, -50, "data"), (-49, -41, "empty"),
                (-40, -40, "failed"), (-39, -31, "empty"), (-30, -30, "damaged"), (-29, -1, "empty"),
            ],
        )

    def test_zeros_a_drive_returned_without_an_error_are_not_empty(self) -> None:
        # A drive that gives zeros for LBA -150 to -2 and no error, though the disc may hold data there.
        write_dump(self.sheet, lambda lba: (bytes(2352), GOOD) if lba < -1 else empty(lba), start=-151)
        self.assertEqual(self.ranges(), [(-150, -2, "notRead"), (-1, -1, "empty")])

    def test_a_sector_partly_made_of_such_zeros_is_not_read(self) -> None:
        # Reads below LBA -75 give zeros. Each covers samples up to 6 before its sector's end.
        for offset, last in ((0, -76), (-12, -75)):
            base = -150 * DUMP_SAMPLES + offset
            zeros = (-75 * DUMP_SAMPLES - READ_OFFSET - base) * 4
            whole = bytes(zeros) + b"".join(mode1(lba) for lba in range(-150, 0))[zeros:]
            write_dump(self.sheet, lambda lba, whole=whole: (whole[(lba + 150) * 2352 :][:2352], GOOD), offset=offset, start=-152)
            self.assertEqual(self.ranges(), [(-150, last, "notRead"), (last + 1, -1, "empty")])

    def test_made_up_zeros_at_the_end_of_a_mode_2_sector(self) -> None:
        # Its subheader copies then differ, which leaves no EDC to check.
        raw = mode2(-50, b"\x00\x00\x08\x00", ZEROS, 2072)
        part = (DUMP_SAMPLES - READ_OFFSET) * 4
        write_dump(self.sheet, lambda lba: (raw[:part] + bytes(2352 - part), GOOD) if lba == -50 else empty(lba))
        self.assertEqual(self.ranges()[1:], [(-135, -51, "empty"), (-50, -50, "notRead"), (-49, -1, "empty")])

    def test_the_tracks_of_a_dumps_first_session(self) -> None:
        def listed(tracks: int, lead_out: str) -> str:
            lines = [f"  track {n:0{len(lead_out)}} {{ audio }}\n    index 01 {{ LBA: {n * 1000:6}, MSF: 00:00:00 }}" for n in range(1, tracks + 1)]
            return "disc TOC:\n" + "\n".join(lines) + f"\n  track {lead_out} {{ audio }}\n    index 01 {{ LBA: 99000, MSF: 00:00:00 }}\n\nmedia"

        for count, name in ((9, "A"), (12, "AA")):
            tracks, lead_out = pregapread._first_session(listed(count, name))
            self.assertEqual((tracks, lead_out), ([(n, n * 1000) for n in range(1, count + 1)], 99000))

    def test_a_run_that_did_not_dump_is_not_the_dumps(self) -> None:
        dump = redumper_log(pregap_start=START, write_offset=0)
        # redumper logs the drive and then stops: "dump already exists".
        refused = redumper_log(pregap_start=-150).split("*** DUMP")[0] + "*** DUMP (time check: 0s)\n\nerror: dump already exists\n"
        split = "=== 2026-01-03 03:04:05 ====\n\narguments: split\n\ndisc write offset: +0\n"
        for log in (dump + refused, dump + refused + split):
            write_dump(self.sheet, lambda lba: (bytes(2352), SKIP), log=log)
            self.assertEqual(self.ranges(), [(-150, -136, "notRead"), (-135, -1, "failed")])

    def test_zeros_nothing_was_read_into_are_failed_or_not_read(self) -> None:
        write_dump(self.sheet, lambda lba: (bytes(2352), SKIP))
        self.assertEqual(self.ranges(), [(-150, -136, "notRead"), (-135, -1, "failed")])

    def test_a_sector_that_does_not_hold_up_is_damaged(self) -> None:
        wrong_edc = bytearray(mode1(-20))
        wrong_edc[100] ^= 1
        sectors = {-20: bytes(wrong_edc), -19: mode1(-18), -18: b"\x5a" * 2352}
        write_dump(self.sheet, lambda lba: (sectors[lba], GOOD) if lba in sectors else empty(lba))
        self.assertEqual(self.ranges()[1:], [(-135, -21, "empty"), (-20, -18, "damaged"), (-17, -1, "empty")])

    def test_mode_2_sectors(self) -> None:
        form1, form2 = b"\x00\x00\x08\x00", b"\x00\x00\x20\x00"
        broken = bytearray(mode2(-10, form1, ZEROS, 2072))
        broken[500] ^= 1
        sectors = {
            -16: mode2(-16, form1, ZEROS, 2072), -15: mode2(-15, form2, b"", None), -14: mode2(-14, bytes(4), b"", None),
            -13: mode2(-13, form1, b"\x01" * 2048, 2072), -12: mode2(-12, form2, bytes(2323) + b"\x01", 2348),
            # No subheader, so no EDC to judge it by.
            -11: mode2(-11, bytes(4), b"\x02" * 2328, None),
            -10: bytes(broken),
        }
        write_dump(self.sheet, lambda lba: (sectors[lba], GOOD) if lba in sectors else empty(lba))
        self.assertEqual(self.ranges()[1:], [(-135, -14, "empty"), (-13, -11, "data"), (-10, -10, "damaged"), (-9, -1, "empty")])

    def test_an_audio_tracks_zeros_are_not_known_to_be_read(self) -> None:
        # Audio sectors carry no address or EDC, so silence and zeros a drive made up look the same.
        (self.dir / "Audio.bin").write_bytes(bytes(2352 * 10))
        sheet = self.dir / "Audio.cue"
        sheet.write_text('FILE "Audio.bin" BINARY\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n', encoding="utf-8")
        write_dump(sheet, lambda lba: (b"\x01" * 2352 if lba > -5 else bytes(2352), GOOD), sector0=bytes(2352))
        self.assertEqual(self.ranges(sheet), [(-150, -5, "notRead"), (-4, -1, "data")])

    def test_a_dump_that_did_not_ask_for_every_sector_claims_no_failure(self) -> None:
        for arguments in ("--drive=E: --lba-start=-100", "--drive=E: --skip=-90--1"):
            write_dump(
                self.sheet, lambda lba: (bytes(2352), SKIP), log=redumper_log(pregap_start=START, write_offset=0, arguments=arguments)
            )
            self.assertEqual(self.ranges(), [(-150, -1, "notRead")], arguments)

    def test_the_last_split_gives_the_write_offset(self) -> None:
        log = redumper_log(pregap_start=START, write_offset=100)
        log += redumper_log(pregap_start=START, write_offset=-12) + "=== 2026-01-03 03:04:05 ====\n\narguments: split\n\ndisc write offset: +0\n"
        write_dump(self.sheet, log=log)
        self.assertEqual(self.ranges()[-1], (-135, -1, "empty"))

    def test_files_that_do_not_say_it(self) -> None:
        write_dump(self.sheet, log=redumper_log(pregap_start=START))
        self.assert_unknown("gives no disc write offset")
        write_dump(self.sheet, log="nothing")
        self.assert_unknown("does not show a dump and the drive configuration")
        # Sector 0 is not at the offset the log gives, so nor are the others.
        write_dump(self.sheet, log=redumper_log(pregap_start=START, write_offset=30))
        self.assert_unknown("sector 0 is not where the disc write offset 30")
        write_dump(self.sheet)
        state = self.sheet.with_suffix(".state")
        whole = state.read_bytes()
        state.write_bytes(whole[: -DUMP_SAMPLES - 1])
        self.assert_unknown("ends before the end of sector 0")
        state.write_bytes(whole[: -DUMP_SAMPLES - 1] + b"\x09" + whole[-DUMP_SAMPLES:])
        self.assert_unknown("holds the value 9")
        state.unlink()
        self.assert_unknown("Game.state is not beside the dump")


class FileTests(unittest.TestCase):
    """The ``.pregap.json`` file."""

    def setUp(self) -> None:
        self.record = pregapread.PregapRead(
            (pregapread.Range(-150, -136, "notRead"), pregapread.Range(-135, -1, "empty")), 30, "Game.state"
        )
        self.data = json.loads(self.record.text())

    def test_the_format(self) -> None:
        self.assertEqual(
            self.data,
            {
                "format": "dinorefurb-first-track-pregap",
                "version": 1,
                "track1Sectors": 30,
                "ranges": [{"first": -150, "last": -136, "read": "notRead"}, {"first": -135, "last": -1, "read": "empty"}],
            },
        )
        self.assertEqual(pregapread.parse(self.data, "Game.state"), self.record)

    def test_unknown_keys_are_ignored_and_unknown_values_are_not_read(self) -> None:
        self.data["later"] = 1
        self.data["ranges"][1].update(read="guessed", more=2)
        self.assertEqual([r.read for r in pregapread.parse(self.data, "x").ranges], ["notRead", "notRead"])

    def test_what_is_not_such_a_record_is_refused(self) -> None:
        def changed(**fields: object) -> dict[str, object]:
            return {**self.data, **fields}

        whole = {"first": -150, "last": -1, "read": "empty"}
        for data in (
            [], changed(format="other"), changed(version=2), changed(version=True), changed(track1Sectors=0),
            changed(track1Sectors=None), changed(ranges=None), changed(ranges=[]), changed(ranges=[{**whole, "last": -2}]),
            changed(ranges=[{**whole, "last": 0}]), changed(ranges=[{**whole, "first": -149}]), changed(ranges=[whole, whole]),
            changed(ranges=[{"first": -150, "last": -1}]), changed(ranges=[1]),
        ):
            with self.assertRaises(pregapread.DiscError, msg=str(data)):
                pregapread.parse(data, "x")

    def test_the_safedisc_note(self) -> None:
        found = {"protections": ["SafeDisc 00000001.TMP, C2: 598"]}
        partly = pregapread.PregapRead((pregapread.Range(-150, -11, "failed"), pregapread.Range(-10, -1, "empty")), 30, "x")
        self.assertIsNone(pregapread.safedisc_note(self.record, found))
        self.assertIsNone(pregapread.safedisc_note(partly, {"protections": []}))
        self.assertIsNone(pregapread.safedisc_note(partly, None))
        self.assertIn("only 10 of the 75 sectors", pregapread.safedisc_note(partly, found) or "")
        self.assertIn("not known which of the 75 sectors", pregapread.safedisc_note(None, found) or "")


class CopyTests(unittest.TestCase):
    """The record in a rip's copies, its manifest, ``convert``, ``check`` and ``backfill-pregap-read``."""

    def setUp(self) -> None:
        short_lead_in(self)
        self._temp = tempfile.TemporaryDirectory()
        self.dir = Path(self._temp.name)
        self.rip_dir = self.dir / "rips" / "Game (1999)"

    def tearDown(self) -> None:
        self._temp.cleanup()

    def rip(self, dump: Callable[[Path], None] = write_dump, dat: Path | None = None) -> tuple[dict, list[str]]:  # type: ignore[type-arg]
        """A rip by a stand-in redumper whose files ``dump`` writes beside the cue sheet."""

        def stand_in(backend: backends.Backend, drive: str, directory: Path, name: str, log: object, extra: object) -> backends.Dump:
            sheet = SyntheticDisc(ISO).write_split(directory, name)
            dump(sheet)
            return backends.Dump(sheet)

        logged: list[str] = []
        with (
            mock.patch.object(backends, "choose_backend", return_value=backends.backend_by_id("redumper")),
            mock.patch.object(backends, "rip", stand_in),
        ):
            archive(
                output=self.rip_dir, profile=BUILTIN_PROFILES["any"], log=logged.append, drive="E:", name="Game",
                backend="redumper", formats=["bincue-split", "iso"], dat=dat,
            )
        return json.loads((self.rip_dir / MANIFEST_NAME).read_text(encoding="utf-8")), logged

    def make_older(self) -> None:
        """Turn the rip into one an archiver without the record made."""
        path = self.rip_dir / MANIFEST_NAME
        old = copy.deepcopy(json.loads(path.read_text(encoding="utf-8")))
        split, other = old["outputs"]
        split["files"] = [f for f in split["files"] if f["path"] != COPY]
        split["notes"] = [n for n in split["notes"] if not n.startswith("Game.pregap.json")]
        split["verification"]["compared"] = [c for c in split["verification"]["compared"] if "what the drive found" not in c]
        other["notes"] = [n for n in other["notes"] if "what the drive found" not in n]
        del split["firstTrackPregapRead"], old["source"]["firstTrackPregapRead"]
        path.write_bytes((json.dumps(old, indent=2) + "\n").encode("utf-8"))
        (self.rip_dir / COPY).unlink()

    def backfill(self, *extra: str) -> tuple[int, dict, str]:  # type: ignore[type-arg]
        code, text, err = run("backfill-pregap-read", "--input", str(self.dir / "rips"), *extra)
        return code, json.loads(text)["rips"][0] if text else {}, err

    def test_a_rip_keeps_it_beside_the_sheet_and_in_the_manifest(self) -> None:
        manifest, logged = self.rip()
        held = json.loads((self.rip_dir / COPY).read_text(encoding="utf-8"))
        ranges = [{"first": -150, "last": -136, "read": "notRead"}, {"first": -135, "last": -1, "read": "empty"}]
        self.assertEqual(held["ranges"], ranges)
        content = {"track1Sectors": held["track1Sectors"], "ranges": ranges}
        self.assertEqual(held["track1Sectors"], manifest["disc"]["tracks"][0]["length"])
        self.assertEqual(
            manifest["source"]["firstTrackPregapRead"], {"status": "recorded", "origin": "Game.state", **content, "safeDisc": None}
        )
        split, iso = manifest["outputs"]
        self.assertEqual(split["firstTrackPregapRead"], {"file": COPY, **content})
        self.assertIn(COPY, [f["path"] for f in split["files"]])
        self.assertEqual(split["verification"]["status"], "matched")
        self.assertIn("what the drive found in the first track's pregap, in Game.pregap.json", split["verification"]["compared"])
        self.assertTrue(any(f"{COPY} holds it" in n for n in iso["notes"]))
        self.assertIn("of the sectors from LBA -150 to -1, 135 read and empty, 15 not known to have been read", " ".join(logged))
        # The dump stays as redumper wrote it.
        self.assertFalse((self.rip_dir / "archival" / "Game.pregap.json").exists())

    def test_a_rip_whose_files_do_not_say_it_records_why(self) -> None:
        manifest, logged = self.rip(lambda sheet: write_dump(sheet, log=redumper_log(pregap_start=START)))
        record = manifest["source"]["firstTrackPregapRead"]
        self.assertEqual(record["status"], "unknown")
        self.assertIn("no disc write offset", record["reason"])
        self.assertIsNone(manifest["outputs"][0]["firstTrackPregapRead"])
        self.assertFalse((self.rip_dir / COPY).exists())
        self.assertIn("is not known: Game.log gives no disc write offset", " ".join(logged))

    def test_a_safedisc_disc_whose_pregap_was_not_read_is_reported(self) -> None:
        manifest, logged = self.rip(lambda s: write_dump(s, lambda lba: (bytes(2352), SKIP), protection=SAFEDISC))
        self.assertTrue(manifest["source"]["discAnalysis"]["protections"][0].startswith("SafeDisc"))
        note = manifest["source"]["firstTrackPregapRead"]["safeDisc"]
        self.assertIn("none of the 75 sectors", note)
        self.assertIn(f"pregap: {note}", logged)

    def test_a_record_an_earlier_copy_left_beside_the_dump_is_not_this_discs(self) -> None:
        def dump(sheet: Path) -> None:
            write_dump(sheet)
            length = read_cue(sheet).tracks[0].length
            pregapread.PregapRead((pregapread.Range(-150, -1, "data"),), length, "x").write(pregapread.sidecar_path(sheet))

        manifest, _ = self.rip(dump)
        self.assertEqual(manifest["source"]["firstTrackPregapRead"]["ranges"][-1]["read"], "empty")

    def test_the_dat_comparison_leaves_it_out(self) -> None:
        listed = SyntheticDisc(ISO).write_split(self.dir / "listed", "Game")
        dat = self.dir / "redump.dat"
        roms = [rom_xml(listed)] + [rom_xml(p) for p in sorted(listed.parent.glob("Game (Track *).bin"))]
        dat.write_text(dat_xml({"Game": roms}), encoding="utf-8")
        manifest, _ = self.rip(dat=dat)
        self.assertEqual(manifest["redump"]["status"], "matched", manifest["redump"])

    def convert(self, sheet: Path, output: str) -> tuple[dict, str]:  # type: ignore[type-arg]
        out = self.dir / output
        code, text, err = run(
            "convert", "--input", str(sheet), "--output", str(out), "--name", "New", "--format", "bincue-split", "--accept-personal-use"
        )
        self.assertEqual(code, EXIT_OK, text + err)
        return json.loads((out / MANIFEST_NAME).read_text(encoding="utf-8")), text + err

    def test_convert_takes_it_from_the_dump_and_from_a_copy(self) -> None:
        self.rip()
        for source, origin in (("archival/Game.cue", "Game.state"), ("bincue-split/Game.cue", "Game.pregap.json")):
            manifest, _ = self.convert(self.rip_dir / source, origin)
            self.assertEqual(manifest["source"]["firstTrackPregapRead"]["origin"], origin)
            written = self.dir / origin / "bincue-split" / "New.pregap.json"
            self.assertEqual(written.read_bytes(), (self.rip_dir / COPY).read_bytes())

    def test_a_record_of_another_image_is_not_taken(self) -> None:
        self.rip()
        path = self.rip_dir / COPY
        data = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**data, "track1Sectors": data["track1Sectors"] + 1}), encoding="utf-8")
        manifest, logged = self.convert(self.rip_dir / "bincue-split" / "Game.cue", "other")
        self.assertIsNone(manifest["source"]["firstTrackPregapRead"])
        self.assertIn("pregap: Game.pregap.json is not taken: it belongs to an image whose track 1 has", logged)
        path.write_text("{", encoding="utf-8")
        _, logged = self.convert(self.rip_dir / "bincue-split" / "Game.cue", "broken")
        self.assertIn("pregap: Game.pregap.json is not taken: it cannot be read", logged)

    def test_check_compares_it_without_deciding_the_identification(self) -> None:
        self.rip()
        sheet, manifest = self.rip_dir / "bincue-split" / "Game.cue", self.rip_dir / MANIFEST_NAME

        def check() -> tuple[str, str]:
            code, text, err = run("check", "--input", str(sheet), "--manifest", str(manifest))
            self.assertEqual(code, EXIT_OK, err)
            return json.loads(text)["manifest"]["firstTrackPregapRead"]["status"], err

        self.assertEqual(check()[0], "matched")
        path = self.rip_dir / COPY
        path.write_text(path.read_text(encoding="utf-8").replace('"empty"', '"data"'), encoding="utf-8")
        status, err = check()
        self.assertEqual(status, "differs")
        self.assertIn("Game.pregap.json differs from the manifest's", err)
        path.unlink()
        self.assertEqual(check()[0], "missing")

    def test_backfill_writes_what_a_rip_by_this_version_does(self) -> None:
        manifest, _ = self.rip()
        written = (self.rip_dir / COPY).read_bytes()
        self.make_older()
        before = (self.rip_dir / MANIFEST_NAME).read_bytes()
        code, entry, _ = self.backfill()
        self.assertEqual((code, entry["status"], entry["result"]), (EXIT_MISMATCH, "missing", "unchanged"))
        code, entry, err = self.backfill("--add", "--dry-run")
        self.assertEqual((code, entry["result"]), (EXIT_OK, "wouldAdd"), err)
        self.assertEqual(entry["record"]["ranges"][-1], {"first": -135, "last": -1, "read": "empty"})
        self.assertEqual((self.rip_dir / MANIFEST_NAME).read_bytes(), before)
        self.assertFalse((self.rip_dir / COPY).exists())
        (self.rip_dir / NOTICE_FILENAME).unlink()
        code, entry, err = self.backfill("--add", "--accept-personal-use")
        self.assertEqual((code, entry["result"]), (EXIT_OK, "added"), err)
        self.assertTrue((self.rip_dir / NOTICE_FILENAME).is_file())
        self.assertEqual((self.rip_dir / COPY).read_bytes(), written)
        after = json.loads((self.rip_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
        [update] = after.pop("inPlaceUpdates")
        self.assertEqual(update["change"], "firstTrackPregapRead")
        self.assertEqual(json.dumps(after), json.dumps(manifest))
        code, entry, _ = self.backfill("--add", "--accept-personal-use")
        self.assertEqual((code, entry["status"], entry["result"]), (EXIT_OK, "complete", "unchanged"))

    def test_backfill_needs_the_notice_accepted(self) -> None:
        self.rip()
        self.assertEqual(self.backfill("--add")[0], EXIT_USAGE)
        self.assertEqual(self.backfill("--dry-run")[0], EXIT_USAGE)

    def test_backfill_refuses_what_it_cannot_settle(self) -> None:
        self.rip()
        path = self.rip_dir / COPY
        held = path.read_bytes()
        path.write_bytes(held.replace(b"empty", b"data"))
        self.assertEqual(self.backfill()[1]["status"], "problem")
        self.make_older()
        path.write_bytes(held)
        self.assertEqual(self.backfill()[1]["status"], "notInManifest")
        path.write_bytes(held.replace(b"empty", b"data"))
        code, entry, _ = self.backfill("--add", "--accept-personal-use")
        self.assertEqual((code, entry["status"]), (EXIT_MISMATCH, "problem"))
        self.assertEqual(path.read_bytes(), held.replace(b"empty", b"data"))

    def test_backfill_leaves_a_rip_without_redumpers_files_as_unknown(self) -> None:
        self.rip()
        self.make_older()
        (self.rip_dir / "archival" / "Game.state").unlink()
        before = (self.rip_dir / MANIFEST_NAME).read_bytes()
        code, entry, _ = self.backfill("--add", "--accept-personal-use")
        self.assertEqual((code, entry["status"]), (EXIT_OK, "unknown"))
        self.assertIn("Game.state is not beside the dump", entry["reason"])
        self.assertEqual((self.rip_dir / MANIFEST_NAME).read_bytes(), before)

    def make_image(self, *, log: str | None = None, disc: bytes = ISO, repaired: tuple[int, ...] = ()) -> bytes:
        """Turn the rip into one whose manifest names an image as its source, with redumper's whole
        dump of ``disc`` in ``archival``. The copy differs from it in the sectors ``repaired``."""
        self.rip()
        self.make_older()
        archival = self.rip_dir / "archival"
        split = read_cue(self.rip_dir / "bincue-split" / "Game.cue")
        track = split.tracks[0]
        for path in archival.iterdir():
            path.unlink()
        sectors = [edc_sector(lba, disc[lba * 2048 : (lba + 1) * 2048]) for lba in range(track.length)]
        whole = bytearray(track.source.read_bytes())
        whole[: track.length * 2352] = b"".join(
            edc_sector(lba, b"\x77" * 2048) if lba in repaired else edc_sector(lba, ISO[lba * 2048 : (lba + 1) * 2048])
            for lba in range(track.length)
        )
        track.source.write_bytes(whole)
        if log is None:
            lines = ["disc TOC:"]
            for t in split.tracks:
                lines += [f"  track {t.number} {{ x }}", f"    index 01 {{ LBA: {t.index1:6}, MSF: 00:00:00 }}"]
            lines += ["  track A {  data }", f"    index 01 {{ LBA: {split.total_sectors:6}, MSF: 00:00:00 }}", "", ""]
            head, tail = redumper_log(pregap_start=START, write_offset=0).split("disc TOC:")
            log = head + "\n".join(lines) + tail[tail.index("media errors") :]
        write_dump(archival / "Raw.cue", log=log)
        rest = split.total_sectors - 2
        for suffix, scale in ((".scram", 4), (".state", 1)):
            with (archival / f"Raw{suffix}").open("r+b") as handle:
                handle.seek(-dataerrors.STATE_FIRST_LBA * DUMP_SAMPLES * scale)
                body = b"".join(scramble(s) for s in sectors) if scale == 4 else bytes([GOOD]) * (len(sectors) * DUMP_SAMPLES)
                handle.write(body + bytes([GOOD]) * ((rest + 2 - len(sectors)) * DUMP_SAMPLES * scale))
        path = self.rip_dir / MANIFEST_NAME
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["source"] = {"kind": "image", "file": "Game.cue", "discAnalysis": None, "handFilled": {"why": "repaired"}}
        path.write_bytes((json.dumps(manifest, indent=2) + "\n").encode("utf-8"))
        return path.read_bytes()

    def test_backfill_takes_the_dump_of_an_image_by_its_files(self) -> None:
        self.make_image(repaired=(20,))
        code, entry, err = self.backfill("--add", "--accept-personal-use")
        self.assertEqual((code, entry["result"]), (EXIT_OK, "added"), err)
        self.assertEqual(entry["record"]["ranges"][-1], {"first": -135, "last": -1, "read": "empty"})
        self.assertIn("STANDIN DRIVE 100", entry["evidence"])
        after = json.loads((self.rip_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
        source = after["source"]
        self.assertEqual(source["firstTrackPregapRead"]["origin"], "Raw.state")
        self.assertEqual((source["kind"], source["file"], source["handFilled"]), ("image", "Game.cue", {"why": "repaired"}))
        self.assertIn("The manifest's source is an image: Raw.log shows redumper's dump", after["inPlaceUpdates"][0]["detail"])
        self.assertEqual(self.backfill()[1]["status"], "complete")

    def assert_image_refused(self, before: bytes, status: str, reason: str) -> None:
        _, entry, _ = self.backfill("--add", "--accept-personal-use")
        self.assertEqual(entry["status"], status, entry["reason"])
        self.assertIn(reason, entry["reason"])
        self.assertEqual((self.rip_dir / MANIFEST_NAME).read_bytes(), before)
        self.assertFalse((self.rip_dir / COPY).exists())

    def test_backfill_refuses_an_images_files_without_a_dump_from_a_drive(self) -> None:
        before = self.make_image(log="=== 2026-01-03 03:04:05 ====\n\narguments: split\n\ndisc write offset: +0\n")
        self.assert_image_refused(before, "unknown", "does not show a dump and the drive configuration")

    def test_backfill_refuses_an_images_files_of_another_disc(self) -> None:
        other = bytes(b ^ 0x55 for b in ISO)
        self.assert_image_refused(self.make_image(disc=other), "problem", "not known to be of the image's disc")

    def test_backfill_does_not_take_sectors_of_zeros_as_proof(self) -> None:
        # Sectors of zeros are the same on any disc, so a dump that shares only those proves nothing.
        with mock.patch(f"{__name__}.ISO", ISO[: 20 * 2048] + bytes(len(ISO) - 20 * 2048)):
            before = self.make_image()
            self.assert_image_refused(before, "problem", "not known to be of the image's disc")

    def test_backfill_refuses_an_images_files_of_another_mastering(self) -> None:
        # Only the volume descriptor differs, as in the time it gives.
        other = bytearray(ISO)
        other[16 * 2048 + 820] ^= 1
        self.assert_image_refused(self.make_image(disc=bytes(other)), "problem", "the volume descriptor differs")

    def test_backfill_does_not_take_an_images_files_without_the_volume_descriptor(self) -> None:
        before = self.make_image()
        with (self.rip_dir / "archival" / "Raw.state").open("r+b") as state:
            state.seek((16 - dataerrors.STATE_FIRST_LBA) * DUMP_SAMPLES + 100)
            state.write(bytes([C2]))
        self.assert_image_refused(before, "unknown", "sector 16, the volume descriptor, was not read without an error")

    def test_backfill_keeps_the_safedisc_note_after_a_refused_run(self) -> None:
        self.make_image()
        log = self.rip_dir / "archival" / "Raw.log"
        refused = redumper_log(pregap_start=START).split("disc TOC:")[0] + "error: dump already exists\n"
        text = log.read_text(encoding="utf-8") + f"\n*** PROTECTION (time check: 0s)\n\n{SAFEDISC}\n" + refused
        log.write_text(text, encoding="utf-8")
        with (self.rip_dir / "archival" / "Raw.state").open("r+b") as state:
            state.seek((-3 - dataerrors.STATE_FIRST_LBA) * DUMP_SAMPLES)
            state.write(bytes([C2]) * DUMP_SAMPLES)
        self.assertIn("only 74 of the 75 sectors", self.backfill()[1]["safeDisc"] or "")

    def test_backfill_takes_a_dump_whose_end_the_drives_offset_cut_off(self) -> None:
        self.make_image()
        archival = self.rip_dir / "archival"
        total = read_cue(self.rip_dir / "bincue-split" / "Game.cue").total_sectors
        log = archival / "Raw.log"
        # The end of a dump at read offset +667 without overread. Only the size check uses it here.
        log.write_text(log.read_text(encoding="utf-8").replace("read offset: +6,", "read offset: +667,"), encoding="utf-8")
        size = (total - dataerrors.STATE_FIRST_LBA) * DUMP_SAMPLES - 667
        for suffix, scale in ((".state", 1), (".scram", 4)):
            with (archival / f"Raw{suffix}").open("r+b") as handle:
                handle.truncate(size * scale)
        self.assertEqual(self.backfill()[1]["status"], "missing", self.backfill()[1]["reason"])

    def test_backfill_refuses_an_images_files_with_another_layout(self) -> None:
        self.assert_image_refused(
            self.make_image(log=redumper_log(pregap_start=START, write_offset=0, lead_out=999)), "problem", "does not list the tracks and lead-out"
        )

    def test_backfill_replaces_an_unknown_record(self) -> None:
        # The rip's log gave no write offset, and a later split logged it.
        self.rip(lambda sheet: write_dump(sheet, log=redumper_log(pregap_start=START)))
        log = self.rip_dir / "archival" / "Game.log"
        log.write_text(log.read_text(encoding="utf-8") + "\ndisc write offset: +0\n", encoding="utf-8")
        code, entry, err = self.backfill("--add", "--accept-personal-use")
        self.assertEqual((code, entry["result"]), (EXIT_OK, "added"), err)
        after = json.loads((self.rip_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
        self.assertEqual(after["source"]["firstTrackPregapRead"]["status"], "recorded")
        split = after["outputs"][0]
        self.assertEqual(split["firstTrackPregapRead"]["file"], COPY)
        self.assertEqual([f["path"] for f in split["files"]].count(COPY), 1)
        self.assertEqual(self.backfill()[1]["status"], "complete")

    def test_backfill_reports_a_rip_it_cannot_write(self) -> None:
        self.rip()
        self.make_older()
        with mock.patch.object(backfillread, "_replace", side_effect=PermissionError("in use")):
            code, entry, _ = self.backfill("--add", "--accept-personal-use")
        self.assertEqual((code, entry["result"], entry["refusal"]), (EXIT_MISMATCH, "refused", "in use"))

    def test_a_failed_backfill_leaves_no_file(self) -> None:
        self.rip()
        self.make_older()
        with mock.patch.object(backfillread, "_replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
            backfillread.add(self.rip_dir, lambda _: None)
        self.assertFalse((self.rip_dir / COPY).exists())


if __name__ == "__main__":
    unittest.main()
