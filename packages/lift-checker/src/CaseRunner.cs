namespace RefurbishedDinosaurs.LiftChecker;

using Spice86.Core.Emulator.CPU;
using Spice86.Core.Emulator.CPU.CfgCpu;
using Spice86.Core.Emulator.CPU.CfgCpu.Linker;
using Spice86.Core.Emulator.CPU.CfgCpu.ParsedInstruction;
using Spice86.Core.Emulator.CPU.CfgCpu.ParsedInstruction.SelfModifying;
using Spice86.Core.Emulator.CPU.InterruptDelivery;
using Spice86.Core.Emulator.Devices.ExternalInput;
using Spice86.Core.Emulator.InterruptHandlers;
using Spice86.Core.Emulator.InterruptHandlers.Common.Contracts;
using Spice86.Core.Emulator.InterruptHandlers.Dos.Ems;
using Spice86.Core.Emulator.Function;
using Spice86.Core.Emulator.Memory;
using Spice86.Core.Emulator.OperatingSystem;
using Spice86.Core.Emulator.OperatingSystem.Enums;
using Spice86.Core.Emulator.OperatingSystem.Structures;
using Spice86.Core.Emulator.VM;
using Spice86.Core.Emulator.VM.Breakpoint;
using Spice86.Shared.Emulator.Memory;
using Spice86.Shared.Emulator.VM.Breakpoint;

/// <summary>The bridge the compiled generated code calls into.</summary>
public static class LiftHost {
    /// <summary>The runner of the case under check, which the generated code reports to.</summary>
    public static CaseRunner Current { get; set; } = null!;
}

/// <summary>A copy of a case ran past the instruction limit or failed.</summary>
internal sealed class CopyFailedException : Exception {
    public CopyFailedException(string message) : base(message) {
    }
}

/// <summary>What one copy of a case did.</summary>
internal sealed class CopyResult {
    /// <summary>The first <see cref="KeptEvents"/> events, in order.</summary>
    public List<string> Events { get; } = [];

    /// <summary>The emulated CPU cycles the copy took: one per instruction, a REP string instruction counting once.</summary>
    public long Cycles { get; set; }

    /// <summary>How many events the copy logged, kept or not.</summary>
    public long EventCount { get; set; }

    /// <summary>A hash of the whole copy's events other than memory writes, in order.</summary>
    public ulong OtherHash { get; set; } = 14695981039346656037UL;

    /// <summary>How many events other than memory writes the whole copy logged, kept or not.</summary>
    public long OtherEvents { get; set; }

    /// <summary>
    /// The memory writes of the whole copy that fell outside the frame region as the copy had
    /// reached it at the time of the write: below the lowest SP so far (less the push margin) or at
    /// or above the entry SP on the entry stack segment, or anywhere else.
    /// </summary>
    public long WritesOutsideFrame { get; set; }

    /// <summary>The first 1088 KiB of memory when the copy ended.</summary>
    public byte[]? FinalRam { get; set; }

    /// <summary>
    /// The state of the EMS driver when the copy ended, or null for a case that did not save the driver's
    /// state, whose copies start with different ones. It holds the pages that are not mapped, which
    /// <see cref="FinalRam"/> does not.
    /// </summary>
    public EmsState? FinalEms { get; set; }

    /// <summary>
    /// A copy that fills the screen logs millions of byte writes. Past this many events, writes are
    /// only counted and the memory at the end is compared; the other events are hashed in order.
    /// </summary>
    public const int KeptEvents = 200_000;

    public void Add(string text) {
        EventCount++;
        if (Events.Count < KeptEvents) {
            Events.Add(text);
        }
        if (!text.StartsWith("W ", StringComparison.Ordinal)) {
            OtherEvents++;
            foreach (char c in text) {
                OtherHash = (OtherHash ^ c) * 1099511628211UL;
            }
            OtherHash = (OtherHash ^ 0x0A) * 1099511628211UL;
        }
    }
    public HashSet<(ushort Offset, bool Taken)> Branches { get; } = [];
    public Registers? Exit { get; set; }
    public string? Failure { get; set; }

    /// <summary>The first problem reopening the recorded DOS files, if any.</summary>
    public string? FileRestoreProblem { get; set; }

    /// <summary>Port reads the replay had no recorded value for. A copy stuck in a polling loop makes millions, so only the count and the first are kept.</summary>
    public long UnrecordedReadCount { get; set; }

    public string? FirstUnrecordedRead { get; set; }

    /// <summary>The lowest SP the copy reached on the stack segment the function was entered with.</summary>
    public int LowestStack { get; set; } = int.MaxValue;

    /// <summary>
    /// The hardware interrupt requests the copy would have taken, from the delivery hold: IRQ, vector and
    /// the CS:IP where the CPU, with its interrupt flag set, first asked for each.
    /// </summary>
    public List<string> HeldInterrupts { get; } = [];
}

/// <summary>
/// Runs the two copies of a case on one machine: the original's code from the function's entry, and
/// the function's generated method with every callee run as the original's code. Both copies log
/// memory writes (by byte), port reads and writes, the interrupts and DOS or BIOS services the
/// function's own code calls, and the calls it makes with the registers at each callee's entry.
/// Hardware interrupt delivery is held for the length of each copy, and the interrupt controllers,
/// the timer, the EMS driver and the CD-ROM drive start each copy in the state the recorded call found them in.
/// </summary>
public sealed class CaseRunner : IServiceCallObserver {
    /// <summary>CF, PF, AF, ZF, SF, TF, IF, DF and OF.</summary>
    internal const uint FlagMask = 0x0FD5;

    private enum Mode { None, Original, Lifted }

    private readonly Machine _machine;
    private readonly State _state;
    private readonly IMemory _memory;
    private readonly CfgCpu _cpu;
    private readonly PortTap _tap;
    private readonly Instructions _instructions;
    private readonly long _cyclesPerCopy;

    private Mode _mode;
    private CopyResult _result = new();
    private (ushort Segment, ushort Offset) _target;
    private int _generatedDepth;
    private bool _enterVariant;
    private int _originalDepth;
    private int _interruptDispatch;
    private readonly Stack<bool> _dispatchIsOwn = new();
    private int _ownDispatches;
    private InterruptDeliveryHold? _hold;
    private readonly InstalledInterruptHandlers _handlers;
    private long _cycleLimit;
    private readonly List<(uint Low, uint High)> _skippedWrites = [];
    private readonly List<Frame> _frames = [];
    private Previous? _previous;

    /// <summary>True when the function's own code has just resumed after a callee or an interrupt returned.</summary>
    private bool _resumed;

    /// <summary>
    /// The segments and offsets at which a generated function starts. The generated code jumps to a method
    /// by both, and a function of another program can start at the same address under another segment.
    /// </summary>
    private readonly HashSet<(ushort Segment, ushort Offset)> _functionEntries;

    /// <summary>
    /// The run addresses of the instructions printed in the generated methods of the function under
    /// check, or null when the
    /// generated code holds one program only. Several programs loaded at one address leave function
    /// entries of one inside functions of another, where the code runs on from the instruction before. The
    /// method also holds the code of a function that another program had at the same address, so an address
    /// the code jumps to is another function's even when it is in here.
    /// </summary>
    internal HashSet<uint>? OwnInstructions { get; set; }

    /// <summary>The offsets a call returns to other than the address it pushes, by that address.</summary>
    private readonly IReadOnlyDictionary<(ushort Segment, ushort Offset), IReadOnlySet<ushort>> _redirectedReturns;

    private CaseData? _case;

    internal CaseRunner(Machine machine, PortTap tap, long cyclesPerCopy, HashSet<(ushort Segment, ushort Offset)> functionEntries,
        IReadOnlyDictionary<(ushort Segment, ushort Offset), IReadOnlySet<ushort>> redirectedReturns) {
        _functionEntries = functionEntries;
        _redirectedReturns = redirectedReturns;
        _machine = machine;
        _state = machine.CpuState;
        _memory = machine.Memory;
        _cpu = machine.CfgCpu;
        _tap = tap;
        _cyclesPerCopy = cyclesPerCopy;
        _instructions = new Instructions(_memory, _state);
        _handlers = machine.InstalledInterruptHandlers;
        _handlers.ServiceCallEvents.Observer = this;
        EmulatorBreakpointsManager breakpoints = machine.EmulatorBreakpointsManager;
        breakpoints.ToggleBreakPoint(new UnconditionalBreakPoint(BreakPointType.MEMORY_WRITE, (_, address) => OnWrite(address), false), true);
        breakpoints.ToggleBreakPoint(new UnconditionalBreakPoint(BreakPointType.CPU_EXECUTION_ADDRESS, (_, _) => OnExecute(), false), true);
        breakpoints.ToggleBreakPoint(new UnconditionalBreakPoint(BreakPointType.CPU_CYCLES, (_, _) => OnCycle(), false), true);
        tap.OnRead = access => Log($"PR {access.Port:X4}/{access.Width}={access.Value:X}");
        tap.OnWrite = access => Log($"PW {access.Port:X4}/{access.Width}={access.Value:X}");
        tap.OnUnrecordedRead = access => {
            _result.UnrecordedReadCount++;
            _result.FirstUnrecordedRead ??= $"{access.Port:X4}/{access.Width}";
        };
    }

    internal Instructions Instructions => _instructions;

    /// <summary>Runs the original's code from the entry the case recorded until it returns.</summary>
    internal CopyResult RunOriginal(CaseData data, byte[] ram, (ushort Segment, ushort Offset) entry) {
        Start(data, ram, entry, Mode.Original);
        try {
            InterpretUntilReturn(data);
        } catch (Exception exception) when (exception is not OutOfMemoryException) {
            _result.Failure = Describe(exception);
        }
        return Finish();
    }

    /// <summary>Runs the generated method of the function, with callees run as the original's code.</summary>
    internal CopyResult RunLifted(CaseData data, byte[] ram, (ushort Segment, ushort Offset) entry, Func<int, Action> generated) {
        Start(data, ram, entry, Mode.Lifted);
        try {
            Action returnAction = generated(0);
            returnAction();
            if (!AtReturn(data)) {
                InterpretUntilReturn(data);
            }
        } catch (Exception exception) when (exception is not OutOfMemoryException) {
            _result.Failure = Describe(exception);
        }
        return Finish();
    }

    private void Start(CaseData data, byte[] ram, (ushort Segment, ushort Offset) entry, Mode mode) {
        LoadRam(ram);
        data.Entry.Write(_state);
        ForgetNextNode();
        if (data.Devices is { } devices) {
            // After LoadRam: it writes the page frame's bytes to the pages the copy before left mapped, where a
            // changed byte drops the instruction parsed from it. The EMS driver's own pages then replace those.
            _machine.RestoreDeviceState(devices);
        }
        // CD files must be reopened after the snapshot restores the drive and media state.
        string? fileProblem = DosFiles.Apply(_machine.Dos.FileManager, data.Files);
        // Held, not masked: the program's own masks stay as restored, and the hold lists where the copy
        // would have been interrupted. Under a hold the generated code's CheckExternalEvents also leaves
        // input and device events pending, as the interpreter's ExecuteNext does.
        _hold = _cpu.InterruptGate.HoldDelivery();
        _case = data;
        _state.IsRunning = true;
        _result = new CopyResult { LowestStack = (ushort)data.Entry.Esp, FileRestoreProblem = fileProblem };
        _target = entry;
        _generatedDepth = 0;
        _enterVariant = false;
        _originalDepth = 0;
        _interruptDispatch = 0;
        _dispatchIsOwn.Clear();
        _ownDispatches = 0;
        _skippedWrites.Clear();
        _frames.Clear();
        _previous = null;
        _resumed = false;
        _trackedCycle = -1;
        _startCycle = _state.Cycles;
        _cycleLimit = _state.Cycles + _cyclesPerCopy;
        _tap.StartReplay(data.PortReads);
        _mode = mode;
    }

    /// <summary>
    /// Puts a case's memory in the machine. Spice86 keeps the instructions it has parsed and drops one
    /// only when a write it monitors changes its bytes, and <c>WriteRam</c> is not monitored. So the
    /// bytes that change are first written through the monitored path; otherwise code that another
    /// case or the previous copy had at the same address would run in place of this case's. Video
    /// memory holds no code, and above 1 MiB the monitored path depends on the A20 line, so both are
    /// left to <c>WriteRam</c>.
    /// </summary>
    internal void LoadRam(byte[] ram) {
        byte[] current = _memory.ReadRam((uint)Math.Min(ram.Length, 0x100000));
        for (int address = 0; address < current.Length; address++) {
            if (current[address] != ram[address] && address is < 0xA0000 or >= 0xC0000) {
                _memory.UInt8[(uint)address] = ram[address];
            }
        }
        _memory.WriteRam(ram);
    }

    /// <summary>
    /// Makes the CPU parse the instruction at CS:IP next. After CS:IP is set by hand it would otherwise
    /// go by the instruction that followed the last one it ran: report that one to the breakpoints
    /// first, or fail when its bytes have changed.
    /// </summary>
    private void ForgetNextNode() {
        ExecutionContext context = _cpu.ExecutionContextManager.CurrentExecutionContext;
        context.LastExecuted = null;
        context.NodeToExecuteNextAccordingToGraph = null;
    }

    private CopyResult Finish() {
        _mode = Mode.None;
        _tap.StopReplay();
        if (_hold is { } hold) {
            foreach (HardwareInterruptRequest delivery in hold.HeldDeliveries) {
                _result.HeldInterrupts.Add($"IRQ {delivery.Irq} (INT {delivery.VectorNumber:X2}) at {delivery.Point.Address}");
            }
            if (hold.DroppedDeliveryCount > 0) {
                _result.HeldInterrupts.Add($"{hold.DroppedDeliveryCount} more");
            }
            hold.Dispose();
            _hold = null;
        }
        _result.Exit = Registers.Read(_state);
        _result.Cycles = _state.Cycles - _startCycle;
        _result.FinalRam = _memory.ReadRam(Recorder.SavedRamLength);
        if (_case?.Devices?.Ems is not null) {
            _result.FinalEms = _machine.CaptureDeviceState(MachineDevices.Ems).Ems;
        }
        return _result;
    }

    private bool AtReturn(CaseData data) {
        (ushort cs, ushort ip) = Inventory.ParseAddress(data.ReturnAddress);
        return _state.CS == cs && _state.IP == ip && StackPhysical > StackPhysicalOf(data.Entry);
    }

    private void InterpretUntilReturn(CaseData data) {
        while (!AtReturn(data)) {
            _cpu.ExecuteNext();
            if (!_state.IsRunning) {
                throw new CopyFailedException("the machine stopped");
            }
        }
    }

    private uint StackPhysical => _state.StackPhysicalAddress;

    private static uint StackPhysicalOf(Registers registers) => (uint)(registers.Ss * 16 + (ushort)registers.Esp);

    private static string Describe(Exception exception) {
        Exception inner = exception;
        while (inner.InnerException is not null && inner is System.Reflection.TargetInvocationException or Spice86.Core.Emulator.Errors.InvalidVMOperationException) {
            inner = inner.InnerException;
        }
        string message = inner.Message.ReplaceLineEndings(" ");
        if (message.Length > 300) {
            message = message[..300];
        }
        return $"{inner.GetType().Name}: {message}";
    }

    private void Log(string text) {
        if (_mode != Mode.None) {
            _result.Add(text);
        }
    }

    private void OnWrite(long address) {
        if (_mode == Mode.None) {
            return;
        }
        NoteStack();
        foreach ((uint low, uint high) in _skippedWrites) {
            if (address >= low && address < high) {
                return;
            }
        }
        if (!InFrameSoFar((uint)address)) {
            _result.WritesOutsideFrame++;
        }
        if (_result.Events.Count >= CopyResult.KeptEvents) {
            _result.EventCount++;
            if (_result.EventCount > MaximumEvents) {
                throw new CopyFailedException($"more than {MaximumEvents} events without a return");
            }
            return;
        }
        _result.Add($"W {address:X5}={_memory.CurrentlyWritingByte:X2}");
    }

    /// <summary>
    /// Whether <paramref name="address"/> lies in the frame region as this copy has reached it so
    /// far, with the same push margin <see cref="Comparison"/> uses. The comparison's region starts at
    /// the lower of the two copies' lowest SPs, so a write counted as in the frame here is in the
    /// comparison's frame region too.
    /// </summary>
    private bool InFrameSoFar(uint address) {
        if (_case is null) {
            return false;
        }
        uint segmentBase = (uint)_case.Entry.Ss * 16;
        int entrySp = (ushort)_case.Entry.Esp;
        uint low = segmentBase + (uint)Math.Max(0, Math.Min(_result.LowestStack, entrySp) - Comparison.PushMargin);
        return address >= low && address < segmentBase + (uint)entrySp;
    }

    /// <summary>
    /// Keeps the lowest SP the copy reached on its entry stack segment, which bounds the frame region
    /// from below: with DS = SS the data segment's globals lie below the entry SP too.
    /// </summary>
    private void NoteStack() {
        if (_case is not null && _state.SS == _case.Entry.Ss && _state.SP < _result.LowestStack) {
            _result.LowestStack = _state.SP;
        }
    }

    private void OnCycle() {
        if (_mode != Mode.None && _state.Cycles >= _cycleLimit) {
            throw new CopyFailedException($"no return within {_cyclesPerCopy} cycles");
        }
    }

    private long _trackedCycle = -1;
    private long _startCycle;

    /// <summary>
    /// Spice86 counts a whole REP string instruction as one cycle, so a copy that fills video memory
    /// while it waits for a timer tick the delivery hold keeps back can write billions of bytes
    /// under the cycle limit. This ends it.
    /// </summary>
    private const long MaximumEvents = 50_000_000;
    private void OnExecute() {
        if (_mode == Mode.None) {
            return;
        }
        if (_state.Cycles >= _cycleLimit) {
            throw new CopyFailedException($"no return within {_cyclesPerCopy} cycles");
        }
        NoteStack();
        // A selector picks the version of a changed instruction that memory holds. The CPU reports it at
        // the instruction's address, and then the instruction itself.
        if (_mode == Mode.Original && _state.Cycles != _trackedCycle && _cpu.ExecutionContextManager.ExecutingNode is not SelectorNode) {
            // The CPU can report the same instruction twice before running it (the first one after
            // CS:IP was set by hand); follow each instruction once.
            _trackedCycle = _state.Cycles;
            TrackOriginal(_state.CS, _state.IP);
        }
    }

    /// <summary>
    /// Follows the original's code: whether it runs the function's own instructions or a callee's,
    /// which way each conditional branch of its own went, and the calls and interrupts it makes.
    /// </summary>
    private void TrackOriginal(ushort cs, ushort ip) {
        while (_frames.Count > 0) {
            Frame frame = _frames[^1];
            if (!IsReturnTo(frame.ReturnCs, frame.ReturnIp) || StackPhysical <= frame.Stack) {
                break;
            }
            _frames.RemoveAt(_frames.Count - 1);
            _resumed = true;
            if (frame.Interrupt) {
                _skippedWrites.RemoveAt(_skippedWrites.Count - 1);
            }
        }
        if (_frames.Count > 0) {
            _previous = null;
            return;
        }
        bool resumed = _resumed;
        _resumed = false;
        bool ranOn = false;
        if (_previous is { } previous) {
            bool fellThrough = cs == previous.NextCs && ip == previous.NextIp;
            ranOn = fellThrough && previous.Class == InstructionClass.Other;
            if (previous.Class == InstructionClass.ConditionalBranch && previous.Segment == _target.Segment) {
                _result.Branches.Add((previous.Offset, !fellThrough));
            }
            if (previous.Class == InstructionClass.Call && !fellThrough) {
                LogCall(cs, ip);
                _frames.Add(new Frame(previous.NextCs, previous.NextIp, StackPhysical, false));
                _previous = null;
                return;
            }
        }
        if ((_previous is not null || resumed) && _functionEntries.Contains((cs, ip))
            && !(ranOn && OwnInstructions?.Contains((uint)(cs * 16 + ip)) == true)
            && (cs != _target.Segment || ip != _target.Offset)) {
            // The function's own code went on into another function without a call, which the
            // generated code does as a jump to that function's method. The rest of the case is that
            // function's code in both copies.
            LogTransfer("JMP", cs, ip);
            _frames.Add(new Frame(0, 0, uint.MaxValue, false));
            _previous = null;
            return;
        }
        (InstructionClass kind, byte vector) = _instructions.Classify(cs, ip);
        int length = _cpu.ExecutionContextManager.ExecutingNode is CfgInstruction node ? node.Length : _instructions.Length(cs, ip);
        ushort next = (ushort)(ip + length);
        if (kind == InstructionClass.Interrupt) {
            if (!ReachesServiceStub(vector)) {
                Log($"INT {vector:X2}");
            }
            uint stack = StackPhysical;
            _skippedWrites.Add((stack - 6, stack));
            _frames.Add(new Frame(cs, next, stack - 6, true));
            _previous = null;
            return;
        }
        _previous = new Previous(cs, ip, kind, cs, next);
    }

    /// <summary>
    /// Whether CS:IP is where a call that pushed this return address goes on: that address, or one the
    /// record saw the call return to instead.
    /// </summary>
    private bool IsReturnTo(ushort returnCs, ushort returnIp) =>
        _state.CS == returnCs && (_state.IP == returnIp
            || (_redirectedReturns.TryGetValue((returnCs, returnIp), out IReadOnlySet<ushort>? offsets) && offsets.Contains(_state.IP)));

    private void LogCall(ushort cs, ushort ip) => LogTransfer("CALL", cs, ip);

    private void LogTransfer(string kind, ushort cs, ushort ip) {
        Registers registers = Registers.Read(_state);
        Log($"{kind} {cs:X4}:{ip:X4} EAX={registers.Eax:X} ECX={registers.Ecx:X} EDX={registers.Edx:X} EBX={registers.Ebx:X} " +
            $"ESP={registers.Esp:X} EBP={registers.Ebp:X} ESI={registers.Esi:X} EDI={registers.Edi:X} ES={registers.Es:X} " +
            $"SS={registers.Ss:X} DS={registers.Ds:X} FS={registers.Fs:X} GS={registers.Gs:X} FLAGS={registers.Flags & FlagMask:X}");
    }

    // The methods below are called by the compiled generated code.

    /// <summary>
    /// True when the vector leads to the stub of a Spice86 handler that reports its service calls. Such an
    /// interrupt is logged as the service event the stub raises, which a direct call of the service from
    /// generated code raises too, so neither copy logs it as an INT. An interrupt through a vector the
    /// program set, or to a handler that reports nothing, is logged as an INT.
    /// </summary>
    private bool ReachesServiceStub(byte vector) {
        if (_handlers.ServiceCallEvents.ObserverFor(vector) is null
            || !_handlers.TryGetHandler(vector, out IInterruptHandler? handler) || handler is not InterruptHandler
            || !_handlers.TryGetInstalledAddress(vector, out SegmentedAddress stub)) {
            return false;
        }
        uint entry = (uint)vector * 4;
        return _memory.UInt16[entry] == stub.Offset && _memory.UInt16[entry + 2] == stub.Segment;
    }

    /// <summary>
    /// A DOS or BIOS service is about to run. It is logged when the function's own code called it:
    /// through an INT of its own (the original's copy, and InterruptCall in the generated copy), or
    /// directly from the generated method (Spice86 reports that from the generated
    /// <c>ServiceCalled</c> statement). The event holds the vector, the selector, the service and the
    /// inputs its entry binds; for a service whose entry binds no implementation, which is always reached
    /// through the stub, it holds the registers and flags instead.
    /// </summary>
    public void OnServiceCall(in ServiceCall call) {
        bool own = _mode switch {
            Mode.Original => _frames.Count == 1 && _frames[0].Interrupt,
            Mode.Lifted => _ownDispatches > 0 || (_originalDepth == 0 && _interruptDispatch == 0),
            _ => false,
        };
        if (!own) {
            return;
        }
        string selector = call.Selector is { } value ? $"/{value:X2}" : "";
        string inputs;
        if (call.Entry.Implementation is null) {
            Registers registers = Registers.Read(_state);
            inputs = $"EAX={registers.Eax:X} ECX={registers.Ecx:X} EDX={registers.Edx:X} EBX={registers.Ebx:X} " +
                $"EBP={registers.Ebp:X} ESI={registers.Esi:X} EDI={registers.Edi:X} ES={registers.Es:X} DS={registers.Ds:X} " +
                $"FLAGS={registers.Flags & FlagMask:X}";
        } else {
            inputs = string.Join(' ', call.Inputs.Select(input => $"{input.Binding}={input.Value:X}"));
        }
        Log($"SVC {call.Vector:X2}{selector} {call.Entry.Name} {inputs}".TrimEnd());
    }

    /// <summary>InterruptCall in the generated code is about to raise an interrupt.</summary>
    public void Interrupt(byte vector) {
        if (_mode == Mode.Lifted && _originalDepth == 0 && !ReachesServiceStub(vector)) {
            Log($"INT {vector:X2}");
        }
    }

    /// <summary>InterruptCall is about to push the interrupt frame and run the vector's handler.</summary>
    public void BeginInterruptDispatch() {
        bool own = _mode == Mode.Lifted && _originalDepth == 0 && _interruptDispatch == 0;
        _dispatchIsOwn.Push(own);
        if (own) {
            _ownDispatches++;
        }
        _interruptDispatch++;
        uint stack = StackPhysical;
        _skippedWrites.Add((stack - 6, stack));
    }

    /// <summary>InterruptCall has returned from the vector's handler.</summary>
    public void EndInterruptDispatch() {
        _interruptDispatch--;
        if (_dispatchIsOwn.Pop()) {
            _ownDispatches--;
        }
        _skippedWrites.RemoveAt(_skippedWrites.Count - 1);
    }

    /// <summary>True when the generated method at this address is the one under check and runs as generated code.</summary>
    public bool EnterGenerated(ushort segment, ushort offset) {
        bool variant = _enterVariant;
        _enterVariant = false;
        if (_mode == Mode.Lifted && (_generatedDepth == 0 || variant) && _originalDepth == 0
            && segment == _target.Segment && offset == _target.Offset) {
            _generatedDepth++;
            return true;
        }
        return false;
    }

    /// <summary>
    /// The generated method under check goes on in the method of the version of its code that memory
    /// holds, which runs as generated code too.
    /// </summary>
    public void EnterVariant() => _enterVariant = true;

    /// <summary>The generated method that <see cref="EnterGenerated"/> let run has returned.</summary>
    public void LeaveGenerated() => _generatedDepth--;

    /// <summary>
    /// Runs the original's code of a callee from its entry until it returns past the frame its caller
    /// pushed. The caller's helper (NearCall, FarCall or InterruptCall) has pushed the
    /// return address already.
    /// </summary>
    public void RunOriginal(ushort segment, ushort offset) {
        _state.CS = segment;
        _state.IP = offset;
        ForgetNextNode();
        if (_interruptDispatch == 0 && _originalDepth == 0) {
            LogCall(segment, offset);
        }
        uint stack = StackPhysical;
        ushort returnIp = _memory.UInt16[stack];
        ushort returnCs = _memory.UInt16[stack + 2];
        _originalDepth++;
        try {
            while (!(StackPhysical > stack
                     && (IsReturnTo(segment, returnIp) || IsReturnTo(returnCs, returnIp)))) {
                _cpu.ExecuteNext();
                if (!_state.IsRunning) {
                    throw new CopyFailedException("the machine stopped");
                }
            }
        } finally {
            _originalDepth--;
        }
    }

    /// <summary>
    /// The generated code of the function under check jumps to another function's method. That
    /// function runs as the original's code until the case's own return.
    /// </summary>
    public void Jump(ushort segment, ushort offset) {
        if (_mode != Mode.Lifted || _originalDepth != 0 || _interruptDispatch != 0 || _case is null) {
            throw new CopyFailedException($"a jump to {segment:X4}:{offset:X4} outside the function under check");
        }
        _state.CS = segment;
        _state.IP = offset;
        ForgetNextNode();
        LogTransfer("JMP", segment, offset);
        _originalDepth++;
        try {
            InterpretUntilReturn(_case);
        } finally {
            _originalDepth--;
        }
    }

    private readonly record struct Frame(ushort ReturnCs, ushort ReturnIp, uint Stack, bool Interrupt);

    private readonly record struct Previous(ushort Segment, ushort Offset, InstructionClass Class, ushort NextCs, ushort NextIp);
}

/// <summary>
/// The files DOS keeps open outside the program's memory. The check's machine never ran the program
/// up to the case, so before each copy the files the record saw open at the call's entry are opened
/// again at the same handles and positions, and any other file is closed.
/// </summary>
internal static class DosFiles {
    public static List<OpenFile> Read(DosFileManager manager) {
        List<OpenFile> files = [];
        for (int handle = 0; handle < manager.OpenFiles.Length; handle++) {
            if (manager.OpenFiles[handle] is DosFile file) {
                files.Add(new OpenFile(handle, file.Name, file.CanWrite, file.CanSeek ? file.Position : 0));
            }
        }
        return files;
    }

    /// <summary>
    /// Makes DOS's open files the recorded ones; returns the first problem, or null. A file that
    /// cannot be opened again leaves the others put back.
    /// </summary>
    public static string? Apply(DosFileManager manager, List<OpenFile> recorded) {
        string? problem = null;
        for (int handle = 0; handle < manager.OpenFiles.Length; handle++) {
            if (manager.OpenFiles[handle] is DosFile file
                && !recorded.Any(open => open.Handle == handle && open.Name == file.Name)) {
                manager.CloseFileOrDevice((ushort)handle);
            }
        }
        foreach (OpenFile open in recorded) {
            if (manager.OpenFiles[open.Handle] is DosFile same && same.Name == open.Name) {
                same.Position = open.Position;
                continue;
            }
            if (manager.OpenFiles[open.Handle] is not null) {
                problem ??= $"handle {open.Handle} is taken by a device";
                continue;
            }
            DosFileOperationResult result = manager.OpenFileOrDevice(open.Name, open.Writable ? FileAccessMode.ReadWrite : FileAccessMode.ReadOnly);
            if (result.IsError || result.Value is not uint opened) {
                problem ??= $"handle {open.Handle} could not be opened again";
                continue;
            }
            if (opened != open.Handle) {
                manager.ForceDuplicateFileHandle((ushort)opened, (ushort)open.Handle);
                manager.CloseFileOrDevice((ushort)opened);
            }
            if (manager.OpenFiles[open.Handle] is { CanSeek: true } reopened) {
                reopened.Position = open.Position;
            }
        }
        return problem;
    }
}
