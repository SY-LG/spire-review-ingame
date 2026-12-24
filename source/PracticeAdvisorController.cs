using System;
using System.Buffers.Binary;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Threading;
using System.Threading.Tasks;
using Godot;
using MegaCrit.Sts2.Core.Runs;
using SpireAdvisor.Net;

namespace SpireReviewInGame;

internal enum AdvisorHandoffState
{
    Idle,
    Reconstructing,
    Pending,
    Submitted,
    Live,
    Disabled,
}

internal sealed class PracticeAdvisorRebuildResult
{
    public bool Ok { get; set; }
    public string Error { get; set; } = "";
    public string PracticeGame { get; set; } = "";
    public int LiveEpisode { get; set; }
    public int PrefixCount { get; set; }
    public int LastAction { get; set; } = -1;
    public int LastStepId { get; set; }
    public string ModelFile { get; set; } = "";
    public string ModelCharacter { get; set; } = "";
    public string TargetBodySha { get; set; } = "";
    public string PrefixDigest { get; set; } = "";
    public double ElapsedMs { get; set; }
}

// The action on a non-peek request describes the previous practice frame.
// Keep only this session in memory. Never resume from a truncated history.
internal sealed class PracticeLiveHistory(PracticeLaunchSpec spec, bool zeroPrefix, int episode,
    int initialStep, string prefixDigest)
{
    internal sealed record Completed(byte[] frame, int chosen);
    private readonly List<Completed> _completed = new();
    private byte[]? _current;
    private int _bytes;
    private long _serial = -1;

    public PracticeLaunchSpec Spec => spec;
    public bool ZeroPrefix => zeroPrefix;
    public int Episode => episode;
    public string Prefix => prefixDigest;
    public int LastCompletedStep => initialStep + _completed.Count;
    public object Payload => new { prefix = Prefix, history = _completed };
    public string TargetSha => Convert.ToHexString(SHA256.HashData(_current!.AsSpan(64)));

    public bool Record(long serial, byte[]? frame, int prevStep, int prevAction)
    {
        if (frame is not { Length: > 64 } || serial <= _serial || _completed.Count >= 256 ||
            frame.Length > 16 * 1024 * 1024 - _bytes ||
            BinaryPrimitives.ReadInt32LittleEndian(frame.AsSpan(20)) != Episode ||
            BinaryPrimitives.ReadInt32LittleEndian(frame.AsSpan(24)) != LastCompletedStep + (_current == null ? 1 : 2))
            return false;
        if (_current != null)
        {
            if (prevStep != LastCompletedStep + 1 || prevAction < 0)
                return false;
            _completed.Add(new(_current, prevAction));
        }
        _current = (byte[])frame.Clone();
        _bytes += frame.Length;
        _serial = serial;
        return true;
    }

    public bool CanRecover(long serial) => serial == _serial && _completed.Count > 0 && Prefix.Length == 64;
}

/// <summary>
/// Manages SpireAdvisor context reconstruction, unified step_id handoff, T0 reply confirmation,
/// and isolated practiceGame slot lifecycle (including ordinary SL and exit cleanup).
/// Fail-closed: any verification mismatch or error cleanly freezes Advisor while keeping manual practice playable.
/// </summary>
internal static class PracticeAdvisorController
{
    private const int T0ConfirmTimeoutMs = 8000;
    private const int RebuildTimeoutSec = 30;
    private static readonly object Gate = new();
    private static readonly JsonSerializerOptions JsonOpts = new() { PropertyNameCaseInsensitive = true };

    private static bool _hooksRegistered;
    private static bool _reflectionInitialized;
    private static bool _reflectionReady;
    private static string _reflectionError = "";

    // Cached SpireAdvisor.Advisor.AdvisorLoop & Scanner & AdvisorClient reflection handles
    private static FieldInfo? _loopScannerField;
    private static FieldInfo? _loopClientField;
    private static FieldInfo? _loopLastEpisodeField;
    private static FieldInfo? _loopStepField;
    private static FieldInfo? _loopPrevActionField;
    private static FieldInfo? _loopPrevStepIdField;
    private static FieldInfo? _loopReplyField;
    private static FieldInfo? _loopShownSerialField;
    private static FieldInfo? _loopLiveModelFileField;
    private static FieldInfo? _loopLastErrorField;
    private static FieldInfo? _loopServerErrorField;
    private static FieldInfo? _loopAutoPlayField;
    private static PropertyInfo? _autoPlayEnabledProp;
    private static MethodInfo? _autoPlayResetPendingMethod;
    private static MethodInfo? _loopResetRunStateMethod;
    private static MethodInfo? _loopRequestImmediateScanMethod;
    private static MethodInfo? _loopRenderMethod;

    private static MethodInfo? _scannerEnsureRunContextMethod;
    private static PropertyInfo? _scannerEpisodeProp;

    private static FieldInfo? _clientHostField;
    private static PropertyInfo? _clientPortProp;
    private static FieldInfo? _clientConnectedField;
    private static PropertyInfo? _clientConnectGenProp;

    // Live handoff state
    private static AdvisorHandoffState _state = AdvisorHandoffState.Idle;
    private static string _sessionId = "";
    private static string _practiceGame = "";
    private static string _host = "127.0.0.1";
    private static int _port = 47800;
    private static string _expectedModelFile = "";
    private static string _expectedModelChar = "";
    private static int _expectedConnectGen = -1;
    private static int _prefixCount;
    private static int _lastAction = -1;
    private static int _lastStepId;
    private static string _targetBodySha = "";
    private static long _submittedSerial = -1;
    private static Stopwatch? _submittedWatch;
    private static TaskCompletionSource<bool>? _t0ConfirmTcs;
    private static long _lastObservedLiveSerial = -1;
    private static int _lastSubmittedPrevAction = -1;
    private static long _lastNonPeekSerial = -1;
    private static PracticeLiveHistory? _history;
    private static int _reattachGeneration;
    private static string _statusText = "Advisor 推理已关闭";
    private static int _slCounter;
    private static string _activeCharacter = "";
    private static string _pythonPath = "";
    private static string _bridgePath = "";

    public static void ConfigureBridge(string pythonPath, string bridgePath)
    {
        lock (Gate)
        {
            if (!string.IsNullOrEmpty(pythonPath))
                _pythonPath = pythonPath;
            if (!string.IsNullOrEmpty(bridgePath))
                _bridgePath = bridgePath;
        }
    }

    public static string StatusText
    {
        get { lock (Gate) return _statusText; }
    }

    public static AdvisorHandoffState State
    {
        get { lock (Gate) return _state; }
    }

    public static event Action<string>? StatusChanged;

    public static void Initialize()
    {
        if (_hooksRegistered)
            return;
        _hooksRegistered = true;
        EnsureReflection();
        PracticeSandbox.AdvisorPostInterceptor = InterceptPost;
        PracticeSandbox.AdvisorPollReplyObserver = ObservePollReply;
        PracticeSandbox.Exited += _ => ResetAndFreeze("sandbox_exited");
        PracticeSandbox.PracticeRunLaunched += OnPracticeRunLaunched;
    }

    private static void EnsureReflection()
    {
        if (_reflectionInitialized)
            return;
        _reflectionInitialized = true;
        try
        {
            const BindingFlags All = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance;
            var asm = typeof(AdvisorClient).Assembly;
            var loopType = asm.GetType("SpireAdvisor.Advisor.AdvisorLoop")
                ?? throw new MissingMemberException("找不到 SpireAdvisor.Advisor.AdvisorLoop。");
            var scannerType = asm.GetType("SpireAdvisor.Decisions.Scanner")
                ?? throw new MissingMemberException("找不到 SpireAdvisor.Decisions.Scanner。");
            var clientType = typeof(AdvisorClient);

            _loopScannerField = RequireField(loopType, "_scanner", All);
            _loopClientField = RequireField(loopType, "_client", All);
            _loopLastEpisodeField = RequireField(loopType, "_lastEpisode", All);
            _loopStepField = RequireField(loopType, "_step", All);
            _loopPrevActionField = RequireField(loopType, "_prevAction", All);
            _loopPrevStepIdField = RequireField(loopType, "_prevStepId", All);
            _loopReplyField = RequireField(loopType, "_reply", All);
            _loopShownSerialField = RequireField(loopType, "_shownSerial", All);
            _loopLiveModelFileField = RequireField(loopType, "_liveModelFile", All);
            _loopLastErrorField = loopType.GetField("_lastError", All);
            _loopServerErrorField = loopType.GetField("_serverError", All);
            _loopAutoPlayField = RequireField(loopType, "_autoPlay", All);
            var autoPlayType = asm.GetType("SpireAdvisor.Game.AutoPlay")
                ?? throw new MissingMemberException("找不到 SpireAdvisor.Game.AutoPlay。");
            _autoPlayEnabledProp = autoPlayType.GetProperty("Enabled", All)
                ?? throw new MissingMemberException("找不到 AutoPlay.Enabled。");
            _autoPlayResetPendingMethod = RequireMethod(autoPlayType, "ResetPending", Type.EmptyTypes, All);
            _loopResetRunStateMethod = RequireMethod(loopType, "ResetRunState", Type.EmptyTypes, All);
            _loopRequestImmediateScanMethod = RequireMethod(loopType, "RequestImmediateScan", Type.EmptyTypes, All);
            _loopRenderMethod = RequireMethod(loopType, "Render", Type.EmptyTypes, All);

            _scannerEnsureRunContextMethod = RequireMethod(scannerType, "EnsureRunContext", new[] { typeof(bool) }, All);
            _scannerEpisodeProp = scannerType.GetProperty("Episode", All)
                ?? throw new MissingMemberException("找不到 Scanner.Episode。");

            _clientHostField = RequireField(clientType, "_host", All);
            _clientPortProp = clientType.GetProperty("Port", All)
                ?? throw new MissingMemberException("找不到 AdvisorClient.Port。");
            _clientConnectedField = RequireField(clientType, "Connected", All);
            _clientConnectGenProp = clientType.GetProperty("ConnectGeneration", All)
                ?? throw new MissingMemberException("找不到 AdvisorClient.ConnectGeneration。");

            _reflectionReady = true;
        }
        catch (Exception ex)
        {
            _reflectionReady = false;
            _reflectionError = ex.Message;
            GD.PushWarning("[SpireReview] PracticeAdvisorController reflection init failed: " + ex.Message);
        }
    }

    private static FieldInfo RequireField(Type t, string name, BindingFlags flags) =>
        t.GetField(name, flags) ?? throw new MissingMemberException($"找不到字段 {t.Name}.{name}。");

    private static MethodInfo RequireMethod(Type t, string name, Type[] args, BindingFlags flags) =>
        t.GetMethod(name, flags, null, args, null) ?? throw new MissingMemberException($"找不到方法 {t.Name}.{name}。");

    /// <summary>
    /// Runs serial context reconstruction under the caller's input blocker and arms T0 handoff.
    /// Never throws: on any failure, leaves Advisor safely frozen and reports the fallback status.
    /// </summary>
    public static async Task RebuildAndArmAsync(
        string sessionId,
        PracticeLaunchSpec spec,
        CancellationToken token,
        bool zeroPrefix = false,
        int? expectedGeneration = null,
        RunState? expectedRunState = null,
        PracticeLiveHistory? recovery = null)
    {
        bool IsStale() =>
            token.IsCancellationRequested ||
            !PracticeSandbox.IsIsolated ||
            !PracticeSandbox.IsCurrentSession(sessionId) ||
            PracticeSandbox.State == PracticeState.Exiting ||
            (expectedGeneration.HasValue && Volatile.Read(ref _reattachGeneration) != expectedGeneration.Value) ||
            (expectedRunState is not null && !ReferenceEquals(RunManager.Instance?.DebugOnlyGetState(), expectedRunState));

        Initialize();
        if (IsStale())
            return;

        string? priorGameToReset = null;
        string priorHost = "127.0.0.1";
        int priorPort = 47800;

        lock (Gate)
        {
            if (!string.IsNullOrEmpty(_practiceGame))
            {
                priorGameToReset = _practiceGame;
                priorHost = _host;
                priorPort = _port;
            }
            _practiceGame = "";
            _state = AdvisorHandoffState.Reconstructing;
            _history = null;
            _sessionId = sessionId;
            _activeCharacter = spec.Character ?? "";
        }

        if (!string.IsNullOrEmpty(priorGameToReset))
            FireAndForgetReset(priorHost, priorPort, priorGameToReset);

        if (spec.Combat is { AdvisorError.Length: > 0 } blocked)
        {
            FailClosed($"Advisor 推理已关闭（{ShortenReason(blocked.AdvisorError)}）", blocked.AdvisorError);
            return;
        }
        if (!PracticeSandbox.AdvisorLiveInferenceSupported)
        {
            FailClosed("Advisor 推理已关闭（帧隔离门禁未就绪）", PracticeSandbox.AdvisorLiveUnsupportedReason);
            return;
        }
        if (!_reflectionReady)
        {
            FailClosed("Advisor 推理已关闭（客户端反射未就绪）", _reflectionError);
            return;
        }

        var loop = PracticeSandbox.AdvisorLoopInstance;
        if (loop is null)
        {
            FailClosed("Advisor 推理已关闭（未检测到活跃 AdvisorLoop）", "");
            return;
        }

        var scanner = _loopScannerField!.GetValue(loop);
        var client = _loopClientField!.GetValue(loop);
        if (scanner is null || client is null)
        {
            FailClosed("Advisor 推理已关闭（Scanner 或 Client 不可用）", "");
            return;
        }

        var connected = (bool)(_clientConnectedField!.GetValue(client) ?? false);
        if (!connected)
        {
            FailClosed("Advisor 推理已关闭（推理服务未连接）", "");
            return;
        }

        var host = (string?)_clientHostField!.GetValue(client) ?? "127.0.0.1";
        var port = (int)(_clientPortProp!.GetValue(client) ?? 47800);
        var connectGen = (int)(_clientConnectGenProp!.GetValue(client) ?? 0);

        // Bind Scanner to the newly loaded practice RunState so Scanner.Episode reflects the exact
        // liveEpisodeId that AdvisorLoop.Step will use on T0 without triggering another increment.
        int liveEpisode;
        try
        {
            _scannerEnsureRunContextMethod!.Invoke(scanner, new object[] { false });
            liveEpisode = (int)(_scannerEpisodeProp!.GetValue(scanner) ?? -1);
        }
        catch (Exception ex)
        {
            FailClosed("Advisor 推理已关闭（获取 liveEpisodeId 失败）", ex.Message);
            return;
        }

        if (liveEpisode < 0 || (recovery != null && liveEpisode != recovery.Episode))
        {
            FailClosed("Advisor 推理已关闭（liveEpisodeId 无效）", "");
            return;
        }

        var slIdx = Interlocked.Increment(ref _slCounter);
        var practiceGame = $"practice-{sessionId}-{slIdx}";
        var advisorSession = !string.IsNullOrEmpty(spec.AdvisorSession)
            ? spec.AdvisorSession
            : (spec.Combat?.AdvisorSession ?? "");
        var advisorSerial = spec.AdvisorSerial > 0
            ? spec.AdvisorSerial
            : (spec.Combat?.AdvisorSerial ?? 0);
        // For unobserved inputs the recorded boundary verifies history only.
        // The first live request must match the host's target body below.
        if (spec.Combat is { ReplayBurst: true, ReplayAnchorSerial: > 0 } gap)
        {
            advisorSession = gap.ReplayAnchorSession;
            advisorSerial = gap.ReplayAnchorSerial;
        }

        if (!zeroPrefix && (string.IsNullOrEmpty(advisorSession) || advisorSerial <= 0))
        {
            FailClosed("Advisor 推理已关闭（缺少目标录制帧信息）", "");
            return;
        }

        UpdateStatus("正在恢复 Advisor 推理上下文...");

        PracticeAdvisorRebuildResult? res;
        try
        {
            res = await RunBridgeRebuildAsync(
                host, port, practiceGame, liveEpisode,
                spec, advisorSession, advisorSerial,
                zeroPrefix, token, recovery);
        }
        catch (OperationCanceledException)
        {
            FireAndForgetReset(host, port, practiceGame);
            if (!IsStale())
                FailClosed("Advisor 推理已关闭（已取消）", "");
            return;
        }
        catch (Exception ex)
        {
            FireAndForgetReset(host, port, practiceGame);
            if (!IsStale())
                FailClosed("Advisor 推理已关闭（上下文重建异常）", ex.Message);
            return;
        }

        if (IsStale())
        {
            FireAndForgetReset(host, port, practiceGame);
            return;
        }

        if (res is null || !res.Ok)
        {
            if (IsStale())
                return;
            var reason = string.IsNullOrWhiteSpace(res?.Error) ? "未知错误" : res!.Error;
            FailClosed($"Advisor 推理已关闭（{ShortenReason(reason)}）", reason);
            return;
        }

        if (recovery != null && (res.PrefixDigest != recovery.Prefix || res.LastStepId != recovery.LastCompletedStep ||
            res.PrefixCount != res.LastStepId || res.LastAction < 0 || res.LiveEpisode != recovery.Episode ||
            res.PracticeGame != practiceGame))
        {
            FireAndForgetReset(host, port, practiceGame);
            FailClosed("Advisor 已暂停（练习操作记录不完整）", "Incomplete live recovery");
            return;
        }

        // Rest menus, empty pickers and inputs between scans all need an
        // exact observation for the first live request.
        var targetBodySha = recovery != null ? recovery.TargetSha : spec.Combat?.ReplayBurst == true ? res.TargetBodySha
            : spec.Combat?.ChoiceBodySha ?? spec.ExpectedState?.RestBodySha ?? "";
        if ((spec.Combat is { ReplayBurst: true } or { BoundaryKind: "PendingChoice" } ||
             spec.ExpectedState?.RestOptions != null) && targetBodySha.Length != 64)
        {
            FireAndForgetReset(host, port, practiceGame);
            FailClosed("Advisor 推理已关闭（无法核对接手局面）", "Missing target observation");
            return;
        }

        // Verify client did not reconnect / switch server during async rebuild.
        var currentGen = (int)(_clientConnectGenProp!.GetValue(client) ?? -1);
        if (currentGen != connectGen)
        {
            FireAndForgetReset(host, port, practiceGame);
            if (!IsStale())
                FailClosed("Advisor 推理已关闭（推理服务在重建期间重连）", "");
            return;
        }

        if (IsStale())
        {
            FireAndForgetReset(host, port, practiceGame);
            return;
        }

        // Synchronize AdvisorLoop internal numbering & arm one-shot Pending handoff.
        try
        {
            _loopResetRunStateMethod!.Invoke(loop, null);
            DisableAutoPlayOnLoop(loop);
            _loopLastEpisodeField!.SetValue(loop, liveEpisode);
            _loopStepField!.SetValue(loop, res.LastStepId);
            _loopPrevActionField!.SetValue(loop, -1);
            _loopPrevStepIdField!.SetValue(loop, -1);

            TaskCompletionSource<bool> t0Tcs;
            lock (Gate)
            {
                _practiceGame = practiceGame;
                _host = host;
                _port = port;
                _expectedModelFile = res.ModelFile ?? "";
                _expectedModelChar = res.ModelCharacter ?? "";
                if (string.IsNullOrEmpty(_activeCharacter) && !string.IsNullOrEmpty(res.ModelCharacter))
                    _activeCharacter = res.ModelCharacter;
                _expectedConnectGen = connectGen;
                _prefixCount = res.PrefixCount;
                _lastAction = res.LastAction;
                _lastStepId = res.LastStepId;
                _targetBodySha = targetBodySha;
                _submittedSerial = -1;
                _submittedWatch = null;
                _lastObservedLiveSerial = -1;
                _lastSubmittedPrevAction = res.LastAction;
                _lastNonPeekSerial = -1;
                // Allow one recovery per launch. Frozen analyzers lack the digest.
                _history = recovery == null && res.PrefixDigest.Length == 64
                    ? new(spec, zeroPrefix, liveEpisode, res.LastStepId, res.PrefixDigest) : null;
                _t0ConfirmTcs?.TrySetResult(false);
                t0Tcs = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
                _t0ConfirmTcs = t0Tcs;
                _state = AdvisorHandoffState.Pending;
            }

            if (!PracticeSandbox.SetLiveAdvisorEnabled(true))
            {
                FireAndForgetReset(host, port, practiceGame);
                FailClosed("Advisor 推理已关闭（无法解除安全门禁）", "");
                return;
            }

            _loopRequestImmediateScanMethod!.Invoke(loop, null);
            UpdateStatus(res.PrefixCount > 0
                ? $"Advisor 上下文已重建（{res.PrefixCount} 步），等待首手确认..."
                : "Advisor 等待首手确认...");
            GD.Print($"[SpireReview] PracticeAdvisor armed: game={practiceGame}, ep={liveEpisode}, prefix={res.PrefixCount}, lastStep={res.LastStepId}, lastAct={res.LastAction}, model={res.ModelFile}, {res.ElapsedMs:F0}ms");

            // P1-3: Keep the caller's input blocker active until T0 is actually confirmed (or fails closed),
            // preventing any rapid player input or map-peek from overwriting _pending before T0 completes.
            using var t0TimeoutCts = CancellationTokenSource.CreateLinkedTokenSource(token);
            t0TimeoutCts.CancelAfter(T0ConfirmTimeoutMs);
            try
            {
                var confirmed = await t0Tcs.Task.WaitAsync(t0TimeoutCts.Token);
                if (!confirmed && State != AdvisorHandoffState.Live)
                    return;
            }
            catch (OperationCanceledException)
            {
                if (IsStale())
                {
                    FireAndForgetReset(host, port, practiceGame);
                }
                else if (token.IsCancellationRequested)
                {
                    FailClosed("Advisor 推理已关闭（首手确认已取消）", "");
                }
                else
                {
                    FailClosed("Advisor 推理已关闭（首手响应超时）", "T0 confirmation await timed out");
                }
            }
        }
        catch (Exception ex)
        {
            FireAndForgetReset(host, port, practiceGame);
            if (!IsStale())
            {
                PracticeSandbox.SetLiveAdvisorEnabled(false);
                FailClosed("Advisor 推理已关闭（客户端状态同步失败）", ex.Message);
            }
        }
    }

    public static void ResetAndFreeze(string reason)
    {
        PracticeSandbox.SetLiveAdvisorEnabled(false);
        if (!string.Equals(reason, "ordinary_sl_reload", StringComparison.Ordinal))
            Interlocked.Increment(ref _reattachGeneration);

        string? gameToReset = null;
        string host = "127.0.0.1";
        int port = 47800;
        TaskCompletionSource<bool>? pendingTcs;
        lock (Gate)
        {
            if (!string.IsNullOrEmpty(_practiceGame))
            {
                gameToReset = _practiceGame;
                host = _host;
                port = _port;
            }
            _practiceGame = "";
            _state = AdvisorHandoffState.Idle;
            _history = null;
            _submittedSerial = -1;
            _submittedWatch = null;
            _lastObservedLiveSerial = -1;
            pendingTcs = _t0ConfirmTcs;
            _t0ConfirmTcs = null;
            _statusText = "Advisor 推理已关闭";
        }
        pendingTcs?.TrySetResult(false);

        try
        {
            var loop = PracticeSandbox.AdvisorLoopInstance;
            if (loop is not null && _reflectionReady)
            {
                DisableAutoPlayOnLoop(loop);
                _loopResetRunStateMethod?.Invoke(loop, null);
                _loopRenderMethod?.Invoke(loop, null);
            }
        }
        catch { }

        if (!string.IsNullOrEmpty(gameToReset))
        {
            GD.Print($"[SpireReview] Resetting practice Advisor slot {gameToReset} ({reason}).");
            FireAndForgetReset(host, port, gameToReset);
        }
    }

    /// <summary>
    /// Called from PracticeSandbox.GateAdvisorPostPrefix when IsLiveAdvisorEnabled == true.
    /// Rewrites header.game to practiceGame and injects prev_action/prev_step_id on the first non-peek T0 request.
    /// </summary>
    private static bool InterceptPost(Request req)
    {
        if (req.Header is null)
            return false;

        var op = (string?)req.Header["op"];
        if (!string.Equals(op, "infer", StringComparison.OrdinalIgnoreCase))
        {
            // Never allow reload / select_model / other mutating ops during practice.
            return false;
        }

        lock (Gate)
        {
            if (string.IsNullOrEmpty(_practiceGame) ||
                _state is AdvisorHandoffState.Idle or AdvisorHandoffState.Disabled or AdvisorHandoffState.Reconstructing)
            {
                return false;
            }

            var isPeek = req.Header["peek"]?.GetValue<bool>() ?? false;
            if (_state == AdvisorHandoffState.Pending && _targetBodySha.Length > 0)
            {
                if (isPeek)
                    return false;
                // OBS v1 has a 64-byte transport header with new episode/step ids.
                // Compare every byte of the observation, including picks and available actions.
                if (req.Frame is not { Length: > 64 } ||
                    !Convert.ToHexString(SHA256.HashData(req.Frame.AsSpan(64)))
                        .Equals(_targetBodySha, StringComparison.OrdinalIgnoreCase))
                {
                    DisableLocked("Advisor 推理已关闭（实际接手局面与录制不一致）", "Target observation mismatch");
                    return false;
                }
            }
            req.Header["game"] = _practiceGame;

            if (_state == AdvisorHandoffState.Pending && !isPeek)
            {
                if (_prefixCount > 0)
                {
                    req.Header["prev_action"] = _lastAction;
                    req.Header["prev_step_id"] = _lastStepId;
                }
                _submittedSerial = req.Serial;
                _submittedWatch = Stopwatch.StartNew();
                _state = AdvisorHandoffState.Submitted;
            }
            else if (_state == AdvisorHandoffState.Submitted)
            {
                if (_submittedWatch is { ElapsedMilliseconds: > T0ConfirmTimeoutMs })
                {
                    DisableLocked("Advisor 推理已关闭（首手响应超时）", "T0 confirmation timed out");
                    return false;
                }
                // P1-3: Block any second non-peek request while T0 is still unconfirmed so it cannot
                // overwrite AdvisorClient._pending or supersede _submittedSerial.
                if (!isPeek)
                    return false;
            }
            else if (_state == AdvisorHandoffState.Live && !isPeek)
            {
                _lastSubmittedPrevAction = req.Header["prev_action"]?.GetValue<int>() ?? -1;
            }
            if (!isPeek)
            {
                _lastNonPeekSerial = req.Serial;
                if (_history != null && !_history.Record(req.Serial, req.Frame,
                    req.Header["prev_step_id"]?.GetValue<int>() ?? -1, _lastSubmittedPrevAction))
                    _history = null;
            }
        }
        return true;
    }

    /// <summary>
    /// Called from PracticeSandbox.AfterAdvisorPollReplyPostfix on Godot main thread.
    /// Confirms T0 reply (matching serial, ok, model identity, trackers_reset == false) and monitors ongoing Live state.
    /// </summary>
    private static void ObservePollReply(object loop)
    {
        if (!_reflectionReady)
            return;

        AdvisorHandoffState st;
        long subSerial;
        int prefixCount;
        int lastAction;
        string expectedModel;
        int expectedGen;
        bool timedOut;

        lock (Gate)
        {
            st = _state;
            subSerial = _submittedSerial;
            prefixCount = _prefixCount;
            lastAction = _lastAction;
            expectedModel = _expectedModelFile;
            expectedGen = _expectedConnectGen;
            timedOut = st == AdvisorHandoffState.Submitted &&
                       _submittedWatch is { ElapsedMilliseconds: > T0ConfirmTimeoutMs };
        }

        if (st is not (AdvisorHandoffState.Pending or AdvisorHandoffState.Submitted or AdvisorHandoffState.Live))
            return;

        // Check connection generation didn't reset underneath us.
        try
        {
            var client = _loopClientField!.GetValue(loop);
            if (client is not null)
            {
                var curGen = (int)(_clientConnectGenProp!.GetValue(client) ?? -1);
                if (expectedGen >= 0 && curGen != expectedGen)
                {
                    FailClosed("Advisor 推理已关闭（推理服务已重连）", "AdvisorClient ConnectGeneration changed");
                    return;
                }
            }
        }
        catch { }

        if (timedOut)
        {
            FailClosed("Advisor 推理已关闭（首手响应超时）", "T0 confirmation timeout");
            return;
        }

        var shownSerial = (long)(_loopShownSerialField!.GetValue(loop) ?? -1L);
        var reply = _loopReplyField!.GetValue(loop) as JsonObject;
        if (reply is null)
        {
            if (st == AdvisorHandoffState.Submitted)
            {
                var srvErr = (string?)_loopServerErrorField?.GetValue(loop) ?? "";
                var lastErr = (string?)_loopLastErrorField?.GetValue(loop) ?? "";
                if (!string.IsNullOrEmpty(srvErr) || !string.IsNullOrEmpty(lastErr))
                {
                    FailClosed("Advisor 推理已关闭（首手推理报错）", string.IsNullOrEmpty(srvErr) ? lastErr : srvErr);
                }
            }
            return;
        }

        // Verify model identity never drifted in Live or Submitted state.
        var replyModel = (string?)reply["model_file"] ?? "";
        if (string.IsNullOrEmpty(replyModel) && st == AdvisorHandoffState.Live)
            replyModel = (string?)_loopLiveModelFileField!.GetValue(loop) ?? "";
        if (!string.IsNullOrEmpty(expectedModel) && !string.IsNullOrEmpty(replyModel) &&
            !string.Equals(expectedModel, replyModel, StringComparison.OrdinalIgnoreCase))
        {
            FailClosed("Advisor 推理已关闭（服务端模型已切换）", $"model drift {expectedModel} -> {replyModel}");
            return;
        }

        if (st == AdvisorHandoffState.Submitted && subSerial > 0)
        {
            if (shownSerial > subSerial)
            {
                FailClosed("Advisor 推理已关闭（首手回包已丢失）", $"shownSerial={shownSerial} skipped subSerial={subSerial}");
                return;
            }
            if (shownSerial == subSerial)
            {
                var ok = reply["ok"]?.GetValue<bool>() ?? false;
                var trackersReset = reply["trackers_reset"]?.GetValue<bool>() ?? false;
                if (!ok)
                {
                    FailClosed("Advisor 推理已关闭（首手推理报错）", (string?)reply["error"] ?? "reply ok=false");
                    return;
                }
                if (prefixCount > 0 && lastAction >= 0 && trackersReset)
                {
                    FailClosed("Advisor 推理已关闭（首手发生上下文重置）", "T0 trackers_reset=true");
                    return;
                }

                TaskCompletionSource<bool>? confirmedTcs = null;
                lock (Gate)
                {
                    if (_state == AdvisorHandoffState.Submitted)
                    {
                        _state = AdvisorHandoffState.Live;
                        _submittedWatch = null;
                        _lastObservedLiveSerial = shownSerial;
                        confirmedTcs = _t0ConfirmTcs;
                        _t0ConfirmTcs = null;
                    }
                }
                confirmedTcs?.TrySetResult(true);
                UpdateStatus("Advisor 实时推理已就绪");
                GD.Print($"[SpireReview] PracticeAdvisor T0 confirmed (serial={shownSerial}, model={replyModel}).");
            }
        }
        else if (st == AdvisorHandoffState.Live && shownSerial > 0)
        {
            long prevSeen;
            int prevAct;
            lock (Gate)
            {
                prevSeen = _lastObservedLiveSerial;
                prevAct = _lastSubmittedPrevAction;
                if (shownSerial > prevSeen)
                    _lastObservedLiveSerial = shownSerial;
            }
            if (shownSerial > prevSeen)
            {
                var ok = reply["ok"]?.GetValue<bool>() ?? false;
                var trackersReset = reply["trackers_reset"]?.GetValue<bool>() ?? false;
                if (!ok)
                {
                    FailClosed("Advisor 推理已关闭（推理服务报错）", (string?)reply["error"] ?? "live reply ok=false");
                }
                else if (trackersReset && prevAct >= 0 && shownSerial == _lastNonPeekSerial)
                {
                    _ = RecoverLiveAsync(shownSerial);
                }
            }
        }
    }

    private static async Task RecoverLiveAsync(long serial)
    {
        PracticeLiveHistory? history;
        string session;
        lock (Gate)
        {
            history = _history;
            _history = null;
            session = _sessionId;
        }
        var run = RunManager.Instance?.DebugOnlyGetState();
        if (history == null || !history.CanRecover(serial) || run == null || !PracticeSandbox.OwnsCurrentRunState(session))
        {
            FailClosed("Advisor 已暂停（无法核实完整练习历史，可继续手动游戏）", "Live history unavailable");
            return;
        }
        ResetAndFreeze("unexpected_live_reset");
        int generation = Volatile.Read(ref _reattachGeneration);
        try
        {
            // Manual play remains available. If the OBS changed, the new first
            // request will fail the exact body check before transmission.
            await RebuildAndArmAsync(session, history.Spec, CancellationToken.None, history.ZeroPrefix,
                generation, run, history);
        }
        catch (Exception ex)
        {
            if (generation == Volatile.Read(ref _reattachGeneration) && PracticeSandbox.OwnsCurrentRunState(session))
                FailClosed("Advisor 已暂停（恢复练习提示失败，可继续手动游戏）", ex.Message);
        }
    }

    private static void OnPracticeRunLaunched(RunState newRunState)
    {
        // Ignore our own PracticeBranch launch; only handle ordinary mid-practice SL reloads!
        if (PracticeBranch.IsLaunching || !PracticeSandbox.IsIsolated)
            return;

        var sessionId = PracticeSandbox.SessionId;
        var character = "";
        lock (Gate)
        {
            character = _activeCharacter;
        }
        if (string.IsNullOrEmpty(character) && newRunState.Players.Count > 0)
        {
            character = newRunState.Players[0].Character?.Id?.Entry ?? "";
        }

        ResetAndFreeze("ordinary_sl_reload");
        if (string.IsNullOrEmpty(sessionId) || string.IsNullOrEmpty(character))
        {
            GD.PushWarning($"[SpireReview] Ordinary SL reattach skipped (sessionId='{sessionId}', character='{character}').");
            return;
        }

        var myGen = Interlocked.Increment(ref _reattachGeneration);
        GD.Print($"[SpireReview] Ordinary SL detected (session={sessionId}, char={character}, gen={myGen}); scheduling Advisor reattach.");
        _ = ReattachAfterOrdinarySlAsync(sessionId, character, myGen, newRunState);
    }

    private static async Task ReattachAfterOrdinarySlAsync(string sessionId, string character, int generation, RunState expectedRunState)
    {
        try
        {
            // Wait for the reloaded room scene to finish preloading & entering before binding Scanner.
            var tree = Engine.GetMainLoop() as SceneTree;
            if (tree is not null)
            {
                var sw = Stopwatch.StartNew();
                while (sw.ElapsedMilliseconds < 3000)
                {
                    await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
                    if (Volatile.Read(ref _reattachGeneration) != generation ||
                        !PracticeSandbox.IsIsolated ||
                        !PracticeSandbox.IsCurrentSession(sessionId) ||
                        PracticeBranch.IsLaunching ||
                        !ReferenceEquals(RunManager.Instance?.DebugOnlyGetState(), expectedRunState))
                        return;
                    if (MegaCrit.Sts2.Core.Nodes.NRun.Instance is not null &&
                        expectedRunState.CurrentRoom is not null &&
                        sw.ElapsedMilliseconds >= 250)
                        break;
                }
            }
            if (Volatile.Read(ref _reattachGeneration) != generation ||
                !PracticeSandbox.IsIsolated ||
                !PracticeSandbox.IsCurrentSession(sessionId) ||
                PracticeBranch.IsLaunching ||
                !ReferenceEquals(RunManager.Instance?.DebugOnlyGetState(), expectedRunState))
                return;

            // P2-1: Verify reloaded room is at a fresh context boundary before using zeroPrefix:
            // combat must be round 1 with no cards played yet; non-combat reloads from current_run.save
            // always restore room entry (or post-combat finished-room) where tracker floor state is fresh.
            var combat = MegaCrit.Sts2.Core.Combat.CombatManager.Instance;
            if (combat is { IsInProgress: true } && combat.DebugOnlyGetState() is { } cs)
            {
                var playedAnyCard = combat.History?.CardPlaysStarted?.Any() == true;
                if (cs.RoundNumber > 1 || playedAnyCard)
                {
                    FailClosed("Advisor 推理已关闭（SL 恢复点非房间起点）", $"SL reloaded at combat round {cs.RoundNumber}, playedAnyCard={playedAnyCard}");
                    return;
                }
            }

            var slSpec = new PracticeLaunchSpec
            {
                Ok = true,
                Character = character,
                Floor = expectedRunState.TotalFloor,
            };
            using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(10));
            await RebuildAndArmAsync(
                sessionId,
                slSpec,
                cts.Token,
                zeroPrefix: true,
                expectedGeneration: generation,
                expectedRunState: expectedRunState);
        }
        catch (Exception ex)
        {
            GD.PushWarning("[SpireReview] ReattachAfterOrdinarySlAsync failed: " + ex.Message);
        }
    }

    private static void FailClosed(string userStatus, string detail)
    {
        string? gameToReset = null;
        string host = "127.0.0.1";
        int port = 47800;
        TaskCompletionSource<bool>? pendingTcs;
        lock (Gate)
        {
            if (!string.IsNullOrEmpty(_practiceGame))
            {
                gameToReset = _practiceGame;
                host = _host;
                port = _port;
                _practiceGame = "";
            }
            _state = AdvisorHandoffState.Disabled;
            _history = null;
            _submittedSerial = -1;
            _submittedWatch = null;
            _lastObservedLiveSerial = -1;
            pendingTcs = _t0ConfirmTcs;
            _t0ConfirmTcs = null;
        }
        pendingTcs?.TrySetResult(false);
        PracticeSandbox.SetLiveAdvisorEnabled(false);
        try
        {
            var loop = PracticeSandbox.AdvisorLoopInstance;
            if (loop is not null && _reflectionReady)
            {
                DisableAutoPlayOnLoop(loop);
                _loopResetRunStateMethod?.Invoke(loop, null);
                _loopRenderMethod?.Invoke(loop, null);
            }
        }
        catch { }

        if (!string.IsNullOrEmpty(gameToReset))
            FireAndForgetReset(host, port, gameToReset);

        if (!string.IsNullOrEmpty(detail))
            GD.PushWarning($"[SpireReview] PracticeAdvisor disabled: {detail}");
        UpdateStatus(userStatus);
    }

    private static void DisableLocked(string userStatus, string detail)
    {
        var gameToReset = _practiceGame;
        var host = _host;
        var port = _port;
        _practiceGame = "";
        _state = AdvisorHandoffState.Disabled;
        _history = null;
        _submittedSerial = -1;
        _submittedWatch = null;
        _lastObservedLiveSerial = -1;
        var pendingTcs = _t0ConfirmTcs;
        _t0ConfirmTcs = null;
        pendingTcs?.TrySetResult(false);
        PracticeSandbox.SetLiveAdvisorEnabled(false);
        if (!string.IsNullOrEmpty(gameToReset))
            FireAndForgetReset(host, port, gameToReset);
        if (!string.IsNullOrEmpty(detail))
            GD.PushWarning($"[SpireReview] PracticeAdvisor disabled: {detail}");
        Callable.From(() => UpdateStatus(userStatus)).CallDeferred();
    }

    private static void DisableAutoPlayOnLoop(object loop)
    {
        try
        {
            var autoPlay = _loopAutoPlayField?.GetValue(loop);
            if (autoPlay is not null)
            {
                _autoPlayEnabledProp?.SetValue(autoPlay, false);
                _autoPlayResetPendingMethod?.Invoke(autoPlay, null);
            }
        }
        catch { }
    }

    private static void UpdateStatus(string text)
    {
        lock (Gate)
        {
            _statusText = text;
        }
        StatusChanged?.Invoke(text);
    }

    private static string ShortenReason(string reason)
    {
        if (reason.Contains("不一致") && reason.Contains("模型"))
            return "模型角色不匹配";
        if (reason.Contains("超时"))
            return "上下文重建超时";
        if (reason.Contains("缺少决策日志"))
            return "前序帧缺决策日志";
        if (reason.Contains("缺少有效动作索引"))
            return "前序帧动作缺失";
        if (reason.Contains("未连接") || reason.Contains("拒绝") || reason.Contains("连接"))
            return "推理服务未连接";
        return reason.Length > 22 ? reason[..22] + "…" : reason;
    }

    private static async Task<PracticeAdvisorRebuildResult?> RunBridgeRebuildAsync(
        string host,
        int port,
        string practiceGame,
        int liveEpisode,
        PracticeLaunchSpec spec,
        string advisorSession,
        long advisorSerial,
        bool zeroPrefix,
        CancellationToken token,
        PracticeLiveHistory? recovery)
    {
        var output = Path.Combine(Path.GetTempPath(), $"spire-review-adv-rebuild-{Guid.NewGuid():N}.json");
        var args = new System.Collections.Generic.List<string>
        {
            "practice-advisor-rebuild",
            "--output", output,
            "--advisor-host", host,
            "--advisor-port", port.ToString(),
            "--practice-game", practiceGame,
            "--live-episode", liveEpisode.ToString(),
            "--character", spec.Character,
            "--timeout", RebuildTimeoutSec.ToString(),
        };
        if (zeroPrefix)
        {
            args.Add("--zero-prefix");
        }
        else
        {
            args.Add("--advisor-session");
            args.Add(advisorSession);
            args.Add("--floor");
            args.Add(spec.Floor.ToString());
            args.Add("--advisor-serial");
            args.Add(advisorSerial.ToString());
            args.Add("--run");
            args.Add(spec.RunPath);
            if (spec.Combat is { ReplayBurst: true } burst)
            {
                args.Add("--target-seq");
                args.Add(burst.TargetSeq.ToString(System.Globalization.CultureInfo.InvariantCulture));
                args.Add("--attempt-id");
                args.Add(burst.AttemptId);
            }
        }

        try
        {
            if (recovery != null) args.Add("--practice-history");
            var exitCode = await RunBridgeProcessAsync(args, TimeSpan.FromSeconds(RebuildTimeoutSec + 5), token,
                recovery?.Payload);
            if (!File.Exists(output))
                return new PracticeAdvisorRebuildResult { Ok = false, Error = $"Bridge 未产出重建结果（exit={exitCode}）。" };
            var json = await File.ReadAllTextAsync(output, token);
            return JsonSerializer.Deserialize<PracticeAdvisorRebuildResult>(json, JsonOpts);
        }
        finally
        {
            try { if (File.Exists(output)) File.Delete(output); } catch { }
        }
    }

    private static void FireAndForgetReset(string host, int port, string practiceGame)
    {
        _ = Task.Run(async () =>
        {
            var output = Path.Combine(Path.GetTempPath(), $"spire-review-adv-reset-{Guid.NewGuid():N}.json");
            try
            {
                var args = new System.Collections.Generic.List<string>
                {
                    "practice-advisor-reset",
                    "--output", output,
                    "--advisor-host", host,
                    "--advisor-port", port.ToString(),
                    "--practice-game", practiceGame,
                    "--timeout", "3",
                };
                await RunBridgeProcessAsync(args, TimeSpan.FromSeconds(5), CancellationToken.None);
            }
            catch { }
            finally
            {
                try { if (File.Exists(output)) File.Delete(output); } catch { }
            }
        });
    }

    private static async Task<int> RunBridgeProcessAsync(
        System.Collections.Generic.List<string> bridgeArgs,
        TimeSpan timeout,
        CancellationToken token,
        object? input = null)
    {
        string python;
        string script;
        lock (Gate)
        {
            python = _pythonPath;
            script = _bridgePath;
        }
        if (string.IsNullOrEmpty(python) || !File.Exists(python))
            throw new InvalidOperationException("找不到 Python 解释器。");
        if (string.IsNullOrEmpty(script) || !File.Exists(script))
            throw new FileNotFoundException("找不到 bridge.py。", script);

        var psi = new ProcessStartInfo
        {
            FileName = python,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardInput = input != null,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            WorkingDirectory = Path.GetDirectoryName(script) ?? "",
        };
        psi.ArgumentList.Add("-B");
        psi.ArgumentList.Add("-X");
        psi.ArgumentList.Add("utf8");
        psi.ArgumentList.Add(script);
        foreach (var a in bridgeArgs)
            psi.ArgumentList.Add(a);

        using var proc = Process.Start(psi)
            ?? throw new InvalidOperationException("无法启动 bridge.py。");
        var stdoutTask = proc.StandardOutput.ReadToEndAsync();
        var stderrTask = proc.StandardError.ReadToEndAsync();

        using var timeoutCts = CancellationTokenSource.CreateLinkedTokenSource(token);
        timeoutCts.CancelAfter(timeout);
        try
        {
            if (input != null)
            {
                await JsonSerializer.SerializeAsync(proc.StandardInput.BaseStream, input, cancellationToken: timeoutCts.Token);
                proc.StandardInput.Close();
            }
            await proc.WaitForExitAsync(timeoutCts.Token);
        }
        catch
        {
            try { if (!proc.HasExited) proc.Kill(entireProcessTree: true); } catch { }
            throw;
        }
        await Task.WhenAll(stdoutTask, stderrTask);
        return proc.ExitCode;
    }
}
