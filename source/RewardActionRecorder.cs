using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Runtime.CompilerServices;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Threading;
using System.Threading.Channels;
using System.Threading.Tasks;
using Godot;
using HarmonyLib;
using SpireAdvisor.Net;
using SpireReview.Protocol;
using System.Security.Cryptography;
using MegaCrit.Sts2.Core.Nodes.Screens.CardSelection;
using MegaCrit.Sts2.Core.Entities.CardRewardAlternatives;
using MegaCrit.Sts2.Core.Multiplayer.Game;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Rewards;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Runs.History;

namespace SpireReviewInGame;

/// <summary>
/// Records each reward the player actually takes, in click order, independently of
/// SpireAdvisor's decision log.  The bridge can use this ledger when Advisor had to
/// collapse several reward inputs into a single unknown action.
/// </summary>
internal sealed class RewardActionRecorder : IDisposable
{
    private const string PatchId = "SpireReview.RewardActions";
    private static RewardActionRecorder? _active;

    private readonly Harmony _harmony = new(PatchId);
    private readonly string _path;
    private readonly Channel<string> _pending = Channel.CreateUnbounded<string>(
        new UnboundedChannelOptions { SingleReader = true });
    private readonly Task _writer;
    private readonly object _gate = new();
    private readonly ConditionalWeakTable<Reward, Pending> _pendingRewards = new();
    private long _sequence;
    private string _session = "";
    private long _serial;
    private Pending? _openCard;
    private static readonly System.Reflection.FieldInfo? CardAlternatives =
        AccessTools.Field(typeof(NCardRewardSelectionScreen), "_extraOptions");
    private static readonly System.Reflection.FieldInfo? SpecialCardField =
        AccessTools.Field(typeof(SpecialCardReward), "_card");
    private readonly string _instance = Guid.NewGuid().ToString("N");
    private int _disposed;

    public RewardActionRecorder(string directory)
    {
        if (Interlocked.CompareExchange(ref _active, this, null) is not null)
            throw new InvalidOperationException("已有奖励动作录制器正在运行。");
        Directory.CreateDirectory(directory);
        _path = Path.Combine(directory, "reward-actions.jsonl");
        _writer = Task.Run(WritePending);
        try
        {
            var select = AccessTools.Method(typeof(RewardsSetSynchronizer), nameof(RewardsSetSynchronizer.SelectLocalReward),
                new[] { typeof(Reward) });
            var selected = AccessTools.PropertySetter(typeof(Reward), nameof(Reward.SuccessfullySelected))
                ?? AccessTools.Method(typeof(Reward), "set_SuccessfullySelected", new[] { typeof(bool) });
            var skipped = AccessTools.Method(typeof(CardReward), nameof(CardReward.OnSkipped));
            if (select is null || selected is null || skipped is null)
                throw new MissingMethodException("找不到奖励选择/完成方法。");
            _harmony.Patch(AccessTools.Method(typeof(AdvisorClient), nameof(AdvisorClient.Post)),
                prefix: new HarmonyMethod(typeof(RewardActionRecorder), nameof(FramePrefix)));
            _harmony.Patch(AccessTools.Method(typeof(NCardRewardSelectionScreen), "SelectCard"),
                prefix: new HarmonyMethod(typeof(RewardActionRecorder), nameof(CardInputPrefix)));
            _harmony.Patch(AccessTools.Method(typeof(NCardRewardSelectionScreen), "OnAlternateRewardSelected"),
                prefix: new HarmonyMethod(typeof(RewardActionRecorder), nameof(CardAlternativePrefix)));
            _harmony.Patch(select, prefix: new HarmonyMethod(typeof(RewardActionRecorder), nameof(BeginPrefix)));
            _harmony.Patch(selected, postfix: new HarmonyMethod(typeof(RewardActionRecorder), nameof(SelectedPostfix)));
            _harmony.Patch(skipped, postfix: new HarmonyMethod(typeof(RewardActionRecorder), nameof(SkippedPostfix)));
        }
        catch
        {
            Dispose();
            throw;
        }
    }

    public string Status => "奖励动作录制中";

    private static void BeginPrefix(Reward __0) => Volatile.Read(ref _active)?.Begin(__0);

    private static void SelectedPostfix(Reward __instance, bool __0)
    {
        if (__0) Volatile.Read(ref _active)?.Selected(__instance);
    }

    private static void SkippedPostfix(CardReward __instance) => Volatile.Read(ref _active)?.Skipped(__instance);

    private static void FramePrefix(Request __0)
    {
        var recorder = Volatile.Read(ref _active);
        if (recorder is null || PracticeSandbox.IsIsolated || __0.Frame.Length < 144 || (string?)__0.Header["op"] != "infer") return;
        recorder._session = (string?)__0.Header["game"] ?? "";
        recorder._serial = __0.Serial;
        // OBS v1: globals begin at byte 64, IN_COMBAT is global 19.
        if (BitConverter.ToInt32(__0.Frame, 64 + 19 * 4) != 0) return;
        try
        {
            var manager = RunManager.Instance;
            var run = manager?.DebugOnlyGetState();
            if (run is null || run.Players.Count != 1) return;
            var evidence = RelicEvidence.Capture(run.Players[0]);
            recorder._pending.Writer.TryWrite(JsonSerializer.Serialize(new {
                type = "frame", session = recorder._session, serial = recorder._serial,
                seed = run.Rng.StringSeed, start = RunStarted(manager),
                sha = Convert.ToHexString(SHA256.HashData(__0.Frame)), evidence
            }));
        }
        catch (Exception ex) { GD.PushWarning("[SpireReview] 决策状态记录失败：" + ex.Message); }
    }

    private static void CardInputPrefix() => RecordCardInput(null);

    private static void CardAlternativePrefix(NCardRewardSelectionScreen __instance, int __0)
    {
        var options = CardAlternatives?.GetValue(__instance) as IReadOnlyList<CardRewardAlternative>;
        RecordCardInput(options is not null && (uint)__0 < (uint)options.Count ? options[__0].OptionId : null);
    }

    private static void RecordCardInput(string? alternative)
    {
        var recorder = Volatile.Read(ref _active);
        if (recorder?._openCard is not { } card) return;
        card.Alternative = alternative;
        if (alternative is not null && !IsSkip(alternative))
            card.Rerolled = true;
        if (card.Session == recorder._session)
            card.CardFrame = recorder._serial;
    }

    private void Begin(Reward reward)
    {
        if (reward is null || PracticeSandbox.IsIsolated)
            return;
        var run = reward.Player?.RunState;
        var manager = RunManager.Instance;
        var state = run ?? manager?.DebugOnlyGetState();
        var pending = new Pending
        {
            Reward = reward,
            Sequence = Interlocked.Increment(ref _sequence),
            Seed = state?.Rng.StringSeed ?? "",
            Started = RunStarted(manager),
            Floor = state?.TotalFloor ?? -1,
            Act = state?.CurrentActIndex ?? -1,
            CardChoicesBefore = CardChoiceCount(reward),
            Time = DateTime.UtcNow.Ticks,
            Session = _session,
            OpenFrame = _serial,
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
        if (!TakePending(reward, out var pending))
            return;
        List<CardRecord> cards;
        if (reward is CardReward cardReward)
        {
            cards = ChosenCards(cardReward, pending.CardChoicesBefore);
        }
        else if (reward is SpecialCardReward special && SpecialCardOf(special) is { } specialCard)
        {
            cards = new List<CardRecord>
            {
                new()
                {
                    Id = specialCard.Id.Entry,
                    Upgrade = specialCard.CurrentUpgradeLevel,
                },
            };
        }
        else
        {
            cards = new List<CardRecord>();
        }
        Write(pending, cards, skipped: cards.Count == 0 && IsSkip(pending.Alternative));
    }

    private void Skipped(CardReward reward)
    {
        if (!TakePending(reward, out var pending) || !IsSkip(pending.Alternative)) return;
        Write(pending, new List<CardRecord>(), skipped: true);
    }

    private static bool IsSkip(string? alternative) =>
        string.Equals(alternative, "SKIP", StringComparison.OrdinalIgnoreCase);

    private bool TakePending(Reward reward, out Pending pending)
    {
        lock (_gate)
        {
            if (_pendingRewards.TryGetValue(reward, out pending!))
            {
                _pendingRewards.Remove(reward);
                if (ReferenceEquals(_openCard, pending)) _openCard = null;
                return true;
            }
        }
        pending = null!;
        return false;
    }

    private void Write(Pending pending, List<CardRecord> cards, bool skipped)
    {
        var reward = pending.Reward;
        _pending.Writer.TryWrite(JsonSerializer.Serialize(new ActionRecord
        {
            Sequence = pending.Sequence,
            Seed = pending.Seed,
            Started = pending.Started,
            Floor = pending.Floor,
            Act = pending.Act,
            Time = pending.Time,
            Type = RewardTypeName(reward),
            Id = RewardId(reward, cards),
            Amount = reward is GoldReward gold ? gold.Amount : 0,
            Cards = cards,
            Skipped = skipped,
            Rerolled = pending.Rerolled,
            Alternative = pending.Alternative,
            Session = pending.Session, OpenFrame = pending.OpenFrame, CardFrame = pending.CardFrame,
            Instance = _instance,
        }));
    }

    private async Task WritePending()
    {
        try
        {
            await using var stream = new FileStream(_path, System.IO.FileMode.Append,
                System.IO.FileAccess.Write, System.IO.FileShare.Read);
            await using var writer = new StreamWriter(stream, new UTF8Encoding(false)) { AutoFlush = true };
            await foreach (var record in _pending.Reader.ReadAllAsync().ConfigureAwait(false))
                await writer.WriteLineAsync(record).ConfigureAwait(false);
            await writer.FlushAsync().ConfigureAwait(false);
        }
        catch (Exception error)
        {
            GD.PushWarning("[SpireReview] 奖励动作录制写入失败：" + error.Message);
        }
    }

    private static long RunStarted(RunManager? manager)
    {
        if (manager is null)
            return 0;
        try
        {
            return AccessTools.Field(typeof(RunManager), "_startTime")?.GetValue(manager) is long value ? value : 0;
        }
        catch
        {
            return 0;
        }
    }

    private static int CardChoiceCount(Reward reward)
    {
        if (reward is not CardReward)
            return 0;
        try
        {
            var entry = reward.Player?.RunState?.CurrentMapPointHistoryEntry?.GetEntry(reward.Player.NetId);
            return entry?.CardChoices.Count ?? 0;
        }
        catch
        {
            return 0;
        }
    }

    private static List<CardRecord> ChosenCards(CardReward reward, int before)
    {
        var result = new List<CardRecord>();
        try
        {
            var entry = reward.Player?.RunState?.CurrentMapPointHistoryEntry?.GetEntry(reward.Player.NetId);
            var choices = entry?.CardChoices;
            if (choices is null)
                return result;
            for (var index = Math.Max(0, before); index < choices.Count; index++)
            {
                var choice = choices[index];
                if (!choice.wasPicked)
                    continue;
                result.Add(new CardRecord
                {
                    Id = choice.Card?.Id?.Entry ?? "",
                    Upgrade = choice.Card?.CurrentUpgradeLevel ?? 0,
                });
            }
        }
        catch
        {
            // The history entry is best-effort; the bridge can still use the type/order.
        }
        return result;
    }

    private static CardModel? SpecialCardOf(SpecialCardReward reward) =>
        SpecialCardField?.GetValue(reward) as CardModel;

    private static string RewardTypeName(Reward reward) => reward switch
    {
        GoldReward => "gold",
        RelicReward => "relic",
        PotionReward => "potion",
        CardReward => "card",
        SpecialCardReward => "special_card",
        _ => reward.GetType().Name,
    };

    private static string? RewardId(Reward reward, List<CardRecord> cards) => reward switch
    {
        RelicReward relic => (relic.ClaimedRelic ?? relic.Relic)?.Id.Entry,
        PotionReward potion => (potion.ClaimedPotion ?? potion.Potion)?.Id.Entry,
        CardReward => cards.FirstOrDefault()?.Id,
        SpecialCardReward special => SpecialCardOf(special)?.Id.Entry ?? cards.FirstOrDefault()?.Id,
        _ => null,
    };

    public void Dispose()
    {
        if (Interlocked.Exchange(ref _disposed, 1) != 0)
            return;
        Interlocked.CompareExchange(ref _active, null, this);
        _pending.Writer.TryComplete();
        try { _harmony.UnpatchAll(PatchId); }
        finally { _writer.Wait(TimeSpan.FromSeconds(2)); }
    }

    private sealed class Pending
    {
        public required Reward Reward { get; init; }
        public string Session { get; init; } = "";
        public long OpenFrame { get; init; }
        public long CardFrame { get; set; }
        public string? Alternative { get; set; }
        public bool Rerolled { get; set; }
        public long Sequence { get; init; }
        public string Seed { get; init; } = "";
        public long Started { get; init; }
        public int Floor { get; init; }
        public int Act { get; init; }
        public int CardChoicesBefore { get; init; }
        public long Time { get; init; }
    }

    private sealed class ActionRecord
    {
        [JsonPropertyName("instance")] public string Instance { get; set; } = "";
        [JsonPropertyName("session")] public string Session { get; set; } = "";
        [JsonPropertyName("open_frame")] public long OpenFrame { get; set; }
        [JsonPropertyName("card_frame")] public long CardFrame { get; set; }
        [JsonPropertyName("seq")] public long Sequence { get; set; }
        [JsonPropertyName("seed")] public string Seed { get; set; } = "";
        [JsonPropertyName("start")] public long Started { get; set; }
        [JsonPropertyName("floor")] public int Floor { get; set; }
        [JsonPropertyName("act")] public int Act { get; set; }
        [JsonPropertyName("time")] public long Time { get; set; }
        [JsonPropertyName("type")] public string Type { get; set; } = "";
        [JsonPropertyName("id")] public string? Id { get; set; }
        [JsonPropertyName("amount")] public int Amount { get; set; }
        [JsonPropertyName("cards")] public List<CardRecord> Cards { get; set; } = new();
        [JsonPropertyName("alternative")] public string? Alternative { get; set; }
        [JsonPropertyName("rerolled")] public bool Rerolled { get; set; }
        [JsonPropertyName("skipped")] public bool Skipped { get; set; }
    }

    private sealed class CardRecord
    {
        [JsonPropertyName("id")] public string Id { get; set; } = "";
        [JsonPropertyName("upgrade")] public int Upgrade { get; set; }
    }
}
