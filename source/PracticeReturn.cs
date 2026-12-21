using System;
using System.Collections.Generic;
using System.Linq;
using Godot;
using MegaCrit.Sts2.Core.Nodes;
using MegaCrit.Sts2.Core.Runs;

namespace SpireReviewInGame;

internal sealed partial class ReviewView
{
    private PracticeOrigin? _practiceOrigin;

    // Capture at the click, before the bridge runs. Commit only when the sandbox
    // actually takes over. A restart or another launch inside practice keeps it.
    private Action PreparePractice()
    {
        var origin = _practiceOrigin ?? new PracticeOrigin(this);
        return () =>
        {
            _practiceOrigin ??= origin;
            _overlay.Hide();
            TickReplayQueue();
        };
    }

    private bool ReturnFromPractice()
    {
        // CleanUp also runs on restarts. Wait for isolation to end and the old
        // run scene to disappear, including when exiting via the game's menu.
        if (_practiceOrigin is not { } origin || PracticeSandbox.IsIsolated)
            return false;
        if (PracticeSandbox.State != PracticeState.Idle || RunManager.Instance?.DebugOnlyGetState() != null)
        {
            _practiceOrigin = null;
            return false;
        }
        if (NRun.Instance != null)
            return false;

        _practiceOrigin = null;
        _activeDialog?.Hide();
        _overlay.Show();
        _open.Hide();
        origin.Restore(this);
        return true;
    }

    // Keep the report and logical selection, never the battle controls. The
    // player can use F4 to browse a different run while the practice is active.
    private sealed class PracticeOrigin(ReviewView view)
    {
        private readonly string _path = view._reviewedRun!;
        private readonly Report _report = view._report!;
        private readonly Tab _tab = view._tab;
        private readonly string? _position = view._positionId;
        private readonly ComparisonState? _comparison = view._comparisonState;
        private readonly int _sort = view._sort.Selected;
        private readonly string[] _scope = view._scope.ToArray();
        private readonly bool _zoom = view._zoom.ButtonPressed;

        private readonly bool _expanded = view._expanded;
        private readonly int _startChoice = view._startChoice;
        private readonly Lens _pileLens = view._pileLens;
        private readonly int _floor = view._floor, _round = view._round, _first = view._first;
        private readonly string? _hand = view._handId;
        private readonly SortBy _order = view._order;
        private readonly bool _collapsed = view._collapsed, _showSide = view._showSide;
        private readonly Pile? _pile = view._pile;
        private readonly int _aiStep = view._aiStep;
        private readonly string? _entry = view._openEntry, _cursor = view._cursor;

        private readonly double _runsY = view._runs.GetVScrollBar().Value;
        private readonly int _reportY = view._reportArea.ScrollVertical;
        private readonly ListScroll _list = view.InLab ? default : view.CaptureListScroll();
        private readonly int _detailY = view.InLab ? view._detailArea?.ScrollVertical ?? 0 : view._detailScroll.ScrollVertical;
        private readonly int _battleY = view._battleScroll?.ScrollVertical ?? view._savedBattleScroll;
        private readonly int _pileY = view._pileScroll?.ScrollVertical ?? 0;

        public void Restore(ReviewView v)
        {
            // Prefer newer analysis for this run. Discard any pending read for
            // the page visited during practice without cancelling analysis.
            var report = (v._reviewedRun == _path ? v._report : null)
                ?? (v._analysisRun?.Path == _path ? v._analysisPreview : null)
                ?? v._saved.GetValueOrDefault(_path) ?? _report;
            v._readTask = null;
            v._readRun = null;
            v._selectedRun = v._index.Runs.FindIndex(run => run.Path == _path);
            if (v._selectedRun >= 0) v._runs.Select(v._selectedRun);
            else v._runs.DeselectAll();

            // Set both run identifiers and the tab before Display so SwitchLab
            // treats this as a refresh, not a transition from another page.
            v._reviewedRun = v._run = _path;
            v._tab = _tab;
            v._positionId = _position;
            v._comparisonState = _comparison;
            v._sort.Select(_sort);
            v._scope.Clear();
            v._scope.UnionWith(_scope);
            v.SyncScopeMenu();
            v._zoom.SetPressedNoSignal(_zoom);

            (v._floor, v._round, v._first, v._handId) = (_floor, _round, _first, _hand);
            (v._startChoice, v._expanded, v._pileLens) = (_startChoice, _expanded, _pileLens);
            (v._order, v._collapsed, v._showSide) = (_order, _collapsed, _showSide);
            (v._pile, v._aiStep, v._openEntry, v._cursor) = (_pile, _aiStep, _entry, _cursor);
            v._reveal = v._resetPileScroll = v._revealEntry = false;
            v._battleScroll = v._detailArea = v._pileScroll = null;
            v._savedBattleScroll = _battleY;
            v.Display(report, preserveSelection: true);
            v.UpdateActions();

            // ItemList can auto-scroll to its selection on the first draw.
            // Apply offsets after that draw and the next battle panel rebuild.
            v._tree.ProcessFrame += AfterLayout;
            void AfterLayout()
            {
                v._tree.ProcessFrame -= AfterLayout;
                Callable.From(() => RestoreScroll(v)).CallDeferred();
            }
        }

        private void RestoreScroll(ReviewView v)
        {
            if (!GodotObject.IsInstanceValid(v._overlay) || !v._overlay.Visible ||
                v._reviewedRun != _path || v._tab != _tab ||
                (v.InLab ? v._floor != _floor || v._round != _round || v._handId != _hand
                         : v._positionId != _position)) return;
            v._runs.GetVScrollBar().Value = _runsY;
            v._reportArea.ScrollVertical = _reportY;
            if (v.InLab)
            {
                if (v._detailArea != null) v._detailArea.ScrollVertical = _detailY;
                if (v._battleScroll != null) v._battleScroll.ScrollVertical = _battleY;
                if (v._pileScroll != null) v._pileScroll.ScrollVertical = _pileY;
            }
            else
            {
                v.RestoreListScroll(_list);
                v._detailScroll.ScrollVertical = _detailY;
            }
        }
    }
}
