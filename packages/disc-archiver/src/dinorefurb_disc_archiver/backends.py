"""Reading a physical disc: established dumping programs, and a plain copy of a data track.

Each backend writes its dump into one directory and returns the file the rest of the archiver
reads: a cue sheet, or an ISO for the plain copy.
"""

from __future__ import annotations

import re
import struct
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from . import copylok, dataerrors, redumper, tools
from .ccd import crc16
from .disc import COOKED_SECTOR, DiscError
from .tools import Log

PVD_OFFSET = 16 * COOKED_SECTOR
READ_SECTORS = 32
READ_ATTEMPTS = 5
REDUMPER_HOME = "https://github.com/superg/redumper"


class RedumperUnavailable(DiscError):
    """The ``redumper`` backend was chosen and redumper is neither installed nor downloadable.

    ``reason`` says why, without the advice the message adds, so a caller can give its own.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"{reason}. Install it from {REDUMPER_HOME}, or choose another backend")
        self.reason = reason


@dataclass(frozen=True)
class Backend:
    """A way of reading a disc."""

    id: str
    title: str
    description: str
    needs: tuple[str, ...]

    def missing(self) -> list[str]:
        """The programs it needs that are not installed."""
        return [name for name in self.needs if tools.find_tool(name) is None]


BACKENDS = (
    Backend(
        "redumper",
        "redumper (archival)",
        "Redump-quality dump: every sector of every track, the subchannel, the lead-in and lead-out, "
        "and copy-protection data, with C2 error checks and rereads.",
        ("redumper",),
    ),
    Backend(
        "cdrdao",
        "cdrdao (raw)",
        "Raw data and audio tracks with their pregaps, converted to a cue sheet by toc2cue. No "
        "subchannel or protection data.",
        ("cdrdao", "toc2cue"),
    ),
    Backend(
        "data-copy",
        "Data track copy",
        "Copies the data track's 2,048-byte sectors to an ISO file with no extra program. Audio "
        "tracks are not read, so use it only for data-only discs.",
        (),
    ),
)


def choose_backend(identifier: str, log: Log, allow_download: bool = True, get: redumper.Fetch | None = None) -> Backend:
    """The backend to copy with, downloading redumper first when it is wanted and missing.

    ``redumper`` fails when redumper is neither installed nor downloadable. ``auto`` falls back,
    saying why at each step: to cdrdao, then to the data track copy, which reads no audio.
    """
    if identifier in ("auto", "redumper") and tools.find_tool("redumper") is None:
        reason = None
        if not allow_download:
            reason = "redumper is not installed and downloading it was declined"
        elif not redumper.can_download():
            reason = f"redumper publishes no build for {redumper.platform_key()}"
        else:
            try:
                redumper.download(log, get)
            except DiscError as error:
                reason = f"redumper could not be downloaded: {error}"
        if reason and identifier == "redumper":
            raise RedumperUnavailable(reason)
        if reason:
            log(f"{reason}; falling back")
    chosen = backend_by_id(identifier)
    if identifier == "auto" and chosen.id == "data-copy":
        log("Neither redumper nor cdrdao is available: copying the data track only. Audio tracks will not be copied.")
    return chosen


def backend_by_id(identifier: str) -> Backend:
    """The backend with this id, or the best installed one for ``auto``."""
    if identifier == "auto":
        for backend in BACKENDS:
            if not backend.missing():
                return backend
    for backend in BACKENDS:
        if backend.id == identifier:
            return backend
    raise DiscError(f"unknown backend {identifier!r}; choose auto or one of {', '.join(b.id for b in BACKENDS)}")


@dataclass(frozen=True)
class Dump:
    """What a backend wrote: the cue sheet or ISO the archiver reads, and the dump's data errors.

    ``data_errors`` is the manifest's ``source.dataErrors`` record (see :func:`_recover`), None
    when the dump had none or the backend does not report them.
    """

    path: Path
    data_errors: dict[str, object] | None = None


def rip(backend: Backend, drive: str, directory: Path, name: str, log: Log, extra: Sequence[str] = ()) -> Dump:
    """Dump the disc in ``drive`` into ``directory`` and return what was written."""
    directory.mkdir(parents=True, exist_ok=True)
    if backend.id == "redumper":
        return _redumper(drive, directory, name, log, extra)
    if backend.id == "cdrdao":
        return Dump(_cdrdao(drive, directory, name, log, extra))
    return Dump(copy_data_track(drive, directory / f"{name}.iso", log))


def _redumper(drive: str, directory: Path, name: str, log: Log, extra: Sequence[str]) -> Dump:
    program = tools.require_tool("redumper")
    # With no mode, redumper runs its whole disc sequence: dump, dump::extra (the lead-in and
    # lead-out reads its drive type supports), protection, refine, dvdkey, split, hash and info.
    # Split writes the Redump cue sheet and one .bin per track.
    # redumper runs in ``directory``, so a relative image path would point below it again.
    image = [f"--image-path={directory.absolute()}", f"--image-name={name}"]
    command = [program, f"--drive={drive}", *image, *redumper_detect_arguments(extra), *extra]
    redumper_log = directory / f"{name}.log"
    data_errors = None
    # redumper appends to a log it finds, so only what this run added is judged: a run that fails
    # before reading the drive must not be reported with an earlier run's totals.
    earlier = _read_text(redumper_log)

    def this_run() -> str:
        text = _read_text(redumper_log)
        return text[len(earlier) :] if text.startswith(earlier) else text

    try:
        tools.run(command, log, cwd=directory)
    except DiscError as error:
        text = this_run()
        # A misread sector order makes every sector look damaged, so split fails on it too.
        if misread := redumper_misread_layout(text):
            raise DiscError(misread) from None
        if not dataerrors.reported(text):
            raise DiscError(f"{error}{_access_hint(dataerrors.runs(text)[-1])}") from None
        data_errors = _recover(program, drive, directory, name, log, extra, text)
    else:
        if misread := redumper_misread_layout(this_run()):
            raise DiscError(misread)
    sheet = directory / f"{name}.cue"
    if not sheet.is_file():
        raise DiscError(f"redumper finished without writing {sheet.name}; its log is {name}.log")
    return Dump(sheet, data_errors)


def _recover(
    program: Path, drive: str, directory: Path, name: str, log: Log, extra: Sequence[str], log_text: str
) -> dict[str, object]:
    """Write the image of a dump redumper stopped on for data errors, and say what they affect.

    With at most ``dataerrors.REFINE_MAX_SECTORS`` bad sectors, ``redumper refine`` reads them once
    more, slowly (``REFINE_SPEED``, ``REFINE_RETRIES``), with the drive's sector order given
    explicitly, since ``--auto-detect`` acts in the disc command only. A disc whose primary volume
    descriptor carries CopyLok's signature (see :mod:`.copylok`) has sectors unreadable on purpose:
    the variant's typical count of them is added to that limit, so the sectors misread next to them
    are still read again. Then ``redumper split``
    writes the image, with ``--force-split`` while bad sectors remain: it regenerates them from
    their data, as Redump's dumps of such discs hold them. ``redumper hash`` and ``redumper info``
    then run on the image with the same ``extra`` options, the steps the disc command ends with
    when it does not stop on data errors, so the analysis holds what the info step finds, the
    SecuROM scheme among it, whether or not the first read had errors. They read only the image;
    when one fails, the rip goes on without it and the analysis lacks what it logs. Returns the
    ``dataErrors`` record:
    ``sectorsBefore``, ``refined``, ``sectors`` left, ``edcFailing`` among them, their ``ranges``,
    the ``files`` holding them (null when the file system could not be read), the ``outcome``
    (see ``dataerrors.outcome``) and the ``protection`` that writes such sectors on purpose (see
    ``copylok.identify``), null when the disc carries no signature of one.
    """
    offset = dataerrors.write_offset(log_text)
    if offset is None:
        raise DiscError(f"redumper stopped on data errors, and {name}.log gives no disc write offset to locate them")
    # C2 errors in audio tracks are not what redumper stopped on, so only data tracks are counted.
    tracks = dataerrors.data_tracks(log_text)
    facts = dataerrors.examine(directory, name, offset, tracks)
    before = len(facts.sectors)
    if not before:
        raise DiscError(f"redumper stopped on data errors, but {name}.state flags no sector; its log is {name}.log")
    log(f"redumper found {before} sectors with C2 errors, {facts.edc_failing} of them with damaged data.")
    protection = copylok.identify(dataerrors.primary_descriptor(directory, name, offset))
    limit = dataerrors.REFINE_MAX_SECTORS
    if protection is not None:
        typical = protection["typicalErrors"]
        if isinstance(typical, int):
            limit += typical
            expected = f"about {typical:,} sectors"
        else:
            expected = "sectors"
        log(
            f"The disc's primary volume descriptor carries the signature of CopyLok ({protection['variant']} variant), "
            f"a protection whose pressings have {expected} that no drive reads, on purpose. Redump keeps them as they read."
        )
    image = [f"--image-path={directory.absolute()}", f"--image-name={name}"]
    refined = before <= limit
    if refined:
        order = redumper_drive(log_text, extra)
        explicit = (
            [f"--drive-sector-order={order['sectorOrder']}"]
            if order is not None and order["sectorOrderSource"] == "auto-detected"
            else []
        )
        pace = [
            *([] if _flag_given(extra, "--speed") else [f"--speed={dataerrors.REFINE_SPEED}"]),
            *([] if _flag_given(extra, "--retries") else [f"--retries={dataerrors.REFINE_RETRIES}"]),
        ]
        log("Reading them again, slowly.")
        tools.run([program, "refine", f"--drive={drive}", *image, *explicit, *extra, *pace], log, cwd=directory)
        facts = dataerrors.examine(directory, name, offset, tracks)
    else:
        log(f"That is more than {limit}, so they are not read again.")
    tools.run([program, "split", *image, *extra, *(["--force-split"] if facts.sectors else [])], log, cwd=directory)
    for step in ("hash", "info"):
        try:
            tools.run([program, step, *image, *extra], log, cwd=directory)
        except DiscError as error:
            log(f"redumper {step} failed on the image ({error}), so the disc analysis lacks what it finds.")
    result = dataerrors.outcome(before, facts, limit)
    _log_outcome(log, result, facts, protection)
    return {
        "sectorsBefore": before,
        "refined": refined,
        "sectors": len(facts.sectors),
        "edcFailing": facts.edc_failing,
        "ranges": dataerrors.ranges(facts.sectors),
        "files": facts.as_files(),
        "outcome": result,
        "protection": protection,
    }


SUBCHANNEL_RETRIES_MAX = 50
"""The most times ``rip --refine-subchannel`` has redumper read a sector again."""

# redumper's refine ends with "correction statistics:" and the Q frames it corrected.
_Q_CORRECTED = re.compile(
    r"^correction statistics:\s*\n\s*SCSI: \d+ samples\s*\n\s*C2: \d+ samples\s*\n\s*Q: (\d+) sectors\s*$", re.MULTILINE
)


def check_subchannel_retries(retries: int) -> None:
    """Refuse a count of subchannel rereads outside 0 to ``SUBCHANNEL_RETRIES_MAX``."""
    if not 0 <= retries <= SUBCHANNEL_RETRIES_MAX:
        raise DiscError(f"--refine-subchannel is 1 to {SUBCHANNEL_RETRIES_MAX} rereads, not {retries}")


def refine_subchannel(
    drive: str, directory: Path, name: str, log: Log, extra: Sequence[str], retries: int, data_errors: dict[str, object] | None
) -> dict[str, object]:
    """Have redumper read again the sectors of its dump in ``directory`` whose subchannel Q fails its CRC.

    redumper's ``refine`` with ``--refine-subchannel`` reads every sector whose data is incomplete
    or whose stored Q fails its CRC, up to ``retries`` more times, and replaces the stored entry
    with the first one read whose Q passes (its ``sector_subcode_update``). It checks the CRC only,
    not the address the Q gives. It also keeps any better data it reads; it has no mode that reads
    the subchannel alone. So it runs only when no data error is left (``data_errors``, the
    dump's ``dataErrors`` record): with some left it would read their sectors again as well,
    which ``_recover`` decides on. It reads at ``dataerrors.REFINE_SPEED`` and, as there, with the
    sector order given explicitly. Then ``redumper split --overwrite`` writes the cue sheet and
    track files again, since split reads the Q frames to place the tracks' indexes. The track
    files come from the unchanged ``.scram``. ``extra`` goes to both runs and takes precedence.

    Returns the manifest's ``source.subchannelRefine``: ``retries``, ``status`` (``refined``, or
    ``skipped`` with ``reason``) and ``corrected``, the Q frames redumper's statistics say it
    corrected (null when it did not run or its log does not say).
    """
    left = data_errors.get("sectors") if data_errors else 0
    if left:
        reason = f"{left} sectors still have data errors, and redumper's refine would read them again too"
        log(f"subchannel: not read again: {reason}.")
        return {"retries": retries, "status": "skipped", "reason": reason, "corrected": None}
    program = tools.require_tool("redumper")
    image = [f"--image-path={directory.absolute()}", f"--image-name={name}"]
    redumper_log = directory / f"{name}.log"
    earlier = _read_text(redumper_log)
    order = redumper_drive(earlier, extra)
    explicit = (
        [f"--drive-sector-order={order['sectorOrder']}"] if order is not None and order["sectorOrderSource"] == "auto-detected" else []
    )
    pace = [] if _flag_given(extra, "--speed") else [f"--speed={dataerrors.REFINE_SPEED}"]
    log(f"subchannel: reading the sectors whose Q failed its CRC again, up to {retries} times each.")
    tools.run(
        [program, "refine", f"--drive={drive}", *image, *explicit, "--refine-subchannel", f"--retries={retries}", *pace, *extra],
        log,
        cwd=directory,
    )
    text = _read_text(redumper_log)
    added = text[len(earlier) :] if text.startswith(earlier) else text
    found = _Q_CORRECTED.findall(added)
    corrected = int(found[-1]) if found else None
    if corrected is not None:
        log(f"subchannel: redumper corrected the Q of {corrected} sectors.")
    tools.run([program, "split", *image, "--overwrite", *extra], log, cwd=directory)
    return {"retries": retries, "status": "refined", "corrected": corrected}


def _log_outcome(log: Log, result: str, facts: dataerrors.Facts, protection: dict[str, object] | None = None) -> None:
    if result == "cleared":
        log("Reading them again cleared every bad sector.")
        return
    count = len(facts.sectors)
    if result == "outsideFiles":
        log(f"{count} bad sectors remain, and no file of the disc holds any of them: every file was read intact.")
        return
    if result == "insideFiles":
        held = ", ".join(f"{path} ({n})" for path, n in sorted((facts.files or {}).items()))
        log(f"{count} bad sectors remain, and these files hold some of them: {held}.")
    elif result == "unlocated":
        log(f"{count} bad sectors remain, and the disc's file system could not be read to say which files hold them.")
    else:
        log(f"{count} bad sectors were found.")
    if protection is None:
        log("Clean the disc and copy it again, or copy it in another drive.")
        return
    typical = protection["typicalErrors"]
    expected = f"about {typical:,}" if isinstance(typical, int) else "an unknown number"
    log(
        f"CopyLok's deliberate sectors are among them, and discs of its {protection['variant']} variant have {expected}. "
        "Cleaning the disc or using another drive does not clear those. Compare the image with the disc's Redump entry: "
        "sectors beyond the deliberate ones may still be misread."
    )


# redumper logs the drive's settings as "  configuration: <type> (read offset: +6, ...)"
# (``drive_config_string`` in ``drive.ixx``), and, before that, warns when its database has no
# read offset for the drive, in which case it reads with offset 0 (``drive_get_config``).
_REDUMPER_CONFIGURATION = re.compile(r"^\s*configuration: .*\(read offset: ([+-]?\d+),", re.MULTILINE)
_REDUMPER_OFFSET_UNKNOWN = "warning: drive read offset not found in the database"


def redumper_read_offset(log_text: str, extra: Sequence[str] = ()) -> tuple[bool | None, int | None]:
    """Read from redumper's log whether it corrected the drive's read offset, and by how much.

    Returns ``(corrected, offset)``. The last ``configuration:`` line of the log gives the offset
    redumper read with. When the warnings logged since the configuration line before it say the
    drive's offset is not in redumper's database and ``extra`` gives no ``--drive-read-offset``,
    redumper read with offset 0 without knowing the drive's: ``(False, None)``. A log without a
    configuration line gives ``(None, None)``, since nothing says what redumper did.
    """
    matches = list(_REDUMPER_CONFIGURATION.finditer(log_text))
    if not matches:
        return None, None
    last = matches[-1]
    run = log_text[matches[-2].end() if len(matches) > 1 else 0 : last.start()]
    if _REDUMPER_OFFSET_UNKNOWN in run and not _flag_given(extra, "--drive-read-offset"):
        return False, None
    return True, int(last.group(1))


# redumper logs its command line after the program name; a refine run's starts with "refine".
_REDUMPER_REFINE_RUN = re.compile(r"^arguments: refine\b", re.MULTILINE)
_REDUMPER_INQUIRY = re.compile(r"^\s*inquiry: (.+?) - (.+?) \(revision level: (.*?), vendor specific: ", re.MULTILINE)
_REDUMPER_CONFIGURATION_FIELDS = re.compile(
    r"^\s*configuration: (\S+) \(read offset: ([+-]?\d+), C2 shift: (\d+), pre-gap start: ([+-]?\d+), "
    r"read method: (\w+), sector order: (\w+)\)",
    re.MULTILINE,
)
# ``drive::detect`` (``drive/detect.ixx``), which ``--auto-detect`` runs first in the disc sequence.
_REDUMPER_DETECTED_ORDER = re.compile(r"^GENERIC: auto-detected sector order: (\w+)", re.MULTILINE)
# ``drive_get_config`` (``drive.ixx``) keeps the generic configuration after either warning: the
# second one means the database lists the model but not its firmware revision.
_REDUMPER_NOT_IN_DATABASE = ("warning: drive not found in the database", "warning: unsupported drive firmware")
# The dump's totals (``cd_dump.ixx``): samples for SCSI and C2 errors, sectors for subchannel Q.
_REDUMPER_MEDIA_ERRORS = re.compile(
    r"^media errors:\s*\n\s*SCSI: (\d+) samples\s*\n\s*C2: (\d+) samples\s*\n\s*Q: (\d+)\s*$", re.MULTILINE
)
# ``TOC::print`` (``cd/toc.ixx``): a "session N" line per session of a multisession disc, and an
# index line per index, "LBA: [start .. last]" for one with sectors and "LBA: start" for the
# lead-out.
_REDUMPER_DISC_TOC = re.compile(r"^disc TOC:\s*\n((?:[ \t]+.*\n?)+)", re.MULTILINE)
_REDUMPER_TOC_SESSION = re.compile(r"^\s*session \d+\s*$")
_REDUMPER_TOC_INDEX = re.compile(r"^\s*index (\d+) \{ LBA: (?:\[\s*(-?\d+) \.\.\s*(-?\d+)\]|(-?\d+))")
_REDUMPER_ARGUMENTS = re.compile(r"^arguments: (.*)$", re.MULTILINE)
# redumper takes an option's value after "=" or as the next argument (``options.ixx``).
_REDUMPER_LBA_LIMIT = re.compile(r"--lba-(start|end)(?:=|\s+)(-?\d+)")

SECTOR_ORDERS = ("DATA_C2_SUB", "DATA_SUB_C2", "DATA_SUB", "DATA_C2")
"""The sector orders redumper accepts for ``--drive-sector-order``, generic default first."""

# A dump read in the drive's own sector order has a valid subchannel Q in nearly every sector:
# a pressed disc rarely fails more than a few percent, even when scratched. A drive whose data,
# C2 and subchannel blocks redumper reads in the wrong order fails Q in every sector, since the
# bytes it checks are not subchannel at all. Anything above this share is taken as that misread.
MISREAD_Q_SHARE = 0.9


def _flag_given(extra: Sequence[str], flag: str) -> bool:
    return any(a == flag or a.startswith(f"{flag}=") for a in extra)


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def redumper_detect_arguments(extra: Sequence[str]) -> list[str]:
    """The arguments that let redumper detect the sector order of a drive its database lacks.

    ``--auto-detect`` adds ``drive::detect`` before the dump: for a drive whose configuration has
    type ``GENERIC`` and read method ``BE`` it reads one sector in each order and keeps the first
    whose subchannel Q is valid. That covers every drive the database lacks and the database's own
    ``GENERIC`` entries, whose listed order detection confirms or replaces; it leaves other drive
    types alone. None when ``extra`` already gives ``--drive-sector-order`` or ``--auto-detect``,
    since the person's own choice stands.
    """
    if _flag_given(extra, "--drive-sector-order") or _flag_given(extra, "--auto-detect"):
        return []
    return ["--auto-detect"]


def redumper_last_run(log_text: str) -> str:
    """The part of a redumper log written by its last run that dumped from a drive.

    A run that only processed files (``split`` or ``protection``) logs no drive configuration and
    is skipped. So is a ``refine`` run, which rereads the dump's bad sectors without
    ``--auto-detect``: the configuration of the dump is the one its own run read with. A log
    without run headers is taken as one run. Empty when no run dumped from a drive.
    """
    return next((run for run in reversed(dataerrors.runs(log_text)) if _redumper_dumped(run)), "")


def _redumper_dumped(run: str) -> bool:
    """Whether one run of redumper's log dumped from a drive: it logs a drive configuration and is
    not a ``refine`` run."""
    return bool(_REDUMPER_CONFIGURATION_FIELDS.search(run)) and not _REDUMPER_REFINE_RUN.search(run)


# The step headers ``redumper`` (``redumper.ixx``) logs before each command it runs, a whole disc
# sequence or one command such as ``split``.
_REDUMPER_STEP = re.compile(r"^\*\*\* (\S+) \(time check: \d+s\)[ \t]*$", re.MULTILINE)
# ``redumper_protection`` (``cd/protection.ixx``): one protection, "none", or a list.
_REDUMPER_PROTECTION = re.compile(r"^protection: (.+?)[ \t]*$", re.MULTILINE)
_REDUMPER_PROTECTIONS = re.compile(r"^protections: *\n((?:  \S.*\n?)+)", re.MULTILINE)
# ``redumper_split`` (``cd/cd_split.ixx``): the sync records of a data disc, one per run of sectors
# with one offset, as "LBA: <position> -> <header LBA>, MSF: .., count: <sectors>, offset: <samples>".
_REDUMPER_OFFSET_CONFIGURATION = re.compile(r"^data disc detected, offset configuration: *\n((?:  LBA:.*\n?)+)", re.MULTILINE)
_REDUMPER_OFFSET_RECORD = re.compile(r"^  LBA:\s*(-?\d+) ->\s*(-?\d+), MSF: \S+, count:\s*(\d+), offset: ([+-]?\d+)")
_REDUMPER_UNIVERSAL_HASH = re.compile(r"^Universal Hash \(SHA-1\): ([0-9a-f]{40})[ \t]*$", re.MULTILINE)
# ``subcode`` correction (``cd/cd_common.ixx``), logged by split and again by info when it reads Q.
_REDUMPER_SUBCHANNEL_SHIFT = re.compile(r"^warning: shifting subchannel data \(shift: ([+-]?\d+)\)", re.MULTILINE)
_REDUMPER_WARNING = re.compile(r"^[ \t]*warning: (.+?)[ \t]*$", re.MULTILINE)
# ``redumper_info`` (``info.ixx``) logs "<system> [<file>]:" and the system's lines below it. The
# file name is the image name the person chose, which may hold brackets of its own.
_REDUMPER_INFO_BLOCK = re.compile(r"^(\S[^\[\n]*?) \[(.+)\]:[ \t]*$", re.MULTILINE)
# The CD-ROM system (``systems/s_cdrom.ixx``) logs each count only when it is not zero.
_REDUMPER_INFO_RANGES = {
    "invalidSyncSectors": re.compile(r"^  invalid sync sectors: (\d+) \(LBA: ([^)]*)\)", re.MULTILINE),
    "invalidModeSectors": re.compile(r"^  invalid mode sectors: (\d+) \(LBA: ([^)]*)\)", re.MULTILINE),
    "generatedSectors": re.compile(r"^  generated sectors \(0x55\): (\d+) \(LBA: ([^)]*)\)", re.MULTILINE),
    "msfErrors": re.compile(r"^  MSF errors: (\d+) \(LBA: ([^)]*)\)", re.MULTILINE),
    "nonCompliantEccErrors": re.compile(r"^  ECC errors \(non-compliant\): (\d+) \(LBA: ([^)]*)\)", re.MULTILINE),
    "eccErrors": re.compile(r"^  ECC errors: (\d+) \(LBA: ([^)]*)\)", re.MULTILINE),
    "edcErrors": re.compile(r"^  EDC errors: (\d+) \(LBA: ([^)]*)\)", re.MULTILINE),
}
_REDUMPER_INFO_XA_MISMATCHES = re.compile(r"^  CD-XA subheader mismatches: (\d+)", re.MULTILINE)
_REDUMPER_INFO_REDUMP_ERRORS = re.compile(r"^  REDUMP\.INFO errors: (\d+)", re.MULTILINE)
_REDUMPER_INFO_RANGE = re.compile(r"(-?\d+)(?:-(-?\d+))?")
# The SecuROM system (``systems/securom.ixx``) logs its scheme, 1 to 4 or "unknown", then each
# sector whose subchannel Q is not the one its position calls for: its position, then the Q it
# holds as control and ADR, track and index, relative MSF, a zero byte, absolute MSF and CRC.
_REDUMPER_INFO_SCHEME = re.compile(r"^  scheme: (\S+)", re.MULTILINE)
_REDUMPER_INFO_Q = re.compile(
    r"^MSF: (\d\d):(\d\d):(\d\d) Q-Data: ([0-9A-F]{6}) ([0-9A-F]{2}):([0-9A-F]{2}):([0-9A-F]{2}) ([0-9A-F]{2}) "
    r"([0-9A-F]{2}):([0-9A-F]{2}):([0-9A-F]{2}) ([0-9A-F]{4})[ \t]*$",
    re.MULTILINE,
)
# A Q whose CRC holds and whose absolute address is that of a sector at most this far away is
# the drive's subchannel out of step with its data, not a mark.
OUT_OF_STEP_SECTORS = 10
# The line redumper (``redumper.ixx``) logs when a command stops on an exception.
_REDUMPER_ERROR = re.compile(r"^error: ", re.MULTILINE)
# The steps whose warnings ``redumper_disc_analysis`` keeps: those after the dump.
_REDUMPER_ANALYSIS_STEPS = ("PROTECTION", "REFINE", "SPLIT", "HASH", "INFO")


def _sections(text: str, header: re.Pattern[str]) -> list[tuple[re.Match[str], str]]:
    """Each match of ``header`` in ``text`` with the text after it up to the next match."""
    found = list(header.finditer(text))
    return [(m, text[m.end() : following.start() if following else len(text)]) for m, following in zip(found, [*found[1:], None])]


def _redumper_steps(runs: Sequence[str]) -> list[tuple[str, str]]:
    """Each step of ``runs`` as its name and what it logged, in order. Text before the first step
    header of each run, the run's arguments and drive information, belongs to no step."""
    return [(header.group(1), body) for run in runs for header, body in _sections(run, _REDUMPER_STEP)]


def _redumper_ranges(listed: str) -> list[dict[str, int]]:
    """``first`` and ``last`` LBA of each range in redumper's "40950-41426, 42589" listing."""
    ranges = []
    for part in listed.split(","):
        found = _REDUMPER_INFO_RANGE.fullmatch(part.strip())
        if found:
            first = int(found.group(1))
            ranges.append({"first": first, "last": int(found.group(2)) if found.group(2) else first})
    return ranges


def _redumper_info(info: str) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """The CD-ROM blocks of an info step as data tracks, and its SecuROM blocks as schemes."""
    tracks: list[dict[str, object]] = []
    schemes: list[dict[str, object]] = []
    for block, body in _sections(info, _REDUMPER_INFO_BLOCK):
        system, file = block.group(1), block.group(2)
        if system == "CD-ROM":
            track: dict[str, object] = {"file": file}
            for key, pattern in _REDUMPER_INFO_RANGES.items():
                found = pattern.search(body)
                track[key] = {"count": int(found.group(1)), "ranges": _redumper_ranges(found.group(2))} if found else {"count": 0, "ranges": []}
            xa_mismatches = _REDUMPER_INFO_XA_MISMATCHES.search(body)
            track["xaSubheaderMismatches"] = int(xa_mismatches.group(1)) if xa_mismatches else 0
            redump_errors = _REDUMPER_INFO_REDUMP_ERRORS.search(body)
            track["redumpInfoErrors"] = int(redump_errors.group(1)) if redump_errors else None
            tracks.append(track)
        elif system == "SecuROM" and (scheme := _REDUMPER_INFO_SCHEME.search(body)):
            schemes.append({"system": system, "file": file, "scheme": scheme.group(1), **_securom_entries(body)})
    return tracks, schemes


def q_crc(q: bytes) -> int:
    """The CRC of the first 10 bytes of a subchannel Q: CRC-16 with polynomial 0x1021 and initial
    value 0, inverted, as a CD stores it."""
    return crc16(q) ^ 0xFFFF


def _bcd_frames(minutes: str, seconds: str, frames: str) -> int | None:
    """Frames of a BCD MSF as redumper prints it in hex, or None when a field is not BCD."""
    if not (minutes + seconds + frames).isdigit():
        return None
    return (int(minutes) * 60 + int(seconds)) * 75 + int(frames)


def _securom_entries(body: str) -> dict[str, int]:
    """Count the sectors a SecuROM block lists, by what their Q holds.

    - ``entries``: every sector listed.
    - ``crcFailing``: the Q fails its CRC. SecuROM's marks are such sectors, corrupted on the
      pressing; a read error of the subchannel is one too.
    - ``outOfStep``: the Q's CRC holds and it gives the absolute address of another sector at most
      ``OUT_OF_STEP_SECTORS`` away. It is a sound Q, read for a neighbouring sector: the drive's
      subchannel runs out of step with its data there, and the sector says nothing about marks.
    """
    entries = failing = out_of_step = 0
    for found in _REDUMPER_INFO_Q.finditer(body):
        g = found.groups()
        entries += 1
        q = bytes.fromhex("".join(g[3:11]))
        if q_crc(q) != int(g[11], 16):
            failing += 1
            continue
        listed, absolute = _bcd_frames(*g[0:3]), _bcd_frames(*g[8:11])
        if listed is not None and absolute is not None and 0 < abs(absolute - listed) <= OUT_OF_STEP_SECTORS:
            out_of_step += 1
    return {"entries": entries, "crcFailing": failing, "outOfStep": out_of_step}


def redumper_disc_analysis(log_text: str) -> dict[str, object] | None:
    """What redumper's steps after the dump found on the disc, from its log: the manifest's
    ``source.discAnalysis``.

    The log is read from the last run that dumped from a drive (see :func:`redumper_last_run`) to
    its end, so the ``refine``, ``split``, ``hash`` and ``info`` runs the archiver adds after data
    errors count too. Where a step ran more than once, its last run counts. The keys:

    - ``protections``: what the protection step found, ``[]`` for redumper's "protection: none".
    - ``writeOffset``: the disc write offset in samples, from split.
    - ``offsetShifts``: split's offset configuration of a data disc, each run of sectors as its
      first positional ``lba``, ``count`` of sectors and write ``offset``, without the one-sector
      false sync frames split drops, listed only when the runs have more than one offset; ``[]``
      when they share one.
    - ``universalHashSha1``: split's Universal Hash.
    - ``subchannelShift``: the shift in sectors of redumper's "shifting subchannel data" warning.
    - ``dataTracks``: each CD-ROM block of the info step, as the track's ``file``, its
      ``invalidSyncSectors``, ``invalidModeSectors``, ``generatedSectors``, ``msfErrors``,
      ``nonCompliantEccErrors``, ``eccErrors`` and ``edcErrors`` (each a ``count`` and ``ranges``
      of ``first`` and ``last`` LBA, zero when redumper logs none), ``xaSubheaderMismatches`` (a
      count, zero when redumper logs none) and ``redumpInfoErrors``.
    - ``protectionSchemes``: each SecuROM block of the info step, as ``system``, ``file`` and
      ``scheme`` (1 to 4, or ``unknown``), with the sectors it lists counted by what their Q holds
      (see :func:`_securom_entries`): ``entries``, ``crcFailing`` and ``outOfStep``.
    - ``warnings``: every warning of the protection, refine, split, hash and info steps, without
      the ``warning:`` prefix, each once, in order.

    A key is None when the steps that log it did not run or did not log it: ``dataTracks`` and
    ``protectionSchemes`` without an info step, or when the last info step logged an error and
    stopped, as when ``redumper info`` fails on the image after data errors: what it logged before
    the error is not a complete list. Returns None when no run dumped from a drive.
    """
    runs = dataerrors.runs(log_text)
    dumped = [i for i, run in enumerate(runs) if _redumper_dumped(run)]
    if not dumped:
        return None
    steps = _redumper_steps(runs[dumped[-1] :])

    def last(name: str) -> str | None:
        return next((body for step, body in reversed(steps) if step == name), None)

    protection, split, info = last("PROTECTION"), last("SPLIT"), last("INFO")
    protections: list[str] | None = None
    if protection is not None:
        if listed := _REDUMPER_PROTECTIONS.search(protection):
            protections = [line.strip() for line in listed.group(1).splitlines() if line.strip()]
        elif single := _REDUMPER_PROTECTION.search(protection):
            protections = [] if single.group(1) == "none" else [single.group(1)]
    write_offset = dataerrors.write_offset(split) if split is not None else None
    shifts: list[dict[str, int]] | None = None
    universal = None
    if split is not None:
        if configurations := list(_REDUMPER_OFFSET_CONFIGURATION.finditer(split)):
            # A record of one sector is a false sync frame, which split drops before it applies
            # the offsets (``disc_offset_normalize_records``).
            records = [
                {"lba": int(m.group(1)), "count": int(m.group(3)), "offset": int(m.group(4))}
                for line in configurations[-1].group(1).splitlines()
                if (m := _REDUMPER_OFFSET_RECORD.match(line)) and int(m.group(3)) > 1
            ]
            shifts = records if len({r["offset"] for r in records}) > 1 else []
        if hashes := _REDUMPER_UNIVERSAL_HASH.findall(split):
            universal = hashes[-1]
    after_dump = "".join(body for step, body in steps if step in _REDUMPER_ANALYSIS_STEPS)
    shift = _REDUMPER_SUBCHANNEL_SHIFT.findall(after_dump)
    # A failed step logs its header, then the error redumper stopped on: what it found is partial.
    completed = info is not None and not _REDUMPER_ERROR.search(info)
    tracks, schemes = _redumper_info(info) if completed else (None, None)
    return {
        "protections": protections,
        "writeOffset": write_offset,
        "offsetShifts": shifts,
        "universalHashSha1": universal,
        "subchannelShift": int(shift[-1]) if shift else None,
        "dataTracks": tracks,
        "protectionSchemes": schemes,
        "warnings": list(dict.fromkeys(_REDUMPER_WARNING.findall(after_dump))),
    }


def redumper_drive(log_text: str, extra: Sequence[str] = ()) -> dict[str, object] | None:
    """The drive configuration redumper's last run read with, from its log.

    The keys are the manifest's ``source.driveConfiguration``: ``vendor``, ``product`` and
    ``revision`` from the drive's inquiry (``revision`` None when the drive reports none),
    ``inRedumperDatabase``, the ``configuration:`` line's ``type``, ``readOffset``, ``c2Shift``,
    ``pregapStart`` and ``readMethod``, the ``sectorOrder`` read with and ``sectorOrderSource``:

    - ``override``: ``extra`` gave ``--drive-sector-order``;
    - ``auto-detected``: ``drive::detect`` chose it, replacing the order the configuration line
      shows, which is logged before detection;
    - ``database``: redumper's entry for the drive;
    - ``default``: the generic default for a drive the database lacks (or lists without its
      firmware revision), when detection did not run or found no order.

    None when the log has no configuration line.
    """
    run = redumper_last_run(log_text)
    configuration = _REDUMPER_CONFIGURATION_FIELDS.search(run)
    if configuration is None:
        return None
    kind, offset, c2_shift, pregap, method, order = configuration.groups()
    inquiry = _REDUMPER_INQUIRY.search(run)
    in_database = not any(warning in run for warning in _REDUMPER_NOT_IN_DATABASE)
    detected = _REDUMPER_DETECTED_ORDER.search(run)
    if _flag_given(extra, "--drive-sector-order"):
        source = "override"
    elif detected is not None:
        source, order = "auto-detected", detected.group(1)
    else:
        source = "database" if in_database else "default"
    revision = inquiry.group(3) if inquiry else None
    return {
        "vendor": inquiry.group(1) if inquiry else None,
        "product": inquiry.group(2) if inquiry else None,
        "revision": None if revision in (None, "<empty>") else revision,
        "inRedumperDatabase": in_database,
        "type": kind,
        "readOffset": int(offset),
        "c2Shift": int(c2_shift),
        "pregapStart": int(pregap),
        "readMethod": method,
        "sectorOrder": order,
        "sectorOrderSource": source,
    }


def redumper_media_errors(log_text: str) -> dict[str, int] | None:
    """The error totals of the last run's dump: ``scsiSamples``, ``c2Samples`` and ``qSectors``.

    None when that run logged no dump totals (it failed before, or did not dump).
    """
    matches = list(_REDUMPER_MEDIA_ERRORS.finditer(redumper_last_run(log_text)))
    if not matches:
        return None
    scsi, c2, q = (int(v) for v in matches[-1].groups())
    return {"scsiSamples": scsi, "c2Samples": c2, "qSectors": q}


def _redumper_toc_sessions(toc: str) -> list[tuple[int | None, int]]:
    """Each session of a ``disc TOC:`` listing: its first index 01 and the LBA after its last sector."""
    firsts: list[int | None] = []
    ends: list[int] = []
    opened = True
    for line in toc.splitlines():
        if _REDUMPER_TOC_SESSION.match(line):
            opened = True
            continue
        index = _REDUMPER_TOC_INDEX.match(line)
        if index is None:
            continue
        number, first, last, single = index.groups()
        start = int(first if first is not None else single)
        end = int(last) + 1 if last is not None else start
        if opened:
            firsts.append(None)
            ends.append(end)
            opened = False
        if firsts[-1] is None and number == "01":
            firsts[-1] = start
        ends[-1] = max(ends[-1], end)
    return list(zip(firsts, ends))


def redumper_dumped_sectors(log_text: str) -> int | None:
    """The sectors the last run dumped, from its ``disc TOC:`` listing and ``arguments:`` line.

    The dump runs from the drive's pre-gap start to the lead-out of the last session, unless the
    run's arguments limit it with ``--lba-start`` or ``--lba-end``. The gap between two sessions,
    from one session's lead-out to the pre-gap of the next one's first track, is not counted:
    redumper skips it or fails to read it, and counts no Q error there. None without a listing.
    """
    run = redumper_last_run(log_text)
    blocks = list(_REDUMPER_DISC_TOC.finditer(run))
    sessions = _redumper_toc_sessions(blocks[-1].group(1)) if blocks else []
    configuration = _REDUMPER_CONFIGURATION_FIELDS.search(run)
    if not sessions or configuration is None:
        return None
    pregap = int(configuration.group(4))
    arguments = _REDUMPER_ARGUMENTS.search(run)
    limits = dict(_REDUMPER_LBA_LIMIT.findall(arguments.group(1))) if arguments else {}
    lead_out = sessions[-1][1]
    start, end = int(limits.get("start", pregap)), min(int(limits.get("end", lead_out)), lead_out)
    sectors = end - start
    for (_, gap_start), (first, _) in zip(sessions, sessions[1:]):
        if first is not None:
            sectors -= max(min(first + pregap, end) - max(gap_start, start), 0)
    return max(sectors, 0)


def redumper_misread_layout(log_text: str) -> str | None:
    """Why the last run's dump cannot be used, when the drive's sector order was misread.

    Returns the error to report when subchannel Q failed in more than ``MISREAD_Q_SHARE`` of the
    dumped sectors, and None otherwise or when the log does not give the counts. An order without
    ``SUB`` reads no subchannel, so its Q fails everywhere by design and is not checked.
    """
    run = redumper_last_run(log_text)
    errors, sectors, drive = redumper_media_errors(run), redumper_dumped_sectors(run), redumper_drive(run)
    if errors is None or not sectors or errors["qSectors"] <= MISREAD_Q_SHARE * sectors:
        return None
    used = drive["sectorOrder"] if drive else None
    if isinstance(used, str) and "SUB" not in used:
        return None
    others = ", ".join(o for o in SECTOR_ORDERS if o != used)
    return (
        f"redumper found an invalid subchannel in {errors['qSectors']} of {sectors} sectors: it read the drive's data, "
        f"C2 and subchannel in the wrong order ({used or 'unknown'}), so the dump cannot be used. Dump again into a new "
        f"output folder (redumper will not overwrite this dump) with --backend-arg=--drive-sector-order=<order>, "
        f"trying {others}; the right order reads with almost no Q errors."
    )


def _cdrdao(drive: str, directory: Path, name: str, log: Log, extra: Sequence[str]) -> Path:
    cdrdao, toc2cue = tools.require_tool("cdrdao"), tools.require_tool("toc2cue")
    # --read-raw keeps data sectors at 2,352 bytes. Driver option 0x20000 writes audio samples
    # little-endian, the byte order of a .bin.
    tools.run(
        [cdrdao, "read-cd", "--device", drive, "--read-raw", "--driver", "generic-mmc-raw:0x20000",
         "--datafile", f"{name}.bin", *extra, f"{name}.toc"],
        log,
        cwd=directory,
    )
    tools.run([toc2cue, f"{name}.toc", f"{name}.cue"], log, cwd=directory)
    return directory / f"{name}.cue"


# redumper throws "unable to open drive (<path>, SYSTEM: <error>)" when it cannot open the
# drive (``scsi/sptd.ixx``), which its log records as an error line.
_REDUMPER_DRIVE_NOT_OPENED = "unable to open drive"


def _access_hint(log_text: str) -> str:
    """How to get access to the drive, as a sentence after a failure, when the log of the failed
    run shows redumper could not open it; empty otherwise."""
    if _REDUMPER_DRIVE_NOT_OPENED not in log_text:
        return ""
    if sys.platform == "win32":
        return ". redumper could not open the drive: start Disc Archiver as administrator"
    if sys.platform.startswith("linux"):
        return ". redumper could not open the drive: add yourself to the group that owns it (often cdrom)"
    return ". redumper could not open the drive: check that the drive name is right and that a disc is inserted"


def device_path(drive: str) -> str:
    """The path that opens a drive's raw data sectors: ``\\\\.\\E:`` for ``E:`` on Windows."""
    if sys.platform == "win32" and re.fullmatch(r"[A-Za-z]:\\?", drive):
        return f"\\\\.\\{drive[0].upper()}:"
    return drive


def copy_data_track(drive: str, target: Path, log: Log) -> Path:
    """Copy the volume the primary volume descriptor describes, sector by sector, to an ISO file.

    A sector that still fails after READ_ATTEMPTS reads stops the copy: nothing stands in for an
    unread sector.
    """
    path = device_path(drive)
    try:
        source = open(path, "rb", buffering=0)  # noqa: SIM115
    except OSError as error:
        raise DiscError(f"cannot open {path}: {error}") from None
    with source, target.open("wb") as out:
        source.seek(PVD_OFFSET)
        descriptor = source.read(COOKED_SECTOR)
        if descriptor[:6] != b"\x01CD001":
            raise DiscError(f"{path} has no ISO 9660 volume; use redumper or cdrdao for this disc")
        sectors = struct.unpack("<I", descriptor[80:84])[0]
        log(f"Copying {sectors} sectors ({sectors * COOKED_SECTOR:,} bytes) from {path}")
        position = 0
        while position < sectors:
            count = min(READ_SECTORS, sectors - position)
            data = _read(source, position, count, path)
            out.write(data)
            position += count
            if position % (READ_SECTORS * 512) == 0 or position == sectors:
                log(f"{position}/{sectors} sectors")
    return target


def _read(source, position: int, count: int, path: str) -> bytes:  # type: ignore[no-untyped-def]
    error: OSError | None = None
    for _ in range(READ_ATTEMPTS):
        try:
            source.seek(position * COOKED_SECTOR)
            data = source.read(count * COOKED_SECTOR)
            if len(data) == count * COOKED_SECTOR:
                return data
            error = OSError(f"short read of {len(data)} bytes")
        except OSError as caught:
            error = caught
    raise DiscError(f"cannot read sectors {position}..{position + count - 1} of {path}: {error}")
