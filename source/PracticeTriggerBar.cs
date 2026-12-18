using System;
using System.Threading.Tasks;
using Godot;

namespace SpireReviewInGame;

/// <summary>
/// Minimal temporary trigger bar inside ReviewView's detail pane to launch an isolated
/// practice branch from the currently selected room or combat decision node.
/// </summary>
internal sealed class PracticeTriggerBar
{
    private readonly string _python;
    private readonly string _bridge;
    private readonly Action _closeOverlay;
    private readonly VBoxContainer _root;
    private readonly Button _launchBtn;
    private readonly Button _exactStepBtn;
    private readonly Label _status;

    private string _runPath = "";
    private string _kind = "room";
    private int _floor;
    private bool _postRoom;
    private bool _openShop;
    private int _turn = 1;
    private string _advisorSession = "";
    private long _advisorSerial;
    private string _reviewSource = "";
    private string _reviewCategory = "";
    private string _label = "";
    private string _nodeKey = "";
    private bool _busy;
    private bool _hasStickyError;

    public PracticeTriggerBar(
        VBoxContainer parent,
        string bridgePath,
        string pythonPath,
        Action closeOverlay,
        Func<string, Button> makeButton,
        Func<string, int, Color, bool, Label> makeLabel,
        Color gold,
        Color muted,
        Color line)
    {
        _bridge = bridgePath;
        _python = pythonPath;
        _closeOverlay = closeOverlay;

        _root = new VBoxContainer { Visible = false };
        _root.AddThemeConstantOverride("separation", 5);
        parent.AddChild(_root);

        _root.AddChild(new ColorRect
        {
            Color = line,
            CustomMinimumSize = new Vector2(0, 1),
            MouseFilter = Control.MouseFilterEnum.Ignore,
        });

        var row = new HBoxContainer();
        row.AddThemeConstantOverride("separation", 8);
        _root.AddChild(row);

        _launchBtn = makeButton("从此处重打（练习分支）");
        _launchBtn.Pressed += () => Launch(exactStep: false);
        row.AddChild(_launchBtn);

        _exactStepBtn = makeButton("从此手之前重打");
        _exactStepBtn.Visible = false;
        _exactStepBtn.Pressed += () => Launch(exactStep: true);
        row.AddChild(_exactStepBtn);

        _status = makeLabel("", 14, muted, true);
        _root.AddChild(_status);
    }

    public void Hide()
    {
        _root.Visible = false;
    }

    public void ShowForPoint(
        string? runPath,
        int floor,
        bool isCombat,
        bool isCombatStepTab,
        int round,
        string pointId,
        string session,
        string reviewSource,
        string reviewCategory,
        string reviewKind,
        string stage,
        string label)
    {
        _runPath = runPath ?? "";
        _floor = floor;
        if (string.IsNullOrEmpty(_runPath) || floor <= 0)
        {
            _root.Visible = false;
            return;
        }

        _kind = isCombat ? "combat" : "room";
        _turn = Math.Max(1, round);
        _reviewSource = !string.IsNullOrEmpty(reviewSource) ? reviewSource : pointId;
        _reviewCategory = reviewCategory ?? "";
        (_advisorSession, _advisorSerial) = ParseSessionSerial(session, _reviewSource);

        _postRoom = !isCombat && (
            string.Equals(reviewKind, "route", StringComparison.OrdinalIgnoreCase) ||
            string.Equals(_reviewCategory, "reward", StringComparison.OrdinalIgnoreCase) ||
            string.Equals(_reviewCategory, "card", StringComparison.OrdinalIgnoreCase) ||
            string.Equals(_reviewCategory, "card_reward", StringComparison.OrdinalIgnoreCase) ||
            string.Equals(_reviewCategory, "route", StringComparison.OrdinalIgnoreCase) ||
            stage.Contains("奖励", StringComparison.Ordinal) ||
            stage.Contains("路线", StringComparison.Ordinal));
        _openShop = !isCombat && (
            string.Equals(_reviewCategory, "shop", StringComparison.OrdinalIgnoreCase) ||
            stage.Contains("商店", StringComparison.Ordinal));
        _label = !string.IsNullOrWhiteSpace(label) ? label : (isCombat ? $"第 {floor} 层 · 第 {_turn} 回合" : $"第 {floor} 层");

        _launchBtn.Text = isCombat
            ? (_turn > 1 ? $"从第 {_turn} 回合初重打（练习分支）" : "从本场战斗重打（练习分支）")
            : (_postRoom ? "从战后/选路重打（练习分支）" : "从此处重打（练习分支）");
        _exactStepBtn.Visible = isCombat && isCombatStepTab && !string.IsNullOrEmpty(_advisorSession) && _advisorSerial > 0;

        var nextKey = $"{_runPath}|{floor}|{isCombat}|{isCombatStepTab}|{round}|{_reviewSource}|{_reviewCategory}|{reviewKind}|{stage}|{label}";
        bool sameNode = string.Equals(nextKey, _nodeKey, StringComparison.Ordinal);
        _nodeKey = nextKey;

        _root.Visible = true;
        if (!sameNode)
        {
            _hasStickyError = false;
            RefreshGate();
        }
        else if (!_hasStickyError)
        {
            RefreshGate();
        }
    }

    private static (string Session, long Serial) ParseSessionSerial(string session, string source)
    {
        if (string.IsNullOrEmpty(source))
            return (session ?? "", 0);
        var head = source.Split('/')[0];
        var colon = head.LastIndexOf(':');
        if (colon > 0 && long.TryParse(head[(colon + 1)..], out var ser) && ser > 0)
            return (string.IsNullOrEmpty(session) ? head[..colon] : session, ser);
        return (session ?? "", 0);
    }

    public void Tick()
    {
        if (_root.Visible && !_busy && !_hasStickyError)
            RefreshGate();
    }

    private void RefreshGate()
    {
        if (_busy)
        {
            _launchBtn.Disabled = true;
            _exactStepBtn.Disabled = true;
            return;
        }
        bool can = PracticeSandbox.CanLaunch(out var reason);
        _launchBtn.Disabled = !can;
        _exactStepBtn.Disabled = !can;
        _status.AddThemeColorOverride("font_color", can ? new Color(0.68f, 0.72f, 0.76f) : new Color(0.95f, 0.52f, 0.44f));
        _status.Text = can
            ? "独立临时存档运行，不影响正式存档、云存档与历史战绩。"
            : reason;
    }

    private async void Launch(bool exactStep)
    {
        if (_busy || string.IsNullOrEmpty(_runPath) || _floor <= 0)
            return;
        _busy = true;
        _hasStickyError = false;
        _launchBtn.Disabled = true;
        _exactStepBtn.Disabled = true;
        _status.AddThemeColorOverride("font_color", new Color(0.95f, 0.85f, 0.56f));
        _status.Text = "正在定位回档起点…";
        try
        {
            var (ok, message) = await PracticeBranch.StartFromBridgeAsync(
                _python,
                _bridge,
                _runPath,
                _kind,
                _floor,
                postRoom: _postRoom,
                openShop: _openShop,
                turn: _turn,
                step: 0,
                targetSeq: 0,
                advisorSession: exactStep ? _advisorSession : "",
                advisorSerial: exactStep ? _advisorSerial : 0,
                reviewSource: _kind == "room" ? _reviewSource : "",
                reviewCategory: _reviewCategory,
                label: exactStep ? $"{_label} · 此手前" : _label,
                closeReviewOverlay: _closeOverlay,
                onStatus: msg => _status.Text = msg);
            if (!ok)
            {
                _hasStickyError = true;
                _status.AddThemeColorOverride("font_color", new Color(0.95f, 0.45f, 0.38f));
                _status.Text = string.IsNullOrEmpty(message) ? "启动回档重打失败。" : message;
            }
        }
        catch (Exception ex)
        {
            _hasStickyError = true;
            _status.AddThemeColorOverride("font_color", new Color(0.95f, 0.45f, 0.38f));
            _status.Text = "启动回档重打异常：" + ex.Message;
        }
        finally
        {
            _busy = false;
            if (_root.Visible && PracticeSandbox.CanLaunch(out _))
            {
                _launchBtn.Disabled = false;
                _exactStepBtn.Disabled = false;
            }
        }
    }
}
