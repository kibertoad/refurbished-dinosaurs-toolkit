"""The ``disc-archiver`` command."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from . import backends, backfill, backfillread, drives, pregapread, qseek, redump, redumper, tools
from .disc import DiscError
from .dpmmeasure import Settings
from .formats import FORMAT_IDS, FORMATS
from .notice import NOTICE
from .pipeline import (
    DPM_MODES,
    QSEEK_MODES,
    DifferentDisc,
    archive,
    check_against_manifest,
    dpm_summary,
    fingerprint,
    load_manifest,
    manifest_ok,
    measure_dpm_separately,
    measure_qseek_separately,
    open_source,
    package_version,
    profile_paths,
    redump_check,
    reference_backend,
)
from .profile import ALL, BUILTIN_PROFILES, RECOMMENDED, REFERENCE, check_profile, load_profile

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_MISMATCH = 3

EPILOG = f"""\
exit codes: {EXIT_OK} done and verified; {EXIT_FAILED} failed; {EXIT_USAGE} usage error or notice not
accepted; {EXIT_MISMATCH} a profile check failed, a written format differs from its source, a
checked copy is not identified as its manifest's disc, --dat found the copy mismatched with
the DAT's game, a rip's data errors remain in a file, in too many sectors to read again, or
where the file system could not say, dpm or qseek found another disc in the drive than the
dump's, or backfill-pregap or backfill-pregap-read found a rip it has to add to or refuses.

Copies are for your own archive and your own restoration runtime only. Never share them.
Run "disc-archiver notice" to read the full notice."""


def _log(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _log_pregap_against_manifest(compared: dict[str, object] | None, copy: str) -> None:
    """Say when the copy's first track's pregap file or record differs from the manifest's or is not there.

    The exit code leaves the file out, as ``identified`` does, since another drive's copy of the
    disc may read that area differently. A copy moved between machines should still hold the
    manifest's file byte for byte, and the protections that read those sectors fail without it.
    """
    if compared is None or compared["status"] not in ("differs", "missing"):
        return
    if compared["status"] == "differs":
        _log(f"pregap: {compared['file']} differs from the manifest's {compared['manifestFile']}; the exit code leaves it out.")
    else:
        _log(f"pregap: the manifest records {compared['manifestFile']}, and no such file is beside {copy}; the exit code leaves it out.")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="disc-archiver",
        description="Make personal archival copies of game discs you own, in several image formats.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {package_version()}")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("notice", help="print the personal-use notice")
    commands.add_parser("formats", help="list the output formats, most complete first")
    commands.add_parser("tools", help="list the backends, the programs they need and the drives found")
    install = commands.add_parser("install-redumper", help="download the pinned redumper release now")
    install.add_argument("--force", action="store_true", help="download it again even if it is already there")

    def dat_option(sub: argparse.ArgumentParser, compared: str) -> None:
        sub.add_argument(
            "--dat",
            type=Path,
            help=f"a Redump DAT you downloaded from redump.org (.dat or its .zip) to compare {compared} with; "
            "never downloaded by the archiver",
        )

    def dpm_settings(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--dpm-retry-on-load", action="store_true", help="restart DPM once after sustained high CPU use",
        )
        sub.add_argument("--dpm-force", action="store_true", help="measure DPM at once even when the host CPU is busy, without waiting for it to be idle")
        sub.add_argument("--dpm-speed", type=int, default=Settings.speed, metavar="X", help="read speed of the DPM measurement, 1 to 16 (default 4)")
        sub.add_argument(
            "--dpm-resolution", type=int, default=Settings.resolution, metavar="SECTORS", help="sectors between DPM entries (default 50)"
        )
        sub.add_argument(
            "--dpm-passes", type=int, default=Settings.passes, metavar="N", help="passes over the disc, compared for the jitter (default 2)"
        )

    def repeats_option(sub: argparse.ArgumentParser, flag: str) -> None:
        sub.add_argument(
            flag,
            dest="qseek_repeats",
            type=int,
            default=qseek.DEFAULT_REPEATS,
            metavar="N",
            help=f"times the Q timing reads its pattern, 1 to {qseek.MAXIMUM_REPEATS} (default {qseek.DEFAULT_REPEATS})",
        )

    def common(sub: argparse.ArgumentParser) -> None:
        dat_option(sub, "the bincue-split copy, which is then written too,")
        sub.add_argument("--output", required=True, type=Path, help="directory to write the copy into")
        sub.add_argument("--name", help="base file name of the images")
        sub.add_argument(
            "--format",
            action="append",
            dest="formats",
            metavar="FORMAT",
            help=f"a format to write; repeat for several. One of {', '.join(FORMAT_IDS)}, "
            "'recommended' (the profile's choice, the default), 'reference' (bincue-split and files from "
            "redumper's dump, for a golden-reference copy) or 'all'",
        )
        sub.add_argument(
            "--profile",
            default="any",
            help=f"a restoration's disc profile file, or one of {', '.join(BUILTIN_PROFILES)}",
        )
        sub.add_argument(
            "--accept-personal-use",
            action="store_true",
            help="confirm you own the disc and will never share the copy (required)",
        )

    rip = commands.add_parser("rip", help="copy a disc from a drive, then write the chosen formats")
    rip.add_argument("--drive", required=True, help="the drive: E: on Windows, /dev/sr0 on Linux")
    rip.add_argument(
        "--backend",
        default="auto",
        help="auto (the best installed), " + ", ".join(b.id for b in backends.BACKENDS),
    )
    rip.add_argument("--backend-arg", action="append", default=[], help="an extra argument for the backend program")
    rip.add_argument(
        "--no-download",
        action="store_true",
        help="never download redumper; auto falls back to cdrdao, then to the data track copy, "
        "and a missing redumper stops a 'reference' copy",
    )
    rip.add_argument(
        "--read-offset",
        type=int,
        metavar="SAMPLES",
        help="the drive's read offset, as AccurateRip lists it; corrects the audio of a cdrdao dump "
        "(--backend cdrdao only: redumper corrects the offset itself)",
    )
    rip.add_argument(
        "--dpm",
        choices=DPM_MODES,
        default="auto",
        help="time reads to measure where the sectors lie on the disc (DPM), for protections that check it: "
        "auto (when redumper finds SecuROM 4.8 or later), always (for StarForce, ProtectCD or CD-Cops, which "
        "redumper does not detect) or never. Windows only",
    )
    dpm_settings(rip)
    rip.add_argument(
        "--qseek",
        choices=QSEEK_MODES,
        default="auto",
        help="time reads where the subchannel read from the disc has Q frames that give other sectors' addresses, "
        "which a drive seeking by Q hunts over: auto (whenever the dump's subchannel has such a zone) or never. "
        "Windows only",
    )
    repeats_option(rip, "--qseek-repeats")
    rip.add_argument(
        "--refine-subchannel",
        dest="subchannel_retries",
        type=int,
        default=0,
        metavar="N",
        help="once the disc is copied, have redumper read the sectors whose subchannel Q failed its CRC again, up to N "
        f"times each (1 to {backends.SUBCHANNEL_RETRIES_MAX}), and write the cue sheet again from what it read. redumper "
        "only; skipped while data errors remain",
    )
    common(rip)

    convert = commands.add_parser("convert", help="write the chosen formats from a copy you already have")
    convert.add_argument("--input", required=True, type=Path, help="a .cue, .iso, .ccd, .chd, .mds or .nrg file")
    convert.add_argument(
        "--subchannel-from",
        action="append",
        type=Path,
        default=[],
        metavar="CUE",
        help="the cue sheet of another dump of the same disc, with the subchannel read from the disc beside it; repeat "
        "for several. The copies carry one subchannel merged from --input's and theirs: where --input's Q fails its "
        "CRC, a sector takes another dump's entry. Refused unless every dump holds the same tracks and sectors",
    )
    common(convert)

    check = commands.add_parser(
        "check", help="print a copy's fingerprint and check it against a profile, and against a manifest if given"
    )
    check.add_argument("--input", required=True, type=Path, help="a .cue, .iso, .ccd, .chd, .mds or .nrg file")
    check.add_argument("--profile", default="any", help="a disc profile file or a built-in profile")
    check.add_argument(
        "--manifest",
        type=Path,
        help="a rip-manifest.json: the copy's data track must match it exactly, and each audio track "
        "exactly or at a shift within the fingerprint's tolerance",
    )
    dat_option(check, "the cue sheet and its track files")

    dpm = commands.add_parser(
        "dpm",
        help="measure the DPM of a disc dumped before, in any drive, and keep it beside the dump for convert",
        description="Time reads of the disc in --drive to measure where its sectors lie (DPM), as a rip does, for a "
        "dump made before: one ripped with --dpm never, one whose measurement was refused, or one to measure again in "
        "a drive that reads the disc better. The disc in the drive is first checked against the dump: its table of "
        "contents and sectors spread over its data track. The measurement goes to <name>.dpm.json beside the cue "
        "sheet, which convert reads. Windows only.",
    )
    dpm.add_argument("--drive", required=True, help="the drive holding the disc, such as E:")
    dpm.add_argument("--input", required=True, type=Path, help="the dump's cue sheet: archival/<name>.cue of the rip")
    dpm.add_argument("--replace", action="store_true", help="measure again over a measurement already beside the cue sheet")
    dpm_settings(dpm)

    timing = commands.add_parser(
        "qseek",
        help="time reads where the Q subchannel of a disc dumped before gives other sectors' addresses",
        description="Time single-sector reads of the disc in --drive where the subchannel read from it (redumper's "
        "<name>.subcode beside the cue sheet) has Q frames that give other sectors' addresses, and in control windows "
        "nearby whose Q frames are in place, as a rip does. The disc in the drive is first checked against the dump: "
        "its table of contents and sectors spread over its first data track. Every read goes to <name>.qseek.json "
        "beside the cue sheet. Only reads; Windows only.",
    )
    timing.add_argument("--drive", required=True, help="the drive holding the disc, such as E:")
    timing.add_argument("--input", required=True, type=Path, help="the dump's cue sheet: archival/<name>.cue of the rip")
    timing.add_argument("--replace", action="store_true", help="time it again over a timing already beside the cue sheet")
    timing.add_argument(
        "--at",
        type=int,
        action="append",
        default=[],
        metavar="LBA",
        help="also read the pattern from this sector, which lies in a zone, and from its place in the control; repeat "
        "for several",
    )
    repeats_option(timing, "--repeats")

    fill = commands.add_parser(
        "backfill-pregap",
        help="find rips whose bincue-split copy lacks redumper's first-track pregap file, and add it in place",
        description="Report each rip whose archival/ holds the first track's pregap file that redumper's split wrote "
        "(<name> (Track 0).bin) while its bincue-split copy or rip-manifest.json lacks it, as rips by archivers before "
        "4.16.0 do, and each whose copy holds such a file the manifest does not record or that differs from archival's. "
        "With --add, copy the file into bincue-split and record it in the manifest as a rip by this version does, "
        "changing nothing else in the manifest. Reads only, without --add.",
    )
    fill.add_argument(
        "--input", required=True, type=Path, help="a rip folder (holding rip-manifest.json), or a folder of rip folders"
    )
    fill.add_argument("--add", action="store_true", help="copy the file into each rip that lacks it and record it in the manifest")
    fill.add_argument("--dry-run", action="store_true", help="with --add: check everything and say what would change, writing nothing")
    fill.add_argument(
        "--accept-personal-use",
        action="store_true",
        help="confirm you own the discs and will never share the copies (required by --add)",
    )
    found = commands.add_parser(
        "backfill-pregap-read",
        help="find rips that do not say what the drive found in the first track's pregap, and add it in place from redumper's files",
        description="Report, for each rip, what the drive found in the first track's pregap (LBA -150 to -1) as redumper's "
        "files in archival/ say, and whether the bincue-split copy holds that as <name>.pregap.json. With --add, write the file "
        "beside the copy's cue sheet and record it in rip-manifest.json as a rip by this version does, changing nothing else "
        "there. The disc is not needed. Reads only, without --add.",
    )
    found.add_argument(
        "--input", required=True, type=Path, help="a rip folder (holding rip-manifest.json), or a folder of rip folders"
    )
    found.add_argument("--add", action="store_true", help="write the file into each rip that lacks it and record it in the manifest")
    found.add_argument("--dry-run", action="store_true", help="with --add: check everything and say what would change, writing nothing")
    found.add_argument(
        "--accept-personal-use",
        action="store_true",
        help="confirm you own the discs and will never share the copies (required by --add)",
    )
    return parser


def _backfill_read(arguments: argparse.Namespace) -> int:
    if arguments.dry_run and not arguments.add:
        print("error: --dry-run goes with --add; without --add the command only reads", file=sys.stderr)
        return EXIT_USAGE
    if arguments.add and not arguments.dry_run and not _require_acceptance(arguments):
        return EXIT_USAGE
    single = (arguments.input / backfill.MANIFEST_NAME).is_file()
    # Nothing can be added to a rip whose files do not say it, so "unknown" is settled.
    settled = ("complete", "unknown") if single else ("complete", "unknown", "notReference")
    entries: list[dict[str, object]] = []
    unsettled = False
    for folder in backfill.rip_folders(arguments.input):
        finding = backfillread.inspect(folder)
        if finding.reason is not None:
            _log(f"{folder.name}: {finding.status}: {finding.reason}")
        if finding.evidence is not None:
            _log(f"{folder.name}: the manifest's source is an image: {finding.evidence}")
        if finding.safedisc is not None:
            _log(f"{folder.name}: {finding.safedisc}")
        if not arguments.add or finding.status not in backfillread.ADDABLE:
            entries.append({**finding.as_json(), "result": "unchanged"})
            unsettled = unsettled or finding.status not in settled
            continue
        try:
            added = backfillread.add(folder, _log, dry_run=arguments.dry_run)
        except (DiscError, OSError) as error:
            _log(f"error: {error}")
            entries.append({**finding.as_json(), "result": "refused", "refusal": str(error)})
            unsettled = True
            continue
        entries.append({**added.as_json(), "result": "wouldAdd" if arguments.dry_run else "added"})
    print(json.dumps({"rips": entries}, indent=2))
    return EXIT_MISMATCH if unsettled else EXIT_OK


def _backfill(arguments: argparse.Namespace) -> int:
    if arguments.dry_run and not arguments.add:
        print("error: --dry-run goes with --add; without --add the command only reads", file=sys.stderr)
        return EXIT_USAGE
    if arguments.add and not arguments.dry_run and not _require_acceptance(arguments):
        return EXIT_USAGE
    single = (arguments.input / backfill.MANIFEST_NAME).is_file()
    findings = backfill.survey(arguments.input)
    # A folder of rips may hold some without a bincue-split copy; one rip given alone must have one.
    settled = ("complete", "none") if single else ("complete", "none", "notReference")
    entries: list[dict[str, object]] = []
    unsettled = False
    for finding in findings:
        if not arguments.add or finding.status not in backfill.ADDABLE:
            entries.append({**finding.as_json(), "result": "unchanged"})
            if finding.status not in settled:
                unsettled = True
            continue
        try:
            added = backfill.add(finding.folder, _log, dry_run=arguments.dry_run)
        except DiscError as error:
            _log(f"error: {error}")
            entries.append({**finding.as_json(), "result": "refused", "refusal": str(error)})
            unsettled = True
            continue
        entries.append({**added.as_json(), "result": "wouldAdd" if arguments.dry_run else "added"})
    for line in backfill.findings_report([f for f in findings if not arguments.add or f.status not in backfill.ADDABLE]):
        _log(line)
    print(json.dumps({"rips": entries}, indent=2))
    return EXIT_MISMATCH if unsettled else EXIT_OK


def _settings(arguments: argparse.Namespace) -> Settings:
    return Settings(
        speed=arguments.dpm_speed, resolution=arguments.dpm_resolution, passes=arguments.dpm_passes,
        force_host_load=arguments.dpm_force,
        retry_on_host_load=arguments.dpm_retry_on_load,
    )


def _dpm(arguments: argparse.Namespace) -> int:
    try:
        record = measure_dpm_separately(arguments.drive, arguments.input, _settings(arguments), _log, replace=arguments.replace)
    except DifferentDisc as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_MISMATCH
    print(json.dumps(record, indent=2))
    return EXIT_OK if record["status"] == "measured" else EXIT_FAILED


def _qseek(arguments: argparse.Namespace) -> int:
    try:
        record = measure_qseek_separately(
            arguments.drive, arguments.input, arguments.qseek_repeats, _log, replace=arguments.replace, extra=arguments.at
        )
    except DifferentDisc as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_MISMATCH
    print(json.dumps(record, indent=2))
    return EXIT_OK if record["status"] in ("measured", "none") else EXIT_FAILED


def _dpm_options(arguments: argparse.Namespace) -> dict[str, object]:
    """The arguments of ``archive`` for the reads a rip makes after the dump (DPM, Q timing and subchannel
    rereads); none for convert."""
    if arguments.command != "rip":
        return {}
    return {
        "dpm": arguments.dpm,
        "dpm_settings": _settings(arguments),
        "qseek_mode": arguments.qseek,
        "qseek_repeats": arguments.qseek_repeats,
        "subchannel_retries": arguments.subchannel_retries,
    }


def _formats(requested: list[str] | None) -> list[str] | None:
    """The formats asked for, or None for the profile's recommendation.

    The presets ``all``, ``recommended`` and ``reference`` stay in the list: the recommendation
    depends on the disc, so the pipeline resolves every preset once the disc is read (see
    ``profile.resolve_formats``).
    """
    if not requested:
        return None
    chosen: list[str] = []
    for item in requested:
        if item in FORMAT_IDS or item in (ALL, RECOMMENDED, REFERENCE):
            chosen.append(item)
        else:
            raise DiscError(f"unknown format {item!r}; choose from {', '.join(FORMAT_IDS)}, recommended, reference or all")
    return list(dict.fromkeys(chosen))


def _require_acceptance(arguments: argparse.Namespace) -> bool:
    print(NOTICE, file=sys.stderr)
    if not arguments.accept_personal_use:
        print(
            "Refusing to copy: pass --accept-personal-use to confirm you own this disc and will "
            "never share the copy or anything taken from it.",
            file=sys.stderr,
        )
        return False
    return True


def _report(manifest: dict) -> int:  # type: ignore[type-arg]
    for output in manifest["outputs"]:
        verification = output["verification"]
        print(f"{output['format']}: {verification['status']} -> {output['entry']}")
        for note in output["notes"]:
            print(f"  note: {note}")
        for difference in verification["differences"]:
            print(f"  DIFFERENCE: {difference}")
        for item in verification["notCompared"]:
            print(f"  not compared: {item}")
    for item in manifest["unavailable"]:
        print(f"{item['format']}: not written: {item['reason']}")
    for check in manifest["profile"]["checks"]:
        if not check["matched"]:
            print(f"profile: {check['check']} expected {check['expected']!r}, found {check['found']!r}")
    _report_redump(manifest["redump"])
    _report_data_errors(manifest["source"].get("dataErrors"))
    _report_subchannel(manifest["source"].get("subchannel"))
    if (dpm := dpm_summary(manifest["source"].get("dpm"))) is not None:
        print(f"dpm: {dpm}")
    return EXIT_OK if manifest_ok(manifest) else EXIT_MISMATCH


def _report_subchannel(record: dict | None) -> None:  # type: ignore[type-arg]
    if record is None or record["status"] != "merged":
        return
    merge = record["merge"]
    failing = [sum(t["crcFailing"] for t in dump["tracks"]) for dump in merge["dumps"]]
    after = sum(t["crcFailing"] for t in record["tracks"])
    print(
        f"subchannel: merged from {len(failing)} dumps, Q failing its CRC in {after} sectors "
        f"(each dump alone: {', '.join(str(n) for n in failing)})"
    )


def _report_data_errors(record: dict | None) -> None:  # type: ignore[type-arg]
    if record is None:
        return
    print(
        f"data errors: {record['outcome']}, {record['sectors']} of {record['sectorsBefore']} bad sectors left"
        f"{' after reading them again' if record['refined'] else ''}"
    )
    protection = record.get("protection")
    if protection:
        typical = protection["typicalErrors"]
        expected = f", whose discs have about {typical:,} deliberate ones" if typical is not None else ""
        print(f"  protection: {protection['system']} ({protection['variant']} variant){expected}")
    for item in record["files"] or []:
        print(f"  in {item['path']}: {item['sectors']} sectors")


def _report_redump(report: dict | None) -> None:  # type: ignore[type-arg]
    if report is None:
        return
    game = f" {report['game']!r}" if report["game"] else ""
    print(f"redump: {report['status']}{game} in {report['dat']}")
    for item in report["nameDifferences"]:
        print(f"  name: {item['path']} is {item['datName']!r} in the DAT")
    if report.get("cueSheetChanges"):
        print(f"  cue sheet: equals the DAT's after changing its {', '.join(report['cueSheetChanges'])}")
    for difference in report["differences"]:
        print(f"  {difference}")
    if nearest := redump.candidates_summary(report):
        print(f"  {nearest}")


def _tools() -> int:
    for backend in backends.BACKENDS:
        missing = backend.missing()
        print(f"{backend.id}: {'ready' if not missing else 'needs ' + ', '.join(missing)} - {backend.description}")
    pin = redumper.load_pin()
    if redumper.installed_bin(pin):
        print(f"  redumper {pin.tag} downloaded to {redumper.install_dir(pin)}")
    elif redumper.can_download(pin):
        print(f"  redumper {pin.tag} for {redumper.platform_key()} is downloaded on first use (or: disc-archiver install-redumper)")
    else:
        print(f"  redumper publishes no build for {redumper.platform_key()}")
    for name, path in tools.available_tools().items():
        tool = tools.TOOLS[name]
        print(f"  {name}: {path or 'not found (' + tool.homepage + ', or set ' + tool.variable + ')'}")
    found = drives.list_drives()
    print("drives: " + (", ".join(d.label for d in found) if found else "none listed; pass --drive by hand"))
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command and return its exit code."""
    arguments = _parser().parse_args(argv)
    try:
        if arguments.command == "notice":
            print(NOTICE)
            return EXIT_OK
        if arguments.command == "formats":
            for fmt in FORMATS:
                needs = f" (needs {', '.join(fmt.needs)})" if fmt.needs else ""
                print(f"{fmt.id}: {fmt.title}{needs} - {fmt.description}")
            return EXIT_OK
        if arguments.command == "tools":
            return _tools()
        if arguments.command == "dpm":
            return _dpm(arguments)
        if arguments.command == "qseek":
            return _qseek(arguments)
        if arguments.command == "backfill-pregap":
            return _backfill(arguments)
        if arguments.command == "backfill-pregap-read":
            return _backfill_read(arguments)
        if arguments.command == "install-redumper":
            found = tools.find_tool("redumper")
            if found and not arguments.force:
                print(f"redumper is already at {found}")
                return EXIT_OK
            print(redumper.download(_log) / "redumper")
            return EXIT_OK
        profile = load_profile(arguments.profile)
        if arguments.command == "check":
            manifest = load_manifest(arguments.manifest) if arguments.manifest else None
            dat = None
            if arguments.dat is not None:
                if arguments.input.suffix.lower() != ".cue":
                    raise DiscError("--dat compares a cue sheet and its track files; convert the copy to bincue-split first")
                dat = redump.load_dat(arguments.dat)
            with tempfile.TemporaryDirectory() as work, open_source(arguments.input, Path(work), _log) as disc:
                found = fingerprint(disc)
                checks = check_profile(profile, found, profile_paths(profile, disc))
                redump_report = redump_check(dat, arguments.input, disc) if dat is not None else None
                result: dict[str, object] = {
                    "disc": found,
                    "checks": [c.as_json() for c in checks],
                    "redump": redump_report,
                    "subchannel": disc.subchannel_report,
                    "firstTrackPregap": disc.first_track_pregap.record() if disc.first_track_pregap else None,
                    "firstTrackPregapRead": pregapread.source_record(disc.pregap_read, disc.pregap_read_problem, None),
                }
                if manifest is not None:
                    # Only a cue sheet has the first track's pregap file beside it (see ``pregap``).
                    held = arguments.input.suffix.lower() == ".cue"
                    result["manifest"] = check_against_manifest(disc, found, manifest, pregap_held=held)
            print(json.dumps(result, indent=2))
            if redump_report is not None:
                _log(f"redump: {redump.summary(redump_report)}")
                if nearest := redump.candidates_summary(redump_report):
                    _log(f"redump: {nearest}")
            if manifest is not None:
                _log_pregap_against_manifest(result["manifest"]["firstTrackPregap"], arguments.input.name)  # type: ignore[index]
                _log_pregap_against_manifest(result["manifest"]["firstTrackPregapRead"], arguments.input.name)  # type: ignore[index]
            failed = not all(c.matched for c in checks) or (redump_report is not None and redump_report["status"] == "mismatched")
            identified = manifest is None or result["manifest"]["identified"]  # type: ignore[index]
            return EXIT_MISMATCH if failed or not identified else EXIT_OK
        if arguments.command == "rip" and arguments.read_offset is not None and arguments.backend != "cdrdao":
            print(
                "error: --read-offset corrects a cdrdao dump and needs --backend cdrdao; redumper corrects the drive's "
                "read offset itself",
                file=sys.stderr,
            )
            return EXIT_USAGE
        formats = _formats(arguments.formats)
        if arguments.command == "rip" and formats is not None and REFERENCE in formats:
            try:
                reference_backend(arguments.backend)
            except DiscError as error:
                print(f"error: {error}", file=sys.stderr)
                return EXIT_USAGE
        if not _require_acceptance(arguments):
            return EXIT_USAGE
        manifest = archive(
            output=arguments.output,
            profile=profile,
            log=_log,
            formats=formats,
            name=arguments.name,
            drive=getattr(arguments, "drive", None),
            backend=getattr(arguments, "backend", "auto"),
            backend_args=getattr(arguments, "backend_arg", ()),
            image=getattr(arguments, "input", None),
            allow_download=not getattr(arguments, "no_download", False),
            read_offset=getattr(arguments, "read_offset", None),
            dat=arguments.dat,
            subchannel_from=getattr(arguments, "subchannel_from", ()),
            **_dpm_options(arguments),
        )
        return _report(manifest)
    except DiscError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_FAILED


def run() -> None:
    """Console entry point."""
    sys.exit(main())
