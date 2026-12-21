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
    private readonly Func<Action> _preparePractice;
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
    private int _targetSeq;
    private string _attemptId = "";
    private bool _cardSelection;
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
        Func<Action> preparePractice,
        Func<string, Button> makeButton,
        Func<string, int, Color, bool, Label> makeLabel,
        Color gold,
        Color muted,
        Color line)
    {
        _bridge = bridgePath;
        _python = pythonPath;
        _preparePractice = preparePractice;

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

    public void ShowForPoint(string? runPath, Position pos, bool isCombat, bool isCombatStepTab)
    {
        var floor = pos.Floor;
        var stage = pos.Stage;
        var label = pos.ReviewLabel;
        var reviewKind = pos.ReviewKind;
        _runPath = runPath ?? "";
        _floor = floor;
        if (string.IsNullOrEmpty(_runPath) || floor <= 0)
        {
            _root.Visible = false;
            return;
        }

        _kind = isCombat ? "combat" : "room";
        _turn = Math.Max(1, pos.Round);
        _cardSelection = isCombatStepTab && pos.Kind == "CARDSELECT";
        // A committed choice is logged at confirmation. Start practice at the opening pick.
        _targetSeq = isCombatStepTab && !_cardSelection ? pos.CombatSequence.GetValueOrDefault() : 0;
        _attemptId = _targetSeq > 0 ? pos.CombatAttempt : "";
        _reviewSource = !string.IsNullOrEmpty(pos.ReviewSource) ? pos.ReviewSource : pos.Id;
        _reviewCategory = pos.ReviewCategory;
        (_advisorSession, _advisorSerial) = ParseSessionSerial(pos.Session, _reviewSource);

        bool isRoute = !isCombat && (
            string.Equals(reviewKind, "route", StringComparison.OrdinalIgnoreCase) ||
            string.Equals(_reviewCategory, "route", StringComparison.OrdinalIgnoreCase));
        if (isRoute && string.IsNullOrWhiteSpace(_reviewCategory))
            _reviewCategory = "route";
        // A map can follow a shop, event, chest or rest site as well as combat.
        // Let the bridge inspect the recorded map and available checkpoints.
        _postRoom = !isCombat && !isRoute && (
            string.Equals(_reviewCategory, "reward", StringComparison.OrdinalIgnoreCase) ||
            string.Equals(_reviewCategory, "card", StringComparison.OrdinalIgnoreCase) ||
            string.Equals(_reviewCategory, "card_reward", StringComparison.OrdinalIgnoreCase) ||
            stage.Contains("奖励", StringComparison.Ordinal));
        _openShop = !isCombat && !isRoute && (
            string.Equals(_reviewCategory, "shop", StringComparison.OrdinalIgnoreCase) ||
            stage.Contains("商店", StringComparison.Ordinal));
        _label = !string.IsNullOrWhiteSpace(label) ? label : (isCombat ? $"第 {floor} 层 · 第 {_turn} 回合" : $"第 {floor} 层");

        _launchBtn.Text = isCombat
            ? (_turn > 1 ? $"从第 {_turn} 回合初重打（练习分支）" : "从本场战斗重打（练习分支）")
            : isRoute ? "从选路前重打（练习分支）"
            : (_postRoom ? "从战后重打（练习分支）" : "从此处重打（练习分支）");
        _exactStepBtn.Text = _cardSelection ? "从本次选牌开始重打" : "从此手之前重打";
        // A forced SELECT_CARD has no decision. A forced CONFIRM_SELECTION
        // can still rewind to a real choice at the start of the prompt.
        bool forced = pos.Automatic && (pos.Verb == "END_TURN" || (_cardSelection && pos.Verb == "SELECT_CARD"));
        bool recorded = !string.IsNullOrEmpty(_advisorSession) && _advisorSerial > 0;
        bool replayOnly = pos.Kind == "COMBAT" && pos.Reconstructed && pos.Serial == 0 && _advisorSerial == 0
            && _targetSeq > 0 && !string.IsNullOrEmpty(_attemptId);
        _exactStepBtn.Visible = isCombat && isCombatStepTab && (recorded || replayOnly)
            && !pos.QueuedExecution && !forced
            && (!pos.Reconstructed || _targetSeq > 0);

        var nextKey = $"{_runPath}|{floor}|{isCombat}|{isCombatStepTab}|{_turn}|{_targetSeq}|{_reviewSource}|{_reviewCategory}|{reviewKind}|{stage}|{label}";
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
        _status.Visible = !can;
        if (!can)
        {
            _status.AddThemeColorOverride("font_color", new Color(0.95f, 0.52f, 0.44f));
            _status.Text = reason;
        }
    }

    private async void Launch(bool exactStep)
    {
        if (_busy || string.IsNullOrEmpty(_runPath) || _floor <= 0)
            return;
        _busy = true;
        _hasStickyError = false;
        _launchBtn.Disabled = true;
        _exactStepBtn.Disabled = true;
        _status.Visible = true;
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
                targetSeq: exactStep ? _targetSeq : 0,
                attemptId: exactStep ? _attemptId : "",
                advisorSession: exactStep && _advisorSerial > 0 ? _advisorSession : "",
                advisorSerial: exactStep ? _advisorSerial : 0,
                reviewSource: _kind == "room" ? _reviewSource : "",
                reviewCategory: _reviewCategory,
                label: exactStep ? _label + (_cardSelection ? " · 选牌开始" : " · 此手前") : _label,
                closeReviewOverlay: _preparePractice(),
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
