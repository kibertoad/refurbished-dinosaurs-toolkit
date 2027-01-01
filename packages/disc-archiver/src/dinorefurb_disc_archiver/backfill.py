"""Find rips made before the archiver kept the first track's pregap file, and add it in place.

Archivers before 4.16.0 wrote a rip's ``bincue-split`` copy from the cue sheet alone, so the
``archival/<name> (Track 0).bin`` that redumper's split wrote (see ``pregap``) never reached the
copy or the manifest. :func:`survey` says, for each rip folder, whether its copy and manifest hold
that file, and :func:`add` copies it into ``bincue-split`` and records it in ``rip-manifest.json``
the way a rip by this version does, changing nothing else in the manifest. ``convert`` cannot do
this in place: it writes the manifest as an image's and drops what the rip recorded about the drive.
"""

from __future__ import annotations

import datetime
import difflib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from . import pregap
from .cue import read_cue
from .disc import RAW_SECTOR, DiscError
from .notice import NOTICE_FILENAME, write_notice
from .pipeline import MANIFEST_NAME, MANIFEST_VERSION, file_hashes, load_manifest, open_source, package_version, pregap_against_manifest
from .tools import Log

SPLIT = "bincue-split"
# The manifest's top-level list of changes made to a rip after it was written.
UPDATES = "inPlaceUpdates"
# A rip whose copy and manifest need the file added: ``missing`` has no copy of it, and
# ``notInManifest`` has the copy but no record of it.
ADDABLE = ("missing", "notInManifest")
# redumper's split logs this when it writes the file; the counts are the sectors it found.
_LEAD_IN = re.compile(r"lead-in contains non-zero data \(session: 1, sectors: (\d+)/(\d+)\)")


@dataclass
class Finding:
    """What :func:`survey` found in one rip folder.

    ``status`` is one of:

    - ``complete``: the ``bincue-split`` copy holds the file, the manifest records it with the
      copy's hashes, and the file equals archival's when archival has one.
    - ``none``: no pregap file in archival or the copy, and none recorded.
    - ``missing``: archival holds redumper's file, and neither the copy nor the manifest has it.
    - ``notInManifest``: the copy holds a file equal to archival's, and the manifest does not record it.
    - ``problem``: something :func:`add` refuses to settle; ``reason`` says what.
    - ``notReference``: the folder has no ``bincue-split`` copy to hold the file; ``reason`` says why.
    """

    folder: Path
    status: str
    reason: str | None = None
    source: Path | None = None
    copy: Path | None = None
    notices_missing: list[Path] = field(default_factory=list)

    def as_json(self) -> dict[str, object]:
        """The finding as a report entry; paths are relative to the rip folder."""
        return {
            "folder": str(self.folder),
            "status": self.status,
            "reason": self.reason,
            "source": None if self.source is None else self.source.relative_to(self.folder).as_posix(),
            "copy": None if self.copy is None else self.copy.relative_to(self.folder).as_posix(),
            "noticesMissing": [p.relative_to(self.folder).as_posix() for p in self.notices_missing],
        }


def rip_folders(path: Path) -> list[Path]:
    """``path`` when it holds a ``rip-manifest.json``, else the folders directly in it that do, by name."""
    if (path / MANIFEST_NAME).is_file():
        return [path]
    if not path.is_dir():
        raise DiscError(f"{path} is not a folder")
    found = sorted((p for p in path.iterdir() if p.is_dir() and (p / MANIFEST_NAME).is_file()), key=lambda p: p.name)
    if not found:
        raise DiscError(f"{path} holds no {MANIFEST_NAME}, and no folder in it does")
    return found


def survey(path: Path) -> list[Finding]:
    """A :class:`Finding` for each rip folder at ``path`` (see :func:`rip_folders`)."""
    return [inspect(folder) for folder in rip_folders(path)]


@dataclass
class _Rip:
    """What :func:`_read` gathers from a rip folder."""

    manifest: dict  # type: ignore[type-arg]
    split: dict  # type: ignore[type-arg]
    sheet: Path
    tracks: int
    source: Path | None
    copies: list[Path]


def inspect(folder: Path) -> Finding:
    """What ``folder``'s rip holds of the first track's pregap file (see :class:`Finding`)."""
    try:
        rip = _read(folder)
    except _NotReference as reason:
        return Finding(folder, "notReference", str(reason))
    except DiscError as error:
        return Finding(folder, "problem", str(error))
    notices = [d / NOTICE_FILENAME for d in (folder, rip.sheet.parent) if not (d / NOTICE_FILENAME).is_file()]
    status, reason, copy = _status(folder, rip)
    return Finding(folder, status, reason, rip.source, copy, notices)


class _NotReference(Exception):
    """The folder has no bincue-split copy to hold the file."""


def _read(folder: Path) -> _Rip:
    try:
        manifest = json.loads((folder / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise DiscError(f"cannot read {MANIFEST_NAME}: {error}") from None
    if not isinstance(manifest, dict) or manifest.get("manifest") != MANIFEST_VERSION or not isinstance(manifest.get("outputs"), list):
        raise DiscError(f"{MANIFEST_NAME} is not a version {MANIFEST_VERSION} manifest")
    split = next((o for o in manifest["outputs"] if isinstance(o, dict) and o.get("format") == SPLIT), None)
    if split is None:
        raise _NotReference(f"the manifest lists no {SPLIT} copy")
    entry = split.get("entry")
    sheet = folder / entry if isinstance(entry, str) else None
    if sheet is None or not sheet.is_file() or not sheet.resolve().is_relative_to((folder / SPLIT).resolve()):
        raise _NotReference(f"the {SPLIT} copy's cue sheet ({entry}) is not in {SPLIT}/")
    tracks = read_cue(sheet).tracks
    named = {t.source.resolve() for t in tracks}
    copies = [p for p in pregap.candidates(sheet) if p.is_file() and p.resolve() not in named]
    source_record = manifest.get("source")
    dump = source_record.get("dump") if isinstance(source_record, dict) else None
    source = None
    if isinstance(dump, str) and dump.lower().endswith(".cue") and (folder / dump).is_file():
        dump_sheet = folder / dump
        dumped = {t.source.resolve() for t in read_cue(dump_sheet).tracks}
        source = next((p for p in pregap.candidates(dump_sheet) if p.is_file() and p.resolve() not in dumped), None)
    return _Rip(manifest, split, sheet, len(tracks), source, copies)


def _recorded(rip: _Rip) -> tuple[dict | None, dict | None]:  # type: ignore[type-arg]
    """The copy's ``firstTrackPregap`` and the ``files`` entry it names, either None when absent."""
    lead = rip.split.get("firstTrackPregap")
    if not isinstance(lead, dict):
        return None, None
    entry = next((f for f in rip.split.get("files") or [] if isinstance(f, dict) and f.get("path") == lead.get("file")), None)
    return lead, entry


def _status(folder: Path, rip: _Rip) -> tuple[str, str | None, Path | None]:
    lead, entry = _recorded(rip)
    if len(rip.copies) > 1:
        return "problem", f"{SPLIT}/ holds both {rip.copies[0].name} and {rip.copies[1].name}", rip.copies[0]
    copy = rip.copies[0] if rip.copies else None
    expected = rip.sheet.with_name(pregap.file_name(rip.sheet.stem, rip.tracks))
    if copy is not None and copy.name != expected.name:
        return "problem", f"{SPLIT}/ holds {copy.name}, and a copy of {rip.tracks} tracks names it {expected.name}", copy
    if lead is not None:
        if entry is None:
            return "problem", f"the manifest's firstTrackPregap names {lead.get('file')}, which its {SPLIT} files do not list", copy
        if copy is None:
            return "problem", f"the manifest records {entry['path']}, which {SPLIT}/ lacks", expected
        held = file_hashes(copy, folder)
        if (held["size"], held["sha256"]) != (entry.get("size"), entry.get("sha256")):
            return "problem", f"{copy.name} differs from the file the manifest records", copy
        if rip.source is not None and file_hashes(rip.source, folder)["sha256"] != held["sha256"]:
            return "problem", f"{copy.name} differs from archival's {rip.source.name}", copy
        return "complete", None, copy
    source = rip.manifest.get("source")
    if rip.source is not None and isinstance(source, dict) and "firstTrackPregap" in source and source["firstTrackPregap"] is None:
        return (
            "problem",
            f"the archiver that made this rip looked for the pregap file and did not take archival's {rip.source.name} "
            "(redumper did not write it in that dump)",
            copy,
        )
    partial = _partial_record(rip.manifest)
    if partial:
        return "problem", f"the manifest records {partial} but not the {SPLIT} copy's firstTrackPregap", copy
    if rip.source is None:
        if copy is not None:
            return "problem", f"{SPLIT}/ holds {copy.name}, which the manifest does not record, and archival has no pregap file", copy
        return "none", None, None
    refusal = _not_redumpers(rip)
    if refusal:
        return "problem", refusal, copy or expected
    if copy is None:
        return "missing", None, expected
    if file_hashes(copy, folder)["sha256"] != file_hashes(rip.source, folder)["sha256"]:
        return "problem", f"{copy.name} differs from archival's {rip.source.name}", copy
    return "notInManifest", None, copy


def _partial_record(manifest: dict) -> str | None:  # type: ignore[type-arg]
    """Which of the manifest's other pregap records are set, when the copy's is not."""
    source = manifest.get("source")
    redump = manifest.get("redump")
    found = [
        *(["source.firstTrackPregap"] if isinstance(source, dict) and source.get("firstTrackPregap") else []),
        *(["redump.firstTrackPregap"] if isinstance(redump, dict) and redump.get("firstTrackPregap") else []),
    ]
    return " and ".join(found) or None


def _not_redumpers(rip: _Rip) -> str | None:
    """Why archival's file is not one redumper's split wrote in the rip's dump, or None when it is.

    The manifest must record a drive's dump by redumper, the file must be whole raw sectors, and
    redumper's log beside the dump must say the lead-in held data, with one of its counts equal to
    the file's sectors, in the last run that split the dump: a later split that found no data there
    leaves an earlier split's file in place. Without the log, the warnings the manifest took from it
    are read instead.
    """
    assert rip.source is not None
    source = rip.manifest.get("source")
    if not isinstance(source, dict) or source.get("kind") != "drive" or source.get("backend") != "redumper":
        return f"archival's {rip.source.name} is not redumper's: the manifest records no redumper dump from a drive"
    size = rip.source.stat().st_size
    if size == 0 or size % RAW_SECTOR:
        return f"archival's {rip.source.name} is {size} bytes, not whole {RAW_SECTOR}-byte sectors"
    sectors = size // RAW_SECTOR
    log = rip.source.parent / f"{Path(str(source.get('dump'))).stem}.log"
    if log.is_file():
        lines = _last_split(log.read_text(encoding="utf-8", errors="replace"))
    else:
        analysis = source.get("discAnalysis")
        warnings = analysis.get("warnings") if isinstance(analysis, dict) else None
        lines = [w for w in warnings or [] if isinstance(w, str)]
    counts = {int(n) for line in lines for match in _LEAD_IN.finditer(line) for n in match.groups()}
    if not counts:
        return (
            f"archival's {rip.source.name} is not known to be redumper's: "
            + (f"the last split in {log.name}" if log.is_file() else f"the manifest's discAnalysis ({log.name} is missing)")
            + " does not say the lead-in held data"
        )
    if sectors not in counts:
        return (
            f"archival's {rip.source.name} holds {sectors} sectors, and redumper's log says the lead-in held "
            f"{' or '.join(str(c) for c in sorted(counts))}"
        )
    return None


def _last_split(text: str) -> list[str]:
    """The lines of the last run in a redumper log that split the dump, or every line when no run
    is marked as splitting. Each run opens with a ``=== <date> ===`` line, and its split step with
    ``*** SPLIT``."""
    runs: list[list[str]] = [[]]
    for line in text.splitlines():
        if line.startswith("=== ") and runs[-1]:
            runs.append([])
        runs[-1].append(line)
    split = [run for run in runs if any(line.startswith("*** SPLIT") for line in run)]
    return split[-1] if split else [line for run in runs for line in run]


@dataclass
class Added:
    """What :func:`add` wrote, or with ``dry_run`` would write."""

    finding: Finding
    copied: bool
    fields: list[str]
    record: dict[str, object]
    notices: list[Path]

    def as_json(self) -> dict[str, object]:
        """The addition as a report entry."""
        return {
            **self.finding.as_json(),
            "copied": self.copied,
            "fields": self.fields,
            "record": self.record,
            "noticesWritten": [p.relative_to(self.finding.folder).as_posix() for p in self.notices],
        }


class Refused(DiscError):
    """:func:`add` will not change the rip; the message says why."""


def add(folder: Path, log: Log, *, dry_run: bool = False, now: Callable[[], datetime.datetime] | None = None) -> Added:
    """Copy archival's first track's pregap file into ``folder``'s ``bincue-split`` copy and record it.

    Adds what a rip by this version writes: the copy's ``files`` entry, ``firstTrackPregap``, note
    and ``verification.compared`` item, the note of every other copy, ``source.firstTrackPregap``
    and, when the manifest has a Redump comparison, ``redump.firstTrackPregap``; and appends a
    record of the change to the manifest's ``inPlaceUpdates``. Every other byte of
    ``rip-manifest.json`` stays as it was, line endings included. Writes the personal-use notice
    into the folder and the copy's folder when either lacks it.

    Raises :class:`Refused` unless :func:`inspect` finds ``missing`` or ``notInManifest``, or when
    the manifest is not laid out as the archiver writes it, so that adding fields would change
    other bytes. The copied file is compared with archival's, and the new manifest with the copy as
    ``check --manifest`` compares them, before the manifest is replaced. ``dry_run`` checks the same
    and writes nothing.
    """
    finding = inspect(folder)
    if finding.status not in ADDABLE:
        raise Refused(f"{folder.name}: {finding.reason or 'nothing to add: ' + finding.status}")
    assert finding.source is not None and finding.copy is not None
    path = folder / MANIFEST_NAME
    raw = path.read_bytes()
    text, ascii_only = _layout(raw, path)
    manifest = json.loads(text)
    source_hashes = file_hashes(finding.source, folder)
    sectors = int(source_hashes["size"]) // RAW_SECTOR  # type: ignore[call-overload]
    copy_path = finding.copy.relative_to(folder).as_posix()
    copied = finding.status == "missing"
    stamp = (now or (lambda: datetime.datetime.now(datetime.UTC)))().isoformat(timespec="seconds")
    fields = _add_fields(manifest, finding.source.name, copy_path, sectors, source_hashes)
    record: dict[str, object] = {
        "tool": {"name": "dinorefurb-disc-archiver", "version": package_version()},
        "date": stamp,
        "change": "firstTrackPregap",
        "detail": (
            f"copied archival/{finding.source.name}, which redumper's split wrote in the rip's dump, into {copy_path}"
            if copied
            else f"recorded {copy_path}, already in the copy and equal to archival/{finding.source.name}"
        ),
        "source": source_hashes,
        "copy": copy_path,
        "fields": fields,
    }
    updates = manifest.get(UPDATES)
    if updates is None:
        manifest[UPDATES] = [record]
    elif isinstance(updates, list):
        updates.append(record)
    else:
        raise Refused(f"{folder.name}: the manifest's {UPDATES} is not a list")
    new_text = _with_endings(text, json.dumps(manifest, indent=2, ensure_ascii=ascii_only))
    if dry_run:
        _verify(folder, manifest, finding.source)
        log(f"{folder.name}: would {'copy ' + finding.source.name + ' to ' if copied else 'record '}{copy_path} and add {', '.join(fields)}")
        return Added(finding, copied, fields, record, finding.notices_missing)
    if copied:
        shutil.copyfile(finding.source, finding.copy)
    try:
        if {**file_hashes(finding.copy, folder), "path": None} != {**source_hashes, "path": None}:
            raise Refused(f"{folder.name}: {copy_path} differs from archival/{finding.source.name} after copying")
        _verify(folder, manifest, None)
    except BaseException:
        if copied:
            finding.copy.unlink(missing_ok=True)
        raise
    written = new_text.encode("utf-8")
    _replace(path, written)
    if path.read_bytes() != written:
        raise DiscError(f"{path} does not hold what was written")
    load_manifest(path)
    notices = [write_notice(n.parent) for n in finding.notices_missing]
    log(f"{folder.name}: {'copied ' + finding.source.name + ' to ' if copied else 'recorded '}{copy_path} and added {', '.join(fields)}")
    return Added(finding, copied, fields, record, notices)


def _layout(raw: bytes, path: Path) -> tuple[str, bool]:
    """The manifest's text and whether it escapes characters outside ASCII. Raises
    :class:`Refused` when ``json.dumps`` with an indent of 2, as the archiver writes it, would not
    give back the same text, line endings aside."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise Refused(f"{path} is not UTF-8: {error}") from None
    body = "\n".join(line.rstrip("\r\n") for line in text.splitlines(keepends=True))
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as error:
        raise Refused(f"cannot read {path}: {error}") from None
    for ascii_only in (True, False):
        if json.dumps(parsed, indent=2, ensure_ascii=ascii_only) == body:
            return text, ascii_only
    raise Refused(
        f"{path} is not laid out as the archiver writes a manifest (two-space indent, one key per line), so "
        "fields cannot be added without changing other bytes"
    )


def _with_endings(old: str, new: str) -> str:
    """``new``, the manifest's lines with fields added, with each line ending as in ``old``: a
    line left as it was keeps its own ending (the last one none, if it had none), and a new or
    changed line takes the ending most of ``old``'s lines have."""
    old_lines = old.splitlines(keepends=True)
    old_bodies = [line.rstrip("\r\n") for line in old_lines]
    old_endings = [line[len(body) :] for line, body in zip(old_lines, old_bodies, strict=True)]
    common = "\r\n" if old_endings.count("\r\n") * 2 > len(old_endings) else "\n"
    new_bodies = new.split("\n")
    endings = [common] * len(new_bodies)
    for tag, i1, i2, j1, _ in difflib.SequenceMatcher(a=old_bodies, b=new_bodies, autojunk=False).get_opcodes():
        if tag == "equal":
            endings[j1 : j1 + i2 - i1] = old_endings[i1:i2]
    if old_endings and old_bodies[-1] == new_bodies[-1]:
        endings[-1] = old_endings[-1]
    return "".join(body + ending for body, ending in zip(new_bodies, endings, strict=True))


def _insert(mapping: dict, key: str, value: object, after: tuple[str, ...]) -> dict:  # type: ignore[type-arg]
    """``mapping`` with ``key`` set to ``value`` after the last of the keys ``after`` it holds, or
    at the end when it holds none. A value ``key`` already has is replaced. The order of the other
    keys is kept."""
    present = [k for k in after if k in mapping and k != key]
    if not present:
        return {**mapping, key: value}
    result = {}
    for existing, item in mapping.items():
        if existing == key:
            continue
        result[existing] = item
        if existing == present[-1]:
            result[key] = value
    return result


def _add_fields(manifest: dict, origin: str, copy: str, sectors: int, hashes: dict) -> list[str]:  # type: ignore[type-arg]
    """Add the fields a rip by this version writes for the file to ``manifest``; return their paths."""
    added = []
    outputs = manifest["outputs"]
    split_index = next(i for i, o in enumerate(outputs) if isinstance(o, dict) and o.get("format") == SPLIT)
    split = outputs[split_index]
    split["files"].append({"path": copy, **{k: v for k, v in hashes.items() if k != "path"}})
    added.append(f"outputs[{SPLIT}].files")
    split.setdefault("notes", []).append(pregap.copy_note(Path(copy).name, origin, sectors))
    added.append(f"outputs[{SPLIT}].notes")
    lead = {"file": copy, "sectors": sectors, "first": -sectors, "origin": origin}
    # A rip writes it after the notes, listing and subchannel, just before the verification.
    keys = list(split)
    outputs[split_index] = split = _insert(split, "firstTrackPregap", lead, tuple(keys[: keys.index("verification")] if "verification" in keys else keys))
    added.append(f"outputs[{SPLIT}].firstTrackPregap")
    verification = split.get("verification")
    if isinstance(verification, dict) and isinstance(verification.get("compared"), list):
        verification["compared"].append(pregap.compared_item(Path(copy).name))
        added.append(f"outputs[{SPLIT}].verification.compared")
    for output in outputs:
        if isinstance(output, dict) and output is not split and isinstance(output.get("notes"), list):
            output["notes"].append(pregap.other_format_note(origin, sectors, f"{copy} holds it."))
            added.append(f"outputs[{output.get('format')}].notes")
    record = {"file": origin, "size": hashes["size"], "sectors": sectors, "first": -sectors}
    # A rip writes source's keys in this order; firstTrackPregap follows the last of them the manifest holds.
    manifest["source"] = _insert(manifest["source"], "firstTrackPregap", record, ("dpm", "subchannel", "subchannelRefine"))
    added.append("source.firstTrackPregap")
    if isinstance(manifest.get("redump"), dict):
        manifest["redump"]["firstTrackPregap"] = {"path": copy, "size": hashes["size"], "sectors": sectors}
        added.append("redump.firstTrackPregap")
    return added


def _verify(folder: Path, manifest: dict, stand_in: Path | None) -> None:  # type: ignore[type-arg]
    """Compare the pregap file beside the copy's cue sheet with what ``manifest`` records, as
    ``check --manifest`` does (see ``pipeline.pregap_against_manifest``). A dry run, which has not
    copied the file, gives archival's as ``stand_in``."""
    split = next(o for o in manifest["outputs"] if isinstance(o, dict) and o.get("format") == SPLIT)
    sheet = folder / split["entry"]
    with tempfile.TemporaryDirectory() as work, open_source(sheet, Path(work), lambda _: None, pregap_file=stand_in is None) as disc:
        if stand_in is not None:
            disc.first_track_pregap = pregap.PregapFile(stand_in, stand_in.stat().st_size)
        compared = pregap_against_manifest(disc, manifest)
    if compared is None or compared["status"] != "matched":
        raise Refused(f"{folder.name}: the new manifest does not match the copy's pregap file: {compared}")


def _replace(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` through a file beside it, so a failed write leaves the old file whole."""
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def findings_report(findings: list[Finding]) -> Iterator[str]:
    """One line for each finding that needs something done, for the log."""
    for finding in findings:
        if finding.status in ("complete", "none"):
            continue
        detail = finding.reason or (
            f"archival/{finding.source.name if finding.source else '?'} is not in {SPLIT}/"
            if finding.status == "missing"
            else f"{finding.copy.name if finding.copy else '?'} is not in the manifest"
        )
        yield f"{finding.folder.name}: {finding.status}: {detail}"
