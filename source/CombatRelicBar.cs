using System;
using System.Collections.Generic;
using System.Text.Json;

namespace SpireReviewInGame;

// Presentation only. Neither the full inventory nor any estimate is filtered.
internal static class CombatRelicBar
{
    private sealed record Group(bool Show);
    private sealed record Rule(string Group, string Reason, string? Gate, string? Status, int? Turn, string? Phase,
        bool HalfHealth, bool BeforeTurn, int? LastDraw, bool RequiresActive, int? DimAt, string? DimHint);
    private sealed record Roster(Dictionary<string, Group> Groups, Dictionary<string, Rule> Relics);
    internal sealed record Chip(BattleRelic Relic, string Counter, string Hint, string Reason, bool Dim);
    private static readonly Roster Rules = Load();

    private static Roster Load()
    {
        using var stream = typeof(CombatRelicBar).Assembly.GetManifestResourceStream("combat_relics.json");
        return JsonSerializer.Deserialize<Roster>(stream!, new JsonSerializerOptions { PropertyNameCaseInsensitive = true })!;
    }

    internal static bool TracksTrigger(string id) =>
        Rules.Relics.TryGetValue(id, out var rule) && rule.Group is "open" or "timed" or "once" or "turn";

    internal static bool IsFinalDraw(string id, int turn) =>
        Rules.Relics.TryGetValue(id, out var rule) && rule.LastDraw == turn;

    private static bool? Applies(string? gate, BattleRelic r, BattleInventory inv)
    {
        if (r.Start?.Spent == true) return false;
        return gate switch
        {
            null => true,
            "elite" => inv.RoomType is null or "" or "Unassigned" ? null : inv.RoomType == "Elite",
            "boss" or "next_boss" => inv.RoomType is null or "" or "Unassigned" ? null : inv.RoomType == "Boss",
            "gold" => inv.CanGainGold,
            "after_rest" => r.Start?.AfterRest,
            "marked" => inv.Marked,
            "charges" => r.Start != null || !r.Used ? true : null,
            "lit" or "alive" or "lifted" => r.Start?.Amount is int n ? n > 0 : null,
            "evolving" => r.Start?.Amount is int progress ? progress < 6 : null,
            _ => null
        };
    }

    internal static IEnumerable<Chip> Items(Position hand)
    {
        var inv = hand.Context?.Inventory;
        if (inv?.Relics == null) yield break;
        foreach (var relic in inv.Relics)
            if (Item(hand, relic) is { } chip) yield return chip;
    }

    internal static Chip? Item(Position hand, BattleRelic relic)
    {
        if (hand.Context?.Inventory is not { } inv || !Rules.Relics.TryGetValue(relic.Id, out var rule)
            || !Rules.Groups[rule.Group].Show) return null;
        var applies = Applies(rule.Gate, relic, inv);
        if (applies == false) return null;
        var (hint, dim) = State(hand, inv, relic, rule, applies.HasValue);
        // Counters and availability are independent. A real zero stays visible.
        var counter = relic.Counter?.ToString() ?? "";
        if (counter.Length > 0)
        {
            if (rule.Gate == "evolving") counter += "/6";
            hint = hint.Length == 0 ? counter : $"{counter} · {hint}";
        }
        return new(relic, counter, hint, rule.Reason, dim);
    }

    private static (string Hint, bool Dim) State(Position hand, BattleInventory inv, BattleRelic r, Rule rule, bool known)
    {
        if (r.Melted) return ("已融化", true);
        int turn = inv.PlayerTurn;
        if (r.TriggerTurn is int at && at >= 0 && at <= turn)
        {
            if (rule.Group is "open" or "timed" or "once" || rule.LastDraw == at) return ("已触发", true);
            if (rule.Group == "turn" && at == turn && turn > 0) return ("本回合已触发", true);
        }
        if (r.Used) return ("已耗尽", true);
        if (r.Lost) return ("已失效", true);
        if (r.Status == "Disabled") return ("已停用", true);
        if (!known) return ("待核实", false);
        if (!r.Armed && r.LastArmedTurn is int ready && ready > 0 && ready <= turn)
        {
            if (rule.Group == "once") return ("本场已用", true);
            if (rule.Group == "turn" && ready == turn) return ("本回合已用", true);
            if (r.Id == "LAVA_LAMP") return ("已失效", true);
        }
        if (rule.DimAt is int limit && r.Counter >= limit) return (rule.DimHint!, true);
        if (rule.RequiresActive && inv.PlayerPhase == "Play" && r.Status == "Normal")
            return ("当前不可用", true);
        // Re-evaluate the selected pre-action frame, including healing and rewinds.
        if (rule.HalfHealth)
        {
            if (hand.Hp is not double hp || hand.MaxHp is not > 0) return ("待核实", false);
            return hp * 2 <= hand.MaxHp ? ("已达半血条件", false) : ("高于半血", true);
        }
        if (rule.Group == "victory_heal") return (rule.Status!, false);
        if (rule.Gate == "evolving")
            return (r.Counter switch { null => "待核实", >= 6 => "可进化", _ => "" }, false);
        if (r.Id == "LAVA_LAMP") return (r.Armed ? "无伤" : "无伤奖励", false);
        if (rule.Group is "open" or "timed" || rule.LastDraw.HasValue)
            return Window(rule, turn, inv.PlayerPhase);
        if (r.Armed) return ("可触发", false);
        return (r.Status == "Active" ? "已激活" : "", false);
    }

    // A selection can interrupt Start, even after drawing. A finished window
    // proves the effect cannot occur again, not that it actually fired.
    private static (string Hint, bool Dim) Window(Rule rule, int turn, string? phase)
    {
        if (turn <= 0) return ("待核实", false);
        var last = rule.Turn ?? rule.LastDraw ?? 1;
        bool end = rule.Phase == "end";
        bool started = phase is "AutoPrePlay" or "Play" or "AutoPostPlay" or "End";
        if (turn > last || (turn == last && !end && (started || rule.BeforeTurn && phase == "Start")))
            return (rule.Group == "open" && !rule.BeforeTurn ? "开场已结束" : "生效时机已过", true);
        if (turn == last && !started && phase != "Start") return ("待核实", false);
        if (rule.Group == "open") return ("开场", false);
        if (rule.LastDraw.HasValue) return ($"前{last}回合抽牌", false);
        return ($"第{last}回合" + (end ? "末" : ""), false);
    }
}
