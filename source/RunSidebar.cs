using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using Godot;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Saves;

namespace SpireReviewInGame;

internal sealed partial class ReviewView
{
    private readonly string _filtersFile = Path.Combine(ReviewHome, "run-filters.json");
    private RunFilters _filters = new();
    private RunProfile _profile;
    private OptionButton _profileMenu = null!, _outcomeMenu = null!;
    private MenuButton _roleMenu = null!;
    private readonly List<string> _roleKeys = new();
    private readonly Dictionary<string, Texture2D> _roleIcons = new();
    private VBoxContainer _runRows = null!;
    private Label _runCount = null!, _emptyRuns = null!, _pageNumber = null!, _filterWarning = null!;
    private Button _clearFilters = null!, _previousPage = null!, _nextPage = null!;
    private int _pageStart, _pageSize = 1;
    private static int ActiveProfileNumber =>
        SaveManager.Instance is { IsProfileInitialized: true } game ? game.CurrentProfileId : 0;
    private bool RunMenuOpen => _profileMenu.GetPopup().Visible || _roleMenu.GetPopup().Visible ||
        _outcomeMenu.GetPopup().Visible;

    private (Button Refresh, ScrollContainer List) MountRunList(VBoxContainer left)
    {
        var top = Row(left, 6);
        TextCell(top, "已结束对局", 18, Gold, 94);
        _runCount = TextCell(top, "", 14, Muted);
        _clearFilters = Pick(top, "清空筛选", () => { _filters = new(); ChangeFilters(); }, padding: 4);
        _clearFilters.AddThemeFontSizeOverride("font_size", 14);
        _clearFilters.AddThemeColorOverride("font_color", Gold);
        _clearFilters.AddThemeStyleboxOverride("normal", new StyleBoxEmpty());
        var refresh = Pick(top, "", Refresh, tip: "刷新对局");
        refresh.AccessibilityName = "刷新对局";
        refresh.Draw += () =>
        {
            var center = refresh.Size / 2;
            var color = refresh.Disabled ? Muted : refresh.IsHovered() ? Gold : Ink;
            refresh.DrawArc(center, 7, .5f, 5.85f, 32, color, 1.5f, true);
            refresh.DrawPolyline(new[] { center + new Vector2(1,-2), center + new Vector2(7,-2),
                center + new Vector2(7,-8) }, color, 1.5f, true);
        };

        _profileMenu = Menu(left, new[] { "全部档案", "跟随当前档案", "固定档案 1", "固定档案 2", "固定档案 3" },
            0, i => { _filters.Profile = i - 1; ChangeFilters(); }, 120);
        _profileMenu.AccessibilityName = "游戏档案";
        var row = Row(left, 7);
        _roleMenu = new MenuButton { Flat = false, AccessibilityName = "角色，可多选",
            Alignment = HorizontalAlignment.Left,
            SizeFlagsHorizontal = Grow, SizeFlagsStretchRatio = 1.15f, ClipText = true, Disabled = true,
            CustomMinimumSize = new Vector2(104,32) };
        row.AddChild(_roleMenu);
        var popup = _roleMenu.GetPopup();
        popup.AddThemeFontOverride("font", _font);
        popup.AddThemeFontSizeOverride("font_size", 16);
        popup.HideOnCheckableItemSelection = false;
        popup.IdPressed += id =>
        {
            var chosen = _filters.Characters;
            if (id == 0) chosen.Clear();
            else if (id > 0 && id <= _roleKeys.Count)
            {
                var key = _roleKeys[(int)id - 1];
                if (!chosen.Add(key)) chosen.Remove(key);
                if (chosen.Count == _roleKeys.Count) chosen.Clear();
            }
            ChangeFilters();
        };
        _outcomeMenu = Menu(row, new[] { "全部结果", "通关", "未通关", "弃局" }, 0,
            i => { _filters.Outcome = RunFilters.Outcomes[i]; ChangeFilters(); }, 90);
        _outcomeMenu.AccessibilityName = "通关情况";
        _outcomeMenu.SizeFlagsHorizontal = Grow;
        foreach (var menu in new[] { _profileMenu.GetPopup(), popup, _outcomeMenu.GetPopup() })
        {
            menu.AddThemeStyleboxOverride("panel", Box(Panel, Line, 1, 6));
            menu.AddThemeStyleboxOverride("hover", Box(AmberShade, Gold, 1, 4));
            menu.AddThemeColorOverride("font_color", Ink);
            menu.AddThemeColorOverride("font_hover_color", Mark);
        }
        foreach (var filter in new Button[] { _profileMenu, _roleMenu, _outcomeMenu })
            filter.Draw += () => DrawFilterIcon(filter);
        _filterWarning = Label("", 13, Red, wrap: true);
        _filterWarning.Visible = false;
        left.AddChild(_filterWarning);
        try { _filters = RunFilters.Load(_filtersFile); }
        catch (Exception ex) { FilterWarning("无法读取筛选设置，已显示全部对局。", ex); }

        RuleAB(left);
        var list = new ScrollContainer
        {
            HorizontalScrollMode = ScrollContainer.ScrollMode.Disabled,
            VerticalScrollMode = ScrollContainer.ScrollMode.Auto,
            SizeFlagsVertical = Grow, CustomMinimumSize = new Vector2(0, 62)
        };
        left.AddChild(list);
        _runRows = Vertical(list, 3);
        _runRows.SizeFlagsHorizontal = Grow;
        _runRows.Draw += () =>
        {
            for (int i = 1; i < _runRows.GetChildCount(); i++)
            {
                float y = _runRows.GetChild<Control>(i).Position.Y - 2;
                _runRows.DrawLine(new Vector2(8, y), new Vector2(_runRows.Size.X - 8, y), Rule);
            }
        };
        _emptyRuns = Label("", 15, Muted, wrap: true);
        _emptyRuns.HorizontalAlignment = HorizontalAlignment.Center;
        _emptyRuns.VerticalAlignment = VerticalAlignment.Center;
        _emptyRuns.SizeFlagsVertical = Grow;
        _emptyRuns.Visible = false;
        left.AddChild(_emptyRuns);
        var pages = Row(left, 6);
        pages.Alignment = BoxContainer.AlignmentMode.Center;
        _previousPage = Pick(pages, "←", () => DrawRunPage(_pageStart - _pageSize), tip: "上一页", padding: 3);
        _pageNumber = Label("", 14, Muted);
        _pageNumber.HorizontalAlignment = HorizontalAlignment.Center;
        _pageNumber.CustomMinimumSize = new Vector2(84,0);
        pages.AddChild(_pageNumber);
        _nextPage = Pick(pages, "→", () => DrawRunPage(_pageStart + _pageSize), tip: "下一页", padding: 3);
        list.GuiInput += e =>
        {
            if (e is not InputEventMouseButton { Pressed: true } mouse) return;
            if (mouse.ButtonIndex == MouseButton.WheelUp && !_previousPage.Disabled)
                DrawRunPage(_pageStart - _pageSize);
            else if (mouse.ButtonIndex == MouseButton.WheelDown && !_nextPage.Disabled)
                DrawRunPage(_pageStart + _pageSize);
            else return;
            list.AcceptEvent();
        };
        list.Resized += () =>
        {
            if (!list.IsVisibleInTree() || RunPageSize == _pageSize) return;
            DrawRunPage(SelectedRunOnPage ? _selectedRun : _pageStart);
        };
        UpdateFilterControls();
        return (refresh, list);
    }

    private void FilterWarning(string message, Exception ex)
    {
        _filterWarning.Text = message;
        _filterWarning.TooltipText = ex.Message;
        _filterWarning.Visible = true;
        GD.PushWarning("[SpireReview] " + message + " " + ex.Message);
    }

    private void SyncRunProfile()
    {
        var id = ActiveProfileNumber;
        string? parent = null;
        if (id is >= 1 and <= 3)
        {
            var scope = UserDataPathProvider.GetProfileScopedBasePath(id, null, null);
            var folder = ProjectSettings.GlobalizePath(scope);
            parent = Path.GetDirectoryName(Path.TrimEndingDirectorySeparator(folder));
        }
        var profile = new RunProfile(id, parent);
        if (profile == _profile) return;
        _profile = profile;
        ApplyRunFilters();
    }

    private void LoadRunChoices()
    {
        _roleMenu.Disabled = false;
        var popup = _roleMenu.GetPopup();
        popup.Hide();
        popup.Clear();
        _roleKeys.Clear();
        _roleIcons.Clear();
        popup.AddCheckItem("全部角色", 0);
        foreach (var key in _index.Characters.Keys.Concat(_index.Runs.Select(r => r.Character))
                     .Concat(_filters.Characters).Distinct())
        {
            _roleKeys.Add(key);
            popup.AddCheckItem(CharacterTitle(key), _roleKeys.Count);
            if (CharacterIcon(key) is not { } icon) continue;
            _roleIcons[key] = icon;
            popup.SetItemIcon(_roleKeys.Count, icon);
            popup.SetItemIconMaxWidth(_roleKeys.Count, 22);
        }
    }

    private string CharacterTitle(string key) =>
        _index.Characters.GetValueOrDefault(key, key.Length == 0 ? "未知角色" : key);

    private void ChangeFilters()
    {
        try
        {
            _filters.Save(_filtersFile);
            _filterWarning.Visible = false;
        }
        catch (Exception ex) { FilterWarning("无法保存筛选设置，仅本次生效。", ex); }
        ApplyRunFilters();
    }

    private void StyleFilter(Button button, bool active)
    {
        button.AddThemeFontOverride("font", _font);
        button.AddThemeFontSizeOverride("font_size", 15);
        void Style(string state, Color bg, Color border)
        {
            var box = Box(bg, border, 1, 6);
            box.ContentMarginLeft = 29;
            if (button == _roleMenu) box.ContentMarginRight = 22;
            button.AddThemeStyleboxOverride(state, box);
        }
        Style("normal", Panel, active ? Gold : Line);
        Style("disabled", Panel, Line);
        Style("hover", Slate, Gold);
        Style("pressed", AmberShade, Gold);
        button.AddThemeColorOverride("font_color", active ? Mark : Ink);
    }

    private void DrawFilterIcon(Button button)
    {
        var color = button.Disabled ? Muted : button.GetThemeColor("font_color");
        float y = button.Size.Y / 2;
        void Stroke(params Vector2[] points) => button.DrawPolyline(points, color, 1.4f, true);
        if (button == _profileMenu)
        {
            button.DrawArc(new Vector2(16, y-4), 3, 0, Mathf.Tau, 18, color, 1.4f, true);
            button.DrawArc(new Vector2(16, y+6), 5, Mathf.Pi, Mathf.Tau, 18, color, 1.4f, true);
        }
        else if (button == _outcomeMenu)
            Stroke(new(10,y+7), new(10,y-6), new(14,y-6), new(19,y-4), new(22,y-5),
                new(22,y+1), new(19,y+2), new(14,y), new(10,y));
        else
        {
            var roles = _filters.Characters;
            if (roles.Count == 1 && _roleIcons.TryGetValue(roles.First(), out var icon))
                button.DrawTextureRect(icon, new Rect2(5, y-11, 22, 22), false);
            else
            {
                Stroke(new(9,y-5), new(16,y-7), new(23,y-5), new(22,y+1), new(16,y+7), new(10,y+1), new(9,y-5));
                Stroke(new(12,y-2), new(15,y), new(17,y), new(20,y-2));
            }
            float x = button.Size.X - 12;
            Stroke(new(x-4,y-2), new(x,y+2), new(x+4,y-2));
        }
    }

    private void UpdateFilterControls()
    {
        _profileMenu.SetItemText(1, _profile.Number > 0 ? $"跟随当前档案  ·  档案 {_profile.Number}" : "跟随当前档案（暂不可用）");
        _profileMenu.Select(_filters.Profile + 1);
        _profileMenu.TooltipText = _filters.Profile switch
        {
            RunFilters.All => "显示所有档案，包括原版和模组对局。",
            RunFilters.Current => "仅查看当前档案，切换游戏档案后自动跟随。",
            _ => $"仅查看当前账号的模组档案 {_filters.Profile}，切换档案后保持不变。"
        };
        _outcomeMenu.Select(Array.IndexOf(RunFilters.Outcomes, _filters.Outcome));
        _outcomeMenu.TooltipText = "未通关不包括主动弃局。";
        var roles = _filters.Characters;
        var popup = _roleMenu.GetPopup();
        if (popup.ItemCount > 0) popup.SetItemChecked(0, roles.Count == 0);
        for (int i = 0; i < _roleKeys.Count; i++)
            popup.SetItemChecked(i + 1, roles.Contains(_roleKeys[i]));
        var roleLabel = roles.Count switch
        {
            0 => "全部角色",
            1 => CharacterTitle(roles.First()),
            _ => $"{roles.Count} 个角色"
        };
        _roleMenu.Text = _font.GetStringSize(roleLabel, fontSize: 15).X > 92 ? "1 个角色" : roleLabel;
        _roleMenu.TooltipText = roles.Count == 0 ? "角色可多选" : string.Join("、", roles.Select(CharacterTitle));
        StyleFilter(_roleMenu, roles.Count > 0);
        StyleFilter(_outcomeMenu, _filters.Outcome.Length > 0);
        StyleFilter(_profileMenu, _filters.Profile != RunFilters.All);
        _clearFilters.Disabled = roles.Count == 0 && _filters.Profile == RunFilters.All && _filters.Outcome.Length == 0;
    }

    private void ShowFilteredRuns()
    {
        UpdateFilterControls();
        _runCount.Text = $"{_visibleRuns.Count} 局";
        _runCount.TooltipText = $"共 {_index.Runs.Count} 局，符合条件 {_visibleRuns.Count} 局";
        _emptyRuns.Text = _filters.Profile != RunFilters.All && _profile.Parent is null
            ? "尚未读取到当前游戏档案。" : _index.Runs.Count == 0 ? "没有找到已结束的对局。" : "没有符合条件的对局。";
        _emptyRuns.Visible = _visibleRuns.Count == 0;
        _runs.Visible = !_emptyRuns.Visible;
        RevealRun();
    }

    private int RunRowHeight => Compact ? 47 : 55;
    private int RunPageSize => Math.Max(1, (int)(_runs.Size.Y + 3) / (RunRowHeight + 3));
    private void RevealRun() => DrawRunPage(Math.Max(0, _selectedRun));

    private void DrawRunPage(int anchor)
    {
        var count = _visibleRuns.Count;
        _pageSize = RunPageSize;
        _pageStart = Math.Clamp(anchor, 0, Math.Max(0, count - 1)) / _pageSize * _pageSize;
        _previousPage.Disabled = _pageStart == 0;
        _nextPage.Disabled = _pageStart + _pageSize >= count;
        _pageNumber.Text = count == 0 ? "0 / 0" : $"{1 + _pageStart / _pageSize} / {(count + _pageSize - 1) / _pageSize}";
        ClearChildren(_runRows);
        for (int i = _pageStart; i < Math.Min(_pageStart + _pageSize, count); i++)
            AddRunRow(i, _visibleRuns[i]);
        SelectRunRow();
        UpdateActions();
    }

    private void SelectRunRow()
    {
        int i = _pageStart;
        foreach (var row in _runRows.GetChildren().OfType<Button>())
            row.SetPressedNoSignal(i++ == _selectedRun);
    }

    private void AddRunRow(int index, RunChoice run)
    {
        var profile = _profile.Label(run.Path);
        var record = run.Legacy ? "旧版录制" : run.Captured ? "0.15" : "来源未明";
        var hint = $"{run.Title} · {run.Result} · {profile}\n{run.Date} · {record}";
        if (run.UnsupportedReason.Length > 0) hint += "\n" + run.UnsupportedReason;
        var b = Pick(_runRows, "", () => PickRun(index), tip: hint);
        b.FocusMode = Control.FocusModeEnum.All;
        b.ToggleMode = true;
        b.AccessibilityName = hint;
        b.CustomMinimumSize = new Vector2(0, RunRowHeight);
        b.MouseDefaultCursorShape = Control.CursorShape.PointingHand;
        b.AddThemeStyleboxOverride("normal", Box(Inner, Inner, 0, 2));
        b.AddThemeStyleboxOverride("hover", Box(Slate, Line, 1, 2));
        foreach (var style in new[] { "pressed", "hover_pressed" })
            b.AddThemeStyleboxOverride(style, Box(AmberShade, Gold, 1, 2));
        var row = Row(b, 7);
        Fill(row);
        row.OffsetLeft = 7;
        row.OffsetRight = -7;
        var icon = new CenterContainer { CustomMinimumSize = new Vector2(24, 24) };
        row.AddChild(icon);
        if (_roleIcons.TryGetValue(run.Character, out var portrait))
            Artwork(icon, portrait, 24, 24);
        else
            icon.Draw += () => icon.DrawString(_font, new Vector2(0, icon.Size.Y / 2 + 6), "◇",
                HorizontalAlignment.Center, 24, 17, Muted);
        var lines = Vertical(row, 0);
        lines.SizeFlagsHorizontal = Grow;
        lines.SizeFlagsVertical = Control.SizeFlags.ShrinkCenter;
        var title = Row(lines, 4);
        TextCell(title, run.Title, 16, Ink);
        var resultColor = run.Outcome == "won" ? Green : run.Outcome == "lost" ? Red : Muted;
        var result = TextCell(title, run.Result, 14, resultColor, 64, true);
        result.Draw += () =>
        {
            float x = result.Size.X - _font.GetStringSize(run.Result, fontSize: 14).X - 11;
            float y = result.Size.Y / 2;
            if (run.Outcome == "won")
                result.DrawPolyline(new[] { new Vector2(x-5, y), new Vector2(x-1, y+4), new Vector2(x+5, y-4) }, resultColor, 1.5f, true);
            else
            {
                float h = run.Outcome == "lost" ? 4 : 0;
                result.DrawLine(new(x-4,y-h), new(x+4,y+h), resultColor, 1.5f, true);
                if (h > 0) result.DrawLine(new(x-4,y+h), new(x+4,y-h), resultColor, 1.5f, true);
            }
        };
        var info = Row(lines, 4);
        TextCell(info, run.Date + " · " + record, 13, Muted);
        TextCell(info, profile, 13, Muted, profile.Length > 4 ? 78 : 52, true);
        IgnoreMouse(row);
    }

    private static Texture2D? CharacterIcon(string key)
    {
        if (string.IsNullOrEmpty(key)) return null;
        try
        {
            // Resolve the game's top-panel art once per character when the list refreshes.
            return ModelDb.GetByIdOrNull<CharacterModel>(new ModelId("CHARACTER", key))?.IconTexture;
        }
        catch (Exception ex)
        {
            // Older runs may refer to a character mod that is no longer installed.
            GD.PushWarning($"[SpireReview] 无法加载角色头像 {key}：{ex.Message}");
            return null;
        }
    }
}
