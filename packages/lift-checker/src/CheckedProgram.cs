namespace RefurbishedDinosaurs.LiftChecker;

using System.Reflection;

using Spice86.Core.Emulator.LoadableFile;
using Spice86.Core.Emulator.OperatingSystem;
using Spice86.Core.Emulator.VM;

/// <summary>
/// Follows the program the config checks when another program starts it: where DOS loads it, and
/// whether its code is still in memory. Programs that one parent starts in turn are loaded at the same
/// address, so an address says which function runs only while the checked program is the one there.
/// </summary>
internal sealed class CheckedProgram {
    private readonly LiftConfig _config;
    private readonly EmulatorSession _session;
    private readonly string _dosPath;
    private readonly List<string> _loadedPrograms = [];
    private Action<bool> _onChange = _ => { };
    private ushort _psp;
    private uint _start;
    private uint _end;
    private bool _inMemory;

    /// <summary>Another program was loaded over the image, in memory that the checked program gave back.</summary>
    private bool _swappedOut;

    public CheckedProgram(LiftConfig config, EmulatorSession session) {
        _config = config;
        _session = session;
        _dosPath = @"C:\" + config.ProgramUnderCheck.Replace('/', '\\');
    }

    /// <summary>The inventory's addresses at the segment of the program's first load, or null before it.</summary>
    public AddressMap? Map { get; private set; }

    /// <summary>Loads at another segment than the first one, whose calls are not recorded.</summary>
    public int LoadsElsewhere { get; private set; }

    /// <summary>Why the run cannot be used, or null.</summary>
    public string? Problem { get; private set; }

    /// <summary>
    /// True while the program is loaded at <see cref="Map"/>'s segment: the memory block of its PSP still
    /// belongs to it, which ends when it exits, and no other program's code is over its own. A program can
    /// give back most of its memory, start another one there and put its own code back afterwards, so after
    /// such a load it counts as loaded again when it is DOS's current program again.
    /// </summary>
    public bool IsLoaded => _inMemory && _session.Machine.Memory.UInt16[(uint)(_psp - 1) * 16 + 1] == _psp
        && (!_swappedOut || _session.Machine.Dos.DosSwappableDataArea.CurrentProgramSegmentPrefix == _psp);

    /// <summary>The programs DOS loaded, for the message about a run that never started the checked one.</summary>
    public string LoadedPrograms => _loadedPrograms.Count == 0 ? "none" : string.Join(", ", _loadedPrograms.Distinct());

    /// <summary>
    /// Starts to follow the loads. <paramref name="onChange"/> is called before a loaded program's first
    /// instruction, with true for the first load of the checked program, and with false when it is loaded
    /// again at the same segment or another program takes its memory, which ends every call open in it.
    /// </summary>
    public void Follow(Action<bool> onChange) {
        _onChange = onChange;
        LoadedImageRegistry registry = Registry(_session.Machine);
        // A batch file can have started the checked program already.
        foreach (LoadedImage image in registry.Images) {
            OnLoaded(image);
        }
        registry.ImageLoaded += (_, image) => OnLoaded(image);
    }

    private void OnLoaded(LoadedImage image) {
        // A batch file's PAUSE and CHOICE run as programs of their own.
        if (image.Kind is not (LoadedImageKind.DosProgram or LoadedImageKind.InternalBatchProgram)) {
            return;
        }
        _loadedPrograms.Add(image.Name);
        ushort segment = (ushort)(image.StartAddress / 16);
        bool isChecked = image.Name.Equals(_dosPath, StringComparison.OrdinalIgnoreCase);
        if (isChecked && (Map is null || Map.LoadSegment == segment)) {
            try {
                // The programs before it can have written to the file.
                EmulatorSession.VerifyProgram(_config, _session.DriveC);
            } catch (Exception exception) when (exception is InvalidDataException or IOException) {
                Problem = exception.Message;
                _session.Injection.ProgramExecutor.RequestStop();
                return;
            }
            bool first = Map is null;
            Map ??= new AddressMap(_config.InventorySegment, segment);
            _psp = image.FirstSegment;
            _start = image.StartAddress;
            _end = image.StartAddress + image.SizeInBytes;
            _inMemory = true;
            _swappedOut = false;
            _onChange(first);
            return;
        }
        if (isChecked) {
            LoadsElsewhere++;
        }
        if (_inMemory && image.FirstSegment == _psp) {
            // The new program owns the memory block that IsLoaded looks at. Its image can lie elsewhere in the
            // block: DOS loads an EXE that asks for no extra memory at the end of it.
            _inMemory = false;
            _onChange(false);
        } else if (_inMemory && image.StartAddress < _end && image.StartAddress + image.SizeInBytes > _start) {
            _swappedOut = true;
            _onChange(false);
        }
    }

    /// <summary>The list of programs DOS loaded, which Spice86 keeps private.</summary>
    private static LoadedImageRegistry Registry(Machine machine) =>
        (LoadedImageRegistry?)typeof(DosProcessManager)
            .GetField("_loadedImageRegistry", BindingFlags.Instance | BindingFlags.NonPublic)?.GetValue(machine.Dos.ProcessManager)
        ?? throw new InvalidOperationException("this Spice86 has no list of loaded programs in DosProcessManager");
}
