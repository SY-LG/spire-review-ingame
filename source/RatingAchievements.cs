using System;
using System.Collections.Generic;
using Godot;

namespace SpireReviewInGame;

internal sealed partial class ReviewView
{
    private sealed record AchievementRow(RunAchievements Id, VBoxContainer Section, ColorRect Divider, Button Title,
        VBoxContainer Details, Label Condition, Label Description);

    private readonly List<AchievementRow> _achievements = new();
    private ScrollContainer _achievementScroll = null!;
    private Label _achievementCount = null!, _achievementEmpty = null!;
    private string? _achievementRun;

    private VBoxContainer MountAchievements(HBoxContainer row)
    {
        _achievementScroll = new ScrollContainer {
            SizeFlagsHorizontal = Grow, SizeFlagsStretchRatio = .372f,
            HorizontalScrollMode = ScrollContainer.ScrollMode.Disabled, FollowFocus = true
        };
        row.AddChild(_achievementScroll);
        var sidebar = Vertical(_achievementScroll, 8);
        sidebar.SizeFlagsHorizontal = Grow;
        var panel = new PanelContainer();
        var frame = Box(Inner, Line, 1, 0);
        panel.AddThemeStyleboxOverride("panel", frame);
        sidebar.AddChild(panel);
        var list = Vertical(panel, 0);
        var header = Row(list, 8);
        var cup = new Control { MouseFilter = Control.MouseFilterEnum.Ignore };
        header.AddChild(cup);
        cup.Draw += () => DrawTrophy(cup);
        var heading = Label("本局成就", 18, PlayerGold);
        heading.SizeFlagsHorizontal = Grow;
        header.AddChild(heading);
        _achievementCount = Label("", 14, Muted);
        _achievementCount.ClipText = false;
        _achievementCount.TextOverrunBehavior = TextServer.OverrunBehavior.NoTrimming;
        header.AddChild(_achievementCount);
        list.AddChild(new ColorRect { Color = new Color("615947"), CustomMinimumSize = new Vector2(0, 1) });
        _achievementEmpty = Label("", 15, Muted);
        _achievementEmpty.VerticalAlignment = VerticalAlignment.Center;
        list.AddChild(_achievementEmpty);

        Add(RunAchievements.Decisions, "推荐已更新", "决策评分超过 AI", "我现在也推荐这个选项。\n请忽略修改时间。");
        Add(RunAchievements.Combat, "优质训练样本", "战斗评分超过 AI", "刚才那一手，能再演示一遍吗？");
        Add(RunAchievements.BadLuck, "一切正常", "运气评分低于 30", "随机数生成器已通过全部检测。\n坦白说，我也希望它坏了。");
        Add(RunAchievements.Comeback, "严谨的措辞", "胜率曾低于 50%，最终通关", "我一直认为你有机会。");

        _achievementScroll.Resized += () =>
        {
            var size = _achievementScroll.Size;
            float scale = RatingScale(size.X / 307, size.Y);
            int Px(int n) => Mathf.RoundToInt(n * scale);
            void FontSize(Control c, int n) => c.AddThemeFontSizeOverride("font_size", Px(n));
            frame.ContentMarginLeft = frame.ContentMarginRight = Px(18);
            frame.ContentMarginBottom = Px(5);
            cup.CustomMinimumSize = new Vector2(Px(18), 0);
            header.CustomMinimumSize = new Vector2(0, Px(44));
            header.AddThemeConstantOverride("separation", Px(9));
            FontSize(heading, 18);
            FontSize(_achievementCount, 14);
            FontSize(_achievementEmpty, 15);
            _achievementEmpty.CustomMinimumSize = new Vector2(0, Px(42));
            foreach (var entry in _achievements)
            {
                entry.Title.CustomMinimumSize = new Vector2(0, Px(41));
                FontSize(entry.Title, 17);
                FontSize(entry.Condition, 14);
                FontSize(entry.Description, 16);
                entry.Details.AddThemeConstantOverride("separation", Px(6));
                entry.Details.CustomMinimumSize = new Vector2(0, Px(80));
            }
        };
        return sidebar;

        void Add(RunAchievements id, string name, string condition, string description)
        {
            var section = Vertical(list, 0);
            var divider = new ColorRect {
                Color = Rule, CustomMinimumSize = new Vector2(0, 1), MouseFilter = Control.MouseFilterEnum.Ignore
            };
            section.AddChild(divider);
            var title = Button(name);
            title.Alignment = HorizontalAlignment.Left;
            title.ToggleMode = true;
            title.MouseDefaultCursorShape = Control.CursorShape.PointingHand;
            foreach (string state in new[] { "normal", "hover", "pressed", "hover_pressed" })
                title.AddThemeStyleboxOverride(state, new StyleBoxEmpty());
            title.AddThemeColorOverride("font_pressed_color", PlayerGold);
            title.AddThemeColorOverride("font_hover_pressed_color", PlayerGold);
            // Keep the keyboard focus outline, but don't leave it around a clicked title.
            title.GuiInput += input =>
            {
                if (input is InputEventMouseButton { ButtonIndex: MouseButton.Left, Pressed: false })
                    title.CallDeferred(Control.MethodName.ReleaseFocus);
            };
            title.Draw += () =>
            {
                float s = title.Size.Y / 41;
                var at = new Vector2(title.Size.X - 6 * s, title.Size.Y / 2).Round();
                bool open = title.ButtonPressed;
                var edge = (open ? Vector2.Right : Vector2.Down) * (4 * s);
                var tip = (open ? Vector2.Down : Vector2.Right) * (2 * s);
                title.DrawPolyline([at - tip - edge, at + tip, at - tip + edge], open ? PlayerGold : Muted, 1.4f * s, true);
            };
            section.AddChild(title);
            var details = Vertical(section, 6);
            var rule = Label(condition, 14, Muted, wrap: true);
            var flavor = Label(description, 16, Ink, wrap: true);
            details.AddChild(rule);
            details.AddChild(flavor);
            details.Hide();
            _achievements.Add(new(id, section, divider, title, details, rule, flavor));
            title.Pressed += () =>
            {
                foreach (var other in _achievements)
                {
                    bool show = other.Title == title && title.ButtonPressed;
                    other.Title.SetPressedNoSignal(show);
                    other.Details.Visible = show;
                }
                if (title.ButtonPressed)
                    _achievementScroll.CallDeferred(ScrollContainer.MethodName.EnsureControlVisible, section);
            };
        }
    }

    private void ShowAchievements(string path, RunAchievements earned, bool pending)
    {
        bool changed = _achievementRun != path;
        _achievementRun = path;
        if (changed) _achievementScroll.ScrollVertical = 0;
        int count = 0;
        foreach (var entry in _achievements)
        {
            bool visible = earned.HasFlag(entry.Id);
            entry.Section.Visible = visible;
            if (changed || !visible)
            {
                entry.Title.SetPressedNoSignal(false);
                entry.Details.Hide();
            }
            if (!visible) continue;
            entry.Divider.Visible = count > 0;
            count++;
        }
        _achievementCount.Text = $"{count} 项";
        _achievementEmpty.Visible = count == 0;
        _achievementEmpty.Text = pending ? "等待评分结果" : "暂无成就";
    }

    private static void DrawTrophy(Control cup)
    {
        float s = cup.Size.X;
        Vector2 At(float x, float y) => cup.Size / 2 + new Vector2(x, y) * s;
        void Stroke(params Vector2[] points) => cup.DrawPolyline(points, PlayerGold, Math.Max(1.2f, s * .065f), true);
        Stroke(At(-.31f,-.41f), At(.31f,-.41f), At(.27f,-.12f), At(.21f,.02f), At(.12f,.12f), At(0,.16f),
            At(-.12f,.12f), At(-.21f,.02f), At(-.27f,-.12f), At(-.31f,-.41f));
        foreach (int d in new[] { -1, 1 })
            Stroke(At(d*.31f,-.31f), At(d*.48f,-.31f), At(d*.46f,-.16f), At(d*.39f,-.05f), At(d*.25f,.02f));
        Stroke(At(0,.16f), At(0,.36f));
        Stroke(At(-.21f,.43f), At(-.12f,.36f), At(.12f,.36f), At(.21f,.43f), At(-.21f,.43f));
        cup.DrawColoredPolygon([At(0,-.30f), At(.085f,-.17f), At(0,-.04f), At(-.085f,-.17f)], PlayerGold);
    }
}
