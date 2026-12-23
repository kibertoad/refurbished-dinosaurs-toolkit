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
    private EmulatorSession(Spice86DependencyInjection injection, Configuration configuration, AddressMap map, string driveC) {
        Injection = injection;
        Configuration = configuration;
        Map = map;
        DriveC = driveC;
    }

    public Spice86DependencyInjection Injection { get; }
    public Configuration Configuration { get; }
    public Machine Machine => Injection.Machine;
    public AddressMap Map { get; }
    public string DriveC { get; }

    /// <summary>
    /// Makes a C: folder in <paramref name="work"/>, as the config describes. The record run's
    /// folder (<c>c</c>) is reused when it exists; <paramref name="fresh"/> deletes the folder and
    /// copies it again, so that the files a previous run wrote are not in it.
    /// </summary>
    public static string PrepareDriveC(LiftConfig config, string gameDir, string installed, string work,
        string folderName = "c", bool fresh = false) {
        string driveC = Path.Join(work, folderName);
        if (Directory.Exists(driveC)) {
            if (!fresh) {
                return driveC;
            }
            Directory.Delete(driveC, recursive: true);
        }
        string foldersFrom = Path.Join(gameDir, config.DriveC.FoldersFrom);
        foreach (string folder in Directory.GetDirectories(foldersFrom)) {
            string name = Path.GetFileName(folder);
            if (config.DriveC.SkipFolders.Contains(name, StringComparer.OrdinalIgnoreCase)) {
                continue;
            }
            CopyDirectory(folder, Path.Join(driveC, name));
        }
        foreach (FileCopy copy in config.DriveC.Files) {
            CopyFile(Path.Join(gameDir, copy.From), Path.Join(driveC, copy.To));
        }
        CopyDirectory(installed, Path.Join(driveC, config.DriveC.InstallationTo));
        foreach (FileCopy copy in config.DriveC.InstallationFiles) {
            CopyFile(Path.Join(installed, copy.From), Path.Join(driveC, copy.To));
        }
        return driveC;
    }

    /// <summary>Creates the machine. <paramref name="recordedDataDirectory"/> receives Spice86's dump when the run ends.</summary>
    public static EmulatorSession Create(LiftConfig config, string driveC, string recordedDataDirectory) {
        string executable = Path.Join(driveC, config.StartProgram);
        byte[] image = VerifyProgram(config, driveC);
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
        ushort startCs = injection.Machine.CpuState.CS;
        ushort loadSegment = (ushort)(startCs - AddressMap.ReadInitialCs(image));
        return new EmulatorSession(injection, configuration, new AddressMap(config.InventorySegment, loadSegment), driveC);
    }

    /// <summary>Reads the program on C: and refuses it when its SHA-256 is not the config's.</summary>
    public static byte[] VerifyProgram(LiftConfig config, string driveC) {
        string executable = Path.Join(driveC, config.StartProgram);
        byte[] image = File.ReadAllBytes(executable);
        string sha256 = Convert.ToHexStringLower(SHA256.HashData(image));
        if (sha256 != config.Sha256) {
            throw new InvalidDataException($"{executable} has SHA-256 {sha256}, not the config's {config.Sha256}");
        }
        return image;
    }

    public void Dispose() => Injection.Dispose();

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
