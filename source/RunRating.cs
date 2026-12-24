using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;

namespace SpireReviewInGame;

[Flags]
internal enum RunAchievements { None = 0, Decisions = 1, Combat = 2, BadLuck = 4, Comeback = 8 }

// Decisions aggregate losses in percentage points. Combat aggregates scores
// so an advantage in one fight can offset a disadvantage in another.
internal sealed partial class RunRating
{
    public const int CombatBaseline = 100;
    private const double Tolerance = 0.2;
    private readonly Dictionary<string, int> _excluded = new();
    private readonly List<double> _values = new();
    public int Count => _values.Count;
    public int Total { get; private set; }
    public int Pending { get; private set; }
    public double? Score { get; private set; }

    // A pending score can still cross its threshold. Independent awards need not wait for it.
    public static RunAchievements Earned(Report report, RunRating decisions, RunRating aiDecisions,
        RunRating combat, RunRating luck)
    {
        var earned = RunAchievements.None;
        if (decisions.Pending == 0 && aiDecisions.Pending == 0 && decisions.Score > aiDecisions.Score)
            earned |= RunAchievements.Decisions;
        if (combat.Pending == 0 && combat.Score > CombatBaseline)
            earned |= RunAchievements.Combat;
        if (luck.Pending == 0 && luck.Score < 30)
            earned |= RunAchievements.BadLuck;
        // Only use the player's plotted path, never a hypothetical choice or the AI replay.
        if (report.Result == "通关" && report.Points.Any(p => p.Pwin is >= 0 and < .5))
            earned |= RunAchievements.Comeback;
        return earned;
    }

    public string Coverage(string unit)
    {
        if (Total == 0) return "本局没有相关记录。";
        var lines = new List<string> { $"共 {Total} {unit}，已计分 {Count} {unit}。" };
        foreach (var (reason, count) in _excluded)
            lines.Add($"{reason}  ·  {count} {unit}");
        return string.Join("\n", lines);
    }

    private void Skip(string reason, bool pending = false)
    {
        _excluded[reason] = _excluded.GetValueOrDefault(reason) + 1;
        if (pending) Pending++;
    }

    private static double Points(double loss) => 100 * Math.Pow(2, -loss / 3);
    private static double Effective(double gap) => Math.Max(0, 100 * gap - Tolerance);

    private static double CombatPoints(double advantage)
    {
        double margin = Effective(Math.Abs(advantage));
        if (margin <= 1e-12) return CombatBaseline;
        double lower = Points(margin);
        return advantage > 0 ? 2 * CombatBaseline - lower : lower;
    }

    private void Finish(bool combat)
    {
        if (Count == 0) return;
        int k = (Count + 9) / 10;
        var worstFirst = (combat ? _values.Order() : _values.OrderDescending()).ToArray();
        double weighted = 0.8 * worstFirst.Average() + 0.2 * worstFirst.Take(k).Average();
        Score = combat ? weighted : Points(weighted);
    }

    // Points carry the result frame. Read completion from the opening decision,
    // and require its exact result to open the next completed campfire action.
    private static HashSet<Position> LinkedCampfireActions(Report report)
    {
        var linked = new HashSet<Position>();
        var visits = report.Points.Where(p => p.ReviewKind == "choice" && p.ReviewCategory == "rest").ToList();
        if (visits.Count < 2) return linked;
        var frames = report.Decisions.Where(d => d.Kind is "REST" or "MAP").ToLookup(d => d.Id);
        Position? Find(string? id) => !string.IsNullOrEmpty(id) && frames[id].Count() == 1 ? frames[id].First() : null;
        Position? previous = null, previousEnd = null;
        foreach (var point in visits)
        {
            var start = Find(point.ReviewSource);
            var end = Find(start?.ChoiceResult);
            if (start is not { Kind: "REST", Verb: "CHOOSE_OPTION", ChoiceStatus: "completed", Serial: int from } ||
                end is not { Serial: int to } || from >= to || to != point.Serial || end.Kind != point.Kind ||
                start.Floor != point.Floor || end.Floor != point.Floor || start.Reloaded || end.Reloaded || end.RoomReloaded ||
                string.IsNullOrEmpty(start.Session) || start.Session != end.Session || end.Session != point.Session ||
                string.IsNullOrEmpty(start.Continuity) || start.Continuity != end.Continuity || end.Continuity != point.Continuity)
            {
                previous = previousEnd = null;
                continue;
            }
            if (previous != null && previousEnd == start)
            {
                linked.Add(previous);
                linked.Add(point);
            }
            previous = point;
            previousEnd = end;
        }
        return linked;
    }

    public static RunRating Decisions(Report report, bool aiFirst = false)
    {
        var rating = new RunRating();
        var campfires = LinkedCampfireActions(report);
        foreach (var p in report.Points.Where(p => p.IsChoice))
        {
            rating.Total++;
            bool targetsOnly = campfires.Contains(p);
            // Unplayed branches cannot contribute a loss, spread or pending target here.
            var options = targetsOnly ? p.ChoiceResults.Where(c => c.Played).ToList() : p.ChoiceResults;
            if (targetsOnly && options is [{ TargetCount: 0, Targets.Count: 0 }])
                rating.Skip("连续火堆操作，顺序不计分");
            else if (options.Any(c => c.TargetCount > c.Targets.Count))
                rating.Skip("待分析全部选牌", pending: true);
            else if (p.Pwin is not (>= 0 and <= 1) || p.ReviewBefore is not (>= 0 and <= 1)
                     || options.Count(c => c.Played) != 1 || options.Any(c => c.Win is not (>= 0 and <= 1)
                         || c.Targets.Count != c.TargetCount || c.Targets.Any(t => t.Win is not (>= 0 and <= 1))))
                rating.Skip("估值未核实");
            else if (DecisionLoss(p, targetsOnly, aiFirst) is not { } loss)
                rating.Skip("选项优劣未定");
            else if (Spread(options) * 100 <= Tolerance + 1e-12)
                rating.Skip("选项差距不超过 0.2 个百分点");
            else
                rating._values.Add(Effective(loss));
        }
        rating.Finish(combat: false);
        return rating;
    }

    private static double? DecisionLoss(Position p, bool targetsOnly, bool aiFirst)
    {
        var played = p.PlayedOperation!;
        if (targetsOnly && (p.ReplayStatus.Length != 0 || played.ReplaySamples <= 0)) return null;
        double? loss = targetsOnly ? played.VerifiedTargetLoss : p.ChoiceLoss;
        if (!aiFirst || loss == null) return loss;

        // An estimate discounted for the actual choice cannot be transferred to another pick.
        if (p.ChoiceResults.Count(c => c.Ai) != 1) return null;
        var first = p.ChoiceResults.First(c => c.Ai);
        if (!first.Played && (targetsOnly || p.Comparison == "conservative")) return null;
        double? operation = targetsOnly ? 0 : first.Played ? p.OperationLoss : p.ChoiceResults.Max(c => c.Win) - first.Win;
        if (first.TargetCount == 0) return operation;
        if (!first.ValidTargets) return null;
        var card = first.Targets.Single(t => t.Ai);
        if (card.Played) return operation + first.VerifiedTargetLoss;
        double best = first.Targets.Max(t => t.Win!.Value);
        if (first.TargetComparison != "stable" || !first.Conditional && Math.Abs(best - first.Win!.Value) > 1e-12)
            return null;
        return operation + (best - card.Win);
    }

    private static double Spread(List<Choice> options)
    {
        double best = options.Max(c => c.Win!.Value);
        double spread = best - options.Min(c => c.Win!.Value);
        foreach (var option in options.Where(c => c.Targets.Count > 0))
        {
            // Conditional targets can be compared only within their own observed branch.
            double low = option.Targets.Min(t => t.Win!.Value);
            double high = option.Targets.Max(t => t.Win!.Value);
            spread = Math.Max(spread, (option.Conditional ? high : Math.Max(best, high)) - low);
        }
        return spread;
    }

    public static RunRating Combat(IEnumerable<Position> fights,
        Func<int, (JsonElement Result, string? Missing)> lookup)
    {
        var rating = new RunRating();
        foreach (var point in fights)
        {
            rating.Total++;
            if (rating.ReadOutcome(point, lookup) is not { } post) continue;
            if (post.BothLost)
                rating.Skip("实战和 AI 均阵亡");
            else
                rating._values.Add(CombatPoints(post.Player - post.Ai));
        }
        rating.Finish(combat: true);
        return rating;
    }

    private readonly record struct Outcome(double Player, double Ai, bool BothLost, string Attempt);

    private Outcome? ReadOutcome(Position point, Func<int, (JsonElement Result, string? Missing)> lookup)
    {
        var (result, missing) = lookup(point.Floor);
        if (missing != null)
            Skip(missing);
        else if (result.ValueKind == JsonValueKind.Undefined)
            Skip("等待整场 AI 托管", pending: true);
        else if (!TryOutcome(point, result, out var post, out var reason))
            Skip(reason);
        else
            return post;
        return null;
    }

    private static bool TryOutcome(Position point, JsonElement data, out Outcome postCombat, out string reason)
    {
        postCombat = default;
        reason = "重放未核实";
        if (data.ValueKind != JsonValueKind.Object) return false;
        JsonElement Field(string key) => data.TryGetProperty(key, out var node) ? node : default;
        static int? Int(JsonElement value) =>
            value.ValueKind == JsonValueKind.Number && value.TryGetInt32(out var n) ? n : null;
        static bool? Flag(JsonElement value) => value.ValueKind switch
        {
            JsonValueKind.True => true, JsonValueKind.False => false, _ => null
        };
        static bool Probability(JsonElement values, string key, out double value)
        {
            value = 0;
            return values.TryGetProperty(key, out var q) && q.ValueKind == JsonValueKind.Number &&
                q.TryGetDouble(out value) && value is >= 0 and <= 1;
        }

        if (point.ReviewKind != "fight" || point.Battle is not { } battle || battle.Floor != point.Floor ||
            Flag(Field("ok")) != true || Field("mode").ToString() != "takeover" ||
            Int(Field("floor")) != point.Floor || Int(Field("fromTurn")) != 1 || Int(Field("maxTurns")) != 0 ||
            Flag(Field("modelEnded")) != true || string.IsNullOrEmpty(point.Model) || Field("model").ToString() != point.Model ||
            Flag(Field("playerWon")) is not bool won || Flag(Field("modelWon")) is not bool aiWon ||
            Int(Field("playerFinalHp")) is not int hp || hp != point.Hp || hp != battle.Actual ||
            Int(Field("modelFinalHp")) is not int aiHp || won != (hp > 0) || aiWon != (aiHp > 0))
            return false;

        reason = "战后估值未核实";
        var post = Field("postCombat");
        if (post.ValueKind != JsonValueKind.Object || post.TryGetProperty("error", out _) ||
            !post.TryGetProperty("attempt", out var id) || id.ValueKind != JsonValueKind.String ||
            string.IsNullOrEmpty(id.GetString()) || !string.IsNullOrEmpty(point.CombatAttempt) && id.GetString() != point.CombatAttempt ||
            !post.TryGetProperty("victory", out var final) || Flag(final) is not bool victory ||
            !Probability(post, "player", out var actual) || !Probability(post, "ai", out var ai) ||
            !won && actual != 0 || !aiWon && ai != 0 || victory && (!won || actual != 1 || aiWon && ai != 1))
            return false;
        // The baseline must agree with the report. Legacy final rewards may have
        // a model estimate just below one, even for an independently verified win.
        if (!victory && (won && point.Kind != "REWARD" || point.Pwin is not (>= 0 and <= 1) ||
                         Math.Abs(point.Pwin.Value - actual) >= 1e-5))
            return false;
        postCombat = new Outcome(actual, ai, !won && !aiWon, id.GetString()!);
        return true;
    }
}
