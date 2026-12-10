"""The subchannel read from the disc, which a dumping program keeps in a file beside its cue sheet.

A sector carries 96 bytes of subchannel: eight channels, P to W, of 12 bytes each. Two layouts
of such a file are read:

- ``redumper``: redumper's ``<name>.subcode``. Each sector's 96 bytes are raw, interleaved as a
  drive returns them (byte ``i`` holds bit ``7 - i % 8`` of channel byte ``i // 8`` of each channel,
  P in the top bit), and the first entry is the lead-in's start, 45,150 sectors before sector 0
  (redumper's ``LBA_START``). The file runs on past the lead-out's start.
- ``deinterleaved``: CloneCD's and DiscImageCreator's ``.sub``. Each sector's channels follow one
  another, P's 12 bytes first, and the first entry is sector 0.

The archiver writes the deinterleaved layout, the one CloneCD readers (CDEmu, Mednafen,
IsoBuster) and rust-dos read. A subchannel file is accepted only when its Q addresses put the
disc's sectors where the disc's tracks have them (see :func:`open_subchannel`), so a file whose
layout is not the one its name says, one shifted by some sectors, or one of a disc whose tracks
lie elsewhere is refused. The Qs give positions only, so a file of another disc whose tracks
cover the same sectors is taken. Q frames whose address differs from the sector's own, as some
protections master them, are kept as read and counted.
"""

from __future__ import annotations

import binascii
import hashlib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import ccd
from .disc import FRAMES_PER_SECOND, MSF_OFFSET, DiscError

if TYPE_CHECKING:
    from .disc import Disc

ENTRY_BYTES = 96
CHANNEL_BYTES = 12
REDUMPER_SUFFIX = ".subcode"
SUB_SUFFIX = ".sub"
# The disc LBA of the first entry of redumper's ``.subcode``: the lead-in's start.
REDUMPER_FIRST = -45150
# The layout each suffix names, and the disc LBA of its first entry. Looked for in this order.
LAYOUTS = {REDUMPER_SUFFIX: ("redumper", REDUMPER_FIRST), SUB_SUFFIX: ("deinterleaved", 0)}
_CHUNK_SECTORS = 4096


def _repeated(pattern: str, lanes: int) -> int:
    return int.from_bytes(bytes.fromhex(pattern) * lanes, "big")


_MASKS: dict[int, tuple[int, int, int]] = {}


def deinterleave(raw: bytes) -> bytes:
    """Deinterleave whole entries of raw subchannel into P to W, 12 bytes each.

    Each 8 bytes of a raw entry are an 8x8 bit matrix, a byte of each channel in its columns, so
    deinterleaving transposes it. The transposition runs on every 64-bit lane of the chunk at once
    (Hacker's Delight's ``transpose8``, whose masks keep each shift inside its lane), then each
    channel's bytes are gathered.
    """
    if len(raw) % ENTRY_BYTES:
        raise DiscError(f"{len(raw)} bytes of subchannel are not whole {ENTRY_BYTES}-byte entries")
    lanes = len(raw) // 8
    masks = _MASKS.get(lanes)
    if masks is None:
        masks = (_repeated("00AA00AA00AA00AA", lanes), _repeated("0000CCCC0000CCCC", lanes), _repeated("00000000F0F0F0F0", lanes))
        if len(_MASKS) > 8:
            _MASKS.clear()
        _MASKS[lanes] = masks
    x = int.from_bytes(raw, "big")
    for shift, mask in zip((7, 14, 28), masks, strict=True):
        t = (x ^ (x >> shift)) & mask
        x = x ^ t ^ (t << shift)
    transposed = x.to_bytes(len(raw), "big")
    out = bytearray(len(raw))
    for channel in range(8):
        for byte in range(CHANNEL_BYTES):
            out[channel * CHANNEL_BYTES + byte :: ENTRY_BYTES] = transposed[byte * 8 + channel :: ENTRY_BYTES]
    return bytes(out)


@dataclass(frozen=True)
class TrackQ:
    """What the Q channel of one track's sectors, from INDEX 00 to its end, holds.

    ``in_place``: mode 1 Qs with a good CRC that give the sector's own address. ``elsewhere``:
    mode 1 Qs with a good CRC that give another address, as a protection may master them.
    ``crc_failing``: Qs whose CRC fails (a read error, or a mark a protection pressed).
    ``other_modes``: Qs with a good CRC that give no address: those in another mode, such as 2 or
    3 (the catalog number or the ISRC), and mode 1 Qs whose address is not a valid time.
    """

    track: int
    in_place: int
    elsewhere: int
    crc_failing: int
    other_modes: int

    def as_json(self) -> dict[str, int]:
        """The manifest's form."""
        return {
            "track": self.track,
            "inPlace": self.in_place,
            "elsewhere": self.elsewhere,
            "crcFailing": self.crc_failing,
            "otherModes": self.other_modes,
        }


@dataclass(frozen=True)
class SubchannelFile:
    """A subchannel file of the disc, checked against its tracks.

    ``first`` is the disc LBA of the file's first entry and ``entries`` its count. ``tracks``
    gives what each track's Q holds.
    """

    path: Path
    layout: str
    first: int
    entries: int
    tracks: tuple[TrackQ, ...]

    def iter_deinterleaved(self, first: int, stop: int) -> Iterator[bytes]:
        """Yield the deinterleaved entries of disc sectors ``first`` to ``stop`` in chunks."""
        if first < self.first or stop > self.first + self.entries or first > stop:
            raise DiscError(f"{self.path.name} holds no subchannel for sectors {first} to {stop}")
        with self.path.open("rb") as handle:
            handle.seek((first - self.first) * ENTRY_BYTES)
            position = first
            while position < stop:
                count = min(_CHUNK_SECTORS, stop - position)
                data = handle.read(count * ENTRY_BYTES)
                if len(data) != count * ENTRY_BYTES:
                    raise DiscError(f"{self.path.name} ended while it was read")
                yield deinterleave(data) if self.layout == "redumper" else data
                position += count

    def sha256(self, ranges: Iterable[tuple[int, int]]) -> str:
        """The SHA-256 of the deinterleaved entries of the disc sector ranges, in order."""
        digest = hashlib.sha256()
        for first, stop in ranges:
            for chunk in self.iter_deinterleaved(first, stop):
                digest.update(chunk)
        return digest.hexdigest()

    def write(self, path: Path, ranges: Iterable[tuple[int, int]]) -> int:
        """Write the deinterleaved entries of the disc sector ranges to ``path``; returns the entries written."""
        written = 0
        with path.open("wb") as handle:
            for first, stop in ranges:
                for chunk in self.iter_deinterleaved(first, stop):
                    handle.write(chunk)
                    written += len(chunk) // ENTRY_BYTES
        return written

    def record(self) -> dict[str, object]:
        """The manifest's ``source.subchannel`` for an accepted file."""
        return {
            "file": self.path.name,
            "layout": self.layout,
            "firstSector": self.first,
            "sectors": self.entries,
            "status": "read",
            "tracks": [t.as_json() for t in self.tracks],
        }


class SubchannelRefused(DiscError):
    """A subchannel file that is not the disc's in the layout its name says, with the reason.

    ``first`` is the disc LBA of the file's first entry in that layout, and ``entries`` its
    count, None when its size is not whole entries.
    """

    def __init__(self, path: Path, layout: str, first: int, entries: int | None, reason: str) -> None:
        super().__init__(f"{path.name}: {reason}")
        self.path = path
        self.layout = layout
        self.first = first
        self.entries = entries
        self.reason = reason

    def record(self) -> dict[str, object]:
        """The manifest's ``source.subchannel`` for a refused file."""
        return {
            "file": self.path.name,
            "layout": self.layout,
            "firstSector": self.first,
            "sectors": self.entries,
            "status": "refused",
            "reason": self.reason,
        }


def candidates(sheet: Path) -> list[Path]:
    """The subchannel files beside a cue sheet, named as it, in the order they are tried."""
    return [p for p in (sheet.with_suffix(suffix) for suffix in LAYOUTS) if p.is_file()]


def _bcd(value: int) -> int | None:
    high, low = value >> 4, value & 0x0F
    return high * 10 + low if high <= 9 and low <= 9 else None


def _q_address(q: bytes) -> int | None | bool:
    """The absolute address a Q frame gives: an LBA, None for a frame with a good CRC and no
    valid mode 1 address, or False when its CRC fails."""
    if binascii.crc_hqx(q[:10], 0) ^ 0xFFFF != int.from_bytes(q[10:12], "big"):
        return False
    if q[0] & 0x0F != 1:
        return None
    minutes, seconds, frames = (_bcd(b) for b in q[7:10])
    if minutes is None or seconds is None or frames is None or seconds >= 60 or frames >= FRAMES_PER_SECOND:
        return None
    return (minutes * 60 + seconds) * FRAMES_PER_SECOND + frames - MSF_OFFSET


def _matches_generated(file: SubchannelFile, disc: Disc) -> bool:
    """Whether every sector of every track has the entry the archiver generates for it from the
    table of contents (see ``ccd.subchannel``)."""
    for track in disc.tracks:
        lba = track.start
        for chunk in file.iter_deinterleaved(track.start, track.end):
            for at in range(0, len(chunk), ENTRY_BYTES):
                if chunk[at : at + ENTRY_BYTES] != ccd.subchannel(track, lba):
                    return False
                lba += 1
    return True


def open_subchannel(path: Path, disc: Disc) -> SubchannelFile:
    """Open the subchannel file at ``path`` of ``disc``, in the layout its suffix names.

    Raises :class:`SubchannelRefused` when its size is not whole entries, it holds no entry for
    some of the disc's sectors from 0 to the last lead-out, or its Q addresses do not place the
    disc there: no Q gives an address, as many or more Qs give another sector's address than
    their own, or every addressed Q of a track gives another sector's. A file of another layout,
    one shifted by some sectors, a file of a disc whose tracks lie elsewhere, or one of a disc of
    several sessions whose gaps differ from the disc's fails these. The Qs give positions only, so
    a file of another disc whose tracks cover the same sectors passes.

    A ``.sub`` whose every entry is the one the archiver generates from the table of contents is
    refused too: it may be a generated CloneCD copy's, and it holds nothing the tracks do not
    give. redumper writes a ``.subcode`` only from a disc, so one is not refused for this.
    """
    suffix = path.suffix.lower()
    if suffix not in LAYOUTS:
        raise DiscError(f"{path.name}: a subchannel file is named {' or '.join(LAYOUTS)}")
    layout, first = LAYOUTS[suffix]
    size = path.stat().st_size
    if size == 0 or size % ENTRY_BYTES:
        raise SubchannelRefused(path, layout, first, None, f"its {size} bytes are not whole {ENTRY_BYTES}-byte entries")
    entries = size // ENTRY_BYTES

    def refuse(reason: str) -> SubchannelRefused:
        return SubchannelRefused(path, layout, first, entries, reason)

    if first + entries < disc.total_sectors:
        raise refuse(
            f"it holds {entries} entries from sector {first}, which end at sector {first + entries}, before the disc's "
            f"last lead-out at {disc.total_sectors}"
        )
    probe = SubchannelFile(path, layout, first, entries, ())
    counts = {t.number: [0, 0, 0, 0] for t in disc.tracks}
    owners = [(t.start, t.end, counts[t.number]) for t in disc.tracks]
    owner = 0
    lba = 0
    for chunk in probe.iter_deinterleaved(0, disc.total_sectors):
        view = memoryview(chunk)
        for at in range(CHANNEL_BYTES, len(chunk), ENTRY_BYTES):
            while owner < len(owners) and lba >= owners[owner][1]:
                owner += 1
            if owner < len(owners) and lba >= owners[owner][0]:
                tally = owners[owner][2]
                address = _q_address(bytes(view[at : at + CHANNEL_BYTES]))
                if address is False:
                    tally[2] += 1
                elif address is None:
                    tally[3] += 1
                else:
                    tally[0 if address == lba else 1] += 1
            lba += 1
    tracks = tuple(TrackQ(number, *tally) for number, tally in counts.items())
    in_place = sum(t.in_place for t in tracks)
    elsewhere = sum(t.elsewhere for t in tracks)
    if elsewhere and elsewhere >= in_place:
        raise refuse(f"{elsewhere} Qs give another sector's address and only {in_place} their own")
    if not in_place:
        raise refuse("no Q with a good CRC gives the address of its own sector")
    misplaced = [t.track for t in tracks if t.elsewhere and not t.in_place]
    if misplaced:
        raise refuse(f"every addressed Q of track {misplaced[0]} gives another sector's address")
    if layout == "deinterleaved" and _matches_generated(probe, disc):
        raise refuse("every entry is the one generated from the table of contents, so it cannot be told from a generated file")
    return SubchannelFile(path, layout, first, entries, tracks)
