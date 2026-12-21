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
from collections.abc import Collection, Mapping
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


def stamps(sheet: Path) -> dict[Path, tuple[int, int]]:
    """The modification time (in nanoseconds) and size of each pregap file beside ``sheet`` now,
    so that :func:`unchanged` can tell later which of them a program did not write."""
    found = {}
    for path in candidates(sheet):
        if path.is_file():
            status = path.stat()
            found[path] = (status.st_mtime_ns, status.st_size)
    return found


def unchanged(earlier: Mapping[Path, tuple[int, int]]) -> list[Path]:
    """The files of ``earlier`` (see :func:`stamps`) that are still there with the same
    modification time and size, so were not written since."""
    kept = []
    for path, stamp in earlier.items():
        if path.is_file():
            status = path.stat()
            if (status.st_mtime_ns, status.st_size) == stamp:
                kept.append(path)
    return kept


def find(sheet: Path, named: Collection[Path], log: Log, ignore: Collection[Path] = ()) -> PregapFile | None:
    """The first track's pregap file beside the cue sheet ``sheet``, or None.

    ``named`` are the files the sheet names: a ``(Track 0).bin`` among them is one of its tracks,
    not this file. ``ignore`` are files beside the sheet that are not this disc's, such as one an
    earlier dump left in the folder (see ``pipeline.archive``); they are not taken. A file that is
    empty or not whole 2,352-byte sectors is logged and not taken.
    """
    skipped = {p.resolve() for p in (*named, *ignore)}
    for candidate in candidates(sheet):
        if not candidate.is_file() or candidate.resolve() in skipped:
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


def copy_note(copy: str, origin: str, sectors: int) -> str:
    """The note of the ``bincue-split`` copy whose file ``copy`` holds ``sectors`` sectors taken
    from the source's ``origin``."""
    return (
        f"{copy} holds the first track's pregap before sector 0 as the drive read it ({origin}): "
        f"{sectors} raw sectors, LBA {-sectors} to -1. A cue sheet has no place for them, and some "
        "protections check sectors mastered there. A reader that takes such a file beside a cue sheet, such as "
        "rust-dos, finds it under the sheet's name. It is no Redump track: a DAT does not list it."
    )


def other_format_note(origin: str, sectors: int, holder: str) -> str:
    """The note of a copy in a format with no place for the file, where ``holder`` says which copy
    holds it."""
    return (
        f"The source has the first track's pregap before sector 0 ({origin}, {sectors} sectors), which this format "
        f"has no place for. {holder}"
    )


def compared_item(copy: str) -> str:
    """What the ``bincue-split`` copy's verification lists as compared for its file ``copy``."""
    return f"the first track's pregap before sector 0, in {copy}"
