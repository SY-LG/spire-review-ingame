using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;

namespace SpireReviewInGame;

internal sealed partial class RunRating
{
    private enum Reveal { Battle, Cards, Event, Shop, Outcome }

    // Outcomes already have their own simulated expectation.
    private static readonly (string Name, double Baseline)[] Sources =
        [("战斗", -1.52), ("选牌", 3.40), ("事件", 0.60), ("商店", 5.30), ("随机结果", 0)];

    public readonly record struct LuckPart(string Name, int Count, double Points);
    public IReadOnlyList<LuckPart> LuckParts { get; private set; } = [];

    public static RunRating Luck(Report report, Func<int, (JsonElement Result, string? Missing)> lookup)
    {
        var rating = new RunRating();
        var fights = report.Points.Where(p => p.ReviewKind == "fight" && !string.IsNullOrEmpty(p.ReviewSource))
            .ToLookup(p => p.ReviewSource);
        var routes = report.Points.Where(p => p.ReviewKind == "route" && !string.IsNullOrEmpty(p.ReviewSource))
            .ToLookup(p => p.ReviewSource);
        var seen = new HashSet<(int Floor, string Options)>();
        var parts = new (int Count, double Sum)[Sources.Length];
        double weightSquares = 0;

        void Add(Reveal source, double p, double change)
        {
            double w = 4 * p * (1 - p);
            int i = (int)source;
            double value = Math.Clamp(100 * change - Sources[i].Baseline * w, -5, 5);
            rating._values.Add(value);
            parts[i].Count++;
            parts[i].Sum += value;
            weightSquares += w * w;
        }

        var frames = new Dictionary<string, int>();
        Position? last = null;
        for (int index = 0; index < report.Decisions.Count; index++)
        {
            var row = report.Decisions[index];
            if (row.Observation == "relic_counter") continue;
            if (!row.Combat && !string.IsNullOrEmpty(row.Id) && !frames.TryAdd(row.Id, index))
                frames[row.Id] = -1;
            var before = last;
            last = row;

            bool entered = before != null && row.Floor == before.Floor + 1;
            Reveal source;
            if (fights.Contains(row.Id))
                source = Reveal.Battle;
            else if (row.Kind == "CARDREWARD")
            {
                // An offer is revealed only once, even if its first opening was unscorable.
                if (row.CardOptions is { Count: > 0 } cards && cards.All(o => !string.IsNullOrEmpty(o?.Label)))
                {
                    if (!seen.Add((row.Floor, string.Join('\u001f', cards.Select(o => o.Label))))) continue;
                }
                else
                {
                    rating.Total++;
                    rating.Skip("选牌候选未核实");
                    continue;
                }
                source = Reveal.Cards;
            }
            else if (entered && row.Kind == "EVENT" && row.Ancient != true)
                source = Reveal.Event;
            else if (entered && (row.ScreenKind ?? row.Kind) == "SHOP")
                source = Reveal.Shop;
            else
                continue;

            rating.Total++;
            bool card = source == Reveal.Cards;
            bool adjacent = card
                ? before is { Kind: "REWARD", Verb: "CHOOSE_OPTION" } && before.Floor == row.Floor
                : before is { Kind: "MAP", Verb: "TRAVEL" } && entered;
            if (before == null || !adjacent || string.IsNullOrEmpty(row.Session) || before.Session != row.Session)
            {
                rating.Skip("缺少连续的揭晓前记录");
                continue;
            }

            double? prior = before.Pwin;
            if (!card && before.RouteOptions is { Count: > 0 } options)
            {
                // Compare against the chosen exit, never the value before choosing a route.
                var route = routes[before.Id];
                var chosen = options.Where(o => o?.Played == true).ToArray();
                if (chosen.Length != 1 || route.Count() != 1 || chosen[0].Win != route.First().Pwin)
                {
                    rating.Skip("所选路线估值未核实");
                    continue;
                }
                prior = chosen[0].Win;
            }

            if (string.IsNullOrEmpty(row.Model) || row.Model != before.Model ||
                prior is not (>= 0 and <= 1) || row.Pwin is not (>= 0 and <= 1) || before.ActionAfterPwin != row.Pwin)
            {
                rating.Skip("揭晓前后估值未核实");
                continue;
            }
            double p = prior.Value, q = row.Pwin.Value;
            if (source == Reveal.Battle)
            {
                var matches = fights[row.Id];
                var fight = matches.First();
                if (matches.Count() != 1 || fight.Floor != row.Floor || fight.Model != row.Model ||
                    fight.Session != row.Session || fight.ReviewBefore != row.Pwin)
                {
                    rating.Skip("战斗起点未核实");
                    continue;
                }
                if (rating.ReadOutcome(fight, lookup) is not { } post) continue;
                if (!string.IsNullOrEmpty(row.CombatAttempt) && row.CombatAttempt != post.Attempt)
                {
                    rating.Skip("战斗重放与入场记录不符");
                    continue;
                }
                // A verified AI death is a real zero, even if the player also died.
                q = post.Ai;
            }

            Add(source, p, q - p);
        }

        // The choice point holds the verified settlement, distinct from the
        // preceding reveal. A deterministic action must not dilute the score.
        var settled = new HashSet<int>();
        foreach (var group in report.Points.Where(x => x.ReviewKind == "choice").GroupBy(x => x.ReviewSource))
        {
            var point = group.First();
            if (point.ChoiceResults.Count == 0 && point.ReplayStatus.Length == 0) continue;
            if (group.Count() != 1 || !TryOutcomeChange(point, out double expected, out double change))
            {
                rating.Total++;
                rating.Skip("随机结果或实选预期未核实");
                continue;
            }
            if (Math.Abs(change) <= 1e-12) continue;
            rating.Total++;
            if (string.IsNullOrEmpty(point.ReviewSource) || !frames.TryGetValue(point.ReviewSource, out int start) || start < 0 ||
                report.Decisions[start] is not { ChoiceStatus: "completed", ChoiceResult: { } id } ||
                !frames.TryGetValue(id, out int end) || end <= start)
            {
                rating.Skip("随机结果缺少连续记录");
                continue;
            }
            if (!ComparablePath(report.Decisions, point, start, end) || !settled.Add(end))
            {
                rating.Skip("随机结果无法独立核实");
                continue;
            }
            Add(Reveal.Outcome, expected, change);
        }

        if (rating.Count == 0) return rating;
        double scale = 4 / Math.Sqrt(4 + weightSquares);
        rating.Score = Math.Clamp(50 + scale * rating._values.Sum(), 0, 100);
        rating.LuckParts = parts.Select((part, i) =>
            new LuckPart(Sources[i].Name, part.Count, scale * part.Sum)).ToArray();
        return rating;
    }

    private static bool TryOutcomeChange(Position point, out double expected, out double change)
    {
        expected = change = 0;
        // Uncertain option rankings still have a sampled mean for the actual pick.
        if (point.ReplayStatus.Length != 0 || point.Comparison is not ("stable" or "conservative" or "uncertain") ||
            point.Pwin is not (>= 0 and <= 1) || point.ReviewBefore is not (>= 0 and <= 1) ||
            point.ChoiceResults.Count(c => c.Played) != 1 ||
            point.PlayedOperation is not { ReplaySamples: > 1, Win: >= 0 and <= 1 } played)
            return false;

        expected = played.Win.Value;
        if (played.TargetCount == 0)
        {
            change = point.Pwin.Value - expected;
            return played.Targets.Count == 0 && !played.Conditional;
        }
        if (!played.ValidTargets) return false;
        var pick = played.Targets.Single(t => t.Played);
        if (pick.ReplaySamples < 2) return false;
        change = point.Pwin.Value - pick.Win!.Value;
        // Before a random menu appears the simulator follows its own first
        // pick. Compare like policies, then add only randomness after our pick.
        if (played.Conditional)
            change += played.Targets.Single(t => t.Ai).Win!.Value - expected;
        else
            expected = pick.Win.Value;
        return true;
    }

    private static bool ComparablePath(List<Position> rows, Position point, int start, int end)
    {
        var first = rows[start];
        var last = rows[end];
        if (string.IsNullOrEmpty(point.Session) || string.IsNullOrEmpty(point.Model) || first.Pwin != point.ReviewBefore ||
            first.Serial is not int from || last.Serial is not int to || to <= from ||
            last.Serial != point.Serial || last.Kind != point.Kind || last.Pwin is not (>= 0 and <= 1))
            return false;

        bool target = point.PlayedOperation!.TargetCount > 0;
        bool picked = false;
        for (int i = start; i <= end; i++)
        {
            var row = rows[i];
            if (row.Observation == "relic_counter") continue;
            // A resumed room can be the opening of a new, fully recorded choice.
            // A reload within that choice breaks the link to its settlement.
            if (row.Floor != point.Floor || row.Session != point.Session || row.Model != point.Model ||
                row.Continuity != first.Continuity || row.Combat || row.Reloaded || (i != start && row.RoomReloaded))
                return false;
            if (i == start || i == end) continue;
            // A separately revealed reward or nested decision owns its result.
            if (row.Kind is "CARDREWARD" or "BUNDLE" || row.ChoiceStatus == "completed") return false;
            if (row.Automatic) continue;
            if (target && !picked && row is { Kind: "CARDSELECT", Verb: "SELECT_CARD" })
            {
                picked = true;
                continue;
            }
            if (picked && row is { Kind: "CARDSELECT" or "CONFIRM", Verb: "CONFIRM_SELECTION" }) continue;
            // Without a per-target mean, the simulation used the first legal
            // recommendation for every follow-up. A different play is not luck.
            if (row.Top.FirstOrDefault()?.Played != true) return false;
        }
        return !target || picked;
    }
}
