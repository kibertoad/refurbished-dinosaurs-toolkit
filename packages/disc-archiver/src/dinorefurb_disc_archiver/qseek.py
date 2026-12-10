"""Timing reads where the disc's Q subchannel gives other sectors' addresses. See ADR 0054.

Some protections master runs of Q frames that copy the addresses of sectors elsewhere on the
disc, while the sectors' headers keep their own. A drive seeks by Q and confirms a data sector by
its header, so a read sent into such a run finds Q addresses it does not expect and hunts before
it settles: on the pressed disc the read is slow, and on a copy whose Q was generated from the
table of contents it is quick. The data is the same either way, so a protection that times the
reads tells the disc from a copy. An emulator that models it needs the times of a real drive.

After a dump whose subchannel was read (redumper's ``.subcode``), :func:`scan` finds the zones
of a data track where the Q frames with a good CRC give another sector's address, and
:func:`measure` times single-sector READ(10) commands there and in a control window of the same
size, away from every zone, where no Q gives another sector's address and most sectors have
their Q in place and readable data:

- runs of the pattern a protection was seen to read (dividebysandwich/rust-dos#3764): from a
  sector ``E``, descending by two in three overlapping groups of four, ``E`` to ``E - 12``;
- reads of single sectors of the zone (its first, middle and last readable ones), each after a
  read of the first data track's first sector, so the drive comes from far away.

Each read is timed alone, from sending the command to its completion, with Force Unit Access so
the drive goes to the disc. The data read is discarded. The run endpoints are spread over the
sectors the dump holds as readable data sectors, since sectors without a valid sync or header
fail in a drive. The pattern runs ``repeats`` times, the zone and the control taking turns to go
first. Every read is recorded with its sector, the Q address the dump holds for it, its time
and any error with its sense code. A few reads before the first one, which are not recorded, let
the drive spin the disc up.

The drive is anything with ``read`` and ``description`` (see :class:`dpmmeasure.Drive`).
"""

from __future__ import annotations

import bisect
import json
import statistics
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .backends import OUT_OF_STEP_SECTORS
from .disc import RAW_SECTOR, Disc, DiscError, NotDataSector, Track, header_lba, user_data
from .dpmmeasure import SPIN_UP_READS, Clock, Drive, DriveError
from .subchannel import CHANNEL_BYTES, ENTRY_BYTES, SubchannelFile, q_address
from .tools import Log

SIDECAR_SUFFIX = ".qseek.json"
SIDECAR_VERSION = 1
# Sectors whose Q gives another address join one zone when each lies at most this many sectors
# after the one before, so a few sectors whose Q is in place or fails its CRC do not split a zone.
MERGE_GAP = 16
# A zone holds at least this many such sectors. A few are SecuROM marks or stray Qs.
MINIMUM_ZONE = 16
# The most zones timed, the largest first; the others are listed untimed.
MAXIMUM_ZONES = 8
# The most distinct offsets (Q address minus sector) a zone lists, the commonest first.
MAXIMUM_OFFSETS = 8
# The pattern of dividebysandwich/rust-dos#3764, as sectors before its first: three groups of
# four reads, descending by two.
RUN_PATTERN = (0, 2, 4, 6, 6, 8, 10, 12, 5, 7, 9, 11)
RUN_SPAN = max(RUN_PATTERN)
RUNS_PER_WINDOW = 6
# The control window lies at least this far from the zone, so the hunting the zone causes is
# over before it, and is searched outwards from there in steps of a quarter of its size.
CONTROL_MARGIN = 1000
# The least share of a control window's sectors that have their Q in place, and that the dump
# holds readable. Scratches fail a few Qs of any window; where most fail, a drive hunts as well.
CONTROL_SOUND_SHARE = 0.75
DEFAULT_REPEATS = 3
MAXIMUM_REPEATS = 10
# A measurement stops after this long, and keeps what it timed: a drive that retries every read
# for seconds. After this many reads in a row fail it leaves out the rest of that window, or stops
# when the drive cannot read the first data sector either: it lost the disc.
TIME_LIMIT_NS = 20 * 60 * 1_000_000_000
MAXIMUM_ERRORS_IN_A_ROW = 50
NS_PER_MS = 1_000_000


@dataclass(frozen=True)
class Zone:
    """Sectors ``first`` to ``end - 1`` of a track where Q frames give other sectors' addresses.

    ``elsewhere`` counts the sectors whose Q has a good CRC and gives an address more than
    ``OUT_OF_STEP_SECTORS`` away; the rest of the zone (fewer than ``MERGE_GAP`` sectors at a time)
    has Qs in place, nearer ones or ones failing their CRC.
    ``offsets`` gives the commonest differences between the Q address and the sector, with how
    many sectors have each.
    """

    track: int
    data: bool
    first: int
    end: int
    elsewhere: int
    offsets: tuple[tuple[int, int], ...]

    def as_json(self) -> dict[str, object]:
        """The record's form."""
        return {
            "track": self.track,
            "kind": "data" if self.data else "audio",
            "first": self.first,
            "last": self.end - 1,
            "sectors": self.end - self.first,
            "elsewhere": self.elsewhere,
            "offsets": [{"offset": offset, "sectors": count} for offset, count in self.offsets],
        }


def check_repeats(repeats: int) -> None:
    """:raises DiscError: ``repeats`` is outside 1 to ``MAXIMUM_REPEATS``."""
    if not 1 <= repeats <= MAXIMUM_REPEATS:
        raise DiscError(f"{repeats} repeats of the Q timing is outside 1 to {MAXIMUM_REPEATS}")


def scan(file: SubchannelFile, disc: Disc) -> tuple[list[Zone], list[int]]:
    """The zones of ``disc`` where the Q frames of ``file`` give other sectors' addresses, in disc
    order, and every sector whose Q with a good CRC gives another address, sorted.

    A zone lies inside one track, from its INDEX 00, and holds at least ``MINIMUM_ZONE`` such
    sectors, none more than ``MERGE_GAP`` sectors from the next. A Q of a sector at most
    ``OUT_OF_STEP_SECTORS`` away makes no zone: a drive that returns its subchannel out of step
    with its data leaves thousands of those, whatever the pressing holds.
    """
    zones: list[Zone] = []
    misplaced: list[int] = []
    for track in disc.tracks:
        runs: list[tuple[int, int, dict[int, int]]] = []
        lba = track.start
        for chunk in file.iter_deinterleaved(track.start, track.end):
            for at in range(CHANNEL_BYTES, len(chunk), ENTRY_BYTES):
                address = q_address(chunk[at : at + CHANNEL_BYTES])
                if address is not None and address is not False and address != lba:
                    misplaced.append(lba)
                    if abs(address - lba) <= OUT_OF_STEP_SECTORS:
                        lba += 1
                        continue
                    if runs and lba - runs[-1][1] <= MERGE_GAP:
                        first, _, offsets = runs[-1]
                        runs[-1] = (first, lba, offsets)
                    else:
                        runs.append((lba, lba, {}))
                    offsets = runs[-1][2]
                    offsets[address - lba] = offsets.get(address - lba, 0) + 1
                lba += 1
        for first, last, offsets in runs:
            count = sum(offsets.values())
            if count >= MINIMUM_ZONE:
                common = sorted(offsets.items(), key=lambda item: (-item[1], item[0]))[:MAXIMUM_OFFSETS]
                zones.append(Zone(track.number, not track.is_audio, first, last + 1, count, tuple(common)))
    return zones, misplaced


def readable(track: Track, first: int, end: int) -> list[int]:
    """The sectors ``first`` to ``end - 1`` of ``track`` that the dump holds as data sectors whose
    sync and header give their own address and which hold user data of the track's mode: those a
    drive's READ(10) can return, which leaves out MODE2 form 2 sectors. Every sector of a track
    stored as user data counts."""
    if track.storage == "cooked":
        return list(range(first, end))
    found = []
    lba = first
    for chunk in track.iter_raw(first - track.index1, end - track.index1):
        for at in range(0, len(chunk), RAW_SECTOR):
            if header_lba(chunk[at : at + 16]) == lba and _holds_user_data(chunk[at : at + RAW_SECTOR], track, lba):
                found.append(lba)
            lba += 1
    return found


def _holds_user_data(sector: bytes, track: Track, lba: int) -> bool:
    try:
        user_data(sector, track.mode, lba)
    except NotDataSector:
        return False
    return True


def sound(file: SubchannelFile, disc: Disc, start: int, length: int) -> bool:
    """Whether at least ``CONTROL_SOUND_SHARE`` of the ``length`` sectors from ``start``, inside one
    data track, have a Q that gives their own address, and as many are :func:`readable`. A drive
    hunts where Qs fail their CRC too, so a window of such sectors is no control."""
    allowed = length - CONTROL_SOUND_SHARE * length
    missing = 0
    lba = start
    for chunk in file.iter_deinterleaved(start, start + length):
        for at in range(CHANNEL_BYTES, len(chunk), ENTRY_BYTES):
            address = q_address(chunk[at : at + CHANNEL_BYTES])
            missing += address is None or address is False or address != lba
            lba += 1
        if missing > allowed:
            return False
    track = next(t for t in disc.data_tracks if t.index1 <= start < t.end)
    return length - len(readable(track, start, start + length)) <= allowed


def find_control(
    disc: Disc,
    zone_first: int,
    zone_end: int,
    length: int,
    misplaced: Sequence[int],
    avoid: Sequence[Zone] = (),
    accept: Callable[[int], bool] | None = None,
) -> int | None:
    """The first sector of a window of ``length`` sectors inside a data track, from its INDEX 01,
    where no Q gives another sector's address, nearest to the zone and at least
    ``CONTROL_MARGIN`` sectors from it and from each zone of ``avoid``; None when there is none.
    ``accept`` is asked about the first sector of each such window and may refuse it."""
    spans = [(t.index1, t.end) for t in disc.data_tracks]

    def clean(start: int) -> bool:
        if not any(a <= start and start + length <= b for a, b in spans):
            return False
        # A drive seeking into a window beside another zone can land in it and hunt there too.
        if any(z.first - CONTROL_MARGIN < start + length and start < z.end + CONTROL_MARGIN for z in avoid):
            return False
        if bisect.bisect_left(misplaced, start + length) != bisect.bisect_left(misplaced, start):
            return False
        return accept is None or accept(start)

    step = max(16, length // 4)
    before = zone_first - CONTROL_MARGIN - length
    while before >= 0 and not clean(before):
        before -= step
    after = zone_end + CONTROL_MARGIN
    limit = disc.total_sectors - length
    if before >= 0:
        # A window after the zone is taken only when it is nearer than the one found before it.
        limit = min(limit, zone_end + (zone_first - before - length) - 1)
    while after <= limit and not clean(after):
        after += step
    if after <= limit:
        return after
    return before if before >= 0 else None


def timed_zones(disc: Disc, zones: Iterable[Zone]) -> dict[Zone, int]:
    """The zones :func:`measure` times, at most ``MAXIMUM_ZONES``, the largest first: those of
    data tracks where more than ``RUN_SPAN`` sectors follow INDEX 01, so a run fits. Each maps to
    the first sector its reads use, INDEX 01 for a zone that starts in the pregap."""
    tracks = {t.number: t for t in disc.tracks}
    chosen: dict[Zone, int] = {}
    for zone in sorted((z for z in zones if z.data), key=lambda z: (-z.elsewhere, z.first)):
        first = max(zone.first, tracks[zone.track].index1)
        if zone.end - first > RUN_SPAN:
            chosen[zone] = first
            if len(chosen) == MAXIMUM_ZONES:
                break
    return chosen


def check_extra(disc: Disc, zones: Iterable[Zone], extra: Iterable[int]) -> None:
    """:raises DiscError: a sector of ``extra`` is not one a run of a timed zone can start at."""
    chosen = timed_zones(disc, zones)
    for sector in sorted(set(extra)):
        if not any(first + RUN_SPAN <= sector < zone.end for zone, first in chosen.items()):
            starts = ", ".join(f"{first + RUN_SPAN}-{zone.end - 1}" for zone, first in sorted(chosen.items(), key=lambda i: i[1]))
            raise DiscError(
                f"--at {sector} lies in no zone of a data track that is timed (the {MAXIMUM_ZONES} largest), at least "
                f"{RUN_SPAN} sectors after its start and its track's INDEX 01; runs can start at {starts or 'none'}"
            )


def spread(candidates: Sequence[int], count: int) -> list[int]:
    """Up to ``count`` of ``candidates`` evenly spread, the first and last included, in order."""
    if len(candidates) <= count:
        return list(candidates)
    if count == 1:
        return [candidates[len(candidates) // 2]]
    return sorted({candidates[round(i * (len(candidates) - 1) / (count - 1))] for i in range(count)})


@dataclass(frozen=True)
class Window:
    """A stretch of sectors that is timed: a zone, or its control. ``runs`` are the first sectors
    of the runs of ``RUN_PATTERN``, ``far`` the sectors read after the home sector."""

    first: int
    end: int
    runs: tuple[int, ...]
    far: tuple[int, ...]
    unreadable: int

    def plan(self, home: int) -> list[tuple[str, int, int]]:
        """The reads, as (role, point, sector): ``run`` reads of each run from its point,
        ``seek`` to the home sector before each ``far`` read."""
        reads = [("run", point, point - back) for point in self.runs for back in RUN_PATTERN]
        for point in self.far:
            reads += [("seek", point, home), ("far", point, point)]
        return reads

    def as_json(self) -> dict[str, object]:
        """The record's form."""
        return {
            "first": self.first,
            "last": self.end - 1,
            "sectors": self.end - self.first,
            "unreadableInDump": self.unreadable,
            "runs": list(self.runs),
            "far": list(self.far),
        }


def window(track: Track, first: int, end: int, extra: Iterable[int] = ()) -> Window:
    """The reads of the sectors ``first`` to ``end - 1`` of ``track``: runs that start at
    ``RUNS_PER_WINDOW`` sectors spread over those the dump holds readable, preferring sectors
    whose run lies on readable sectors, plus ``extra``; far reads at the first, middle and last
    readable sectors."""
    good = readable(track, first, end)
    held = set(good)
    starts = [s for s in good if s - RUN_SPAN >= first]
    whole = [s for s in starts if s - RUN_SPAN in held and all(s - back in held for back in RUN_PATTERN)]
    pool = whole or starts or list(range(min(first + RUN_SPAN, end - 1), end))
    runs = sorted(set(spread(pool, RUNS_PER_WINDOW)) | set(extra))
    anchors = good or list(range(first, end))
    far = tuple(sorted({anchors[0], anchors[len(anchors) // 2], anchors[-1]}))
    return Window(first, end, tuple(runs), far, (end - first) - len(good))


def mirror(point: int, zone: Window, control_first: int, control_end: int) -> int:
    """Where ``point`` of the zone lies in a control window: at the same share of it, kept where a
    run starting there stays inside it."""
    share = (point - zone.first) / max(1, zone.end - zone.first - 1)
    place = control_first + round(share * (control_end - control_first - 1))
    return min(max(place, control_first + RUN_SPAN), control_end - 1)


@dataclass
class Result:
    """A measurement: its ``record`` (the manifest's ``source.qSeek`` without ``trigger`` and
    ``file``) and every timed read."""

    record: dict[str, object]
    reads: list[dict[str, object]]


def _summary(reads: Iterable[Mapping[str, object]], role: str) -> dict[str, object]:
    chosen = [r for r in reads if r["role"] == role]
    times = [int(r["ns"]) for r in chosen if r["error"] is None]  # type: ignore[call-overload]
    return {
        "reads": len(chosen),
        "errors": sum(1 for r in chosen if r["error"] is not None),
        "medianMs": round(statistics.median(times) / NS_PER_MS, 3) if times else None,
        "minMs": round(min(times) / NS_PER_MS, 3) if times else None,
        "maxMs": round(max(times) / NS_PER_MS, 3) if times else None,
    }


def _q_addresses(file: SubchannelFile, sectors: Collection[int]) -> dict[int, int | None]:
    """The address the Q of each sector gives, None when its CRC fails or it gives none."""
    found: dict[int, int | None] = {}
    for lba in sectors:
        entry = next(file.iter_deinterleaved(lba, lba + 1))
        address = q_address(entry[CHANNEL_BYTES : 2 * CHANNEL_BYTES])
        found[lba] = None if address is None or address is False else int(address)
    return found


def _error(error: DriveError) -> dict[str, object]:
    record: dict[str, object] = {"message": str(error)}
    if error.sense is not None:
        record.update(senseKey=error.sense[0], asc=error.sense[1], ascq=error.sense[2])
    return record


def measure(
    drive: Drive,
    clock: Clock,
    disc: Disc,
    file: SubchannelFile,
    zones: Sequence[Zone],
    misplaced: Sequence[int],
    repeats: int,
    log: Log,
    extra: Collection[int] = (),
) -> Result:
    """Time the reads of each data zone, at most ``MAXIMUM_ZONES`` (the largest), and of its
    control, ``repeats`` times. ``extra`` adds runs that start at those sectors to the zones
    that hold them. Zones of audio tracks, and further ones, are listed untimed with the reason.

    The record's ``status`` is ``measured``, or ``stopped`` with a ``reason`` when some planned
    reads were not made; what was timed is kept either way. The time limit ends the measurement.
    A row of failed reads ends it when the home sector cannot be read then either; when it can,
    the drive still reads the disc, so only the rest of that window is left out. It is
    ``unavailable``, with nothing read, when no zone can be timed (see :func:`timed_zones`).
    """
    check_repeats(repeats)
    home = disc.first_data_track().index1
    chosen = timed_zones(disc, zones)
    listed: list[dict[str, object]] = []
    planned: list[tuple[int, str, list[tuple[str, int, int]]]] = []
    tracks = {t.number: t for t in disc.tracks}
    for index, zone in enumerate(zones):
        entry = zone.as_json()
        listed.append(entry)
        if not zone.data:
            entry.update(timed=False, reason="the zone lies in an audio track, and READ(10) reads data sectors")
            continue
        track = tracks[zone.track]
        first = max(zone.first, track.index1)
        if zone.end - first <= RUN_SPAN:
            entry.update(timed=False, reason="the zone lies in the track's pregap, or too little of it follows INDEX 01")
            continue
        if zone not in chosen:
            entry.update(timed=False, reason=f"only the {MAXIMUM_ZONES} largest zones are timed")
            continue
        own = window(track, first, zone.end, (s for s in extra if first + RUN_SPAN <= s < zone.end))
        entry.update(timed=True, zoneWindow=own.as_json())
        planned.append((index, "zone", own.plan(home)))
        length = zone.end - first
        start = None
        while start is None and length > RUN_SPAN:
            size = length
            start = find_control(disc, first, zone.end, size, misplaced, zones, lambda at, size=size: sound(file, disc, at, size))
            if start is None:
                length //= 2
        if start is None:
            entry.update(
                controlWindow=None,
                controlReason="no window of a data track where no Q gives another sector's address and most sectors are sound",
            )
            continue
        control_track = next(t for t in disc.data_tracks if t.index1 <= start < t.end)
        control = window(
            control_track,
            start,
            start + length,
            (mirror(s, own, start, start + length) for s in own.runs if s in extra),
        )
        entry["controlWindow"] = control.as_json()
        planned.append((index, "control", control.plan(home)))
    sectors = {lba for _, _, plan in planned for _, _, lba in plan}
    addresses = _q_addresses(file, sectors)
    by_zone: dict[int, list[tuple[str, list[tuple[str, int, int]]]]] = {}
    for index, which, plan in planned:
        by_zone.setdefault(index, []).append((which, plan))
    total = sum(len(plan) for _, _, plan in planned) * repeats
    if total:
        log(
            f"Q timing: {len(by_zone)} zones where the Q subchannel gives other sectors' addresses; timing {total} reads "
            "there and in control windows. Leave the computer idle meanwhile."
        )
    order = [
        (repeat, index, which, plan)
        for repeat in range(repeats)
        for index, windows in by_zone.items()
        for which, plan in (windows if repeat % 2 == 0 else windows[::-1])
    ]
    reads: list[dict[str, object]] = []
    status, reason = "measured", None
    # The drive may have spun down since the dump; its spin-up is not the zone's hunting.
    for _ in range(SPIN_UP_READS if order else 0):
        try:
            drive.read(home)
        except DriveError:
            pass
    started = clock()
    in_a_row = 0
    given_up: list[tuple[int, str]] = []
    for repeat, index, which, plan in order:
        if (index, which) in given_up:
            continue
        for role, point, lba in plan:
            if clock() - started > TIME_LIMIT_NS:
                reason = f"the time limit of {TIME_LIMIT_NS // 60_000_000_000} minutes was reached"
                break
            if in_a_row >= MAXIMUM_ERRORS_IN_A_ROW:
                in_a_row = 0
                try:
                    drive.read(home)
                except DriveError:
                    reason = f"{MAXIMUM_ERRORS_IN_A_ROW} reads in a row failed, and then the first data sector"
                else:
                    given_up.append((index, which))
                    log(f"Q timing: {MAXIMUM_ERRORS_IN_A_ROW} reads in a row failed; leaving out the rest of this {which} window.")
                break
            before = clock()
            error = None
            try:
                drive.read(lba)
            except DriveError as failed:
                error = _error(failed)
            elapsed = clock() - before
            in_a_row = in_a_row + 1 if error is not None else 0
            reads.append(
                {
                    "zone": index,
                    "window": which,
                    "repeat": repeat,
                    "role": role,
                    "point": point,
                    "lba": lba,
                    "q": addresses[lba],
                    "ns": elapsed,
                    "error": error,
                }
            )
        if reason:
            break
    if given_up and not reason:
        left_out = ", ".join(
            f"the {'zone' if which == 'zone' else 'control window of the zone'} at sector {zones[index].first}"
            for index, which in given_up
        )
        reason = f"{MAXIMUM_ERRORS_IN_A_ROW} reads in a row failed in {left_out}, so the rest of its reads were left out"
    if reason:
        status = "stopped"
    for index, entry in enumerate(listed):
        if not entry.get("timed"):
            continue
        own_reads = [r for r in reads if r["zone"] == index and r["window"] == "zone"]
        control_reads = [r for r in reads if r["zone"] == index and r["window"] == "control"]
        entry["timing"] = {
            "zone": {role: _summary(own_reads, role) for role in ("run", "far")},
            "control": {role: _summary(control_reads, role) for role in ("run", "far")} if control_reads else None,
        }
    errors = sum(1 for r in reads if r["error"] is not None)
    seconds = round((clock() - started) / 1e9, 1)
    if not planned:
        status, reason = "unavailable", f"no zone of a data track has more than {RUN_SPAN} sectors after INDEX 01"
    elif reason:
        log(f"Q timing: incomplete: {reason}. The {len(reads)} reads timed are kept.")
    else:
        log(f"Q timing: timed {len(reads)} reads in {seconds} s; {errors} failed.")
    record: dict[str, object] = {
        "status": status,
        "reason": reason,
        "drive": drive.description,
        "forceUnitAccess": True,
        "repeats": repeats,
        "homeSector": home,
        "runPattern": list(RUN_PATTERN),
        "timedReads": len(reads),
        "failedReads": errors,
        "seconds": seconds,
        "zones": listed,
    }
    return Result(record, reads)


def sidecar_path(dump: Path) -> Path:
    """Where the Q timing of the disc dumped to ``dump`` is kept: beside it, named after it."""
    return dump.with_name(dump.stem + SIDECAR_SUFFIX)


def write_sidecar(path: Path, record: Mapping[str, object], reads: Sequence[Mapping[str, object]]) -> None:
    """Write a measurement: its ``record`` (the manifest's ``source.qSeek``) and every read."""
    body = {"qSeekSidecar": SIDECAR_VERSION, "record": dict(record), "reads": [dict(r) for r in reads]}
    path.write_text(json.dumps(body, indent=1) + "\n", encoding="utf-8")


def read_sidecar_record(path: Path) -> dict[str, object]:
    """The record of a measurement file.

    :raises DiscError: the file is not a Q timing the archiver wrote, or its record is not an object.
    """
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise DiscError(f"{path.name} cannot be read as a Q timing: {error}") from None
    if not isinstance(body, dict) or body.get("qSeekSidecar") != SIDECAR_VERSION:
        raise DiscError(f"{path.name} is not a version {SIDECAR_VERSION} Q timing of the archiver")
    record = body.get("record")
    if not isinstance(record, dict):
        raise DiscError(f"{path.name} cannot be read as a Q timing: its record is not an object")
    return record
