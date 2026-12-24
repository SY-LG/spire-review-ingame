using System;
using System.Collections.Generic;
using System.Linq;
using System.Runtime.CompilerServices;
using System.Threading;
using System.Threading.Tasks;
using HarmonyLib;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Nodes.Cards.Holders;
using MegaCrit.Sts2.Core.Nodes.Screens.CardSelection;
using MegaCrit.Sts2.Core.Entities.CardRewardAlternatives;
using MegaCrit.Sts2.Core.Multiplayer.Game;
using MegaCrit.Sts2.Core.Rewards;
using MegaCrit.Sts2.Core.Runs.History;

namespace SpireReviewInGame;

// Record native reward selections and their nested card choices in RunJournal.
// No Advisor callback is required for a click to be recorded.
internal sealed class RewardActionRecorder : IDisposable
{
    private const string PatchId = "SpireReview.RewardActions";
    private static RewardActionRecorder? _active;

    private readonly Harmony _harmony = new(PatchId);
    private readonly object _gate = new();
    private readonly ConditionalWeakTable<Reward, Pending> _pendingRewards = new();
    private readonly ConditionalWeakTable<Reward, RewardsSet> _sets = new();
    private Pending? _openCard;
    private static readonly System.Reflection.FieldInfo? CardAlternatives =
        AccessTools.Field(typeof(NCardRewardSelectionScreen), "_extraOptions");
    private static readonly System.Reflection.FieldInfo? CardScreen =
        AccessTools.Field(typeof(CardReward), "_currentlyShownScreen");
    private static readonly System.Reflection.FieldInfo? SpecialCard =
        AccessTools.Field(typeof(SpecialCardReward), "_card");

    public RewardActionRecorder()
    {
        if (Interlocked.CompareExchange(ref _active, this, null) is not null)
            throw new InvalidOperationException("已有奖励动作录制器正在运行。");
        try
        {
            var select = AccessTools.Method(typeof(RewardsSetSynchronizer), nameof(RewardsSetSynchronizer.SelectLocalReward),
                new[] { typeof(Reward) });
            var selected = AccessTools.PropertySetter(typeof(Reward), nameof(Reward.SuccessfullySelected))
                ?? AccessTools.Method(typeof(Reward), "set_SuccessfullySelected", new[] { typeof(bool) });
            if (select is null || selected is null)
                throw new MissingMethodException("找不到奖励选择/完成方法。");
            _harmony.Patch(AccessTools.Method(typeof(NCardRewardSelectionScreen), "SelectCard"),
                prefix: new HarmonyMethod(typeof(RewardActionRecorder), nameof(CardInputPrefix)));
            _harmony.Patch(AccessTools.Method(typeof(NCardRewardSelectionScreen), "OnAlternateRewardSelected"),
                prefix: new HarmonyMethod(typeof(RewardActionRecorder), nameof(CardAlternativePrefix)));
            _harmony.Patch(select, prefix: new HarmonyMethod(typeof(RewardActionRecorder), nameof(BeginPrefix)),
                postfix: new HarmonyMethod(typeof(RewardActionRecorder), nameof(SelectPostfix)));
            _harmony.Patch(selected, postfix: new HarmonyMethod(typeof(RewardActionRecorder), nameof(SelectedPostfix)));
            _harmony.Patch(AccessTools.Method(typeof(RewardsSetSynchronizer), nameof(RewardsSetSynchronizer.BeginRewardsSet)),
                prefix: new HarmonyMethod(typeof(RewardActionRecorder), nameof(SetPrefix)));
            _harmony.Patch(AccessTools.Method(typeof(CardReward), nameof(CardReward.Reroll)),
                postfix: new HarmonyMethod(typeof(RewardActionRecorder), nameof(RerolledPostfix)));
        }
        catch
        {
            Dispose();
            throw;
        }
    }

    private static void Observe(Action<RewardActionRecorder> action)
    {
        var recorder = Volatile.Read(ref _active);
        if (recorder == null || PracticeSandbox.IsIsolated) return;
        try { action(recorder); }
        catch (Exception error) { RunJournal.Gap("REWARD: " + error.GetType().Name); }
    }

    private static void SetPrefix(RewardsSet __0) => Observe(r =>
    {
        // RewardsSetIndex is a per-type sort weight, not an option position.
        foreach (var reward in __0.Rewards) r._sets.AddOrUpdate(reward, __0);
    });

    private static void BeginPrefix(Reward __0) => Observe(r => r.Begin(__0));

    internal static void Targets(Reward reward, object[] cards) => Observe(r =>
    {
        if (reward is CardRemovalReward or CardUpgradeReward &&
            r._pendingRewards.TryGetValue(reward, out var pending))
            pending.Targets = cards;
    });

    private static void SelectedPostfix(Reward __instance, bool __0)
    {
        if (__0) Observe(r => r.Selected(__instance));
    }

    private static void SelectPostfix(Reward __0, Task<bool> __result) => Observe(r =>
    {
        if (r._pendingRewards.TryGetValue(__0, out var pending))
            _ = r.FinishSelection(pending, __result);
    });

    // Skip returns false because the same menu can be reopened. OnSkipped
    // runs much later, when leaving the room, after unrelated rewards may
    // already have changed gold, deck or relics. A cancel has no Skip input.
    private async Task FinishSelection(Pending pending, Task<bool> selection)
    {
        try
        {
            bool accepted = await selection;
            if (PracticeSandbox.IsIsolated || Volatile.Read(ref _active) != this ||
                !TakePending(pending.Reward, out _, pending)) return;
            // A successful task is also authoritative when a property setter
            // was inlined. TakePending makes the two receipts idempotent.
            if (accepted || (pending.Reward is CardReward && IsSkip(pending.Inputs.LastOrDefault()?.Alternative)))
                Complete(pending);
        }
        catch (OperationCanceledException) when (selection.IsCanceled) { }
        catch (Exception error) { RunJournal.Gap("REWARD: " + error.GetType().Name, pending.Stamp); }
    }

    private static void CardInputPrefix(NCardRewardSelectionScreen __instance, NCardHolder __0) =>
        Observe(r => r.RecordCardInput(__instance, null, __0.CardModel));

    private static void CardAlternativePrefix(NCardRewardSelectionScreen __instance, int __0) => Observe(r =>
    {
        var options = CardAlternatives?.GetValue(__instance) as IReadOnlyList<CardRewardAlternative>;
        if (options is not null && (uint)__0 < (uint)options.Count)
            r.RecordCardInput(__instance, options[__0].OptionId, null);
    });

    private void RecordCardInput(NCardRewardSelectionScreen screen, string? alternative, CardModel? choice)
    {
        if (_openCard is not { Reward: CardReward reward } card ||
            (CardScreen != null && !ReferenceEquals(CardScreen.GetValue(reward), screen))) return;
        if (RunJournal.Capture() is not { } stamp || card.Stamp.Stream != stamp.Stream) return;
        var offered = reward.Cards.ToArray();
        var slot = choice == null ? -1 : Array.FindIndex(offered, c => ReferenceEquals(c, choice));
        card.Inputs.Add(new Input(stamp, slot, alternative?.ToUpperInvariant(), offered.Select(c =>
            new CardRecord(c.Id.Entry, c.CurrentUpgradeLevel)).ToArray()));
    }

    private static void RerolledPostfix(CardReward __instance) => Observe(r =>
    {
        if (!r._pendingRewards.TryGetValue(__instance, out var pending)) return;
        pending.Rerolled = true;
        if (pending.Inputs.LastOrDefault() is not { Alternative: "REROLL" } input) return;
        // The actual reroll regenerated the offers. Publish it even if the
        // player backs out afterwards, before any subsequent pick or skip.
        PublishReward(pending, input.Stamp.Before);
        PublishCard(pending, input, null);
        pending.Inputs.RemoveAt(pending.Inputs.Count - 1);
    });

    internal static CardModel? OfferedCard(SpecialCardReward reward) => SpecialCard?.GetValue(reward) as CardModel;

    private void Begin(Reward reward)
    {
        if (RunJournal.Capture() is not { } stamp) return;
        var pending = new Pending
        {
            Reward = reward,
            Stamp = stamp,
            CardChoicesBefore = reward is CardReward ? History(reward)?.Count : null,
            Position = _sets.TryGetValue(reward, out var set)
                ? set.Rewards.FindIndex(item => ReferenceEquals(item, reward)) : -1,
            // Capture before selection, which can mutate the card entering the deck.
            Offered = reward is SpecialCardReward special && OfferedCard(special) is { } card
                ? new CardRecord(card.Id.Entry, card.CurrentUpgradeLevel) : null,
        };
        lock (_gate)
        {
            _pendingRewards.Remove(reward);
            _pendingRewards.Add(reward, pending);
            if (reward is CardReward) _openCard = pending;
        }
    }

    private void Selected(Reward reward)
    {
        if (TakePending(reward, out var pending)) Complete(pending);
    }

    private static bool IsSkip(string? alternative) =>
        string.Equals(alternative, "SKIP", StringComparison.OrdinalIgnoreCase);

    private bool TakePending(Reward reward, out Pending pending, Pending? expected = null)
    {
        lock (_gate)
        {
            if (_pendingRewards.TryGetValue(reward, out pending!) &&
                (expected == null || ReferenceEquals(expected, pending)))
            {
                _pendingRewards.Remove(reward);
                if (ReferenceEquals(_openCard, pending)) _openCard = null;
                return true;
            }
        }
        pending = null!;
        return false;
    }

    private static void Complete(Pending pending)
    {
        PublishReward(pending, pending.Inputs.FirstOrDefault()?.Stamp.Before);
        if (pending.Reward is not CardReward reward) return;
        // CardReward.OnSelect may accept multiple cards. Confirm every pick
        // against the game's ordered history before promoting any UI input.
        var picks = pending.Inputs.Where(i => i.Alternative == null).ToArray();
        var history = History(reward);
        var chosen = history != null && pending.CardChoicesBefore is int offset && history.Count >= offset
            ? history.Skip(offset).Where(c => c.wasPicked).Select(c => c.Card?.Id?.Entry).ToArray()
            : null;
        if (pending.Inputs.Count == 0 || chosen == null || picks.Length != chosen.Length ||
            picks.Where((i, index) => (uint)i.Slot >= (uint)i.Offers.Length ||
                i.Offers[i.Slot].id != chosen[index]).Any() ||
            pending.Inputs.Any(i => i.Alternative == "REROLL"))
        {
            RunJournal.Gap("CARDREWARD: unconfirmed selection", pending.Stamp);
            return;
        }
        for (int index = 0; index < pending.Inputs.Count; index++)
        {
            var after = pending.Inputs.ElementAtOrDefault(index + 1)?.Stamp.Before;
            PublishCard(pending, pending.Inputs[index], after);
        }
    }

    private static void PublishReward(Pending pending, object? after)
    {
        if (pending.Published) return;
        pending.Published = true;
        var reward = pending.Reward;
        RunJournal.Commit(pending.Stamp, "REWARD", "CHOOSE_OPTION", new
        {
            type = RewardTypeName(reward), id = pending.Offered?.id ?? RewardId(reward),
            cards = pending.Offered is { } offered ? new object[] { offered } : pending.Targets,
            amount = reward is GoldReward gold ? gold.Amount : 0, pos = pending.Position
        }, after: after);
    }

    private static void PublishCard(Pending pending, Input input, object? after)
    {
        var selected = input.Slot < 0 ? null : input.Offers[input.Slot];
        var skipped = IsSkip(input.Alternative);
        var verb = selected != null ? "PICK_OFFER_CARD" : skipped ? "SKIP" : "CHOOSE_OPTION";
        RunJournal.Commit(input.Stamp, "CARDREWARD", verb, new
        {
            type = "card", id = selected?.id, upgrade = selected?.upgrade ?? 0,
            cards = selected == null ? Array.Empty<CardRecord>() : new[] { selected },
            offers = input.Offers, slot = input.Slot, alternative = input.Alternative,
            skipped, rerolled = pending.Rerolled
        }, pending.Stamp.Id, after);
    }

    private static List<CardChoiceHistoryEntry>? History(Reward reward) =>
        reward.Player?.RunState?.CurrentMapPointHistoryEntry?.GetEntry(reward.Player.NetId)?.CardChoices;

    private static string RewardTypeName(Reward reward) => reward switch
    {
        GoldReward => "gold",
        RelicReward => "relic",
        PotionReward => "potion",
        CardReward => "card",
        CardRemovalReward => "removecard",
        CardUpgradeReward => "upgradecard",
        SpecialCardReward => "specialcard",
        _ => reward.GetType().Name,
    };

    private static string? RewardId(Reward reward) => reward switch
    {
        RelicReward relic => (relic.ClaimedRelic ?? relic.Relic)?.Id.Entry,
        PotionReward potion => (potion.ClaimedPotion ?? potion.Potion)?.Id.Entry,
        _ => null,
    };

    public void Dispose()
    {
        if (Interlocked.CompareExchange(ref _active, null, this) == this)
            _harmony.UnpatchAll(PatchId);
    }

    private sealed record CardRecord(string id, int upgrade);
    private sealed record Input(RunJournal.Stamp Stamp, int Slot, string? Alternative, CardRecord[] Offers);

    private sealed class Pending
    {
        public required Reward Reward { get; init; }
        public required RunJournal.Stamp Stamp { get; init; }
        public int Position { get; init; }
        public CardRecord? Offered { get; init; }
        public object[] Targets { get; set; } = Array.Empty<object>();
        public List<Input> Inputs { get; } = new();
        public bool Published { get; set; }
        public bool Rerolled { get; set; }
        public int? CardChoicesBefore { get; init; }
    }
}
