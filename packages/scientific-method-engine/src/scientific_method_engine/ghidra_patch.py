"""Makes a copy of a Ghidra release with a fix that Ghidra has not released."""
import hashlib
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

PATCH = "ghidra-pr9703-0edf3a0b1b"
VERSION = "12.2"
PATCHES = Path(__file__).resolve().parent / "ghidra_patches"
LANGUAGES = "Ghidra/Processors/x86/data/languages"
SOURCE = "ghidra/program/util/SymbolicPropogator.java"
CHECK = "CheckRealModeCs.java"
SOURCE_ZIP = "Ghidra/Features/Base/lib/Base-src.zip"
# The files the patch was made for, by the name the patch gives them.
ORIGINALS = {
    f"source/{SOURCE}": "4a2b5c85c0d10241e2789bde59edb12131c308cd3487bb693d0dcda35177b7f0",
    f"{LANGUAGES}/ia.sinc": "32a723931726561212b1f51c05d0d4324e880c4a49958e16bdc80e5066e98115",
    f"{LANGUAGES}/x86-16-real.pspec": "68cf2d52405e23103695c118519dd09c89b2963d3811530fbbf6a297ec14cb81",
}
TOOL_TIMEOUT = 900
HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@")
# What Ghidra takes in its own path and a project's on every platform. Its .bat files, its project folders
# and its log configuration, which the check reads the result from, each refuse other characters.
GHIDRA_PATH = re.compile(r"([A-Za-z]:)?[A-Za-z0-9 ._+~@/\\-]*")
# What launch.bat cannot take in JAVA_HOME.
WINDOWS_JAVA_HOME = re.compile(r"[^;^!\x80-\U0010ffff]*")


def parse_patch(text):
    """The hunks of a unified diff by file name, each as (first old line, old lines, new lines)."""
    files, hunks = {}, None
    old, new, old_left, new_left = [], [], 0, 0
    # The counts of a hunk's header say which lines are its own, since a line of it can start with --- or +++.
    for line in text.removesuffix("\n").split("\n"):
        kind, rest = line[:1], line[1:]
        if old_left or new_left:
            if kind not in (" ", "-", "+"):
                raise ValueError(f"Unexpected line in a hunk of the patch: {line!r}")
            if kind != "+":
                old.append(rest)
                old_left -= 1
            if kind != "-":
                new.append(rest)
                new_left -= 1
            if old_left < 0 or new_left < 0:
                raise ValueError(f"A hunk of the patch has more lines than it declares, at {line!r}")
        elif line.startswith("--- a/"):
            hunks = files.setdefault(line[6:], [])
        elif line.startswith("+++ b/") and hunks == []:
            continue
        elif hunks is not None and (match := HUNK.match(line)):
            old, new = [], []
            old_left, new_left = int(match[2] or 1), int(match[3] or 1)
            hunks.append((int(match[1]), old, new))
        else:
            raise ValueError(f"Unexpected line in the patch: {line!r}")
    if old_left or new_left:
        raise ValueError("The last hunk of the patch has fewer lines than it declares")
    return files


def apply_hunks(text, hunks, name):
    """Apply hunks at exactly the lines they name. A line that differs fails; nothing is searched for."""
    lines = text.split("\n")
    for first, old, new in reversed(hunks):
        # A hunk without old lines names the line it goes after.
        at = first - 1 if old else first
        if lines[at:at + len(old)] != old:
            raise ValueError(f"The patch does not fit {name} at line {first}")
        lines[at:at + len(old)] = new
    return "\n".join(lines)


def test_program():
    """An MZ program with two code segments, 1000 and 1010 when loaded.

    Both read through CS, which the languages decide, and the second reads segment 0 through DS, which
    SymbolicPropogator decides.
    """
    image = bytearray(0x200)
    image[0x000:0x005] = bytes.fromhex("9a00001000")  # CALLF 0010:0000, relocated
    image[0x005:0x009] = bytes.fromhex("2ea14000")    # MOV AX,CS:[0040]
    image[0x009:0x00e] = bytes.fromhex("b8004ccd21")  # MOV AX,4C00; INT 21
    image[0x100:0x104] = bytes.fromhex("2ea14000")    # MOV AX,CS:[0040]
    image[0x104:0x10b] = bytes.fromhex("31c08ed8a16c04")  # XOR AX,AX; MOV DS,AX; MOV AX,[046C]
    # Ghidra's MZ loader gives a segment's first 16 bytes to the segment before it when they hold a RETF.
    image[0x10b:0x114] = b"\x90" * 9
    image[0x114] = 0xCB                               # RETF
    header = bytearray(0x20)
    size = len(header) + len(image)
    struct.pack_into("<2s13H", header, 0, b"MZ", size % 512, (size + 511) // 512, 1, 2, 0x10, 0xFFFF, 0x20, 0x100, 0,
                     0, 0, 0x1C, 0)
    struct.pack_into("<2H", header, 0x1C, 3, 0)
    return bytes(header + image)


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _stop(process):
    """End a tool with the programs it started: a launcher script leaves Java running when only it is killed."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.stdout.close()
    process.kill()
    process.wait()


def _run(arguments, what, environment=None):
    # On POSIX the tool gets its own process group, which _stop ends as a whole.
    process = subprocess.Popen([str(a) for a in arguments], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               stdin=subprocess.DEVNULL, env=environment, start_new_session=os.name != "nt")
    try:
        output = process.communicate(timeout=TOOL_TIMEOUT)[0].decode("utf-8", "replace")
    except BaseException as error:
        _stop(process)
        if isinstance(error, subprocess.TimeoutExpired):
            raise ValueError(f"{what} did not end within {TOOL_TIMEOUT} seconds") from None
        raise
    if process.returncode != 0:
        raise ValueError(f"{what} failed with exit code {process.returncode}:\n{output[-3000:]}")
    return output


def _delete(folder):
    """Delete a work folder, and say so when something of it stays."""
    def make_writable(function, path, error):
        # The copy of a read-only release is read-only. Windows refuses to delete such a file, and POSIX
        # refuses to delete from such a folder. The next round deletes what this one could not.
        for each in (os.path.dirname(path), path):
            os.chmod(each, 0o700)
        if function not in (os.unlink, os.rmdir):
            raise error
        function(path)

    for wait in (0, 1, 2, 4):
        # A tool that was just ended can hold a file for a moment.
        time.sleep(wait)
        try:
            shutil.rmtree(folder, onexc=make_writable)
            return
        except OSError as error:
            left = error
    print(f"Could not delete {folder}, which can hold a copy of Ghidra. Delete it by hand: {left}", file=sys.stderr)


def _version(ghidra):
    properties = ghidra / "Ghidra/application.properties"
    if not properties.is_file():
        raise ValueError(f"{ghidra} is not a Ghidra release: it has no Ghidra/application.properties")
    pairs = dict(line.split("=", 1) for line in properties.read_text("utf-8").splitlines() if "=" in line)
    return pairs.get("application.version"), pairs.get("application.java.min") or "25"


def patched_files(ghidra):
    """The patched text of each file, after checking that the release holds the files the patch was made for."""
    try:
        with zipfile.ZipFile(ghidra / SOURCE_ZIP) as sources:
            originals = {f"source/{SOURCE}": sources.read(SOURCE)}
    except (KeyError, zipfile.BadZipFile) as error:
        raise ValueError(f"{SOURCE_ZIP} does not have {SOURCE}: {error}") from None
    for name in ORIGINALS:
        if name not in originals:
            originals[name] = (ghidra / name).read_bytes()
    if extra := sorted(p.name for p in (ghidra / "Ghidra/patch").glob("*") if p.name != "README.txt"):
        raise ValueError(f"Ghidra/patch already has {', '.join(extra)}; start from an unchanged release")
    for name, data in originals.items():
        if _sha256(data) != ORIGINALS[name]:
            raise ValueError(f"{name} is not the file of the Ghidra {VERSION} release; start from an unchanged release")
    hunks = parse_patch((PATCHES / "real-mode-cs.patch").read_text("utf-8"))
    if set(hunks) != set(ORIGINALS):
        raise ValueError("The patch and the list of original files name different files")
    return {name: apply_hunks(data.decode("utf-8"), hunks[name], name) for name, data in originals.items()}


def _javac(java_home, java):
    """The compiler of the JDK at ``java_home``, after checking that it is a new enough one."""
    javac = Path(java_home, "bin", "javac.exe" if os.name == "nt" else "javac") if java_home else None
    if javac is None or not javac.is_file():
        raise ValueError(f"Set JAVA_HOME to a JDK {java} or later; it needs javac")
    if os.name == "nt" and not WINDOWS_JAVA_HOME.fullmatch(str(java_home)):
        raise ValueError(f"Ghidra's .bat files cannot take ; ^ ! or a non-ASCII letter in JAVA_HOME: {java_home}")
    found = re.search(r"javac (\d+)", _run([javac, "-version"], "Asking javac for its version"))
    if not found or int(found[1]) < int(java):
        raise ValueError(f"Set JAVA_HOME to a JDK {java} or later; {java_home} is {found[1] if found else 'unknown'}")
    return javac


def patch_ghidra(ghidra, output, java_home=None):
    """Copy the release at ``ghidra`` to ``output`` with the patch, and check the copy on a test program."""
    ghidra, output = Path(ghidra).resolve(), Path(output).resolve()
    version, java = _version(ghidra)
    if version != VERSION:
        raise ValueError(f"The patch is for Ghidra {VERSION}, and {ghidra} is {version}")
    if output.exists():
        raise ValueError(f"{output} already exists")
    # Compares the folders themselves, since one folder can have several names, such as in another case.
    if any(parent.exists() and parent.samefile(ghidra) for parent in output.parents):
        raise ValueError("The copy cannot be inside the release")
    if not GHIDRA_PATH.fullmatch(str(output)):
        raise ValueError("The path of the copy can have only ASCII letters, digits, spaces and . _ - + ~ @, since "
                         f"Ghidra fails with others: {output}")
    java_home = java_home or os.environ.get("JAVA_HOME")
    files = patched_files(ghidra)
    javac = _javac(java_home, java)

    batch = ".bat" if os.name == "nt" else ""
    output.parent.mkdir(parents=True, exist_ok=True)
    # Everything happens in a folder beside the output, which gets its name only when the check passed.
    work = Path(tempfile.mkdtemp(prefix=f"{output.name}.partial-", dir=output.parent))
    # Ghidra's launchers take the java on PATH before JAVA_HOME. Settings and caches of its own keep the
    # check from running a script compiled earlier, and from meeting another Ghidra that is running.
    environment = {**os.environ, "JAVA_HOME": str(java_home),
                   "PATH": os.pathsep.join([str(javac.parent.absolute()), os.environ.get("PATH", "")]),
                   "XDG_CONFIG_HOME": str(work / "settings"), "XDG_CACHE_HOME": str(work / "cache")}
    try:
        for name in ("project", "scripts", "settings", "cache"):
            (work / name).mkdir()
        copy = work / "ghidra"
        # Links are copied as the files they name, so that writing to the copy cannot reach the release.
        shutil.copytree(ghidra, copy)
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
        shutil.copyfile(PATCHES / CHECK, work / "scripts" / CHECK)
        log = _run([copy / f"support/analyzeHeadless{batch}", work / "project", "check", "-import", program,
                    "-scriptPath", work / "scripts", "-postScript", CHECK], "Checking the copy", environment)
        # With the prefix of a script's own output, since a compile error quotes the script's source.
        if f"{CHECK}> The real-mode CS patch works." not in log:
            errors = [line for line in log.splitlines() if "ERROR" in line or "Exception" in line]
            raise ValueError("The patched copy failed its check:\n" + "\n".join(errors[:10] or log.splitlines()[-10:]))
        copy.rename(output)
    finally:
        _delete(work)
    return f"ghidra-{version}-with-{PATCH}"
