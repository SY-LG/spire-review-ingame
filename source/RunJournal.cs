using System;
using System.IO;
using System.Linq;
using System.Runtime.CompilerServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Channels;
using System.Threading.Tasks;
using Godot;
using HarmonyLib;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Saves;
using MegaCrit.Sts2.Core.Saves.Managers;
using SpireAdvisor.Net;
using SpireReview.Protocol;

namespace SpireReviewInGame;

// One branch per single-player launch, even when seed and start time are reused.
// seq orders receipts (including asynchronous completions). id orders player
// inputs, so a child selection can complete before its enclosing action.
internal sealed class RunJournal : IDisposable
{
    private const string PatchId = "SpireReview.RunJournal";
    private readonly Harmony _hooks = new(PatchId);
    private static RunJournal? _active;
    private readonly string _directory;
    private readonly object _gate = new();
    private readonly Task _writer;
    private readonly Channel<Entry> _pending = Channel.CreateBounded<Entry>(
        new BoundedChannelOptions(1024) { SingleReader = true });
    private string? _error;
    internal static string? Error => Volatile.Read(ref _active) is { } owner
        ? Volatile.Read(ref owner._error) : "主线录制未启动";
    internal static void ReportError(string reason) => Volatile.Read(ref _active)?.Warn(reason);

    internal sealed record Stamp(string Stream, long Id, string Session, long Serial,
        int Act, int Floor, object Before, long Time, long CapturedThrough);

    internal sealed class Branch(string seed, long start)
    {
        internal readonly string Seed = seed, Stream = Guid.NewGuid().ToString("N");
        internal readonly long Start = start;
        internal long Sequence, NextId, Serial;
        internal bool Ended;
        internal string Session = "";
        internal int FrameAct, FrameFloor;
    }

    private sealed record Entry(Branch Branch, long Sequence, string Type, int Act, int Floor,
        object Fields, byte[]? Frame);
    internal sealed record SavePoint(Branch Branch, long Through, int Act, int Floor);
    private sealed record Origin(bool Loaded, string? Checkpoint = null, SavePoint? Parent = null);
    private sealed class ReadScope { internal Origin? Origin; }
    [ThreadStatic] private static ReadScope? _reading;
    private static readonly AsyncLocal<SavePoint?> Writing = new();
    private readonly ConditionalWeakTable<SerializableRun, SavePoint> _snapshots = new();
    private readonly ConditionalWeakTable<SerializableRun, Origin> _loads = new();
    private readonly ConditionalWeakTable<RunState, Origin> _origins = new();
    private Origin? _lastWrite;
    private Branch? _branch;
    private WeakReference<RunState>? _run;
    private static readonly System.Reflection.FieldInfo? StartTime =
        AccessTools.Field(typeof(RunManager), "_startTime");

    internal RunJournal(string directory)
    {
        Directory.CreateDirectory(directory);
        _directory = directory;
        if (Interlocked.CompareExchange(ref _active, this, null) != null)
            throw new InvalidOperationException("已有主线录制器正在运行。");
        _writer = Task.Run(Drain);
        try
        {
            Hook(typeof(RunManager), nameof(RunManager.SetUpNewSingleplayer), post: nameof(NewRun));
            Hook(typeof(RunManager), nameof(RunManager.SetUpSavedSingleplayer), pre: nameof(LoadRun));
            Hook(typeof(RunManager), nameof(RunManager.Launch), pre: nameof(Launch));
            Hook(typeof(RunManager), nameof(RunManager.ToSave), post: nameof(Snapshot));
            Hook(typeof(RunSaveManager), nameof(RunSaveManager.SaveRun), pre: nameof(BeginSave),
                final: nameof(EndSave), args: new[] { typeof(SerializableRun), typeof(bool) });
            Hook(typeof(RunSaveManager), nameof(RunSaveManager.LoadRunSave), pre: nameof(BeginRead),
                post: nameof(ReadResult), final: nameof(EndRead));
            Hook(typeof(GodotFileIo), nameof(GodotFileIo.ReadFile), post: nameof(ReadFile));
            Hook(typeof(SaveManager), nameof(SaveManager.SaveRunHistory), post: nameof(EndRun));
            Hook(typeof(AdvisorClient), nameof(AdvisorClient.Post), pre: nameof(Frame));
        }
        catch { Dispose(); throw; }
    }

    private void Hook(Type type, string name, string? pre = null, string? post = null,
        string? final = null, Type[]? args = null)
    {
        static HarmonyMethod? Method(string? name) =>
            name == null ? null : new HarmonyMethod(typeof(RunJournal), name);
        _hooks.Patch(AccessTools.Method(type, name, args) ?? throw new MissingMethodException(type.Name, name),
            prefix: Method(pre), postfix: Method(post), finalizer: Method(final));
    }

    private void Warn(string reason)
    {
        if (Interlocked.CompareExchange(ref _error, reason, null) == null)
            GD.PushWarning("[SpireReview] 主线录制不完整：" + reason);
    }

    private static void Observe(Action<RunJournal> action)
    {
        var owner = Volatile.Read(ref _active);
        if (owner == null || PracticeSandbox.IsIsolated) return;
        try { lock (owner._gate) action(owner); }
        catch (Exception ex) { owner.Warn(ex.Message); }
    }

    private bool Current(out Branch branch, out RunState run)
    {
        branch = _branch!;
        run = RunManager.Instance?.DebugOnlyGetState()!;
        return branch != null && run != null && run.Players.Count == 1 &&
            _run != null && _run.TryGetTarget(out var launched) && ReferenceEquals(run, launched);
    }

    internal static bool IsRecording
    {
        get
        {
            bool recording = false;
            Observe(owner => recording = owner.Current(out _, out _));
            return recording;
        }
    }

    private static void NewRun(RunState __0) =>
        Observe(o => o._origins.AddOrUpdate(__0, new Origin(false)));

    private static void LoadRun(RunState __0, SerializableRun __1) =>
        Observe(o => o._origins.AddOrUpdate(__0,
            o._loads.TryGetValue(__1, out var origin) ? origin : new Origin(true)));

    private static void Launch(RunManager __instance) => Observe(o =>
    {
        var run = __instance.DebugOnlyGetState();
        o._branch = null;
        o._run = null;
        if (run == null || run.Players.Count != 1 || !o._origins.TryGetValue(run, out var origin)) return;
        o._origins.Remove(run);
        if (StartTime?.GetValue(__instance) is not long start || start <= 0)
            throw new InvalidOperationException("无法识别本局的开始时间。");
        var branch = o._branch = new Branch(run.Rng.StringSeed, start);
        o._run = new WeakReference<RunState>(run);
        // Keep the generation independent of the async log, even for a mid-run upgrade.
        try
        {
            var key = Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(branch.Seed)))[..16];
            var folder = Directory.CreateDirectory(Path.Combine(o._directory, "recordings"));
            File.WriteAllText(Path.Combine(folder.FullName, $"{start}-{key}.journal"), "0.15.0\n");
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            o.Warn("本局录制版本标记写入失败，" + error.Message);
        }
        var parent = origin.Parent;
        if (parent?.Branch.Seed != branch.Seed || parent.Branch.Start != start) parent = null;
        o.Emit(branch, origin.Loaded ? "load" : "start", run.CurrentActIndex, run.TotalFloor,
            new { checkpoint = origin.Checkpoint, parentStream = parent?.Branch.Stream, through = parent?.Through });
    });

    private static void EndRun(RunHistory __0) => Observe(o =>
    {
        if (!o.Current(out var b, out var run) || b.Seed != __0.Seed || b.Start != __0.StartTime) return;
        o.Emit(b, "end", run.CurrentActIndex, run.TotalFloor, new { won = __0.Win });
        b.Ended = true;
        o._branch = null;
        o._run = null;
    });

    // Associate the cut with ToSave, never with the later time at which the
    // asynchronous write finishes. Keep only immutable metadata in the scope.
    private static void Snapshot(SerializableRun __result) => Observe(o =>
    {
        if (o.Current(out var b, out var run))
            o._snapshots.AddOrUpdate(__result, new SavePoint(b, b.Sequence, run.CurrentActIndex, run.TotalFloor));
    });

    private static void BeginSave(SerializableRun __0, bool __1, out SavePoint? __state)
    {
        __state = Writing.Value;
        Writing.Value = null;
        if (!__1) Observe(o =>
        {
            if (o._snapshots.TryGetValue(__0, out var point)) Writing.Value = point;
        });
    }

    private static void EndSave(SavePoint? __state) => Writing.Value = __state;
    internal static SavePoint? CurrentSave => Writing.Value;

    // Called by ReplayCheckpointRecorder only after actual successful writes.
    internal static void Saved(SavePoint? point, byte[] bytes) => Observe(o =>
    {
        o._lastWrite = null;
        if (point == null || point.Branch.Ended) return;
        string checkpoint = Convert.ToHexString(SHA256.HashData(bytes));
        o.Emit(point.Branch, "save", point.Act, point.Floor, new { checkpoint, through = point.Through });
        o._lastWrite = new Origin(true, checkpoint, point);
    });

    // LoadRunSave also runs for menu probes. Bind the exact read (including
    // backup fallback) to its returned DTO, never to the next arbitrary launch.
    private static void BeginRead(out ReadScope? __state)
    {
        __state = _reading;
        _reading = PracticeSandbox.IsIsolated ? null : new ReadScope();
    }

    private static void ReadFile(string __0, string? __result)
    {
        if (_reading is not { } scope || __result == null) return;
        Observe(o =>
        {
            string name = Path.GetFileName(__0);
            bool main = name.Equals("current_run.save", StringComparison.OrdinalIgnoreCase);
            if (!main && !name.Equals("current_run.save.backup", StringComparison.OrdinalIgnoreCase)) return;
            string hash = Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(__result)));
            scope.Origin = main && o._lastWrite?.Checkpoint == hash
                ? o._lastWrite : new Origin(true, hash);
        });
    }

    private static void ReadResult(ReadSaveResult<SerializableRun> __result) => Observe(o =>
    {
        if (__result.Success && __result.SaveData is { } save && _reading?.Origin is { } origin)
            o._loads.AddOrUpdate(save, origin);
    });

    private static void EndRead(ReadScope? __state) => _reading = __state;

    private static object State(RunState run)
    {
        var player = run.Players[0];
        return new
        {
            act = run.CurrentActIndex, floor = run.TotalFloor,
            hp = player.Creature.CurrentHp, maxHp = player.Creature.MaxHp, gold = player.Gold,
            deck = player.Deck.Cards.Select(c => new { id = c.Id.Entry, upgrade = c.CurrentUpgradeLevel }).ToArray(),
            potions = player.PotionSlots.Select((p, slot) => new { slot, id = p?.Id.Entry })
                .Where(p => p.id != null).ToArray(),
            relics = RelicEvidence.Capture(player),
            relicStatuses = player.Relics.Select(r => r.Status.ToString()).ToArray()
        };
    }

    internal static Stamp? Capture()
    {
        Stamp? stamp = null;
        Observe(o =>
        {
            if (!o.Current(out var b, out var run)) return;
            int act = run.CurrentActIndex, floor = run.TotalFloor;
            if (floor <= 0) return; // no room exists at startup
            long serial = act == b.FrameAct && floor == b.FrameFloor ? b.Serial : 0;
            stamp = new Stamp(b.Stream, ++b.NextId, b.Session, serial, act, floor, State(run),
                DateTime.UtcNow.Ticks, b.Sequence);
        });
        return stamp;
    }

    internal static void Commit(Stamp? stamp, string kind, string verb, object data,
        long? parent = null, object? after = null)
    {
        if (stamp == null) return;
        Observe(o =>
        {
            if (!o.Current(out var b, out var run) || stamp.Stream != b.Stream) return;
            o.Emit(b, "action", stamp.Act, stamp.Floor, new
            {
                id = stamp.Id, kind, verb, parent, session = stamp.Session, serial = stamp.Serial,
                time = stamp.Time, capturedThrough = stamp.CapturedThrough, data,
                before = stamp.Before, after = after ?? State(run)
            });
            if (stamp.Serial == b.Serial && stamp.Session == b.Session) b.Serial = 0;
        });
    }

    internal static void Combat(string attempt, bool? won) => Observe(o =>
    {
        if (!o.Current(out var b, out var run)) return;
        o.Emit(b, won.HasValue ? "combat_end" : "combat_begin", run.CurrentActIndex, run.TotalFloor,
            new { attempt, won, state = State(run) });
        b.Serial = 0;
    });

    internal static void Gap(string reason, Stamp? stamp = null) => Observe(o =>
    {
        if (o.Current(out var b, out var run) && (stamp == null || stamp.Stream == b.Stream))
            o.Emit(b, "gap", stamp?.Act ?? run.CurrentActIndex, stamp?.Floor ?? run.TotalFloor, new { reason });
    });

    private static readonly string[] Kinds = { "NONE", "MAP", "COMBAT", "CARDSELECT",
        "REWARD", "CARDREWARD", "EVENT", "SHOP", "REST", "TREASURE", "CONFIRM", "BUNDLE", "CRYSTAL", "TERMINAL" };

    private static void Frame(Request __0) => Observe(o =>
    {
        if (!o.Current(out var b, out var run) || (string?)__0.Header["op"] != "infer") return;
        var session = (string?)__0.Header["game"] ?? "";
        if (session.Length == 0 || session.StartsWith("practice-", StringComparison.OrdinalIgnoreCase) ||
            __0.Serial <= 0 || __0.Frame.Length < 144) return;
        var frame = (byte[])__0.Frame.Clone();
        int index = BitConverter.ToInt32(frame, 64);
        bool combat = BitConverter.ToInt32(frame, 64 + 19 * 4) != 0;
        b.Session = session;
        b.Serial = __0.Serial;
        b.FrameAct = run.CurrentActIndex;
        b.FrameFloor = run.TotalFloor;
        o.Emit(b, "frame", b.FrameAct, b.FrameFloor, new
        {
            session, serial = __0.Serial, peek = (bool?)__0.Header["peek"] == true,
            prev_action = __0.Header["prev_action"]?.DeepClone(),
            kind = (uint)index < Kinds.Length ? Kinds[index] : "UNKNOWN",
            evidence = combat ? null : RelicEvidence.Capture(run.Players[0])
        }, frame);
    });

    // Called under _gate. A dropped write leaves a visible sequence hole, so
    // consumers cannot silently certify a partial branch.
    private void Emit(Branch b, string type, int act, int floor, object fields, byte[]? frame = null)
    {
        if (!_pending.Writer.TryWrite(new Entry(b, ++b.Sequence, type, act, floor, fields, frame)))
            Warn("写入队列已满。");
    }

    private async Task Drain()
    {
        string path = Path.Combine(_directory, "run-journal.jsonl");
        await foreach (var item in _pending.Reader.ReadAllAsync().ConfigureAwait(false))
        {
            try
            {
                var b = item.Branch;
                var line = JsonSerializer.SerializeToNode(item.Fields)!.AsObject();
                line["schema"] = 1;
                line["stream"] = b.Stream;
                line["seed"] = b.Seed;
                line["start"] = b.Start;
                line["type"] = item.Type;
                line["seq"] = item.Sequence;
                line["act"] = item.Act;
                line["floor"] = item.Floor;
                if (item.Frame is { } bytes)
                {
                    var dir = Path.Combine(_directory, "observations", b.Stream);
                    try
                    {
                        Directory.CreateDirectory(dir);
                        await File.WriteAllBytesAsync(Path.Combine(dir, item.Sequence + ".bin"), bytes).ConfigureAwait(false);
                    }
                    catch (Exception error) when (error is IOException or UnauthorizedAccessException)
                    {
                        // Keep the frame identity even if only the Advisor copy survives.
                        Warn("局面副本未保存，" + error.Message);
                    }
                    line["sha"] = Convert.ToHexString(SHA256.HashData(bytes));
                    line["bodySha"] = Convert.ToHexString(SHA256.HashData(bytes.AsSpan(64)));
                }
                await File.AppendAllTextAsync(path, line.ToJsonString() + "\n").ConfigureAwait(false);
            }
            catch (Exception error) { Warn(error.Message); }
        }
    }

    public void Dispose()
    {
        if (Interlocked.CompareExchange(ref _active, null, this) != this) return;
        _pending.Writer.TryComplete();
        try { _hooks.UnpatchAll(PatchId); }
        finally { _writer.Wait(TimeSpan.FromSeconds(2)); }
    }
}
