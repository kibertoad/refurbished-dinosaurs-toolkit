"""Add what the drive found in the first track's pregap to rips made before the archiver kept it.

redumper's ``.state``, ``.scram`` and ``.log`` in a rip's ``archival`` say it (see ``pregapread``),
so no disc is needed. :func:`inspect` says whether a rip's ``bincue-split`` copy and manifest hold
the record, and :func:`add` writes ``<name>.pregap.json`` beside the copy's cue sheet and records
it in ``rip-manifest.json`` as a rip by this version does, changing nothing else there.
"""

from __future__ import annotations

import datetime
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import pregapread
from .backfill import SPLIT, UPDATES, Refused, _insert, _layout, _NotReference, _read, _replace, _Rip, _with_endings
from .cue import read_cue
from .disc import DiscError
from .notice import NOTICE_FILENAME, write_notice
from .pipeline import MANIFEST_NAME, file_hashes, load_manifest, package_version
from .pregapread import PregapRead
from .tools import Log

ADDABLE = ("missing", "notInManifest")


@dataclass
class Finding:
    """What :func:`inspect` found in one rip folder.

    ``status`` is one of:

    - ``complete``: the copy holds the record, and the manifest records the same.
    - ``missing``: the dump's files say what the drive found, and neither the copy nor the manifest does.
    - ``notInManifest``: the copy holds the record the dump's files give, and the manifest does not.
    - ``unknown``: neither has it, and the dump's files do not say it; ``reason`` says why.
    - ``problem``: something :func:`add` refuses to settle; ``reason`` says what.
    - ``notReference``: the folder has no ``bincue-split`` copy to hold it; ``reason`` says why.

    ``read`` is the record, from the dump's files or, for ``complete``, from the copy.
    """

    folder: Path
    status: str
    reason: str | None = None
    copy: Path | None = None
    read: PregapRead | None = None
    safedisc: str | None = None
    # For a manifest that records an image as its source: why the dump's files count as that image's.
    evidence: str | None = None
    # What redumper's steps after the dump found on the disc, for the SafeDisc note.
    analysis: object = None

    def as_json(self) -> dict[str, object]:
        """The finding as a report entry; the copy's path is relative to the rip folder."""
        return {
            "folder": str(self.folder),
            "status": self.status,
            "reason": self.reason,
            "copy": None if self.copy is None else self.copy.relative_to(self.folder).as_posix(),
            "record": None if self.read is None else self.read.content(),
            "safeDisc": self.safedisc,
            "evidence": self.evidence,
        }


def inspect(folder: Path) -> Finding:
    """What ``folder``'s rip says the drive found in the first track's pregap (see :class:`Finding`)."""
    try:
        return _inspect(folder, _read(folder))
    except OSError as error:
        return Finding(folder, "problem", f"a file cannot be read: {error}")
    except _NotReference as reason:
        return Finding(folder, "notReference", str(reason))
    except DiscError as error:
        return Finding(folder, "problem", str(error))


def _inspect(folder: Path, rip: _Rip) -> Finding:
    copy = pregapread.sidecar_path(rip.sheet)
    source = rip.manifest.get("source")
    source = source if isinstance(source, dict) else {}
    analysis = source.get("discAnalysis")
    evidence = None

    def finding(status: str, reason: str | None = None, read: PregapRead | None = None) -> Finding:
        return Finding(folder, status, reason, copy, read, pregapread.safedisc_note(read, analysis), evidence, analysis)

    held = pregapread.load(copy) if copy.is_file() else None
    recorded = rip.split.get("firstTrackPregapRead")
    if isinstance(recorded, dict):
        name = copy.relative_to(folder).as_posix()
        entry = next((f for f in rip.split.get("files") or [] if isinstance(f, dict) and f.get("path") == name), None)
        if recorded.get("file") != name or entry is None:
            return finding("problem", f"the manifest's firstTrackPregapRead does not name {name} among its {SPLIT} files")
        if held is None:
            return finding("problem", f"the manifest records {name}, which {SPLIT}/ lacks")
        hashes = file_hashes(copy, folder)
        if (hashes["size"], hashes["sha256"]) != (entry.get("size"), entry.get("sha256")):
            return finding("problem", f"{copy.name} differs from the file the manifest records")
        if any(recorded.get(k) != v for k, v in held.content().items()):
            return finding("problem", f"{copy.name} differs from the manifest's firstTrackPregapRead")
        found = finding("complete", read=held)
        record = source.get("firstTrackPregapRead")
        if isinstance(record, dict):
            found.safedisc = record.get("safeDisc")
        return found
    try:
        if source.get("kind") == "image":
            matched = _from_raw_files(folder, rip)
            read, evidence = matched.read, matched.evidence
            analysis = analysis or matched.analysis
        else:
            read = _from_archival(folder, rip, source)
    except pregapread.PregapReadUnknown as reason:
        if held is not None:
            return finding("problem", f"{SPLIT}/ holds {copy.name}, which the manifest does not record: {reason}")
        return finding("unknown", str(reason))
    if held is None:
        return finding("missing", read=read)
    if copy.read_bytes() != read.text().encode("utf-8"):
        return finding("problem", f"{copy.name} differs from what {read.origin} says", read)
    return finding("notInManifest", read=read)


def _from_raw_files(folder: Path, rip: _Rip) -> pregapread.Matched:
    """The record of a rip whose manifest names an image as its source, as one does whose image was
    repaired or converted by hand after the dump: from redumper's files in ``archival``, once they
    prove to be of the copy's disc."""
    states = sorted((folder / "archival").glob("*.state"))
    if len(states) != 1:
        raise pregapread.PregapReadUnknown(
            f"the manifest records an image as the source, and archival/ holds {len(states) or 'no'} redumper .state "
            f"{'files' if states else 'file'}"
        )
    return pregapread.from_raw_files(states[0].with_suffix(".cue"), read_cue(rip.sheet))


def _from_archival(folder: Path, rip: _Rip, source: dict) -> PregapRead:  # type: ignore[type-arg]
    if source.get("kind") != "drive" or source.get("backend") != "redumper":
        raise pregapread.PregapReadUnknown("the manifest records no redumper dump from a drive")
    dump = source.get("dump")
    if not isinstance(dump, str) or not dump.lower().endswith(".cue") or not (folder / dump).is_file():
        raise pregapread.PregapReadUnknown(f"the dump's cue sheet ({dump}) is not there")
    dumped = read_cue(folder / dump)
    read = pregapread.from_dump(folder / dump, dumped)
    length = read_cue(rip.sheet).tracks[0].length
    if read.track1_sectors != length:
        raise DiscError(f"track 1 has {read.track1_sectors} sectors in the dump and {length} in the {SPLIT} copy")
    return read


@dataclass
class Added:
    """What :func:`add` wrote, or with ``dry_run`` would write."""

    finding: Finding
    written: bool
    fields: list[str]
    notices: list[Path]

    def as_json(self) -> dict[str, object]:
        """The addition as a report entry."""
        return {
            **self.finding.as_json(),
            "written": self.written,
            "fields": self.fields,
            "noticesWritten": [p.relative_to(self.finding.folder).as_posix() for p in self.notices],
        }


def add(folder: Path, log: Log, *, dry_run: bool = False, now: Callable[[], datetime.datetime] | None = None) -> Added:
    """Write the record beside ``folder``'s ``bincue-split`` cue sheet and into its manifest.

    The manifest gains what a rip by this version writes: the copy's ``files`` entry, note,
    ``firstTrackPregapRead`` and ``verification.compared`` item, the note of every other copy and
    ``source.firstTrackPregapRead``; and an entry in ``inPlaceUpdates``. Every other byte stays as it
    was. ``dry_run`` checks the same and writes nothing.

    Raises :class:`Refused` unless :func:`inspect` finds ``missing`` or ``notInManifest``, or when
    the manifest is not laid out as the archiver writes it.
    """
    finding = inspect(folder)
    if finding.status not in ADDABLE:
        raise Refused(f"{folder.name}: {finding.reason or 'nothing to add: ' + finding.status}")
    assert finding.copy is not None and finding.read is not None
    path = folder / MANIFEST_NAME
    text, ascii_only = _layout(path.read_bytes(), path)
    manifest = json.loads(text)
    updates = manifest.setdefault(UPDATES, [])
    if not isinstance(updates, list):
        raise Refused(f"{folder.name}: the manifest's {UPDATES} is not a list")
    name = finding.copy.relative_to(folder).as_posix()
    writes = finding.status == "missing"
    notices = [d / NOTICE_FILENAME for d in (folder, finding.copy.parent) if not (d / NOTICE_FILENAME).is_file()]
    done = f"{'write' if writes else 'record'} {name}"
    if writes and not dry_run:
        finding.read.write(finding.copy)
    try:
        # A dry run has no file to hash, so its manifest, which is not written, lacks the hashes.
        hashes = {"path": name} if dry_run and writes else file_hashes(finding.copy, folder)
        fields = _add_fields(manifest, finding.read, name, hashes, finding.analysis)
        updates.append(
            {
                "tool": {"name": "dinorefurb-disc-archiver", "version": package_version()},
                "date": (now or (lambda: datetime.datetime.now(datetime.UTC)))().isoformat(timespec="seconds"),
                "change": "firstTrackPregapRead",
                "detail": f"{'wrote' if writes else 'recorded'} {name}, which says what the drive found in the first "
                f"track's pregap, from archival's {finding.read.origin}"
                + (f". The manifest's source is an image: {finding.evidence}" if finding.evidence else ""),
                "copy": name,
                "fields": fields,
            }
        )
        if dry_run:
            log(f"{folder.name}: would {done} ({finding.read.describe()}) and add {', '.join(fields)}")
            return Added(finding, writes, fields, notices)
        data = _with_endings(text, json.dumps(manifest, indent=2, ensure_ascii=ascii_only)).encode("utf-8")
        if pregapread.load(finding.copy).content() != finding.read.content():
            raise DiscError(f"{finding.copy} does not hold what was written")
        _replace(path, data)
    except BaseException:
        if writes and not dry_run:
            finding.copy.unlink(missing_ok=True)
        raise
    load_manifest(path)
    if (after := inspect(folder)).status != "complete":
        raise DiscError(f"{folder.name}: the record was added, and the rip is {after.status}: {after.reason}")
    for notice in notices:
        write_notice(notice.parent)
    log(f"{folder.name}: {'wrote' if writes else 'recorded'} {name} ({finding.read.describe()}) and added {', '.join(fields)}")
    return Added(finding, writes, fields, notices)


def _add_fields(manifest: dict, read: PregapRead, name: str, hashes: dict, analysis: object) -> list[str]:  # type: ignore[type-arg]
    """Add the fields a rip by this version writes for the record to ``manifest``; return their paths."""
    outputs = manifest["outputs"]
    index = next(i for i, o in enumerate(outputs) if isinstance(o, dict) and o.get("format") == SPLIT)
    split = outputs[index]
    split["files"].append(hashes)
    split.setdefault("notes", []).append(pregapread.copy_note(Path(name).name, read))
    # A rip writes it just before the verification.
    keys = list(split)
    before = keys[: keys.index("verification")] if "verification" in keys else keys
    outputs[index] = split = _insert(split, "firstTrackPregapRead", {"file": name, **read.content()}, tuple(before))
    added = [f"outputs[{SPLIT}].{field}" for field in ("files", "notes", "firstTrackPregapRead")]
    verification = split.get("verification")
    if isinstance(verification, dict) and isinstance(verification.get("compared"), list):
        verification["compared"].append(pregapread.compared_item(Path(name).name))
        added.append(f"outputs[{SPLIT}].verification.compared")
    for output in outputs:
        if isinstance(output, dict) and output is not split and isinstance(output.get("notes"), list):
            output["notes"].append(pregapread.other_format_note(f"{name} holds it."))
            added.append(f"outputs[{output.get('format')}].notes")
    source = manifest["source"]
    record = pregapread.source_record(read, None, analysis)
    manifest["source"] = _insert(
        source, "firstTrackPregapRead", record, ("dpm", "subchannel", "subchannelRefine", "firstTrackPregap")
    )
    return [*added, "source.firstTrackPregapRead"]
