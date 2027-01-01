"""What the drive found in the first track's pregap, LBA -150 to -1, sector by sector.

A ``(Track 0).bin`` (see ``pregap``) exists only when the drive read data there. Without it, a
reader of the image cannot tell sectors the drive read as empty from sectors it could not read and
sectors nobody asked for. This module works that out from the files redumper leaves beside a dump
and keeps it as ``<sheet name>.pregap.json`` beside the ``bincue-split`` copy's cue sheet. The
format, and what a reader does with it, is documented in ``docs/pregap-record.md``.

redumper's files say it this way:

- ``.state`` holds a byte per sample from LBA -45150 on: 0 for a sample no read returned, 1 for one
  the drive flagged with a C2 error, and 2 to 4 for one returned without a reported error.
- ``.scram`` holds the samples at the same positions, and zeros where nothing was written, so its
  zeros mean nothing without the state.
- the log gives the drive's pre-gap start, the first LBA the dump asked for, its read offset and the
  disc's write offset, which place the sectors in both files.

A drive can also return zeros for these sectors and report no error. So ``empty`` takes a whole
data sector, with its sync pattern, its own address and a fitting EDC around the zeros, and zeros
without one are ``notRead``. So is a sector half of which is such zeros: the sectors on the disc
lie across two of the drive's reads unless the read and write offsets cancel out.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import dataerrors
from .disc import RAW_SECTOR, Disc, DiscError
from .tools import Log

SUFFIX = ".pregap.json"
FORMAT = "dinorefurb-first-track-pregap"
VERSION = 1
FIRST, LAST = -150, -1

DATA = "data"
EMPTY = "empty"
DAMAGED = "damaged"
FAILED = "failed"
NOT_READ = "notRead"
KINDS = (DATA, EMPTY, DAMAGED, FAILED, NOT_READ)

# Every sector of the pregap that SafeDisc is known to read lies in its last second.
SAFEDISC_FIRST = -75

SPREAD = 128
"""How many sectors spread over track 1 tell whether a dump is of the image's disc."""
LEAST_EQUAL = 8
"""The fewest sectors with data that have to be equal for that."""

_SYNC = b"\x00" + b"\xff" * 10 + b"\x00"
_STATE_SKIP = 0
_STATE_LAST = 4
_SAMPLES = dataerrors.STATE_SAMPLES
# redumper logs the disc's table of contents once a dump has replaced the files. A run it refused
# ("dump already exists") or one that only ran another command on the drive does not.
_DUMP_STARTED = re.compile(r"^disc TOC:", re.MULTILINE)
_ARGUMENTS = re.compile(r"^arguments: (.*)$", re.MULTILINE)
# ``TOC::print`` (``cd/toc.ixx``): "track N { flags }", "track A" for the lead-out
# ("track AA" from ten tracks on), and index lines.
_TOC_TRACK = re.compile(r"^\s*track (\d+|A+) \{")
_TOC_INDEX1 = re.compile(r"^\s*index 01 \{ LBA:\s*(?:\[\s*)?(-?\d+)")
_WRITE_OFFSET = re.compile(r"^disc write offset: ([+-]?\d+)\s*$", re.MULTILINE)
# What keeps a dump from asking for every sector from the drive's pre-gap start on.
_NOT_ALL_ASKED = re.compile(r"(?:^|\s)--(?:lba-start|skip)")


class PregapReadUnknown(DiscError):
    """The dump's files do not say what the drive found in the pregap; the message says why."""


@dataclass(frozen=True)
class Range:
    """The sectors ``first`` to ``last`` (LBAs, both included) and what reading them gave, one of :data:`KINDS`."""

    first: int
    last: int
    read: str


@dataclass(frozen=True)
class PregapRead:
    """What the drive found in the pregap: ``ranges`` in LBA order that cover -150 to -1 without a gap.

    ``track1_sectors`` is the length of the image's track 1 from INDEX 01, which ties the record to
    its image, and ``origin`` the name of the file it was read from."""

    ranges: tuple[Range, ...]
    track1_sectors: int
    origin: str

    def content(self) -> dict[str, object]:
        """The fields the file and the manifest share: ``track1Sectors`` and ``ranges``."""
        return {
            "track1Sectors": self.track1_sectors,
            "ranges": [{"first": r.first, "last": r.last, "read": r.read} for r in self.ranges],
        }

    def text(self) -> str:
        """The ``.pregap.json`` file's text."""
        return json.dumps({"format": FORMAT, "version": VERSION, **self.content()}, indent=2) + "\n"

    def write(self, path: Path) -> None:
        """Write the ``.pregap.json`` file."""
        path.write_bytes(self.text().encode("utf-8"))

    def count(self, kinds: Sequence[str], first: int = FIRST) -> int:
        """How many sectors from ``first`` to -1 were read as one of ``kinds``."""
        return sum(max(0, r.last - max(r.first, first) + 1) for r in self.ranges if r.read in kinds)

    def describe(self) -> str:
        """How many of the 150 sectors were read as what, for the log and the copy's note."""
        words = {
            DATA: "read, with data",
            EMPTY: "read and empty",
            DAMAGED: "returned damaged",
            FAILED: "asked for and not returned",
            NOT_READ: "not known to have been read",
        }
        counts = [(self.count((kind,)), words[kind]) for kind in KINDS]
        return f"of the sectors from LBA {FIRST} to {LAST}, " + ", ".join(f"{n} {word}" for n, word in counts if n)


def sidecar_path(sheet: Path) -> Path:
    """Where the record beside the cue sheet ``sheet`` is kept: under the sheet's name."""
    return sheet.with_name(sheet.stem + SUFFIX)


def parse(data: object, origin: str) -> PregapRead:
    """The record a ``.pregap.json`` file holds.

    Keys it does not know are ignored, and a ``read`` value it does not know becomes ``notRead``.

    :raises DiscError: ``data`` is not such a record of :data:`VERSION`, or its ranges do not cover
        LBA -150 to -1 in order.
    """
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise DiscError(f"it is not a {FORMAT} file")
    if type(data.get("version")) is not int or data["version"] != VERSION:
        raise DiscError(f"its version is {data.get('version')!r}, and this archiver reads version {VERSION}")
    sectors, listed = data.get("track1Sectors"), data.get("ranges")
    if type(sectors) is not int or sectors < 1 or not isinstance(listed, list):
        raise DiscError("it has no valid track1Sectors or ranges")
    ranges = []
    following = FIRST
    for item in listed:
        first, last, read = (item.get(k) for k in ("first", "last", "read")) if isinstance(item, dict) else (None, None, None)
        if type(first) is not int or type(last) is not int or not isinstance(read, str) or first != following or last < first:
            raise DiscError(f"its ranges do not cover LBA {FIRST} to {LAST} in order")
        ranges.append(Range(first, last, read if read in KINDS else NOT_READ))
        following = last + 1
    if following != LAST + 1:
        raise DiscError(f"its ranges do not cover LBA {FIRST} to {LAST} in order")
    return PregapRead(tuple(ranges), sectors, origin)


def load(path: Path) -> PregapRead:
    """The record in the file ``path``. Raises :class:`DiscError` when it cannot be read."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as error:
        raise DiscError(f"it cannot be read: {error}") from None
    return parse(data, path.name)


def find(sheet: Path, disc: Disc, log: Log) -> PregapRead | None:
    """The record beside the cue sheet ``sheet``, or None. One that cannot be read, or whose
    ``track1Sectors`` is not the length of ``disc``'s track 1, is logged and not taken."""
    path = sidecar_path(sheet)
    if not path.is_file():
        return None
    try:
        record = load(path)
        if record.track1_sectors != disc.tracks[0].length:
            raise DiscError(
                f"it belongs to an image whose track 1 has {record.track1_sectors} sectors, and this one's has {disc.tracks[0].length}"
            )
    except DiscError as error:
        log(f"pregap: {path.name} is not taken: {error}")
        return None
    return record


@dataclass(frozen=True)
class _Dump:
    """A dump's files and what redumper's log says of them: the disc's write ``offset``, the first
    sample ``asked`` for (None when the log does not show that the dump asked for every sector from
    the drive's start on), the ``drive`` configuration, the part of the log the dump's own ``run``
    wrote, and the ``text`` of that run and of the later ones that worked on its files."""

    state: Path
    scram: Path
    log: Path
    offset: int
    asked: int | None
    drive: dict[str, object]
    text: str
    run: str


def from_dump(sheet: Path, disc: Disc) -> PregapRead:
    """What redumper's files beside the dump's cue sheet ``sheet`` say of the pregap. Only the
    sheet's name is used: ``disc`` gives its tracks.

    Only the parts of the files that hold the pregap and sector 0 are read.

    :raises PregapReadUnknown: a file is missing or cannot be read, the log does not say where the sectors lie, or
        sector 0 of a data track is not where it says.
    """
    return _from_dump(_open_dump(sheet), disc)


def _open_dump(sheet: Path) -> _Dump:
    from . import backends

    state_path, scram_path, log_path = (sheet.with_name(sheet.stem + s) for s in (".state", ".scram", ".log"))
    missing = [p.name for p in (state_path, scram_path, log_path) if not p.is_file()]
    if missing:
        raise PregapReadUnknown(f"{' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} not beside the dump")
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        raise PregapReadUnknown(f"{log_path.name} cannot be read: {error}") from None
    dumps = [r for r in dataerrors.runs(text) if _DUMP_STARTED.search(r) and backends.redumper_last_run(r)]
    run = dumps[-1] if dumps else ""
    # A later run that logged the drive and neither dumped nor refined was refused or ran another
    # command on the drive, so it says nothing about the files.
    later = dataerrors.runs(text[text.rindex(run) + len(run) :])
    text = run + "".join(r for r in later if not backends.redumper_last_run(r))
    drive = backends.redumper_drive(run)
    if drive is None:
        raise PregapReadUnknown(f"{log_path.name} does not show a dump and the drive configuration redumper read with")
    # A dump replaces the files, so what runs before it logged is not about them. A later split or
    # refine run logs the offset again.
    offsets = _WRITE_OFFSET.findall(text)
    if not offsets:
        raise PregapReadUnknown(f"{log_path.name} gives no disc write offset, which places the sectors in {state_path.name}")
    offset = int(offsets[-1])
    arguments = _ARGUMENTS.search(run)
    all_asked = arguments is not None and not _NOT_ALL_ASKED.search(arguments.group(1)) and "forced stop" not in run
    # The first sample the dump asked for, on the files' sample grid with LBA 0 at 0.
    asked = int(drive["pregapStart"]) * _SAMPLES - int(drive["readOffset"]) if all_asked else None  # type: ignore[call-overload]
    return _Dump(state_path, scram_path, log_path, offset, asked, drive, text, run)


def _from_dump(dump: _Dump, disc: Disc) -> PregapRead:
    state_path, scram_path, log_path, offset, asked = dump.state, dump.scram, dump.log, dump.offset, dump.asked
    # Where in each sector the samples of the drive's next read begin.
    split = -(offset + int(dump.drive["readOffset"])) % _SAMPLES  # type: ignore[call-overload]
    count = LAST - FIRST + 2  # The pregap and sector 0.
    position = (FIRST - dataerrors.STATE_FIRST_LBA) * _SAMPLES + offset
    if position < 0:
        raise PregapReadUnknown(f"the disc write offset {offset} in {log_path.name} puts the pregap before the start of {state_path.name}")
    states = _read(state_path, position, count * _SAMPLES)
    samples = _read(scram_path, position * 4, count * RAW_SECTOR)
    is_data = not disc.tracks[0].is_audio
    kinds = []
    for index in range(count):
        lba = FIRST + index
        state = states[index * _SAMPLES : (index + 1) * _SAMPLES]
        raw = samples[index * RAW_SECTOR : (index + 1) * RAW_SECTOR]
        if max(state) > _STATE_LAST:
            raise PregapReadUnknown(f"{state_path.name} holds the value {max(state)}, which this archiver does not know")
        skipped = state.find(_STATE_SKIP)
        if skipped >= 0:
            # Every sample from the first missing one on was asked for when that one was.
            tried = asked is not None and lba * _SAMPLES + offset + skipped >= asked
            kinds.append(FAILED if tried else NOT_READ)
        elif dataerrors.STATE_C2 in state:
            kinds.append(DAMAGED)
        else:
            kinds.append(_data_sector(raw, lba, split) if is_data else DATA if any(raw) else NOT_READ)
    if is_data and not _addressed(dataerrors.unscramble(samples[-RAW_SECTOR:]), 0):
        raise PregapReadUnknown(f"sector 0 is not where the disc write offset {offset} in {log_path.name} puts it in {scram_path.name}")
    return PregapRead(_ranges(kinds[:-1]), disc.tracks[0].length, state_path.name)


@dataclass(frozen=True)
class Matched:
    """What :func:`from_raw_files` found: the record ``read``, redumper's ``analysis`` of the disc
    from its log (see ``backends.redumper_disc_analysis``), and the ``evidence``, in words, that
    redumper dumped the image's disc from a drive into these files."""

    read: PregapRead
    analysis: dict[str, object] | None
    evidence: str


def from_raw_files(sheet: Path, disc: Disc) -> Matched:
    """What redumper's files named after ``sheet`` say of the pregap of the image ``disc``, when
    nothing records that the image was made from them.

    The log has to show a dump from a drive whose table of contents is the image's, the ``.state``
    and ``.scram`` have to hold the disc it lists, and the sectors compared have to be the
    image's (see :func:`_compare`).

    :raises PregapReadUnknown: as :func:`from_dump`.
    :raises DiscError: the files hold another disc.
    """
    from . import backends

    dump = _open_dump(sheet)
    read = _from_dump(dump, disc)
    session = disc.sessions[0]
    tracks, lead_out = _first_session(dump.run)
    wanted = [(t.number, t.index1) for t in session.tracks]
    if tracks != wanted or lead_out != session.lead_out:
        raise DiscError(f"{dump.log.name} does not list the tracks and lead-out of the image's first session, so its dump is not known to be of the image's disc")
    try:
        states, samples = dump.state.stat().st_size, dump.scram.stat().st_size
    except OSError as error:
        raise PregapReadUnknown(f"the dump's files cannot be read: {error}") from None
    # A dump can miss the last samples before the lead-out, which the offsets put past the last
    # sector the drive reads.
    spare = _SAMPLES + max(0, int(dump.drive["readOffset"]) + dump.offset)  # type: ignore[call-overload]
    if samples != states * 4 or states < (session.lead_out - dataerrors.STATE_FIRST_LBA) * _SAMPLES + dump.offset - spare:
        raise DiscError(f"{dump.state.name} and {dump.scram.name} do not hold the disc {dump.log.name} lists")
    equal, compared = _compare(dump, disc)
    evidence = (
        f"{dump.log.name} shows redumper's dump from a drive ({dump.drive['vendor']} {dump.drive['product']}), the tracks of its "
        f"first session are the image's, and {equal} of {compared} sectors of track 1 compared with {dump.scram.name} are equal"
    )
    return Matched(read, backends.redumper_disc_analysis(dump.text), evidence)


def _first_session(run: str) -> tuple[list[tuple[int, int]], int | None]:
    """The tracks of the first session in a dump's ``disc TOC:``, each number with the LBA of its
    INDEX 01, and the session's lead-out."""
    tracks: list[tuple[int, int]] = []
    current = None
    for line in run[run.index("disc TOC:") :].splitlines()[1:]:
        if not line.strip():
            break
        if track := _TOC_TRACK.match(line):
            current = track.group(1)
        elif (index := _TOC_INDEX1.match(line)) and current is not None:
            if current.startswith("A"):
                return tracks, int(index.group(1))
            tracks.append((int(current), int(index.group(1))))
    return tracks, None


def _compare(dump: _Dump, disc: Disc) -> tuple[int, int]:
    """Compare sectors of the image's track 1 with the dump's: sectors 16 to 31, where a volume
    describes itself, and :data:`SPREAD` spread over the track. Returns how many were equal, and
    how many were compared.

    A sector the drive did not read without an error, and one that holds only zeros in both, which
    is the same on any disc, are left out. An image can have been repaired after the dump, so one
    sector may differ, or one in 50, though not sector 16 of a data track, the volume descriptor, which
    holds the time the disc was mastered.

    :raises PregapReadUnknown: sector 16 of a data track could not be compared.
    :raises DiscError: more differ, or fewer than :data:`LEAST_EQUAL` are equal.
    """
    track = disc.tracks[0]
    wanted = sorted({*range(16, min(32, track.length)), *(i * track.length // SPREAD for i in range(SPREAD))})
    equal = compared = 0
    # Whether sector 16 was equal, None until it is compared.
    descriptor = None
    try:
        with dump.state.open("rb") as states, dump.scram.open("rb") as samples:
            for lba in wanted:
                position = (lba - dataerrors.STATE_FIRST_LBA) * _SAMPLES + dump.offset
                states.seek(position)
                state = states.read(_SAMPLES)
                if len(state) < _SAMPLES or min(state) <= dataerrors.STATE_C2:
                    continue
                samples.seek(position * 4)
                mine, theirs = samples.read(RAW_SECTOR), next(track.iter_raw(lba, lba + 1))
                if not track.is_audio:
                    mine = dataerrors.unscramble(mine)
                start = 0 if track.is_audio else 24 if mine[15] == 2 else 16
                if mine == theirs and not any(mine[start : start + 2048]):
                    continue
                compared += 1
                equal += mine == theirs
                if lba == 16:
                    descriptor = mine == theirs
    except OSError as error:
        raise PregapReadUnknown(f"the dump or the image cannot be read: {error}") from None
    if track.is_audio:
        descriptor = True
    elif descriptor is None and equal >= LEAST_EQUAL:
        raise PregapReadUnknown(
            f"sector 16, the volume descriptor, was not read without an error into {dump.scram.name} or holds only zeros, "
            "so the dump is not known to be of the image's disc"
        )
    if not descriptor or compared - equal > max(1, compared // 50) or equal < LEAST_EQUAL:
        raise DiscError(
            f"only {equal} of {compared} sectors of track 1 compared with {dump.scram.name} are equal"
            + (", and the volume descriptor differs" if descriptor is False else "")
            + ", so the dump is not known to be of the image's disc"
        )
    return equal, compared


def _read(path: Path, position: int, size: int) -> bytes:
    try:
        with path.open("rb") as handle:
            handle.seek(position)
            data = handle.read(size)
    except OSError as error:
        raise PregapReadUnknown(f"{path.name} cannot be read: {error}") from None
    if len(data) != size:
        raise PregapReadUnknown(f"{path.name} ends before the end of sector 0")
    return data


def _ranges(kinds: Sequence[str]) -> tuple[Range, ...]:
    """The ranges of equal ``kinds``, one for each sector from LBA -150 on."""
    ranges: list[Range] = []
    for lba, kind in enumerate(kinds, FIRST):
        if ranges and ranges[-1].read == kind:
            ranges[-1] = Range(ranges[-1].first, lba, kind)
        else:
            ranges.append(Range(lba, lba, kind))
    return tuple(ranges)


def _addressed(sector: bytes, lba: int) -> bool:
    """Whether an unscrambled sector has the sync pattern and the address of ``lba`` in its header."""
    minutes, rest = divmod(lba + 150, 60 * 75)
    fields = (minutes, *divmod(rest, 75))
    return sector[:12] == _SYNC and sector[12:15] == bytes((n // 10 << 4) | n % 10 for n in fields)


def _data_sector(raw: bytes, lba: int, split: int) -> str:
    """What a sector of a data track, returned without an error and still scrambled, holds. Its
    samples from ``split`` on came from a later read than those before."""
    # No part of a scrambled sector is all zeros: the drive made up what that read gave.
    if any(part and not any(part) for part in (raw[: split * 4], raw[split * 4 :])):
        return NOT_READ
    return _judge(raw, lba)


def _judge(raw: bytes, lba: int) -> str:
    """What a scrambled sector of a data track holds by its own address and EDC."""
    sector = dataerrors.unscramble(raw)
    if not _addressed(sector, lba):
        return DAMAGED
    mode, body = sector[15], sector[16:]
    if mode == 1:
        return DAMAGED if not dataerrors.edc_valid(sector) else DATA if any(sector[16:2064]) else EMPTY
    if mode == 0 or (mode == 2 and not any(body)):
        # Mode 0 has no EDC and holds zeros only. A mode 2 sector of zeros fits its zero EDC.
        return EMPTY if not any(body) else DAMAGED
    if mode != 2:
        return DAMAGED
    if body[:4] != body[4:8] or not any(body[:4]):
        # Without two equal subheader copies it is not known to be a CD-ROM XA sector, so it has no
        # EDC to check.
        return DATA
    if not dataerrors.edc_valid(sector):
        return DAMAGED
    return DATA if any(body[8 : 8 + (2324 if body[2] & 0x20 else 2048)]) else EMPTY


def copy_note(copy: str, read: PregapRead) -> str:
    """The note of the ``bincue-split`` copy whose file ``copy`` holds ``read``."""
    return (
        f"{copy} says what the drive found in the first track's pregap ({read.origin}): {read.describe()}. A reader "
        "that looks for it, such as an emulator, finds it under the cue sheet's name. It is no Redump file: a DAT does not list it."
    )


def other_format_note(holder: str) -> str:
    """The note of a copy in a format with no place for the record, where ``holder`` says which copy has it."""
    return f"The source says what the drive found in the first track's pregap, which this format has no place for. {holder}"


def compared_item(copy: str) -> str:
    """What the ``bincue-split`` copy's verification lists as compared for its file ``copy``."""
    return f"what the drive found in the first track's pregap, in {copy}"


def source_record(read: PregapRead | None, reason: str | None, analysis: object) -> dict[str, object] | None:
    """The manifest's ``source.firstTrackPregapRead``: ``status`` ``recorded`` with the ``origin`` file and the
    record, or ``unknown`` with the ``reason``, and ``safeDisc`` (see :func:`safedisc_note`, from
    ``source.discAnalysis``). None without a record and a reason."""
    if read is None and reason is None:
        return None
    found = {"status": "recorded", "origin": read.origin, **read.content()} if read else {"status": "unknown", "reason": reason}
    return {**found, "safeDisc": safedisc_note(read, analysis)}


def safedisc_note(read: PregapRead | None, analysis: object) -> str | None:
    """What to know about a disc on which redumper found SafeDisc when the last second of its pregap
    was not read whole; None for a disc without it, and when it was."""
    protections = analysis.get("protections") if isinstance(analysis, Mapping) else None
    if not any(isinstance(p, str) and p.startswith("SafeDisc") for p in protections or []):
        return None
    wanted = LAST - SAFEDISC_FIRST + 1
    held = read.count((DATA, EMPTY), SAFEDISC_FIRST) if read else None
    if held == wanted:
        return None
    what = "it is not known which" if held is None else f"only {held}" if held else "none"
    return (
        f"The disc has SafeDisc, some versions of which read sectors before sector 0, and {what} of the {wanted} sectors "
        f"from LBA {SAFEDISC_FIRST} to {LAST} were read well. An emulator cannot tell from the copy what the others hold. "
        "Another drive may read them."
    )
