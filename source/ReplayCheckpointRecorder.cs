using System;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Channels;
using System.Threading.Tasks;
using HarmonyLib;

namespace SpireReviewInGame;

internal sealed class ReplayCheckpointRecorder : IDisposable
{
    private const string PatchId = "SpireReview.CheckpointRecorder";
    private static ReplayCheckpointRecorder? _active;
    private readonly Harmony _harmony = new(PatchId);
    private readonly Channel<byte[]> _pending = Channel.CreateUnbounded<byte[]>(new UnboundedChannelOptions { SingleReader = true });
    private readonly Task _writer;
    private readonly string _directory;
    private int _written;
    private int _disposed;
    private volatile string? _error;

    public ReplayCheckpointRecorder(string directory, Type saveStoreType)
    {
        _directory = directory;
        var parameters = new[] { typeof(string), typeof(byte[]) };
        var write = AccessTools.DeclaredMethod(saveStoreType, "WriteFile", parameters)
            ?? throw new MissingMethodException(saveStoreType.FullName, "WriteFile(string, byte[])");
        var writeAsync = AccessTools.DeclaredMethod(saveStoreType, "WriteFileAsync", parameters)
            ?? throw new MissingMethodException(saveStoreType.FullName, "WriteFileAsync(string, byte[])");
        if (Interlocked.CompareExchange(ref _active, this, null) is not null)
            throw new InvalidOperationException("已有房间存档录制器正在运行。");
        _writer = Task.Run(WritePending);
        try
        {
            _harmony.Patch(write, postfix: Postfix(nameof(AfterWrite)));
            _harmony.Patch(writeAsync, postfix: Postfix(nameof(AfterWriteAsync)));
        }
        catch
        {
            Dispose();
            throw;
        }
    }

    public string Status => _error is { } error ? $"房间存档录制出错：{error}"
        : $"房间存档录制中 · 本次启动已保存 {Volatile.Read(ref _written)} 份";

    private static HarmonyMethod Postfix(string name) => new(AccessTools.DeclaredMethod(typeof(ReplayCheckpointRecorder), name));

    private static bool IsRunSave(string path) =>
        string.Equals(Path.GetFileName(path), "current_run.save", StringComparison.OrdinalIgnoreCase);

    private static void AfterWrite(string __0, byte[] __1)
    {
        if (!PracticeSandbox.IsIsolated && IsRunSave(__0))
            Volatile.Read(ref _active)?.Enqueue(__1, RunJournal.CurrentSave);
    }

    private static void AfterWriteAsync(string __0, byte[] __1, Task __result)
    {
        var recorder = Volatile.Read(ref _active);
        if (recorder is null || PracticeSandbox.IsIsolated || !IsRunSave(__0))
            return;
        if (__result.IsCompletedSuccessfully)
        {
            recorder.Enqueue(__1, RunJournal.CurrentSave);
            return;
        }
        _ = __result.ContinueWith(static (_, state) =>
        {
            var (owner, payload, point) = ((ReplayCheckpointRecorder, byte[], RunJournal.SavePoint?))state!;
            owner.Enqueue(payload, point);
        }, (recorder, __1, RunJournal.CurrentSave), CancellationToken.None,
            TaskContinuationOptions.OnlyOnRanToCompletion | TaskContinuationOptions.ExecuteSynchronously, TaskScheduler.Default);
    }

    private void Enqueue(byte[] payload, RunJournal.SavePoint? point)
    {
        RunJournal.Saved(point, payload);
        _pending.Writer.TryWrite(payload);
    }

    private async Task WritePending()
    {
        await foreach (var payload in _pending.Reader.ReadAllAsync().ConfigureAwait(false))
        {
            try
            {
                if (Archive(payload))
                    Interlocked.Increment(ref _written);
                _error = null;
            }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException or JsonException)
            {
                _error = error.Message;
            }
        }
    }

    private bool Archive(byte[] payload)
    {
        using var json = JsonDocument.Parse(payload);
        var run = json.RootElement;
        if (run.ValueKind != JsonValueKind.Object ||
            !run.TryGetProperty("start_time", out var started) || started.ValueKind != JsonValueKind.Number || !started.TryGetInt64(out var startTime) ||
            !run.TryGetProperty("rng", out var rng) || rng.ValueKind != JsonValueKind.Object ||
            !rng.TryGetProperty("seed", out var seed) || seed.ValueKind != JsonValueKind.String ||
            !run.TryGetProperty("current_act_index", out var act) || act.ValueKind != JsonValueKind.Number || !act.TryGetInt32(out var actIndex) ||
            !run.TryGetProperty("visited_map_coords", out var visited) || visited.ValueKind != JsonValueKind.Array)
            return false;

        var seedHash = Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(seed.GetString()!)))[..16];
        var runDirectory = Path.Combine(_directory, $"{startTime}-{seedHash}");
        var hash = Convert.ToHexString(SHA256.HashData(payload))[..24];
        var room = run.TryGetProperty("pre_finished_room", out var finished) && finished.ValueKind == JsonValueKind.Object
            ? "finished-room" : "room-entry";
        var destination = Path.Combine(runDirectory, $"act-{actIndex + 1:00}-room-{visited.GetArrayLength():00}-{room}-{hash}.save");
        if (File.Exists(destination))
            return false;
        Directory.CreateDirectory(runDirectory);
        var temporary = destination + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            File.WriteAllBytes(temporary, payload);
            File.Move(temporary, destination);
        }
        catch (IOException) when (File.Exists(destination))
        {
            return false;
        }
        finally
        {
            File.Delete(temporary);
        }
        return true;
    }

    public void Dispose()
    {
        if (Interlocked.Exchange(ref _disposed, 1) != 0)
            return;
        Interlocked.CompareExchange(ref _active, null, this);
        _pending.Writer.TryComplete();
        try { _harmony.UnpatchAll(PatchId); }
        finally { _writer.Wait(TimeSpan.FromSeconds(2)); }
    }
}
