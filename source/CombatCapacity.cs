using System;
using System.Runtime.InteropServices;

namespace SpireReviewInGame;

// Admission and backoff for the optional second worker. Only the UI thread samples.
internal sealed class CombatCapacity
{
    internal enum Limit { None, Memory, Cpu, Unknown }
    internal readonly record struct Sample(long FreeMiB, long Idle, long Total);
    private readonly Func<Sample> _read;
    private readonly Func<long> _clock;
    private Sample _previous;
    private long _last;
    private int _busySamples;

    public CombatCapacity(Func<Sample>? read = null, Func<long>? clock = null)
    {
        _read = read ?? ReadWindows;
        _clock = clock ?? (() => Environment.TickCount64);
    }

    // Start with enough room for the additional model and host. Once loaded,
    // keep a lower reserve so their own allocations don't trigger a restart.
    public Limit Check(bool starting)
    {
        long now = _clock();
        if (!starting && now - _last < 1000) return Limit.None;
        var value = _read();
        if (value.FreeMiB < 0) return Limit.Unknown;
        if (value.FreeMiB < (starting ? 2048 : 1024)) return Limit.Memory;

        long total = value.Total - _previous.Total;
        long idle = value.Idle - _previous.Idle;
        bool saturated = !starting && now - _last < 3000 && total > 0 && idle >= 0 && idle <= total / 20;
        _busySamples = saturated ? _busySamples + 1 : 0;
        _previous = value;
        _last = now;
        return _busySamples >= 5 ? Limit.Cpu : Limit.None;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct MemoryStatus
    {
        public uint Length, Load;
        public ulong Physical, AvailablePhysical, CommitLimit, AvailableCommit;
        public ulong Virtual, AvailableVirtual, Extended;
    }

    [DllImport("kernel32.dll", ExactSpelling = true)]
    private static extern bool GlobalMemoryStatusEx(ref MemoryStatus status);

    [DllImport("kernel32.dll", ExactSpelling = true)]
    private static extern bool GetSystemTimes(out long idle, out long kernel, out long user);

    private static Sample ReadWindows()
    {
        var memory = new MemoryStatus { Length = (uint)Marshal.SizeOf<MemoryStatus>() };
        if (!OperatingSystem.IsWindows() || !GlobalMemoryStatusEx(ref memory) ||
            !GetSystemTimes(out long idle, out long kernel, out long user))
            return new Sample(-1, 0, 0);
        // Windows includes idle time in the kernel counter. Check both RAM and
        // commit headroom so a small or disabled page file is covered as well.
        long free = (long)(Math.Min(memory.AvailablePhysical, memory.AvailableCommit) >> 20);
        return new Sample(free, idle, kernel + user);
    }
}
