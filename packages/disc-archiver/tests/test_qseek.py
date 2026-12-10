"""The Q timing: zones of a subchannel whose Q frames give other sectors' addresses, found in a
synthetic redumper dump, and reads there and in a control window timed against a simulated drive
that hunts where Q and the sectors disagree."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from collections.abc import Collection
from contextlib import redirect_stderr, redirect_stdout
from functools import cache
from pathlib import Path
from unittest import mock

from fakedrive import FakeDisc, FakeDrive
from synthetic import SyntheticDisc, disc_subchannel, iso_image, write_subcode

from dinorefurb_disc_archiver import backends, cli, dpmmeasure, pipeline, qseek, scsi
from dinorefurb_disc_archiver.cue import read_cue
from dinorefurb_disc_archiver.disc import RAW_SECTOR, DiscError
from dinorefurb_disc_archiver.dpmmeasure import DpmUnavailable, DriveError, TocEntry
from dinorefurb_disc_archiver.profile import BUILTIN_PROFILES
from dinorefurb_disc_archiver.subchannel import open_subchannel

# The zone: Q frames of sectors 3000 to 3199 of the data track give addresses 2,000 sectors back,
# and the dump holds sectors 3000 to 3099 without a sync, as sectors a drive cannot read.
ZONE = (3000, 3200)
OFFSET = -2000
UNREADABLE = range(3000, 3100)
# Longer than a turn at 1x (about 125 ms near the centre), so rotation cannot hide it.
HUNT_NS = 400_000_000
MEDIUM_ERROR = (0x3, 0x11, 0x05)


def silent_log(_: str) -> None:
    pass


@cache
def big_iso() -> bytes:
    """A volume of about 5,000 sectors whose sectors all hold something other than zeros."""
    block = bytes(range(1, 256)) * 9
    return iso_image({"BIG.DAT": b"".join(i.to_bytes(4, "big") + block[: 2044] for i in range(5000))})


def write_dump(
    directory: Path,
    name: str = "Game",
    zone: tuple[int, int] = ZONE,
    extra: dict[int, int] | None = None,
    unreadable: Collection[int] = UNREADABLE,
) -> Path:
    """A redumper dump of the data track and one audio track, with its ``.subcode``: the zone's Qs
    give addresses ``OFFSET`` away, and ``extra`` gives other sectors' Qs. The ``unreadable``
    sectors lose their sync."""
    sheet = SyntheticDisc(big_iso(), audio_lengths=[300]).write_split(directory, name)
    disc = read_cue(sheet)
    tracks = [(t.number, t.start, t.end) for t in disc.tracks]
    elsewhere = {lba: lba + OFFSET for lba in range(*zone)}
    elsewhere.update(extra or {})
    write_subcode(sheet, disc_subchannel(tracks, disc.total_sectors, elsewhere))
    data = directory / f"{name} (Track 1).bin"
    raw = bytearray(data.read_bytes())
    for lba in unreadable:
        raw[lba * RAW_SECTOR : lba * RAW_SECTOR + 12] = bytes(12)
    data.write_bytes(bytes(raw))
    return sheet


class HuntingDrive(FakeDrive):
    """A drive that hunts for ``hunt`` nanoseconds after reading a sector of ``zone``, and fails
    reads of ``unreadable`` sectors with a medium error."""

    def __init__(self, *, zone: tuple[int, int] = ZONE, hunt: float = HUNT_NS, unreadable: range = UNREADABLE, **options: object) -> None:
        super().__init__(FakeDisc(), jitter=0, **options)  # type: ignore[arg-type]
        self.zone = zone
        self.hunt = hunt
        self.unreadable = unreadable
        self.read_sectors: list[int] = []

    def read(self, lba: int) -> None:
        self.read_sectors.append(lba)
        if lba in self.unreadable:
            self._advance(2e9, self.period(lba))
            raise DriveError(f"sector {lba}: unrecovered read error", sense=MEDIUM_ERROR)
        super().read(lba)
        if self.zone[0] <= lba < self.zone[1]:
            self._advance(self.hunt, self.period(lba))


def drive_for(sheet: Path, iso: bytes | None = None, **options: object) -> HuntingDrive:
    """A drive holding the disc dumped to ``sheet``: its TOC and the ISO's sectors."""
    disc = read_cue(sheet)
    iso = big_iso() if iso is None else iso
    toc = [TocEntry(t.number, not t.is_audio, t.index1) for t in disc.tracks]
    toc.append(TocEntry(dpmmeasure.LEAD_OUT, False, disc.total_sectors))
    return HuntingDrive(toc=toc, data=lambda lba: iso[lba * 2048 : (lba + 1) * 2048], **options)


class ScanTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.dir = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def scan(self, **options: object) -> tuple[list[qseek.Zone], list[int]]:
        sheet = write_dump(self.dir, **options)  # type: ignore[arg-type]
        disc = read_cue(sheet)
        return qseek.scan(open_subchannel(sheet.with_suffix(".subcode"), disc), disc)

    def test_a_zone_is_found_with_its_offsets(self) -> None:
        # Ten sectors in the middle of the zone give another offset; four give their own address,
        # which does not split the zone.
        extra = {lba: lba - 1000 for lba in range(3100, 3110)}
        extra.update({lba: lba for lba in range(3150, 3154)})
        zones, misplaced = self.scan(extra=extra)
        self.assertEqual(len(zones), 1)
        zone = zones[0]
        self.assertEqual((zone.track, zone.data, zone.first, zone.end, zone.elsewhere), (1, True, 3000, 3200, 196))
        self.assertEqual(zone.offsets, ((OFFSET, 186), (-1000, 10)))
        self.assertEqual(len(misplaced), 196)
        self.assertEqual(zone.as_json()["last"], 3199)

    def test_short_runs_and_far_apart_sectors_are_no_zone(self) -> None:
        # 15 sectors in a run, and sectors 20 apart, as a drive out of step or a few marks leave them.
        extra = {lba: lba - 1 for lba in range(1000, 1015)}
        extra.update({lba: lba - 5 for lba in range(1500, 2500, 20)})
        zones, misplaced = self.scan(extra=extra)
        self.assertEqual([(z.first, z.end) for z in zones], [ZONE])
        self.assertIn(1000, misplaced)
        self.assertIn(1500, misplaced)

    def test_a_subchannel_out_of_step_is_no_zone(self) -> None:
        zones, misplaced = self.scan(extra={lba: lba + 1 for lba in range(1000, 1400)})
        self.assertEqual([(z.first, z.end) for z in zones], [ZONE])
        self.assertIn(1200, misplaced)
        zones, _ = self.scan(extra={lba: lba + 11 for lba in range(1000, 1400)})
        self.assertEqual([(z.first, z.end) for z in zones], [(1000, 1400), ZONE])

    def test_a_zone_in_an_audio_track_is_marked_as_audio(self) -> None:
        sheet = write_dump(self.dir)
        disc = read_cue(sheet)
        audio = disc.tracks[1]
        zones, _ = self.scan(extra={lba: lba - 100 for lba in range(audio.index1 + 10, audio.index1 + 60)})
        self.assertEqual([(z.track, z.data) for z in zones], [(1, True), (2, False)])

    def test_a_control_window_is_found_clear_of_every_misplaced_q(self) -> None:
        sheet = write_dump(self.dir)
        disc = read_cue(sheet)
        zone = list(range(3000, 3200))
        # As near before the zone as after it: before is taken.
        self.assertEqual(qseek.find_control(disc, 3000, 3200, 200, zone), 3000 - qseek.CONTROL_MARGIN - 200)
        # A misplaced Q at 1900 pushes the window before the zone back past it, so the one after
        # the zone is nearer.
        self.assertEqual(qseek.find_control(disc, 3000, 3200, 200, [1900, *zone]), 3200 + qseek.CONTROL_MARGIN)
        # The window stays inside the data track, which ends at 5030.
        self.assertIsNone(qseek.find_control(disc, 3000, 3200, 2500, zone))
        # With no room before it, the window lies after the zone, in the data track.
        after = qseek.find_control(disc, 300, 500, 200, list(range(300, 500)))
        self.assertEqual(after, 500 + qseek.CONTROL_MARGIN)
        self.assertIsNone(qseek.find_control(disc, 300, 500, 4000, list(range(300, 500))))

    def test_a_control_window_keeps_its_distance_from_every_zone(self) -> None:
        disc = read_cue(write_dump(self.dir))
        own = qseek.Zone(1, True, 3000, 3200, 200, ((OFFSET, 200),))
        other = qseek.Zone(1, True, 1300, 1320, 20, ((-5, 20),))
        misplaced = [*range(1300, 1320), *range(3000, 3200)]
        self.assertEqual(qseek.find_control(disc, 3000, 3200, 200, misplaced, [own]), 3000 - qseek.CONTROL_MARGIN - 200)
        # The window before the zone would lie 480 sectors after the other zone, so the one after
        # the zone is taken.
        self.assertEqual(qseek.find_control(disc, 3000, 3200, 200, misplaced, [own, other]), 3200 + qseek.CONTROL_MARGIN)

    def test_a_control_window_lies_where_most_sectors_are_sound(self) -> None:
        # The nearest window before the zone, 1800 to 1999, holds no sync: the one after the zone is taken.
        sheet = write_dump(self.dir, unreadable=range(1500, 2000))
        disc = read_cue(sheet)
        path = sheet.with_suffix(".subcode")

        def control() -> int:
            file = open_subchannel(path, disc)
            zones, misplaced = qseek.scan(file, disc)
            drive = HuntingDrive()
            result = qseek.measure(drive, drive.clock, disc, file, zones, misplaced, 1, silent_log)
            return result.record["zones"][0]["controlWindow"]["first"]  # type: ignore[index]

        self.assertEqual(control(), 3200 + qseek.CONTROL_MARGIN)
        # With the Qs after the zone failing their CRC as well, a window further back is taken.
        raw = bytearray(path.read_bytes())
        first = (4000 + 45150) * 96
        raw[first : first + 1000 * 96] = bytes(1000 * 96)
        path.write_bytes(bytes(raw))
        self.assertLess(control() + 200, 1500 + 51)

    def test_a_sector_without_user_data_of_the_track_mode_is_not_readable(self) -> None:
        sheet = write_dump(self.dir, unreadable=())
        disc = read_cue(sheet)
        track = disc.tracks[0]
        raw = bytearray(track.source.read_bytes())
        raw[3005 * RAW_SECTOR + 15] = 2
        track.source.write_bytes(bytes(raw))
        self.assertEqual(qseek.readable(track, 3000, 3010), [s for s in range(3000, 3010) if s != 3005])

    def test_only_zones_a_run_fits_in_take_the_places_of_the_timed_ones(self) -> None:
        disc = read_cue(write_dump(self.dir))
        large = [qseek.Zone(1, True, 400 + 100 * i, 440 + 100 * i, 40, ((-5, 40),)) for i in range(qseek.MAXIMUM_ZONES)]
        # More Qs elsewhere than any other, but too short for a run: it is not timed and takes no place.
        short = qseek.Zone(1, True, 2000, 2010, 99, ((-5, 99),))
        smallest = qseek.Zone(1, True, 2500, 2530, 30, ((-5, 30),))
        zones = [*large, short, smallest]
        self.assertEqual(list(qseek.timed_zones(disc, zones)), large)
        qseek.check_extra(disc, zones, [400 + qseek.RUN_SPAN])
        for sector in (2520, 2005, 400 + qseek.RUN_SPAN - 1):
            with self.assertRaisesRegex(DiscError, f"--at {sector} lies in no zone"):
                qseek.check_extra(disc, zones, [sector])
        file = open_subchannel(self.dir / "Game.subcode", disc)
        drive = HuntingDrive()
        result = qseek.measure(drive, drive.clock, disc, file, [short], [], 1, silent_log)
        self.assertEqual((result.record["status"], result.reads), ("unavailable", []))
        self.assertIn("more than 12 sectors after INDEX 01", str(result.record["reason"]))

    def test_spread_keeps_the_ends(self) -> None:
        self.assertEqual(qseek.spread(list(range(100)), 3), [0, 50, 99])
        self.assertEqual(qseek.spread([1, 2], 6), [1, 2])


class MeasureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.dir = Path(self._temp.name)
        self.sheet = write_dump(self.dir)
        self.disc = read_cue(self.sheet)
        self.file = open_subchannel(self.sheet.with_suffix(".subcode"), self.disc)
        self.zones, self.misplaced = qseek.scan(self.file, self.disc)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def measure(self, drive: HuntingDrive, repeats: int = 2, extra: tuple[int, ...] = ()) -> qseek.Result:
        return qseek.measure(drive, drive.clock, self.disc, self.file, self.zones, self.misplaced, repeats, silent_log, extra)

    def test_the_zone_reads_slower_than_its_control(self) -> None:
        drive = HuntingDrive()
        result = self.measure(drive)
        record = result.record
        self.assertEqual((record["status"], record["reason"], record["repeats"]), ("measured", None, 2))
        self.assertEqual(record["drive"], "FAKE DPM-DRIVE 1.0")
        (zone,) = record["zones"]  # type: ignore[misc]
        self.assertTrue(zone["timed"])
        control = zone["controlWindow"]
        self.assertEqual((control["first"], control["sectors"]), (3000 - qseek.CONTROL_MARGIN - 200, 200))
        timing = zone["timing"]
        self.assertGreater(timing["zone"]["run"]["medianMs"], timing["control"]["run"]["medianMs"] + HUNT_NS / 1e6 / 2)
        self.assertGreater(timing["zone"]["far"]["medianMs"], timing["control"]["far"]["medianMs"])
        self.assertEqual(len(result.reads), record["timedReads"])
        self.assertEqual(record["failedReads"], 0)

    def test_runs_lie_on_the_sectors_the_dump_holds_readable(self) -> None:
        result = self.measure(HuntingDrive())
        (zone,) = result.record["zones"]  # type: ignore[misc]
        own = zone["zoneWindow"]
        self.assertEqual(own["unreadableInDump"], len(UNREADABLE))
        self.assertEqual(len(own["runs"]), qseek.RUNS_PER_WINDOW)
        zone_reads = [r["lba"] for r in result.reads if r["window"] == "zone" and r["role"] != "seek"]
        self.assertTrue(zone_reads and all(lba >= 3100 for lba in zone_reads))
        self.assertEqual(own["far"], [3100, 3150, 3199])

    def test_each_read_records_its_q_and_the_pattern(self) -> None:
        result = self.measure(HuntingDrive(), repeats=1)
        (zone,) = result.record["zones"]  # type: ignore[misc]
        point = zone["zoneWindow"]["runs"][0]
        run = [r for r in result.reads if r["window"] == "zone" and r["role"] == "run" and r["point"] == point]
        self.assertEqual([r["lba"] for r in run], [point - back for back in qseek.RUN_PATTERN])
        self.assertEqual([r["q"] for r in run], [point - back + OFFSET for back in qseek.RUN_PATTERN])
        control = [r for r in result.reads if r["window"] == "control"]
        self.assertTrue(all(r["q"] == r["lba"] for r in control if r["role"] != "seek"))
        seeks = [r for r in result.reads if r["role"] == "seek"]
        self.assertTrue(seeks and all(r["lba"] == 0 for r in seeks))

    def test_the_drive_spins_up_before_the_first_timed_read(self) -> None:
        spin_up = 5_000_000_000

        class StoppedDrive(HuntingDrive):
            def read(self, lba: int) -> None:
                if not self.read_sectors:
                    self._advance(spin_up, self.period(lba))
                super().read(lba)

        drive = StoppedDrive()
        result = self.measure(drive, repeats=1)
        self.assertEqual(drive.read_sectors[: dpmmeasure.SPIN_UP_READS], [0] * dpmmeasure.SPIN_UP_READS)
        self.assertEqual(len(drive.read_sectors), dpmmeasure.SPIN_UP_READS + len(result.reads))
        self.assertTrue(all(r["ns"] < spin_up for r in result.reads))  # type: ignore[operator]

    def test_the_zone_and_the_control_take_turns_to_go_first(self) -> None:
        result = self.measure(HuntingDrive(), repeats=2)
        firsts = [next(r["window"] for r in result.reads if r["repeat"] == repeat) for repeat in (0, 1)]
        self.assertEqual(firsts, ["zone", "control"])

    def test_a_failed_read_records_its_sense(self) -> None:
        result = self.measure(HuntingDrive(), repeats=1, extra=(3105,))
        failed = [r for r in result.reads if r["error"] is not None]
        self.assertTrue(failed)
        self.assertEqual(failed[0]["error"]["senseKey"], 3)  # type: ignore[index]
        self.assertEqual((failed[0]["error"]["asc"], failed[0]["error"]["ascq"]), (0x11, 0x05))  # type: ignore[index]
        self.assertEqual(result.record["failedReads"], len(failed))
        (zone,) = result.record["zones"]  # type: ignore[misc]
        self.assertIn(3105, zone["zoneWindow"]["runs"])
        self.assertEqual(zone["timing"]["zone"]["run"]["errors"], len(failed))

    def test_a_drive_whose_reads_all_fail_stops_the_measurement(self) -> None:
        drive = HuntingDrive(unreadable=range(0, 10_000))
        result = self.measure(drive)
        self.assertEqual(result.record["status"], "stopped")
        self.assertIn(f"{qseek.MAXIMUM_ERRORS_IN_A_ROW} reads in a row failed", str(result.record["reason"]))
        self.assertEqual(len(result.reads), qseek.MAXIMUM_ERRORS_IN_A_ROW)
        self.assertIsNone(result.record["zones"][0]["timing"]["control"])  # type: ignore[index]

    def test_a_zone_whose_reads_all_fail_leaves_the_control_timed(self) -> None:
        drive = HuntingDrive(unreadable=range(*ZONE))
        result = self.measure(drive, repeats=2)
        self.assertEqual(result.record["status"], "stopped")
        self.assertIn("failed in the zone at sector 3000, so the rest", str(result.record["reason"]))
        # The zone is given up once, in the first repeat; its control is read in both.
        zone = [r for r in result.reads if r["window"] == "zone"]
        self.assertEqual([r["repeat"] for r in zone], [0] * qseek.MAXIMUM_ERRORS_IN_A_ROW)
        control = [r for r in result.reads if r["window"] == "control"]
        self.assertEqual({r["repeat"] for r in control}, {0, 1})
        self.assertEqual(result.record["zones"][0]["timing"]["control"]["run"]["errors"], 0)  # type: ignore[index]
        self.assertEqual(len(control), 2 * (qseek.RUNS_PER_WINDOW * len(qseek.RUN_PATTERN) + 6))

    def test_the_time_limit_stops_the_measurement_and_keeps_the_reads(self) -> None:
        result = self.measure(HuntingDrive(hunt=qseek.TIME_LIMIT_NS / 30))
        self.assertEqual(result.record["status"], "stopped")
        self.assertIn("time limit", str(result.record["reason"]))
        self.assertTrue(0 < len(result.reads) < 100)

    def test_zones_of_audio_tracks_are_listed_untimed(self) -> None:
        audio = self.disc.tracks[1]
        zone = qseek.Zone(2, False, audio.index1, audio.index1 + 50, 50, ((-100, 50),))
        result = qseek.measure(HuntingDrive(), HuntingDrive().clock, self.disc, self.file, [zone], [], 1, silent_log)
        self.assertEqual(result.reads, [])
        self.assertFalse(result.record["zones"][0]["timed"])  # type: ignore[index]

    def test_repeats_outside_the_limits_are_refused(self) -> None:
        with self.assertRaisesRegex(DiscError, "outside 1 to"):
            self.measure(HuntingDrive(), repeats=0)


class RipTests(unittest.TestCase):
    """A redumper rip whose subchannel has a zone: the reads are timed with no option given, and
    the manifest and the sidecar keep them."""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.dir = Path(self._temp.name)
        self.out = self.dir / "out"
        self.drive = HuntingDrive()

    def tearDown(self) -> None:
        self._temp.cleanup()

    def rip(self, backend: str = "redumper", zone: tuple[int, int] = ZONE, opened: object = None, **options: object) -> dict:  # type: ignore[type-arg]
        def dumped(chosen, drive, directory, name, log, extra):  # type: ignore[no-untyped-def]
            # Sectors without a sync inside the volume would stop the copy, so the rip's dump has none.
            return backends.Dump(write_dump(directory, name, zone=zone, unreadable=()))

        with (
            mock.patch.object(backends, "choose_backend", return_value=backends.backend_by_id(backend)),
            mock.patch.object(backends, "rip", side_effect=dumped),
            mock.patch.object(pipeline, "open_dpm_drive", opened or (lambda drive: (self.drive, self.drive.clock))),
        ):
            return pipeline.archive(
                output=self.out,
                profile=BUILTIN_PROFILES["any"],
                log=silent_log,
                drive="E:",
                name="Game",
                backend=backend,
                formats=["bincue-split"],
                **options,  # type: ignore[arg-type]
            )

    def test_a_rip_times_the_zone_and_keeps_every_read(self) -> None:
        manifest = self.rip(qseek_repeats=1)
        record = manifest["source"]["qSeek"]
        self.assertEqual(record["status"], "measured")
        self.assertIn("Game.subcode has 1 zones (1 in data tracks)", record["trigger"])
        self.assertEqual(record["file"], "archival/Game.qseek.json")
        kept = json.loads((self.out / "archival" / "Game.qseek.json").read_text(encoding="utf-8"))
        self.assertEqual(kept["qSeekSidecar"], 1)
        self.assertEqual(kept["record"], record)
        self.assertEqual(len(kept["reads"]), record["timedReads"])
        self.assertTrue(self.drive.read_sectors)
        # A convert of the archival dump records the timing beside it.
        again = pipeline.archive(
            output=self.dir / "again", profile=BUILTIN_PROFILES["any"], log=silent_log, image=self.out / "archival" / "Game.cue",
            formats=["iso"],
        )
        self.assertEqual(again["source"]["qSeek"], {"status": "besideSource", "file": "Game.qseek.json", "measurement": record})  # type: ignore[index]
        # One that cannot be read does not stop the convert.
        (self.out / "archival" / "Game.qseek.json").write_text("{", encoding="utf-8")
        damaged = pipeline.archive(
            output=self.dir / "damaged", profile=BUILTIN_PROFILES["any"], log=silent_log, image=self.out / "archival" / "Game.cue",
            formats=["iso"],
        )["source"]["qSeek"]  # type: ignore[index]
        self.assertEqual((damaged["status"], damaged["measurement"]), ("besideSource", None))  # type: ignore[index]
        self.assertIn("cannot be read as a Q timing", damaged["reason"])  # type: ignore[index]

    def test_never_skips_the_reads_and_lists_the_zones(self) -> None:
        record = self.rip(qseek_mode="never")["source"]["qSeek"]
        self.assertEqual((record["status"], record["reason"]), ("skipped", "--qseek never was given"))
        self.assertEqual([z["first"] for z in record["zones"]], [ZONE[0]])
        self.assertEqual(self.drive.read_sectors, [])
        self.assertFalse((self.out / "archival" / "Game.qseek.json").exists())

    def test_a_subchannel_without_zones_reads_nothing(self) -> None:
        record = self.rip(zone=(0, 0))["source"]["qSeek"]
        self.assertEqual((record["status"], record["zones"]), ("none", []))
        self.assertEqual(self.drive.read_sectors, [])

    def test_no_drive_layer_is_recorded_as_unavailable(self) -> None:
        def unavailable(drive: str):  # type: ignore[no-untyped-def]
            raise DpmUnavailable("the archiver has no drive layer for linux")

        record = self.rip(opened=unavailable)["source"]["qSeek"]
        self.assertEqual(record["status"], "unavailable")
        self.assertIn("no drive layer", record["reason"])

    def test_a_dump_without_a_subchannel_records_nothing(self) -> None:
        self.assertIsNone(self.rip(backend="cdrdao")["source"]["qSeek"])
        self.assertEqual(self.drive.read_sectors, [])

    def test_an_unknown_mode_is_refused_before_the_disc_is_read(self) -> None:
        with self.assertRaisesRegex(DiscError, "--qseek is one of"):
            self.rip(qseek_mode="sometimes")


class CommandTests(unittest.TestCase):
    """``disc-archiver qseek`` on a dump made before."""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.dir = Path(self._temp.name)
        self.sheet = write_dump(self.dir / "archival")
        self.drive = drive_for(self.sheet)
        self.sidecar = self.dir / "archival" / "Game.qseek.json"

    def tearDown(self) -> None:
        self._temp.cleanup()

    def run_command(self, *extra: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(pipeline, "open_dpm_drive", return_value=(self.drive, self.drive.clock)),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = cli.main(["qseek", "--drive", "E:", "--input", str(self.sheet), "--repeats", "1", *extra])
        return code, out.getvalue(), err.getvalue()

    def test_the_dumped_disc_is_timed_after_the_check(self) -> None:
        code, out, err = self.run_command("--at", "3150")
        self.assertEqual(code, cli.EXIT_OK, err)
        record = json.loads(out)
        self.assertEqual((record["status"], record["trigger"], record["file"]), ("measured", "disc-archiver qseek was run", "Game.qseek.json"))
        self.assertEqual(record["separate"]["at"], [3150])
        self.assertGreaterEqual(record["separate"]["sameDisc"]["sectorsCompared"], pipeline.SAME_DISC_MINIMUM)
        self.assertIn(3150, record["zones"][0]["zoneWindow"]["runs"])
        self.assertEqual(qseek.read_sidecar_record(self.sidecar), record)
        self.assertIn("Q timing: the disc in the drive is the dumped disc", err)

    def test_another_disc_is_refused_before_any_timed_read(self) -> None:
        changed = bytearray(big_iso())
        changed[16 * 2048 + 40 : 16 * 2048 + 50] = b"OTHER_DISC"
        self.drive = drive_for(self.sheet, bytes(changed))
        code, out, err = self.run_command()
        self.assertEqual(code, cli.EXIT_MISMATCH)
        self.assertIn("not the dumped disc", err)
        self.assertEqual((out, self.drive.read_sectors), ("", []))
        self.assertFalse(self.sidecar.exists())

    def test_a_sector_outside_every_zone_is_refused(self) -> None:
        code, _, err = self.run_command("--at", "100")
        self.assertEqual(code, cli.EXIT_FAILED)
        self.assertIn("--at 100 lies in no zone", err)
        self.assertEqual(self.drive.read_sectors, [])

    def test_a_timing_beside_the_dump_is_kept_unless_replaced(self) -> None:
        self.sidecar.write_text("kept", encoding="utf-8")
        code, _, err = self.run_command()
        self.assertEqual(code, cli.EXIT_FAILED)
        self.assertIn("--replace", err)
        self.assertEqual(self.sidecar.read_text(encoding="utf-8"), "kept")
        code, _, err = self.run_command("--replace")
        self.assertEqual(code, cli.EXIT_OK, err)

    def test_a_timing_stopped_early_does_not_replace_a_complete_one(self) -> None:
        code, _, err = self.run_command()
        self.assertEqual(code, cli.EXIT_OK, err)
        complete = self.sidecar.read_bytes()
        self.drive = drive_for(self.sheet, unreadable=range(2000, 10_000))
        code, out, _ = self.run_command("--replace")
        self.assertEqual(code, cli.EXIT_FAILED)
        self.assertEqual((json.loads(out)["status"], json.loads(out)["file"]), ("stopped", None))
        self.assertEqual(self.sidecar.read_bytes(), complete)

    def test_a_dump_without_a_subchannel_file_is_refused(self) -> None:
        self.sheet.with_suffix(".subcode").unlink()
        code, _, err = self.run_command()
        self.assertEqual(code, cli.EXIT_FAILED)
        self.assertIn("no subchannel read from the disc", err)

    def test_a_subchannel_without_zones_reads_nothing(self) -> None:
        sheet = write_dump(self.dir / "plain", zone=(0, 0))
        self.sheet = sheet
        code, out, err = self.run_command()
        self.assertEqual(code, cli.EXIT_OK, err)
        self.assertEqual((json.loads(out)["status"], json.loads(out)["file"]), ("none", None))
        self.assertEqual(self.drive.read_sectors, [])
        self.assertFalse((self.dir / "plain" / "Game.qseek.json").exists())


class SenseTests(unittest.TestCase):
    def test_a_drive_error_carries_its_sense_or_none(self) -> None:
        self.assertIsNone(DriveError("failed").sense)
        self.assertEqual(DriveError("failed", sense=MEDIUM_ERROR).sense, MEDIUM_ERROR)

    def test_only_sense_data_the_drive_returned_is_read(self) -> None:
        returned = bytearray(scsi.SENSE_BYTES)
        self.assertIsNone(scsi.sense_code(bytes(returned)))
        returned[0], returned[2], returned[12], returned[13] = 0xF0, 0x03, 0x11, 0x05
        self.assertEqual(scsi.sense_code(bytes(returned)), MEDIUM_ERROR)


if __name__ == "__main__":
    unittest.main()
