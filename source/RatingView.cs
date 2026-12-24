using System;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Text.Json;
using System.Threading.Tasks;
using Godot;

namespace SpireReviewInGame;

internal sealed partial class ReviewView
{
    private VBoxContainer _ratingView = null!;
    private Control _radar = null!;
    private RatingAxis _decisionAxis = null!, _combatAxis = null!, _luckAxis = null!;
    private Label _playerKey = null!, _aiKey = null!;
    private Label _decisionStatus = null!, _battleStatus = null!;
    private Button _targetAction = null!;
    private RunRating? _decisions, _aiDecisions, _combat, _luck;
    private Task<Report>? _targetJob;
    private bool _stoppingTargets;
    private bool _ratingBusy;
    private readonly HashSet<(string Path, string SavedAt)> _requestedTargets = new();

    private static string RatingNumber(double? score) =>
        score?.ToString("0.0", CultureInfo.InvariantCulture) ?? "—";

    private sealed record RatingAxis(Label Title, Label Player, Label Ai)
    {
        public void Show(double? player, double? ai, string playerHint, string aiHint)
        {
            Player.Text = RatingNumber(player);
            Ai.Text = RatingNumber(ai);
            Player.TooltipText = playerHint;
            Ai.TooltipText = aiHint;
        }
    }

    private void MountRating(VBoxContainer main)
    {
        _ratingView = Vertical(main, 8);
        _ratingView.SizeFlagsVertical = Grow;
        var row = Row(_ratingView, 10);
        row.SizeFlagsVertical = Grow;
        _radar = new Godot.Panel {
            SizeFlagsHorizontal = Grow, SizeFlagsVertical = Grow, SizeFlagsStretchRatio = .628f,
            CustomMinimumSize = new Vector2(0, 245),
            MouseFilter = Control.MouseFilterEnum.Pass
        };
        _radar.AddThemeStyleboxOverride("panel", Box(Inner, Line, 1, 0));
        row.AddChild(_radar);
        _playerKey = Caption("玩家", PlayerGold, "金色实线代表本局实际表现。");
        _aiKey = Caption("AI", AiPurple, "紫色虚线代表 AI 第一推荐、战斗基准和本局共享的运气。");
        _decisionAxis = Axis("决策");
        _combatAxis = Axis("战斗");
        _luckAxis = Axis("运气");
        _radar.Draw += DrawRatingRadar;
        _radar.Resized += LayoutRating;

        var sidebar = MountAchievements(row);
        _decisionStatus = Label("", 14, Mark, wrap: true);
        _battleStatus = Label("", 14, Mark, wrap: true);
        foreach (var status in new[] { _decisionStatus, _battleStatus })
        {
            status.MouseFilter = Control.MouseFilterEnum.Pass;
            sidebar.AddChild(status);
        }
        _targetAction = Pick(sidebar, "继续分析全部选牌", () =>
        {
            if (_targetJob != null && _targetJob == _reportTask && _analysisRun?.Path == _reviewedRun)
            {
                _stoppingTargets = true;
                _worker.CancelAnalysis();
                _dirty = true;
            }
            else if (_reviewedRun != null && _report != null)
                _requestedTargets.Remove((_reviewedRun, _report.SavedAt));
        });
        _targetAction.SizeFlagsHorizontal = Control.SizeFlags.ShrinkBegin;
        _targetAction.Hide();

        Label Caption(string text, Color color, string hint = "", bool interactive = true)
        {
            var label = Label(text, 16, color);
            label.HorizontalAlignment = HorizontalAlignment.Center;
            label.VerticalAlignment = VerticalAlignment.Center;
            label.ClipText = false;
            label.TextOverrunBehavior = TextServer.OverrunBehavior.NoTrimming;
            label.TooltipText = hint;
            label.MouseFilter = interactive ? Control.MouseFilterEnum.Stop : Control.MouseFilterEnum.Ignore;
            if (interactive) label.MouseDefaultCursorShape = Control.CursorShape.Help;
            _radar.AddChild(label);
            return label;
        }

        RatingAxis Axis(string name) =>
            new(Caption(name, Ink, interactive: false), Caption("—", PlayerGold), Caption("—", AiPurple));
    }

    private void TickRating()
    {
        if (_tab != Tab.Rating || !_overlay.Visible || _report == null || _reviewedRun == null) return;
        // Use the normal cancellable analysis slot. A failed or cancelled batch
        // must never restart on its own on the next frame or on a tab switch.
        if (_decisions?.Pending > 0 && CanExpandTargets() &&
            _requestedTargets.Add((_reviewedRun, _report.SavedAt)))
        {
            StartDeepAnalysis(ReviewWorker.AllTargets);
            _targetJob = _reportTask;
            _stoppingTargets = false;
        }
        if (_dirty || _ratingBusy != (_reportTask != null))
            RenderRating();
    }

    private bool CanExpandTargets() =>
        _report is { Original: false, SavedAt.Length: > 0 } && SelectedRun?.Path == _reviewedRun &&
        _reportTask == null && _listTask == null && _readTask == null && !_analysisBlocked &&
        _pendingAnalysis == null;

    private void RenderRating()
    {
        _dirty = false;
        _ratingBusy = _reportTask != null;
        if (_targetJob != _reportTask) _targetJob = null;
        _targetAction.Hide();
        _decisions = _aiDecisions = _combat = _luck = null;
        if (_report == null || _reviewedRun is not { } path) return;
        bool current = _analysisRun?.Path == path;
        bool preview = current && !_deepAnalysis && _report.SavedAt.Length == 0;
        _decisions = RunRating.Decisions(_report);
        string decisionState = preview ? "正在分析本局" : "";
        if (!preview && _decisions.Pending > 0)
        {
            bool active = current && _targetJob != null;
            _targetAction.Visible = active || CanExpandTargets() && _requestedTargets.Contains((path, _report.SavedAt));
            _targetAction.Disabled = active && (_stoppingTargets || _pendingAnalysis != null);
            _targetAction.Text = active ? _targetAction.Disabled ? "正在停止…" : "停止补算选牌" : "重新补算选牌";
            decisionState = _report.Original || _report.SavedAt.Length == 0 ? "重新分析本局后可补全选牌" :
                current ? "正在分析选牌" : $"还有 {_decisions.Pending} 次选牌待分析";
        }
        _aiDecisions = RunRating.Decisions(_report, aiFirst: true);
        _combat = RunRating.Combat(Battles(_report), Lookup);
        _luck = RunRating.Luck(_report, Lookup);
        _decisionAxis.Show(_decisions.Score, _aiDecisions.Score,
            "玩家决策\n" + _decisions.Coverage("次"), "AI 一选\n" + _aiDecisions.Coverage("次"));
        _combatAxis.Show(_combat.Score, RunRating.CombatBaseline,
            "玩家战斗\n" + _combat.Coverage("场"), $"AI 战斗基准固定为 {RunRating.CombatBaseline} 分。");

        string luckHint = "双方共享运气  ·  50 分为中性\n" + _luck.Coverage("次");
        if (_luck.Count > 0)
            luckHint += "\n\n各项对运气分的贡献（限分前）\n" +
                string.Join("\n", _luck.LuckParts.Select(p => $"{p.Name}  ·  {p.Count} 次    " +
                    (p.Count == 0 ? "—" : p.Points.ToString("+0.0;-0.0;0.0", CultureInfo.InvariantCulture))));
        _luckAxis.Show(_luck.Score, _luck.Score, luckHint, luckHint);

        if (decisionState.Length > 0 && _decisions.Count > 0)
            decisionState = "决策暂计  ·  " + decisionState;
        _decisionStatus.Text = _decisionStatus.TooltipText = decisionState;
        _decisionStatus.Visible = decisionState.Length > 0;

        string pending = (_combat.Pending > 0, _luck.Pending > 0) switch
        {
            (true, true) => "战斗与运气", (true, false) => "战斗", (false, true) => "运气", _ => ""
        };
        string state = pending.Length == 0 ? "" :
            pending + (_combat.Count + _luck.Count > 0 ? "暂计" : "待分析");
        _battleStatus.Text = state.Length > 0 && _paused ? state + "\nAI 托管已暂停" : state;
        _battleStatus.Visible = state.Length > 0;
        _battleStatus.TooltipText = $"等待 {_combat.Pending} 场战斗结果，涉及 {_luck.Pending} 个运气节点。";
        var earned = preview ? RunAchievements.None : RunRating.Earned(_report, _decisions, _aiDecisions, _combat, _luck);
        ShowAchievements(path, earned, preview || _decisions.Pending > 0 || _combat.Pending > 0 || _luck.Pending > 0);
        LayoutRating();

        (JsonElement, string?) Lookup(int floor)
        {
            var key = (path, floor, 1);
            if (_queueRun != path) return default;
            if (_errorsAB.ContainsKey(key)) return (default, "重放未核实");
            if (_resultsAB.TryGetValue(key, out var result)) return (result, null);
            if (_scanError.Length > 0) return (default, "无法读取战斗录制");
            if (_recorded != null && !_recorded.ContainsKey(floor)) return (default, "缺少战斗录制");
            return default;
        }
    }
}
