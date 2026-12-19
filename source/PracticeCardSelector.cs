using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using System.Threading.Tasks;
using HarmonyLib;
using MegaCrit.Sts2.Core.Entities.CardRewardAlternatives;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Nodes.Screens.CardSelection;
using MegaCrit.Sts2.Core.Nodes.Screens.Overlays;
using MegaCrit.Sts2.Core.TestSupport;

namespace SpireReviewInGame;

internal sealed record PracticeCardPick(
    string[] CardIds,
    int[] UpgradeLevels,
    int[] Indexes,
    string? AlternativeOptionId = null,
    bool Skip = false,
    bool StrictRoomMatch = false);

/// <summary>
/// Automated card selector for practice fast-forwarding using the game's native
/// CardSelectorStack (UseLocalSelector for combat/deck selections, PushSelector + conditional
/// NCardRewardSelectionScreen.ShowScreen bypass for post-combat card rewards).
/// Supports pre-emptive release before a target PendingChoice so the native UI opens normally.
/// </summary>
internal sealed class PracticeCardSelector : ICardSelector
{
    private const string PatchId = "SpireReview.PracticeCardRewardBypass";
    private static readonly FieldInfo? BundleListField =
        AccessTools.Field(typeof(NChooseABundleSelectionScreen), "_bundles");
    private static readonly FieldInfo? BundleCompletionField =
        AccessTools.Field(typeof(NChooseABundleSelectionScreen), "_completionSource");

    private static Harmony? _rewardBypassHarmony;
    private static volatile bool _bypassCardRewardScreen;

    private readonly Queue<PracticeCardPick> _cardPicks = new();
    private readonly Queue<PracticeCardPick> _rewardPicks = new();
    private readonly Action? _onQueueDrained;

    public int RemainingCardPicks => _cardPicks.Count;
    public int RemainingRewardPicks => _rewardPicks.Count;
    public string? LastError { get; private set; }

    public bool TryDequeueCardPick(out PracticeCardPick pick)
    {
        if (_cardPicks.Count == 0)
        {
            pick = null!;
            return false;
        }
        pick = _cardPicks.Dequeue();
        if (_cardPicks.Count == 0)
            _onQueueDrained?.Invoke();
        return true;
    }

    public PracticeCardSelector(
        IEnumerable<PracticeCardPick>? cardPicks = null,
        IEnumerable<PracticeCardPick>? rewardPicks = null,
        Action? onQueueDrained = null)
    {
        if (cardPicks is not null)
        {
            foreach (var p in cardPicks)
                _cardPicks.Enqueue(p);
        }
        if (rewardPicks is not null)
        {
            foreach (var p in rewardPicks)
                _rewardPicks.Enqueue(p);
        }
        _onQueueDrained = onQueueDrained;
    }

    public static void InstallCardRewardBypassPatch()
    {
        if (_rewardBypassHarmony is not null)
            return;
        var showScreen = AccessTools.Method(typeof(NCardRewardSelectionScreen), nameof(NCardRewardSelectionScreen.ShowScreen));
        if (showScreen is null)
            throw new MissingMethodException("找不到 NCardRewardSelectionScreen.ShowScreen。");
        var harmony = new Harmony(PatchId);
        harmony.Patch(showScreen, prefix: new HarmonyMethod(typeof(PracticeCardSelector), nameof(ShowCardRewardScreenPrefix)));
        _rewardBypassHarmony = harmony;
    }

    public static void SetBypassCardRewardScreen(bool enabled) => _bypassCardRewardScreen = enabled;

    private static bool ShowCardRewardScreenPrefix(ref NCardRewardSelectionScreen? __result)
    {
        if (!_bypassCardRewardScreen || !PracticeSandbox.IsIsolated)
            return true;
        __result = null;
        return false;
    }

    public Task<IEnumerable<CardModel>> GetSelectedCards(IEnumerable<CardModel> options, int minSelect, int maxSelect)
    {
        var list = options.ToList();
        if (_cardPicks.Count == 0)
        {
            LastError = "快进选牌队列已空，无法继续自动选牌。";
            throw new InvalidOperationException(LastError);
        }

        var pick = _cardPicks.Dequeue();
        var chosen = ResolveCards(list, pick, minSelect, maxSelect);

        // If no more automated selections remain, notify caller immediately so it can
        // dispose the selector scope before a subsequent PendingChoice triggers.
        if (_cardPicks.Count == 0)
            _onQueueDrained?.Invoke();

        return Task.FromResult<IEnumerable<CardModel>>(chosen);
    }

    public CardRewardSelection GetSelectedCardReward(
        IReadOnlyList<CardCreationResult> options,
        IReadOnlyList<CardRewardAlternative> alternatives)
    {
        if (_rewardPicks.Count == 0)
        {
            LastError = "快进战后选牌队列已空，无法继续自动选择卡牌奖励。";
            throw new InvalidOperationException(LastError);
        }

        var pick = _rewardPicks.Dequeue();
        if (_rewardPicks.Count == 0)
            _bypassCardRewardScreen = false;

        if (!string.IsNullOrEmpty(pick.AlternativeOptionId))
        {
            var alt = alternatives.FirstOrDefault(a =>
                string.Equals(a.OptionId, pick.AlternativeOptionId, StringComparison.OrdinalIgnoreCase));
            if (alt is null)
            {
                LastError = $"未在卡牌奖励替代项中找到 {pick.AlternativeOptionId}。";
                throw new InvalidOperationException(LastError);
            }
            return new CardRewardSelection { alternative = alt };
        }

        if (pick.Skip || (pick.CardIds.Length == 0 && pick.Indexes.Length == 0))
        {
            var skipAlt = alternatives.FirstOrDefault(a =>
                string.Equals(a.OptionId, "SKIP", StringComparison.OrdinalIgnoreCase));
            return skipAlt is not null ? new CardRewardSelection { alternative = skipAlt } : default;
        }

        CardModel? matched = null;
        if (pick.CardIds.Length > 0)
        {
            var id = pick.CardIds[0];
            var upg = pick.UpgradeLevels.Length > 0 ? pick.UpgradeLevels[0] : -1;
            matched = options.Select(o => o.Card).FirstOrDefault(c =>
                string.Equals(c.Id.Entry, id, StringComparison.OrdinalIgnoreCase) &&
                (upg < 0 || c.CurrentUpgradeLevel == upg))
                ?? options.Select(o => o.Card).FirstOrDefault(c =>
                    string.Equals(c.Id.Entry, id, StringComparison.OrdinalIgnoreCase));
        }
        else if (pick.Indexes.Length > 0 && pick.Indexes[0] >= 0 && pick.Indexes[0] < options.Count)
        {
            matched = options[pick.Indexes[0]].Card;
        }

        if (matched is null)
        {
            LastError = $"未在卡牌奖励选项中匹配到目标卡牌（{string.Join(",", pick.CardIds)}）。";
            throw new InvalidOperationException(LastError);
        }
        return new CardRewardSelection { card = matched };
    }

    /// <summary>
    /// Completes a currently displayed NChooseABundleSelectionScreen via its native completion source.
    /// </summary>
    public static bool TryCompleteBundleScreen(int bundleIndex, bool skip, out string error)
    {
        error = "";
        if (NOverlayStack.Instance?.Peek() is not NChooseABundleSelectionScreen screen)
        {
            error = "当前顶层界面不是捆绑选牌界面。";
            return false;
        }
        var bundles = BundleListField?.GetValue(screen) as IReadOnlyList<IReadOnlyList<CardModel>>;
        var tcs = BundleCompletionField?.GetValue(screen) as TaskCompletionSource<IEnumerable<IReadOnlyList<CardModel>>>;
        if (bundles is null || tcs is null)
        {
            error = "无法读取 NChooseABundleSelectionScreen 内部状态。";
            return false;
        }
        if (skip)
        {
            tcs.TrySetResult(Array.Empty<IReadOnlyList<CardModel>>());
            return true;
        }
        if (bundleIndex < 0 || bundleIndex >= bundles.Count)
        {
            error = $"捆绑选牌索引越界：{bundleIndex} / {bundles.Count}。";
            return false;
        }
        tcs.TrySetResult(new[] { bundles[bundleIndex] });
        return true;
    }

    private static bool InterchangeableDeckCards(CardModel left, CardModel right)
    {
        // Game equality compares ID, upgrade and enchantment (including amount).
        // It omits custom saved properties. Do not guess between copies with
        // state that is absent from the recorded pick, e.g. a tracked counter.
        var a = left.ToSerializable();
        var b = right.ToSerializable();
        return a.Equals(b) && a.Props == null && b.Props == null &&
               a.Enchantment?.Props == null && b.Enchantment?.Props == null &&
               left.Affliction == null && right.Affliction == null;
    }

    private List<CardModel> ResolveCards(List<CardModel> options, PracticeCardPick pick, int minSelect, int maxSelect)
    {
        var chosen = new List<CardModel>();
        var used = new HashSet<int>();

        if (pick.Skip && minSelect == 0)
            return chosen;

        // 1. Prefer matching by (cardId, upgradeLevel) when provided
        if (pick.CardIds.Length > 0)
        {
            for (int i = 0; i < pick.CardIds.Length; i++)
            {
                var targetId = pick.CardIds[i];
                var targetUpg = i < pick.UpgradeLevels.Length ? pick.UpgradeLevels[i] : -1;
                int foundIdx = -1;
                for (int j = 0; j < options.Count; j++)
                {
                    if (used.Contains(j)) continue;
                    var c = options[j];
                    if (string.Equals(c.Id.Entry, targetId, StringComparison.OrdinalIgnoreCase) &&
                        (targetUpg < 0 || c.CurrentUpgradeLevel == targetUpg))
                    {
                        if (foundIdx >= 0 && !InterchangeableDeckCards(options[foundIdx], c))
                        {
                            LastError = $"同名同级卡牌 {targetId} 的附魔或状态不同，无法核实实际选中的那一张。";
                            throw new InvalidOperationException(LastError);
                        }
                        if (foundIdx < 0)
                            foundIdx = j;
                        if (!pick.StrictRoomMatch)
                            break;
                    }
                }
                if (foundIdx < 0)
                {
                    LastError = $"快进选牌未在候选中找到目标卡牌：{targetId}（+{targetUpg}）。";
                    throw new InvalidOperationException(LastError);
                }
                used.Add(foundIdx);
                chosen.Add(options[foundIdx]);
            }
        }
        else if (pick.Indexes.Length > 0)
        {
            foreach (var idx in pick.Indexes)
            {
                if (idx < 0 || idx >= options.Count || !used.Add(idx))
                {
                    LastError = $"快进选牌索引非法：{idx} / {options.Count}。";
                    throw new InvalidOperationException(LastError);
                }
                chosen.Add(options[idx]);
            }
        }

        if (chosen.Count < minSelect || chosen.Count > maxSelect)
        {
            LastError = $"快进选牌数量不符合约束：{chosen.Count}（要求 {minSelect}..{maxSelect}）。";
            throw new InvalidOperationException(LastError);
        }
        return chosen;
    }
}
