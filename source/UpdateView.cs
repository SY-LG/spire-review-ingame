using System;
using System.IO;
using System.Linq;
using HttpClient = System.Net.Http.HttpClient;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Godot;
using MegaCrit.Sts2.Core.Nodes;

namespace SpireReviewInGame;

internal sealed partial class ReviewView
{
    private const string UpdateCheckFailed = "检查失败，请稍后重试。";
    private readonly string _updateFile = Path.Combine(ReviewHome, "updates.json");
    private string _installedVersion = "";
    private UpdatePreferences _updates = new();
    private Button _versionButton = null!;
    private Action _paintUpdates = null!;
    private Task<ReviewRelease?>? _updateCheck;
    private CancellationTokenSource? _updateCancellation;
    private ulong _nextUpdatePoll;
    private string _updateError = "", _saveWarning = "";

    private void LoadUpdates()
    {
        try
        {
            var folder = Path.GetDirectoryName(typeof(ReviewView).Assembly.Location)!;
            using var manifest = JsonDocument.Parse(File.ReadAllText(Path.Combine(folder, "SpireReviewInGame.json")));
            var local = manifest.RootElement.GetProperty("version").GetString() ?? "";
            if (!ReviewRelease.IsStable(local.EndsWith("-dev", StringComparison.Ordinal) ? local[..^4] : local, out _))
                throw new InvalidDataException("版本号格式无效");
            _installedVersion = local;
            _updates = UpdatePreferences.Load(_updateFile, local);
            if (_updates.LastCheckFailed) _updateError = UpdateCheckFailed;
        }
        catch (Exception error)
        {
            _updates.Automatic = false;
            _updateError = _installedVersion.Length == 0 ? "无法读取本机版本，请核对复盘安装目录。" :
                "无法读取更新设置，已暂停自动检查。";
            GD.PushWarning("[SpireReview] " + _updateError + error.Message);
        }
    }

    private void SaveUpdates()
    {
        try
        {
            _updates.Save(_updateFile);
            _saveWarning = "";
        }
        catch (Exception error)
        {
            _saveWarning = "更新设置仅本次生效，无法写入本机文件。";
            GD.PushWarning("[SpireReview] " + _saveWarning + error.Message);
        }
        _paintUpdates();
    }

    private void SetAutomaticUpdates(bool enabled)
    {
        _updates.Automatic = enabled;
        _nextUpdatePoll = 0;
        SaveUpdates();
    }

    private void CheckUpdates()
    {
        if (_updateCheck != null || _installedVersion.Length == 0) return;
        _updateError = "";
        _updateCancellation = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        var token = _updateCancellation.Token;
        var local = _installedVersion;
        _updateCheck = Task.Run(async () =>
        {
            using var http = new HttpClient { MaxResponseContentBufferSize = 4 * 1024 * 1024 };
            return await ReviewRelease.FindAsync(http, local, token).ConfigureAwait(false);
        }, token);
        _paintUpdates();
    }

    // Only the scene thread touches Godot controls. No network wait on startup or in a frame.
    private void TickUpdates()
    {
        if (_updateCheck is { IsCompleted: true } done)
        {
            _updateCheck = null;
            _updateCancellation!.Dispose();
            _updateCancellation = null;
            if (!done.IsCompletedSuccessfully)
            {
                _updateError = UpdateCheckFailed;
                GD.PushWarning("[SpireReview] " + (done.Exception?.GetBaseException().Message ?? "检查更新超时。"));
            }
            _updates.Checked(done.IsCompletedSuccessfully ? done.Result : null, DateTimeOffset.UtcNow,
                failed: !done.IsCompletedSuccessfully);
            SaveUpdates();
            _nextUpdatePoll = Time.GetTicksMsec() + 60000;
        }
        if (_updateCheck != null || !_updates.Automatic || Time.GetTicksMsec() < _nextUpdatePoll) return;
        if (NRun.Instance != null || NGame.Instance?.MainMenu is not { } menu ||
            !GodotObject.IsInstanceValid(menu) || !menu.IsVisibleInTree()) return;
        _nextUpdatePoll = Time.GetTicksMsec() + 60000;
        if (_updates.Due(DateTimeOffset.UtcNow)) CheckUpdates();
    }

    private void BuildUpdates()
    {
        var (body, _, close) = BuildDialog(_versionButton, "版本与更新", new Vector2(720, 505),
            "只检测正式版。", fitContent: true);
        var row = Row(body, 12);
        var status = TextCell(row, "", 21, Mark, wrap: true);
        var refresh = Button("重新检查");
        row.AddChild(refresh);
        var info = Label("", 16, Muted, wrap: true);
        body.AddChild(info);
        var actions = Row(body, 10);
        Button Add(string name)
        {
            var button = Button(name);
            actions.AddChild(button);
            return button;
        }
        var copy = Add("复制一键更新命令");
        copy.AddThemeColorOverride("font_color", HighestGreen);
        var page = Add("打开 GitHub");
        var dismiss = Add("不再提醒");
        dismiss.TooltipText = "仅对这一版生效，发布下一版时会再次提醒";
        var feedback = Label("", 16, Green, wrap: true);
        body.AddChild(feedback);
        var notes = Label("", 17, Ink, wrap: true);
        notes.AddThemeConstantOverride("line_spacing", 4);
        var panel = Surface(body, 0, false);
        panel.AddChild(notes);

        _open.Draw += () =>
        {
            if (_updates.Notify) _open.DrawCircle(new Vector2(_open.Size.X - 10, 10), 5, new Color("ed7969"));
        };
        _paintUpdates = () =>
        {
            var busy = _updateCheck != null;
            var available = _updates.Available;
            var notify = _updates.Notify;
            var ready = !busy && _updateError.Length == 0;
            var local = _installedVersion.Length == 0 ? "版本未知" : "v" + _installedVersion;
            _open.TooltipText = notify ? $"发现新版本 {available!.Tag}" : "";
            _open.QueueRedraw();
            _versionButton.Text = notify ? $"新版本  {available!.Tag}" : local;
            _versionButton.TooltipText = "版本与更新";
            foreach (var color in new[] { "font_color", "font_focus_color", "font_hover_color", "font_pressed_color" })
                _versionButton.AddThemeColorOverride(color, notify ? HighestGreen : Muted);
            status.Text = busy ? "正在检查更新…" : _updateError.Length > 0 ? _updateError :
                available != null ? "发现新版本  " + available.Tag :
                _updates.LastCheck == null ? "尚未检查更新" : "暂无更新的正式版";
            status.AddThemeColorOverride("font_color", _updateError.Length > 0 ? Red : notify ? HighestGreen : Mark);
            info.Text = "当前版本  " + local + (_updates.LastCheck is { } last ?
                $"      上次检查  {last.ToLocalTime():yyyy-MM-dd HH:mm}" : "") +
                (!ready && available != null ? "      上次发现  " + available.Tag : "") +
                (_saveWarning.Length > 0 ? "\n" + _saveWarning : "");
            refresh.Text = _updates.LastCheck == null ? "检查更新" : "重新检查";
            refresh.Disabled = busy || _installedVersion.Length == 0;
            actions.Visible = page.Visible = available != null;
            dismiss.Visible = notify;
            copy.Visible = available != null && ready;
            feedback.Visible = copy.Visible;
            feedback.Text = "结束当前对局并完全退出游戏后，按 Win + R，粘贴命令并回车。";
            notes.Text = available?.Notes ?? "";
            panel.Visible = notes.Text.Length > 0;
            TrapFocus(new[] { close, refresh, copy, page, dismiss }.Where(b => b.Visible && !b.Disabled).ToArray());
        };
        refresh.Pressed += CheckUpdates;
        _versionButton.Pressed += _paintUpdates;
        copy.Pressed += () =>
        {
            if (_updates.Available is not { } release) return;
            DisplayServer.ClipboardSet(release.Command);
            feedback.Text = DisplayServer.ClipboardGet() == release.Command ?
                "已复制。结束当前对局并完全退出游戏后，按 Win + R，粘贴并回车。" : "复制失败，请打开 GitHub 查看安装说明。";
        };
        page.Pressed += () =>
        {
            if (_updates.Available is { } release && OS.ShellOpen(release.Page) != Error.Ok)
            {
                feedback.Visible = true;
                feedback.Text = "无法打开浏览器，请访问 " + release.Page;
            }
        };
        dismiss.Pressed += () =>
        {
            if (_updates.Available is not { } release) return;
            _updates.Skipped = release.Tag;
            SaveUpdates();
            close.EmitSignal(BaseButton.SignalName.Pressed);
        };
        _paintUpdates();
    }
}
