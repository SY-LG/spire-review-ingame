using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Channels;
using System.Threading.Tasks;
using Godot;
using HarmonyLib;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Multiplayer;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Entities.Potions;
using MegaCrit.Sts2.Core.GameActions;
using MegaCrit.Sts2.Core.GameActions.Multiplayer;
using MegaCrit.Sts2.Core.Hooks;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Multiplayer.Game;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;
using SpireAdvisor.Net;
using SpireReview.Protocol;

namespace SpireReviewInGame;

/// <summary>
/// Records the actually committed player combat actions in execution order so
/// SpireHost can deterministically replay player baselines without relying on .mcr
/// files or suffering from fast-input RequestEnqueue drift.
/// </summary>
internal sealed class CombatActionRecorder : IDisposable
{
    private const string PatchId = "SpireReview.CombatActions";
    private const int SchemaVersion = 3;
    private static CombatActionRecorder? _active;

    private readonly Harmony _harmony = new(PatchId);
    private readonly string _path;
    private readonly Channel<string> _pending = Channel.CreateUnbounded<string>(
        new UnboundedChannelOptions { SingleReader = true });
    private readonly Task _writer;
    private readonly object _gate = new();
    private readonly ConditionalWeakTable<GameAction, object> _hookedActions = new();
    private readonly ConditionalWeakTable<CardModel, int[]> _preSpendEnergy = new();
    private readonly string _instance = Guid.NewGuid().ToString("N");
    private int _disposed;
    private volatile bool _enabled = true;

    public bool Enabled
    {
        get => _enabled;
        set => _enabled = value;
    }

    private string _session = "";
    private long _serial;
    private string _attemptId = "";
    private int _combatIndex;
    private long _seq;
    private PlayerChoiceSynchronizer? _boundChoiceSync;
    private CombatRelicRecorder? _bar;

    private static readonly FieldInfo? StartTimeField =
        AccessTools.Field(typeof(RunManager), "_startTime");
    private static readonly PropertyInfo? CombatCardIndexProp =
        AccessTools.Property(typeof(NetCombatCard), "CombatCardIndex");
    private static readonly FieldInfo? CombatCardIndexField =
        AccessTools.Field(typeof(NetCombatCard), "CombatCardIndex");
    private static readonly FieldInfo? DiscardPlayerField =
        AccessTools.Field(typeof(DiscardPotionGameAction), "_player");
    private static readonly FieldInfo? DiscardSlotField =
        AccessTools.Field(typeof(DiscardPotionGameAction), "_potionSlotIndex");

    public CombatActionRecorder(string directory)
    {
        if (Interlocked.CompareExchange(ref _active, this, null) is not null)
            throw new InvalidOperationException("已有战斗动作录制器正在运行。");
        Directory.CreateDirectory(directory);
        _path = Path.Combine(directory, "combat-actions.jsonl");
        _writer = Task.Run(WritePending);
        try
        {
            PatchAll();
            CombatManager.Instance.CombatSetUp += OnCombatSetUp;
            CombatManager.Instance.CombatBegan += OnCombatBegan;
            CombatManager.Instance.CombatWon += OnCombatWon;
            CombatManager.Instance.CombatEnded += OnCombatEnded;
            TryBindChoiceSync();
        }
        catch
        {
            Dispose();
            throw;
        }
    }

    public string Status => "战斗动作录制中";

    private void PatchAll()
    {
        var post = AccessTools.Method(typeof(AdvisorClient), nameof(AdvisorClient.Post));
        if (post is not null)
            _harmony.Patch(post, prefix: new HarmonyMethod(typeof(CombatActionRecorder), nameof(FramePrefix)));

        var draw = AccessTools.Method(typeof(Hook), nameof(Hook.AfterModifyingHandDraw));
        if (draw is not null)
            _harmony.Patch(draw, prefix: new HarmonyMethod(typeof(CombatActionRecorder), nameof(HandDrawPrefix)));

        var launch = AccessTools.Method(typeof(RunManager), nameof(RunManager.Launch));
        if (launch is not null)
            _harmony.Patch(launch, postfix: new HarmonyMethod(typeof(CombatActionRecorder), nameof(RunLaunchPostfix)));

        var onPlay = AccessTools.Method(typeof(CardModel), nameof(CardModel.OnPlayWrapper));
        if (onPlay is null)
            throw new MissingMethodException("找不到 CardModel.OnPlayWrapper。");
        _harmony.Patch(onPlay, prefix: new HarmonyMethod(typeof(CombatActionRecorder), nameof(OnPlayPrefix)));

        var spend = AccessTools.Method(typeof(CardModel), "SpendResources");
        if (spend is not null)
            _harmony.Patch(spend, prefix: new HarmonyMethod(typeof(CombatActionRecorder), nameof(SpendResourcesPrefix)));

        var onPotion = AccessTools.Method(typeof(PotionModel), nameof(PotionModel.OnUseWrapper));
        if (onPotion is null)
            throw new MissingMethodException("找不到 PotionModel.OnUseWrapper。");
        _harmony.Patch(onPotion, prefix: new HarmonyMethod(typeof(CombatActionRecorder), nameof(OnPotionUsePrefix)));

        var enqueue = AccessTools.Method(typeof(ActionQueueSynchronizer), nameof(ActionQueueSynchronizer.RequestEnqueue));
        if (enqueue is null)
            throw new MissingMethodException("找不到 ActionQueueSynchronizer.RequestEnqueue。");
        _harmony.Patch(enqueue, prefix: new HarmonyMethod(typeof(CombatActionRecorder), nameof(RequestEnqueuePrefix)));
    }

    private void TryBindChoiceSync()
    {
        var sync = RunManager.Instance?.PlayerChoiceSynchronizer;
        if (sync is null || ReferenceEquals(sync, _boundChoiceSync))
            return;
        if (_boundChoiceSync is not null)
            _boundChoiceSync.PlayerChoiceReceived -= OnPlayerChoiceReceived;
        _boundChoiceSync = sync;
        _boundChoiceSync.PlayerChoiceReceived += OnPlayerChoiceReceived;
    }

    private static void RunLaunchPostfix() => Volatile.Read(ref _active)?.OnRunLaunched();

    private void OnRunLaunched()
    {
        StopRelics();
        lock (_gate)
        {
            _attemptId = "";
            _combatIndex = 0;
            _seq = 0;
        }
        TryBindChoiceSync();
    }

    private static void HandDrawPrefix(ICombatState __0, IEnumerable<AbstractModel> __1)
    {
        var recorder = Volatile.Read(ref _active);
        if (recorder is { Enabled: true, _bar: { } bar } && !PracticeSandbox.IsIsolated &&
            __1 is IReadOnlyCollection<AbstractModel> modifiers)
            Safe(() => bar.HandDrawModified(__0, modifiers));
    }

    private static void FramePrefix(Request __0)
    {
        var recorder = Volatile.Read(ref _active);
        if (recorder is null || PracticeSandbox.IsIsolated || __0.Frame.Length < 144 || (string?)__0.Header["op"] != "infer")
            return;
        recorder._session = (string?)__0.Header["game"] ?? "";
        recorder._serial = __0.Serial;
        if (recorder._enabled && recorder._bar != null && recorder._attemptId.Length != 0)
            Safe(recorder.RecordRelicChanges);
    }

    private void StopRelics()
    {
        _bar?.Dispose();
        _bar = null;
    }

    private void OnCombatSetUp(CombatState combat) => Safe(() =>
    {
        StopRelics();
        if (_enabled && !PracticeSandbox.IsIsolated && combat.Players.Count == 1)
            _bar = new CombatRelicRecorder(combat, combat.Players[0]);
    });

    private void RecordRelicChanges()
    {
        if (_session.Length == 0 || _serial <= 0 || _bar?.TakeEvents() is not { } changes) return;
        var manager = RunManager.Instance;
        var run = manager?.DebugOnlyGetState();
        if (run == null) return;
        WriteRecord(new
        {
            schema = SchemaVersion, type = "relic_bar", attempt = _attemptId,
            seed = run.Rng.StringSeed, start = RunStarted(manager), floor = run.TotalFloor,
            session = _session, serial = _serial, events = changes
        });
    }

    private void OnCombatBegan(CombatState combat)
    {
        Safe(() =>
        {
            if (!_enabled || PracticeSandbox.IsIsolated)
                return;
            var manager = RunManager.Instance;
            var run = manager?.DebugOnlyGetState();
            if (run is null || run.Players.Count != 1)
                return;
            TryBindChoiceSync();
            var player = run.Players[0];
            string attempt;
            int index;
            lock (_gate)
            {
                _attemptId = Guid.NewGuid().ToString("N");
                _combatIndex++;
                _seq = 0;
                attempt = _attemptId;
                index = _combatIndex;
            }
            var preCombatSession = _session;
            var preCombatSerial = _serial;
            // Clear stale previous-room serial so fast T1 inputs before Advisor's first combat frame
            // do not inherit a non-combat / prior-room serial.
            _serial = 0;
            RelicEvidence? evidence = null;
            try { evidence = RelicEvidence.Capture(player); } catch { }
            object? relicStart = null;
            Safe(() => relicStart = _bar?.Begin(combat));
            WriteRecord(new
            {
                schema = SchemaVersion,
                type = "combat_begin",
                instance = _instance,
                attempt,
                combat = index,
                seed = run.Rng.StringSeed,
                start = RunStarted(manager),
                act = run.CurrentActIndex,
                floor = run.TotalFloor,
                hp = player.Creature.CurrentHp,
                maxHp = player.Creature.MaxHp,
                gold = player.Gold,
                session = preCombatSession,
                serial = preCombatSerial,
                time = DateTime.UtcNow.Ticks,
                relicEvidence = evidence,
                relicStart,
            });
        });
    }

    private void OnCombatWon(CombatRoom _) => RecordCombatEnd(won: true);

    private void OnCombatEnded(CombatRoom _) => RecordCombatEnd(won: false);

    private void RecordCombatEnd(bool won)
    {
        StopRelics();
        Safe(() =>
        {
            if (!_enabled)
                return;
            string attempt;
            int index;
            lock (_gate)
            {
                if (string.IsNullOrEmpty(_attemptId))
                    return;
                attempt = _attemptId;
                index = _combatIndex;
                // Close attempt immediately on first authoritative end event (CombatWon fires before CombatEnded)
                _attemptId = "";
            }
            var manager = RunManager.Instance;
            var run = manager?.DebugOnlyGetState();
            var player = run?.Players.Count == 1 ? run.Players[0] : null;
            var combat = CombatManager.Instance.DebugOnlyGetState();
            RelicEvidence? evidence = null;
            try { if (player is not null) evidence = RelicEvidence.Capture(player); } catch { }
            WriteRecord(new
            {
                schema = SchemaVersion,
                type = "combat_end",
                instance = _instance,
                attempt,
                combat = index,
                won,
                seed = run?.Rng.StringSeed ?? "",
                start = RunStarted(manager),
                act = run?.CurrentActIndex ?? -1,
                floor = run?.TotalFloor ?? -1,
                round = combat?.RoundNumber ?? 0,
                hp = player?.Creature.CurrentHp ?? -1,
                maxHp = player?.Creature.MaxHp ?? -1,
                gold = player?.Gold ?? -1,
                session = _session,
                serial = _serial,
                time = DateTime.UtcNow.Ticks,
                relicEvidence = evidence,
            });
        });
    }

    private static void SpendResourcesPrefix(CardModel __instance)
    {
        var recorder = Volatile.Read(ref _active);
        if (recorder is null || !recorder._enabled)
            return;
        Safe(() =>
        {
            var run = RunManager.Instance?.DebugOnlyGetState();
            var player = run?.Players.Count == 1 ? run.Players[0] : null;
            var pcs = player?.PlayerCombatState;
            if (player is null || pcs is null) return;
            recorder._preSpendEnergy.Remove(__instance);
            recorder._preSpendEnergy.Add(__instance, new[] { pcs.Energy, player.Creature.Block });
        });
    }

    private static void OnPlayPrefix(CardModel __instance, PlayerChoiceContext choiceContext, bool isAutoPlay)
    {
        if (isAutoPlay || choiceContext is not GameActionPlayerChoiceContext { Action: PlayCardAction play })
            return;
        if (!ReferenceEquals(play.NetCombatCard.ToCardModelOrNull(), __instance))
            return;
        Volatile.Read(ref _active)?.RecordCardPlay(__instance, play);
    }

    private void RecordCardPlay(CardModel card, PlayCardAction play)
    {
        Safe(() =>
        {
            var manager = RunManager.Instance;
            var run = manager?.DebugOnlyGetState();
            var combat = CombatManager.Instance.DebugOnlyGetState();
            if (run is null || run.Players.Count != 1 || combat is null)
                return;
            var player = run.Players[0];
            var pcs = player.PlayerCombatState;
            var handPos = pcs?.Hand?.Cards is { } hand ? IndexOfReference(hand, card) : -1;
            int preEnergy = -1;
            int preBlock = -1;
            if (_preSpendEnergy.TryGetValue(card, out var pe))
            {
                if (pe.Length > 0) preEnergy = pe[0];
                if (pe.Length > 1) preBlock = pe[1];
            }
            _preSpendEnergy.Remove(card);
            var (targetModel, targetSlot, targetEnemyPos) = DescribeTarget(combat, play.TargetId);
            WriteAction("play_card", run, combat, player, new
            {
                cardId = card.Id.Entry,
                upgradeLevel = card.CurrentUpgradeLevel,
                handPos,
                cardInstanceId = GetCombatCardIndex(play.NetCombatCard),
                targetCombatId = play.TargetId,
                targetModel,
                targetSlot,
                targetEnemyPos,
            }, preEnergy, preBlock);
        });
    }

    private static void OnPotionUsePrefix(PotionModel __instance, PlayerChoiceContext choiceContext, Creature? target)
    {
        if (!CombatManager.Instance.IsInProgress)
            return;
        if (__instance.Usage == PotionUsage.Automatic)
            return;
        if (choiceContext is not GameActionPlayerChoiceContext { Action: UsePotionAction })
            return;
        Volatile.Read(ref _active)?.RecordPotionUse(__instance, target);
    }

    private void RecordPotionUse(PotionModel potion, Creature? target)
    {
        Safe(() =>
        {
            var manager = RunManager.Instance;
            var run = manager?.DebugOnlyGetState();
            var combat = CombatManager.Instance.DebugOnlyGetState();
            if (run is null || run.Players.Count != 1 || combat is null)
                return;
            var player = run.Players[0];
            var slot = -1;
            for (var i = 0; i < player.PotionSlots.Count; i++)
            {
                if (ReferenceEquals(player.PotionSlots[i], potion))
                {
                    slot = i;
                    break;
                }
            }
            var (targetModel, targetSlot, targetEnemyPos) = DescribeTarget(combat, target?.CombatId);
            WriteAction("use_potion", run, combat, player, new
            {
                potionId = potion.Id.Entry,
                slot,
                targetCombatId = target?.CombatId,
                targetModel,
                targetSlot,
                targetEnemyPos,
            });
        });
    }

    private static void RequestEnqueuePrefix(GameAction action)
    {
        Volatile.Read(ref _active)?.HookQueuedAction(action);
    }

    private void HookQueuedAction(GameAction action)
    {
        Safe(() =>
        {
            if (action is not (EndPlayerTurnAction or DiscardPotionGameAction))
                return;
            if (!CombatManager.Instance.IsInProgress)
                return;
            lock (_gate)
            {
                if (_hookedActions.TryGetValue(action, out _))
                    return;
                _hookedActions.Add(action, new object());
            }
            if (action is EndPlayerTurnAction)
            {
                action.BeforeExecuted += _ => Safe(RecordEndTurn);
            }
            else if (action is DiscardPotionGameAction discard)
            {
                var slot = DiscardSlotField?.GetValue(discard) is uint idx ? (int)idx : -1;
                var player = DiscardPlayerField?.GetValue(discard) as Player;
                var potionId = slot >= 0 && player is not null ? (player.GetPotionAtSlotIndex(slot)?.Id.Entry ?? "") : "";
                action.BeforeExecuted += _ => Safe(() => RecordDiscardPotion(slot, potionId));
            }
        });
    }

    private void RecordEndTurn()
    {
        var manager = RunManager.Instance;
        var run = manager?.DebugOnlyGetState();
        var combat = CombatManager.Instance.DebugOnlyGetState();
        if (run is null || run.Players.Count != 1 || combat is null)
            return;
        WriteAction("end_turn", run, combat, run.Players[0], null);
    }

    private void RecordDiscardPotion(int slot, string potionId)
    {
        var manager = RunManager.Instance;
        var run = manager?.DebugOnlyGetState();
        var combat = CombatManager.Instance.DebugOnlyGetState();
        if (run is null || run.Players.Count != 1 || combat is null)
            return;
        WriteAction("discard_potion", run, combat, run.Players[0], new { slot, potionId });
    }

    private void OnPlayerChoiceReceived(Player player, uint choiceId, NetPlayerChoiceResult result)
    {
        Safe(() =>
        {
            if (!CombatManager.Instance.IsInProgress)
                return;
            var combat = CombatManager.Instance.DebugOnlyGetState();
            var run = RunManager.Instance?.DebugOnlyGetState();
            if (combat is null || run is null || run.Players.Count != 1)
                return;
            if (!ReferenceEquals(player, run.Players[0]))
                return;
            var pcs = player.PlayerCombatState;
            var combatCards = result.combatCards?.Select(netCard => DescribeCombatCard(netCard, pcs)).ToArray();
            var canonicalCards = result.canonicalCards?.Select(c => c.Id.Entry).ToArray();
            var deckCards = result.deckCards?.Select(c => new { deckIndex = c.DeckIndex }).ToArray();
            WriteAction("choice_result", run, combat, player, new
            {
                choiceId,
                choiceType = result.type.ToString(),
                indexes = result.indexes,
                combatCards,
                canonicalCards,
                deckCards,
            });
        });
    }

    private void WriteAction(string verb, RunState run, CombatState combat, Player player, object? payload, int preEnergy = -1, int preBlock = -1)
    {
        if (!_enabled || PracticeSandbox.IsIsolated)
            return;
        string attempt;
        int index;
        long seq;
        lock (_gate)
        {
            if (string.IsNullOrEmpty(_attemptId))
                return;
            attempt = _attemptId;
            index = _combatIndex;
            seq = ++_seq;
        }
        var pcs = player.PlayerCombatState;
        WriteRecord(new
        {
            schema = SchemaVersion,
            type = "action",
            instance = _instance,
            attempt,
            combat = index,
            seq,
            verb,
            seed = run.Rng.StringSeed,
            start = RunStarted(RunManager.Instance),
            act = run.CurrentActIndex,
            floor = run.TotalFloor,
            round = combat.RoundNumber,
            hp = player.Creature.CurrentHp,
            block = player.Creature.Block,
            energy = pcs?.Energy ?? 0,
            preEnergy,
            preBlock,
            session = _session,
            serial = _serial,
            time = DateTime.UtcNow.Ticks,
            data = payload,
        });
    }

    private static object DescribeCombatCard(NetCombatCard netCard, PlayerCombatState? pcs)
    {
        var model = netCard.ToCardModelOrNull();
        string pile = "";
        int pilePos = -1;
        if (model is not null && pcs is not null)
        {
            (pile, pilePos) = LocateCardInPiles(model, pcs);
        }
        return new
        {
            instance = GetCombatCardIndex(netCard),
            cardId = model?.Id.Entry ?? "",
            upgradeLevel = model?.CurrentUpgradeLevel ?? 0,
            pile,
            pilePos,
        };
    }

    private static (string Pile, int Pos) LocateCardInPiles(CardModel card, PlayerCombatState pcs)
    {
        if (pcs.Hand?.Cards is { } hand)
        {
            var idx = IndexOfReference(hand, card);
            if (idx >= 0) return ("hand", idx);
        }
        if (pcs.DrawPile?.Cards is { } draw)
        {
            var idx = IndexOfReference(draw, card);
            if (idx >= 0) return ("draw", idx);
        }
        if (pcs.DiscardPile?.Cards is { } discard)
        {
            var idx = IndexOfReference(discard, card);
            if (idx >= 0) return ("discard", idx);
        }
        if (pcs.ExhaustPile?.Cards is { } exhaust)
        {
            var idx = IndexOfReference(exhaust, card);
            if (idx >= 0) return ("exhaust", idx);
        }
        return ("", -1);
    }

    private static (string? Model, string? Slot, int EnemyPos) DescribeTarget(CombatState combat, uint? targetId)
    {
        if (targetId is null)
            return (null, null, -1);
        var enemies = combat.Enemies;
        for (var i = 0; i < enemies.Count; i++)
        {
            if (enemies[i].CombatId == targetId.Value)
                return (enemies[i].ModelId.Entry, enemies[i].SlotName, i);
        }
        var allies = combat.Allies;
        for (var i = 0; i < allies.Count; i++)
        {
            if (allies[i].CombatId == targetId.Value)
                return (allies[i].ModelId?.Entry, allies[i].SlotName, -1);
        }
        return (null, null, -1);
    }

    private static int IndexOfReference<T>(IReadOnlyList<T> items, T target) where T : class
    {
        for (var i = 0; i < items.Count; i++)
        {
            if (ReferenceEquals(items[i], target))
                return i;
        }
        return -1;
    }

    private static uint GetCombatCardIndex(NetCombatCard netCard)
    {
        if (CombatCardIndexProp is not null && CombatCardIndexProp.GetValue(netCard) is uint p)
            return p;
        if (CombatCardIndexField is not null && CombatCardIndexField.GetValue(netCard) is uint f)
            return f;
        return 0;
    }

    private static long RunStarted(RunManager? manager)
    {
        if (manager is null || StartTimeField is null)
            return 0;
        return StartTimeField.GetValue(manager) is long value ? value : 0;
    }

    private void WriteRecord(object record)
    {
        if (Volatile.Read(ref _disposed) != 0)
            return;
        _pending.Writer.TryWrite(JsonSerializer.Serialize(record));
    }

    private async Task WritePending()
    {
        try
        {
            await foreach (var line in _pending.Reader.ReadAllAsync().ConfigureAwait(false))
            {
                await File.AppendAllTextAsync(_path, line + "\n", Encoding.UTF8).ConfigureAwait(false);
            }
        }
        catch (Exception error)
        {
            GD.PushWarning("[SpireReview] 战斗动作写入失败：" + error.Message);
        }
    }

    private static void Safe(Action operation)
    {
        try { operation(); }
        catch (Exception error)
        {
            GD.PushWarning("[SpireReview] 战斗动作记录异常：" + error.Message);
        }
    }

    public void Dispose()
    {
        if (Interlocked.Exchange(ref _disposed, 1) != 0)
            return;
        Interlocked.CompareExchange(ref _active, null, this);
        try
        {
            CombatManager.Instance.CombatSetUp -= OnCombatSetUp;
            StopRelics();
            CombatManager.Instance.CombatBegan -= OnCombatBegan;
            CombatManager.Instance.CombatWon -= OnCombatWon;
            CombatManager.Instance.CombatEnded -= OnCombatEnded;
        }
        catch { }
        if (_boundChoiceSync is not null)
        {
            try { _boundChoiceSync.PlayerChoiceReceived -= OnPlayerChoiceReceived; } catch { }
            _boundChoiceSync = null;
        }
        _harmony.UnpatchAll(PatchId);
        _pending.Writer.TryComplete();
        try { _writer.Wait(TimeSpan.FromSeconds(2)); } catch { }
    }
}
