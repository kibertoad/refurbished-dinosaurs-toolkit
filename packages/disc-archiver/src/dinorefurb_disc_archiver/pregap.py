"""The first track's pregap before sector 0, kept beside a cue sheet as ``<name> (Track 0).bin``.

When the drive reads data in the area before sector 0 (the first track's pregap, LBA -150 to -1),
redumper's split writes it as ``<image name> (Track 0).bin``: raw 2,352-byte sectors that end at
LBA -1, so a file of N sectors holds LBA -N to -1. Its log says so with a line like "lead-in
contains non-zero data (session: 1, sectors: 72/72)". Some protections check sectors mastered
there (SafeDisc 2.80 reads 24 of them between LBA -72 and -3), and a cue sheet has no place for
them, since it starts track 1 at sector 0. A reader such as rust-dos takes the file beside the
sheet under the sheet's name, ``(Track 0)`` or ``(Track 00)``.

The archiver takes that file beside a cue sheet it opens and writes it into the ``bincue-split``
copy under the copy's name. Redump's DATs never list it, so the comparison with a DAT leaves it
out and reports it instead (see ``pipeline.redump_check``).
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from .disc import RAW_SECTOR
from .tools import Log

# The names redumper gives the file, after the image name: one digit, or two from ten tracks on,
# as it numbers the tracks' files.
SUFFIXES = (" (Track 0).bin", " (Track 00).bin")


@dataclass(frozen=True)
class PregapFile:
    """A ``(Track 0).bin`` beside a cue sheet: ``sectors`` raw sectors ending at LBA -1."""

    path: Path
    size: int

    @property
    def sectors(self) -> int:
        """How many 2,352-byte sectors the file holds."""
        return self.size // RAW_SECTOR

    def sha256(self) -> str:
        """The SHA-256 of the file's bytes."""
        digest = hashlib.sha256()
        with self.path.open("rb") as handle:
            while chunk := handle.read(1 << 20):
                digest.update(chunk)
        return digest.hexdigest()

    def record(self) -> dict[str, object]:
        """What a report says of the file: its ``file`` name, ``size``, ``sectors`` and ``first``
        LBA (the last is always -1)."""
        return {"file": self.path.name, "size": self.size, "sectors": self.sectors, "first": -self.sectors}


def candidates(sheet: Path) -> list[Path]:
    """The pregap files that may sit beside ``sheet``, in the order they are looked for."""
    return [sheet.with_name(sheet.stem + suffix) for suffix in SUFFIXES]


def find(sheet: Path, named: Collection[Path], log: Log) -> PregapFile | None:
    """The first track's pregap file beside the cue sheet ``sheet``, or None.

    ``named`` are the files the sheet names: a ``(Track 0).bin`` among them is one of its tracks,
    not this file. A file that is empty or not whole 2,352-byte sectors is logged and not taken.
    """
    listed = {p.resolve() for p in named}
    for candidate in candidates(sheet):
        if not candidate.is_file() or candidate.resolve() in listed:
            continue
        size = candidate.stat().st_size
        if size == 0 or size % RAW_SECTOR:
            log(f"pregap: {candidate.name} is not read: its {size} bytes are not whole {RAW_SECTOR}-byte sectors")
            continue
        return PregapFile(candidate, size)
    return None


def file_name(name: str, tracks: int) -> str:
    """The name the ``bincue-split`` copy gives the file: ``name (Track 0).bin``, two digits from
    ten tracks on, as the copy numbers its track files (see ``formats.track_file_name``)."""
    return f"{name} (Track {0:0{2 if tracks >= 10 else 1}d}).bin"
