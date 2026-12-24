using System;
using System.Collections.Generic;
using System.Text.Json;

namespace SpireReviewInGame;

/// <summary>UI-thread dispatcher. The view owns pending jobs and results. Workers never share streams.</summary>
internal sealed class CombatScheduler : IDisposable
{
    private readonly CombatReviewPanel _primary, _second;
    private readonly CombatCapacity _capacity;
    private readonly Dictionary<int, CombatReviewPanel> _owners = new();
    private string? _path;
    private bool _parallel;

    public event Action<string, int, int, JsonElement, string>? Finished;
    public string LimitReason { get; private set; } = "";
    public string LimitDetail { get; private set; } = "";
    public bool Parallel
    {
        get => _parallel;
        set
        {
            if (_parallel == value) return;
            _parallel = value;
            _owners.Clear();
            LimitReason = LimitDetail = "";
            if (!value) RetireSecondIfIdle();
        }
    }

    public CombatScheduler(string bridge, string python, CombatCapacity? capacity = null)
    {
        _primary = new CombatReviewPanel(bridge, python);
        _second = new CombatReviewPanel(bridge, python);
        _capacity = capacity ?? new CombatCapacity();
        _primary.Finished += Publish;
        _second.Finished += Publish;
        // No result is published for a lost transport. The normal queue will
        // pick up the unfinished work on the primary, whose errors remain visible.
        _second.AutomaticWorkerLost += reason =>
        {
            LimitReason = "战斗进程中断";
            LimitDetail = reason;
        };
    }

    private void Publish(string path, int floor, int start, JsonElement data, string error)
    {
        if (_path == path) Finished?.Invoke(path, floor, start, data, error);
    }

    private bool AllowSecond => Parallel && LimitReason.Length == 0;
    public bool Busy => _primary.Busy || _second.Busy;
    public bool ManualBusy => _primary.ManualBusy || _second.ManualBusy;
    public bool Automatic => Busy && !ManualBusy;
    public bool ReadingCaches => _primary.ReadingCaches;
    public bool AutomaticDiff => _primary.AutomaticDiff || _second.AutomaticDiff;
    public bool AutomaticReplay => _primary.AutomaticReplay || _second.AutomaticReplay;
    public bool Running(string? path, int floor, int start) =>
        _primary.Running(path, floor, start) || _second.Running(path, floor, start);
    public bool Waiting(string? path, int floor, int start) =>
        _primary.Waiting(path, floor, start) || _second.Waiting(path, floor, start);
    public bool CanSchedule => !ReadingCaches && !ManualBusy &&
        (!_primary.Busy || (AllowSecond && !_second.Busy));
    public string Progress => _second.ManualBusy || !_primary.Busy ? _second.Progress :
        _second.Busy && !_primary.ManualBusy ? _primary.Progress + "\n" + _second.Progress : _primary.Progress;
    public string ParallelProgress => _primary.ActiveFloor > 0 && _second.ActiveFloor > 0
        ? $"同时分析第 {_primary.ActiveFloor}、{_second.ActiveFloor} 层" : "";

    public void DropOtherRun(string? path)
    {
        if (_path != path)
        {
            _path = path;
            _owners.Clear();
            LimitReason = LimitDetail = "";
        }
        _primary.DropOtherRun(path);
        _second.DropOtherRun(path);
    }

    public void ReadCaches(string path, int[] floors)
    {
        if (Busy) return;
        DropOtherRun(path);
        _primary.ReadCaches(path, floors);
    }

    private void CheckCapacity(bool starting)
    {
        switch (_capacity.Check(starting))
        {
            case CombatCapacity.Limit.Memory:
                LimitReason = "内存不足";
                // Under memory pressure stop the extra automatic job promptly.
                // It remains pending in the view. Never cancel a manual request.
                _second.StopAutomatic();
                break;
            case CombatCapacity.Limit.Cpu:
                LimitReason = "CPU 持续繁忙";
                break;
            case CombatCapacity.Limit.Unknown:
                LimitReason = "无法读取系统负载";
                break;
        }
    }

    private void RetireSecondIfIdle()
    {
        if (!_second.Busy && _second.HasWorker) _second.DropOtherRun(null);
    }

    public void Tick()
    {
        _primary.Tick();
        _second.Tick();
        if (!AllowSecond) RetireSecondIfIdle();
        else if (_second.HasWorker) CheckCapacity(starting: false);
    }

    // Called in priority order. A battle already running on either worker is
    // reserved through cancellation and result delivery, including its other mode.
    public bool TrySchedule(string path, int floor, int start)
    {
        if (floor <= 0 || !CanSchedule || _path != path ||
            _primary.BusyOnOtherRun(path) || _second.BusyOnOtherRun(path) ||
            _primary.ActiveFloor == floor || _second.ActiveFloor == floor) return false;

        var target = _primary;
        if (AllowSecond && _owners.TryGetValue(floor, out var owner) && owner.HasWorker)
        {
            // Reuse this floor's verified real-play frames. A busy owner can
            // pick it up later, while the other worker takes a different floor.
            target = owner;
        }
        else if (_primary.Busy)
        {
            if (!_second.HasWorker) CheckCapacity(starting: true);
            if (AllowSecond) target = _second;
        }
        if (target.Busy) return false;
        _owners[floor] = target;
        target.Request(path, floor, start, automatic: true);
        return true;
    }

    public void Request(string path, int floor, int start, bool automatic = false, bool legacy = false)
    {
        if (string.IsNullOrEmpty(path) || floor <= 0 || ManualBusy) return;
        if (_path != path) DropOtherRun(path);
        if (automatic && !legacy)
        {
            TrySchedule(path, floor, start);
            return;
        }
        // Manual work stays on the worker already serving the selected battle.
        // Leave unrelated work alone if a warm worker is idle.
        var target = _primary;
        if (!legacy && _primary.ActiveFloor != floor &&
            (_second.ActiveFloor == floor || (AllowSecond && _second.HasWorker && !_second.Busy &&
            (_primary.Busy || _owners.GetValueOrDefault(floor) == _second))))
            target = _second;
        if (!legacy) _owners[floor] = target;
        target.Request(path, floor, start, automatic, legacy);
    }

    public void Stop()
    {
        if (_primary.ManualBusy) _primary.Stop();
        if (_second.ManualBusy) _second.Stop();
    }

    public void StopAutomatic(int? start = null)
    {
        void StopIfMatching(CombatReviewPanel panel)
        {
            if (start == null || (start == 0 ? panel.AutomaticDiff : panel.AutomaticReplay))
                panel.StopAutomatic();
        }
        StopIfMatching(_primary);
        StopIfMatching(_second);
    }

    public void Dispose()
    {
        _primary.Dispose();
        _second.Dispose();
    }
}
