using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Reflection.Emit;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Godot;
using HarmonyLib;
using MegaCrit.Sts2.Core.Achievements;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Nodes;
using MegaCrit.Sts2.Core.Nodes.Screens.MainMenu;
using MegaCrit.Sts2.Core.Platform;
using MegaCrit.Sts2.Core.Platform.Steam;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Runs.History;
using MegaCrit.Sts2.Core.Runs.Metrics;
using MegaCrit.Sts2.Core.Saves;
using MegaCrit.Sts2.Core.Saves.Managers;
using MegaCrit.Sts2.Core.Saves.Migrations;
using MegaCrit.Sts2.Core.Saves.Validation;
using SpireAdvisor.Net;

namespace SpireReviewInGame;

internal enum PracticeState
{
    Idle,
    Preparing,
    Loading,
    FastForwarding,
    Playing,
    Reloading,
    Switching,
    Exiting,
}

internal sealed class PracticeAuditCounters
{
    public int BlockedCloudBatch;
    public int BlockedProgressSave;
    public int BlockedRunHistory;
    public int BlockedAchievement;
    public int BlockedSteamStats;
    public int BlockedMetrics;
    public int BlockedAdvisorPost;
    public int BlockedFrameDump;
    public int RedirectedRunSaves;
    public int RedirectedRunLoads;
    public int RedirectedRunDeletes;

    public void Reset()
    {
        Interlocked.Exchange(ref BlockedCloudBatch, 0);
        Interlocked.Exchange(ref BlockedProgressSave, 0);
        Interlocked.Exchange(ref BlockedRunHistory, 0);
        Interlocked.Exchange(ref BlockedAchievement, 0);
        Interlocked.Exchange(ref BlockedSteamStats, 0);
        Interlocked.Exchange(ref BlockedMetrics, 0);
        Interlocked.Exchange(ref BlockedAdvisorPost, 0);
        Interlocked.Exchange(ref BlockedFrameDump, 0);
        Interlocked.Exchange(ref RedirectedRunSaves, 0);
        Interlocked.Exchange(ref RedirectedRunLoads, 0);
        Interlocked.Exchange(ref RedirectedRunDeletes, 0);
    }

    public string FormatSummary() =>
        $"cloudBatch={Volatile.Read(ref BlockedCloudBatch)}, progress={Volatile.Read(ref BlockedProgressSave)}, " +
        $"history={Volatile.Read(ref BlockedRunHistory)}, ach={Volatile.Read(ref BlockedAchievement)}, " +
        $"stats={Volatile.Read(ref BlockedSteamStats)}, metrics={Volatile.Read(ref BlockedMetrics)}, " +
        $"advisor={Volatile.Read(ref BlockedAdvisorPost)}, frameDump={Volatile.Read(ref BlockedFrameDump)}, " +
        $"runSave={Volatile.Read(ref RedirectedRunSaves)}, runLoad={Volatile.Read(ref RedirectedRunLoads)}, " +
        $"runDel={Volatile.Read(ref RedirectedRunDeletes)}";
}

/// <summary>
/// Full-chain zero-contamination isolation layer for practice branch runs.
/// Fail-closed: if any required isolation patch cannot be installed, practice mode is disabled.
/// </summary>
internal static class PracticeSandbox
{
    private const string PatchId = "SpireReview.PracticeSandbox";
    private static readonly object Gate = new();
    private static Harmony? _harmony;

    private static volatile bool _installed;
    private static volatile bool _isAvailable;
    private static volatile string _unavailableReason = "练习隔离层尚未初始化。";

    // Decoupled from PracticeState: first-time Idle -> Preparing keeps IsIsolated == false
    // until EnterIsolation() actually takes runtime control.
    private static volatile bool _isIsolated;
    private static PracticeState _state = PracticeState.Idle;
    private static string _sessionId = "";
    private static CancellationTokenSource? _sessionCts;
    private static bool _exitingToMenuOrTimeline;
    private static string? _pendingMenuExitReason;
    private static Task? _exitTask;
    private static (NMainMenu menu, Node.ProcessModeEnum mode)? _waitingMenu;

    private static PracticeSaveStore? _practiceStore;
    private static MigrationManager? _practiceMigration;
    private static RunSaveManager? _practiceRunSaveManager;
    private static ProgressState? _savedOriginalProgress;
    private static RunState? _ownedRunState;

    // Advisor live-inference isolation & handoff hooks (Fail-Closed).
    private static volatile bool _frameDumpTranspilerVerified;
    private static volatile string _frameDumpTranspilerError = "帧写入 Transpiler 尚未验证。";
    private static volatile bool _allowLiveAdvisor;
    private static object? _advisorLoopInstance;
    private static FieldInfo? _settingsModelBtnsField;
    private static FieldInfo? _loopSettingsField;

    public static PracticeAuditCounters Audit { get; } = new();
    public static bool IsAvailable => _isAvailable;
    public static string UnavailableReason => _unavailableReason;
    public static bool IsIsolated => _isIsolated;
    public static bool AdvisorLiveInferenceSupported => _frameDumpTranspilerVerified;
    public static string AdvisorLiveUnsupportedReason => _frameDumpTranspilerError;
    public static bool IsLiveAdvisorEnabled => _isIsolated && _allowLiveAdvisor && _frameDumpTranspilerVerified;
    public static object? AdvisorLoopInstance => Volatile.Read(ref _advisorLoopInstance);

    public static Func<Request, bool>? AdvisorPostInterceptor { get; set; }
    public static Action<object>? AdvisorPollReplyObserver { get; set; }

    public static PracticeState State
    {
        get { lock (Gate) return _state; }
    }

    public static string SessionId
    {
        get { lock (Gate) return _sessionId; }
    }

    public static event Action<string>? Exited;
    public static event Action<RunState>? PracticeRunLaunched;

    public static bool SetLiveAdvisorEnabled(bool enabled)
    {
        if (!enabled)
        {
            _allowLiveAdvisor = false;
            return true;
        }
        if (!_isIsolated || !_frameDumpTranspilerVerified || AdvisorPostInterceptor is null)
        {
            _allowLiveAdvisor = false;
            return false;
        }
        _allowLiveAdvisor = true;
        return true;
    }

    /// <summary>
    /// Installs all required isolation Harmony patches (Fail-Closed) and cleans up orphaned
    /// practice session directories left behind by prior crashes.
    /// </summary>
    public static bool Install()
    {
        lock (Gate)
        {
            if (_installed)
                return _isAvailable;

            PracticeSaveStore.CleanupOrphanedSessions();

            var harmony = new Harmony(PatchId);
            try
            {
                // 1. RunSaveManager method-level routing to isolated PracticeSaveStore + MigrationManager
                PatchRequired(harmony,
                    AccessTools.Method(typeof(RunSaveManager), nameof(RunSaveManager.SaveRun), new[] { typeof(AbstractRoom) }),
                    prefix: nameof(RouteSaveRunRoomPrefix));
                PatchRequired(harmony,
                    AccessTools.Method(typeof(RunSaveManager), nameof(RunSaveManager.SaveRun), new[] { typeof(SerializableRun), typeof(bool) }),
                    prefix: nameof(RouteSaveRunDtoPrefix));
                PatchRequired(harmony,
                    AccessTools.Method(typeof(RunSaveManager), nameof(RunSaveManager.LoadRunSave), Type.EmptyTypes),
                    prefix: nameof(RouteLoadRunSavePrefix));
                PatchRequired(harmony,
                    AccessTools.Method(typeof(RunSaveManager), nameof(RunSaveManager.DeleteCurrentRun), Type.EmptyTypes),
                    prefix: nameof(RouteDeleteCurrentRunPrefix));
                PatchRequired(harmony,
                    AccessTools.PropertyGetter(typeof(RunSaveManager), nameof(RunSaveManager.HasRunSave)),
                    prefix: nameof(RouteHasRunSavePrefix));

                // 2. CloudSaveStore batch isolation (zero CloudSaveStore contact)
                PatchRequired(harmony,
                    AccessTools.Method(typeof(CloudSaveStore), nameof(CloudSaveStore.BeginSaveBatch), Type.EmptyTypes),
                    prefix: nameof(BlockCloudBatchPrefix));
                PatchRequired(harmony,
                    AccessTools.Method(typeof(CloudSaveStore), nameof(CloudSaveStore.EndSaveBatch), Type.EmptyTypes),
                    prefix: nameof(BlockCloudBatchPrefix));

                // 3. Progress disk isolation: intercept inner ProgressSaveManager.SaveProgress() directly
                PatchRequired(harmony,
                    AccessTools.Method(typeof(ProgressSaveManager), nameof(ProgressSaveManager.SaveProgress), Type.EmptyTypes),
                    prefix: nameof(BlockProgressSavePrefix));
                PatchRequired(harmony,
                    AccessTools.Method(typeof(SaveManager), nameof(SaveManager.SaveProgressFile), Type.EmptyTypes),
                    prefix: nameof(BlockProgressSavePrefix));

                // 4. Run history isolation
                PatchRequired(harmony,
                    AccessTools.Method(typeof(SaveManager), nameof(SaveManager.SaveRunHistory), new[] { typeof(RunHistory) }),
                    prefix: nameof(BlockRunHistoryPrefix));

                // 5. Achievements & Steam Stats isolation
                PatchRequired(harmony,
                    AccessTools.Method(typeof(AchievementsUtil), nameof(AchievementsUtil.Unlock), new[] { typeof(Achievement), typeof(Player) }),
                    prefix: nameof(BlockAchievementPrefix));
                PatchRequired(harmony,
                    AccessTools.Method(typeof(StatsManager), nameof(StatsManager.IncrementArchitectDamage), new[] { typeof(int) }),
                    prefix: nameof(BlockSteamStatsPrefix));
                PatchRequired(harmony,
                    AccessTools.Method(typeof(SteamStatsManager), nameof(SteamStatsManager.IncrementArchitectDamage), new[] { typeof(int) }),
                    prefix: nameof(BlockSteamStatsPrefix));

                // 6. Telemetry / Metrics isolation
                PatchRequired(harmony,
                    AccessTools.Method(typeof(MetricUtilities), "ShouldUploadMetrics", new[] { typeof(bool) }),
                    prefix: nameof(BlockShouldUploadMetricsPrefix));
                PatchOptional(harmony,
                    AccessTools.Method(typeof(MetricUtilities), nameof(MetricUtilities.UploadRunMetrics), new[] { typeof(SerializableRun), typeof(bool), typeof(ulong) }),
                    prefix: nameof(BlockMetricsVoidPrefix));

                // 7. Native CombatReplayWriter disable on RunManager.Launch (including mid-practice SL)
                PatchRequired(harmony,
                    AccessTools.Method(typeof(RunManager), nameof(RunManager.Launch), Type.EmptyTypes),
                    postfix: nameof(DisableCombatReplayWriterPostfix));

                // 8. SpireAdvisor isolation:
                // Never patch Config DumpFrames/LogDecisions getters (Config.Save would persist false!).
                // Always block DecisionLog, Keys, and AutoPlay.Tick during isolation.
                // Gate Step / AssistTop / RefreshMarks / PollReply / Post by IsLiveAdvisorEnabled,
                // and install an IL-verified Transpiler on AdvisorLoop.Step to suppress frame dumps
                // without touching Config. Fail-closed: if Transpiler verification fails, live practice
                // inference stays disabled while practice mode itself remains fully usable.
                var advisorAsm = typeof(AdvisorClient).Assembly;
                var advisorLoopType = advisorAsm.GetType("SpireAdvisor.Advisor.AdvisorLoop")
                    ?? throw new MissingMemberException("找不到 SpireAdvisor.Advisor.AdvisorLoop。");
                var autoPlayType = advisorAsm.GetType("SpireAdvisor.Game.AutoPlay")
                    ?? throw new MissingMemberException("找不到 SpireAdvisor.Game.AutoPlay。");

                var stepMethod = AccessTools.Method(advisorLoopType, "Step", new[] { typeof(double) })
                    ?? throw new MissingMemberException("找不到 AdvisorLoop.Step(double)。");
                PatchRequired(harmony, stepMethod, prefix: nameof(GateAdvisorLoopStepPrefix));
                PatchRequired(harmony,
                    AccessTools.Method(advisorLoopType, "DecisionLog", new[] { typeof(int) }),
                    prefix: nameof(BlockAlwaysInPracticePrefix));
                PatchRequired(harmony,
                    AccessTools.Method(advisorLoopType, "AssistTop", Type.EmptyTypes),
                    prefix: nameof(GateAdvisorAssistPrefix));
                PatchRequired(harmony,
                    AccessTools.Method(advisorLoopType, "RefreshMarks", new[] { typeof(double) }),
                    prefix: nameof(GateAdvisorWhenFrozenPrefix));
                PatchRequired(harmony,
                    AccessTools.Method(advisorLoopType, "PollReply", Type.EmptyTypes),
                    prefix: nameof(GateAdvisorWhenFrozenPrefix),
                    postfix: nameof(AfterAdvisorPollReplyPostfix));
                PatchRequired(harmony,
                    AccessTools.Method(advisorLoopType, "Keys", Type.EmptyTypes),
                    prefix: nameof(GateAdvisorPlayingPrefix));
                PatchRequired(harmony,
                    AccessTools.Method(autoPlayType, "Tick", new[] { advisorLoopType, typeof(double), typeof(bool) }),
                    prefix: nameof(GateAutoPlayTickPrefix));
                PatchRequired(harmony,
                    AccessTools.Method(autoPlayType, "HandleGameOverAndRestartAsync", Type.EmptyTypes),
                    prefix: nameof(BlockAutoPlayTaskPrefix));
                PatchRequired(harmony,
                    AccessTools.Method(autoPlayType, "StartFromMainMenuAsync", Type.EmptyTypes),
                    prefix: nameof(BlockAutoPlayTaskPrefix));
                PatchRequired(harmony,
                    AccessTools.Method(autoPlayType, "LaunchSoloRunOnMenuAsync", Type.EmptyTypes),
                    prefix: nameof(BlockAutoPlayBoolTaskPrefix));
                PatchRequired(harmony,
                    AccessTools.Method(typeof(AdvisorClient), nameof(AdvisorClient.Post), new[] { typeof(Request) }),
                    prefix: nameof(GateAdvisorPostPrefix));
                PatchRequired(harmony,
                    AccessTools.Method(typeof(AdvisorClient), nameof(AdvisorClient.PostControl), new[] { typeof(Request) }),
                    prefix: nameof(GateAdvisorControlPostPrefix));

                // P1-2: Prevent SettingsPanel model buttons & ResetDefaults from mutating cfg.SelectedModel,
                // persisting Config.Save, or setting _modelSwitching=true during practice isolation.
                var settingsPanelType = advisorAsm.GetType("SpireAdvisor.Ui.SettingsPanel");
                if (settingsPanelType is not null)
                {
                    _settingsModelBtnsField = AccessTools.Field(settingsPanelType, "_modelBtns");
                    _loopSettingsField = AccessTools.Field(advisorLoopType, "_settings");
                    PatchOptional(harmony,
                        AccessTools.Method(settingsPanelType, "SetModelState"),
                        postfix: nameof(AfterSettingsSetModelStatePostfix));
                    PatchOptional(harmony,
                        AccessTools.Method(settingsPanelType, "ResetDefaults", Type.EmptyTypes),
                        prefix: nameof(BlockAlwaysInPracticePrefix));
                }
                PatchOptional(harmony,
                    AccessTools.Method(advisorLoopType, "RequestSelectModel", new[] { typeof(string) }),
                    prefix: nameof(BlockAlwaysInPracticePrefix));

                TryInstallFrameDumpTranspiler(harmony, stepMethod);

                // 9. Lifecycle exit hooks (ReturnToMainMenu, GoToTimeline, RunManager.CleanUp)
                PatchRequired(harmony,
                    AccessTools.Method(typeof(NGame), nameof(NGame.ReturnToMainMenu), Type.EmptyTypes),
                    prefix: nameof(MarkExitToMenuPrefix));
                PatchRequired(harmony,
                    AccessTools.Method(typeof(NGame), nameof(NGame.GoToTimeline), Type.EmptyTypes),
                    prefix: nameof(MarkExitToMenuPrefix));
                PatchRequired(harmony,
                    AccessTools.Method(typeof(RunManager), nameof(RunManager.CleanUp), new[] { typeof(bool) }),
                    postfix: nameof(AfterCleanUpPostfix));
                PatchRequired(harmony,
                    AccessTools.Method(typeof(NMainMenu), nameof(NMainMenu.RefreshButtons), Type.EmptyTypes),
                    prefix: nameof(RefreshMenuPrefix));

                _harmony = harmony;
                _installed = true;
                _isAvailable = true;
                _unavailableReason = "";
                GD.Print("[SpireReview] PracticeSandbox isolation patches installed.");
                return true;
            }
            catch (Exception ex)
            {
                try { harmony.UnpatchAll(PatchId); } catch { }
                _installed = true;
                _isAvailable = false;
                _unavailableReason = $"练习隔离层初始化失败，已自动禁用回档重打：{ex.Message}";
                GD.PushError("[SpireReview] " + _unavailableReason);
                return false;
            }
        }
    }

    public static void Uninstall()
    {
        lock (Gate)
        {
            if (_isIsolated)
                ExitSyncImmediate();
            _harmony?.UnpatchAll(PatchId);
            _harmony = null;
            _installed = false;
            _isAvailable = false;
        }
    }

    /// <summary>
    /// Checks whether launching a practice branch is allowed right now.
    /// Disallowed while an official run is active or saving; allowed on Main Menu or inside an active practice run.
    /// </summary>
    public static bool CanLaunch(out string reason)
    {
        if (!_isAvailable)
        {
            reason = _unavailableReason;
            return false;
        }
        lock (Gate)
        {
            if (_exitTask != null || _state is PracticeState.Preparing or PracticeState.Loading or PracticeState.FastForwarding or PracticeState.Exiting)
            {
                reason = "当前正在切换或退出练习分支，请稍候。";
                return false;
            }
        }
        if (!_isIsolated)
        {
            var run = RunManager.Instance;
            if (run?.DebugOnlyGetState() is not null)
            {
                reason = "当前正在进行正式对局（或结算界面），请先返回主菜单后再发起回档重打。";
                return false;
            }
            var saveTask = SaveManager.Instance?.CurrentRunSaveTask;
            if (saveTask is { IsCompleted: false })
            {
                reason = "正式存档正在写入中，请稍候再试。";
                return false;
            }
        }
        reason = "";
        return true;
    }

    /// <summary>
    /// Transitions Idle/Playing -> Preparing and issues a session CancellationToken.
    /// Does NOT turn on IsIsolated when starting from Idle.
    /// </summary>
    public static bool TryBeginPrepare(out string sessionId, out CancellationToken token, out string error)
    {
        sessionId = "";
        token = CancellationToken.None;
        if (!CanLaunch(out error))
            return false;

        lock (Gate)
        {
            _sessionCts?.Cancel();
            _sessionCts?.Dispose();
            _sessionCts = new CancellationTokenSource();
            token = _sessionCts.Token;
            sessionId = Guid.NewGuid().ToString("N")[..12];
            _sessionId = sessionId;
            _state = _isIsolated ? PracticeState.Switching : PracticeState.Preparing;
            if (_state == PracticeState.Switching)
                _state = PracticeState.Preparing;
            return true;
        }
    }

    public static void CancelPrepare(string sessionId)
    {
        lock (Gate)
        {
            if (_sessionId != sessionId)
                return;
            if (_state == PracticeState.Preparing)
                _state = _isIsolated ? PracticeState.Playing : PracticeState.Idle;
        }
    }

    /// <summary>
    /// Transactionally activates full zero-contamination isolation (independent local store +
    /// deep-cloned ProgressState). Any failure during setup rolls back ProgressState and deletes
    /// the newly created temp directory so no half-initialized state can leak.
    /// </summary>
    public static void EnterIsolation(string sessionId)
    {
        lock (Gate)
        {
            if (!_isAvailable)
                throw new InvalidOperationException(_unavailableReason);
            if (_sessionId != sessionId)
                throw new OperationCanceledException("练习会话已被新请求替换。");
            if (_state != PracticeState.Preparing)
                throw new InvalidOperationException($"练习状态机异常（当前 {_state}），已取消启动。");

            bool wasAlreadyIsolated = _isIsolated;
            if (!wasAlreadyIsolated)
            {
                if (RunManager.Instance?.DebugOnlyGetState() is not null)
                    throw new InvalidOperationException("检测到正式对局已启动，已中止回档以保护正式存档。");
                if (SaveManager.Instance?.CurrentRunSaveTask is { IsCompleted: false })
                    throw new InvalidOperationException("检测到正式存档正在写入，已中止回档以保护正式存档。");
            }

            // When switching/restarting inside an active practice session, verify ownership of
            // the live RunState BEFORE touching store/progress or cleaning up.
            var liveRun = RunManager.Instance?.DebugOnlyGetState();
            if (wasAlreadyIsolated && liveRun is not null && !ReferenceEquals(liveRun, _ownedRunState))
                throw new InvalidOperationException("检测到未拥有的活跃对局，已中止切换以保护正式存档。");

            var sm = SaveManager.Instance ?? throw new InvalidOperationException("SaveManager.Instance 为空。");
            ProgressState? priorProgress = wasAlreadyIsolated ? _savedOriginalProgress : sm.Progress;
            PracticeSaveStore? newStore = null;

            try
            {
                var clonedProgress = DeepCloneProgress(priorProgress ?? sm.Progress);
                var sessionDir = Path.Combine(PracticeSaveStore.GetPracticeBaseDirectory(), sessionId);
                newStore = new PracticeSaveStore(sessionDir);
                var migration = new MigrationManager(newStore);
                var runSaveManager = new RunSaveManager(newStore, migration, sm, forceSynchronous: true);

                // Commit atomically after all fallible constructions succeeded; preserve _ownedRunState
                // so the caller can safely CleanUp the previous practice RunState right before creating the new one.
                if (!wasAlreadyIsolated)
                {
                    Audit.Reset();
                    _savedOriginalProgress = priorProgress;
                    _ownedRunState = null;
                }
                else
                {
                    _practiceStore?.DeleteSessionDirectory();
                }

                sm.Progress = clonedProgress;
                _practiceStore = newStore;
                _practiceMigration = migration;
                _practiceRunSaveManager = runSaveManager;
                _exitingToMenuOrTimeline = false;
                _allowLiveAdvisor = false;
                _isIsolated = true;
                _state = PracticeState.Loading;
                SetAdvisorSettingsModelButtonsLocked(true);
            }
            catch
            {
                newStore?.DeleteSessionDirectory();
                if (!wasAlreadyIsolated && priorProgress is not null)
                {
                    try { sm.Progress = priorProgress; } catch { }
                    _savedOriginalProgress = null;
                    _isIsolated = false;
                    _state = PracticeState.Idle;
                }
                throw;
            }
        }
    }

    public static void RegisterOwnedRunState(string sessionId, RunState runState)
    {
        lock (Gate)
        {
            if (!_isIsolated || _sessionId != sessionId)
                throw new OperationCanceledException("练习会话已失效，拒绝注册 RunState。");
            _ownedRunState = runState;
        }
    }

    public static bool OwnsCurrentRunState(string? expectedSessionId = null)
    {
        var current = RunManager.Instance?.DebugOnlyGetState();
        if (current is null)
            return false;
        lock (Gate)
        {
            if (!_isIsolated)
                return false;
            if (!string.IsNullOrEmpty(expectedSessionId) && _sessionId != expectedSessionId)
                return false;
            return ReferenceEquals(current, _ownedRunState);
        }
    }

    public static bool IsCurrentSession(string sessionId)
    {
        lock (Gate)
            return !string.IsNullOrEmpty(sessionId) && _sessionId == sessionId;
    }

    /// <summary>
    /// Writes the immutable original checkpoint copy into the isolated practice store as the SL baseline.
    /// Verifies that the file actually exists on disk after writing.
    /// </summary>
    public static void SeedPracticeBaselineSave(SerializableRun checkpointSave)
    {
        RunSaveManager manager;
        PracticeSaveStore store;
        lock (Gate)
        {
            if (!_isIsolated || _practiceRunSaveManager is null || _practiceStore is null)
                throw new InvalidOperationException("练习沙箱未激活，无法写入练习 SL 基点。");
            manager = _practiceRunSaveManager;
            store = _practiceStore;
        }
        manager.SaveRun(checkpointSave, isMultiplayer: false).GetAwaiter().GetResult();
        if (!manager.HasRunSave)
            throw new IOException($"练习 SL 基点写入校验失败：{store.RootDirectory}");
    }

    public static void SetState(string sessionId, PracticeState next)
    {
        lock (Gate)
        {
            if (_sessionId == sessionId && _state != PracticeState.Exiting)
                _state = next;
        }
    }

    public static Task ExitAsync(string? reason = null, string? expectedSessionId = null)
    {
        TaskCompletionSource completion;
        RunState? ownedState;
        lock (Gate)
        {
            if (!string.IsNullOrEmpty(expectedSessionId) && _sessionId != expectedSessionId)
                return Task.CompletedTask;
            if (!_isIsolated)
            {
                if (_state == PracticeState.Preparing)
                    _state = PracticeState.Idle;
                return Task.CompletedTask;
            }
            if (_exitTask != null)
                return _exitTask;
            // Publish before cancellation or CleanUp. Both can re-enter ExitAsync.
            completion = new(TaskCreationOptions.RunContinuationsAsynchronously);
            _exitTask = completion.Task;
            _state = PracticeState.Exiting;
            _allowLiveAdvisor = false;
            _exitingToMenuOrTimeline = false;
            ownedState = _ownedRunState;
        }
        _ = CompleteExitAsync(completion, ownedState, reason);
        return completion.Task;
    }

    private static async Task CompleteExitAsync(TaskCompletionSource completion, RunState? ownedState, string? reason)
    {
        try
        {
            _sessionCts?.Cancel();
            await ReleaseIsolationAsync(ownedState, reason);
        }
        catch (Exception ex)
        {
            GD.PushError("[SpireReview] 结束练习失败：" + ex);
            if (_isIsolated)
            {
                lock (Gate) { _state = PracticeState.Playing; }
                Exited?.Invoke("error:退出练习失败，已保持隔离保护正式存档，请重启游戏。");
            }
        }
        finally
        {
            lock (Gate)
                if (ReferenceEquals(_exitTask, completion.Task))
                    _exitTask = null;
            completion.TrySetResult();
        }
    }

    private static async Task DrainSavesAsync()
    {
        // A subsequent save can replace CurrentRunSaveTask during the await.
        while (SaveManager.Instance?.CurrentRunSaveTask is { IsCompleted: false } pending)
        {
            try { await pending; }
            catch (Exception ex) { GD.PushWarning("[SpireReview] 练习存档写入失败：" + ex.Message); }
        }
    }

    private static async Task ReleaseIsolationAsync(RunState? ownedState, string? reason)
    {
        await DrainSavesAsync();

        // Never release isolation while our owned practice RunState is still alive; and NEVER
        // call CleanUp on an unowned (official) RunState!
        var activeRun = RunManager.Instance;
        var liveState = activeRun?.DebugOnlyGetState();
        if (liveState is not null)
        {
            if (ownedState is not null && ReferenceEquals(liveState, ownedState))
            {
                try
                {
                    activeRun!.CleanUp(graceful: false);
                }
                catch (Exception ex)
                {
                    GD.PushError("[SpireReview] 强制清理练习 RunState 失败，保持隔离保护正式存档：" + ex.Message);
                }
                if (activeRun!.DebugOnlyGetState() is not null)
                {
                    lock (Gate) { _state = PracticeState.Playing; }
                    Exited?.Invoke("error:无法安全销毁练习对局，已保持隔离保护正式存档，请重启游戏。");
                    return;
                }
            }
            else
            {
                // Ownership mismatch: refuse to touch unknown RunState and keep isolation intact.
                GD.PushError("[SpireReview] ExitAsync 检测到 RunState 所有权不匹配，拒绝清理并保持隔离。");
                lock (Gate) { _state = PracticeState.Playing; }
                Exited?.Invoke("error:检测到对局状态所有权不匹配，已拒绝清理并保持隔离，请重启游戏。");
                return;
            }
        }

        // CleanUp may itself have started a save.
        await DrainSavesAsync();
        if (RunManager.Instance?.DebugOnlyGetState() is not null || SaveManager.Instance is not { } sm ||
            _savedOriginalProgress is not { } original)
            throw new InvalidOperationException("无法确认正式进度或练习对局仍在运行。");
        sm.Progress = original;

        PracticeSaveStore? storeToDelete;
        string summary;
        lock (Gate)
        {
            _savedOriginalProgress = null;
            _ownedRunState = null;
            storeToDelete = _practiceStore;
            _practiceStore = null;
            _practiceMigration = null;
            _practiceRunSaveManager = null;
            _isIsolated = false;
            _state = PracticeState.Idle;
            _sessionId = "";
            _pendingMenuExitReason = null;
            summary = Audit.FormatSummary();
        }

        storeToDelete?.DeleteSessionDirectory();
        SetAdvisorSettingsModelButtonsLocked(false);
        // A mounted menu was held before it could cache any practice save.
        if (_waitingMenu is { } waiting)
        {
            _waitingMenu = null;
            if (GodotObject.IsInstanceValid(waiting.menu))
            {
                waiting.menu.ProcessMode = waiting.mode;
                if (waiting.menu.IsInsideTree())
                    waiting.menu.RefreshButtons();
            }
        }
        GD.Print($"[SpireReview] PracticeSandbox exited ({reason ?? "normal"}). Audit: {summary}");
        Exited?.Invoke(reason ?? "");
    }

    private static bool RefreshMenuPrefix(NMainMenu __instance)
    {
        if (!_isIsolated) return true;
        if (_waitingMenu?.menu != __instance)
            _waitingMenu = (__instance, __instance.ProcessMode);
        __instance.ProcessMode = Node.ProcessModeEnum.Disabled;
        return false;
    }

    private static void ExitSyncImmediate()
    {
        var progressToRestore = _savedOriginalProgress;
        _savedOriginalProgress = null;
        _ownedRunState = null;
        var storeToDelete = _practiceStore;
        _practiceStore = null;
        _practiceMigration = null;
        _practiceRunSaveManager = null;
        _allowLiveAdvisor = false;
        _isIsolated = false;
        _state = PracticeState.Idle;
        _sessionId = "";
        _pendingMenuExitReason = null;
        if (progressToRestore is not null)
        {
            try { SaveManager.Instance.Progress = progressToRestore; } catch { }
        }
        storeToDelete?.DeleteSessionDirectory();
    }

    public static ProgressState DeepCloneProgress(ProgressState source)
    {
        var dto = source.ToSerializable();
        var typeInfo = JsonSerializationUtility.GetTypeInfo<SerializableProgress>();
        var bytes = JsonSerializer.SerializeToUtf8Bytes(dto, typeInfo);
        var clonedDto = JsonSerializer.Deserialize(bytes, typeInfo)
            ?? throw new InvalidDataException("无法深拷贝 SerializableProgress。");
        return ProgressState.FromSerializable(clonedDto, new DeserializationContext());
    }

    private static void PatchRequired(Harmony harmony, MethodBase? target, string? prefix = null, string? postfix = null)
    {
        if (target is null)
            throw new MissingMethodException($"找不到必需隔离目标方法（prefix={prefix}, postfix={postfix}）。");
        harmony.Patch(
            target,
            prefix: prefix is null ? null : new HarmonyMethod(typeof(PracticeSandbox), prefix),
            postfix: postfix is null ? null : new HarmonyMethod(typeof(PracticeSandbox), postfix));
    }

    private static void PatchOptional(Harmony harmony, MethodBase? target, string? prefix = null, string? postfix = null)
    {
        if (target is null)
            return;
        harmony.Patch(
            target,
            prefix: prefix is null ? null : new HarmonyMethod(typeof(PracticeSandbox), prefix),
            postfix: postfix is null ? null : new HarmonyMethod(typeof(PracticeSandbox), postfix));
    }

    // ---- Harmony Patches ----

    private static bool RouteSaveRunRoomPrefix(RunSaveManager __instance, AbstractRoom? preFinishedRoom, ref Task __result)
    {
        if (!_isIsolated)
            return true;
        var isolated = _practiceRunSaveManager;
        if (isolated is null || ReferenceEquals(__instance, isolated))
            return true;
        Interlocked.Increment(ref Audit.RedirectedRunSaves);
        __result = isolated.SaveRun(preFinishedRoom);
        return false;
    }

    private static bool RouteSaveRunDtoPrefix(RunSaveManager __instance, SerializableRun save, bool isMultiplayer, ref Task __result)
    {
        if (!_isIsolated)
            return true;
        var isolated = _practiceRunSaveManager;
        if (isolated is null || ReferenceEquals(__instance, isolated))
            return true;
        Interlocked.Increment(ref Audit.RedirectedRunSaves);
        __result = isolated.SaveRun(save, isMultiplayer: false);
        return false;
    }

    private static bool RouteLoadRunSavePrefix(RunSaveManager __instance, ref ReadSaveResult<SerializableRun> __result)
    {
        if (!_isIsolated)
            return true;
        var isolated = _practiceRunSaveManager;
        if (isolated is null || ReferenceEquals(__instance, isolated))
            return true;
        Interlocked.Increment(ref Audit.RedirectedRunLoads);
        __result = isolated.LoadRunSave();
        return false;
    }

    private static bool RouteDeleteCurrentRunPrefix(RunSaveManager __instance)
    {
        if (!_isIsolated)
            return true;
        var isolated = _practiceRunSaveManager;
        if (isolated is null || ReferenceEquals(__instance, isolated))
            return true;
        Interlocked.Increment(ref Audit.RedirectedRunDeletes);
        isolated.DeleteCurrentRun();
        return false;
    }

    private static bool RouteHasRunSavePrefix(RunSaveManager __instance, ref bool __result)
    {
        if (!_isIsolated)
            return true;
        var isolated = _practiceRunSaveManager;
        if (isolated is null || ReferenceEquals(__instance, isolated))
            return true;
        __result = isolated.HasRunSave;
        return false;
    }

    private static bool BlockCloudBatchPrefix()
    {
        if (!_isIsolated)
            return true;
        Interlocked.Increment(ref Audit.BlockedCloudBatch);
        return false;
    }

    private static bool BlockProgressSavePrefix()
    {
        if (!_isIsolated)
            return true;
        Interlocked.Increment(ref Audit.BlockedProgressSave);
        return false;
    }

    private static bool BlockRunHistoryPrefix()
    {
        if (!_isIsolated)
            return true;
        Interlocked.Increment(ref Audit.BlockedRunHistory);
        return false;
    }

    private static bool BlockAchievementPrefix()
    {
        if (!_isIsolated)
            return true;
        Interlocked.Increment(ref Audit.BlockedAchievement);
        return false;
    }

    private static bool BlockSteamStatsPrefix()
    {
        if (!_isIsolated)
            return true;
        Interlocked.Increment(ref Audit.BlockedSteamStats);
        return false;
    }

    private static bool BlockShouldUploadMetricsPrefix(ref bool __result)
    {
        if (!_isIsolated)
            return true;
        Interlocked.Increment(ref Audit.BlockedMetrics);
        __result = false;
        return false;
    }

    private static bool BlockMetricsVoidPrefix()
    {
        if (!_isIsolated)
            return true;
        Interlocked.Increment(ref Audit.BlockedMetrics);
        return false;
    }

    private static void DisableCombatReplayWriterPostfix(RunManager __instance, RunState __result)
    {
        if (_isIsolated)
        {
            __instance.CombatReplayWriter.IsEnabled = false;
            // Freeze live Advisor on every RunManager.Launch (including mid-practice SL) until
            // context is re-established for the new RunState / episode.
            _allowLiveAdvisor = false;
            // Keep RunState ownership up to date across mid-practice SL reloads.
            if (__result is not null)
            {
                lock (Gate)
                {
                    if (_isIsolated)
                        _ownedRunState = __result;
                }
                PracticeBranch.RestoreLoadedRelics(__result);
                PracticeRunLaunched?.Invoke(__result);
            }
        }
    }

    private static void TryInstallFrameDumpTranspiler(Harmony harmony, MethodInfo stepMethod)
    {
        _frameDumpTranspilerVerified = false;
        _frameDumpTranspilerError = "帧写入 Transpiler 尚未验证。";
        try
        {
            var transpiler = AccessTools.Method(typeof(PracticeSandbox), nameof(SuppressAdvisorFrameDumpTranspiler))
                ?? throw new MissingMemberException("找不到 SuppressAdvisorFrameDumpTranspiler。");
            harmony.Patch(stepMethod, transpiler: new HarmonyMethod(transpiler));
            if (_frameDumpTranspilerVerified)
            {
                _frameDumpTranspilerError = "";
                GD.Print("[SpireReview] AdvisorLoop.Step frame-dump Transpiler verified and installed.");
            }
            else
            {
                _frameDumpTranspilerError = "帧写入 Transpiler 未能通过 IL 结构校验，练习实时推理已降级关闭。";
                GD.PushWarning("[SpireReview] " + _frameDumpTranspilerError);
            }
        }
        catch (Exception ex)
        {
            _frameDumpTranspilerVerified = false;
            _frameDumpTranspilerError = $"帧写入 Transpiler 安装失败，练习实时推理已降级关闭：{ex.Message}";
            GD.PushWarning("[SpireReview] " + _frameDumpTranspilerError);
        }
    }

    public static bool AllowAdvisorFrameDump(bool configuredEnabled)
    {
        if (_isIsolated)
        {
            Interlocked.Increment(ref Audit.BlockedFrameDump);
            return false;
        }
        return configuredEnabled;
    }

    private static IEnumerable<CodeInstruction> SuppressAdvisorFrameDumpTranspiler(IEnumerable<CodeInstruction> instructions)
    {
        // P2-5: Reset verification flag on every transpiler invocation so Harmony re-patching
        // can never inherit a stale verified=true state.
        _frameDumpTranspilerVerified = false;
        var list = instructions.ToList();
        var matches = new List<int>();
        for (var i = 0; i < list.Count; i++)
        {
            var ins = list[i];
            if ((ins.opcode == OpCodes.Callvirt || ins.opcode == OpCodes.Call) &&
                ins.operand is MethodInfo mi &&
                mi.Name == "get_DumpFrames" &&
                mi.DeclaringType?.FullName == "SpireAdvisor.Config")
            {
                matches.Add(i);
            }
        }

        if (matches.Count != 1)
        {
            GD.PushWarning($"[SpireReview] SuppressAdvisorFrameDumpTranspiler: 期望 1 处 get_DumpFrames，实际 {matches.Count} 处。");
            return list;
        }

        var idx = matches[0];
        if (idx + 1 >= list.Count)
            return list;

        var br = list[idx + 1];
        if ((br.opcode != OpCodes.Brfalse && br.opcode != OpCodes.Brfalse_S) || br.operand is not System.Reflection.Emit.Label endLabel)
        {
            GD.PushWarning($"[SpireReview] SuppressAdvisorFrameDumpTranspiler: get_DumpFrames 后未紧邻 brfalse（实际 {br.opcode}）。");
            return list;
        }

        var endIdx = list.FindIndex(idx + 2, ci => ci.labels.Contains(endLabel));
        if (endIdx <= idx + 2)
        {
            GD.PushWarning("[SpireReview] SuppressAdvisorFrameDumpTranspiler: 未找到 brfalse 对应的跳转目标标签。");
            return list;
        }

        var hasFramesLiteral = false;
        var hasCreateDir = false;
        var hasWriteAllBytes = false;
        var hasClientPost = false;
        for (var j = idx + 2; j < endIdx; j++)
        {
            var ins = list[j];
            if (ins.opcode == OpCodes.Ldstr && ins.operand is string s && s == "frames")
                hasFramesLiteral = true;
            if ((ins.opcode == OpCodes.Call || ins.opcode == OpCodes.Callvirt) && ins.operand is MethodInfo mi)
            {
                if (mi.DeclaringType == typeof(Directory) && mi.Name == nameof(Directory.CreateDirectory))
                    hasCreateDir = true;
                else if (mi.DeclaringType == typeof(File) && mi.Name == nameof(File.WriteAllBytes))
                    hasWriteAllBytes = true;
                else if (mi.DeclaringType == typeof(AdvisorClient) && mi.Name == nameof(AdvisorClient.Post))
                    hasClientPost = true;
            }
        }

        if (!hasFramesLiteral || !hasCreateDir || !hasWriteAllBytes || hasClientPost)
        {
            GD.PushWarning(
                $"[SpireReview] SuppressAdvisorFrameDumpTranspiler: IL 块校验失败 " +
                $"(frames={hasFramesLiteral}, createDir={hasCreateDir}, writeAllBytes={hasWriteAllBytes}, postInBlock={hasClientPost})。");
            return list;
        }

        var filterMethod = AccessTools.Method(typeof(PracticeSandbox), nameof(AllowAdvisorFrameDump))
            ?? throw new MissingMemberException("找不到 AllowAdvisorFrameDump。");
        list.Insert(idx + 1, new CodeInstruction(OpCodes.Call, filterMethod));
        _frameDumpTranspilerVerified = true;
        return list;
    }

    private static bool BlockAlwaysInPracticePrefix() => !_isIsolated;

    private static bool GateAdvisorLoopStepPrefix(object __instance)
    {
        if (__instance is not null)
            Volatile.Write(ref _advisorLoopInstance, __instance);
        return !_isIsolated || (_allowLiveAdvisor && _frameDumpTranspilerVerified);
    }

    private static bool GateAdvisorWhenFrozenPrefix() =>
        !_isIsolated || (_allowLiveAdvisor && _frameDumpTranspilerVerified);

    private static bool GateAdvisorPlayingPrefix() =>
        !_isIsolated || (
            _allowLiveAdvisor &&
            _frameDumpTranspilerVerified &&
            State == PracticeState.Playing &&
            PracticeAdvisorController.State == AdvisorHandoffState.Live);

    private static bool GateAutoPlayTickPrefix()
    {
        if (!_isIsolated)
            return true;
        if (!_allowLiveAdvisor ||
            !_frameDumpTranspilerVerified ||
            State != PracticeState.Playing ||
            PracticeAdvisorController.State != AdvisorHandoffState.Live)
            return false;
        var run = RunManager.Instance;
        if (run is null || run.HasRunEnded || run.DebugOnlyGetState() is null)
            return false;
        if (MegaCrit.Sts2.Core.Nodes.Screens.Overlays.NOverlayStack.Instance?.Peek() is MegaCrit.Sts2.Core.Nodes.Screens.GameOverScreen.NGameOverScreen)
            return false;
        return true;
    }

    private static void AfterSettingsSetModelStatePostfix(object __instance)
    {
        if (_isIsolated && __instance is not null)
            SetSettingsModelButtonsLocked(__instance, true);
    }

    private static void SetAdvisorSettingsModelButtonsLocked(bool locked)
    {
        try
        {
            var loop = Volatile.Read(ref _advisorLoopInstance);
            var settings = loop is not null ? _loopSettingsField?.GetValue(loop) : null;
            if (settings is not null)
                Callable.From(() => SetSettingsModelButtonsLocked(settings, locked)).CallDeferred();
        }
        catch { }
    }

    private static void SetSettingsModelButtonsLocked(object settingsPanel, bool locked)
    {
        try
        {
            if (_settingsModelBtnsField?.GetValue(settingsPanel) is not System.Collections.IEnumerable btns)
                return;
            foreach (var item in btns)
            {
                if (item is Button btn && GodotObject.IsInstanceValid(btn))
                    btn.Disabled = locked;
            }
        }
        catch { }
    }

    private static bool BlockAutoPlayTaskPrefix(ref Task __result)
    {
        if (!_isIsolated)
            return true;
        __result = Task.CompletedTask;
        return false;
    }

    private static bool BlockAutoPlayBoolTaskPrefix(ref Task<bool> __result)
    {
        if (!_isIsolated)
            return true;
        __result = Task.FromResult(false);
        return false;
    }

    private static void AfterAdvisorPollReplyPostfix(object __instance)
    {
        if (_isIsolated && _allowLiveAdvisor && _frameDumpTranspilerVerified && __instance is not null)
            AdvisorPollReplyObserver?.Invoke(__instance);
    }

    private static bool GateAdvisorAssistPrefix(ref bool __result)
    {
        if (!_isIsolated || (_allowLiveAdvisor && _frameDumpTranspilerVerified))
            return true;
        __result = false;
        return false;
    }

    private static bool GateAdvisorPostPrefix(Request __0)
    {
        if (!_isIsolated)
            return true;
        var op = __0?.Header is not null ? (string?)__0.Header["op"] : null;
        if (string.Equals(op, "ping", StringComparison.OrdinalIgnoreCase) ||
            string.Equals(op, "health", StringComparison.OrdinalIgnoreCase) ||
            string.Equals(op, "list_models", StringComparison.OrdinalIgnoreCase))
            return true;

        if (_allowLiveAdvisor && _frameDumpTranspilerVerified && __0 is not null)
        {
            var interceptor = AdvisorPostInterceptor;
            if (interceptor is not null)
                return interceptor(__0);
        }

        Interlocked.Increment(ref Audit.BlockedAdvisorPost);
        return false;
    }

    private static bool GateAdvisorControlPostPrefix(Request __0)
    {
        if (!_isIsolated)
            return true;
        var op = __0?.Header is not null ? (string?)__0.Header["op"] : null;
        if (string.Equals(op, "list_models", StringComparison.OrdinalIgnoreCase) ||
            string.Equals(op, "ping", StringComparison.OrdinalIgnoreCase) ||
            string.Equals(op, "health", StringComparison.OrdinalIgnoreCase))
            return true;
        // Block select_model / reload from Advisor Settings panel during practice isolation.
        Interlocked.Increment(ref Audit.BlockedAdvisorPost);
        return false;
    }

    public static void SetPendingMenuExitReason(string reason)
    {
        lock (Gate)
        {
            if (_isIsolated) _pendingMenuExitReason = reason;
        }
    }

    private static void MarkExitToMenuPrefix()
    {
        lock (Gate)
        {
            if (_isIsolated)
                _exitingToMenuOrTimeline = true;
        }
    }

    private static void AfterCleanUpPostfix()
    {
        bool shouldExit;
        string reason, session;
        lock (Gate)
        {
            session = _sessionId;
            shouldExit = _isIsolated && _exitingToMenuOrTimeline;
            reason = _pendingMenuExitReason ?? "returned_to_menu_or_timeline";
            if (shouldExit)
            {
                _exitingToMenuOrTimeline = false;
                _pendingMenuExitReason = null;
            }
        }
        if (shouldExit)
            _ = ExitAsync(reason, session);
    }
}
