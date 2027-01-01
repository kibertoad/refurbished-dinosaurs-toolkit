"""From a dump to the requested formats, each read back and compared with the source.

Every run writes ``rip-manifest.json`` beside the formats. It records the disc's layout and
content hashes, the profile's checks, and for each format what was compared with the source,
what matched and what the format could not hold. A comparison that was not made is listed as
not made; it is never reported as a match.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import time
import zlib
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from importlib import metadata
from pathlib import Path

import xxhash

from . import cdda, ccd, dataerrors, dpmmeasure, isofs, mds, nrg, pregap, pregapread, qseek, redump, subchannel, tools
from .cue import read_cue, read_cue_metadata, read_iso
from .disc import (
    RAW_SECTOR,
    Disc,
    DiscError,
    Metadata,
    NotDataSector,
    Track,
    add_to_ranges,
    block_data,
    describe_ranges,
    session_gap,
)
from .dpm import Dpm, read_sidecar, read_sidecar_record, sidecar_path, subchannel_out_of_step, trigger, write_sidecar
from .dpmmeasure import Clock, DpmUnavailable
from .formats import (
    FORMATS,
    METADATA,
    FormatUnavailable,
    Output,
    cdda_name,
    format_by_id,
    metadata_losses,
    track_file_name,
    write_format,
)
from .notice import NOTICE_FILENAME, write_notice
from .profile import RECOMMENDED, REFERENCE, Profile, check_profile, resolve_formats
from .tools import Log

MANIFEST_NAME = "rip-manifest.json"
MANIFEST_VERSION = 1
# What each audio hash covers, written into the manifest beside the hashes.
AUDIO_RANGE = (
    "raw 2352-byte sectors from INDEX 01 up to the next track's INDEX 00, or to the lead-out for the "
    "last track, with no header; first and stop are disc LBAs with track 1's INDEX 01 at 0"
)
SOURCE_SUFFIXES = (".cue", ".iso", ".ccd", ".chd", ".mds", ".nrg")
_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def package_version() -> str:
    """The installed package version."""
    try:
        return metadata.version("dinorefurb-disc-archiver")
    except metadata.PackageNotFoundError:
        return "0.0.0"


def check_name(name: str) -> str:
    """A name usable as a file name on every platform."""
    cleaned = name.strip()
    if not cleaned or _UNSAFE_NAME.search(cleaned) or cleaned.endswith(".") or cleaned in (".", ".."):
        raise DiscError(f"{name!r} cannot be used as a file name; use letters, digits, spaces, '-' and '_'")
    return cleaned


@contextmanager
def open_source(
    path: Path,
    work: Path,
    log: Log,
    *,
    subchannel_suffixes: Collection[str] = tuple(subchannel.LAYOUTS),
    pregap_file: bool = True,
    pregap_ignore: Collection[Path] = (),
) -> Iterator[Disc]:
    """Open a cue sheet, ISO, CloneCD, CHD, Alcohol 120% or Nero image as a Disc. A CHD is unpacked under ``work``.

    A cue sheet takes the DPM data of the measurement beside it (``<name>.dpm.json``, see
    ``dpm.sidecar_path``), as a drive's dump keeps it, and an Alcohol 120% image its own. It also
    takes the subchannel file beside it, redumper's ``<name>.subcode`` or a deinterleaved
    ``<name>.sub`` (see :func:`attach_subchannel`), among the suffixes in ``subchannel_suffixes``,
    and, with ``pregap_file``, the first track's pregap before sector 0 from ``<name> (Track 0).bin``
    beside it (see ``pregap.find``), unless that file is among ``pregap_ignore``, and what the
    drive found in that pregap (see :func:`attach_pregap_read`).
    """
    suffix = path.suffix.lower()
    if suffix == ".cue":
        disc = read_cue(path)
        sidecar = sidecar_path(path)
        if sidecar.is_file():
            disc.dpm = read_sidecar(sidecar)
        attach_subchannel(disc, path, log, subchannel_suffixes)
        if pregap_file:
            disc.first_track_pregap = pregap.find(path, [t.source for t in disc.tracks], log, pregap_ignore)
            attach_pregap_read(disc, path, log)
        yield disc
    elif suffix == ".iso":
        yield read_iso(path)
    elif suffix == ".ccd":
        yield ccd.read_ccd(path)
    elif suffix == ".mds":
        yield mds.read_mds(path)
    elif suffix == ".nrg":
        yield nrg.read_nrg(path)
    elif suffix == ".chd":
        with _extracted_chd(path, work, log) as sheet:
            yield read_cue(sheet)
    else:
        raise DiscError(f"{path.name}: open a {', '.join(SOURCE_SUFFIXES)} file")


def attach_pregap_read(disc: Disc, sheet: Path, log: Log, *, dumped: bool = False) -> None:
    """Give ``disc``, read from the cue sheet ``sheet``, what the drive found in the first track's
    pregap: from the ``.pregap.json`` beside the sheet, else from redumper's files beside it when
    its ``.state`` is there (see ``pregapread``). ``dumped`` says redumper wrote the sheet just
    now: a ``.pregap.json`` beside it is then an earlier copy's and is not read, and missing files
    are a problem to report."""
    disc.pregap_read = None if dumped else pregapread.find(sheet, disc, log)
    disc.pregap_read_problem = None
    if disc.pregap_read is None and (dumped or sheet.with_suffix(".state").is_file()):
        try:
            disc.pregap_read = pregapread.from_dump(sheet, disc)
        except pregapread.PregapReadUnknown as reason:
            disc.pregap_read_problem = str(reason)


def attach_subchannel(disc: Disc, sheet: Path, log: Log, suffixes: Collection[str] = tuple(subchannel.LAYOUTS)) -> None:
    """Give ``disc`` the subchannel file beside its cue sheet ``sheet``: the first of
    ``<name>.subcode`` and ``<name>.sub`` that :func:`subchannel.open_subchannel` accepts. A file
    whose suffix is not among ``suffixes`` is left alone.

    ``disc.subchannel_report`` records the accepted file, or the first refused one when none is
    accepted, and stays None when there is no such file. Its ``otherRefused`` lists the records of
    the other files refused, if any.
    """
    records: list[dict[str, object]] = []
    for candidate in subchannel.candidates(sheet):
        if candidate.suffix not in suffixes:
            continue
        try:
            accepted = subchannel.open_subchannel(candidate, disc)
        except subchannel.SubchannelRefused as refused:
            log(f"subchannel: {refused.path.name} is not read: {refused.reason}")
            records.append(refused.record())
            continue
        disc.subchannel_file = accepted
        records.insert(0, accepted.record())
        break
    if records:
        report, *others = records
        disc.subchannel_report = {**report, **({"otherRefused": others} if others else {})}


@contextmanager
def _extracted_chd(path: Path, work: Path, log: Log) -> Iterator[Path]:
    chdman = tools.require_tool("chdman")
    # Each extraction gets its own folder: a CHD source stays open while a CHD output is read
    # back, and neither may overwrite or remove the other's files.
    work.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".chd-extract-", dir=work))
    try:
        sheet = staging / "disc.cue"
        tools.run([chdman, "extractcd", "-i", path, "-o", sheet, "-ob", staging / "disc.bin", "-f"], log)
        yield sheet
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _sha256(chunks: Iterable[bytes]) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    for chunk in chunks:
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size


def _data_fingerprint(track: Track) -> dict[str, object]:
    user = isofs.HashingWriter()
    if track.storage != "raw":
        for chunk in track.iter_user_data():
            user.write(chunk)
        return {
            "track": track.number,
            "sectors": track.length,
            "sha256": user.sha256.hexdigest(),
            "xxh3": user.xxh3.hexdigest(),
            "emptyForm2Sectors": [],
            "emptyMode2Sectors": [],
            "nonDataSectors": [],
            "nonDataSha256": None,
            "nonDataXxh3": None,
        }
    # Only sectors past the declared volume may hold no user data: inside it, such a sector is a
    # BIN that does not match its sheet, or a damaged dump.
    volume_end = isofs.volume_sectors(track)
    raw = isofs.HashingWriter()
    empty: list[list[int]] = []
    ranges: list[list[int]] = []
    index = 0
    for chunk in track.iter_raw(0, track.length):
        view = memoryview(chunk)
        for offset in range(0, len(chunk), RAW_SECTOR):
            sector = view[offset : offset + RAW_SECTOR]
            inside = volume_end is None or index < volume_end
            try:
                data, padding = block_data(sector, track.mode, track.index1 + index, empty_mode2=inside)
            except NotDataSector:
                if inside:
                    raise
                raw.write(sector)
                add_to_ranges(ranges, index)
            else:
                user.write(data)
                if padding:
                    add_to_ranges(empty, index)
            index += 1
    return {
        "track": track.number,
        "sectors": track.length,
        "sha256": user.sha256.hexdigest(),
        "xxh3": user.xxh3.hexdigest(),
        # One list holds the empty padding sectors of the track's mode: form 2 on MODE2, mode 2 on MODE1.
        "emptyForm2Sectors": empty if track.mode == "MODE2" else [],
        "emptyMode2Sectors": empty if track.mode == "MODE1" else [],
        "nonDataSectors": ranges,
        "nonDataSha256": raw.sha256.hexdigest() if ranges else None,
        "nonDataXxh3": raw.xxh3.hexdigest() if ranges else None,
    }


def fingerprint(disc: Disc, unread: Mapping[int, list[list[int]]] | None = None) -> dict[str, object]:
    """The disc's layout and content hashes, the same whichever format holds it.

    The layout gives each session's tracks and lead-out, the gap before each later session
    (``gap``, the sectors from the previous session's lead-out to its first track's INDEX 00) and
    where that gap was read (``gapSource``: ``toc``, ``headers``, ``headers-after-assumed`` or ``assumed``, see
    ``disc.SessionGap``), and each track's session, start (the LBA of its INDEX 00, past the gaps
    between sessions), pregap and length. Session 1's ``gap`` and ``gapSource`` are null.

    The data hash covers the first data track's user data from INDEX 01 to the track's end, apart
    from the sectors past the volume described below, with empty form 2 sectors read as zeros.
    Each audio hash covers the track's raw samples from INDEX 01 to the next track's INDEX 00, or
    to the lead-out for the last track: the range the toolkit's ``CueBinSheet.TrackExtent`` gives
    and ``CddaWave`` and ``CddaTrackFingerprints`` read, and the bytes of the track's ``.cdda``
    file in the ``game-dir`` format. ``first`` and ``stop`` give that range as disc LBAs with
    track 1's INDEX 01 at 0, and ``audioRange`` says it in words.

    Every content hash is given as SHA-256 (``sha256``, ``nonDataSha256``) and as XXH3-128
    (``xxh3``, ``nonDataXxh3``), the hash the documentation standard uses, as 32 lower-case hex
    digits in canonical byte order, as ``xxhsum -H2`` prints it.

    An empty MODE2 form 2 sector of a raw MODE2 track (see ``disc.is_empty_form2``), anywhere on
    the track, adds 2,048 zero bytes to ``data.sha256``: the block a MODE1 image of the disc and an
    ISO file hold there, and the bytes the toolkit's ``OriginalContentSource.OpenVolume`` reads for
    it. Those sectors are listed in ``data.emptyForm2Sectors`` as ``[first, stop)`` ranges counted
    from INDEX 01, since no ISO keeps the fact that they were form 2. An empty mode 2 sector of a
    raw MODE1 track (see ``disc.is_empty_mode2``: mode 2 with every byte after the header zero,
    padding some mastering programs leave inside the volume) is read the same way and listed in
    ``data.emptyMode2Sectors``; past the declared volume it is one of the sectors without user
    data described below, as it was before the field existed.

    A raw data track may run past the ISO 9660 volume its primary volume descriptor declares, and
    the sectors there may hold no user data of the track's mode (no sync pattern, another mode, or
    a MODE2 form 2 sector that carries data). Those sectors are listed in ``data.nonDataSectors``
    as ``[first, stop)`` ranges counted from INDEX 01, their raw 2,352 bytes are hashed in order
    into ``data.nonDataSha256``, and they add nothing to ``data.sha256``. The declared volume
    space size is an address, counted from the track's first sector or, for a volume mastered with
    the disc's addresses (a CD-Extra disc's second session), from the start of the disc;
    ``isofs.locate`` finds which from the root directory. Every sector inside the declared volume,
    and every sector of a track whose volume cannot be located, must hold user data or be an empty
    form 2 or mode 2 sector as above, or a :class:`DiscError` names the first that is neither. The sector headers'
    stored addresses are not checked; the address in the header of sector 16 is one of the bases
    ``isofs.locate`` tries.

    Each audio entry also carries the track's offset-tolerant ``fingerprint`` (see :mod:`.cdda`),
    or null with the reason in ``fingerprintProblem``. ``unread`` maps a track number to the
    ``[first, stop)`` sample ranges, counted from INDEX 01, that the dump filled with zeros instead
    of reading (see ``cdda.correct_read_offset``); the entry lists them in ``unreadSamples``.
    """
    data = None
    volume = None
    if disc.data_tracks:
        track = disc.first_data_track()
        data = _data_fingerprint(track)
        volume = isofs.volume_identifier(track)
    audio = []
    for track in disc.audio_tracks:
        digest, xxh3, size, central = cdda.track_hashes(track)
        silent = None
        if track.pregap and track.pregap_stored:
            silent = all(not any(chunk) for chunk in track.iter_raw(-track.pregap, 0))
        unread_samples = [list(r) for r in (unread or {}).get(track.number, [])]
        recorded = cdda.record(disc, track, central, unread_samples)
        audio.append(
            {
                "track": track.number,
                "sectors": size // RAW_SECTOR,
                "first": track.index1,
                "stop": track.end,
                "sha256": digest,
                "xxh3": xxh3,
                "pregapSilent": silent,
                "unreadSamples": unread_samples,
                "fingerprint": recorded.fingerprint,
                "fingerprintProblem": recorded.problem(),
            }
        )
    return {
        "layout": disc.layout,
        "volumeIdentifier": volume,
        "sessions": [
            {
                "number": s.number,
                "firstTrack": s.tracks[0].number,
                "lastTrack": s.tracks[-1].number,
                "leadOut": s.lead_out,
                "gap": s.gap.sectors if s.gap else None,
                "gapSource": s.gap.source if s.gap else None,
            }
            for s in disc.sessions
        ],
        "tracks": [
            {"number": t.number, "session": t.session, "mode": t.mode, "start": t.start, "pregap": t.pregap, "length": t.length}
            for t in disc.tracks
        ],
        "data": data,
        "audioRange": AUDIO_RANGE,
        "audio": audio,
    }


def file_hashes(path: Path, root: Path) -> dict[str, object]:
    """Size, CRC32, MD5, SHA-1 and SHA-256 of one file, the hashes disc databases list, and its
    XXH3-128, the hash the documentation standard uses."""
    crc, md5, sha1, sha256, xxh3 = 0, hashlib.md5(), hashlib.sha1(), hashlib.sha256(), xxhash.xxh3_128()
    size = 0
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            crc = zlib.crc32(block, crc)
            for digest in (md5, sha1, sha256, xxh3):
                digest.update(block)
            size += len(block)
    return {
        "path": path.relative_to(root).as_posix(),
        "size": size,
        "crc32": f"{crc:08x}",
        "md5": md5.hexdigest(),
        "sha1": sha1.hexdigest(),
        "sha256": sha256.hexdigest(),
        "xxh3": xxh3.hexdigest(),
    }


@dataclass
class Verification:
    """How one written format compared with its source."""

    compared: list[str] = field(default_factory=list)
    not_compared: list[str] = field(default_factory=list)
    differences: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        """The outcome: ``mismatched`` on any difference; ``matched`` when everything the source
        holds was compared and agreed; ``partial`` when what was compared agreed but something the
        source holds was not compared; ``not-compared`` when nothing was."""
        if self.differences:
            return "mismatched"
        if not self.compared:
            return "not-compared"
        return "partial" if self.not_compared else "matched"

    def as_json(self) -> dict[str, object]:
        """The verification as a manifest entry."""
        return {
            "status": self.status,
            "compared": self.compared,
            "notCompared": self.not_compared,
            "differences": self.differences,
        }


# The manifest's lists of empty padding sectors read as zero blocks: the key, what the sectors
# are, and the shorter name a difference gives.
_PADDING_LISTS = (
    ("emptyForm2Sectors", "empty MODE2 form 2 sectors", "empty form 2 sectors"),
    ("emptyMode2Sectors", "empty mode 2 sectors on the MODE1 track", "empty mode 2 sectors"),
)


def _compare(reference: dict, found: dict, result: Verification, layout: bool, audio: bool, form2: bool = True) -> None:  # type: ignore[type-arg]
    """Compare a copy's fingerprint with the source's. ``form2`` is False for a copy whose data
    track is an ISO file, which holds an empty form 2 or mode 2 sector as a zero block and cannot
    say which sectors were; that is then listed as not compared. A manifest written before
    ``emptyMode2Sectors`` existed lacks it and is read as having none."""
    if reference["data"] is not None:
        mine, theirs = reference["data"], found["data"]
        result.compared.append("data track user data")
        if theirs is None or theirs["sha256"] != mine["sha256"]:
            result.differences.append("the data track's user data differs from the source")
        for key, kind, short in _PADDING_LISTS:
            listed = mine.get(key, [])
            copied = None if theirs is None else theirs.get(key, [])
            if not form2:
                if listed:
                    result.not_compared.append(
                        f"which data track sectors are {kind} (in the source, "
                        f"{describe_ranges(listed)} counted from INDEX 01), which an ISO holds as zero blocks"
                    )
            elif listed or copied:
                result.compared.append(f"which data track sectors are {kind}")
                if copied is not None and copied != listed:
                    result.differences.append(f"the data track's {short} differ from the source")
        if mine["nonDataSectors"] or (theirs is not None and theirs["nonDataSectors"]):
            result.compared.append("raw sectors past the ISO 9660 volume that hold no user data")
        if theirs is not None and (theirs["nonDataSectors"], theirs["nonDataSha256"]) != (mine["nonDataSectors"], mine["nonDataSha256"]):
            result.differences.append("the data track's sectors without user data differ from the source")
    if audio:
        result.compared.append("audio samples from INDEX 01")
        mine = {a["track"]: a["sha256"] for a in reference["audio"]}
        theirs = {a["track"]: a["sha256"] for a in found["audio"]}
        changed = sorted(t for t in mine.keys() | theirs.keys() if mine.get(t) != theirs.get(t))
        if changed:
            result.differences.append(f"audio of tracks {changed} differs from the source")
    if layout:
        result.compared.append("track layout")
        # Where a gap was read is not part of the layout: a cue copy reads from the sector headers
        # the gap a CloneCD source's table of contents gave.
        if (_without_gap_sources(reference["sessions"]), reference["tracks"]) != (_without_gap_sources(found["sessions"]), found["tracks"]):
            result.differences.append("the track layout differs from the source")


def _without_gap_sources(sessions: list[dict] | None) -> list[dict] | None:  # type: ignore[type-arg]
    return None if sessions is None else [{k: v for k, v in s.items() if k != "gapSource"} for s in sessions]


# How a difference names each per-track METADATA item.
_TRACK_ITEMS = {"isrc": "ISRC codes", "flags": "FLAGS", "indexes": "indexes after INDEX 01"}


def _metadata_values(metadata: Metadata, item: str) -> object:
    """One METADATA item of ``metadata``, empty when the disc has none of it."""
    if item == "catalog":
        return metadata.catalog or None
    if item == "cd-text":
        tracks = {n: t.cd_text for n, t in metadata.tracks.items() if t.cd_text}
        return (metadata.cd_text, tracks) if metadata.cd_text or tracks else None
    return {n: getattr(t, item) for n, t in metadata.tracks.items() if getattr(t, item)}


def compare_metadata(disc: Disc, copied: Metadata, identifier: str, result: Verification) -> None:
    """Compare the catalog number, ISRC codes, FLAGS, indexes after INDEX 01 and CD-Text that the
    format ``identifier`` holds with the source ``disc``'s, and list what it cannot hold.

    An item is compared when the source or the copy has it, so a copy that adds one differs too.
    Each item the source has and the format cannot hold is listed as not compared (see
    ``formats.metadata_losses``), which makes the verification ``partial``.
    """
    fmt = format_by_id(identifier)
    source = Metadata.of(disc)
    if fmt.control_flags:
        # The copy can only carry the FLAGS a control nibble has bits for; the others are listed below.
        tracks = {t.number: replace(source.tracks[t.number], flags=ccd.control_flags(t)) for t in disc.tracks}
        source = replace(source, tracks=tracks)
    for item, text in METADATA.items():
        if item not in fmt.holds:
            continue
        mine = _metadata_values(source, item)
        theirs = _metadata_values(copied, item)
        if not mine and not theirs:
            continue
        result.compared.append(text)
        if mine == theirs:
            continue
        if item in _TRACK_ITEMS:
            assert isinstance(mine, dict) and isinstance(theirs, dict)
            changed = sorted(n for n in mine.keys() | theirs.keys() if mine.get(n) != theirs.get(n))
            result.differences.append(f"the {_TRACK_ITEMS[item]} of tracks {changed} differ from the source")
        elif item == "catalog":
            copy_has = f"{theirs!r}" if theirs else "none"
            source_has = f"{mine!r}" if mine else "none"
            result.differences.append(f"the catalog number differs from the source: {copy_has}, where the source has {source_has}")
        else:
            result.differences.append("the CD-Text differs from the source")
    holder = fmt.holder
    result.not_compared += [f"{lost}, which {holder} does not hold" for lost in metadata_losses(disc, identifier)]


_WITHOUT_SESSIONS = ("session", "start")


def _drop_sessions(fingerprint_: dict) -> dict:  # type: ignore[type-arg]
    """The fingerprint without what sessions decide: the session list, each track's session and its start."""
    tracks = [{k: v for k, v in t.items() if k not in _WITHOUT_SESSIONS} for t in fingerprint_["tracks"]]
    return {**fingerprint_, "sessions": None, "tracks": tracks}


def _drop_gaps(fingerprint_: dict, first: int) -> dict:  # type: ignore[type-arg]
    """The fingerprint without what the gap before session ``first`` decides: the gap and lead-out
    of that session and each one after it, and the start of each of their tracks. The sessions and
    their tracks stay, and so does everything before session ``first``."""
    sessions = [
        {k: v for k, v in s.items() if s["number"] < first or k not in ("leadOut", "gap", "gapSource")}
        for s in fingerprint_["sessions"]
    ]
    tracks = [{k: v for k, v in t.items() if t["session"] < first or k != "start"} for t in fingerprint_["tracks"]]
    return {**fingerprint_, "sessions": sessions, "tracks": tracks}


def _unheld_gaps(kind: str, reference: dict, found: dict) -> list[dict]:  # type: ignore[type-arg]
    """The source's sessions whose gap the copy does not hold: every gap that is not the standard
    one in a CHD, which chdman lays out with the standard gaps, and in any other copy each gap the
    copy assumed where the source has another."""
    theirs = {s["number"]: s for s in found["sessions"]}
    unheld = []
    for mine in reference["sessions"][1:]:
        copy = theirs.get(mine["number"])
        if kind == "chd":
            if mine["gap"] != session_gap(mine["number"] - 1):
                unheld.append(mine)
        elif copy is not None and copy["gapSource"] == "assumed" and copy["gap"] != mine["gap"]:
            unheld.append(mine)
    return unheld


def _decoded_sha256(ffmpeg: Path, path: Path) -> str:
    command = [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-i", str(path), "-f", "s16le", "-ac", "2", "-ar", "44100", "-"]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL) as process:
        stdout = process.stdout
        assert stdout is not None
        digest, _ = _sha256(iter(lambda: stdout.read(1 << 20), b""))
        code = process.wait()
    if code:
        raise DiscError(f"ffmpeg could not decode {path.name}")
    return digest


def verify_output(output: Output, disc: Disc, reference: dict, work: Path, log: Log) -> Verification:  # type: ignore[type-arg]
    """Read a written format back and compare what it holds with the source's fingerprint."""
    result = Verification()
    kind = output.format
    copied_dpm: Dpm | None = None
    if kind in ("bincue-split", "bincue", "ccd", "chd", "mds", "nrg", "iso-wav"):
        with open_source(output.entry, work, log, subchannel_suffixes=(), pregap_file=False) as copy:
            found = fingerprint(copy)
            copied = Metadata.of(copy)
            copied_dpm = copy.dpm
        if kind == "iso-wav" and any(t["mode"] == "MODE2" for t in reference["tracks"]):
            # The cue sheet types the ISO as MODE1/2048: it holds the user data, not the sector mode.
            found["tracks"] = [
                {**theirs, "mode": mine["mode"]} if mine["mode"] == "MODE2" and theirs["mode"] == "MODE1" else theirs
                for mine, theirs in zip(reference["tracks"], found["tracks"], strict=False)
            ]
            result.not_compared.append("the data track's MODE2 sector mode, which an ISO does not hold")
        if kind == "chd" and len(reference["sessions"]) > 1 and len(found["sessions"]) == 1:
            # chdman reads the sessions of the cue sheet it is given, but releases up to MAME 0.289
            # store none in the CHD, so extractcd gives back one session with the tracks back to back.
            output.notes.append(
                f"The CHD holds no sessions: the chdman that wrote it did not store the disc's {len(reference['sessions'])} "
                "sessions, so a reader of this CHD sees one session with the tracks back to back. The tracks' sectors are kept."
            )
            result.not_compared.append("the sessions and the track starts they decide, which the CHD does not hold")
            reference, found = _drop_sessions(reference), _drop_sessions(found)
        elif len(reference["sessions"]) > 1 and len(found["sessions"]) == len(reference["sessions"]):
            unheld = _unheld_gaps(kind, reference, found)
            if unheld:
                gaps = ", ".join(f"the {s['gap']}-sector gap before session {s['number']}" for s in unheld)
                result.not_compared.append(f"{gaps}, and the track starts that follow, which {format_by_id(kind).holder} does not hold")
                first = min(s["number"] for s in unheld)
                reference, found = _drop_gaps(reference, first), _drop_gaps(found, first)
        _compare(reference, found, result, layout=True, audio=True, form2=kind != "iso-wav")
        if kind == "iso-wav" and any(a["pregapSilent"] is False for a in reference["audio"]):
            result.not_compared.append("audio in pregaps, which the format does not hold")
        compare_metadata(disc, copied, kind, result)
    elif kind == "iso":
        found = fingerprint(read_iso(output.entry))
        _compare(reference, found, result, layout=False, audio=False, form2=False)
        if reference["audio"]:
            result.not_compared.append("audio tracks, which an ISO does not hold")
        compare_metadata(disc, Metadata(), kind, result)
    elif kind in ("iso-flac", "iso-ogg"):
        found = fingerprint(read_iso(output.entry.with_suffix(".iso")))
        _compare(reference, found, result, layout=False, audio=False, form2=False)
        compare_metadata(disc, read_cue_metadata(output.entry), kind, result)
        if kind == "iso-ogg":
            result.not_compared.append("audio samples, because Ogg Vorbis is lossy")
        else:
            ffmpeg = tools.require_tool("ffmpeg")
            result.compared.append("decoded FLAC samples from INDEX 01")
            for entry in reference["audio"]:
                track = disc.tracks[entry["track"] - 1]
                path = output.directory / track_file_name(output.entry.stem, disc, track, ".flac")
                if _decoded_sha256(ffmpeg, path) != entry["sha256"]:
                    result.differences.append(f"the decoded audio of track {track.number} differs from the source")
    elif kind == "files":
        result.compared.append("every file's path, size and SHA-256")
        written = isofs.tree_entries(output.entry)
        expected = isofs.walk(disc.first_data_track())
        if written != expected:
            missing = sorted({e.path for e in expected} - {e.path for e in written})
            changed = sorted(e.path for e in written if e not in expected)
            result.differences.append(f"the extracted files differ: missing {missing[:5]}, changed {changed[:5]}")
    elif kind == "game-dir":
        _verify_game_dir(output, disc, reference, result)
    if any(t.subchannel for t in disc.tracks):
        result.not_compared.append("the subchannel the source stores after each sector, which the archiver skips")
    descriptor = output.descriptor
    if descriptor is not None:
        # The descriptor beside the cue sheet names the same .bin files; read through it, they must
        # give the disc the sheet gives.
        with open_source(descriptor, work, log) as through:
            if fingerprint(through) != found:
                result.differences.append(f"{descriptor.name} reads a different disc from the .bin files than the cue sheet does")
            copied_dpm = through.dpm
        result.compared.append(f"the disc as {descriptor.name} reads it")
    if disc.dpm is not None:
        if kind == "mds" or descriptor is not None:
            result.compared.append("DPM data" if descriptor is None else f"DPM data in {descriptor.name}")
            if copied_dpm != disc.dpm:
                result.differences.append("the DPM data differs from the source")
        else:
            result.not_compared.append(f"the DPM data, which {format_by_id(kind).holder or f'the {kind} format'} does not hold")
    _verify_subchannel(output, disc, result)
    _verify_pregap(output, disc, result)
    _verify_pregap_read(output, disc, result)
    return result


def _verify_pregap(output: Output, disc: Disc, result: Verification) -> None:
    """Compare the first track's pregap file of the source with the one the ``bincue-split`` copy
    holds. Other formats have no place for it, which their notes say (see :func:`derive`)."""
    source = disc.first_track_pregap
    if source is None or output.pregap is None:
        return
    written = output.pregap["file"]
    assert isinstance(written, Path)
    result.compared.append(pregap.compared_item(written.name))
    if not written.is_file():
        result.differences.append(f"{written.name} is missing")
    elif pregap.PregapFile(written, written.stat().st_size).sha256() != source.sha256():
        result.differences.append(f"{written.name} differs from {source.path.name}")


def _verify_pregap_read(output: Output, disc: Disc, result: Verification) -> None:
    """Read the ``bincue-split`` copy's ``.pregap.json`` back and compare it with the source's record."""
    if disc.pregap_read is None or output.pregap_read is None:
        return
    result.compared.append(pregapread.compared_item(output.pregap_read.name))
    try:
        written = pregapread.load(output.pregap_read)
    except DiscError as error:
        result.differences.append(f"{output.pregap_read.name}: {error}")
        return
    if written.content() != disc.pregap_read.content():
        result.differences.append(f"{output.pregap_read.name} differs from what {disc.pregap_read.origin} says")


def _verify_subchannel(output: Output, disc: Disc, result: Verification) -> None:
    """Compare the subchannel read from the disc with the ``.sub`` the copy holds: ``bincue-split``
    over the disc's sectors, ``ccd`` over the image's. Other formats list it as not compared."""
    source = disc.subchannel_file
    if source is None:
        return
    if output.format not in SUBCHANNEL_HOLDERS:
        result.not_compared.append(f"the subchannel read from the disc, which the {output.format} copy does not carry")
        return
    written = output.entry.with_suffix(subchannel.SUB_SUFFIX)
    result.compared.append(f"the subchannel read from the disc, in {written.name}")
    if not written.is_file():
        result.differences.append(f"{written.name} is missing")
        return
    digest = hashlib.sha256()
    with written.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    ranges = ccd.image_ranges(disc) if output.format == "ccd" else [(0, disc.total_sectors)]
    if digest.hexdigest() != source.sha256(ranges):
        result.differences.append(f"{written.name} differs from the subchannel read from the disc")


def _verify_game_dir(output: Output, disc: Disc, reference: dict, result: Verification) -> None:  # type: ignore[type-arg]
    """Compare every file under ``CD`` with the source's files and audio hashes, and the listing
    with the files."""
    result.compared.append("every file's path, size, SHA-256 and XXH3-128")
    written = isofs.tree_entries(output.entry)
    names = (cdda_name(disc.tracks[a["track"] - 1]) for a in reference["audio"])
    tracks = {
        name: isofs.FileEntry(name, a["sectors"] * RAW_SECTOR, a["sha256"], a["xxh3"])
        for name, a in zip(names, reference["audio"], strict=True)
    }
    if tracks:
        result.compared.append("each audio track's .cdda file with the audio hashes from INDEX 01")
    expected = sorted([*isofs.walk(disc.first_data_track(), primary=True), *tracks.values()], key=lambda e: e.path)
    if written != expected:
        missing = sorted({e.path for e in expected} - {e.path for e in written})
        changed = sorted(e.path for e in written if e not in expected)
        result.differences.append(f"the written files differ: missing {missing[:5]}, changed {changed[:5]}")
    result.compared.append("the listing with the written files")
    found = sorted(
        (f"CD:{e.path.removesuffix('.cdda')}" if e.path in tracks else f"CD:{e.path}", e.size, e.xxh3) for e in written
    )
    if found != sorted((str(f["path"]), f["size"], f["xxh3"]) for f in output.listing):
        result.differences.append("the listing differs from the written files")
    if any(a["pregapSilent"] is False for a in reference["audio"]):
        result.not_compared.append("audio in pregaps, which the format does not hold")


def profile_paths(profile: Profile, disc: Disc) -> list[str] | None:
    """The paths of the first data track's files, for a profile that lists expected paths.

    None when the profile lists none or the disc has no data track. Raises :class:`DiscError` when
    the files cannot be listed, since the profile's expectation then cannot be checked.
    """
    if not profile.expected_paths or not disc.data_tracks:
        return None
    try:
        return [e.path for e in isofs.walk(disc.first_data_track())]
    except isofs.UnsupportedFileSystem as error:
        raise DiscError(f"the profile lists expected paths, but the disc's files cannot be listed: {error}") from None


def derive(
    disc: Disc,
    root: Path,
    name: str,
    formats: Iterable[str],
    profile: Profile,
    log: Log,
    source: dict[str, object],
    unread: Mapping[int, list[list[int]]] | None = None,
    dat: redump.Dat | None = None,
) -> dict[str, object]:
    """Write each format under ``root/<format>``, verify it, and write the manifest. Returns the manifest.

    ``unread`` lists, per audio track, the sample ranges the dump filled instead of reading; see
    :func:`fingerprint`. A written format is compared with the source sample for sample, since
    the archiver writes every format from the same samples and none of them shifts the audio.

    With a ``dat``, ``bincue-split`` is written too, and its files are compared with the DAT's
    games (see ``redump.compare``) into the manifest's ``redump``.
    """
    name = check_name(name)
    root.mkdir(parents=True, exist_ok=True)
    write_notice(root)
    log("Reading the source and computing its fingerprint")
    reference = fingerprint(disc, unread)
    requested = set(formats)
    if dat is not None and "bincue-split" not in requested:
        log("Writing bincue-split as well, to compare it with the DAT")
        requested.add("bincue-split")
    # The fingerprint admits sectors without user data past the volume and empty form 2 and mode 2 sectors,
    # and a file extent that reaches one fails only when the file is read. Reading the files here
    # stops such a run before any format is written, as a damaged dump stops at the fingerprint.
    data = reference["data"]
    admitted = data is not None and bool(data["nonDataSectors"] or data["emptyForm2Sectors"] or data["emptyMode2Sectors"])  # type: ignore[index]
    paths = profile_paths(profile, disc)
    if paths is None and disc.data_tracks and requested & {"files", "game-dir"} and admitted:
        try:
            # Under the names the requested format writes, so a Joliet name that is not a safe
            # file name does not stop a run that writes only game-dir's primary names.
            isofs.walk(disc.first_data_track(), primary="files" not in requested)
        except isofs.UnsupportedFileSystem:
            pass  # The files and game-dir writers make their format unavailable with this reason.
    checks = check_profile(profile, reference, paths)
    for check in checks:
        log(f"profile: {check.name}: expected {check.expected!r}, found {check.found!r} - {'ok' if check.matched else 'MISMATCH'}")
    wanted = [f.id for f in FORMATS if f.id in requested]
    # A format's folder is replaced whole below, so it must not hold the source being read.
    sources = {t.source.resolve() for t in disc.tracks} | ({disc.origin.resolve()} if disc.origin else set())
    for identifier in wanted:
        held = (root / identifier).resolve()
        if any(source.is_relative_to(held) for source in sources):
            raise DiscError(f"{root / identifier} holds the source being read; choose another output folder")
    outputs, unavailable = [], []
    for identifier in wanted:
        directory = root / identifier
        if directory.exists():
            # A folder from an earlier run is replaced whole, so no stale file survives in it. A
            # folder the archiver did not write is never touched.
            if not (directory / NOTICE_FILENAME).is_file():
                raise DiscError(f"{directory} exists and was not written by the archiver; choose another output folder")
            shutil.rmtree(directory)
        log(f"Writing {identifier}")
        try:
            output = write_format(identifier, disc, directory, name, log)
        except FormatUnavailable as reason:
            log(f"{identifier}: not written: {reason}")
            unavailable.append({"format": identifier, "reason": str(reason)})
            shutil.rmtree(directory, ignore_errors=True)
            continue
        write_notice(directory)
        if any(t.subchannel for t in disc.tracks):
            output.notes.append(
                "The source stores subchannel after each sector. The archiver skips it, so this copy does not carry it."
            )
        if disc.dpm is not None and identifier != "mds" and output.descriptor is None:
            output.notes.append(
                "The source carries DPM data (where the sectors lie on the disc), which this format has no place for. "
                + _dpm_holders(disc, wanted, name)
            )
        log(f"Verifying {identifier}")
        verification = verify_output(output, disc, reference, root, log)
        log(f"{identifier}: {verification.status}")
        outputs.append(
            {
                "format": identifier,
                "entry": output.entry.relative_to(root).as_posix(),
                "files": [file_hashes(p, root) for p in output.files],
                "notes": output.notes,
                **({"listing": output.listing} if identifier == "game-dir" else {}),
                **({"subchannel": _subchannel_record(output, root)} if identifier in SUBCHANNEL_HOLDERS else {}),
                **({"firstTrackPregap": _pregap_record(output, root)} if identifier == "bincue-split" else {}),
                **({"firstTrackPregapRead": _pregap_read_record(output, disc, root)} if identifier == "bincue-split" else {}),
                "verification": verification.as_json(),
            }
        )
    if disc.subchannel_file is not None:
        # Added once every format is written, so the note names only the copies that hold it.
        holders = _subchannel_holders([o["format"] for o in outputs], name)
        for entry in outputs:
            if entry["format"] not in SUBCHANNEL_HOLDERS:
                entry["notes"].append(
                    f"The source has the subchannel read from the disc ({disc.subchannel_file.name}), which this "
                    f"format has no place for. {holders}"
                )
    if disc.first_track_pregap is not None:
        held = next((o for o in outputs if o["format"] == "bincue-split"), None)
        holder = (
            f"{held['firstTrackPregap']['file']} holds it."
            if held is not None
            else "No copy written here holds it; convert the source with --format bincue-split to make one that does."
        )
        for entry in outputs:
            if entry["format"] != "bincue-split":
                entry["notes"].append(
                    pregap.other_format_note(disc.first_track_pregap.path.name, disc.first_track_pregap.sectors, holder)
                )
    if disc.pregap_read is not None:
        held = next((o for o in outputs if o["format"] == "bincue-split"), None)
        holder = (
            f"{held['firstTrackPregapRead']['file']} holds it."
            if held is not None
            else "No copy written here holds it; convert the source with --format bincue-split to make one that does."
        )
        for entry in outputs:
            if entry["format"] != "bincue-split":
                entry["notes"].append(pregapread.other_format_note(holder))
    redump_report = None
    if dat is not None:
        redump_report = _redump(dat, root, outputs, unavailable, disc)
        log(f"redump: {redump.summary(redump_report)}")
        if nearest := redump.candidates_summary(redump_report):
            log(f"redump: {nearest}")
    manifest = {
        "manifest": MANIFEST_VERSION,
        "notice": f"A personal archival copy of a disc you own. Never share it. See {NOTICE_FILENAME}.",
        "tool": {"name": "dinorefurb-disc-archiver", "version": package_version()},
        "created": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        "name": name,
        "source": source,
        "profile": {
            "title": profile.title,
            "file": str(profile.source) if profile.source else None,
            "checks": [c.as_json() for c in checks],
        },
        "disc": reference,
        "outputs": outputs,
        "unavailable": unavailable,
        "redump": redump_report,
    }
    (root / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


# The formats that can hold the subchannel read from the disc.
SUBCHANNEL_HOLDERS = ("bincue-split", "ccd")


def _subchannel_holders(written: list[str], name: str) -> str:
    """Which of the copies written hold the subchannel read from the disc, for the note of a copy that does not."""
    holders = [f"{identifier}/{name}{subchannel.SUB_SUFFIX}" for identifier in SUBCHANNEL_HOLDERS if identifier in written]
    if not holders:
        return "No copy written here holds it; convert the source with --format bincue-split or ccd to make one that does."
    return f"{' and '.join(holders)} {'hold' if len(holders) > 1 else 'holds'} it."


def _subchannel_record(output: Output, root: Path) -> dict[str, object] | None:
    """The output's ``subchannel``: its ``.sub`` file and where its entries come from, or None
    for a ``bincue-split`` copy without one."""
    if output.subchannel is None:
        return None
    return {"file": output.subchannel["file"].relative_to(root).as_posix(), **{k: v for k, v in output.subchannel.items() if k != "file"}}


def _pregap_record(output: Output, root: Path) -> dict[str, object] | None:
    """The output's ``firstTrackPregap``: its ``(Track 0).bin`` and what it holds, or None for a
    ``bincue-split`` copy of a source without one."""
    if output.pregap is None:
        return None
    path = output.pregap["file"]
    assert isinstance(path, Path)
    return {"file": path.relative_to(root).as_posix(), **{k: v for k, v in output.pregap.items() if k != "file"}}


def _pregap_read_record(output: Output, disc: Disc, root: Path) -> dict[str, object] | None:
    """The output's ``firstTrackPregapRead``: its ``.pregap.json`` and the record in it, or None
    for a ``bincue-split`` copy of a source that does not say what the drive found."""
    if output.pregap_read is None or disc.pregap_read is None:
        return None
    return {"file": output.pregap_read.relative_to(root).as_posix(), **disc.pregap_read.content()}


def _dpm_holders(disc: Disc, wanted: list[str], name: str) -> str:
    """Which of the copies asked for hold the disc's DPM data, for the note of a copy that does not."""
    if len(disc.sessions) != 1:
        return "No copy holds it, since the mds copy holds one session and the disc has several."
    holders = [
        *(["the mds copy"] if "mds" in wanted else []),
        *([f"bincue-split/{name}.mds, the descriptor of the bincue-split copy,"] if "bincue-split" in wanted else []),
    ]
    if not holders:
        return "No copy written here holds it; convert the source with --format mds or bincue-split to make one that does."
    sentence = f"{' and '.join(holders)} {'hold' if len(holders) > 1 else 'holds'} it."
    # A sentence that opens with a path keeps the path's case.
    return sentence[0].upper() + sentence[1:] if sentence.startswith("the ") else sentence


def _redump(dat: redump.Dat, root: Path, outputs: list[dict], unavailable: list[dict], disc: Disc) -> dict[str, object]:  # type: ignore[type-arg]
    split = next((o for o in outputs if o["format"] == "bincue-split"), None)
    if split is None:
        reason = next((u["reason"] for u in unavailable if u["format"] == "bincue-split"), "it was not written")
        return redump.not_compared(dat, f"bincue-split, the layout Redump lists, could not be written: {reason}")
    # The descriptor written beside the cue sheet of a disc with DPM data, the subchannel file and
    # the first track's pregap file and record are no track files.
    lead = split.get("firstTrackPregap")
    companion = lead["file"] if lead else None
    sheet, *tracks = (
        f
        for f in split["files"]
        if not str(f["path"]).lower().endswith((".mds", subchannel.SUB_SUFFIX, pregapread.SUFFIX)) and f["path"] != companion
    )
    report = redump.compare(dat, sheet, (root / sheet["path"]).read_bytes(), tracks, disc.track_kinds)
    held = next((f for f in split["files"] if f["path"] == companion), None)
    report["firstTrackPregap"] = None if held is None else {"path": held["path"], "size": held["size"], "sectors": lead["sectors"]}
    return report


def redump_check(dat: redump.Dat, sheet: Path, disc: Disc) -> dict[str, object]:
    """Compare a cue sheet and the track files it names with ``dat``, for ``check``.

    Raises :class:`DiscError` unless the sheet has Redump's split layout: each track in a BINARY
    file of its own holding raw sectors from its first stored sector, pregap included. Another
    layout's files could never match the DAT's, and comparing them would report the disc as not
    listed or mismatched.

    The first track's pregap file beside the sheet (see ``pregap``), which no DAT lists, is not
    compared: the report's ``firstTrackPregap`` gives its ``path``, ``size`` and ``sectors``, and
    is None without one.
    """
    sources = list(dict.fromkeys(t.source for t in disc.tracks))
    split = len(sources) == len(disc.tracks) and all(
        t.storage == "raw" and t.source_offset == 0 and (t.pregap_stored or not t.pregap) for t in disc.tracks
    )
    if not split:
        raise DiscError(
            f"--dat compares a split BIN/CUE copy (one BINARY file of raw sectors per track, pregaps "
            f"included), and {sheet.name} has another layout; convert the copy to bincue-split first"
        )
    report = redump.compare(
        dat, file_hashes(sheet, sheet.parent), sheet.read_bytes(), [file_hashes(s, s.parent) for s in sources], disc.track_kinds
    )
    lead = disc.first_track_pregap
    report["firstTrackPregap"] = None if lead is None else {"path": lead.path.name, "size": lead.size, "sectors": lead.sectors}
    return report


def manifest_ok(manifest: dict[str, object]) -> bool:
    """Whether every profile check matched, no written format differs from the source, the Redump
    comparison, when one was made, is not ``mismatched``, and the dump's data errors, when it had
    any, left every file intact (see ``dataerrors.FAILED_OUTCOMES``)."""
    checks = manifest["profile"]["checks"]  # type: ignore[index]
    outputs = manifest["outputs"]
    report = manifest.get("redump")
    return (
        all(c["matched"] for c in checks)  # type: ignore[union-attr]
        and all(o["verification"]["status"] != "mismatched" for o in outputs)  # type: ignore[union-attr, index]
        and (report is None or report["status"] != "mismatched")  # type: ignore[index]
        and _data_errors_ok(manifest)
    )


def _data_errors_ok(manifest: dict[str, object]) -> bool:
    source = manifest.get("source")
    record = source.get("dataErrors") if isinstance(source, dict) else None
    return not isinstance(record, dict) or record.get("outcome") not in dataerrors.FAILED_OUTCOMES


MAXIMUM_MANIFEST_BYTES = 16 * 1024 * 1024
# The audio statuses that identify a track as the manifest's.
IDENTIFIED = ("matched", "matched-shifted")


def load_manifest(path: Path) -> dict[str, object]:
    """Read a ``rip-manifest.json`` and return it, after checking its version and ``disc``."""
    try:
        size = path.stat().st_size
        if size > MAXIMUM_MANIFEST_BYTES:
            raise DiscError(f"{path} is {size} bytes; a manifest is at most {MAXIMUM_MANIFEST_BYTES}")
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise DiscError(f"cannot read the manifest {path}: {error}") from None
    if not isinstance(manifest, dict) or manifest.get("manifest") != MANIFEST_VERSION or not isinstance(manifest.get("disc"), dict):
        raise DiscError(f"{path} is not a version {MANIFEST_VERSION} {MANIFEST_NAME}")
    problem = _manifest_disc_problem(manifest["disc"])
    if problem:
        raise DiscError(f"{path}: {problem}")
    return manifest


def _manifest_disc_problem(disc: dict) -> str | None:  # type: ignore[type-arg]
    """What in a manifest's ``disc`` the check cannot use, or None when it holds every field the
    check reads in the shape :func:`fingerprint` writes."""
    data = disc.get("data")
    if data is not None and not (
        isinstance(data, dict)
        and isinstance(data.get("sha256"), str)
        and isinstance(data.get("emptyForm2Sectors"), list)
        and isinstance(data.get("emptyMode2Sectors", []), list)
        and isinstance(data.get("nonDataSectors"), list)
    ):
        return "disc.data is neither null nor a data track's hashes"
    tracks = disc.get("tracks")
    if not isinstance(tracks, list) or not all(isinstance(t, dict) and isinstance(t.get("mode"), str) for t in tracks):
        return "disc.tracks is not a list of tracks with a mode"
    audio = disc.get("audio")
    if not isinstance(audio, list):
        return "disc.audio is not a list"
    for entry in audio:
        if not (
            isinstance(entry, dict)
            and type(entry.get("track")) is int
            and type(entry.get("sectors")) is int
            and isinstance(entry.get("sha256"), str)
        ):
            return "an entry of disc.audio lacks its track number, sectors or sha256"
        number = entry["track"]
        ranges = entry.get("unreadSamples", [])
        if not isinstance(ranges, list) or not all(
            isinstance(r, list) and len(r) == 2 and all(type(v) is int for v in r) and r[0] < r[1] for r in ranges
        ):
            return f"disc.audio track {number}: unreadSamples is not a list of [first, stop) sample ranges"
        recorded = entry.get("fingerprint")
        if recorded is not None:
            try:
                cdda.check_fingerprint(recorded)
            except DiscError as error:
                return str(error)
            if recorded["track"] != number or recorded["samples"] != entry["sectors"] * cdda.SAMPLES_PER_SECTOR:
                return f"disc.audio track {number}: the fingerprint is of another track, or of another length"
        problem = entry.get("fingerprintProblem")
        if problem is not None and not (
            isinstance(problem, dict) and isinstance(problem.get("reason"), str) and isinstance(problem.get("detail"), str)
        ):
            return f"disc.audio track {number}: fingerprintProblem is neither null nor a reason and detail"
    return None


def check_against_manifest(disc: Disc, found: dict, manifest: dict, *, pregap_held: bool = True) -> dict[str, object]:  # type: ignore[type-arg]
    """Compare a copy, and its fingerprint ``found``, with the disc a manifest records.

    The data track must match exactly. Each audio track of the manifest gets a ``status``:

    - ``matched``: every sample from INDEX 01 to the next track's INDEX 00 equals the manifest's,
      and the manifest lists none of them as unread;
    - ``matched-shifted``: the track's fingerprint matched at exactly one shift, given in
      ``shift`` (0 when the samples sit where they did but the track's ends differ or were not
      read); the samples within the tolerance of each end were not compared;
    - ``ambiguous``: the anchor matched at several shifts, or the manifest could record no anchor
      because the audio repeats around every place tried, and the samples differ;
    - ``out-of-range``: the anchor matched at no shift within the tolerance;
    - ``mismatched``: the central samples differ at the shift the anchor gave;
    - ``wrong-length``, ``unreadable`` (samples the check needs lie past the image or are not held
      as raw samples), ``missing`` (the copy holds no such audio track), or ``not-fingerprinted``
      (the samples differ, or equal the manifest's only with samples it lists as unread, and the
      manifest has no fingerprint for the track, for the reason ``detail`` gives).

    ``identified`` is true when the data track matched, the copy's tracks are the manifest's, and
    every audio track is ``matched`` or ``matched-shifted``.

    ``firstTrackPregap`` compares the first track's pregap file beside the copy's cue sheet with the
    one the manifest's ``bincue-split`` copy holds (see :func:`pregap_against_manifest`).
    ``firstTrackPregapRead`` compares what the two say the drive found there (see
    :func:`pregap_read_against_manifest`). ``pregap_held`` is false when the copy is not a cue
    sheet, so has no place for such files. Neither decides ``identified``: the area before sector 0
    is no part of the disc's fingerprint.
    """
    reference = manifest["disc"]
    differences: list[str] = []
    data = None
    if reference.get("data") is not None:
        result = Verification()
        raw = bool(disc.data_tracks) and disc.first_data_track().storage == "raw"
        _compare(reference, found, result, layout=False, audio=False, form2=raw)
        data = result.as_json()
    if [t["mode"] == "AUDIO" for t in reference["tracks"]] != [t["mode"] == "AUDIO" for t in found["tracks"]]:
        differences.append("the copy's tracks are not the manifest's: the number of tracks, or which of them are audio, differs")
    found_audio = {a["track"]: a for a in found["audio"]}
    audio = []
    for entry in reference["audio"]:
        number = entry["track"]
        mine = found_audio.get(number)
        samples = entry["sectors"] * cdda.SAMPLES_PER_SECTOR
        unread = [r for r in entry.get("unreadSamples", []) if r[1] > 0 and r[0] < samples]
        unread_text = ", ".join(f"{a} to {b}" for a, b in unread)
        item: dict[str, object] = {"track": number}
        if mine is None:
            item.update(status="missing", detail="the copy holds no audio track with this number")
        elif mine["sha256"] == entry["sha256"] and not unread:
            item.update(status="matched", shift=0, detail="every sample equals the manifest's")
        elif entry.get("fingerprint") is not None:
            expected = cdda.check_fingerprint(entry["fingerprint"])
            verified = cdda.verify(disc, disc.tracks[number - 1], expected)
            item.update(status=verified.status, shifts=list(verified.shifts), detail=verified.detail)
            if verified.status == "matched":
                item.update(
                    status="matched-shifted",
                    shift=verified.shift,
                    detail=f"matched at a shift of {verified.shift} samples; the {expected['toleranceSamples']} samples "
                    "at each end of the track were not compared",
                )
            if unread:
                item["detail"] = f"{item['detail']}; the manifest's samples {unread_text} were not read from the disc"
        elif mine["sha256"] == entry["sha256"]:
            # Equal samples that include the manifest's zero fill: the fill is not disc content.
            problem = entry.get("fingerprintProblem") or {"detail": "the manifest records no fingerprint for this track"}
            item.update(
                status="not-fingerprinted",
                detail=f"every sample equals the manifest's, but its samples {unread_text} were not read from the disc, "
                f"and it has no fingerprint for the track: {problem['detail']}",
            )
        else:
            problem = entry.get("fingerprintProblem") or {"reason": "absent", "detail": "the manifest records no fingerprint for this track"}
            item.update(
                status="ambiguous" if problem["reason"] == "ambiguous" else "not-fingerprinted",
                detail=f"the samples differ from the manifest's, which has no fingerprint for the track: {problem['detail']}",
            )
        audio.append(item)
    identified = (
        not differences
        and (data is None or data["status"] in ("matched", "partial"))
        and all(a["status"] in IDENTIFIED for a in audio)
    )
    return {
        "identified": identified,
        "differences": differences,
        "data": data,
        "audio": audio,
        "firstTrackPregap": pregap_against_manifest(disc, manifest, pregap_held),
        "firstTrackPregapRead": pregap_read_against_manifest(disc, manifest, pregap_held),
    }


def pregap_against_manifest(disc: Disc, manifest: dict, held: bool = True) -> dict[str, object] | None:  # type: ignore[type-arg]
    """Compare the copy's first track's pregap file with the one the manifest's ``bincue-split``
    copy records, by size and SHA-256. The ``status`` is ``matched``, ``differs``, ``missing`` (the
    manifest records one and the copy has none), ``notHeld`` (the manifest records one and the copy
    has no place for it: ``held`` is false, since only a cue sheet has the file beside it) or
    ``notInManifest`` (the copy has one and the manifest records none); the result is None when
    neither has one."""
    recorded = None
    for output in manifest.get("outputs") or []:
        lead = output.get("firstTrackPregap") if isinstance(output, dict) and output.get("format") == "bincue-split" else None
        if isinstance(lead, dict):
            recorded = next((f for f in output.get("files") or [] if isinstance(f, dict) and f.get("path") == lead.get("file")), None)
    mine = disc.first_track_pregap
    if recorded is None and mine is None:
        return None
    if mine is None:
        return {"status": "missing" if held else "notHeld", "manifestFile": recorded["path"]}  # type: ignore[index]
    if recorded is None:
        return {"status": "notInManifest", "file": mine.path.name}
    same = recorded.get("size") == mine.size and recorded.get("sha256") == mine.sha256()
    return {"status": "matched" if same else "differs", "file": mine.path.name, "manifestFile": recorded["path"]}


def pregap_read_against_manifest(disc: Disc, manifest: dict, held: bool = True) -> dict[str, object] | None:  # type: ignore[type-arg]
    """Compare what the copy says the drive found in the first track's pregap with the record of
    the manifest's ``bincue-split`` copy. The result is as :func:`pregap_against_manifest` gives
    it, with the ``file`` the copy's record was read from."""
    recorded = None
    for output in manifest.get("outputs") or []:
        found = output.get("firstTrackPregapRead") if isinstance(output, dict) and output.get("format") == "bincue-split" else None
        if isinstance(found, dict):
            recorded = found
    mine = disc.pregap_read
    if mine is None:
        return None if recorded is None else {"status": "missing" if held else "notHeld", "manifestFile": recorded.get("file")}
    if recorded is None:
        return {"status": "notInManifest", "file": mine.origin}
    same = all(recorded.get(k) == v for k, v in mine.content().items())
    return {"status": "matched" if same else "differs", "file": mine.origin, "manifestFile": recorded.get("file")}


def archive(
    *,
    output: Path,
    profile: Profile,
    log: Log,
    formats: Iterable[str] | None = None,
    name: str | None = None,
    drive: str | None = None,
    backend: str = "auto",
    backend_args: Iterable[str] = (),
    image: Path | None = None,
    allow_download: bool = True,
    read_offset: int | None = None,
    dat: Path | None = None,
    dpm: str = "auto",
    dpm_settings: dpmmeasure.Settings | None = None,
    qseek_mode: str = "auto",
    qseek_repeats: int = qseek.DEFAULT_REPEATS,
    subchannel_retries: int = 0,
    subchannel_from: Sequence[Path] = (),
) -> dict[str, object]:
    """Copy a disc from ``drive``, or take the ``image`` already made, and write ``formats``.

    A drive's dump stays in ``output/archival`` as the backend wrote it. ``formats`` of None
    writes the profile's recommendation. ``formats`` may also name the presets ``all``,
    ``recommended`` and ``reference`` among the format ids (see ``profile.resolve_formats``); a
    drive copied for ``reference`` is read with redumper only (see :func:`reference_backend`).
    ``allow_download`` lets a missing redumper be downloaded (see ``backends.choose_backend``).
    ``dat`` is a Redump DAT file to compare the ``bincue-split`` copy with; it is read before the
    disc. Returns the manifest.

    ``read_offset`` is the drive's read offset in samples, for the ``cdrdao`` backend only: the
    dump's audio is corrected by it into ``output/archival/offset-corrected`` (see
    ``cdda.correct_read_offset``), and the formats are written from that copy. redumper corrects
    the offset itself, so any other backend refuses it. The manifest's ``source`` records
    ``readOffsetCorrected`` and ``readOffset``, the offset applied. For redumper both come from
    its log (see ``backends.redumper_read_offset``): false when redumper did not know the drive's
    offset, null when the log does not say. cdrdao is corrected when given ``read_offset`` and
    uncorrected without it. Both are null for an image or the data track copy, which reads no audio.
    ``driveConfiguration`` is the drive configuration redumper read with, from its log (see
    ``backends.redumper_drive``), and null for any other source. ``dataErrors`` says what
    redumper's data errors affect when it stopped on them and the archiver wrote the image anyway
    (see ``backends.Dump``), and is null when the dump had none. ``discAnalysis`` is what
    redumper's steps after the dump found on the disc, from its log (see
    ``backends.redumper_disc_analysis``), and null for any other source.

    ``dpm`` decides whether a drive's disc gets a DPM measurement after the dump (see
    :func:`measure_dpm`): ``auto`` when redumper's analysis calls for one, ``always`` or ``never``.
    ``dpm_settings`` are the measurement's speed, resolution and passes. ``source.dpm`` records it.

    ``qseek_mode`` decides whether a drive's disc whose subchannel holds zones of Q frames that give
    other sectors' addresses gets its reads there timed after the dump (see :func:`measure_qseek`):
    ``auto`` or ``never``. ``qseek_repeats`` is how many times the pattern is read. ``source.qSeek``
    records it.

    ``source.firstTrackPregap`` is the first track's pregap file beside the dump's cue sheet (see
    ``pregap.PregapFile.record``), which the ``bincue-split`` copy carries, and null when there is
    none. A drive's dump takes it only from redumper, which writes it, and only when this run
    wrote it: redumper writes none when the drive reads nothing before sector 0, so a file it left
    unchanged is an earlier dump's.

    ``source.firstTrackPregapRead`` is what the drive found in that pregap, sector by sector (see
    ``pregapread.source_record``), and null when the source has nothing that says it.

    ``subchannel_retries``, for a drive copied with redumper, has redumper read again, up to that
    many times, the sectors whose subchannel Q failed its CRC (see
    ``backends.refine_subchannel``); 0 does not. ``source.subchannelRefine`` records it, and is
    null otherwise.

    ``subchannel_from`` gives the cue sheets of other dumps of the image's disc: the copies then
    carry one subchannel merged from the image's and theirs (see :func:`merge_subchannel`), and
    ``source.subchannel`` records it with ``status`` ``merged``. It is for an ``image`` only.
    """
    from . import backends

    if (drive is None) == (image is None):
        raise DiscError("give either a drive or an image")
    if subchannel_from and image is None:
        raise DiscError("a subchannel is merged from dumps made before; convert the dump with the others given")
    if subchannel_retries and drive is None:
        raise DiscError("the subchannel is read again while the disc is copied, so it needs a drive")
    backends.check_subchannel_retries(subchannel_retries)
    if dpm not in DPM_MODES:
        raise DiscError(f"--dpm is one of {', '.join(DPM_MODES)}, not {dpm!r}")
    settings = dpm_settings or dpmmeasure.Settings()
    settings.check()
    if qseek_mode not in QSEEK_MODES:
        raise DiscError(f"--qseek is one of {', '.join(QSEEK_MODES)}, not {qseek_mode!r}")
    qseek.check_repeats(qseek_repeats)
    if read_offset is not None and (drive is None or backend != "cdrdao"):
        raise DiscError(
            "a read offset is only corrected for the cdrdao backend; redumper corrects the drive's offset itself, "
            "so choose --backend cdrdao to give one"
        )
    if read_offset is not None:
        # Checked before the disc is read, so a wrong value does not cost a whole dump.
        cdda.check_read_offset(read_offset)
    # Read once: the preset check below and resolve_formats both walk it, and a generator walks only once.
    formats = None if formats is None else list(formats)
    reference = formats is not None and REFERENCE in formats
    if reference and drive is not None:
        backend = reference_backend(backend)
    loaded = redump.load_dat(dat) if dat is not None else None
    unread: dict[int, list[list[int]]] = {}
    if drive is not None:
        try:
            chosen = backends.choose_backend(backend, log, allow_download)
        except backends.RedumperUnavailable as error:
            if not reference:
                raise
            raise DiscError(
                f"{error.reason}. Install it from {backends.REDUMPER_HOME}. A reference copy is made only with redumper: "
                "leave out the reference format to copy with another backend"
            ) from None
        name = check_name(name or "disc")
        if subchannel_retries and chosen.id != "redumper":
            raise DiscError(f"only redumper reads the subchannel again, and the disc would be copied with {chosen.title}")
        # redumper writes the first track's pregap file only when the drive reads data before
        # sector 0, so a rerun into the folders of an earlier dump (redumper's --overwrite) leaves
        # that dump's file in place when it writes none. What is there now tells such a file apart.
        earlier_pregap = pregap.stamps(output / "archival" / f"{name}.cue")
        log(f"Copying the disc in {drive} with {chosen.title}")
        ripped = backends.rip(chosen, drive, output / "archival", name, log, list(backend_args))
        dump = ripped.path
        corrected: bool | None = None
        applied = read_offset
        configuration: dict[str, object] | None = None
        analysis: dict[str, object] | None = None
        if chosen.id == "redumper":
            redumper_log = dump.parent / f"{name}.log"
            text = redumper_log.read_text(encoding="utf-8", errors="replace") if redumper_log.is_file() else ""
            corrected, applied = backends.redumper_read_offset(text, list(backend_args))
            configuration = backends.redumper_drive(text, list(backend_args))
            analysis = backends.redumper_disc_analysis(text)
            _log_disc_analysis(log, analysis)
            if configuration is not None and configuration["sectorOrderSource"] == "auto-detected":
                # Detection also runs for drives the database lists with the generic drive type.
                who = "redumper" if configuration["inRedumperDatabase"] else "redumper does not list this drive and"
                log(f"{who} detected its sector order: {configuration['sectorOrder']}.")
            if corrected is None:
                log(f"{redumper_log.name} does not say which read offset redumper used, so the manifest leaves it unknown.")
            elif not corrected:
                log(
                    "redumper does not know this drive's read offset and read with offset 0: the audio is uncorrected. "
                    "Dump again with --backend-arg=--drive-read-offset=<offset> to correct it."
                )
        elif chosen.id == "cdrdao" and read_offset is not None:
            dump, unread = cdda.correct_read_offset(dump, read_offset, output / "archival" / "offset-corrected", log)
            write_notice(dump.parent)
            corrected = True
        elif chosen.id == "cdrdao":
            corrected = False
            log(
                "cdrdao does not correct the drive's read offset: the audio is uncorrected, and its hashes differ from a "
                "corrected dump's by the drive's offset. Give --read-offset with the drive's offset to correct it."
            )
        refine = None
        if subchannel_retries:
            # After the log was read above: the refine and split runs append to it.
            refine = backends.refine_subchannel(
                drive, dump.parent, name, log, list(backend_args), subchannel_retries, ripped.data_errors
            )
        # A measurement left by an earlier copy into these folders is not this disc's, and a cue
        # sheet opened below, or converted later, would take it.
        for stale in {sidecar_path(ripped.path), sidecar_path(dump), qseek.sidecar_path(ripped.path), qseek.sidecar_path(dump)}:
            stale.unlink(missing_ok=True)
        # Only redumper reads the subchannel, into a .subcode. Any other subchannel file beside the
        # dump was left by an earlier copy into these folders, maybe of another disc, so it is not
        # read. It may be that copy's master, so it is not deleted.
        subchannel_suffixes: tuple[str, ...] = (subchannel.REDUMPER_SUFFIX,) if chosen.id == "redumper" else ()
        for sheet in sorted({p for p in (ripped.path, dump) if p.suffix.lower() == ".cue"}):
            for left in subchannel.candidates(sheet):
                if left.suffix not in subchannel_suffixes:
                    log(
                        f"subchannel: {left.name} beside the dump was not written by {chosen.title}, so it is not read. Move "
                        f"it out of {left.parent}: a later convert or check of {sheet.name} could take it as this disc's."
                    )
        # Only redumper writes the first track's pregap file. One beside another backend's dump, or
        # one beside redumper's that this run left unchanged, was left by an earlier copy into these
        # folders, maybe of another disc, so it is not read, nor deleted.
        pregap_file = chosen.id == "redumper"
        pregap_ignore = pregap.unchanged(earlier_pregap) if pregap_file else []
        for left in pregap_ignore:
            log(
                f"pregap: {left.name} beside the dump was not written by this run of {chosen.title}, so it is not read. "
                f"Move it out of {left.parent}: a later convert or check of {name}.cue could take it as this disc's."
            )
        if not pregap_file:
            for sheet in sorted({p for p in (ripped.path, dump) if p.suffix.lower() == ".cue"}):
                for left in pregap.candidates(sheet):
                    if left.is_file():
                        log(
                            f"pregap: {left.name} beside the dump was not written by {chosen.title}, so it is not read. Move "
                            f"it out of {left.parent}: a later convert or check of {sheet.name} could take it as this disc's."
                        )
        source: dict[str, object] = {
            "kind": "drive",
            "drive": drive,
            "backend": chosen.id,
            "dump": dump.relative_to(output).as_posix(),
            "readOffsetCorrected": corrected,
            "readOffset": applied,
            "driveConfiguration": configuration,
            "dataErrors": ripped.data_errors,
            "discAnalysis": analysis,
            "dpm": None,
            "subchannel": None,
            "subchannelRefine": refine,
            "firstTrackPregap": None,
            "firstTrackPregapRead": None,
            "qSeek": None,
        }
    else:
        assert image is not None
        dump = image
        subchannel_suffixes = tuple(subchannel.LAYOUTS)
        pregap_file = True
        pregap_ignore = []
        name = check_name(name or image.stem)
        source = {
            "kind": "image",
            "file": image.name,
            "readOffsetCorrected": None,
            "readOffset": None,
            "driveConfiguration": None,
            "dataErrors": None,
            "discAnalysis": None,
            "dpm": None,
            "subchannel": None,
            "subchannelRefine": None,
            "firstTrackPregap": None,
            "firstTrackPregapRead": None,
            "qSeek": None,
        }
    with (
        open_source(
            dump, output, log, subchannel_suffixes=subchannel_suffixes, pregap_file=pregap_file, pregap_ignore=pregap_ignore
        ) as disc,
        tempfile.TemporaryDirectory(prefix="subchannel-") as merging,
    ):
        if subchannel_from:
            merge_subchannel(disc, dump, subchannel_from, Path(merging), log)
        if drive is not None and pregap_file:
            attach_pregap_read(disc, dump, log, dumped=True)
        source["subchannel"] = disc.subchannel_report
        _log_subchannel(disc, log)
        if disc.first_track_pregap is not None:
            source["firstTrackPregap"] = disc.first_track_pregap.record()
            log(
                f"pregap: {disc.first_track_pregap.path.name} holds {disc.first_track_pregap.sectors} sectors of the first "
                "track's pregap before sector 0; a bincue-split copy carries it."
            )
        found = pregapread.source_record(disc.pregap_read, disc.pregap_read_problem, source["discAnalysis"])
        source["firstTrackPregapRead"] = found
        if disc.pregap_read is not None:
            log(f"pregap: {disc.pregap_read.origin} says what the drive found before sector 0: {disc.pregap_read.describe()}.")
        elif disc.pregap_read_problem is not None:
            log(f"pregap: what the drive found before sector 0 is not known: {disc.pregap_read_problem}.")
        if found is not None and found["safeDisc"] is not None:
            log(f"pregap: {found['safeDisc']}")
        raw = all(t.storage != "cooked" for t in disc.tracks)
        wanted = list(resolve_formats(formats if formats is not None else [RECOMMENDED], profile, disc.layout, raw))
        if drive is not None:
            source["dpm"] = measure_dpm(drive, disc, dump, output, dpm, settings, source["discAnalysis"], log)  # type: ignore[arg-type]
            if disc.dpm is not None and len(disc.sessions) > 1:
                log(
                    "DPM: the mds copy and the bincue-split descriptor hold one session, and the disc has several, "
                    f"so only the measurement beside {source['dump']} keeps the DPM data."
                )
            elif disc.dpm is not None and loaded is None and "mds" not in wanted and "bincue-split" not in wanted:
                # A DAT has bincue-split written too (see derive), and its descriptor holds the DPM data.
                log(
                    "DPM: neither an mds copy nor a bincue-split copy was asked for, and no other format holds DPM data. "
                    f"Convert {source['dump']} with --format mds to make a copy that holds it."
                )
            source["qSeek"] = measure_qseek(drive, disc, dump, output, qseek_mode, qseek_repeats, log)
        else:
            sidecar = sidecar_path(dump)
            measurement = read_sidecar_record(sidecar) if dump.suffix.lower() == ".cue" and sidecar.is_file() else None
            if disc.dpm is not None:
                source["dpm"] = {
                    "status": "fromSource",
                    "startSector": disc.dpm.start,
                    "resolution": disc.dpm.resolution,
                    "entries": len(disc.dpm.angles),
                }
                if measurement is not None:
                    source["dpm"]["measurement"] = measurement  # type: ignore[index]
            elif measurement is not None:
                source["dpm"] = {"status": "notInSource", "measurement": measurement}
                log(
                    f"DPM: {sidecar.name} records a measurement that is {measurement.get('status')} and "
                    "holds no DPM data, so the copies lack the data the protection checks."
                )
            timing = qseek.sidecar_path(dump)
            if dump.suffix.lower() == ".cue" and timing.is_file():
                source["qSeek"] = _qseek_beside(timing, log)
        return derive(disc, output, name, wanted, profile, log, source, unread, loaded)


def _dump_identity(disc: Disc) -> tuple[list[object], str]:
    """What two dumps of one disc share: the catalog number and each track's number, session,
    mode, flags, start, pregap, length and whether its pregap is stored, and the SHA-256 of every
    track's raw sectors in order, the stored pregaps included (what a ``bincue-split`` copy holds)."""
    layout: list[object] = [disc.catalog]
    digest = hashlib.sha256()
    for track in disc.tracks:
        layout.append((track.number, track.session, track.mode, track.flags, track.start, track.pregap, track.length, track.pregap_writable))
        for chunk in track.iter_raw(-track.pregap if track.pregap_writable else 0, track.length):
            digest.update(chunk)
    return layout, digest.hexdigest()


def merge_subchannel(disc: Disc, sheet: Path, others: Sequence[Path], work: Path, log: Log) -> None:
    """Give ``disc``, read from the cue sheet ``sheet``, one subchannel merged from the subchannel
    file beside ``sheet`` and those beside the cue sheets ``others``, dumps of the same disc.

    The merge (see ``subchannel.merge``) is written under ``work``, and ``disc.subchannel_file``
    and ``disc.subchannel_report`` then name it. No dump's file is changed. The dumps must hold the
    same disc read alike: the same catalog number and tracks, and the same bytes in every track's
    sectors (see :func:`_dump_identity`). Q frames place a dump's sectors, but the subchannel of
    another disc whose tracks cover the same sectors passes that check, while one of another
    disc, or of a misread of this one, fails this one. Equal sectors cannot tell two pressings with
    the same data apart; their Q frames can differ where a protection mastered them, and a merge
    refuses such frames when both have a good CRC.

    The report keeps the base file's ``file``, ``layout``, ``firstSector`` and ``sectors``, has
    ``status`` ``merged``, ``tracks`` counting the merged Qs, and ``merge``: ``dataSha256`` (the
    tracks' SHA-256 the dumps share), ``dumps`` (each dump's ``cueSheet`` as given, its subchannel
    ``file`` and ``layout``, ``taken``, the sectors from 0 to the last lead-out whose entry came
    from it, and its own ``tracks``), ``unconfirmed`` and ``failingAlike`` (see ``subchannel.Merged``).

    :raises SubchannelMergeRefused: a dump is not a cue sheet, is given twice, has no accepted
        subchannel file beside it, or holds another disc or other sectors, or the merge found Q
        frames that conflict.
    """
    refuse = subchannel.SubchannelMergeRefused
    if sheet.suffix.lower() != ".cue":
        raise refuse(f"a subchannel is merged from dumps' cue sheets, and {sheet.name} is not one")
    if disc.subchannel_file is None or disc.subchannel_report is None:
        why = f": {disc.subchannel_report['reason']}" if disc.subchannel_report else ""
        raise refuse(f"no subchannel file read from the disc was taken beside {sheet.name}{why}")
    base = disc.subchannel_report
    layout, digest = _dump_identity(disc)
    files, sheets, seen = [disc.subchannel_file], [sheet], {sheet.resolve()}
    for other in others:
        if other.suffix.lower() != ".cue":
            raise refuse(f"a subchannel is merged from dumps' cue sheets, and {other} is not one")
        if other.resolve() in seen:
            raise refuse(f"{other} is given twice: merge the subchannel of different dumps")
        seen.add(other.resolve())
        with open_source(other, work, log, pregap_file=False) as copy:
            found = copy.subchannel_file
            if found is None:
                why = f": {copy.subchannel_report['reason']}" if copy.subchannel_report else ""
                raise refuse(f"no subchannel file read from the disc was taken beside {other}{why}")
            other_layout, other_digest = _dump_identity(copy)
        if other_layout != layout:
            raise refuse(f"the tracks of {other} are not those of {sheet.name}, so it is a dump of another disc")
        if other_digest != digest:
            raise refuse(
                f"the sectors of {other} differ from those of {sheet.name} (track SHA-256 {other_digest}, not {digest}), "
                "so it is a dump of another disc or a read with other data"
            )
        files.append(found)
        sheets.append(other)
    log(f"subchannel: merging the subchannel of {len(files)} dumps of the disc, whose tracks' sectors are equal")
    merged = subchannel.merge(files, disc, work / f"{sheet.stem}.merged{subchannel.SUB_SUFFIX}")
    disc.subchannel_file = merged.file
    dumps = [
        {
            "cueSheet": path.as_posix(),
            "file": file.path.name,
            "layout": file.layout,
            "taken": taken,
            "tracks": [t.as_json() for t in file.tracks],
        }
        for path, file, taken in zip(sheets, files, merged.taken, strict=True)
    ]
    disc.subchannel_report = {
        **{key: base[key] for key in ("file", "layout", "firstSector", "sectors")},
        "status": "merged",
        "tracks": [t.as_json() for t in merged.file.tracks],
        "merge": {"dataSha256": digest, "dumps": dumps, "unconfirmed": merged.unconfirmed, "failingAlike": merged.failing_alike},
        **({"otherRefused": base["otherRefused"]} if "otherRefused" in base else {}),
    }
    before = ", ".join(str(sum(t.crc_failing for t in f.tracks)) for f in files)
    after = sum(t.crc_failing for t in merged.file.tracks)
    log(
        f"subchannel: the Q frames failing their CRC in the tracks were {before} in the dumps, and {after} once merged; "
        f"{sum(merged.taken[1:])} sectors came from the other dumps."
    )
    if merged.failing_alike:
        log(
            f"subchannel: {merged.failing_alike} of them fail with the same bytes in every dump, as a mark pressed on the "
            "disc does; a misread rarely gives the same bytes twice."
        )
    if merged.unconfirmed:
        log(
            f"subchannel: {merged.unconfirmed} of them have a good Q in one other dump that gives no address of its own "
            "sector, which no second dump confirms, so it was not taken."
        )


def _log_subchannel(disc: Disc, log: Log) -> None:
    """Say which subchannel file the copies carry, and which tracks have Qs that give another
    sector's address."""
    found = disc.subchannel_file
    if found is None:
        return
    log(f"subchannel: {found.name} holds the subchannel read from the disc; a bincue-split or ccd copy carries it.")
    for track in found.tracks:
        if track.elsewhere:
            log(
                f"subchannel: {track.elsewhere} sectors of track {track.track} have a Q that gives another sector's "
                "address. Some protections master them so, and some drives return them out of step with the data; "
                "the copies keep them as read."
            )


DPM_MODES = ("auto", "always", "never")


def open_dpm_drive(drive: str) -> tuple[dpmmeasure.CheckedDrive, Clock]:
    """The drive the DPM measurement times, and the clock it is timed with (see ``scsi``)."""
    from . import scsi

    return scsi.open_drive(drive), time.perf_counter_ns


# CPU use, in percent, from which a host counts as too busy to time reads. A preflight heuristic:
# the calibration and the quality checks judge the measurement itself.
DPM_LOAD_LIMIT = 50
DPM_LOAD_SECONDS = 5
# Samples taken of a busy host before giving up on it: five minutes of them.
DPM_LOAD_SAMPLES = 60


def _dpm_cpu_times(handle: dpmmeasure.Drive) -> tuple[int, int, int] | None:
    """Snapshot the Windows idle, kernel and user counters without waiting."""
    import ctypes
    from ctypes import wintypes

    from .scsi import WindowsDrive

    if not isinstance(handle, WindowsDrive):
        return None
    get_times = ctypes.WinDLL("kernel32", use_last_error=True).GetSystemTimes  # type: ignore[attr-defined]
    get_times.argtypes = [ctypes.POINTER(wintypes.FILETIME)] * 3
    get_times.restype = wintypes.BOOL
    idle, kernel, user = (wintypes.FILETIME() for _ in range(3))
    if not get_times(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        return None
    return (
        idle.dwHighDateTime << 32 | idle.dwLowDateTime,
        kernel.dwHighDateTime << 32 | kernel.dwLowDateTime,
        user.dwHighDateTime << 32 | user.dwLowDateTime,
    )


def _dpm_cpu_percent(start: tuple[int, int, int], end: tuple[int, int, int]) -> float | None:
    idle, kernel, user = (b - a for a, b in zip(start, end, strict=True))
    total = kernel + user  # Windows includes idle time in the kernel counter.
    return 100 * (total - idle) / total if total > 0 else None


def _dpm_host_load(handle: dpmmeasure.CheckedDrive) -> float | None:
    """Average system CPU use over ``DPM_LOAD_SECONDS``, or None when it cannot be sampled."""
    start = _dpm_cpu_times(handle)
    if start is None:
        return None
    time.sleep(DPM_LOAD_SECONDS)
    end = _dpm_cpu_times(handle)
    return _dpm_cpu_percent(start, end) if end is not None else None


DPM_RETRY_LOAD_LIMIT = 80
DPM_RETRY_LOAD_WINDOW = 30


def _dpm_progress_logger(handle: dpmmeasure.Drive, log: Log) -> Log:
    """Annotate existing measurement messages with CPU use since the last checkpoint."""
    previous = _dpm_cpu_times(handle)
    if previous is None:
        return log

    def report(message: str) -> None:
        nonlocal previous
        current = _dpm_cpu_times(handle)
        if current is not None and previous is not None:
            load = _dpm_cpu_percent(previous, current)
            if load is not None:
                message += f" (host CPU {load:.0f}% since previous checkpoint)"
        previous = current
        log(message)

    return report


def _dpm_load_watch(handle: dpmmeasure.Drive) -> dpmmeasure.Stop:
    """A ``stop`` for :func:`dpmmeasure.measure`: a reason once two consecutive windows of at least
    ``DPM_RETRY_LOAD_WINDOW`` seconds average ``DPM_RETRY_LOAD_LIMIT`` percent CPU use or more."""
    window_start = _dpm_cpu_times(handle)
    window_time = time.monotonic()
    busy_windows = 0

    def check() -> str | None:
        nonlocal window_start, window_time, busy_windows
        current = _dpm_cpu_times(handle)
        now = time.monotonic()
        if current is None or window_start is None:
            busy_windows = 0
        elif now - window_time < DPM_RETRY_LOAD_WINDOW:
            return None
        else:
            load = _dpm_cpu_percent(window_start, current)
            busy_windows = busy_windows + 1 if load is not None and load >= DPM_RETRY_LOAD_LIMIT else 0
        window_start, window_time = current, now
        if busy_windows < 2:
            return None
        return (
            f"host CPU averaged at least {DPM_RETRY_LOAD_LIMIT}% in two consecutive "
            f"windows of at least {DPM_RETRY_LOAD_WINDOW} seconds"
        )

    return check


def _dpm_load_gate(
    handle: dpmmeasure.CheckedDrive, settings: dpmmeasure.Settings, log: Log, always: bool = False
) -> tuple[dict[str, object] | None, str | None]:
    """Wait for the host CPU to be idle enough to time reads.

    Returns the record's ``hostLoad`` (None when the load could not be sampled) and, when the
    measurement is to be skipped, the reason. A busy host is sampled again up to
    ``DPM_LOAD_SAMPLES`` times, since the load a dump leaves behind (a virus scan of its files)
    passes. If it stays busy, the measurement is skipped, or goes ahead when ``always`` is set.
    ``settings.force_host_load`` goes ahead after the first sample.
    """
    load = _dpm_host_load(handle)
    samples = 1
    if load is not None and load >= DPM_LOAD_LIMIT and not settings.force_host_load:
        log(
            f"DPM: host CPU averaged {load:.0f}% over {DPM_LOAD_SECONDS} seconds (limit {DPM_LOAD_LIMIT}%). "
            f"Waiting up to {DPM_LOAD_SAMPLES * DPM_LOAD_SECONDS // 60} minutes for the computer to be idle."
        )
        while load is not None and load >= DPM_LOAD_LIMIT and samples < DPM_LOAD_SAMPLES:
            load = _dpm_host_load(handle)
            samples += 1
    if load is None:
        return None, None
    record: dict[str, object] = {"averagePercent": round(load, 1), "limitPercent": DPM_LOAD_LIMIT, "samples": samples}
    if load < DPM_LOAD_LIMIT:
        return record, None
    busy = f"host CPU averaged {load:.0f}% over {DPM_LOAD_SECONDS} seconds (limit {DPM_LOAD_LIMIT}%)"
    if settings.force_host_load:
        log(f"DPM: {busy}. Continuing because the measurement was forced.")
        return record, None
    busy += f" and stayed at or above the limit for {samples} samples"
    if always:
        log(f"DPM: {busy}. Continuing because --dpm always was given.")
        return record, None
    log(
        f"DPM: skipped because {busy}. Run disc-archiver dpm on the dump when the computer is idle, or force the "
        "measurement with --dpm-force (in the window, the box under the drive)."
    )
    return record, busy


def dpm_summary(record: Mapping[str, object] | None) -> str | None:
    """One line on the outcome of a manifest's ``source.dpm``, or None when nothing called for a
    measurement."""
    if record is None:
        return None
    status = record["status"]
    if status == "fromSource":
        return "taken from the source"
    if status == "notInSource":
        kept = record.get("measurement")
        return f"not in the source ({dpm_summary(kept)})" if isinstance(kept, Mapping) else "not in the source"
    if status == "measured":
        return "measured"
    return f"{status}, so the copy has no DPM data: {record['reason']}"


def measure_dpm(
    drive: str,
    disc: Disc,
    dump: Path,
    output: Path,
    mode: str,
    settings: dpmmeasure.Settings,
    analysis: dict[str, object] | None,
    log: Log,
) -> dict[str, object] | None:
    """Measure the DPM of the disc in ``drive`` when ``mode`` and redumper's ``analysis`` call for it.

    Returns the manifest's ``source.dpm``: None when nothing called for a measurement, otherwise
    its ``trigger`` and ``status``. ``measured``: the data was accepted, set on ``disc`` and kept
    in ``<name>.dpm.json`` beside the ``dump`` with the record (see ``dpmmeasure.measure`` for its
    fields). ``refused``: the checks rejected it, and the file keeps the record and its reason.
    ``unavailable``: it could not run here. ``skipped``: ``never``, or with ``auto`` a host CPU that
    stayed busy, kept it from running, or host load stopped it and the host stayed too busy to
    restart; no file is written. ``hostLoad`` is the CPU use sampled last before the measurement
    or its restart, where it was sampled. The copy goes on in every case.
    """
    reason = trigger(analysis)
    if mode == "never" or (mode == "auto" and reason is None):
        if reason is None:
            if mode == "auto" and analysis is not None and analysis.get("protectionSchemes") is None:
                log(
                    "DPM: redumper's info step gave no result, so whether the disc has SecuROM is unknown and "
                    "--dpm auto does not measure. Measure it with --dpm always or disc-archiver dpm."
                )
            return None
        log(f"DPM: {reason}, but --dpm never skips the measurement, so the copy lacks the data the protection checks.")
        return {"trigger": reason, "status": "skipped", "reason": "--dpm never was given"}
    cause = reason or "--dpm always was given"
    if not disc.data_tracks:
        log("DPM: not measured: the disc has no data track")
        return {"trigger": cause, "status": "unavailable", "reason": "the disc has no data track"}
    track = disc.first_data_track()
    try:
        handle, clock = open_dpm_drive(drive)
    except DpmUnavailable as error:
        log(f"DPM: not measured: {error}")
        return {"trigger": cause, "status": "unavailable", "reason": str(error)}
    try:
        load, busy = _dpm_load_gate(handle, settings, log, always=mode == "always")
        if busy:
            return {"trigger": cause, "status": "skipped", "reason": busy, "hostLoad": load}
        result, load = _time_reads(handle, clock, track, cause, settings, load, log)
    finally:
        _close(handle)
    if result.record["status"] == "skipped":
        return {"trigger": cause, **result.record, "hostLoad": load}
    path = sidecar_path(dump)
    record = {"trigger": cause, **result.record, "hostLoad": load, "file": path.relative_to(output).as_posix()}
    _keep_measurement(path, result, record, log)
    if result.dpm is not None:
        disc.dpm = result.dpm
    return record


def _time_reads(
    handle: dpmmeasure.CheckedDrive,
    clock: Clock,
    track: Track,
    cause: str,
    settings: dpmmeasure.Settings,
    load: dict[str, object] | None,
    log: Log,
) -> tuple[dpmmeasure.Result, dict[str, object] | None]:
    """Measure ``track``, restarting once after sustained host load when the settings ask for it.

    ``load`` is the ``hostLoad`` sampled before. Returns the result and the ``hostLoad`` sampled
    last, before the restart if there was one. The record has ``hostLoadRestarts`` when load stopped
    an attempt. Its status is ``skipped``, with nothing to keep in a file, when the host was not
    idle enough to restart, and ``refused`` when load stopped the second attempt too.
    """
    log(
        f"DPM: {cause}. Timing reads of the data track (sectors {track.index1} to {track.end - 1}) at {settings.speed}x "
        f"in {settings.passes} passes, which takes several minutes. Leave the computer idle meanwhile."
    )

    def attempt() -> dpmmeasure.Result:
        stop = _dpm_load_watch(handle) if settings.retry_on_host_load else None
        return dpmmeasure.measure(
            handle, clock, track.index1, track.end, settings, _dpm_progress_logger(handle, log), stop
        )

    result = attempt()
    if not result.interrupted:
        return result, load
    stopped = result.record["reason"]
    load, busy = _dpm_load_gate(handle, replace(settings, force_host_load=False), log)
    if load is None:
        busy = "host CPU use could not be sampled before restarting"
        log(f"DPM: skipped because {busy}.")
    if busy:
        reason = f"the measurement was stopped because {stopped}, and not restarted because {busy}"
        return dpmmeasure.Result(None, {"status": "skipped", "reason": reason, "hostLoadRestarts": 0}), load
    log("DPM: restarting from calibration after host CPU load dropped.")
    result = attempt()
    result.record["hostLoadRestarts"] = 1
    if result.interrupted:
        result.record["reason"] = f"sustained host CPU load returned after the one allowed restart: {result.record['reason']}"
    return result, load


def _close(handle: object) -> None:
    close = getattr(handle, "close", None)
    if close is not None:
        close()


def _keep_measurement(path: Path, result: dpmmeasure.Result, record: Mapping[str, object], log: Log) -> None:
    write_sidecar(path, result.dpm, record, result.details)
    if result.dpm is not None:
        log(f"DPM: measured {len(result.dpm.angles)} steps; {path.name} keeps the measurement.")
    else:
        log(f"DPM: the measurement was refused, so no copy holds DPM data; {path.name} keeps what was measured.")


class DifferentDisc(DiscError):
    """The disc in the drive is not the one the dump was made from."""


# Sectors of the first data track the same-disc check compares, spread from its start to its end,
# besides the ISO 9660 primary volume descriptor at 16. A sector the dump or the drive could not
# read is left out; at least SAME_DISC_MINIMUM that hold more than zeros have to be compared.
SAME_DISC_SECTORS = 24
SAME_DISC_MINIMUM = 8
ISO_PVD_SECTOR = 16
SEPARATE_TRIGGER = "disc-archiver dpm was run"


def check_same_disc(handle: dpmmeasure.CheckedDrive, disc: Disc, log: Log, label: str = "DPM") -> dict[str, object]:
    """Check that the disc in ``handle`` is the one ``disc`` was dumped from.

    The drive's table of contents has to give each track's number, kind (data or audio) and
    INDEX 01 address as the dump has them, and its lead-out where the dump's last track ends.
    Where the dump only assumed a session's gap (``assumed`` in ``Disc.gaps``), the session's
    addresses and any lead-out after them are compared from the drive's address of the session's
    first track instead, which has to leave a gap at least the standard one; the record lists the
    gap the drive gave. Then the user data of the primary volume descriptor and of sectors spread
    over the first data track has to equal the dump's. A sector either side could not read is
    left out, as is a raw sector the dump kept with a data error (one whose recorded EDC fails).
    Sectors of zeros match on any disc, so at least ``SAME_DISC_MINIMUM`` of the matching sectors
    have to hold something else.

    Returns what was compared, for the measurement's record. ``label`` starts the lines logged.

    :raises DifferentDisc: the table of contents or a sector differs.
    :raises DiscError: too few sectors could be read on both sides to tell.
    """
    differences: list[str] = []
    try:
        toc = handle.toc()
    except dpmmeasure.DriveError as error:
        raise DiscError(f"the drive did not give the disc's table of contents: {error}") from None
    tracks = [e for e in toc if e.number != dpmmeasure.LEAD_OUT]
    lead_out = next((e.lba for e in toc if e.number == dpmmeasure.LEAD_OUT), None)
    found = [(e.number, "data" if e.data else "audio", e.lba) for e in tracks]
    wanted, wanted_lead_out, assumed = _expected_toc(disc, {e.number: e.lba for e in tracks})
    if found != wanted:
        differences.append(f"the drive's tracks are {_describe_toc(found)}; the dump's are {_describe_toc(wanted)}")
    if lead_out != wanted_lead_out:
        differences.append(f"the drive's lead-out starts at sector {lead_out}, the dump's at {wanted_lead_out}")
    if differences:
        raise DifferentDisc("the disc in the drive is not the dumped disc: " + "; ".join(differences))
    track = disc.first_data_track()
    last = track.length - 1
    picks = sorted({ISO_PVD_SECTOR, *(i * last // (SAME_DISC_SECTORS - 1) for i in range(SAME_DISC_SECTORS))})
    compared = 0
    blank = 0
    unread: list[int] = []
    for index in picks:
        if index > last:
            continue
        lba = track.index1 + index
        try:
            expected = track.user_data_at(index)
            if track.storage != "cooked" and _fails_edc(next(track.iter_raw(index, index + 1))):
                raise NotDataSector(f"sector {lba} fails its EDC in the dump")
            got = handle.read_data(lba)
        except (NotDataSector, dpmmeasure.DriveError):
            unread.append(lba)
            continue
        if got != expected:
            differences.append(f"sector {lba}")
        elif not any(expected):
            blank += 1
        compared += 1
    if differences:
        raise DifferentDisc(
            f"the disc in the drive is not the dumped disc: the user data of {', '.join(differences)} differs from the dump's"
        )
    if compared - blank < SAME_DISC_MINIMUM:
        raise DiscError(
            f"only {compared - blank} sectors that hold more than zeros could be read both in the drive and in the dump, "
            f"too few to tell whether the disc in the drive is the dumped disc ({blank} sectors of zeros also matched; "
            f"sectors not read: {', '.join(map(str, unread)) or 'none'})"
        )
    for gap in assumed:
        log(
            f"{label}: the dump assumed the standard gap of {gap['dump']} sectors before session {gap['session']}; "
            f"the drive's table of contents gives {gap['drive']}, and the session was compared from there."
        )
    log(f"{label}: the disc in the drive is the dumped disc: its table of contents and {compared} sectors match the dump.")
    return {
        "tracks": len(tracks),
        "leadOut": lead_out,
        "assumedGaps": assumed,
        "sectorsCompared": compared,
        "sectorsBlank": blank,
        "sectorsNotRead": unread,
    }


def _expected_toc(disc: Disc, drive_lbas: Mapping[int, int]) -> tuple[list[tuple[int, str, int]], int, list[dict[str, int]]]:
    """The tracks (number, kind, INDEX 01 address) and lead-out the drive should give for ``disc``.

    A session whose gap the dump only assumed is placed where the drive puts its first track,
    when that leaves at least the standard gap, and so are the session's other tracks and a
    lead-out after it. Returns the tracks, the lead-out and, for each such session, the gap the
    dump assumed and the one the drive gave.
    """
    wanted = []
    assumed: list[dict[str, int]] = []
    shift = 0
    previous_session = 1
    for track in disc.tracks:
        if track.session != previous_session:
            gap = disc.gaps[track.session]
            shift = 0
            drive_lba = drive_lbas.get(track.number)
            if gap.source == "assumed" and drive_lba is not None and drive_lba >= track.index1:
                shift = drive_lba - track.index1
                assumed.append({"session": track.session, "dump": gap.sectors, "drive": gap.sectors + shift})
            previous_session = track.session
        wanted.append((track.number, "audio" if track.is_audio else "data", track.index1 + shift))
    return wanted, disc.total_sectors + shift, assumed


def _fails_edc(sector: bytes) -> bool:
    """Whether a raw MODE1 or MODE2 form 1 data sector records an EDC its data does not match, as a
    sector a dump kept with a data error does. A sector that records none (zero, as in a raw image
    made from user data) is not judged."""
    stored = sector[2064:2068] if sector[15] == 1 else sector[2072:2076]
    return any(stored) and not dataerrors.edc_valid(sector)


def _describe_toc(tracks: list[tuple[int, str, int]]) -> str:
    return ", ".join(f"{number} {kind} at {lba}" for number, kind, lba in tracks) or "none"


def measure_dpm_separately(
    drive: str, dump: Path, settings: dpmmeasure.Settings, log: Log, replace: bool = False
) -> dict[str, object]:
    """Measure the DPM of the disc in ``drive`` for a dump made before: ``disc-archiver dpm``.

    ``dump`` is the cue sheet of the dump (``archival/<name>.cue``). The disc in the drive has to be
    the dumped one (see :func:`check_same_disc`); then it is measured as a rip measures it, and
    ``<name>.dpm.json`` is written beside the cue for ``convert`` to read. The record says the
    measurement was made apart from the dump, with which archiver, and what the check compared.
    Any drive will do, such as one that reads a scratched disc better than the one that dumped it.

    Returns the record.

    :raises DifferentDisc: the disc in the drive is another disc.
    :raises DiscError: ``dump`` is not a cue sheet or has no data track, a measurement is already
        beside it and ``replace`` is False, or the drive cannot be used.
    """
    settings.check()
    if dump.suffix.lower() != ".cue":
        raise DiscError(f"{dump.name} is not a cue sheet; give the cue sheet of the dump, archival/<name>.cue")
    path = sidecar_path(dump)
    if path.exists() and not replace:
        raise DiscError(f"{path.name} already holds a measurement of this dump; pass --replace to measure again over it")
    disc = read_cue(dump)
    track = disc.first_data_track()
    handle, clock = open_dpm_drive(drive)
    try:
        check = check_same_disc(handle, disc, log)
        load, busy = _dpm_load_gate(handle, settings, log)
        if busy:
            return {"trigger": SEPARATE_TRIGGER, "status": "skipped", "reason": busy, "hostLoad": load, "file": None}
        result, load = _time_reads(handle, clock, track, SEPARATE_TRIGGER, settings, load, log)
    finally:
        _close(handle)
    if result.record["status"] == "skipped":
        return {"trigger": SEPARATE_TRIGGER, **result.record, "hostLoad": load, "file": None}
    record = {
        "trigger": SEPARATE_TRIGGER,
        **result.record,
        "hostLoad": load,
        "file": path.name,
        "separate": {"archiver": package_version(), "sameDisc": check},
    }
    if result.dpm is None and _holds_accepted_measurement(path):
        record["file"] = None
        log(
            f"DPM: the measurement was refused, so {path.name} keeps the accepted measurement it already held; "
            "--replace replaces one only with an accepted measurement."
        )
        return record
    _keep_measurement(path, result, record, log)
    return record


def _holds_accepted_measurement(path: Path) -> bool:
    try:
        return path.is_file() and read_sidecar(path) is not None
    except DiscError:
        return False


QSEEK_MODES = ("auto", "never")
QSEEK_SEPARATE_TRIGGER = "disc-archiver qseek was run"


def _qseek_zones(disc: Disc) -> tuple[list[qseek.Zone], list[int], str]:
    """The zones of the subchannel ``disc`` carries, every sector whose Q gives another address,
    and why the measurement runs: the trigger."""
    assert disc.subchannel_file is not None
    zones, misplaced = qseek.scan(disc.subchannel_file, disc)
    data = sum(1 for z in zones if z.data)
    return zones, misplaced, (
        f"{disc.subchannel_file.name} has {len(zones)} zones ({data} in data tracks) where Q frames give other "
        "sectors' addresses"
    )


def _untimed_reason(disc: Disc, zones: Sequence[qseek.Zone]) -> str | None:
    """Why no zone can be timed, or None when one can."""
    if not any(z.data for z in zones):
        return "every zone lies in an audio track, which READ(10) does not read"
    if not qseek.timed_zones(disc, zones):
        return f"no zone of a data track has more than {qseek.RUN_SPAN} sectors after INDEX 01"
    return None


def _no_zones() -> dict[str, object]:
    from . import backends

    return {
        "trigger": None,
        "status": "none",
        "reason": f"no {qseek.MINIMUM_ZONE} or more sectors close together have a Q that gives the address of a sector "
        f"more than {backends.OUT_OF_STEP_SECTORS} away",
        "zones": [],
    }


def measure_qseek(
    drive: str, disc: Disc, dump: Path, output: Path, mode: str, repeats: int, log: Log
) -> dict[str, object] | None:
    """Time reads where the Q subchannel of the disc in ``drive`` gives other sectors' addresses.

    Returns the manifest's ``source.qSeek``: None when the dump carries no subchannel read from the
    disc. Otherwise its ``status``: ``none``, no zone; ``measured`` or ``stopped`` (see
    ``qseek.measure``), kept with every read in ``<name>.qseek.json`` beside the ``dump``;
    ``unavailable``, it could not run here; ``skipped``, ``never`` kept it from running. Each
    lists the ``zones``. The copy goes on in every case.
    """
    if disc.subchannel_file is None:
        return None
    zones, misplaced, cause = _qseek_zones(disc)
    if not zones:
        return _no_zones()
    listed = [z.as_json() for z in zones]
    if mode == "never":
        log(f"Q timing: {cause}, but --qseek never skips timing reads there.")
        return {"trigger": cause, "status": "skipped", "reason": "--qseek never was given", "zones": listed}
    untimed = _untimed_reason(disc, zones)
    if untimed is not None:
        log(f"Q timing: {cause}, but {untimed}.")
        return {"trigger": cause, "status": "unavailable", "reason": untimed, "zones": listed}
    try:
        handle, clock = open_dpm_drive(drive)
    except DpmUnavailable as error:
        log(f"Q timing: not measured: {error}")
        return {"trigger": cause, "status": "unavailable", "reason": str(error), "zones": listed}
    log(f"Q timing: {cause}.")
    try:
        result = qseek.measure(handle, clock, disc, disc.subchannel_file, zones, misplaced, repeats, log)
    finally:
        _close(handle)
    path = qseek.sidecar_path(dump)
    record = {"trigger": cause, **result.record, "file": path.relative_to(output).as_posix()}
    qseek.write_sidecar(path, record, result.reads)
    log(f"Q timing: {path.name} keeps every read.")
    return record


def _qseek_beside(path: Path, log: Log) -> dict[str, object]:
    """``source.qSeek`` of a convert whose cue sheet has the Q timing ``path`` beside it. No copy
    holds the timing, so one that cannot be read does not stop the convert."""
    record: dict[str, object] = {"status": "besideSource", "file": path.name}
    try:
        record["measurement"] = qseek.read_sidecar_record(path)
    except DiscError as error:
        log(f"Q timing: {error}. The manifest leaves it out.")
        record.update(measurement=None, reason=str(error))
    return record


def measure_qseek_separately(
    drive: str, dump: Path, repeats: int, log: Log, replace: bool = False, extra: Collection[int] = ()
) -> dict[str, object]:
    """Time reads where the Q subchannel gives other sectors' addresses on the disc in ``drive``,
    for a dump made before: ``disc-archiver qseek``.

    ``dump`` is the dump's cue sheet (``archival/<name>.cue``), with the subchannel file read from
    the disc beside it. The disc in the drive has to be the dumped one (see
    :func:`check_same_disc`); then it is timed as a rip times it, and ``<name>.qseek.json`` is
    written beside the cue sheet. ``extra`` adds runs of the pattern starting at those sectors,
    each of which has to be one a run of a timed zone can start at (see ``qseek.check_extra``).
    A measurement stopped early does not replace one that was not.

    Returns the record: ``status`` ``none`` (nothing read, nothing written) when the subchannel
    has no zone.

    :raises DifferentDisc: the disc in the drive is another disc.
    :raises DiscError: ``dump`` is not a cue sheet, has no subchannel file read from the disc
        beside it, an ``extra`` sector is not one a run can start at, no zone can be timed, a
        timing is already beside it and ``replace`` is False, or the drive cannot be used.
    """
    qseek.check_repeats(repeats)
    if dump.suffix.lower() != ".cue":
        raise DiscError(f"{dump.name} is not a cue sheet; give the cue sheet of the dump, archival/<name>.cue")
    path = qseek.sidecar_path(dump)
    if path.exists() and not replace:
        raise DiscError(f"{path.name} already holds a Q timing of this dump; pass --replace to time it again over it")
    disc = read_cue(dump)
    attach_subchannel(disc, dump, log)
    if disc.subchannel_file is None:
        refused = disc.subchannel_report
        why = f": {refused['file']} was refused: {refused['reason']}" if refused else ""
        raise DiscError(
            f"no subchannel read from the disc was found beside {dump.name}{why}. The Q timing finds its zones in redumper's "
            f"{dump.stem}{subchannel.REDUMPER_SUFFIX} or a deinterleaved {subchannel.SUB_SUFFIX}"
        )
    zones, misplaced, cause = _qseek_zones(disc)
    qseek.check_extra(disc, zones, extra)
    if not zones:
        log("Q timing: no zone of the subchannel has Qs that give other sectors' addresses, so nothing is read.")
        return {**_no_zones(), "file": None}
    untimed = _untimed_reason(disc, zones)
    if untimed is not None:
        raise DiscError(f"{cause}, but {untimed}")
    handle, clock = open_dpm_drive(drive)
    try:
        check = check_same_disc(handle, disc, log, "Q timing")
        log(f"Q timing: {cause}.")
        result = qseek.measure(handle, clock, disc, disc.subchannel_file, zones, misplaced, repeats, log, extra)
    finally:
        _close(handle)
    record = {
        "trigger": QSEEK_SEPARATE_TRIGGER,
        **result.record,
        "file": path.name,
        "separate": {"archiver": package_version(), "sameDisc": check, "at": sorted(set(extra))},
    }
    if result.record["status"] != "measured" and _holds_complete_timing(path):
        record["file"] = None
        log(f"Q timing: the timing stopped early, so {path.name} keeps the complete timing it already held.")
        return record
    qseek.write_sidecar(path, record, result.reads)
    log(f"Q timing: {path.name} keeps every read.")
    return record


def _holds_complete_timing(path: Path) -> bool:
    try:
        return path.is_file() and qseek.read_sidecar_record(path).get("status") == "measured"
    except DiscError:
        return False


def _log_disc_analysis(log: Log, analysis: dict[str, object] | None) -> None:
    """Say which protection signs redumper found: protections, SecuROM schemes, offset shifts."""
    if analysis is None:
        return
    found = [f"protection {p}" for p in analysis["protections"] or []]  # type: ignore[attr-defined]
    found += [f"{s['system']} scheme {s['scheme']} in {s['file']}" for s in analysis["protectionSchemes"] or []]  # type: ignore[attr-defined]
    shifts: list[dict[str, int]] = analysis["offsetShifts"] or []  # type: ignore[assignment]
    if shifts:
        # A disc can shift dozens of times, so the line names each offset once and the manifest
        # keeps every entry. The disc's own offset is the write offset split logs; without one,
        # the offset holding most sectors.
        groups: dict[int, list[dict[str, int]]] = {}
        for s in shifts:
            groups.setdefault(s["offset"], []).append(s)
        written = analysis["writeOffset"]
        main = written if written in groups else max(groups, key=lambda o: sum(s["count"] for s in groups[o]))
        others = []
        for offset, ranges in groups.items():
            if offset == main:
                continue
            first, last = ranges[0]["lba"], ranges[-1]["lba"] + ranges[-1]["count"] - 1
            places = f"{len(ranges)} ranges" if len(ranges) > 1 else "1 range"
            others.append(f"{offset:+} in {places} ({sum(s['count'] for s in ranges)} sectors, LBA {first}-{last})")
        found.append(f"write offset {main:+} shifting to {', '.join(others)}")
    if found:
        log(f"redumper's log shows {'; '.join(found)}. The manifest's source.discAnalysis records them.")
    for scheme in analysis["protectionSchemes"] or []:  # type: ignore[attr-defined]
        if subchannel_out_of_step(scheme):
            log(
                f"warning: in {scheme['outOfStep']} of the {scheme['entries']} sectors redumper's SecuROM check lists, the "
                "subchannel holds a sound Q of a neighbouring sector: the drive returns its subchannel out of step with its "
                "data, so the dump's subchannel does not show SecuROM's marks where they are, and its scheme cannot be "
                "trusted. redumper reads with generic settings in a drive missing from its database; copy the disc in a "
                "drive redumper knows to keep its subchannel."
            )


def reference_backend(backend: str) -> str:
    """The backend a drive is copied with for the ``reference`` preset: always redumper.

    ``auto`` becomes ``redumper``, so a missing redumper stops the copy instead of falling back to
    cdrdao or the data track copy, which keep no subchannel or protection data.

    :raises DiscError: another backend, or an unknown one, was chosen.
    """
    from . import backends

    if backend != "auto":
        backends.backend_by_id(backend)
    if backend in ("auto", "redumper"):
        return "redumper"
    raise DiscError(f"a reference copy is made only with redumper, not with the {backend} backend")
