namespace RefurbishedDinosaurs.LiftChecker;

using System.Reflection;

using Spice86.Core.Emulator.IOPorts;

/// <summary>A port access: the port, its width in bytes and the value.</summary>
internal readonly record struct PortAccess(ushort Port, int Width, uint Value);

/// <summary>
/// Sits in front of every I/O port of a machine. While recording it passes each access to the
/// device and reports it; while checking it answers reads from recorded values, reports reads and
/// writes, and passes nothing to the devices, so the two copies of a case see the same values.
/// </summary>
internal sealed class PortTap {
    private readonly Dictionary<int, IIOPortHandler> _devices;
    private Dictionary<(ushort, int), Queue<uint>> _replay = [];

    private PortTap(Dictionary<int, IIOPortHandler> devices) {
        _devices = devices;
    }

    /// <summary>True while checking: reads come from <see cref="StartReplay"/>'s values and nothing reaches a device.</summary>
    public bool Replaying { get; private set; }

    /// <summary>Called with each read and the value the program got.</summary>
    public Action<PortAccess>? OnRead { get; set; }

    /// <summary>Called with each write.</summary>
    public Action<PortAccess>? OnWrite { get; set; }

    /// <summary>Called with a read that the replay had no value for.</summary>
    public Action<PortAccess>? OnUnrecordedRead { get; set; }

    /// <summary>Puts a tap on every port of <paramref name="dispatcher"/>.</summary>
    public static PortTap Install(IOPortDispatcher dispatcher) {
        // The dispatcher keeps its handlers in a private dictionary; the tap needs them to pass
        // accesses on, and ReplaceIOPortHandler is the public way to put itself in front.
        FieldInfo field = typeof(IOPortDispatcher).GetField("_ioPortHandlers", BindingFlags.Instance | BindingFlags.NonPublic)
            ?? throw new MissingFieldException("IOPortDispatcher._ioPortHandlers is gone; this Spice86 revision is not supported");
        Dictionary<int, IIOPortHandler> registered = (Dictionary<int, IIOPortHandler>)field.GetValue(dispatcher)!;
        PortTap tap = new(new Dictionary<int, IIOPortHandler>(registered));
        for (int port = 0; port <= ushort.MaxValue; port++) {
            dispatcher.ReplaceIOPortHandler(port, new Handler(tap, (ushort)port));
        }
        return tap;
    }

    /// <summary>Answers reads from <paramref name="reads"/> in order, per port and width.</summary>
    public void StartReplay(IEnumerable<PortAccess> reads) {
        _replay = [];
        foreach (PortAccess read in reads) {
            (ushort, int) key = (read.Port, read.Width);
            if (!_replay.TryGetValue(key, out Queue<uint>? queue)) {
                queue = new Queue<uint>();
                _replay[key] = queue;
            }
            queue.Enqueue(read.Value);
        }
        Replaying = true;
    }

    public void StopReplay() {
        Replaying = false;
        _replay = [];
    }

    private uint Read(ushort port, int width) {
        uint value;
        if (Replaying) {
            if (_replay.TryGetValue((port, width), out Queue<uint>? queue) && queue.Count > 0) {
                value = queue.Dequeue();
            } else {
                value = width switch { 1 => 0xFF, 2 => 0xFFFF, _ => 0xFFFFFFFF };
                OnUnrecordedRead?.Invoke(new PortAccess(port, width, value));
            }
        } else if (_devices.TryGetValue(port, out IIOPortHandler? device)) {
            value = width switch {
                1 => device.ReadByte(port),
                2 => device.ReadWord(port),
                _ => device.ReadDWord(port),
            };
        } else {
            // The dispatcher's answer for a port no device claims.
            value = width switch { 1 => 0xFF, 2 => 0xFFFF, _ => 0xFFFFFFFF };
        }
        OnRead?.Invoke(new PortAccess(port, width, value));
        return value;
    }

    private void Write(ushort port, int width, uint value) {
        OnWrite?.Invoke(new PortAccess(port, width, value));
        if (Replaying || !_devices.TryGetValue(port, out IIOPortHandler? device)) {
            return;
        }
        switch (width) {
            case 1:
                device.WriteByte(port, (byte)value);
                break;
            case 2:
                device.WriteWord(port, (ushort)value);
                break;
            default:
                device.WriteDWord(port, value);
                break;
        }
    }

    private sealed class Handler : IIOPortHandler {
        private readonly PortTap _tap;
        private readonly ushort _port;

        public Handler(PortTap tap, ushort port) {
            _tap = tap;
            _port = port;
        }

        public byte ReadByte(ushort port) => (byte)_tap.Read(port, 1);
        public ushort ReadWord(ushort port) => (ushort)_tap.Read(port, 2);
        public uint ReadDWord(ushort port) => _tap.Read(port, 4);
        public void WriteByte(ushort port, byte value) => _tap.Write(port, 1, value);
        public void WriteWord(ushort port, ushort value) => _tap.Write(port, 2, value);
        public void WriteDWord(ushort port, uint value) => _tap.Write(port, 4, value);

        public void UpdateLastPortRead(ushort port) {
            if (!_tap.Replaying && _tap._devices.TryGetValue(_port, out IIOPortHandler? device)) {
                device.UpdateLastPortRead(port);
            }
        }

        public void UpdateLastPortWrite(ushort port, uint value) {
            if (!_tap.Replaying && _tap._devices.TryGetValue(_port, out IIOPortHandler? device)) {
                device.UpdateLastPortWrite(port, value);
            }
        }
    }
}
