namespace RefurbishedDinosaurs.LiftChecker;

using System.IO.Compression;
using System.Text.Json;

using Spice86.Core.Emulator.CPU;
using Spice86.Core.Emulator.InterruptHandlers.Dos.Ems;
using Spice86.Core.Emulator.VM;

/// <summary>The CPU registers and flags at one point.</summary>
internal sealed record Registers {
    public uint Eax { get; init; }
    public uint Ecx { get; init; }
    public uint Edx { get; init; }
    public uint Ebx { get; init; }
    public uint Esp { get; init; }
    public uint Ebp { get; init; }
    public uint Esi { get; init; }
    public uint Edi { get; init; }
    public ushort Es { get; init; }
    public ushort Cs { get; init; }
    public ushort Ss { get; init; }
    public ushort Ds { get; init; }
    public ushort Fs { get; init; }
    public ushort Gs { get; init; }
    public ushort Ip { get; init; }
    public uint Flags { get; init; }

    public static Registers Read(State state) => new() {
        Eax = state.EAX, Ecx = state.ECX, Edx = state.EDX, Ebx = state.EBX,
        Esp = state.ESP, Ebp = state.EBP, Esi = state.ESI, Edi = state.EDI,
        Es = state.ES, Cs = state.CS, Ss = state.SS, Ds = state.DS, Fs = state.FS, Gs = state.GS,
        Ip = state.IP, Flags = state.Flags.FlagRegister,
    };

    public void Write(State state) {
        state.EAX = Eax; state.ECX = Ecx; state.EDX = Edx; state.EBX = Ebx;
        state.ESP = Esp; state.EBP = Ebp; state.ESI = Esi; state.EDI = Edi;
        state.ES = Es; state.CS = Cs; state.SS = Ss; state.DS = Ds; state.FS = Fs; state.GS = Gs;
        state.IP = Ip;
        state.Flags.FlagRegister = Flags;
        state.InterruptShadowing = false;
        state.IsHalted = false;
    }

    /// <summary>The registers and flags that differ, as "name original/lifted" items.</summary>
    public static List<string> Differences(Registers original, Registers lifted, uint flagMask) {
        List<string> result = [];
        void Compare(string name, uint a, uint b) {
            if (a != b) {
                result.Add($"{name} {a:X}/{b:X}");
            }
        }
        Compare("EAX", original.Eax, lifted.Eax);
        Compare("ECX", original.Ecx, lifted.Ecx);
        Compare("EDX", original.Edx, lifted.Edx);
        Compare("EBX", original.Ebx, lifted.Ebx);
        Compare("ESP", original.Esp, lifted.Esp);
        Compare("EBP", original.Ebp, lifted.Ebp);
        Compare("ESI", original.Esi, lifted.Esi);
        Compare("EDI", original.Edi, lifted.Edi);
        Compare("ES", original.Es, lifted.Es);
        Compare("CS", original.Cs, lifted.Cs);
        Compare("SS", original.Ss, lifted.Ss);
        Compare("DS", original.Ds, lifted.Ds);
        Compare("FS", original.Fs, lifted.Fs);
        Compare("GS", original.Gs, lifted.Gs);
        Compare("IP", original.Ip, lifted.Ip);
        Compare("FLAGS", original.Flags & flagMask, lifted.Flags & flagMask);
        return result;
    }
}

/// <summary>A file DOS had open: its handle, DOS name, whether it was open for writing, and the position.</summary>
internal sealed record OpenFile(int Handle, string Name, bool Writable, long Position);

/// <summary>One recorded call: the state at the function's entry and what the original did from there.</summary>
internal sealed class CaseData {
    /// <summary>The function's start in the inventory's notation.</summary>
    public required string Function { get; init; }

    /// <summary>The function's entry where the run executed it.</summary>
    public required string RunEntry { get; init; }

    /// <summary>The cycle of the run the call started at.</summary>
    public required long Cycle { get; init; }

    public required Registers Entry { get; init; }

    /// <summary>The address the call returned to, in the run's notation.</summary>
    public required string ReturnAddress { get; init; }

    /// <summary>near or far, from the return frame the call used.</summary>
    public required string ReturnKind { get; init; }

    /// <summary>The registers when the call returned, in the run.</summary>
    public required Registers Exit { get; init; }

    /// <summary>The port reads the call made outside hardware interrupts, in order.</summary>
    public required List<PortAccess> PortReads { get; init; }

    /// <summary>True when a hardware interrupt handler read a port during the call.</summary>
    public bool InterruptedByHardware { get; init; }

    /// <summary>The files DOS had open at the call's entry; DOS keeps them outside the program's memory.</summary>
    public List<OpenFile> Files { get; init; } = [];

    /// <summary>
    /// The state of the interrupt controllers, timer, EMS driver and configured CD-ROM drive at the call's entry, from
    /// <c>Machine.CaptureDeviceState</c>. Null in a case recorded before the checker saved it; such a
    /// case leaves the check machine's devices as they are. The EMS driver's part holds every allocated
    /// page, so it is in a compressed file of its own; a case without that file leaves the driver as it is.
    /// </summary>
    public MachineDeviceState? Devices { get; set; }

    public const string StateFile = "case.json";
    public const string RamFile = "ram.bin.gz";
    public const string EmsFile = "ems.json.gz";

    public void Save(string directory, byte[] ram) {
        Directory.CreateDirectory(directory);
        MachineDeviceState? devices = Devices;
        Devices = devices is null ? null : devices with { Ems = null };
        File.WriteAllText(Path.Join(directory, StateFile), JsonSerializer.Serialize(this, Json.Options));
        Devices = devices;
        if (devices?.Ems is { } ems) {
            using FileStream emsFile = File.Create(Path.Join(directory, EmsFile));
            using GZipStream emsGzip = new(emsFile, CompressionLevel.Fastest);
            JsonSerializer.Serialize(emsGzip, ems, Json.Options);
        }
        using FileStream file = File.Create(Path.Join(directory, RamFile));
        using GZipStream gzip = new(file, CompressionLevel.Fastest);
        gzip.Write(ram);
    }

    public static CaseData Load(string directory) {
        CaseData data = JsonSerializer.Deserialize<CaseData>(File.ReadAllText(Path.Join(directory, StateFile)), Json.Options)
            ?? throw new InvalidDataException($"{directory} has no case");
        string emsPath = Path.Join(directory, EmsFile);
        if (data.Devices is { } devices && File.Exists(emsPath)) {
            using FileStream file = File.OpenRead(emsPath);
            using GZipStream gzip = new(file, CompressionMode.Decompress);
            data.Devices = devices with { Ems = JsonSerializer.Deserialize<EmsState>(gzip, Json.Options) };
        }
        return data;
    }

    public static byte[] LoadRam(string directory) {
        using FileStream file = File.OpenRead(Path.Join(directory, RamFile));
        using GZipStream gzip = new(file, CompressionMode.Decompress);
        using MemoryStream copy = new();
        gzip.CopyTo(copy);
        return copy.ToArray();
    }
}
