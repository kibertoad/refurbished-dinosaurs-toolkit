namespace RefurbishedDinosaurs.LiftChecker;

using System.Security.Cryptography;

using Spice86;
using Spice86.Core.CLI;
using Spice86.Core.Emulator.VM;

/// <summary>
/// A Spice86 machine created in-process with no window, no debugger servers and Spice86's cycle
/// clock, with the game's executable loaded and stopped at its first instruction.
/// </summary>
internal sealed class EmulatorSession : IDisposable {
    private EmulatorSession(Spice86DependencyInjection injection, Configuration configuration, AddressMap? map, string driveC) {
        Injection = injection;
        Configuration = configuration;
        Map = map;
        DriveC = driveC;
    }

    public Spice86DependencyInjection Injection { get; }
    public Configuration Configuration { get; }
    public Machine Machine => Injection.Machine;

    /// <summary>The inventory's addresses in the started program, or null when the config checks a program it starts.</summary>
    public AddressMap? Map { get; }
    public string DriveC { get; }

    /// <summary>
    /// Makes a C: folder in <paramref name="work"/>, as the config describes, in place of the one an
    /// earlier run left, so that neither the files that run wrote nor an older config's layout are in it.
    /// The new folder replaces the old one only once it is complete and holds the config's program.
    /// </summary>
    public static string PrepareDriveC(LiftConfig config, string gameDir, string installed, string work,
        string folderName) {
        string driveC = Path.Join(work, folderName);
        string partial = driveC + ".partial";
        if (Directory.Exists(partial)) {
            DeleteDirectory(partial);
        }
        Directory.CreateDirectory(partial);
        string foldersFrom = Path.Join(gameDir, config.DriveC.FoldersFrom);
        foreach (string folder in Directory.GetDirectories(foldersFrom)) {
            string name = Path.GetFileName(folder);
            if (config.DriveC.SkipFolders.Contains(name, StringComparer.OrdinalIgnoreCase)) {
                continue;
            }
            CopyDirectory(folder, Path.Join(partial, name));
        }
        foreach (FileCopy copy in config.DriveC.Files) {
            CopyFile(Path.Join(gameDir, copy.From), Path.Join(partial, copy.To));
        }
        CopyDirectory(installed, Path.Join(partial, config.DriveC.InstallationTo));
        foreach (FileCopy copy in config.DriveC.InstallationFiles) {
            CopyFile(Path.Join(installed, copy.From), Path.Join(partial, copy.To));
        }
        VerifyProgram(config, partial);
        VerifyStartProgram(config, partial);
        if (Directory.Exists(driveC)) {
            DeleteDirectory(driveC);
        }
        Directory.Move(partial, driveC);
        return driveC;
    }

    /// <summary>
    /// Refuses a CD image the config has no drive for, a config whose drive got no image, and an image
    /// that does not exist. Checked before a command deletes or copies anything.
    /// </summary>
    public static void CheckCd(LiftConfig config, string? cdImage) {
        if ((config.CdDrive is null) != (cdImage is null)) {
            throw new InvalidDataException(cdImage is null
                ? $"the config mounts a CD at {config.CdDrive}: and needs its image: give --cd"
                : "--cd needs a cdDrive in the config");
        }
        if (cdImage is not null && !File.Exists(cdImage)) {
            throw new FileNotFoundException($"the CD image {cdImage} does not exist");
        }
    }

    /// <summary>
    /// Creates the machine, with <paramref name="cdImage"/> at the config's CD drive.
    /// <paramref name="recordedDataDirectory"/> receives Spice86's dump when the run ends.
    /// </summary>
    public static EmulatorSession Create(LiftConfig config, string driveC, string recordedDataDirectory, string? cdImage = null) {
        CheckCd(config, cdImage);
        string executable = Path.Join(driveC, config.StartProgram);
        byte[] image = VerifyProgram(config, driveC);
        VerifyStartProgram(config, driveC);
        Directory.CreateDirectory(recordedDataDirectory);
        List<string> arguments = [
            "--Exe", executable,
            "--CDrive", driveC,
            "--RecordedDataDirectory", recordedDataDirectory,
            "--HeadlessMode", "Minimal",
            "--InstructionTimeScale", config.InstructionTimeScale.ToString(System.Globalization.CultureInfo.InvariantCulture),
            "--ClockStartTime", config.ClockStartTime,
            "--RenderingMode", "Sync",
            "--AudioEngine", "Dummy",
            "--GdbPort", "0",
            "--McpHttpPort", "0",
            "--HttpApiPort", "0",
            "--UseCodeOverride", "false",
            "--ReloadCfgGraph", "false",
            // CheckBuild reports each direct call of a DOS or BIOS service to the service call observer,
            // as a call through the interrupt vector does, and prints every port access on its own.
            // AsmExact keeps the registers, flags and memory equal to the original's after every
            // instruction, which the comparison relies on.
            "--GeneratedCode", "+CheckBuild,+AsmExact",
            "--SilencedLogs",
        ];
        arguments.AddRange(config.Spice86Arguments);
        Configuration configuration = new CommandLineParser().ParseCommandLine([.. arguments])
            ?? throw new ArgumentException("Spice86 rejected the command line: " + string.Join(' ', arguments));
        Spice86DependencyInjection injection = new(configuration);
        if (!injection.Machine.CpuState.IsRunning) {
            injection.Dispose();
            throw new InvalidDataException($"Spice86 could not start {executable}");
        }
        if (cdImage is not null) {
            try {
                // The program is loaded but has not run yet, so it finds the drive from its first instruction on.
                injection.Machine.Dos.MountImageAsCdRom(config.CdDrive![0], Path.GetFullPath(cdImage));
            } catch {
                injection.Dispose();
                throw;
            }
        }
        if (config.CheckedProgram is not null) {
            return new EmulatorSession(injection, configuration, null, driveC);
        }
        ushort startCs = injection.Machine.CpuState.CS;
        ushort loadSegment = (ushort)(startCs - AddressMap.ReadInitialCs(image));
        return new EmulatorSession(injection, configuration, new AddressMap(config.InventorySegment, loadSegment), driveC);
    }

    /// <summary>
    /// Reads the program under check on C: and refuses it when its SHA-256 is not the config's, or when it
    /// is not an MZ executable: DOS loads a COM program at another distance from its PSP, so the
    /// inventory's addresses would map to the wrong instructions.
    /// </summary>
    public static byte[] VerifyProgram(LiftConfig config, string driveC) {
        byte[] image = Verify(driveC, config.ProgramUnderCheck, config.Sha256);
        if (!AddressMap.IsExecutable(image)) {
            throw new InvalidDataException($"{config.ProgramUnderCheck} is not an MZ executable, and the checker covers no other kind");
        }
        return image;
    }

    private static void VerifyStartProgram(LiftConfig config, string driveC) {
        if (config.StartProgramSha256 is { } sha256) {
            Verify(driveC, config.StartProgram, sha256);
        }
    }

    private static byte[] Verify(string driveC, string program, string expected) {
        string executable = Path.Join(driveC, program);
        byte[] image = File.ReadAllBytes(executable);
        string sha256 = Convert.ToHexStringLower(SHA256.HashData(image));
        if (sha256 != expected) {
            throw new InvalidDataException($"{executable} has SHA-256 {sha256}, not the config's {expected}");
        }
        return image;
    }

    public void Dispose() => Injection.Dispose();

    /// <summary>Deletes a folder with the files a program in it made read-only, which Windows refuses to delete.</summary>
    private static void DeleteDirectory(string directory) {
        foreach (string file in Directory.EnumerateFiles(directory, "*", SearchOption.AllDirectories)) {
            File.SetAttributes(file, FileAttributes.Normal);
        }
        Directory.Delete(directory, recursive: true);
    }

    private static void CopyDirectory(string from, string to) {
        Directory.CreateDirectory(to);
        foreach (string file in Directory.GetFiles(from)) {
            CopyFile(file, Path.Join(to, Path.GetFileName(file)));
        }
        foreach (string directory in Directory.GetDirectories(from)) {
            CopyDirectory(directory, Path.Join(to, Path.GetFileName(directory)));
        }
    }

    private static void CopyFile(string from, string to) {
        Directory.CreateDirectory(Path.GetDirectoryName(to)!);
        File.Copy(from, to, overwrite: true);
        File.SetAttributes(to, FileAttributes.Normal);
    }
}
