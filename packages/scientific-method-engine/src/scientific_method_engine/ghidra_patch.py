"""Makes a copy of a Ghidra release with a fix that Ghidra has not released."""
import hashlib
import os
import re
import shutil
import struct
import subprocess
import tempfile
import zipfile
from pathlib import Path

PATCH = "ghidra-pr9703-0edf3a0b1b"
VERSION = "12.2"
PATCHES = Path(__file__).resolve().parent / "ghidra_patches"
LANGUAGES = "Ghidra/Processors/x86/data/languages"
SOURCE = "ghidra/program/util/SymbolicPropogator.java"
SOURCE_ZIP = "Ghidra/Features/Base/lib/Base-src.zip"
# The files the patch was made for, by the name the patch gives them.
ORIGINALS = {
    f"source/{SOURCE}": "4a2b5c85c0d10241e2789bde59edb12131c308cd3487bb693d0dcda35177b7f0",
    f"{LANGUAGES}/ia.sinc": "32a723931726561212b1f51c05d0d4324e880c4a49958e16bdc80e5066e98115",
    f"{LANGUAGES}/x86-16-real.pspec": "68cf2d52405e23103695c118519dd09c89b2963d3811530fbbf6a297ec14cb81",
}
TOOL_TIMEOUT = 900
HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")


def parse_patch(text):
    """The hunks of a unified diff by file name, each as (first old line, old lines, new lines)."""
    files, hunks = {}, None
    old = new = None
    for line in text.split("\n"):
        if line.startswith("--- a/") and not _open(hunks, old):
            hunks = files.setdefault(line[6:], [])
        elif line.startswith("+++ b/") and not _open(hunks, old):
            continue
        elif match := HUNK.match(line):
            old, new = [], []
            hunks.append((int(match[1]), int(match[2] or 1), old, new))
        elif line[:1] == " ":
            old.append(line[1:])
            new.append(line[1:])
        elif line[:1] == "-":
            old.append(line[1:])
        elif line[:1] == "+":
            new.append(line[1:])
        elif line:
            raise ValueError(f"Unexpected line in the patch: {line!r}")
    for name, each in files.items():
        for first, count, lines, _ in each:
            if len(lines) != count:
                raise ValueError(f"The hunk at line {first} of {name} has {len(lines)} old lines and declares {count}")
    return {name: [(first, lines, added) for first, _, lines, added in each] for name, each in files.items()}


def _open(hunks, old):
    """Whether the last hunk still misses old lines, so that a line starting with --- belongs to it."""
    return bool(hunks) and len(old) < hunks[-1][1]


def apply_hunks(text, hunks, name):
    """Apply hunks at exactly the lines they name. A line that differs fails; nothing is searched for."""
    lines = text.split("\n")
    for first, old, new in reversed(hunks):
        at = first - 1
        if lines[at:at + len(old)] != old:
            raise ValueError(f"The patch does not fit {name} at line {first}")
        lines[at:at + len(old)] = new
    return "\n".join(lines)


def test_program():
    """An MZ program with two code segments, 1000 and 1010 when loaded, that each read through CS."""
    image = bytearray(0x200)
    image[0x000:0x005] = bytes.fromhex("9a00001000")  # CALLF 0010:0000, relocated
    image[0x005:0x009] = bytes.fromhex("2ea14000")    # MOV AX,CS:[0040]
    image[0x009:0x00e] = bytes.fromhex("b8004ccd21")  # MOV AX,4C00; INT 21
    image[0x100:0x104] = bytes.fromhex("2ea14000")    # MOV AX,CS:[0040]
    # Ghidra's MZ loader gives a segment's first 16 bytes to the segment before it when they hold a RETF.
    image[0x104:0x114] = b"\x90" * 16
    image[0x114] = 0xCB                               # RETF
    header = bytearray(0x20)
    size = len(header) + len(image)
    struct.pack_into("<2s13H", header, 0, b"MZ", size % 512, (size + 511) // 512, 1, 2, 0x10, 0xFFFF, 0x20, 0x100, 0,
                     0, 0, 0x1C, 0)
    struct.pack_into("<2H", header, 0x1C, 3, 0)
    return bytes(header + image)


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _run(arguments, what, environment=None):
    if os.name == "nt" and str(arguments[0]).endswith(".bat") and any(set("(),;=&^%!") & set(str(a)) for a in arguments):
        raise ValueError(f"{what}: Ghidra's .bat files cannot take a path with any of ( ) , ; = & ^ % !")
    try:
        result = subprocess.run([str(a) for a in arguments], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, env=environment, timeout=TOOL_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        raise ValueError(f"{what} did not end within {TOOL_TIMEOUT} seconds") from None
    output = result.stdout.decode("utf-8", "replace")
    if result.returncode != 0:
        raise ValueError(f"{what} failed with exit code {result.returncode}:\n{output[-3000:]}")
    return output


def _version(ghidra):
    properties = ghidra / "Ghidra/application.properties"
    if not properties.is_file():
        raise ValueError(f"{ghidra} is not a Ghidra release: it has no Ghidra/application.properties")
    pairs = dict(line.split("=", 1) for line in properties.read_text("utf-8").splitlines() if "=" in line)
    return pairs.get("application.version"), pairs.get("application.java.min") or "25"


def patched_files(ghidra):
    """The patched text of each file, after checking that the release holds the files the patch was made for."""
    with zipfile.ZipFile(ghidra / SOURCE_ZIP) as sources:
        originals = {f"source/{SOURCE}": sources.read(SOURCE)}
    for name in ORIGINALS:
        if name not in originals:
            originals[name] = (ghidra / name).read_bytes()
    for name, data in originals.items():
        if _sha256(data) != ORIGINALS[name]:
            raise ValueError(f"{name} is not the file of the Ghidra {VERSION} release; start from an unchanged release")
    hunks = parse_patch((PATCHES / "real-mode-cs.patch").read_text("utf-8"))
    if set(hunks) != set(ORIGINALS):
        raise ValueError("The patch and the list of original files name different files")
    return {name: apply_hunks(data.decode("utf-8"), hunks[name], name) for name, data in originals.items()}


def patch_ghidra(ghidra, output, java_home=None):
    """Copy the release at ``ghidra`` to ``output`` with the patch, and check the copy on a test program."""
    ghidra, output = Path(ghidra).resolve(), Path(output).resolve()
    version, java = _version(ghidra)
    if version != VERSION:
        raise ValueError(f"The patch is for Ghidra {VERSION}, and {ghidra} is {version}")
    if output.exists():
        raise ValueError(f"{output} already exists")
    if output.is_relative_to(ghidra):
        raise ValueError("The copy cannot be inside the release")
    java_home = java_home or os.environ.get("JAVA_HOME")
    suffix = ".exe" if os.name == "nt" else ""
    javac = Path(java_home, "bin", f"javac{suffix}") if java_home else None
    if javac is None or not javac.is_file():
        raise ValueError(f"Set JAVA_HOME to a JDK {java} or later; it needs javac")
    files = patched_files(ghidra)

    batch = ".bat" if os.name == "nt" else ""
    environment = {**os.environ, "JAVA_HOME": str(java_home)}
    output.parent.mkdir(parents=True, exist_ok=True)
    # Everything happens in a folder beside the output, which gets its name only when the check passed.
    work = Path(tempfile.mkdtemp(prefix=f"{output.name}.partial-", dir=output.parent))
    try:
        copy = work / "ghidra"
        shutil.copytree(ghidra, copy, symlinks=True)
        for name, text in files.items():
            target = (work if name.startswith("source/") else copy) / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text.encode("utf-8"))
        _run([copy / f"support/sleigh{batch}", "-a", copy / LANGUAGES], "Compiling the x86 languages", environment)
        jars = sorted(str(jar) for jar in (copy / "Ghidra").rglob("lib/*.jar"))
        # The class path is too long for a Windows command line.
        options = work / "javac.txt"
        options.write_text("-cp\n\"" + os.pathsep.join(jars).replace("\\", "\\\\") + "\"\n", "utf-8")
        _run([javac, "--release", java, "-proc:none", "-nowarn", f"@{options}", "-d", copy / "Ghidra/patch",
              work / "source" / SOURCE], "Compiling SymbolicPropogator")
        (copy / "Ghidra/patch/scientific-method-patch.txt").write_text(f"{PATCH}\n", "utf-8")

        program = work / "CSTEST.EXE"
        program.write_bytes(test_program())
        (work / "project").mkdir()
        log = _run([copy / f"support/analyzeHeadless{batch}", work / "project", "check", "-import", program,
                    "-scriptPath", PATCHES, "-postScript", "CheckRealModeCs.java"], "Checking the copy", environment)
        if "The real-mode CS patch works." not in log:
            errors = [line for line in log.splitlines() if "ERROR" in line or "Exception" in line]
            raise ValueError("The patched copy failed its check:\n" + "\n".join(errors[:10] or log.splitlines()[-10:]))
        copy.rename(output)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return f"ghidra-{version}-with-{PATCH}"
