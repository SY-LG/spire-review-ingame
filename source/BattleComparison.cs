using System;
using System.Linq;
using System.Text.Json;
using Godot;

namespace SpireReviewInGame;

internal sealed partial class ReviewView
{
    private const string AiDecision = "AI 决策";
    private const string AiTakeover = "AI 托管";
    private const string WaitingForBattle = "等待计算…";
    private bool _expanded = true;
    // Changing the dropdown is a draft. Only Start can commit it to _first.
    private int _startChoice = 1;

    private static bool IsDivergent(JsonElement turn) => Yes(turn, "ok") && Yes(turn, "isDiff");

    private void BattleSummary(HBoxContainer row, Fight f)
    {
        int size = DetailWidth < 1130 ? 14 : 16;
        var stats = Row(row, size == 14 ? 12 : 20);
        var hint = Hint(f);
        void MetricLabel(string value, Color color)
        {
            var label = TextCell(stats, value, size, color);
            label.CustomMinimumSize = new Vector2(_font.GetStringSize(value, fontSize: size).X + 3, 0);
            label.TooltipText = hint;
        }
        Symbol(stats, "hp", Red, "战斗血量");
        MetricLabel($"实战  {Number(f.Start)} → {Number(f.End)}", ResultBlue);
        MetricLabel("AI 整场  " + (f.Ai.HasValue ? Number(f.Ai) : f.State), AiPurple);
        MetricLabel("血量差  " + Signed(f.Gap, ""), Tint(f.Gap));
        MetricLabel($"胜率  {Percent(f.Node.ReviewBefore)} → {Percent(f.Node.Pwin)}", Ink);
        MetricLabel(WinText(f.Win) + " 个百分点", Tint(f.Win));
    }

    private void ComparisonControls(HBoxContainer line)
    {
        if (MissingLegacyCombat(_floor)) return;
        if (Valid(Result(0)) || _combatPanel.Running(_run, _floor, 0)) return;
        if (!_errorsAB.ContainsKey((_run!, _floor, 0))) return;
        Pick(line, "重试分歧", () => RequestLab(0),
            disabled: _combatPanel.ManualBusy, tip: "从每个实战回合初出发，独立模拟一回合");
    }

    private void StartTakeover()
    {
        if (_combatPanel.ManualBusy) return;
        if (_pileLens == Lens.Replay) CloseInventory();
        _first = _startChoice;
        if (!Valid(Result(_first)) || _errorsAB.ContainsKey((_run!, _floor, _first)))
            RequestLab(_first);
        _dirty = true;
    }

    private void RenderBattleComparison(int[] real, JsonElement diff, JsonElement replay, int y, ModelStep? model)
    {
        if (_hands.Length > 0) PlotHands();
        var nav = Row(_lab, 8);
        var turn = Turn(diff, _round);
        if (_startChoice != _first) replay = default;
        var runTurn = Turn(replay, _round);
        var summary = _expanded ? "" : TurnStatus(turn);
        if (!_expanded && DetailWidth >= 820)
        {
            var single = Yes(turn, "ok") ? Num(turn, "modelHpAfter") : null;
            summary += $"   ·   回合末    实战 {Number(ActualHp(_round, diff))}    {AiDecision} {Number(single)}    {AiTakeover} {Number(ReplayHp(replay, _round))} HP";
        }
        HandNav(nav, summary, model);
        Pick(nav, _expanded ? "收起打法  ▴" : "展开打法  ▾", () =>
        {
            _expanded = !_expanded;
            if (_detailArea != null) _detailArea.ScrollVertical = 0;
            _dirty = true;
        }, _expanded);

        foreach (int start in new[] { 0, _startChoice })
            if (_errorsAB.TryGetValue((_run!, _floor, start), out var error) && error != CombatReviewPanel.Stopped)
                TextCell(_lab, (start == 0 ? "分歧分析 · " : $"T{start} 托管 · ") + error, 14, Red, wrap: true);

        var body = HandArea(_lab, y);
        if (_expanded)
        {
            var panel = Surface(body, 0);
            ComparisonRows(Vertical(panel, Compact ? 3 : 5), real, turn, replay, runTurn, DetailWidth >= 620);
        }
        Hands(body, model);
    }

    private string TurnStatus(JsonElement turn)
    {
        if (MissingLegacyCombat(_floor)) return "旧版录制缺少战斗操作，仅显示实战记录";
        if (Yes(turn, "ok")) return "";
        if (Valid(turn))
            return Field(turn, "error").ValueKind == JsonValueKind.String
                ? "对比失败 · " + Field(turn, "error").GetString() : "对比失败";
        if (Valid(Result(0))) return "无对应实战回合";
        return BattleProgress(0);
    }

    private string BattleProgress(int start)
    {
        if (_errorsAB.TryGetValue((_run!, _floor, start), out var error))
            return error == CombatReviewPanel.Stopped ? error : "计算失败，请重试";
        if (_combatPanel.Running(_run, _floor, start)) return "正在计算…";
        if (_combatPanel.Waiting(_run, _floor, start)) return WaitingForBattle;
        if (_queueRun != _run) return "";
        if (_scanError.Length > 0) return "无法读取战斗录制";
        if (_recorded != null && !_recorded.ContainsKey(_floor)) return "缺少录制数据，无法计算";
        // Only opened comparisons and T1 takeovers enter the automatic queue.
        if (start == 0 ? !_diffRequested.Contains(_floor) : start != 1 || !_jobs.Contains(_floor))
            return "";
        return _paused ? "分析已暂停" : WaitingForBattle;
    }

    // The badge belongs to the two independently compared rows, never to the takeover.
    private VBoxContainer ComparisonPair(VBoxContainer parent, bool divergent)
    {
        var color = divergent ? new Color("ffac86") : new Color("89dcb6");
        string caption = divergent ? "分歧" : "吻合";
        var pair = Row(parent, 6);
        var badge = Vertical(pair, 2);
        badge.CustomMinimumSize = new Vector2(Tight ? 42 : 48, 0);
        badge.Alignment = BoxContainer.AlignmentMode.Center;
        badge.AccessibilityName = "实战与 AI 决策 · " + caption;
        var icon = new Control { CustomMinimumSize = new Vector2(34, 36), MouseFilter = Control.MouseFilterEnum.Ignore };
        badge.AddChild(icon);
        var text = TextCell(badge, caption, 14, color);
        text.HorizontalAlignment = HorizontalAlignment.Center;
        text.TooltipText = divergent ? "实战与 AI 决策的回合末局面有差异" : "实战与 AI 决策的回合末局面等价";

        var tint = Box(new Color(color, .09f), Colors.Transparent, 0, 0);
        pair.Draw += () => pair.DrawStyleBox(tint, new Rect2(0, 0, badge.Size.X, pair.Size.Y));
        icon.Draw += () =>
        {
            var c = icon.Size / 2;
            icon.DrawCircle(c, 18, new Color(color, .13f), true, -1, true);
            icon.DrawCircle(c, 15, Inner, true, -1, true);
            icon.DrawCircle(c, 15, color, false, 1.2f, true);
            if (divergent)
                icon.DrawLine(c + new Vector2(-7, 0), c + new Vector2(7, 0), color, 2.5f, true);
            else
                icon.DrawPolyline(new[] { c + new Vector2(-7, 0), c + new Vector2(-2, 5), c + new Vector2(7, -5) }, color, 2.3f, true);
        };
        icon.Resized += icon.QueueRedraw;
        pair.Resized += pair.QueueRedraw;
        var routes = Vertical(pair, Compact ? 3 : 5);
        routes.SizeFlagsHorizontal = Grow;
        return routes;
    }

    private void ComparisonRows(VBoxContainer list, int[] real, JsonElement turn, JsonElement replay,
        JsonElement runTurn, bool horizontal)
    {
        var playerHp = ActualHp(_round, Result(0));
        bool compared = Yes(turn, "ok");
        int? aiHp = compared ? Num(turn, "modelHpAfter") : null;
        var pair = compared ? ComparisonPair(list, IsDivergent(turn)) : list;
        var (player, _) = Route(pair, "实战", ResultBlue, playerHp, horizontal, false);
        var rows = PlayerActions(turn);
        if (rows.Length == 0) TextCell(player, "无实战操作", 14, Muted);
        else
        {
            var flow = ActionFlow(player);
            foreach (var (action, link) in rows)
            {
                string name = SequenceLabel(action);
                if (link == null) { PlainAction(flow, name, Ink); continue; }
                bool picker = link.Kind == "CARDSELECT" && Field(turn, "playerActions").ValueKind == JsonValueKind.Array;
                var before = picker ? link.ChoiceBeforePwin : link.Pwin;
                var after = link.ActionAfterPwin;
                string tip = name + (picker ? " · 选牌全程" : "") + $"\n{Pc(before)} → {Pc(after)}";
                if (after - before is { } delta) tip += "   " + Delta(delta);
                var button = ActionButton(flow, name, () => ChooseHand(link), !ViewingModel && link.Id == _handId, Ink, tip);
                button.AccessibilityName = $"实战第 {Array.IndexOf(_hands, link) + 1} 手 · {name}";
            }
        }
        RuleAB(pair);
        var (one, _) = Route(pair, AiDecision, AiPurple, aiHp, horizontal, false);
        if (compared) ModelActions(one, turn, Lens.Rounds);
        else if (TurnStatus(turn) is { Length: > 0 } status) TextCell(one, status, 14, Muted, wrap: true);

        RuleAB(list);
        var (continuous, options) = Route(list, AiTakeover, AiPurple, ReplayHp(replay, _round), horizontal);
        if (MissingLegacyCombat(_floor))
        {
            TextCell(continuous, "本局缺少战斗操作记录，无法托管。", 14, Muted, wrap: true);
            return;
        }
        var controls = Row(options, 6);
        var starts = real.Append(1).Distinct().Order().ToArray();
        var menu = Menu(controls, starts.Select(t => $"从 T{t} 起").ToArray(),
            Array.IndexOf(starts, _startChoice), i =>
            {
                if (_pileLens == Lens.Replay) CloseInventory();
                _startChoice = starts[i];
                _dirty = true;
            }, 112);
        menu.Disabled = _combatPanel.ManualBusy;
        menu.AccessibilityName = "AI 托管起点";
        if (Valid(replay))
        {
            TextCell(controls, "最终 " + Outcome(replay, "model"), 14, AiPurple, right: horizontal, wrap: true)
                .TooltipText = $"最终结果    实战 {Outcome(replay, "player")}    AI {Outcome(replay, "model")}";
        }
        else
        {
            var progress = Valid(Result(_startChoice)) ? "" : BattleProgress(_startChoice);
            if (progress.Length > 0) TextCell(continuous, progress, 14, Muted, wrap: true);
            if (!_combatPanel.Running(_run, _floor, _startChoice) && !_combatPanel.Waiting(_run, _floor, _startChoice))
                Pick(controls, progress == WaitingForBattle ? "优先计算" : "开始重打", StartTakeover,
                    disabled: _combatPanel.ManualBusy, padding: 3,
                    tip: $"从第 {_startChoice} 回合初托管至战斗结束，优先使用已有结果");
            return;
        }
        if (_round < _first) TextCell(continuous, "接管前 · 沿用实战", 14, Muted);
        else if (Valid(runTurn)) ModelActions(continuous, runTurn, Lens.Replay);
        else TextCell(continuous, "没有对应的托管回合", 14, Muted);
    }

    private (VBoxContainer Body, VBoxContainer Note) Route(VBoxContainer parent, string title, Color color,
        int? hp, bool horizontal, bool withNote = true)
    {
        var row = Row(parent, 8);
        bool stackHp = horizontal && !withNote;
        BoxContainer heading = stackHp ? Vertical(row, 0) : Row(row, 4);
        if (stackHp)
        {
            heading.CustomMinimumSize = new Vector2(Tight ? 62 : 72, 0);
            heading.SizeFlagsVertical = Control.SizeFlags.ShrinkCenter;
        }
        else if (horizontal) heading.CustomMinimumSize = new Vector2(Tight ? 135 : 155, 0);
        else heading.SizeFlagsHorizontal = Grow;
        TextCell(heading, title, Tight ? 14 : 16, color);
        TextCell(heading, Number(hp) + " HP", Tight || stackHp ? 14 : 16, color, Tight ? 62 : 72, !stackHp).TooltipText = title + " · 回合末血量";
        var body = Vertical(horizontal ? row : parent, 5);
        body.SizeFlagsHorizontal = Grow;
        if (horizontal) body.SizeFlagsVertical = Control.SizeFlags.ShrinkCenter;
        if (!horizontal || !withNote) return (body, body);
        var note = Vertical(row, 3);
        note.CustomMinimumSize = new Vector2(Math.Clamp(DetailWidth * .31f, 218, 470), 0);
        note.SizeFlagsVertical = Control.SizeFlags.ShrinkCenter;
        return (body, note);
    }

    private static HFlowContainer ActionFlow(Node parent)
    {
        var flow = new HFlowContainer { SizeFlagsHorizontal = Grow };
        flow.AddThemeConstantOverride("h_separation", 5);
        flow.AddThemeConstantOverride("v_separation", 4);
        parent.AddChild(flow);
        return flow;
    }

    private int ChipWidth => Math.Clamp((int)DetailWidth - 438, 155, 350);
    private void PlainAction(Node flow, string name, Color color)
    {
        var label = TextCell(flow, name, 14, color);
        label.SizeFlagsHorizontal = Control.SizeFlags.ShrinkBegin;
        label.CustomMinimumSize = new Vector2(Math.Min(ChipWidth, _font.GetStringSize(name, fontSize: 14).X + 2), 27);
    }

    private Button ActionButton(Node flow, string name, Action on, bool selected, Color color, string tip)
    {
        var button = Pick(flow, name, on, selected, tip: tip, padding: 3);
        button.AddThemeFontSizeOverride("font_size", 14);
        button.AddThemeColorOverride("font_color", selected ? Mark : color);
        button.MouseDefaultCursorShape = Control.CursorShape.PointingHand;
        button.ClipText = true;
        button.CustomMinimumSize = new Vector2(Math.Min(ChipWidth, _font.GetStringSize(name, fontSize: 14).X + 14), 27);
        return button;
    }

    private void ModelActions(VBoxContainer parent, JsonElement turn, Lens source)
    {
        var flow = ActionFlow(parent);
        int count = 0;
        foreach (var action in Many(turn, source == Lens.Rounds ? "modelActions" : "actions"))
        {
            int index = count++;
            var name = SequenceLabel(CombatReviewPanel.FormatModelAction(action));
            if (!CanInspect(action)) { PlainAction(flow, name, AiPurple); continue; }
            bool selected = _pile.HasValue && _pileLens == source && _aiStep == index;
            string tip = selected ? "再次点击返回实战" : Valid(Field(action, "before"))
                ? "查看 AI 操作前的局面、牌堆与备选" : "旧版仅记录了遗物和牌堆";
            var button = ActionButton(flow, name, () =>
            {
                if (selected) CloseInventory();
                else OpenPile(_pile ?? Pile.Draw, index, source);
            }, selected, AiPurple, name + "\n" + tip);
            button.AccessibilityName = (source == Lens.Rounds ? AiDecision : AiTakeover) + $"第 {index + 1} 手 · {name}";
        }
        if (count == 0) TextCell(parent, "没有操作记录", 14, Muted);
    }
}
