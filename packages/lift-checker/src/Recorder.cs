namespace RefurbishedDinosaurs.LiftChecker;

using System.Reflection;

using Spice86.Core.Emulator.CPU;
using Spice86.Core.Emulator.CPU.CfgCpu.ControlFlowGraph;
using Spice86.Core.Emulator.CPU.CfgCpu.ParsedInstruction;
using Spice86.Core.Emulator.CPU.CfgCpu.ParsedInstruction.SelfModifying;
using Spice86.Core.Emulator.Devices.Video;
using Spice86.Core.Emulator.Devices.Input.Keyboard;
using Spice86.Core.Emulator.ReverseEngineer.CfgCodeGeneration.Model;
using Spice86.Core.Emulator.VM;
using Spice86.Core.Emulator.VM.Breakpoint;
using Spice86.Shared.Emulator.Keyboard;
using Spice86.Shared.Emulator.Mouse;
using Spice86.Shared.Emulator.VM.Breakpoint;

/// <summary>
/// Runs the game headless with the config's input script and saves the state at the entry of each
/// inventory function, for the first calls of each, with the port reads the call made.
/// </summary>
internal sealed class Recorder {
    /// <summary>RAM saved with a case: the first megabyte and the high memory area.</summary>
    public const uint SavedRamLength = 0x110000;

    /// <summary>Port reads kept per call. A call that reads more is dropped.</summary>
    private const int MaximumPortReads = 50_000;

    private readonly LiftConfig _config;
    private readonly LiftPaths _paths;
    private readonly string? _framesDirectory;
    private readonly Dictionary<uint, InventoryRow> _functionsByLinear = [];
    private readonly Dictionary<string, FunctionCases> _cases = [];
    private readonly Dictionary<uint, List<OpenCase>> _openByReturn = [];
    private readonly List<OpenCase> _open = [];
    private EmulatorSession _session = null!;

    /// <summary>The program under check when the started program starts it, or null when they are the same.</summary>
    private CheckedProgram? _program;
    private int _saved;
    private int _abandoned;
    private int _endedWithProgram;

    public Recorder(LiftConfig config, LiftPaths paths, string? framesDirectory) {
        _config = config;
        _paths = paths;
        _framesDirectory = framesDirectory;
    }

    public void Run(string installed, string work, string? cdImage = null) {
        EmulatorSession.CheckCd(_config, cdImage);
        // Refuses a program with another hash, before anything of the last record is deleted.
        string driveC = EmulatorSession.PrepareDriveC(_config, _paths.GameDir, installed, work, "c");
        string dump = Path.Join(work, "dump");
        if (Directory.Exists(dump)) {
            Directory.Delete(dump, recursive: true);
        }
        string casesRoot = _paths.Cases(_config);
        if (Directory.Exists(casesRoot)) {
            Directory.Delete(casesRoot, recursive: true);
        }
        // The cases and the generated code come from the same run; a record that fails leaves neither.
        string generated = _paths.Generated(_config);
        if (Directory.Exists(generated)) {
            Directory.Delete(generated, recursive: true);
        }
        // The reports are about the cases and the code deleted above, and inventory would still combine them.
        string reports = _paths.Reports(_config);
        if (Directory.Exists(reports)) {
            Directory.Delete(reports, recursive: true);
        }
        using EmulatorSession session = EmulatorSession.Create(_config, driveC, dump, cdImage);
        _session = session;
        Machine machine = session.Machine;
        PortTap tap = PortTap.Install(machine.IoPortDispatcher);
        tap.OnRead = OnPortRead;

        Inventory inventory = Inventory.Load(_paths.InventoryPath(_config));
        if (session.Map is { } map) {
            WatchEntries(inventory, map);
        } else {
            // An unusable address fails here, and not when the program is loaded.
            foreach (InventoryRow row in inventory.Rows) {
                _ = row.StartAddress;
            }
            CheckedProgram program = new(_config, session);
            _program = program;
            program.Follow(first => {
                EndOpenCalls();
                if (first) {
                    WatchEntries(inventory, program.Map!);
                }
            });
        }
        foreach (InputStep step in _config.Input) {
            machine.EmulatorBreakpointsManager.ToggleBreakPoint(
                new AddressBreakPoint(BreakPointType.CPU_CYCLES, step.Cycle, (_, _) => Apply(step), true), true);
        }
        machine.EmulatorBreakpointsManager.ToggleBreakPoint(
            new AddressBreakPoint(BreakPointType.CPU_CYCLES, _config.StopAfterCycles, (_, _) => {
                SaveFrame("end");
                session.Injection.ProgramExecutor.RequestStop();
            }, true), true);

        session.Injection.HeadlessModeStart();

        if (_program is { } followed) {
            if (followed.Problem is { } problem) {
                throw new InvalidDataException(problem);
            }
            if (followed.Map is null) {
                throw new InvalidDataException(
                    $"the run ended at cycle {machine.CpuState.Cycles} and never started {_config.CheckedProgram}; DOS loaded: {followed.LoadedPrograms}");
            }
            Console.WriteLine($"calls dropped because {_config.CheckedProgram} ended during them {_endedWithProgram}, loads of it at another segment, which are not recorded, {followed.LoadsElsewhere}");
        }
        int reached = _cases.Count(entry => entry.Value.Saved > 0);
        Console.WriteLine($"cycles {machine.CpuState.Cycles}, functions with cases {reached}, cases {_saved}, calls dropped for reading ports more than {MaximumPortReads} times {_abandoned}, calls still open at the end {_open.Count}");
        CopyGeneratedProject(dump);
    }

    private void WatchEntries(Inventory inventory, AddressMap map) {
        Console.WriteLine($"load segment {map.LoadSegment:X4}");
        foreach (InventoryRow row in inventory.Rows) {
            (ushort segment, ushort offset) = row.StartAddress;
            uint linear = map.ToRunLinear(segment, offset);
            _functionsByLinear[linear] = row;
            _session.Machine.EmulatorBreakpointsManager.ToggleBreakPoint(
                new AddressBreakPoint(BreakPointType.CPU_EXECUTION_ADDRESS, linear, (_, _) => OnEntry(row), false), true);
        }
    }

    /// <summary>
    /// False when the program under check is not in memory, so the code at its addresses is another
    /// program's. The calls open when it ended never return, and are dropped.
    /// </summary>
    private bool IsProgramLoaded() {
        if (_program is null || _program.IsLoaded) {
            return true;
        }
        EndOpenCalls();
        return false;
    }

    private void EndOpenCalls() {
        _endedWithProgram += _open.Count;
        for (int i = _open.Count - 1; i >= 0; i--) {
            Drop(_open[i]);
        }
    }

    private void OnEntry(InventoryRow row) {
        if (!IsProgramLoaded()) {
            return;
        }
        State state = _session.Machine.CpuState;
        if (!_cases.TryGetValue(row.Start, out FunctionCases? cases)) {
            cases = new FunctionCases();
            _cases[row.Start] = cases;
        }
        cases.Calls++;
        if (_program?.Map is { } map && (state.CS, state.IP) == map.ToRun(row.StartAddress.Segment, row.StartAddress.Offset)
            && _session.Machine.CfgCpu.ExecutionContextManager.ExecutingNode is { } node) {
            cases.Entries.Add(node);
        }
        int wanted = _config.CasesPerFunction;
        if (cases.Saved >= wanted || cases.Saved + cases.Open >= 2 * wanted) {
            return;
        }
        Registers entry = Registers.Read(state);
        string signature = (entry with { Esp = 0, Ip = 0 }).ToString();
        bool fresh = cases.Signatures.Add(signature);
        if (!fresh && cases.Saved + cases.Open >= 2) {
            return;
        }
        uint stack = state.StackPhysicalAddress;
        ushort returnIp = _session.Machine.Memory.UInt16[stack];
        ushort returnCs = _session.Machine.Memory.UInt16[stack + 2];
        MachineDevices devices = MachineDevices.Pic | MachineDevices.Pit | MachineDevices.Ems;
        if (_config.CdDrive is not null) {
            devices |= MachineDevices.CdRom;
        }
        OpenCase open = new() {
            Function = row.Start,
            Entry = entry,
            Cycle = state.Cycles,
            Ram = _session.Machine.Memory.ReadRam(SavedRamLength),
            StackPhysical = stack,
            Depth = Depth,
            Files = DosFiles.Read(_session.Machine.Dos.FileManager),
            Devices = _session.Machine.CaptureDeviceState(devices),
            Near = ((ushort)state.CS, returnIp),
            Far = (returnCs, returnIp),
        };
        cases.Open++;
        _open.Add(open);
        WatchReturn(open, (uint)(state.CS * 16 + returnIp));
        WatchReturn(open, (uint)(returnCs * 16 + returnIp));
    }

    private void WatchReturn(OpenCase open, uint linear) {
        if (!_openByReturn.TryGetValue(linear, out List<OpenCase>? list)) {
            list = [];
            _openByReturn[linear] = list;
            _session.Machine.EmulatorBreakpointsManager.ToggleBreakPoint(
                new AddressBreakPoint(BreakPointType.CPU_EXECUTION_ADDRESS, linear, (_, _) => OnReturnCandidate(linear), false), true);
        }
        if (!list.Contains(open)) {
            list.Add(open);
        }
    }

    private void OnReturnCandidate(uint linear) {
        List<OpenCase> list = _openByReturn[linear];
        if (list.Count == 0 || !IsProgramLoaded()) {
            return;
        }
        State state = _session.Machine.CpuState;
        int depth = Depth;
        for (int i = list.Count - 1; i >= 0; i--) {
            OpenCase open = list[i];
            if (open.Depth != depth || state.StackPhysicalAddress <= open.StackPhysical) {
                continue;
            }
            string kind;
            if (state.CS == open.Near.Cs && state.IP == open.Near.Ip) {
                kind = "near";
            } else if (state.CS == open.Far.Cs && state.IP == open.Far.Ip) {
                kind = "far";
            } else {
                continue;
            }
            Close(open, kind);
        }
    }

    private void Close(OpenCase open, string kind) {
        foreach (List<OpenCase> list in _openByReturn.Values) {
            list.Remove(open);
        }
        _open.Remove(open);
        FunctionCases cases = _cases[open.Function];
        cases.Open--;
        if (cases.Saved >= _config.CasesPerFunction) {
            return;
        }
        State state = _session.Machine.CpuState;
        (ushort runSegment, ushort runOffset) = (open.Entry.Cs, open.Entry.Ip);
        CaseData data = new() {
            Function = open.Function,
            RunEntry = $"{runSegment:X4}:{runOffset:X4}",
            Cycle = open.Cycle,
            Entry = open.Entry,
            ReturnAddress = $"{state.CS:X4}:{state.IP:X4}",
            ReturnKind = kind,
            Exit = Registers.Read(state),
            PortReads = open.PortReads,
            InterruptedByHardware = open.InterruptedByHardware,
            Files = open.Files,
            Devices = open.Devices,
        };
        string directory = Path.Join(_paths.Cases(_config), Inventory.Key(open.Function), cases.Saved.ToString(System.Globalization.CultureInfo.InvariantCulture));
        data.Save(directory, open.Ram);
        cases.Saved++;
        _saved++;
    }

    private void OnPortRead(PortAccess access) {
        if (_open.Count == 0 || !IsProgramLoaded()) {
            return;
        }
        int depth = Depth;
        for (int i = _open.Count - 1; i >= 0; i--) {
            OpenCase open = _open[i];
            if (open.Depth == depth) {
                open.PortReads.Add(access);
                if (open.PortReads.Count >= MaximumPortReads) {
                    Abandon(open);
                }
            } else if (depth > open.Depth) {
                open.InterruptedByHardware = true;
            }
        }
    }

    /// <summary>Stops following a call that will not be saved, so it costs nothing more.</summary>
    private void Abandon(OpenCase open) {
        Drop(open);
        _abandoned++;
    }

    private void Drop(OpenCase open) {
        foreach (List<OpenCase> list in _openByReturn.Values) {
            list.Remove(open);
        }
        _open.Remove(open);
        _cases[open.Function].Open--;
    }

    private int Depth => _session.Machine.CfgCpu.ExecutionContextManager.CurrentExecutionContext.Depth;

    private void Apply(InputStep step) {
        InputEventHub hub = _session.Machine.InputEventHub;
        if (step.Key is not null) {
            PcKeyboardKey key = Enum.Parse<PcKeyboardKey>(step.Key, ignoreCase: true);
            hub.PostKeyboardEvent(new KeyboardEventArgs(KeyboardScancodeConverter.ConvertToPhysicalKey(key), step.Pressed));
        } else if (step.MouseMove is { Length: 2 } move) {
            hub.PostMouseMoveEvent(new MouseMoveEventArgs(move[0], move[1]));
        } else if (step.MouseButton is not null) {
            hub.PostMouseButtonEvent(new MouseButtonEventArgs(Enum.Parse<MouseButton>(step.MouseButton, ignoreCase: true), step.Pressed));
        }
        if (step.Frame is not null) {
            SaveFrame(step.Frame);
        }
    }

    /// <summary>Saves the last rendered frame as a BMP when record was given --frames.</summary>
    private void SaveFrame(string name) {
        if (_framesDirectory is null) {
            return;
        }
        // The renderer is reachable only through the MCP services, which Spice86 keeps internal.
        object services = typeof(Spice86.Spice86DependencyInjection)
            .GetProperty("McpServices", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(_session.Injection)!;
        IVgaRenderer renderer = (IVgaRenderer)services.GetType().GetProperty("VgaRenderer")!.GetValue(services)!;
        int width = renderer.FrameInfo.Width;
        int height = renderer.FrameInfo.Height;
        uint[] pixels = new uint[width * height];
        renderer.CopyLastFrame(pixels);
        Directory.CreateDirectory(_framesDirectory);
        string path = Path.Join(_framesDirectory, $"{name}.bmp");
        Bitmap.Write(path, width, height, pixels);
        Console.WriteLine($"frame {path} at cycle {_session.Machine.CpuState.Cycles}");
    }

    internal void CopyGeneratedProject(string dump) {
        string? project = Directory.GetDirectories(dump, "GeneratedProject", SearchOption.AllDirectories).FirstOrDefault();
        if (project is null) {
            throw new InvalidDataException($"{dump} has no generated project: Spice86 generated no C# from this run");
        }
        string target = _paths.Generated(_config);
        Directory.CreateDirectory(target);
        foreach (string file in Directory.GetFiles(project, "*.cs")) {
            File.Copy(file, Path.Join(target, Path.GetFileName(file)));
        }
        if (_program?.Map is { } map) {
            File.Copy(Path.Join(project, GeneratedCodeManifest.FileName), Path.Join(target, GeneratedCodeManifest.FileName));
            Revisions.WriteGenerated(target, _config, map.LoadSegment.ToString("X4", System.Globalization.CultureInfo.InvariantCulture),
                EnteredFunctions());
        } else {
            Revisions.WriteGenerated(target, _config);
        }
        Console.WriteLine($"generated code: {target}");
    }

    /// <summary>
    /// The functions of the program under check that the generator can have a method for, with the ids of the
    /// instructions they were entered at. A function the program only ran on into, from the instruction
    /// before it, lies inside a block of the function before, and a method at its address is another program's.
    /// </summary>
    private SortedDictionary<string, int[]> EnteredFunctions() {
        SortedDictionary<string, int[]> result = new(StringComparer.Ordinal);
        foreach ((string start, FunctionCases cases) in _cases) {
            int[] ids = [.. cases.Entries.Select(Current)
                .Where(node => node.ContainingBlock is not { } block || ReferenceEquals(block.Entry, node))
                // A selector's method goes on to the version memory holds, so it comes before theirs.
                .OrderByDescending(node => node is SelectorNode).ThenBy(node => node.Id)
                .Select(node => node.Id).Distinct()];
            if (ids.Length > 0) {
                result[start] = ids;
            }
        }
        return result;
    }

    /// <summary>
    /// The instruction that stands for <paramref name="node"/> at the end of the run: the CPU replaces
    /// instructions that differ only in a changed operand by one.
    /// </summary>
    private ICfgNode Current(ICfgNode node) =>
        node is CfgInstruction { ContainingBlock: null } replaced
            ? _session.Machine.CfgCpu.CfgNodeFeeder.NodeIndex.GetAtAddressMatchingFinalSignature(replaced.Address, replaced.SignatureFinal) ?? node
            : node;

    private sealed class FunctionCases {
        public int Calls;
        public int Saved;
        public int Open;
        public HashSet<string> Signatures { get; } = [];

        /// <summary>The versions of the first instruction that ran, for a program that another one starts.</summary>
        public HashSet<ICfgNode> Entries { get; } = [];
    }

    private sealed class OpenCase {
        public required string Function { get; init; }
        public required Registers Entry { get; init; }
        public required long Cycle { get; init; }
        public required byte[] Ram { get; init; }
        public required uint StackPhysical { get; init; }
        public required int Depth { get; init; }
        public required List<OpenFile> Files { get; init; }
        public required MachineDeviceState Devices { get; init; }
        public required (ushort Cs, ushort Ip) Near { get; init; }
        public required (ushort Cs, ushort Ip) Far { get; init; }
        public List<PortAccess> PortReads { get; } = [];
        public bool InterruptedByHardware { get; set; }
    }
}

internal static class Bitmap {
    public static void Write(string path, int width, int height, uint[] pixels) {
        using BinaryWriter writer = new(File.Create(path));
        int imageSize = width * height * 4;
        writer.Write((byte)'B');
        writer.Write((byte)'M');
        writer.Write(54 + imageSize);
        writer.Write(0);
        writer.Write(54);
        writer.Write(40);
        writer.Write(width);
        writer.Write(-height);
        writer.Write((short)1);
        writer.Write((short)32);
        writer.Write(0);
        writer.Write(imageSize);
        writer.Write(2835);
        writer.Write(2835);
        writer.Write(0);
        writer.Write(0);
        foreach (uint pixel in pixels) {
            writer.Write(pixel);
        }
    }
}
