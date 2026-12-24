using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Threading;
using System.Threading.Tasks;
using Godot;
using HarmonyLib;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Commands;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Merchant;
using MegaCrit.Sts2.Core.Entities.Multiplayer;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Entities.Relics;
using MegaCrit.Sts2.Core.GameActions;
using MegaCrit.Sts2.Core.GameActions.Multiplayer;
using MegaCrit.Sts2.Core.Map;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Multiplayer;
using MegaCrit.Sts2.Core.Multiplayer.Game;
using MegaCrit.Sts2.Core.Nodes;
using MegaCrit.Sts2.Core.Nodes.Audio;
using MegaCrit.Sts2.Core.Nodes.CommonUi;
using MegaCrit.Sts2.Core.Nodes.Rewards;
using MegaCrit.Sts2.Core.Nodes.Rooms;
using MegaCrit.Sts2.Core.Nodes.Screens;
using MegaCrit.Sts2.Core.Nodes.Screens.CardSelection;
using MegaCrit.Sts2.Core.Nodes.Screens.Map;
using MegaCrit.Sts2.Core.Nodes.Screens.Overlays;
using MegaCrit.Sts2.Core.Nodes.TreasureRooms;
using MegaCrit.Sts2.Core.Rewards;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Saves;

namespace SpireReviewInGame;

internal sealed class PracticeLaunchSpec
{
    public int Schema { get; set; }
    public bool Ok { get; set; }
    public string Error { get; set; } = "";
    public string Kind { get; set; } = "room";
    public string Character { get; set; } = "";
    [JsonIgnore] public string RunPath { get; set; } = "";
    public string AdvisorSession { get; set; } = "";
    public long AdvisorSerial { get; set; }
    public string RunHash { get; set; } = "";
    public string CheckpointPath { get; set; } = "";
    public string CheckpointHash { get; set; } = "";
    public List<PracticeMeltedSlot> DisabledMelted { get; set; } = new();
    public int Floor { get; set; }
    public int Act { get; set; }
    public bool PostRoom { get; set; }
    public bool OpenMap { get; set; }
    public bool OpenShopInventory { get; set; }
    public string Label { get; set; } = "";
    public List<PracticeRoomStep> RoomPrefixSteps { get; set; } = new();
    public List<PracticeRoomStep> EventPrefixSteps { get; set; } = new();
    public PracticeCombatSpec? Combat { get; set; }
    public PracticeExpectedState? ExpectedState { get; set; }
}

internal sealed class PracticeMeltedSlot
{
    public int Pos { get; set; }
    public string Id { get; set; } = "";
}

internal sealed class PracticeRoomStep
{
    public PracticeExpectedState? RestEntry { get; set; }
    public string Kind { get; set; } = "";
    public string Label { get; set; } = "";
    public int Index { get; set; } = -1;
    public string RewardId { get; set; } = "";
    public int? Price { get; set; }
    public string EventId { get; set; } = "";
    public string? EventRelicId { get; set; }
    public string? HistoryKey { get; set; }
    public int Amount { get; set; }
    public bool Rerolled { get; set; }
    public List<PracticeCardSpec> Cards { get; set; } = new();
    public string SubLabel { get; set; } = "";
    public int SubUpgrade { get; set; } = -1;
    public string Alternative { get; set; } = "";
    public bool Skip { get; set; }

    public PracticeCardPick? RoomCardPick()
    {
        if (Cards.Count > 0)
        {
            if (Cards.Any(c => string.IsNullOrEmpty(c.Id) || c.Upgrade < 0))
                throw new InvalidOperationException("选牌记录缺少卡牌或强化等级。");
            return new PracticeCardPick(Cards.Select(c => c.Id).ToArray(), Cards.Select(c => c.Upgrade).ToArray(),
                Array.Empty<int>(), StrictRoomMatch: true);
        }
        if (string.IsNullOrEmpty(SubLabel))
            return null;
        if (SubUpgrade < 0)
            throw new InvalidOperationException("选牌记录缺少强化等级。");
        return new PracticeCardPick(new[] { SubLabel }, new[] { SubUpgrade }, Array.Empty<int>(), StrictRoomMatch: true);
    }

    public void VerifyTreasure(IReadOnlyList<string> offered)
    {
        // A recorded skip must not masquerade as an empty chest or vice versa.
        bool matches = offered.Count switch
        {
            0 => !Skip && Label.Length == 0,
            1 => (Skip && Label.Length == 0) || offered[0] == Label,
            _ => false
        };
        if (!matches)
            throw new InvalidOperationException("宝箱中的遗物与实战不一致，无法继续。");
    }
}

internal sealed class PracticeCardSpec
{
    public string Id { get; set; } = "";
    public string CardId { get; set; } = "";
    public int Upgrade { get; set; } = -1;
}

internal sealed class PracticeEnemySpec
{
    public string Model { get; set; } = "";
    public int Hp { get; set; }
    public int MaxHp { get; set; }
    public int Block { get; set; }
}

internal sealed class PracticeCombatSpec
{
    public string AttemptId { get; set; } = "";
    public int TargetTurn { get; set; } = 1;
    public int TargetStepInTurn { get; set; }
    public int TargetSeq { get; set; }
    public string AdvisorSession { get; set; } = "";
    public long AdvisorSerial { get; set; }
    public string BoundaryKind { get; set; } = "TurnStart";
    public string AdvisorError { get; set; } = "";
    public string ChoiceBodySha { get; set; } = "";
    public bool ReplayBurst { get; set; }
    public string ReplayAnchorSession { get; set; } = "";
    public long ReplayAnchorSerial { get; set; }
    public List<PracticeCombatAction> PrefixActions { get; set; } = new();
}

internal sealed class PracticeCombatAction
{
    public long Seq { get; set; }
    public string Verb { get; set; } = "";
    public int Round { get; set; }
    public int Hp { get; set; }
    public int Block { get; set; }
    public int Energy { get; set; }
    public int PreEnergy { get; set; } = -1;
    public int PreBlock { get; set; } = -1;
    public JsonElement Data { get; set; }
}

internal sealed class PracticeCounterState
{
    public int Pos { get; set; } = -1;
    public string Id { get; set; } = "";
    public int Counter { get; set; } = -1;
    public string Status { get; set; } = "";
}

internal sealed class PracticeExpectedState
{
    public int Floor { get; set; }
    public int Act { get; set; }
    public bool InCombat { get; set; }
    public int? Round { get; set; }
    public int? Hp { get; set; }
    public int? MaxHp { get; set; }
    public int? Gold { get; set; }
    public int? Block { get; set; }
    public int? Energy { get; set; }
    public int? DeckCount { get; set; }
    public int? RelicCount { get; set; }
    public int? DrawCount { get; set; }
    public int? DiscardCount { get; set; }
    public int? ExhaustCount { get; set; }
    public List<string>? Potions { get; set; }
    public List<PracticeCardSpec>? Hand { get; set; }
    public List<PracticeEnemySpec>? Enemies { get; set; }
    public int? MapX { get; set; }
    public int? MapY { get; set; }
    public List<PracticeMapPoint>? MapChoices { get; set; }
    public List<string>? RestOptions { get; set; }
    public bool RestCanProceed { get; set; }
    public string RestBodySha { get; set; } = "";
    public string RelicDigest { get; set; } = "";
    public List<PracticeCounterState> CounterStates { get; set; } = new();
    public List<PracticeCardSpec>? Deck { get; set; }
    public List<string>? Relics { get; set; }

    public void VerifyMapChoices(IEnumerable<(int X, int Y)> travelable)
    {
        // Compare the actual map buttons, including boss exits and relic-granted paths.
        if (MapChoices is not { Count: > 0 } ||
            !travelable.Order().SequenceEqual(MapChoices.Select(p => (p.X, p.Y)).Order()))
            throw new InvalidOperationException("当前可选择的路线与实战不一致。");
    }

    public bool RestMenuMatches(IEnumerable<string> enabled, bool canProceed) =>
        RestOptions != null && RestCanProceed == canProceed &&
        enabled.Order(StringComparer.Ordinal).SequenceEqual(RestOptions.Order(StringComparer.Ordinal));

    public void VerifyRoomInventory(IEnumerable<(string Id, int Upgrade)> deck, IEnumerable<string> relics)
    {
        if (Deck == null || !deck.Order().SequenceEqual(Deck.Select(c => (c.Id, c.Upgrade)).Order()))
            throw new InvalidOperationException("接手前的牌组或强化等级与实战不一致。");
        if (Relics == null || !relics.Order(StringComparer.Ordinal).SequenceEqual(Relics.Order(StringComparer.Ordinal)))
            throw new InvalidOperationException("接手前的遗物与实战不一致。");
    }
}

internal sealed class PracticeMapPoint
{
    public int X { get; set; } = -1;
    public int Y { get; set; } = -1;
}

/// <summary>
/// Launches isolated practice branches from any recorded decision point (room entry, mid-room,
/// combat turn start, or mid-combat action/choice boundary) with zero official save contamination.
/// </summary>
internal static class PracticeBranch
{
    private static readonly JsonSerializerOptions JsonOptions = new() { PropertyNameCaseInsensitive = true };
    private static readonly FieldInfo? RewardsSetField = AccessTools.Field(typeof(NRewardsScreen), "_rewardsSet");
    private static readonly FieldInfo? CardRewardScreen = AccessTools.Field(typeof(CardReward), "_currentlyShownScreen");
    private static readonly MethodInfo? RewardButtonGetRewardMethod = AccessTools.Method(typeof(NRewardButton), "GetReward");
    private static readonly PropertyInfo? RelicStatusProp = AccessTools.Property(typeof(RelicModel), "Status");
    private static readonly FieldInfo? RelicStatusField = AccessTools.Field(typeof(RelicModel), "_status");

    private static PracticeLaunchSpec? _lastSpec;
    private static Action? _closeOverlay;
    private static CanvasLayer? _hudBanner;
    private static Label? _hudBannerInfoLabel;
    private static int _hudBannerFloor;
    private static string _hudBannerLabel = "";
    private static CanvasLayer? _ffOverlay;
    private static Label? _ffOverlayLabel;
    private static CanvasLayer? _errorDialog;
    private static volatile bool _isLaunching;
    private static bool _isFastForwarding;
    private static double _savedTimeScale = 1.0;
    private static bool _savedBusMuted;
    private static bool _audioMutedByUs;
    private static bool _exitingHookWired;

    public static bool IsFastForwarding => _isFastForwarding;
    public static bool IsLaunching => _isLaunching;

    public static void EnsureWired()
    {
        if (_exitingHookWired)
            return;
        _exitingHookWired = true;
        PracticeSandbox.Exited += OnSandboxExited;
        PracticeAdvisorController.Initialize();
        PracticeAdvisorController.StatusChanged += OnAdvisorStatusChanged;
    }

    private static void OnAdvisorStatusChanged(string status)
    {
        Callable.From(() =>
        {
            if (_hudBannerInfoLabel is not null && GodotObject.IsInstanceValid(_hudBannerInfoLabel))
                _hudBannerInfoLabel.Text = FormatBannerText(_hudBannerFloor, _hudBannerLabel, status);
        }).CallDeferred();
    }

    private static string FormatBannerText(int floor, string label, string advisorStatus) =>
        $"练习分支 · 第 {floor} 层（{label}）· {advisorStatus} · 独立临时存档";

    private static void OnSandboxExited(string reason)
    {
        // The close callback owns the review location for this practice only.
        if (!PracticeSandbox.IsIsolated)
            _closeOverlay = null;
        Callable.From(() =>
        {
            EndFastForwardUi();
            RemoveLayer(ref _hudBanner);
            if (!string.IsNullOrEmpty(reason))
            {
                if (reason.StartsWith("error:", StringComparison.Ordinal))
                {
                    var detail = reason["error:".Length..];
                    ShowErrorDialog(_lastSpec?.Label ?? "", detail);
                }
                else
                {
                    ShowToast("已退出练习分支，正式存档与历史战绩未受影响", new Color(0.55f, 0.90f, 0.62f));
                }
            }
        }).CallDeferred();
    }

    /// <summary>
    /// Asynchronously fetches a PracticeLaunchSpec via bridge.py and launches the practice run.
    /// Safe to call from Godot UI button handlers.
    /// </summary>
    public static async Task<(bool Ok, string Message)> StartFromBridgeAsync(
        string pythonPath,
        string bridgePath,
        string runPath,
        string kind,
        int floor,
        bool postRoom = false,
        bool openShop = false,
        int turn = 1,
        int step = 0,
        int targetSeq = 0,
        string attemptId = "",
        string advisorSession = "",
        long advisorSerial = 0,
        string reviewSource = "",
        string reviewCategory = "",
        string label = "",
        Action? closeReviewOverlay = null,
        Action<string>? onStatus = null)
    {
        EnsureWired();
        PracticeAdvisorController.ConfigureBridge(pythonPath, bridgePath);
        if (!PracticeSandbox.TryBeginPrepare(out var sessionId, out var token, out var gateError))
            return (false, gateError);

        onStatus?.Invoke("正在定位回档起点…");
        PracticeLaunchSpec? spec;
        try
        {
            spec = await FetchSpecAsync(
                pythonPath, bridgePath, runPath, kind, floor, postRoom, openShop, turn, step, targetSeq, attemptId,
                advisorSession, advisorSerial, reviewSource, reviewCategory, label, token);
        }
        catch (OperationCanceledException)
        {
            PracticeSandbox.CancelPrepare(sessionId);
            return (false, "已取消回档重打。");
        }
        catch (Exception ex)
        {
            PracticeSandbox.CancelPrepare(sessionId);
            return (false, "定位回档起点失败：" + ex.Message);
        }

        if (spec is null || !spec.Ok)
        {
            PracticeSandbox.CancelPrepare(sessionId);
            return (false, spec?.Error is { Length: > 0 } err ? err : "无法生成回档启动清单。");
        }

        spec.RunPath = runPath;
        // Re-verify launch gate after async bridge call before entering sandbox isolation.
        if (!PracticeSandbox.IsIsolated)
        {
            var run = RunManager.Instance;
            if (run?.DebugOnlyGetState() is not null || SaveManager.Instance?.CurrentRunSaveTask is { IsCompleted: false })
            {
                PracticeSandbox.CancelPrepare(sessionId);
                return (false, "当前已进入正式对局或存档正在写入，已取消回档启动。");
            }
        }

        return await LaunchWithSpecAsync(sessionId, spec, closeReviewOverlay, token);
    }

    public static async void RestartLastTarget()
    {
        var spec = _lastSpec;
        if (spec is null || !PracticeSandbox.IsIsolated)
            return;
        if (!PracticeSandbox.TryBeginPrepare(out var sessionId, out var token, out _))
            return;
        await LaunchWithSpecAsync(sessionId, spec, _closeOverlay, token);
    }

    public static async void ExitToMainMenu()
    {
        if (!PracticeSandbox.IsIsolated)
            return;
        var session = PracticeSandbox.SessionId;
        PracticeAdvisorController.ResetAndFreeze("exit_to_main_menu");
        try
        {
            var game = NGame.Instance;
            if (game is not null && GodotObject.IsInstanceValid(game))
            {
                PracticeSandbox.SetPendingMenuExitReason("manual_exit");
                await game.ReturnToMainMenu();
            }
        }
        catch (Exception ex)
        {
            GD.PushWarning("[SpireReview] ReturnToMainMenu failed during practice exit: " + ex.Message);
        }
        await PracticeSandbox.ExitAsync("manual_exit", session);
    }

    private static async Task<(bool Ok, string Message)> LaunchWithSpecAsync(
        string sessionId,
        PracticeLaunchSpec spec,
        Action? closeReviewOverlay,
        CancellationToken token)
    {
        if (!File.Exists(spec.CheckpointPath))
        {
            PracticeSandbox.CancelPrepare(sessionId);
            return (false, $"找不到房间存档文件：{spec.CheckpointPath}");
        }

        bool isolationAcquired = false;
        _isLaunching = true;
        try
        {
            var rawBytes = await File.ReadAllBytesAsync(spec.CheckpointPath, token);
            if (!string.IsNullOrEmpty(spec.CheckpointHash))
            {
                var actualHash = Convert.ToHexString(SHA256.HashData(rawBytes)).ToLowerInvariant();
                if (!actualHash.StartsWith(spec.CheckpointHash, StringComparison.OrdinalIgnoreCase))
                    throw new InvalidDataException($"房间存档校验和不一致（预期 {spec.CheckpointHash[..Math.Min(12, spec.CheckpointHash.Length)]}，实际 {actualHash[..12]}）。");
            }
            var save = JsonSerializer.Deserialize(rawBytes, JsonSerializationUtility.GetTypeInfo<SerializableRun>())
                ?? throw new InvalidDataException("房间存档反序列化失败。");

            NormalizeSingleplayerNetId(save);

            // Transactionally enter zero-contamination sandbox isolation BEFORE RunManager touches SaveManager.
            // Any failure BEFORE this point never calls ReturnToMainMenu or CleanUp (protects official runs).
            PracticeSandbox.EnterIsolation(sessionId);
            isolationAcquired = true;
            _lastSpec = spec;
            _closeOverlay = closeReviewOverlay;

            // Seed the immutable original checkpoint copy into the isolated local practice store as SL baseline.
            PracticeSandbox.SeedPracticeBaselineSave(save);

            closeReviewOverlay?.Invoke();

            bool hasRoomPrefix = spec.RoomPrefixSteps.Count > 0;
            bool hasEventPrefix = spec.EventPrefixSteps.Count > 0;
            bool hasCombatPrefix = spec.Combat is { PrefixActions.Count: > 0 };
            bool needFastForward = spec.OpenMap || hasRoomPrefix || hasEventPrefix || hasCombatPrefix;

            if (needFastForward)
                BeginFastForwardUi($"正在快进复现：{spec.Label}…");

            var run = RunManager.Instance;
            if (run.DebugOnlyGetState() is not null)
            {
                if (!PracticeSandbox.OwnsCurrentRunState())
                    throw new InvalidOperationException("检测到未拥有的活跃对局，已中止回档以保护正式存档。");
                run.CleanUp(graceful: false);
            }

            var runState = RunState.FromSerializable(save);
            PracticeSandbox.RegisterOwnedRunState(sessionId, runState);
            // Restore disabled melted wax relics BEFORE room setup hooks run.
            ApplyDisabledMeltedRelics(runState, spec.DisabledMelted);

            await run.SetUpSavedSingleplayer(runState, save);
            run.CombatReplayWriter.IsEnabled = false;

            var game = NGame.Instance ?? throw new InvalidOperationException("NGame.Instance is null");
            NAudioManager.Instance?.StopMusic();
            await game.LoadRun(runState, save.PreFinishedRoom);

            // Re-assert melted relic status in case LoadRun refreshed relic visuals/status.
            ApplyDisabledMeltedRelics(runState, spec.DisabledMelted);

            if (needFastForward)
            {
                PracticeSandbox.SetState(sessionId, PracticeState.FastForwarding);
                if (hasRoomPrefix)
                    await FastForwardRoomPrefixAsync(spec.RoomPrefixSteps, token, spec.OpenMap,
                        spec.ExpectedState?.RestOptions != null);
                if (hasEventPrefix)
                    await FastForwardRoomPrefixAsync(spec.EventPrefixSteps, token);
                if (hasCombatPrefix && spec.Combat is not null)
                    await FastForwardCombatActionsAsync(spec.Combat, token);
            }

            if (spec.OpenShopInventory && PracticeSandbox.IsIsolated &&
                NRun.Instance?.MerchantRoom is { } mr && GodotObject.IsInstanceValid(mr))
            {
                mr.OpenInventory();
            }

            // Even when no fast-forward is needed (e.g. Turn 1 start), wait for combat Turn 1
            // draw/energy setup to finish before running state verification and handing off.
            if (spec.ExpectedState?.InCombat == true)
                await WaitCombatReadyForHandoffAsync(spec.Combat, token);

            if (spec.OpenMap)
                await OpenVerifiedMapAsync(spec, runState, token);
            else if (spec.ExpectedState is { RestOptions: not null } restState)
                await WaitForRestMenuAsync(runState, restState, token);
            VerifyExpectedState(spec.ExpectedState, spec.OpenMap);

            // Restore 1x speed & audio before serial Advisor context reconstruction, while keeping
            // the input-blocker overlay active so player actions cannot race with T0 handoff.
            RestoreFastForwardSpeedAndAudio();
            ShowBlockerOverlay("正在恢复 Advisor 推理上下文（请勿操作）…");
            await PracticeAdvisorController.RebuildAndArmAsync(sessionId, spec, token);

            PracticeSandbox.SetState(sessionId, PracticeState.Playing);
            EndFastForwardUi();
            ShowHudBanner(spec.Floor, spec.Label, PracticeAdvisorController.StatusText);
            return (true, "");
        }
        catch (Exception ex)
        {
            GD.PushError("[SpireReview] PracticeBranch launch failed: " + ex);
            EndFastForwardUi();
            if (!isolationAcquired)
            {
                PracticeSandbox.CancelPrepare(sessionId);
                return (false, ex.Message);
            }
            await AbortAndReturnToMenuAsync(sessionId, "error:" + ex.Message);
            return (false, ex.Message);
        }
        finally
        {
            _isLaunching = false;
        }
    }

    private static async Task AbortAndReturnToMenuAsync(string sessionId, string reason)
    {
        if (!PracticeSandbox.IsCurrentSession(sessionId))
            return;
        PracticeAdvisorController.ResetAndFreeze("abort_practice");
        try
        {
            var game = NGame.Instance;
            if (game is not null && GodotObject.IsInstanceValid(game) && PracticeSandbox.OwnsCurrentRunState(sessionId))
            {
                // CleanUp can finish before ReturnToMainMenu completes.
                PracticeSandbox.SetPendingMenuExitReason(reason);
                await game.ReturnToMainMenu();
            }
        }
        catch (Exception ex)
        {
            GD.PushError("[SpireReview] AbortAndReturnToMenuAsync failed: " + ex.Message);
        }
        await PracticeSandbox.ExitAsync(reason, sessionId);
    }

    private static void NormalizeSingleplayerNetId(SerializableRun save)
    {
        if (save.Players.Count != 1 || save.Players[0].NetId == NetSingleplayerGameService.defaultNetId)
            return;
        ulong oldNetId = save.Players[0].NetId;
        ulong newNetId = NetSingleplayerGameService.defaultNetId;
        save.Players[0].NetId = newNetId;
        if (save.MapPointHistory is null)
            return;
        foreach (var act in save.MapPointHistory)
        {
            foreach (var entry in act)
            {
                if (entry.PlayerStats is null) continue;
                foreach (var ps in entry.PlayerStats)
                {
                    if (ps.PlayerId == oldNetId)
                        ps.PlayerId = newNetId;
                }
            }
        }
    }

    private static void ApplyDisabledMeltedRelics(RunState state, List<PracticeMeltedSlot> disabledMelted)
    {
        RestoreLoadedRelics(state);
        if (disabledMelted.Count == 0)
            return;
        if (state.Players.Count == 0)
            throw new InvalidOperationException("无法恢复熔化遗物状态：玩家列表为空。");
        var relics = state.Players[0].Relics;
        foreach (var slot in disabledMelted)
        {
            if (slot.Pos < 0 || slot.Pos >= relics.Count)
                throw new InvalidOperationException($"恢复熔化遗物状态失败：槽位 {slot.Pos} 越界（共 {relics.Count} 件遗物）。");
            var relic = relics[slot.Pos];
            if (!string.IsNullOrEmpty(slot.Id) &&
                !string.Equals(relic.Id.Entry, slot.Id, StringComparison.OrdinalIgnoreCase))
                throw new InvalidOperationException($"恢复熔化遗物状态失败：槽位 {slot.Pos} 预期 {slot.Id}，实际 {relic.Id.Entry}。");
            SetRelicStatus(relic, RelicStatus.Disabled);
        }
    }

    internal static void RestoreLoadedRelics(RunState state)
    {
        foreach (var player in state.Players)
            SpireReview.Protocol.RelicEvidence.RestoreAfterLoad(player, SetRelicStatus);
    }

    private static void SetRelicStatus(RelicModel relic, RelicStatus status)
    {
        if (RelicStatusProp?.CanWrite == true)
            RelicStatusProp.SetValue(relic, status);
        else if (RelicStatusField is not null)
            RelicStatusField.SetValue(relic, status);
        if (relic.Status != status)
            throw new InvalidOperationException($"无法恢复遗物 {relic.Id.Entry} 的激活状态。");
    }

    private static Task WaitForRestMenuAsync(RunState state, PracticeExpectedState expected, CancellationToken token) =>
        WaitForRoomAsync(() => state.CurrentRoom is RestSiteRoom && NRun.Instance?.RestSiteRoom is { } room &&
            expected.RestMenuMatches(RunManager.Instance.RestSiteSynchronizer.GetLocalOptions()
                .Where(o => o.IsEnabled).Select(o => o.OptionId), room.ProceedButton.IsEnabled),
            token, "火堆剩余选项与实战不一致，无法从这里重打。");

    private static void RestoreEntryCounters(Player player, PracticeExpectedState entry)
    {
        var evidence = SpireReview.Protocol.RelicEvidence.Capture(player);
        if (evidence == null || entry.RelicDigest != evidence.digest)
            throw new InvalidOperationException("进房时的遗物记录与实战不一致。");
        foreach (var saved in entry.CounterStates)
        {
            if ((uint)saved.Pos >= (uint)evidence.ids.Length || evidence.ids[saved.Pos] != saved.Id ||
                saved.Counter < 0 || evidence.counters[saved.Pos] != saved.Counter)
                throw new InvalidOperationException("进房时的遗物位置或计数与实战不一致。");
            var relic = player.Relics[saved.Pos];
            if (relic.IsMelted || relic.Status is not (RelicStatus.Normal or RelicStatus.Active) ||
                saved.Status is not ("Normal" or "Active"))
                throw new InvalidOperationException("无法核实进房时的计数遗物状态。");
            var status = saved.Status == "Active" ? RelicStatus.Active : RelicStatus.Normal;
            if (relic.Status != status)
                SetRelicStatus(relic, status);
        }
    }

    private static async Task FastForwardRoomPrefixAsync(List<PracticeRoomStep> steps, CancellationToken token,
                                                         bool forMap = false, bool forRest = false)
    {
        var game = NGame.Instance ?? throw new InvalidOperationException("NGame.Instance is null");
        var tree = game.GetTree();
        var run = RunManager.Instance;
        var state = run.DebugOnlyGetState() ?? throw new InvalidOperationException("RunState is null");
        if (state.Players.Count == 0)
            throw new InvalidOperationException("RunState has no players");
        var player = state.Players[0];

        for (int f = 0; f < 6; f++)
        {
            token.ThrowIfCancellationRequested();
            await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
        }

        if (forRest && steps[0].RestEntry is { } entry)
        {
            await WaitForRestMenuAsync(state, entry, token);
            VerifyExpectedState(entry);
            RestoreEntryCounters(player, entry);
        }
        var claimedRewards = new HashSet<Reward>(ReferenceEqualityComparer.Instance);

        foreach (var step in steps)
        {
            token.ThrowIfCancellationRequested();
            if (!PracticeSandbox.OwnsCurrentRunState() || !ReferenceEquals(run.DebugOnlyGetState(), state))
                throw new OperationCanceledException("练习沙箱已退出。");

            switch (step.Kind)
            {
                case "TreasureOpen" when forMap && state.CurrentRoom is TreasureRoom:
                    await ReplayTreasureAsync(step, token);
                    break;
                case "RestOption" when (forMap || forRest) && state.CurrentRoom is RestSiteRoom:
                    await ReplayRestAsync(step, token);
                    break;

                case "DiscardPotion":
                case "UsePotion":
                    if (step.Index < 0 || step.Index >= player.PotionSlots.Count ||
                        player.GetPotionAtSlotIndex(step.Index) is not { } pot || pot.Id.Entry != step.Label)
                        throw new InvalidOperationException($"房间快进失败：槽位 {step.Index} 的药水与实战不一致。");
                    if (step.Kind == "DiscardPotion")
                        await PotionCmd.Discard(pot);
                    else
                        pot.EnqueueManualUse(null);
                    await WaitForRoomAsync(() => !ReferenceEquals(player.GetPotionAtSlotIndex(step.Index), pot) &&
                        run.ActionExecutor.CurrentlyRunningAction is null && run.ActionQueueSet.IsEmpty,
                        token, $"房间快进药水操作未完成：{step.Label}。");
                    break;

                case "ShopBuy":
                case "ShopRemoval":
                    if (state.CurrentRoom is not MerchantRoom)
                        throw new InvalidOperationException($"商店快进失败：当前不在商店房间（{state.CurrentRoom?.GetType().Name}）。");
                    {
                        var inv = run.MerchantSynchronizer.GetLocalInventory();
                        var target = FindShopEntry(inv.AllEntries, step)
                            ?? throw new InvalidOperationException($"无法唯一核实商店商品或价格：{step.Label}。");
                        var selector = RoomCardSelector(step);
                        if (target is MerchantCardRemovalEntry && selector == null)
                            throw new InvalidOperationException("商店删牌缺少选牌记录。");
                        using var selection = selector == null ? null : run.CardSelectorStack.UseLocalSelector(selector);
                        var purchase = target.OnTryPurchaseUnsynchronized(inv);
                        await WaitForRoomAsync(() => purchase.IsCompleted, token, "商店购买尚有未完成的选择，无法快进。");
                        if (!await purchase || selector is { RemainingCardPicks: > 0 } || selector?.LastError != null)
                            throw new InvalidOperationException(selector?.LastError ?? $"商店快进购买失败：{step.Label}。");
                    }
                    break;

                case "EventChoose":
                    {
                        await WaitForRoomAsync(() => state.CurrentRoom is EventRoom er &&
                            er.LocalMutableEvent?.CurrentOptions is { Count: > 0 } &&
                            (!forMap || NOverlayStack.Instance?.Peek() is not NRewardsScreen),
                            token, $"事件快进等待选项超时：{step.Label}");
                        if (state.CurrentRoom is not EventRoom evRoom ||
                            evRoom.LocalMutableEvent is not { CurrentOptions: { Count: > 0 } opts } model)
                            throw new TimeoutException($"事件快进等待选项超时：{step.Label}");

                        int idx = FindEventOption(model, step);
                        if (idx < 0)
                            throw new InvalidOperationException($"事件快进未匹配到选项：{step.Label}");

                        var selector = RoomCardSelector(step);
                        using var selection = selector == null ? null : run.CardSelectorStack.UseLocalSelector(selector);
                        if (opts[idx].IsProceed)
                        {
                            // The game invokes real IsProceed options directly.
                            var proceeding = opts[idx].Chosen();
                            await WaitForRoomAsync(() => proceeding.IsCompleted, token, "事件后续操作未完成。");
                            await proceeding;
                        }
                        else
                        {
                            var prevFirstKey = opts[0].TextKey;
                            run.EventSynchronizer.ChooseLocalOption(idx);
                            var swNext = Stopwatch.StartNew();
                            while (PracticeSandbox.IsIsolated &&
                                   state.CurrentRoom is EventRoom er2 &&
                                   er2.LocalMutableEvent?.CurrentOptions is { Count: > 0 } o2 &&
                                   o2[0].TextKey == prevFirstKey &&
                                   NOverlayStack.Instance?.Peek() is not NRewardsScreen &&
                                   swNext.ElapsedMilliseconds < 5000)
                            {
                                token.ThrowIfCancellationRequested();
                                await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
                            }
                        }
                        if (selector != null)
                            await WaitForRoomAsync(() => selector.RemainingCardPicks == 0, token, "等待事件选牌超时。");
                        if (selector?.LastError != null)
                            throw new InvalidOperationException(selector.LastError);
                    }
                    break;

                case "RewardClaim":
                case "OpenCardReward":
                    {
                        await WaitForRoomAsync(() => NOverlayStack.Instance?.Peek() is NRewardsScreen,
                            token, "奖励界面未就绪，无法快进领取奖励。");
                        if (NOverlayStack.Instance?.Peek() is not NRewardsScreen rw ||
                            RewardsSetField?.GetValue(rw) is not RewardsSet rSet)
                            throw new TimeoutException("奖励界面未就绪，无法快进领取奖励。");

                        var target = FindMatchingReward(rSet.Rewards, claimedRewards, step)
                            ?? throw new InvalidOperationException($"无法唯一确认目标奖励：{step.Label}（{step.RewardId}，位置 {step.Index}）。");

                        var rewardBtn = FindRewardButton(rw, target);
                        Task SelectReward() => rewardBtn is not null &&
                            RewardButtonGetRewardMethod?.Invoke(rewardBtn, null) is Task task
                            ? task : run.RewardsSetSynchronizer.SelectLocalReward(target);
                        async Task ClaimRewardAsync()
                        {
                            var task = SelectReward();
                            await WaitForRoomAsync(() => task.IsCompleted, token, "快进领取奖励时仍有未完成的选择。");
                            await task;
                            if (!target.SuccessfullySelected)
                                throw new InvalidOperationException($"游戏未确认领取目标奖励：{step.Label}。");
                            claimedRewards.Add(target);
                        }
                        if (forMap)
                        {
                            if (step.Kind != "RewardClaim" || rewardBtn is null)
                                throw new InvalidOperationException("无法确认选路前的奖励操作。");
                            await WaitForRoomAsync(() => NOverlayStack.Instance?.Peek() == rw && rewardBtn.IsEnabled,
                                token, "等待奖励可领取超时。");
                        }

                        if (step.Kind == "OpenCardReward")
                        {
                            var opening = SelectReward();
                            await WaitForRoomAsync(() => opening.IsCompleted ||
                                (NOverlayStack.Instance?.Peek() is NCardRewardSelectionScreen screen &&
                                 ReferenceEquals(CardRewardScreen?.GetValue(target), screen)),
                                token, "目标选牌界面未就绪。");
                            if (opening.IsCompleted)
                            {
                                await opening;
                                throw new InvalidOperationException("目标选牌界面未打开或已结束。");
                            }
                        }
                        else if (target is CardReward)
                        {
                            // Drive native CardReward.OnSelect() via PushSelector + ShowScreen bypass
                            var rewardPick = new PracticeCardPick(
                                string.IsNullOrEmpty(step.SubLabel) ? Array.Empty<string>() : new[] { step.SubLabel },
                                new[] { step.SubUpgrade },
                                Array.Empty<int>(),
                                AlternativeOptionId: string.IsNullOrEmpty(step.Alternative) ? null : step.Alternative,
                                Skip: step.Skip);
                            var selector = new PracticeCardSelector(rewardPicks: new[] { rewardPick });
                            PracticeCardSelector.SetBypassCardRewardScreen(true);
                            try
                            {
                                using (run.CardSelectorStack.PushSelector(player, selector))
                                {
                                    await ClaimRewardAsync();
                                }
                            }
                            finally
                            {
                                PracticeCardSelector.SetBypassCardRewardScreen(false);
                            }
                            if (selector.RemainingRewardPicks != 0 || selector.LastError != null)
                                throw new InvalidOperationException(selector.LastError ?? "未能复现先前的卡牌奖励。");
                        }
                        else if (target is CardRemovalReward or CardUpgradeReward)
                        {
                            var selector = RoomCardSelector(step)
                                ?? throw new InvalidOperationException("删牌或升级奖励缺少实际选牌记录。");
                            using (run.CardSelectorStack.UseLocalSelector(selector))
                                await ClaimRewardAsync();
                            if (selector.RemainingCardPicks != 0 || selector.LastError != null)
                                throw new InvalidOperationException(selector.LastError ?? "奖励选牌未按实战完成。");
                        }
                        else
                        {
                            await ClaimRewardAsync();
                        }
                    }
                    break;
                default:
                    throw new InvalidOperationException($"当前房间不能执行练习快进操作：{step.Kind}。");
            }

            for (int f = 0; f < 3; f++)
            {
                token.ThrowIfCancellationRequested();
                await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
            }
        }
    }

    private static PracticeCardSelector? RoomCardSelector(PracticeRoomStep step)
    {
        return step.RoomCardPick() is { } pick ? new PracticeCardSelector(cardPicks: new[] { pick }) : null;
    }

    // All callbacks are on the game thread. Never continue to operate a room after
    // isolation has been released, including on the frame a wait completes.
    private static async Task WaitForRoomAsync(Func<bool> ready, CancellationToken token, string error)
    {
        var tree = NGame.Instance?.GetTree() ?? throw new InvalidOperationException("练习界面未就绪。");
        var timer = Stopwatch.StartNew();
        while (true)
        {
            token.ThrowIfCancellationRequested();
            if (!PracticeSandbox.IsIsolated || !PracticeSandbox.OwnsCurrentRunState())
                throw new OperationCanceledException("练习会话已结束。");
            if (ready())
                return;
            if (timer.ElapsedMilliseconds >= 12000)
                throw new TimeoutException(error);
            await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
        }
    }

    private static async Task ReplayRestAsync(PracticeRoomStep step, CancellationToken token)
    {
        var run = RunManager.Instance;
        var room = NRun.Instance?.RestSiteRoom ?? throw new InvalidOperationException("火堆界面未就绪。");
        var sync = run.RestSiteSynchronizer;
        var options = sync.GetLocalOptions();
        var matches = Enumerable.Range(0, options.Count)
            .Where(i => options[i].IsEnabled && options[i].OptionId == step.Label).ToArray();
        if (matches.Length != 1)
            throw new InvalidOperationException($"无法确认火堆选项：{step.Label}。");
        var option = options[matches[0]];
        var selector = RoomCardSelector(step);
        if (selector == null && (option.OptionId is "SMITH" or "COOK"))
            throw new InvalidOperationException("火堆操作缺少实际选牌记录。");
        using (selector == null ? null : run.CardSelectorStack.UseLocalSelector(selector))
        {
            var action = sync.ChooseLocalOption(matches[0]);
            await WaitForRoomAsync(() => action.IsCompleted, token, "火堆操作未完成，无法恢复接手前状态。");
            if (!await action || selector is { RemainingCardPicks: > 0 } || selector?.LastError != null)
                throw new InvalidOperationException(selector?.LastError ?? "火堆操作未按实战完成。");
        }
        room.AfterSelectingOption(option);
        await WaitForRoomAsync(() => room.ProceedButton.IsEnabled, token, "火堆操作尚未结算。");
    }

    private static IEnumerable<T> RoomControls<T>(Node node) where T : Control
    {
        if (node is T control)
            yield return control;
        foreach (var child in node.GetChildren())
            foreach (var found in RoomControls<T>(child))
                yield return found;
    }

    private static async Task ReplayTreasureAsync(PracticeRoomStep step, CancellationToken token)
    {
        var room = NRun.Instance?.TreasureRoom ?? throw new InvalidOperationException("宝箱界面未就绪。");
        var chest = RoomControls<NTreasureButton>(room).SingleOrDefault() ?? throw new InvalidOperationException("没有找到宝箱。");
        var sync = RunManager.Instance.TreasureRoomRelicSynchronizer;
        var relics = sync.CurrentRelics?.Select(r => r.Id.Entry).ToArray() ?? Array.Empty<string>();
        step.VerifyTreasure(relics);

        // Native chest opening grants gold and extra rewards, and starts the
        // game's relic award listener. Do not add a relic or modify gold here.
        await WaitForRoomAsync(() => chest.IsEnabled && chest.IsVisibleInTree(), token, "等待宝箱可用超时。");
        chest.ForceClick();
        if (relics.Length == 1)
        {
            await WaitForRoomAsync(() => room.ProceedButton.IsSkip && room.ProceedButton.IsEnabled,
                token, "等待宝箱遗物可选超时。");
            if (step.Skip)
            {
                room.ProceedButton.ForceClick();
                return;
            }
            sync.PickRelicLocally(0);
        }
        // The game also completes empty chests through the normal UI animation.
        await WaitForRoomAsync(() => !room.ProceedButton.IsSkip && room.ProceedButton.IsEnabled,
            token, "宝箱结算未完成，无法继续。");
    }

    private static bool MapReady() =>
        NMapScreen.Instance is { IsOpen: true, IsTravelEnabled: true, IsTraveling: false };

    private static async Task OpenVerifiedMapAsync(PracticeLaunchSpec spec, RunState state, CancellationToken token)
    {
        var expected = spec.ExpectedState;
        if (spec.Kind != "room" || spec.OpenShopInventory || expected is not { InCombat: false, MapX: not null,
                MapY: not null, MapChoices.Count: > 0, Hp: >= 0, MaxHp: > 0, Gold: >= 0,
                Deck: not null, Relics: not null, Potions: not null })
            throw new InvalidOperationException("选路前缺少地图或资源记录。");
        await WaitForRoomAsync(() => !RunManager.Instance.IsChangingRooms, token, "目标房间加载超时。");
        if (state.CurrentActIndex != spec.Act || state.TotalFloor != spec.Floor ||
            state.CurrentMapCoord is not { } current || current.col != expected.MapX || current.row != expected.MapY)
            throw new InvalidOperationException("本层所在地图位置与实战不一致。");

        // An event reward is a nonterminal overlay. A combat reward screen may
        // stay under the map, exactly as when the player presses Proceed.
        if (state.CurrentRoom is CombatRoom)
            await WaitForRoomAsync(() => MapReady() || NOverlayStack.Instance?.Peek() is NRewardsScreen,
                token, "战后奖励界面未就绪，无法恢复选路前状态。");
        if (!MapReady() && NOverlayStack.Instance?.Peek() is NRewardsScreen rewards)
        {
            var proceed = RoomControls<NProceedButton>(rewards).FirstOrDefault()
                ?? throw new InvalidOperationException("未找到奖励界面的继续按钮。");
            await WaitForRoomAsync(() => MapReady() || NOverlayStack.Instance?.Peek() != rewards ||
                proceed.IsEnabled, token, "奖励领取尚未完成。");
            if (!MapReady() && NOverlayStack.Instance?.Peek() == rewards)
                proceed.ForceClick();
            await WaitForRoomAsync(() => MapReady() || NOverlayStack.Instance?.Peek() != rewards,
                token, "无法从奖励界面返回到选路前。");
        }
        if (!MapReady())
        {
            switch (state.CurrentRoom)
            {
                case MerchantRoom when NRun.Instance?.MerchantRoom is { } merchant:
                    if (merchant.Inventory.IsOpen)
                        merchant.Inventory.Close();
                    await WaitForRoomAsync(() => !merchant.Inventory.IsOpen && merchant.ProceedButton.IsEnabled,
                        token, "商店操作尚未完成。");
                    merchant.ProceedButton.ForceClick();
                    break;
                case RestSiteRoom when NRun.Instance?.RestSiteRoom is { } rest:
                    await WaitForRoomAsync(() => rest.ProceedButton.IsEnabled, token, "火堆操作尚未完成。");
                    rest.ProceedButton.ForceClick();
                    break;
                case TreasureRoom when NRun.Instance?.TreasureRoom is { } treasure:
                    await WaitForRoomAsync(() => MapReady() ||
                        (treasure.ProceedButton.IsEnabled && !treasure.ProceedButton.IsSkip), token, "宝箱尚未结算。");
                    if (!MapReady())
                        treasure.ProceedButton.ForceClick();
                    break;
                case EventRoom ev:
                    await WaitForRoomAsync(() => MapReady() || ev.IsPreFinished ||
                        ev.LocalMutableEvent is { IsFinished: true } ||
                        ev.LocalMutableEvent?.CurrentOptions is { Count: 1 } o && o[0].IsProceed && !o[0].IsLocked,
                        token, "事件没有到达可离开的状态。");
                    if (!MapReady())
                        await NEventRoom.Proceed();
                    break;
            }
        }
        await WaitForRoomAsync(MapReady, token, "未能打开可选路的地图。");
        if (state.CurrentMapCoord != current || state.CurrentMapPoint == null)
            throw new InvalidOperationException("打开地图后所在位置与实战不一致。");
        expected.VerifyMapChoices(RoomControls<NMapPoint>(NMapScreen.Instance!)
            .Where(p => p.State == MapPointState.Travelable).Select(p => (p.Point.coord.col, p.Point.coord.row)));
    }

    private static MerchantEntry? FindShopEntry(IReadOnlyList<MerchantEntry> entries, PracticeRoomStep step)
    {
        if (step.Index < -1 || string.IsNullOrEmpty(step.Label)) return null;
        MerchantEntry? match = null;
        for (int i = 0; i < entries.Count; ++i)
        {
            if (step.Index >= 0 && i != step.Index) continue;
            var entry = entries[i];
            if (!entry.IsStocked || (step.Price is int price && price != entry.Cost)) continue;
            bool same = step.Kind == "ShopRemoval"
                ? entry is MerchantCardRemovalEntry && step.Label is "CARD_REMOVAL" or nameof(MerchantCardRemovalEntry)
                : entry switch
                {
                    MerchantCardEntry card => card.CreationResult?.Card?.Id.Entry == step.Label,
                    MerchantRelicEntry relic => relic.Model?.Id.Entry == step.Label,
                    MerchantPotionEntry potion => potion.Model?.Id.Entry == step.Label,
                    _ => false
                };
            if (!same) continue;
            if (match != null) return null;
            match = entry;
        }
        return match;
    }

    private static int FindEventOption(EventModel model, PracticeRoomStep step)
    {
        bool journal = !string.IsNullOrEmpty(step.EventId);
        if (model.IsFinished || string.IsNullOrEmpty(step.Label) || step.Index < -1 ||
            (journal && (step.Index < 0 || step.EventId != model.Id.Entry))) return -1;
        int match = -1;
        var options = model.CurrentOptions;
        for (int i = 0; i < options.Count; ++i)
        {
            var option = options[i];
            if (option.IsLocked || (step.Index >= 0 && i != step.Index)) continue;
            // Trial's DOUBLE_DOWN opens the abandon-run confirmation. No
            // recorded answer to that popup belongs to this room step.
            if (option.IsProceed && model is MegaCrit.Sts2.Core.Models.Events.Trial) continue;
            var history = option.HistoryName?.LocEntryKey ?? option.Title?.LocEntryKey;
            // Combat entry may only have a history key. Room steps additionally
            // identify the actual event, native text key, slot and relic.
            if (journal ? (option.TextKey != step.Label || option.Relic?.Id.Entry != step.EventRelicId ||
                           history != step.HistoryKey) : (history != step.Label || option.IsProceed))
                continue;
            if (match >= 0) return -1;
            match = i;
        }
        return match;
    }

    private static NRewardButton? FindRewardButton(Node root, Reward target)
    {
        if (root is NRewardButton btn && ReferenceEquals(btn.Reward, target))
            return btn;
        foreach (var child in root.GetChildren())
        {
            var found = FindRewardButton(child, target);
            if (found is not null)
                return found;
        }
        return null;
    }

    private static Reward? FindMatchingReward(IReadOnlyList<Reward> rewards, HashSet<Reward> claimed, PracticeRoomStep step)
    {
        bool open = step.Kind == "OpenCardReward";
        if (step.Index < -1 || step.Index >= rewards.Count || step.Rerolled ||
            (open && step.Label != nameof(CardReward))) return null;

        bool HasId(string? id) => !string.IsNullOrEmpty(step.RewardId) && id == step.RewardId;
        bool MatchesCard(CardReward reward)
        {
            if (open) return string.IsNullOrEmpty(step.RewardId) || reward.Cards.Any(c => HasId(c.Id.Entry));
            if (step.Skip || !string.IsNullOrEmpty(step.Alternative))
                return string.IsNullOrEmpty(step.SubLabel) && string.IsNullOrEmpty(step.RewardId) && step.Cards.Count == 0;
            return !string.IsNullOrEmpty(step.SubLabel) && step.SubUpgrade >= 0 &&
                (string.IsNullOrEmpty(step.RewardId) || HasId(step.SubLabel)) &&
                (step.Cards.Count == 0 || (step.Cards.Count == 1 && step.Cards[0].Id == step.SubLabel &&
                    step.Cards[0].Upgrade == step.SubUpgrade)) &&
                reward.Cards.Count(c => c.Id.Entry == step.SubLabel && c.CurrentUpgradeLevel == step.SubUpgrade) == 1;
        }

        // Both the journal and the OBS use the original RewardsSet position,
        // including already claimed entries. Never index a filtered menu.
        Reward? match = null;
        for (int i = 0; i < rewards.Count; ++i)
        {
            var r = rewards[i];
            if ((step.Index >= 0 && i != step.Index) || r.SuccessfullySelected || claimed.Contains(r) ||
                r.GetType().Name != step.Label || (r is not GoldReward && step.Amount != 0)) continue;
            bool same = r switch
            {
                GoldReward gold => gold.Amount == step.Amount && string.IsNullOrEmpty(step.RewardId),
                RelicReward relic => HasId(relic.Relic?.Id.Entry),
                PotionReward potion => HasId(potion.Potion?.Id.Entry),
                SpecialCardReward special => !step.Skip && string.IsNullOrEmpty(step.Alternative) &&
                    step.Cards.Count == 1 && HasId(step.Cards[0].Id) && HasId(step.SubLabel) &&
                    step.SubUpgrade >= 0 && step.Cards[0].Upgrade == step.SubUpgrade &&
                    RewardActionRecorder.OfferedCard(special) is { } card &&
                    HasId(card.Id.Entry) && card.CurrentUpgradeLevel == step.SubUpgrade,
                CardReward reward => MatchesCard(reward),
                CardRemovalReward or CardUpgradeReward => string.IsNullOrEmpty(step.RewardId),
                _ => false
            };
            if (!same) continue;
            if (match != null) return null;
            match = r;
        }
        return match;
    }

    private static bool TryHandleBundleOverlay(PracticeCardSelector? selector)
    {
        if (NOverlayStack.Instance?.Peek() is not NChooseABundleSelectionScreen)
            return false;
        if (selector is null || !selector.TryDequeueCardPick(out var bp))
            return false;
        int bIdx = bp.Indexes.Length > 0 ? bp.Indexes[0] : -1;
        if (!PracticeCardSelector.TryCompleteBundleScreen(bIdx, bp.Skip || bIdx < 0, out var bErr))
            throw new InvalidOperationException(bErr);
        return true;
    }

    private static bool IsPendingCardSelectionActive()
    {
        if (NCombatRoom.Instance?.Ui?.Hand?.IsInCardSelection == true)
            return true;
        var top = NOverlayStack.Instance?.Peek();
        return top is NCardGridSelectionScreen
            or NChooseACardSelectionScreen
            or NChooseABundleSelectionScreen
            or NCardRewardSelectionScreen;
    }

    private static async Task FastForwardCombatActionsAsync(PracticeCombatSpec combatSpec, CancellationToken token)
    {
        var game = NGame.Instance ?? throw new InvalidOperationException("NGame.Instance is null");
        var tree = game.GetTree();
        var run = RunManager.Instance;
        var state = run.DebugOnlyGetState() ?? throw new InvalidOperationException("RunState is null");
        if (state.Players.Count == 0)
            throw new InvalidOperationException("RunState has no players");
        var player = state.Players[0];

        var totalSw = Stopwatch.StartNew();
        const long TotalTimeoutMs = 45000;
        const long StepTimeoutMs = 12000;

        // Wait for combat to begin
        var enterSw = Stopwatch.StartNew();
        while ((!CombatManager.Instance.IsInProgress || player.PlayerCombatState is null) && enterSw.ElapsedMilliseconds < 15000)
        {
            token.ThrowIfCancellationRequested();
            if (!PracticeSandbox.IsIsolated)
                throw new OperationCanceledException("练习沙箱已退出。");
            await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
        }
        if (!CombatManager.Instance.IsInProgress || player.PlayerCombatState is null)
            throw new TimeoutException("等待进入战斗超时。");

        // Pre-build automated choice picks for all choice_result entries in prefixActions.
        var choicePicks = new List<PracticeCardPick>();
        var mainActions = new List<PracticeCombatAction>();
        foreach (var act in combatSpec.PrefixActions)
        {
            if (string.Equals(act.Verb, "choice_result", StringComparison.Ordinal))
                choicePicks.Add(ParseChoicePick(act.Data));
            else
                mainActions.Add(act);
        }

        IDisposable? localSelectorScope = null;
        PracticeCardSelector? selector = null;
        void ReleaseLocalSelector()
        {
            var scope = Interlocked.Exchange(ref localSelectorScope, null);
            scope?.Dispose();
        }

        if (choicePicks.Count > 0)
        {
            selector = new PracticeCardSelector(cardPicks: choicePicks, onQueueDrained: ReleaseLocalSelector);
            localSelectorScope = run.CardSelectorStack.UseLocalSelector(selector);
        }

        try
        {
            int idx = 0;
            var stepSw = Stopwatch.StartNew();
            while (idx < mainActions.Count)
            {
                token.ThrowIfCancellationRequested();
                if (!PracticeSandbox.IsIsolated)
                    throw new OperationCanceledException("练习沙箱已退出。");
                if (totalSw.ElapsedMilliseconds > TotalTimeoutMs)
                    throw new TimeoutException($"战斗快进总耗时超时（已完成 {idx}/{mainActions.Count} 步）。");
                if (stepSw.ElapsedMilliseconds > StepTimeoutMs)
                    throw new TimeoutException($"战斗快进在第 {idx + 1} 步等待引擎就绪超时（seq={mainActions[idx].Seq}, verb={mainActions[idx].Verb}）。");
                if (!CombatManager.Instance.IsInProgress)
                    throw new InvalidOperationException($"战斗在第 {idx + 1} 步前意外结束。");

                // Handle bundle overlay screens via the unified card-pick queue so picks are dequeued once.
                if (TryHandleBundleOverlay(selector))
                {
                    await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
                    continue;
                }

                // Wait until engine is idle and in PlayPhase before dispatching the next main action
                if (run.ActionQueueSynchronizer.CombatState != ActionSynchronizerCombatState.PlayPhase ||
                    run.ActionExecutor.CurrentlyRunningAction is not null ||
                    !run.ActionQueueSet.IsEmpty)
                {
                    await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
                    continue;
                }

                var next = mainActions[idx];
                var combat = CombatManager.Instance.DebugOnlyGetState()
                    ?? throw new InvalidOperationException("CombatState is null during fast-forward.");
                if (next.Round > 0 && combat.RoundNumber != next.Round)
                {
                    // Still transitioning rounds (e.g. start-of-turn effects)
                    await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
                    continue;
                }

                // If this is the final prefix action and target boundary is PendingChoice, and no
                // automated choice picks remain, ensure selector is already released before enqueueing.
                if (selector is null || selector.RemainingCardPicks == 0)
                    ReleaseLocalSelector();

                DispatchCombatAction(run, combat, player, next);
                idx++;
                stepSw.Restart();

                // Let the newly enqueued action start executing
                for (int f = 0; f < 2; f++)
                    await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
            }

            // Release selector before final handoff so player regains native UI for any future/pending choice
            if (selector is null || selector.RemainingCardPicks == 0)
                ReleaseLocalSelector();

            // Settle until target boundary condition is met (also consuming any trailing bundle choice)
            var settleSw = Stopwatch.StartNew();
            while (PracticeSandbox.IsIsolated && CombatManager.Instance.IsInProgress && settleSw.ElapsedMilliseconds < StepTimeoutMs)
            {
                token.ThrowIfCancellationRequested();
                if (TryHandleBundleOverlay(selector))
                {
                    await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
                    continue;
                }
                var combat = CombatManager.Instance.DebugOnlyGetState();
                bool reachedRound = combat is not null && combat.RoundNumber >= combatSpec.TargetTurn;

                if (string.Equals(combatSpec.BoundaryKind, "PendingChoice", StringComparison.Ordinal))
                {
                    // Strict PendingChoice handoff: all automated picks consumed AND native card selection UI is active
                    if (reachedRound && (selector is null || selector.RemainingCardPicks == 0) && IsPendingCardSelectionActive())
                    {
                        for (int f = 0; f < 3; f++)
                            await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
                        break;
                    }
                }
                else
                {
                    if (reachedRound &&
                        (selector is null || selector.RemainingCardPicks == 0) &&
                        run.ActionQueueSynchronizer.CombatState == ActionSynchronizerCombatState.PlayPhase &&
                        run.ActionExecutor.CurrentlyRunningAction is null &&
                        run.ActionQueueSet.IsEmpty)
                    {
                        break;
                    }
                }
                await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
            }
            if (selector is not null && selector.RemainingCardPicks > 0)
                throw new InvalidOperationException($"快进结束时仍有 {selector.RemainingCardPicks} 条前序选牌未被消费，局面可能已偏移。");
        }
        finally
        {
            ReleaseLocalSelector();
        }
    }

    private static void DispatchCombatAction(RunManager run, CombatState combat, Player player, PracticeCombatAction rec)
    {
        var pcs = player.PlayerCombatState ?? throw new InvalidOperationException("PlayerCombatState is null");
        switch (rec.Verb)
        {
            case "play_card":
                {
                    var cardId = GetString(rec.Data, "cardId");
                    var upg = GetInt(rec.Data, "upgradeLevel", -1);
                    var handPos = GetInt(rec.Data, "handPos", -1);
                    var card = ResolveHandCard(pcs, cardId, upg, handPos)
                        ?? throw new InvalidOperationException($"快进第 seq={rec.Seq} 步未在手牌找到 {cardId}（+{upg}，pos={handPos}）。");
                    var target = ResolveTarget(combat, rec.Data);
                    run.ActionQueueSynchronizer.RequestEnqueue(new PlayCardAction(card, target));
                }
                break;

            case "use_potion":
                {
                    var slot = GetInt(rec.Data, "slot", -1);
                    var potionId = GetString(rec.Data, "potionId");
                    var potion = slot >= 0 && slot < player.PotionSlots.Count ? player.GetPotionAtSlotIndex(slot) : null;
                    if (potion is null || (!string.IsNullOrEmpty(potionId) && !string.Equals(potion.Id.Entry, potionId, StringComparison.OrdinalIgnoreCase)))
                        throw new InvalidOperationException($"快进第 seq={rec.Seq} 步药水槽位 {slot} 不匹配（期望 {potionId}）。");
                    var target = ResolveTarget(combat, rec.Data);
                    run.ActionQueueSynchronizer.RequestEnqueue(new UsePotionAction(potion, target, isCombatInProgress: true));
                }
                break;

            case "discard_potion":
                {
                    var slot = GetInt(rec.Data, "slot", -1);
                    if (slot < 0 || slot >= player.PotionSlots.Count)
                        throw new InvalidOperationException($"快进第 seq={rec.Seq} 步丢弃药水槽位非法：{slot}。");
                    run.ActionQueueSynchronizer.RequestEnqueue(new DiscardPotionGameAction(player, (uint)slot, isCombatInProgress: true));
                }
                break;

            case "end_turn":
                run.ActionQueueSynchronizer.RequestEnqueue(new EndPlayerTurnAction(player, combat.RoundNumber));
                break;

            default:
                throw new InvalidOperationException($"快进遇到未知战斗动作类型：{rec.Verb}");
        }
    }

    private static CardModel? ResolveHandCard(PlayerCombatState pcs, string cardId, int upgradeLevel, int handPos)
    {
        var hand = pcs.Hand?.Cards;
        if (hand is null || hand.Count == 0)
            return null;
        if (handPos >= 0 && handPos < hand.Count)
        {
            var atPos = hand[handPos];
            if (string.Equals(atPos.Id.Entry, cardId, StringComparison.OrdinalIgnoreCase) &&
                (upgradeLevel < 0 || atPos.CurrentUpgradeLevel == upgradeLevel))
                return atPos;
        }
        // Strict match on (cardId, upgradeLevel) — never fall back to a different upgrade level
        return hand.FirstOrDefault(c =>
            string.Equals(c.Id.Entry, cardId, StringComparison.OrdinalIgnoreCase) &&
            (upgradeLevel < 0 || c.CurrentUpgradeLevel == upgradeLevel));
    }

    private static Creature? ResolveTarget(CombatState combat, JsonElement data)
    {
        if (data.ValueKind != JsonValueKind.Object)
            return null;
        if (data.TryGetProperty("targetCombatId", out var cidEl) && cidEl.ValueKind == JsonValueKind.Number && cidEl.TryGetUInt32(out var cid))
        {
            var byId = combat.Creatures.FirstOrDefault(c => c.CombatId == cid && c.IsAlive);
            if (byId is not null)
                return byId;
            throw new InvalidOperationException($"快进目标生物 CombatId={cid} 未找到或已死亡。");
        }
        var enemyPos = GetInt(data, "targetEnemyPos", -1);
        if (enemyPos >= 0)
        {
            var enemies = combat.Enemies.Where(e => e.IsAlive).ToList();
            if (enemyPos < enemies.Count)
                return enemies[enemyPos];
            throw new InvalidOperationException($"快进目标敌人位置 {enemyPos} 越界（存活 {enemies.Count} 名）。");
        }
        return null;
    }

    private static PracticeCardPick ParseChoicePick(JsonElement data)
    {
        var ids = new List<string>();
        var upgs = new List<int>();
        var indexes = new List<int>();

        if (data.ValueKind == JsonValueKind.Object)
        {
            if (data.TryGetProperty("combatCards", out var cc) && cc.ValueKind == JsonValueKind.Array)
            {
                foreach (var item in cc.EnumerateArray())
                {
                    var id = GetString(item, "cardId");
                    if (!string.IsNullOrEmpty(id))
                    {
                        ids.Add(id);
                        upgs.Add(GetInt(item, "upgradeLevel", -1));
                    }
                }
            }
            if (ids.Count == 0 && data.TryGetProperty("canonicalCards", out var can) && can.ValueKind == JsonValueKind.Array)
            {
                foreach (var item in can.EnumerateArray())
                {
                    if (item.ValueKind == JsonValueKind.String && !string.IsNullOrEmpty(item.GetString()))
                    {
                        ids.Add(item.GetString()!);
                        upgs.Add(-1);
                    }
                }
            }
            if (data.TryGetProperty("indexes", out var idxArr) && idxArr.ValueKind == JsonValueKind.Array)
            {
                foreach (var item in idxArr.EnumerateArray())
                {
                    if (item.ValueKind == JsonValueKind.Number && item.TryGetInt32(out var v))
                        indexes.Add(v);
                }
            }
        }
        return new PracticeCardPick(ids.ToArray(), upgs.ToArray(), indexes.ToArray(), Skip: ids.Count == 0 && indexes.Count == 0);
    }

    private static async Task WaitCombatReadyForHandoffAsync(PracticeCombatSpec? combatSpec, CancellationToken token)
    {
        var game = NGame.Instance ?? throw new InvalidOperationException("NGame.Instance is null");
        var tree = game.GetTree();
        var run = RunManager.Instance;
        int targetTurn = combatSpec?.TargetTurn is > 0 ? combatSpec.TargetTurn : 1;
        bool isPendingChoice = string.Equals(combatSpec?.BoundaryKind, "PendingChoice", StringComparison.Ordinal);

        var sw = Stopwatch.StartNew();
        while (PracticeSandbox.IsIsolated && sw.ElapsedMilliseconds < 15000)
        {
            token.ThrowIfCancellationRequested();
            var combat = CombatManager.Instance.DebugOnlyGetState();
            if (CombatManager.Instance.IsInProgress && combat is not null && combat.RoundNumber >= targetTurn)
            {
                if (isPendingChoice)
                {
                    if (IsPendingCardSelectionActive())
                    {
                        for (int f = 0; f < 3; f++)
                            await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
                        return;
                    }
                }
                else if (run.ActionQueueSynchronizer.CombatState == ActionSynchronizerCombatState.PlayPhase &&
                         run.ActionExecutor.CurrentlyRunningAction is null &&
                         run.ActionQueueSet.IsEmpty)
                {
                    return;
                }
            }
            await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
        }
        throw new TimeoutException($"等待战斗第 {targetTurn} 回合就绪超时。");
    }

    private static void VerifyExpectedState(PracticeExpectedState? exp, bool forMap = false)
    {
        if (exp is null)
            return;
        var run = RunManager.Instance?.DebugOnlyGetState()
            ?? throw new InvalidOperationException("局面核验失败：RunState 为空。");
        if (run.Players.Count == 0)
            throw new InvalidOperationException("局面核验失败：玩家列表为空。");
        var player = run.Players[0];

        if (exp.Act >= 0 && run.CurrentActIndex != exp.Act)
            throw new InvalidOperationException($"局面核验失败：幕次不一致（预期第 {exp.Act + 1} 幕，实际第 {run.CurrentActIndex + 1} 幕）。");
        if (exp.Floor > 0 && run.TotalFloor != exp.Floor)
            throw new InvalidOperationException($"局面核验失败：楼层不一致（预期第 {exp.Floor} 层，实际第 {run.TotalFloor} 层）。");
        if (exp.Hp.HasValue && exp.Hp.Value >= 0 && player.Creature.CurrentHp != exp.Hp.Value)
            throw new InvalidOperationException($"局面核验失败：玩家血量不一致（预期 {exp.Hp.Value}，实际 {player.Creature.CurrentHp}）。");
        if (exp.MaxHp.HasValue && exp.MaxHp.Value > 0 && player.Creature.MaxHp != exp.MaxHp.Value)
            throw new InvalidOperationException($"局面核验失败：最大血量不一致（预期 {exp.MaxHp.Value}，实际 {player.Creature.MaxHp}）。");
        if (exp.Gold.HasValue && exp.Gold.Value >= 0 && player.Gold != exp.Gold.Value)
            throw new InvalidOperationException($"局面核验失败：金币不一致（预期 {exp.Gold.Value}，实际 {player.Gold}）。");
        if (exp.RelicCount.HasValue && exp.RelicCount.Value >= 0 && player.Relics.Count != exp.RelicCount.Value)
            throw new InvalidOperationException($"局面核验失败：遗物数量不一致（预期 {exp.RelicCount.Value}，实际 {player.Relics.Count}）。");
        if (forMap || exp.RestOptions != null)
            exp.VerifyRoomInventory(PileType.Deck.GetPile(player).Cards.Select(c => (c.Id.Entry, c.CurrentUpgradeLevel)),
                                    player.Relics.Select(r => r.Id.Entry));
        if (exp.DeckCount.HasValue && exp.DeckCount.Value >= 0)
        {
            var actualDeck = PileType.Deck.GetPile(player).Cards.Count;
            if (actualDeck != exp.DeckCount.Value)
                throw new InvalidOperationException($"局面核验失败：牌组数量不一致（预期 {exp.DeckCount.Value}，实际 {actualDeck}）。");
        }
        if (exp.Potions is not null)
        {
            var actualPotions = player.PotionSlots
                .Where(p => p is not null)
                .Select(p => p!.Id.Entry)
                .ToList();
            if (actualPotions.Count != exp.Potions.Count ||
                !actualPotions.SequenceEqual(exp.Potions, StringComparer.OrdinalIgnoreCase))
            {
                throw new InvalidOperationException(
                    $"局面核验失败：药水不一致（预期 [{string.Join(",", exp.Potions)}]，实际 [{string.Join(",", actualPotions)}]）。");
            }
        }

        if (exp.InCombat)
        {
            var combat = CombatManager.Instance.DebugOnlyGetState();
            if (!CombatManager.Instance.IsInProgress || combat is null)
                throw new InvalidOperationException("局面核验失败：预期处于战斗中，但当前未进入战斗。");
            if (exp.Round.HasValue && exp.Round.Value > 0 && combat.RoundNumber != exp.Round.Value)
                throw new InvalidOperationException($"局面核验失败：回合号不一致（预期第 {exp.Round.Value} 回合，实际第 {combat.RoundNumber} 回合）。");
            if (exp.Block.HasValue && exp.Block.Value >= 0 && player.Creature.Block != exp.Block.Value)
                throw new InvalidOperationException($"局面核验失败：玩家格挡不一致（预期 {exp.Block.Value}，实际 {player.Creature.Block}）。");
            var pcs = player.PlayerCombatState ?? throw new InvalidOperationException("局面核验失败：PlayerCombatState 为空。");
            if (exp.Energy.HasValue && exp.Energy.Value >= 0 && pcs.Energy != exp.Energy.Value)
                throw new InvalidOperationException($"局面核验失败：玩家能量不一致（预期 {exp.Energy.Value}，实际 {pcs.Energy}）。");

            if (exp.Hand is not null)
            {
                var actualHand = pcs.Hand?.Cards ?? Array.Empty<CardModel>();
                if (actualHand.Count != exp.Hand.Count)
                    throw new InvalidOperationException($"局面核验失败：手牌数量不一致（预期 {exp.Hand.Count}，实际 {actualHand.Count}）。");
                for (int i = 0; i < exp.Hand.Count; i++)
                {
                    var expectedCard = exp.Hand[i];
                    var expectedId = !string.IsNullOrEmpty(expectedCard.CardId) ? expectedCard.CardId : expectedCard.Id;
                    var actualCard = actualHand[i];
                    if (!string.Equals(actualCard.Id.Entry, expectedId, StringComparison.OrdinalIgnoreCase) ||
                        actualCard.CurrentUpgradeLevel != expectedCard.Upgrade)
                    {
                        throw new InvalidOperationException(
                            $"局面核验失败：第 {i + 1} 张手牌不一致（预期 {expectedId}+{expectedCard.Upgrade}，实际 {actualCard.Id.Entry}+{actualCard.CurrentUpgradeLevel}）。");
                    }
                }
            }
            if (exp.DrawCount.HasValue && exp.DrawCount.Value >= 0 && (pcs.DrawPile?.Cards.Count ?? -1) != exp.DrawCount.Value)
                throw new InvalidOperationException($"局面核验失败：抽牌堆数量不一致（预期 {exp.DrawCount.Value}，实际 {pcs.DrawPile?.Cards.Count ?? -1}）。");
            if (exp.DiscardCount.HasValue && exp.DiscardCount.Value >= 0 && (pcs.DiscardPile?.Cards.Count ?? -1) != exp.DiscardCount.Value)
                throw new InvalidOperationException($"局面核验失败：弃牌堆数量不一致（预期 {exp.DiscardCount.Value}，实际 {pcs.DiscardPile?.Cards.Count ?? -1}）。");
            if (exp.ExhaustCount.HasValue && exp.ExhaustCount.Value >= 0 && (pcs.ExhaustPile?.Cards.Count ?? -1) != exp.ExhaustCount.Value)
                throw new InvalidOperationException($"局面核验失败：消耗堆数量不一致（预期 {exp.ExhaustCount.Value}，实际 {pcs.ExhaustPile?.Cards.Count ?? -1}）。");

            if (exp.Enemies is { Count: > 0 })
            {
                var actualEnemies = combat.Enemies.Where(e => e.IsAlive).ToList();
                if (actualEnemies.Count != exp.Enemies.Count)
                    throw new InvalidOperationException($"局面核验失败：存活敌人数量不一致（预期 {exp.Enemies.Count}，实际 {actualEnemies.Count}）。");
                for (int i = 0; i < exp.Enemies.Count; i++)
                {
                    var ee = exp.Enemies[i];
                    var ae = actualEnemies[i];
                    var actualModel = ae.Monster?.Id.Entry ?? "";
                    if (!string.Equals(actualModel, ee.Model, StringComparison.OrdinalIgnoreCase) ||
                        ae.CurrentHp != ee.Hp || ae.Block != ee.Block)
                    {
                        throw new InvalidOperationException(
                            $"局面核验失败：第 {i + 1} 名敌人状态不一致（预期 {ee.Model} HP={ee.Hp} BLK={ee.Block}，实际 {actualModel} HP={ae.CurrentHp} BLK={ae.Block}）。");
                    }
                }
            }
        }
    }

    private static async Task<PracticeLaunchSpec?> FetchSpecAsync(
        string pythonPath,
        string bridgePath,
        string runPath,
        string kind,
        int floor,
        bool postRoom,
        bool openShop,
        int turn,
        int step,
        int targetSeq,
        string attemptId,
        string advisorSession,
        long advisorSerial,
        string reviewSource,
        string reviewCategory,
        string label,
        CancellationToken token)
    {
        var scratch = Path.Combine(
            System.Environment.GetFolderPath(System.Environment.SpecialFolder.LocalApplicationData),
            "SpireReview", "game-cache");
        var job = Directory.CreateDirectory(Path.Combine(scratch, "practice-" + Guid.NewGuid().ToString("N")[..10]));
        var output = Path.Combine(job.FullName, "spec.json");
        try
        {
            var psi = new ProcessStartInfo
            {
                FileName = pythonPath,
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8,
                StandardErrorEncoding = Encoding.UTF8,
                WorkingDirectory = Path.GetDirectoryName(bridgePath) ?? "",
            };
            psi.ArgumentList.Add("-B");
            psi.ArgumentList.Add("-u");
            psi.ArgumentList.Add(bridgePath);
            psi.ArgumentList.Add("practice-spec");
            psi.ArgumentList.Add("--output");
            psi.ArgumentList.Add(output);
            psi.ArgumentList.Add("--run");
            psi.ArgumentList.Add(runPath);
            psi.ArgumentList.Add("--kind");
            psi.ArgumentList.Add(kind);
            psi.ArgumentList.Add("--floor");
            psi.ArgumentList.Add(floor.ToString(CultureInfo.InvariantCulture));
            if (postRoom) psi.ArgumentList.Add("--post-room");
            if (openShop) psi.ArgumentList.Add("--open-shop");
            if (turn > 1)
            {
                psi.ArgumentList.Add("--from-turn");
                psi.ArgumentList.Add(turn.ToString(CultureInfo.InvariantCulture));
            }
            if (step > 0)
            {
                psi.ArgumentList.Add("--step");
                psi.ArgumentList.Add(step.ToString(CultureInfo.InvariantCulture));
            }
            if (targetSeq > 0)
            {
                psi.ArgumentList.Add("--target-seq");
                psi.ArgumentList.Add(targetSeq.ToString(CultureInfo.InvariantCulture));
                if (!string.IsNullOrEmpty(attemptId))
                {
                    psi.ArgumentList.Add("--attempt-id");
                    psi.ArgumentList.Add(attemptId);
                }
            }
            if (!string.IsNullOrEmpty(advisorSession) && advisorSerial > 0)
            {
                psi.ArgumentList.Add("--advisor-session");
                psi.ArgumentList.Add(advisorSession);
                psi.ArgumentList.Add("--advisor-serial");
                psi.ArgumentList.Add(advisorSerial.ToString(CultureInfo.InvariantCulture));
            }
            if (!string.IsNullOrEmpty(reviewSource))
            {
                psi.ArgumentList.Add("--review-source");
                psi.ArgumentList.Add(reviewSource);
            }
            if (!string.IsNullOrEmpty(reviewCategory))
            {
                psi.ArgumentList.Add("--review-category");
                psi.ArgumentList.Add(reviewCategory);
            }
            if (!string.IsNullOrEmpty(label))
            {
                psi.ArgumentList.Add("--label");
                psi.ArgumentList.Add(label);
            }
            psi.Environment["PYTHONIOENCODING"] = "utf-8";

            using var timeoutCts = CancellationTokenSource.CreateLinkedTokenSource(token);
            timeoutCts.CancelAfter(TimeSpan.FromSeconds(30));
            using var proc = new Process { StartInfo = psi };
            proc.Start();
            var stderrTask = proc.StandardError.ReadToEndAsync(timeoutCts.Token);
            var stdoutTask = proc.StandardOutput.ReadToEndAsync(timeoutCts.Token);
            try
            {
                await proc.WaitForExitAsync(timeoutCts.Token).ConfigureAwait(false);
            }
            catch
            {
                try { if (!proc.HasExited) proc.Kill(entireProcessTree: true); } catch { }
                throw;
            }
            var stderr = await stderrTask.ConfigureAwait(false);
            _ = await stdoutTask.ConfigureAwait(false);
            if (proc.ExitCode != 0 || !File.Exists(output))
                throw new InvalidOperationException(string.IsNullOrWhiteSpace(stderr) ? $"bridge 退出码 {proc.ExitCode}" : stderr.Trim());

            var json = await File.ReadAllTextAsync(output, Encoding.UTF8, token).ConfigureAwait(false);
            return JsonSerializer.Deserialize<PracticeLaunchSpec>(json, JsonOptions);
        }
        finally
        {
            try { Directory.Delete(job.FullName, recursive: true); } catch { }
        }
    }

    // ---- Fast-Forward Overlay & Minimal HUD ----

    private static void BeginFastForwardUi(string message)
    {
        if (!_isFastForwarding)
        {
            _savedTimeScale = Engine.TimeScale;
            Engine.TimeScale = 16.0;
            _isFastForwarding = true;
        }
        if (!_audioMutedByUs)
        {
            _savedBusMuted = AudioServer.IsBusMute(0);
            AudioServer.SetBusMute(0, true);
            _audioMutedByUs = true;
        }

        RemoveLayer(ref _ffOverlay);
        var host = NGame.Instance;
        if (host is null || !GodotObject.IsInstanceValid(host)) return;

        var layer = new CanvasLayer { Layer = 120 };
        host.AddChild(layer);
        var backdrop = new ColorRect
        {
            Color = new Color(0.03f, 0.06f, 0.09f, 0.80f),
            MouseFilter = Control.MouseFilterEnum.Stop,
            FocusMode = Control.FocusModeEnum.All,
        };
        backdrop.SetAnchorsAndOffsetsPreset(Control.LayoutPreset.FullRect);
        layer.AddChild(backdrop);

        var center = new CenterContainer { MouseFilter = Control.MouseFilterEnum.Ignore };
        center.SetAnchorsAndOffsetsPreset(Control.LayoutPreset.FullRect);
        layer.AddChild(center);

        var panel = new PanelContainer();
        var style = new StyleBoxFlat
        {
            BgColor = new Color(0.08f, 0.12f, 0.16f, 0.96f),
            BorderColor = new Color(0.86f, 0.72f, 0.40f, 0.90f),
            CornerRadiusTopLeft = 8, CornerRadiusTopRight = 8,
            CornerRadiusBottomLeft = 8, CornerRadiusBottomRight = 8,
            ContentMarginLeft = 24, ContentMarginRight = 24,
            ContentMarginTop = 16, ContentMarginBottom = 16,
        };
        style.SetBorderWidthAll(2);
        panel.AddThemeStyleboxOverride("panel", style);
        var lbl = new Label { Text = message };
        lbl.AddThemeFontSizeOverride("font_size", 18);
        lbl.AddThemeColorOverride("font_color", new Color(0.95f, 0.85f, 0.56f));
        panel.AddChild(lbl);
        center.AddChild(panel);
        _ffOverlay = layer;
        _ffOverlayLabel = lbl;
    }

    private static void ShowBlockerOverlay(string message)
    {
        if (_ffOverlay is not null && GodotObject.IsInstanceValid(_ffOverlay) &&
            _ffOverlayLabel is not null && GodotObject.IsInstanceValid(_ffOverlayLabel))
        {
            _ffOverlayLabel.Text = message;
            return;
        }
        var host = NGame.Instance;
        if (host is null || !GodotObject.IsInstanceValid(host)) return;

        var layer = new CanvasLayer { Layer = 120 };
        host.AddChild(layer);

        var blocker = new ColorRect
        {
            Color = new Color(0.02f, 0.04f, 0.07f, 0.42f),
            MouseFilter = Control.MouseFilterEnum.Stop,
        };
        blocker.SetAnchorsAndOffsetsPreset(Control.LayoutPreset.FullRect);
        layer.AddChild(blocker);

        var center = new CenterContainer { MouseFilter = Control.MouseFilterEnum.Ignore };
        center.SetAnchorsAndOffsetsPreset(Control.LayoutPreset.FullRect);
        layer.AddChild(center);

        var panel = new PanelContainer();
        var style = new StyleBoxFlat
        {
            BgColor = new Color(0.07f, 0.10f, 0.14f, 0.94f),
            BorderColor = new Color(0.86f, 0.72f, 0.40f, 0.9f),
            CornerRadiusTopLeft = 8, CornerRadiusTopRight = 8,
            CornerRadiusBottomLeft = 8, CornerRadiusBottomRight = 8,
            ContentMarginLeft = 24, ContentMarginRight = 24,
            ContentMarginTop = 14, ContentMarginBottom = 14,
        };
        style.SetBorderWidthAll(1);
        panel.AddThemeStyleboxOverride("panel", style);
        var lbl = new Label { Text = message };
        lbl.AddThemeFontSizeOverride("font_size", 18);
        lbl.AddThemeColorOverride("font_color", new Color(0.95f, 0.85f, 0.56f));
        panel.AddChild(lbl);
        center.AddChild(panel);
        _ffOverlay = layer;
        _ffOverlayLabel = lbl;
    }

    private static void RestoreFastForwardSpeedAndAudio()
    {
        if (_isFastForwarding)
        {
            Engine.TimeScale = _savedTimeScale > 0 ? _savedTimeScale : 1.0;
            _isFastForwarding = false;
        }
        if (_audioMutedByUs)
        {
            AudioServer.SetBusMute(0, _savedBusMuted);
            _audioMutedByUs = false;
        }
    }

    private static void EndFastForwardUi()
    {
        RestoreFastForwardSpeedAndAudio();
        _ffOverlayLabel = null;
        RemoveLayer(ref _ffOverlay);
    }

    private static void ShowHudBanner(int floor, string label, string advisorStatus)
    {
        _hudBannerInfoLabel = null;
        _hudBannerFloor = floor;
        _hudBannerLabel = label;
        RemoveLayer(ref _hudBanner);
        var host = NGame.Instance;
        if (host is null || !GodotObject.IsInstanceValid(host)) return;

        var layer = new CanvasLayer { Layer = 95 };
        host.AddChild(layer);

        var margin = new MarginContainer { MouseFilter = Control.MouseFilterEnum.Ignore };
        margin.SetAnchorsAndOffsetsPreset(Control.LayoutPreset.TopWide);
        margin.AddThemeConstantOverride("margin_top", 6);
        layer.AddChild(margin);

        var center = new CenterContainer { MouseFilter = Control.MouseFilterEnum.Ignore };
        margin.AddChild(center);

        var panel = new PanelContainer();
        var style = new StyleBoxFlat
        {
            BgColor = new Color(0.06f, 0.10f, 0.14f, 0.90f),
            BorderColor = new Color(0.86f, 0.72f, 0.40f, 0.85f),
            CornerRadiusTopLeft = 6, CornerRadiusTopRight = 6,
            CornerRadiusBottomLeft = 6, CornerRadiusBottomRight = 6,
            ContentMarginLeft = 14, ContentMarginRight = 14,
            ContentMarginTop = 6, ContentMarginBottom = 6,
        };
        style.SetBorderWidthAll(1);
        panel.AddThemeStyleboxOverride("panel", style);

        var row = new HBoxContainer();
        row.AddThemeConstantOverride("separation", 10);
        panel.AddChild(row);

        var info = new Label { Text = FormatBannerText(floor, label, advisorStatus) };
        info.AddThemeFontSizeOverride("font_size", 14);
        info.AddThemeColorOverride("font_color", new Color(0.95f, 0.85f, 0.56f));
        row.AddChild(info);
        _hudBannerInfoLabel = info;

        var retryBtn = new Button { Text = "重新练习" };
        retryBtn.AddThemeFontSizeOverride("font_size", 13);
        retryBtn.Pressed += RestartLastTarget;
        row.AddChild(retryBtn);

        var exitBtn = new Button { Text = "退出练习" };
        exitBtn.AddThemeFontSizeOverride("font_size", 13);
        exitBtn.Pressed += ExitToMainMenu;
        row.AddChild(exitBtn);

        center.AddChild(panel);
        _hudBanner = layer;
    }

    private static void ShowErrorDialog(string targetLabel, string detail)
    {
        RemoveLayer(ref _errorDialog);
        var host = NGame.Instance;
        if (host is null || !GodotObject.IsInstanceValid(host)) return;

        var layer = new CanvasLayer { Layer = 130 };
        host.AddChild(layer);

        var backdrop = new ColorRect
        {
            Color = new Color(0.02f, 0.04f, 0.06f, 0.72f),
            MouseFilter = Control.MouseFilterEnum.Stop,
        };
        backdrop.SetAnchorsAndOffsetsPreset(Control.LayoutPreset.FullRect);
        layer.AddChild(backdrop);

        var center = new CenterContainer { MouseFilter = Control.MouseFilterEnum.Ignore };
        center.SetAnchorsAndOffsetsPreset(Control.LayoutPreset.FullRect);
        layer.AddChild(center);

        var panel = new PanelContainer { CustomMinimumSize = new Vector2(520, 0) };
        var style = new StyleBoxFlat
        {
            BgColor = new Color(0.08f, 0.10f, 0.14f, 0.98f),
            BorderColor = new Color(0.92f, 0.42f, 0.36f, 0.95f),
            CornerRadiusTopLeft = 8, CornerRadiusTopRight = 8,
            CornerRadiusBottomLeft = 8, CornerRadiusBottomRight = 8,
            ContentMarginLeft = 24, ContentMarginRight = 24,
            ContentMarginTop = 20, ContentMarginBottom = 18,
        };
        style.SetBorderWidthAll(2);
        panel.AddThemeStyleboxOverride("panel", style);

        var box = new VBoxContainer();
        box.AddThemeConstantOverride("separation", 12);
        panel.AddChild(box);

        var title = new Label { Text = "回档重打未能完成" };
        title.AddThemeFontSizeOverride("font_size", 19);
        title.AddThemeColorOverride("font_color", new Color(0.96f, 0.50f, 0.44f));
        box.AddChild(title);

        if (!string.IsNullOrEmpty(targetLabel))
        {
            var sub = new Label { Text = $"目标节点：{targetLabel}" };
            sub.AddThemeFontSizeOverride("font_size", 14);
            sub.AddThemeColorOverride("font_color", new Color(0.92f, 0.84f, 0.58f));
            box.AddChild(sub);
        }

        var body = new Label
        {
            Text = PracticeSandbox.IsIsolated ? $"错误原因：{detail}" :
                $"错误原因：{detail}\n\n已解除练习隔离并清理临时存档，正式存档、云存档与历史战绩均未受影响。",
            AutowrapMode = TextServer.AutowrapMode.WordSmart,
        };
        body.AddThemeFontSizeOverride("font_size", 15);
        body.AddThemeColorOverride("font_color", new Color(0.90f, 0.92f, 0.95f));
        box.AddChild(body);

        var btnRow = new HBoxContainer { Alignment = BoxContainer.AlignmentMode.End };
        var okBtn = new Button { Text = "确定", CustomMinimumSize = new Vector2(96, 34) };
        okBtn.AddThemeFontSizeOverride("font_size", 15);
        okBtn.Pressed += () => RemoveLayer(ref _errorDialog);
        btnRow.AddChild(okBtn);
        box.AddChild(btnRow);

        center.AddChild(panel);
        _errorDialog = layer;
    }

    private static async void ShowToast(string text, Color color)
    {
        var host = NGame.Instance;
        if (host is null || !GodotObject.IsInstanceValid(host)) return;
        var layer = new CanvasLayer { Layer = 125 };
        host.AddChild(layer);
        var margin = new MarginContainer { MouseFilter = Control.MouseFilterEnum.Ignore };
        margin.SetAnchorsAndOffsetsPreset(Control.LayoutPreset.TopWide);
        margin.AddThemeConstantOverride("margin_top", 46);
        layer.AddChild(margin);
        var center = new CenterContainer { MouseFilter = Control.MouseFilterEnum.Ignore };
        margin.AddChild(center);

        var panel = new PanelContainer { MouseFilter = Control.MouseFilterEnum.Ignore };
        var style = new StyleBoxFlat
        {
            BgColor = new Color(0.06f, 0.10f, 0.14f, 0.94f),
            BorderColor = color,
            CornerRadiusTopLeft = 6, CornerRadiusTopRight = 6,
            CornerRadiusBottomLeft = 6, CornerRadiusBottomRight = 6,
            ContentMarginLeft = 16, ContentMarginRight = 16,
            ContentMarginTop = 8, ContentMarginBottom = 8,
        };
        style.SetBorderWidthAll(1);
        panel.AddThemeStyleboxOverride("panel", style);
        var lbl = new Label { Text = text, MouseFilter = Control.MouseFilterEnum.Ignore };
        lbl.AddThemeFontSizeOverride("font_size", 14);
        lbl.AddThemeColorOverride("font_color", color);
        panel.AddChild(lbl);
        center.AddChild(panel);

        try { await Task.Delay(3000); } catch { }
        Callable.From(() =>
        {
            if (GodotObject.IsInstanceValid(layer)) layer.QueueFree();
        }).CallDeferred();
    }

    private static void RemoveLayer(ref CanvasLayer? layer)
    {
        if (layer is not null && GodotObject.IsInstanceValid(layer))
            layer.QueueFree();
        layer = null;
    }

    private static string GetString(JsonElement el, string prop) =>
        el.ValueKind == JsonValueKind.Object && el.TryGetProperty(prop, out var v) && v.ValueKind == JsonValueKind.String
            ? (v.GetString() ?? "")
            : "";

    private static int GetInt(JsonElement el, string prop, int fallback) =>
        el.ValueKind == JsonValueKind.Object && el.TryGetProperty(prop, out var v) && v.ValueKind == JsonValueKind.Number && v.TryGetInt32(out var i)
            ? i
            : fallback;
}
