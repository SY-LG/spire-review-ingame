using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using HarmonyLib;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Commands;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Merchant;
using MegaCrit.Sts2.Core.Entities.Models;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Events;
using MegaCrit.Sts2.Core.Events.Custom.CrystalSphereEvent;
using MegaCrit.Sts2.Core.GameActions;
using MegaCrit.Sts2.Core.GameActions.Multiplayer;
using MegaCrit.Sts2.Core.Map;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Multiplayer.Game;
using MegaCrit.Sts2.Core.Rewards;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;

namespace SpireReviewInGame;

/// <summary>
/// Observe native single-player decisions. Capture position, target and price before
/// the game mutates them, then publish only the operation the game accepted.
/// </summary>
internal sealed class RoomActionRecorder : IDisposable
{
    private const string PatchId = "SpireReview.RoomActions";
    private readonly Harmony _harmony = new(PatchId);
    private static readonly AsyncLocal<Pending?> Active = new();
    private static readonly AsyncLocal<RewardSelection?> ActiveReward = new();
    private static RoomActionRecorder? _instance;
    private static readonly System.Reflection.MethodInfo DisableOnChosen =
        AccessTools.PropertyGetter(typeof(EventOption), "DisableOnChosen");

    private sealed record Card(string id, int upgrade, int? deckIndex);
    private sealed record GridChoice(Task<IEnumerable<CardModel>> Selection, Dictionary<CardModel, Card> Offers);
    private sealed record RewardSelection(Reward Reward, List<Card> Cards);

    // Each operation has its own context across await. The calling UI regains
    // the outer context when the method returns its Task, even if still pending.
    private sealed class Pending(RunJournal.Stamp stamp, string kind, int pos, string id)
    {
        internal RunJournal.Stamp Stamp = stamp;
        internal readonly string Kind = kind;
        internal readonly int Pos = pos;
        internal readonly string Id = id;
        internal readonly Pending? Parent = Active.Value;
        internal readonly List<Card> Cards = new();
        internal List<GridChoice>? Grids;
        internal int? Price;
        internal string? EventId, RelicId, HistoryKey;
        internal EventOption? Option;
        internal PotionAction? Potion;
        internal IReadOnlyList<IReadOnlyList<CardModel>>? Bundles;
        internal List<(Pending Choice, Task<IEnumerable<CardModel>> Result)>? BundleChildren;
        internal bool CanSkip, Closed;
        internal int? BundleIndex;
    }

    public RoomActionRecorder()
    {
        if (Interlocked.CompareExchange(ref _instance, this, null) != null)
            throw new InvalidOperationException("已有房间动作录制器正在运行。");
        try
        {
            Patch(typeof(MerchantSynchronizer), nameof(MerchantSynchronizer.PurchaseLocalEntry), nameof(Shop));
            Patch(typeof(RestSiteSynchronizer), nameof(RestSiteSynchronizer.ChooseLocalOption), nameof(Rest));
            Patch(typeof(EventOption), nameof(EventOption.Chosen), nameof(Event));
            Patch(typeof(CardSelectCmd), nameof(CardSelectCmd.FromSimpleGrid), null, nameof(GridSelected));
            Patch(typeof(CardSelectCmd), nameof(CardSelectCmd.FromSimpleGridForRewards), null, nameof(GridSelected));
            Patch(typeof(CardSelectCmd), nameof(CardSelectCmd.FromChooseABundleScreen), nameof(Bundle));
            Patch(typeof(TreasureRoom), nameof(TreasureRoom.DoNormalRewards), nameof(Chest));
            Patch(typeof(DiscardPotionGameAction), "ExecuteAction", nameof(DiscardPotion));
            Patch(typeof(UsePotionAction), "ExecuteAction", nameof(UsePotion));
            Patch(typeof(PlayerChoiceSynchronizer), nameof(PlayerChoiceSynchronizer.SyncLocalChoice), null, nameof(Choice));
            _harmony.Patch(AccessTools.Method(typeof(RewardsSetSynchronizer),
                    nameof(RewardsSetSynchronizer.SelectLocalReward), new[] { typeof(Reward) }),
                prefix: new HarmonyMethod(typeof(RoomActionRecorder), nameof(BeginReward)),
                finalizer: new HarmonyMethod(typeof(RoomActionRecorder), nameof(EndReward)));
            Patch(typeof(RunState), nameof(RunState.AddVisitedMapCoord), nameof(Travel), nameof(Traveled));
            Patch(typeof(TreasureRoomRelicSynchronizer), nameof(TreasureRoomRelicSynchronizer.OnPicked),
                nameof(Pick), nameof(Picked));
        }
        catch
        {
            Dispose();
            throw;
        }
        // This minigame is optional. A change in its API must not disable
        // recording in unrelated rooms on a game update.
        try { PatchCrystal(); }
        catch (Exception e)
        {
            Godot.GD.PushWarning("[SpireReview] 无法录制水晶球操作：" + e.Message);
        }
    }

    [System.Runtime.CompilerServices.MethodImpl(System.Runtime.CompilerServices.MethodImplOptions.NoInlining)]
    private void PatchCrystal() => Patch(typeof(CrystalSphereMinigame), nameof(CrystalSphereMinigame.CellClicked),
        nameof(Crystal), nameof(Clicked));

    private void Patch(Type type, string method, string? prefix, string? postfix = null)
    {
        var original = AccessTools.Method(type, method) ?? throw new MissingMethodException(type.FullName, method);
        HarmonyMethod Hook(string name) => new(typeof(RoomActionRecorder), name);
        _harmony.Patch(original, prefix: prefix == null ? null : Hook(prefix),
            postfix: postfix == null ? null : Hook(postfix), finalizer: postfix == null ? Hook(nameof(Returned)) : null);
    }

    public void Dispose()
    {
        if (Interlocked.CompareExchange(ref _instance, null, this) != this) return;
        _harmony.UnpatchAll(PatchId);
    }

    private static bool Recording => _instance != null && !PracticeSandbox.IsIsolated &&
        RunJournal.IsRecording && !CombatManager.Instance.IsInProgress;

    private static void Failed(string kind, Exception error, RunJournal.Stamp? stamp = null)
    {
        try { RunJournal.Gap($"{kind}: {error.GetType().Name}", stamp); }
        catch { /* A recorder failure must never change a game result. */ }
    }

    private static int Position<T>(IReadOnlyList<T> entries, T item) where T : class
    {
        for (int i = 0; i < entries.Count; ++i)
            if (ReferenceEquals(entries[i], item)) return i;
        throw new InvalidOperationException("无法定位游戏已选中的对象。");
    }

    private static void Shop(MerchantSynchronizer __instance, MerchantEntry __0, out Pending? __state)
    {
        __state = null;
        try
        {
            if (!Recording || !__0.IsStocked || RunJournal.Capture() is not { } stamp) return;
            var id = __0 switch
            {
                MerchantCardEntry card => card.CreationResult?.Card?.Id.Entry,
                MerchantRelicEntry relic => relic.Model?.Id.Entry,
                MerchantPotionEntry potion => potion.Model?.Id.Entry,
                MerchantCardRemovalEntry => "CARD_REMOVAL",
                BlitzMerchantEntry blitz => blitz.MerchantEntryType.ToString(),
                _ => null
            };
            int pos = Position(__instance.GetLocalInventory().AllEntries, __0);
            __state = Active.Value = new Pending(stamp, "SHOP", pos, id ?? "") { Price = __0.Cost };
        }
        catch (Exception e) { Failed("SHOP", e); }
    }

    private static void Rest(RestSiteSynchronizer __instance, int __0, out Pending? __state)
    {
        __state = null;
        try
        {
            if (!Recording) return;
            var options = __instance.GetLocalOptions();
            if ((uint)__0 >= (uint)options.Count || !options[__0].IsEnabled ||
                RunJournal.Capture() is not { } stamp) return;
            __state = Active.Value = new Pending(stamp, "REST", __0, options[__0].OptionId);
        }
        catch (Exception e) { Failed("REST", e); }
    }

    private static void Event(EventOption __instance, out Pending? __state)
    {
        __state = null;
        try
        {
            if (!Recording || __instance.IsLocked) return;
            // Some options allow multiple purchases. Only suppress repeats when
            // the game itself ignores another Chosen() call on that option.
            if (__instance.WasChosen && DisableOnChosen.Invoke(__instance, null) is true) return;
            var model = RunManager.Instance.EventSynchronizer.GetLocalEvent();
            // Only the button synthesized after completion is navigation.
            // A real IsProceed option (e.g. Trial's DOUBLE_DOWN) can have effects.
            if (model is null || model.IsFinished || RunJournal.Capture() is not { } stamp) return;
            int pos = Position(model.CurrentOptions, __instance);
            __state = Active.Value = new Pending(stamp, "EVENT", pos, __instance.TextKey)
            {
                EventId = model.Id.Entry, RelicId = __instance.Relic?.Id.Entry, Option = __instance,
                HistoryKey = __instance.HistoryName?.LocEntryKey ?? __instance.Title?.LocEntryKey
            };
        }
        catch (Exception e) { Failed("EVENT", e); }
    }

    // Grid selectors synchronize indices, not DeckCard choices. Keep the
    // actual selection task and the offers as presented, before the caller
    // applies any on-acquire effects. Only the accepted parent publishes it.
    private static void GridSelected(object __1, Task<IEnumerable<CardModel>> __result)
    {
        if (Active.Value is not { Closed: false, Kind: "EVENT" or "SHOP" or "REST" } parent ||
            ActiveReward.Value != null) return;
        try
        {
            if (!Recording) return;
            var offered = __1 is IEnumerable<CardCreationResult> generated
                ? generated.Select(entry => entry.Card) : (IEnumerable<CardModel>)__1;
            var snapshots = new Dictionary<CardModel, Card>(ReferenceEqualityComparer.Instance);
            foreach (var card in offered)
                snapshots[card] = new Card(card.Id.Entry, card.CurrentUpgradeLevel, null);
            (parent.Grids ??= new()).Add(new GridChoice(__result, snapshots));
        }
        catch (Exception e) { Failed(parent.Kind, e, parent.Stamp); }
    }

    private static void Bundle(IReadOnlyList<IReadOnlyList<CardModel>> __1, bool __2, out Pending? __state)
    {
        __state = null;
        try
        {
            if (!Recording || __1.Count == 0 || RunJournal.Capture() is not { } stamp) return;
            __state = Active.Value = new Pending(stamp, "BUNDLE", -1, "") { Bundles = __1, CanSkip = __2 };
        }
        catch (Exception e) { Failed("BUNDLE", e); }
    }

    private static void Chest(out Pending? __state)
    {
        __state = null;
        try
        {
            if (Recording && RunJournal.Capture() is { } stamp)
                __state = Active.Value = new Pending(stamp, "TREASURE", -1, "");
        }
        catch (Exception e) { Failed("TREASURE", e); }
    }

    private sealed record CrystalInput(RunJournal.Stamp Stamp, string Tool, int Divinations);

    private static void Crystal(CrystalSphereMinigame __instance, CrystalSphereCell __0, out CrystalInput? __state)
    {
        __state = null;
        try
        {
            if (!Recording || !__0.IsHidden || __instance.DivinationCount <= 0) return;
            // Only public information about the chosen cell. Never inspect
            // its hidden item or record individual reveals from a big click.
            var tool = __instance.CrystalSphereTool;
            if (tool is not (CrystalSphereMinigame.CrystalSphereToolType.Small or
                    CrystalSphereMinigame.CrystalSphereToolType.Big) ||
                !ReferenceEquals(__instance.cells[__0.X, __0.Y], __0)) return;
            if (RunJournal.Capture() is { } stamp)
                __state = new CrystalInput(stamp, tool.ToString(), __instance.DivinationCount);
        }
        catch (Exception e) { Failed("CRYSTAL", e); }
    }

    private static void Clicked(CrystalSphereMinigame __instance, CrystalSphereCell __0, CrystalInput? __state,
        Task __result, bool __runOriginal)
    {
        if (!__runOriginal || __state == null) return;
        // The counter is decremented before the first await. Check it now,
        // before later clicks can spend another charge during a reveal.
        try
        {
            if (__instance.DivinationCount == __state.Divinations - 1)
                _ = ConfirmCrystal(__state, __0, __result);
            else RunJournal.Gap("CRYSTAL: 占卜次数未按预期消耗", __state.Stamp);
        }
        catch (Exception e) { Failed("CRYSTAL", e, __state.Stamp); }
    }

    private static async Task ConfirmCrystal(CrystalInput click, CrystalSphereCell cell, Task operation)
    {
        try
        {
            await operation;
            if (_instance == null || PracticeSandbox.IsIsolated || !RunJournal.IsRecording) return;
            if (cell.IsHidden) RunJournal.Gap("CRYSTAL: 格子未翻开", click.Stamp);
            else RunJournal.Commit(click.Stamp, "CRYSTAL", "CRYSTAL_CLICK", new
            {
                x = cell.X, y = cell.Y, tool = click.Tool, divinations = click.Divinations
            });
        }
        catch (OperationCanceledException) when (operation.IsCanceled) { }
        catch (Exception e) { Failed("CRYSTAL", e, click.Stamp); }
    }

    // The belt is available across multiple room screens. Observe the game
    // action itself so automatic removals and scripted effects aren't inputs.
    private sealed record PotionAction(Player Owner, PotionModel Model, string Verb);

    private static void DiscardPotion(DiscardPotionGameAction __instance, Player ____player,
        uint ____potionSlotIndex, out Pending? __state) =>
        __state = BeginPotion(____player, ____potionSlotIndex, __instance.WasEnqueuedInCombat, "DISCARD_POTION");

    private static void UsePotion(UsePotionAction __instance, out Pending? __state) =>
        __state = BeginPotion(__instance.Player, __instance.PotionIndex, __instance.WasEnqueuedInCombat, "USE_POTION");

    private static Pending? BeginPotion(Player owner, uint slot, bool inCombat, string verb)
    {
        try
        {
            if (!inCombat && Recording && slot < owner.PotionSlots.Count &&
                owner.PotionSlots[(int)slot] is { } potion && RunJournal.Capture() is { } stamp)
                return Active.Value = new Pending(stamp, "POTION", (int)slot, potion.Id.Entry)
                {
                    Potion = new PotionAction(owner, potion, verb)
                };
        }
        catch (Exception e) { Failed("POTION", e); }
        return null;
    }

    // An event can open a reward set with its own deck selection. The reward
    // recorder owns its transaction and confirms whether the reward succeeded.
    private static void BeginReward(Reward __0, out RewardSelection? __state)
    {
        __state = ActiveReward.Value;
        try
        {
            if (Recording) ActiveReward.Value = new RewardSelection(__0, new List<Card>());
        }
        catch (Exception e) { Failed("REWARD", e); }
    }

    private static void EndReward(RewardSelection? __state) => ActiveReward.Value = __state;

    private static void Choice(Player __0, PlayerChoiceResult __2, bool __runOriginal)
    {
        var pending = Active.Value;
        var reward = ActiveReward.Value;
        if (!__runOriginal || (reward == null && pending is not { Closed: false })) return;
        try
        {
            if (!Recording) return;
            if (pending?.Bundles != null && __2.ChoiceType == PlayerChoiceType.Index)
            {
                // The selector opens before its OBS exists. Capture the cursor at
                // the actual choice, while the selected cards are still on offer.
                if (RunJournal.Capture() is not { } selection || selection.Stream != pending.Stamp.Stream)
                    return;
                pending.Stamp = selection;
                var index = __2.AsIndex();
                pending.BundleIndex = index;
                if ((uint)index < (uint)pending.Bundles.Count)
                    foreach (var c in pending.Bundles[index])
                        pending.Cards.Add(new Card(c.Id.Entry, c.CurrentUpgradeLevel, null));
            }
            else if (__2.ChoiceType == PlayerChoiceType.DeckCard)
            {
                var targets = reward?.Cards ?? (pending?.Kind is "SHOP" or "REST" or "EVENT" ? pending.Cards : null);
                if (targets == null) return;
                // SyncLocalChoice runs before upgrade/removal/transformation. A
                // duplicated card is identifiable by reference in the deck here.
                foreach (var card in __2.AsDeckCards())
                    targets.Add(new Card(card.Id.Entry, card.CurrentUpgradeLevel, Position(__0.Deck.Cards, card)));
                if (reward != null) RewardActionRecorder.Targets(reward.Reward, targets.ToArray());
            }
        }
        catch (Exception e) { Failed(reward != null ? "REWARD" : pending!.Kind, e, pending?.Stamp); }
    }

    // Harmony finalizers run on both synchronous throw and normal return.
    // Do not replace, block or swallow the game's Task or its exception.
    private static void Returned(Pending? __state, Task? __result, Exception? __exception, bool __runOriginal)
    {
        if (__state is null) return;
        Active.Value = __state.Parent;
        if (__exception != null)
            Failed(__state.Kind, __exception, __state.Stamp);
        else if (__runOriginal && __state.Bundles != null && __result is Task<IEnumerable<CardModel>> result &&
                 __state.Parent is { Closed: false, Kind: "EVENT" or "SHOP" or "REST" } parent &&
                 parent.Stamp.Stream == __state.Stamp.Stream)
        {
            // The selector returns cards, not a changed deck. The calling
            // option applies the cards after awaiting this Task. Its successful
            // completion is the commit boundary for both operations.
            (parent.BundleChildren ??= new()).Add((__state, result));
        }
        else if (__runOriginal && __result != null)
            _ = Observe(__state, __result);
    }

    private static void CommitBundle(Pending op, Task<IEnumerable<CardModel>> result, long? parent = null)
    {
        op.Closed = true;
        if (result.IsCanceled) return;
        if (!result.IsCompletedSuccessfully)
        {
            RunJournal.Gap("BUNDLE: 外层操作结束时选择尚未成功", op.Stamp);
            return;
        }
        var selected = result.Result.ToArray();
        if (op.BundleIndex is not int index)
        {
            // The game can abort before it even opens a selector.
            if (selected.Length != 0) RunJournal.Gap("BUNDLE: 未收到实际选择", op.Stamp);
            return;
        }
        if (index == -1 && op.CanSkip && selected.Length == 0)
            RunJournal.Commit(op.Stamp, op.Kind, "SKIP", new { }, parent);
        else if ((uint)index < (uint)op.Bundles!.Count && selected.Length == op.Cards.Count &&
                 selected.SequenceEqual(op.Bundles[index], ReferenceEqualityComparer.Instance))
            RunJournal.Commit(op.Stamp, op.Kind, "CHOOSE_OPTION", new { pos = index, cards = op.Cards.ToArray() }, parent);
        else RunJournal.Gap("BUNDLE: 选择与结算不符", op.Stamp);
    }

    private static async Task Observe(Pending op, Task operation)
    {
        try
        {
            await operation;
            if (operation is Task<bool> accepted && !accepted.Result) return;
            if (!RunJournal.IsRecording || PracticeSandbox.IsIsolated || _instance == null) return;
            if (op.Option is { WasChosen: false }) return;
            if (op.Potion is { } potion)
            {
                if (!potion.Owner.PotionSlots.Any(p => ReferenceEquals(p, potion.Model)))
                    RunJournal.Commit(op.Stamp, op.Kind, potion.Verb, new { slot = op.Pos, id = op.Id });
                return;
            }
            if (op.Kind == "TREASURE")
            {
                RunJournal.Commit(op.Stamp, op.Kind, "OPEN_CHEST", new { });
                return;
            }
            if (op.Bundles != null)
            {
                CommitBundle(op, (Task<IEnumerable<CardModel>>)operation);
                return;
            }
            if (string.IsNullOrEmpty(op.Id))
            {
                RunJournal.Gap($"{op.Kind}: 缺少选项标识", op.Stamp);
                return;
            }
            if (op.Grids != null)
                foreach (var grid in op.Grids)
                {
                    if (grid.Selection.IsCanceled) continue;
                    if (!grid.Selection.IsCompletedSuccessfully)
                    {
                        RunJournal.Gap(op.Kind + ": 无法确认选牌结果", op.Stamp);
                        return;
                    }
                    foreach (var picked in grid.Selection.Result)
                        op.Cards.Add(grid.Offers[picked]);
                }
            RunJournal.Commit(op.Stamp, op.Kind, "CHOOSE_OPTION", new
            {
                pos = op.Pos, id = op.Id, price = op.Price, eventId = op.EventId, relicId = op.RelicId,
                historyKey = op.HistoryKey, cards = op.Cards.ToArray()
            });
            if (op.BundleChildren != null)
                foreach (var child in op.BundleChildren)
                    CommitBundle(child.Choice, child.Result, op.Stamp.Id);
        }
        catch (OperationCanceledException) when (operation.IsCanceled) { }
        catch (Exception e) { Failed(op.Kind, e, op.Stamp); }
        finally { op.Closed = true; }
    }

    private static void Travel(RunState __instance, out RunJournal.Stamp? __state)
    {
        __state = null;
        try
        {
            if (Recording && __instance.TotalFloor > 0 && ReferenceEquals(RunManager.Instance.DebugOnlyGetState(), __instance))
                __state = RunJournal.Capture();
        }
        catch (Exception e) { Failed("MAP", e); }
    }

    private static void Traveled(MapCoord __0, RunJournal.Stamp? __state, bool __result, bool __runOriginal)
    {
        if (__state == null || !__runOriginal || !__result) return;
        try { RunJournal.Commit(__state, "MAP", "TRAVEL", new { __0.row, __0.col }); }
        catch (Exception e) { Failed("MAP", e, __state); }
    }

    // OnPicked executes the vote. In single-player an accepted pick advances
    // the round; a skip sets a flag until room exit and never awards a relic.
    private sealed record RelicVote(RunJournal.Stamp Stamp, int Round, int? Pos, string? Id);

    private static void Pick(TreasureRoomRelicSynchronizer __instance, int? __1, int __2,
        int ____currentRound, bool ____singleplayerSkipped, out RelicVote? __state)
    {
        __state = null;
        try
        {
            if (!Recording || __2 != ____currentRound || ____singleplayerSkipped ||
                __instance.CurrentRelics is not { Count: > 0 } relics) return;
            if (__1 is int index && (uint)index >= (uint)relics.Count) return;
            if (RunJournal.Capture() is { } stamp)
                __state = new RelicVote(stamp, __2, __1, __1 is int pos ? relics[pos].Id.Entry : null);
        }
        catch (Exception e) { Failed("TREASURE", e); }
    }

    private static void Picked(RelicVote? __state, int ____currentRound, bool ____singleplayerSkipped, bool __runOriginal)
    {
        if (!__runOriginal || __state == null) return;
        try
        {
            if (__state.Pos is int pos && ____currentRound > __state.Round)
                RunJournal.Commit(__state.Stamp, "TREASURE", "CHOOSE_OPTION", new { pos, id = __state.Id });
            else if (__state.Pos == null && ____singleplayerSkipped)
                RunJournal.Commit(__state.Stamp, "TREASURE", "SKIP", new { });
        }
        catch (Exception e) { Failed("TREASURE", e, __state.Stamp); }
    }
}
