using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;

namespace SpireReviewInGame;

internal sealed partial class ReviewView
{
    // The actual hand stays on the real timeline. An AI selection only lives in its own result.
    private sealed record ModelStep(Position Hand, string Source, int Count, bool HasContext,
        bool NextTurn, string? Finish);

    private bool ViewingModel => _aiStep >= 0 && _pileLens != Lens.Hands;
    private string ModelSource => _pileLens == Lens.Rounds ? AiDecision : AiTakeover;
    private JsonElement ModelResult => Result(_pileLens == Lens.Rounds ? 0 : _first);
    private static JsonElement Steps(JsonElement turn, Lens lens) =>
        Field(turn, lens == Lens.Rounds ? "modelActions" : "actions");
    private static JsonElement AtStep(JsonElement steps, int index) =>
        steps.ValueKind == JsonValueKind.Array && index >= 0 && index < steps.GetArrayLength()
            ? steps[index] : default;
    private static bool CanInspect(JsonElement action) =>
        Valid(Field(action, "before")) || Valid(Field(action, "inventory"));

    private static double? ModelWinChance(JsonElement action) =>
        Field(action, "pwin") is { ValueKind: JsonValueKind.Number } n && n.TryGetDouble(out double win) &&
        win is >= 0 and <= 1 ? win : null;

    private ModelStep? ReadModelStep()
    {
        if (!ViewingModel) return null;
        var result = ModelResult;
        var turn = Turn(result, _round);
        var steps = Steps(turn, _pileLens);
        var action = AtStep(steps, _aiStep);
        if (!CanInspect(action))
        {
            CloseInventory();
            return null;
        }
        var before = Field(action, "before");
        var hand = Valid(before) ? before.Deserialize<Position>(InventoryJson)! : new Position();
        bool hasContext = hand.Context != null;
        hand.Context ??= new HandContext();
        hand.Context.Inventory = StepInventory(action);
        hand.Round = _round;
        hand.Pwin = ModelWinChance(action);
        var top = Field(action, "top");
        if (top.ValueKind == JsonValueKind.Array)
            hand.Top = top.Deserialize<List<Choice>>(InventoryJson)!;
        hand.Chosen = hand.Top.FirstOrDefault(o => o.Ai)?.Label
            ?? SequenceLabel(CombatReviewPanel.FormatModelAction(action));

        var next = AtStep(steps, _aiStep + 1);
        bool crossed = false;
        string? finish = null;
        if (_aiStep + 1 == steps.GetArrayLength())
        {
            // A new independent turn starts from the player's state. Never borrow its estimate.
            bool continuous = _pileLens == Lens.Replay;
            if (continuous)
            {
                next = AtStep(Steps(Turn(result, _round + 1), Lens.Replay), 0);
                crossed = Valid(next);
            }
            var end = continuous ? result : turn;
            if (Yes(end, "modelEnded") && (!continuous || Num(Many(result, "turns").LastOrDefault(), "turn") == _round))
            {
                var won = Field(end, "modelWon").ValueKind;
                var hp = Num(end, continuous ? "modelFinalHp" : "modelHpAfter");
                var outcome = won == JsonValueKind.True ? "胜利" : won == JsonValueKind.False ? "战败" : "战斗结束";
                finish = outcome + (hp.HasValue ? $"  ·  剩余 {hp} HP" : "");
            }
        }
        hand.ActionAfterPwin = ModelWinChance(next);
        return new ModelStep(hand, ModelSource, steps.GetArrayLength(), hasContext, crossed, finish);
    }

    private (int Round, int Index)? AdjacentModelStep(int direction)
    {
        var result = ModelResult;
        var steps = Steps(Turn(result, _round), _pileLens);
        int index = _aiStep + direction;
        if (CanInspect(AtStep(steps, index))) return (_round, index);
        if (steps.ValueKind != JsonValueKind.Array || index >= 0 && index < steps.GetArrayLength()) return null;
        int round = _round + direction;
        var adjacent = Steps(Turn(result, round), _pileLens);
        if (adjacent.ValueKind != JsonValueKind.Array) return null;
        index = direction > 0 ? 0 : adjacent.GetArrayLength() - 1;
        return CanInspect(AtStep(adjacent, index)) ? (round, index) : null;
    }
}
