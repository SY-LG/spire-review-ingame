using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using Godot;

namespace SpireReviewInGame;

internal sealed partial class ReviewView
{
    private enum Pile { Relics, Draw, Discard, Exhaust }
    private static readonly string[] PileNames = { "遗物", "抽牌堆", "弃牌堆", "消耗堆" };
    private static readonly Pile[] Piles = Enum.GetValues<Pile>();
    private static readonly Color DimmedRelicIcon = new(.50f, .50f, .50f);
    private static readonly JsonSerializerOptions InventoryJson = new() { PropertyNameCaseInsensitive = true };
    private readonly BattleItemArt _itemArt = new();
    private Pile? _pile;
    private Lens _pileLens = Lens.Hands;
    private int _savedBattleScroll, _aiStep = -1;
    private ScrollContainer? _pileScroll;
    private string? _openEntry, _cursor;
    private bool _resetPileScroll, _revealEntry;

    private void CloseInventory()
    {
        if (!_pile.HasValue) return;
        _pile = null;
        _pileScroll = null;
        _openEntry = _cursor = null;
        _revealEntry = false;
        _aiStep = -1;
        _pileLens = Lens.Hands;
        _dirty = true;
    }

    private void OpenPile(Pile pile, int aiStep = -1, Lens source = Lens.Hands)
    {
        _showSide = false;
        var lens = aiStep < 0 ? Lens.Hands : source;
        _resetPileScroll = _pile != pile || lens != _pileLens;
        _pile = pile;
        _pileLens = lens;
        _aiStep = aiStep;
        _openEntry = null;
        _dirty = true;
    }

    private static List<PileCard>? Cards(BattleInventory? inv, Pile pile) => pile switch
    {
        Pile.Draw => inv?.Draw, Pile.Discard => inv?.Discard, Pile.Exhaust => inv?.Exhaust, _ => null
    };

    private static int? PileSize(BattleInventory? inv, Pile pile) =>
        pile == Pile.Relics ? inv?.Relics?.Count : Cards(inv, pile)?.Sum(c => c.Count);

    private void InventoryBar(Node left, BattleInventory? inv)
    {
        var flow = Row(left, 4);
        foreach (var p in Piles)
        {
            var n = PileSize(inv, p);
            var name = PileNames[(int)p];
            var active = _pile == p && _pileLens == Lens.Hands;
            var button = Pick(flow, name + " " + (n?.ToString() ?? "—"),
                () => { if (active) CloseInventory(); else OpenPile(p); },
                active, !n.HasValue, n.HasValue ? $"查看操作前的{name}" : "本手缺少可核实的" + name + "记录");
            button.CustomMinimumSize = new Vector2(0, 25);
            button.AddThemeFontSizeOverride("font_size", DetailWidth < 920 ? 14 : 15);
            button.AddThemeStyleboxOverride("normal", Box(active ? AmberShade : Slate, active ? Gold : Rule, 1, 3));
            button.AddThemeStyleboxOverride("hover", Box(Slate, Gold, 1, 3));
            button.AddThemeStyleboxOverride("pressed", Box(AmberShade, Gold, 1, 3));
            button.AddThemeStyleboxOverride("disabled", Box(Inner, Rule, 1, 3));
        }
    }

    private void BattleRelics(Node left, Position hand)
    {
        var visible = CombatRelicBar.Items(hand).ToList();
        if (visible.Count == 0) return;
        var line = Row(left, 7);
        TextCell(line, "遗物", 15, Muted, 40);
        var flow = new HFlowContainer { SizeFlagsHorizontal = Grow };
        flow.AddThemeConstantOverride("h_separation", 5);
        line.AddChild(flow);
        foreach (var (r, counter, hint, reason, dim) in visible)
        {
            var art = _itemArt.Get("RELIC", r.Id);
            var text = art.Icon == null ? (r.Name + " " + counter).TrimEnd() : counter;
            var detail = dim ? counter : hint;
            var chip = Pick(flow, text, () => OpenPile(Pile.Relics),
                tip: ItemTip(r.Name, detail, art.Text.Length > 0 ? art.Text : reason), padding: 3);
            chip.AccessibilityName = (r.Name + " " + detail).TrimEnd();
            chip.CustomMinimumSize = new Vector2(0, 33);
            chip.AddThemeFontSizeOverride("font_size", 14);
            chip.AddThemeColorOverride("font_color", dim && art.Icon == null ? Muted : Green);
            if (art.Icon != null)
            {
                chip.Icon = art.Icon;
                if (counter.Length == 0) chip.IconAlignment = HorizontalAlignment.Center;
                chip.TextureFilter = CanvasItem.TextureFilterEnum.Linear;
                chip.AddThemeConstantOverride("icon_max_width", 25);
                if (dim)
                {
                    // Only tint the icon. Counts, borders and the inventory shortcut stay active.
                    chip.AddThemeColorOverride("icon_normal_color", DimmedRelicIcon);
                    chip.AddThemeColorOverride("icon_hover_color", DimmedRelicIcon);
                    chip.AddThemeColorOverride("icon_pressed_color", DimmedRelicIcon);
                    chip.AddThemeColorOverride("icon_hover_pressed_color", DimmedRelicIcon);
                    chip.AddThemeColorOverride("icon_focus_color", DimmedRelicIcon);
                }
            }
        }
    }

    private BattleInventory? AiInventory(int index)
    {
        if (index < 0) return null;
        var compare = _pileLens == Lens.Rounds;
        var t = Turn(Result(compare ? 0 : _first), _round);
        var action = Many(t, compare ? "modelActions" : "actions").ElementAtOrDefault(index);
        var value = Field(action, "inventory");
        return Valid(value) ? value.Deserialize<BattleInventory>(InventoryJson) : null;
    }

    private void InventorySidebar()
    {
        var pile = _pile!.Value;
        bool ai = _pileLens != Lens.Hands;
        var step = ai ? _aiStep : Array.FindIndex(_hands, h => h.Id == _handId);
        var inv = ai ? AiInventory(step) : Current?.Context?.Inventory;
        var prev = ai ? AiInventory(step - 1) : step > 0 ? _hands[step - 1].Context?.Inventory : null;
        var cursor = ai ? $"{_pileLens}/{_first}/{_round}/{step}" : _handId;
        if (_cursor != cursor) _openEntry = null;
        _cursor = cursor;
        var y = _resetPileScroll ? 0 : _pileScroll?.ScrollVertical ?? 0;
        _resetPileScroll = false;
        _pileScroll = null;

        var bar = Row(_stack, 5);
        var total = PileSize(inv, pile);
        var unit = pile == Pile.Relics ? "件" : "张";
        TextCell(bar, PileNames[(int)pile] + "  " + (total.HasValue ? $"{total} {unit}" : "—"), 20, Gold);
        Pick(bar, "关闭", CloseInventory, tip: "关闭明细  ·  Esc");
        string who = !ai ? "实战" : _pileLens == Lens.Rounds ? AiDecision : AiTakeover;
        TextCell(_stack, $"{who}  ·  第 {_round} 回合  ·  第 {step + 1} 手前", 14, ai ? AiPurple : Muted);
        var tabs = Row(_stack, 4);
        foreach (var p in Piles)
        {
            var b = Pick(tabs, PileNames[(int)p], () => OpenPile(p, _aiStep, _pileLens), pile == p);
            b.SizeFlagsHorizontal = Grow;
            b.AddThemeFontSizeOverride("font_size", 14);
            b.CustomMinimumSize = new Vector2(0, 26);
        }
        RuleAB(_stack);
        if (total == null)
        {
            TextCell(_stack, "本手缺少可核实的" + PileNames[(int)pile] + "记录。", 15, Muted, wrap: true);
            return;
        }
        var sc = new ScrollContainer { SizeFlagsVertical = Grow, SizeFlagsHorizontal = Grow,
            HorizontalScrollMode = ScrollContainer.ScrollMode.Disabled, CustomMinimumSize = new Vector2(0, 80) };
        _pileScroll = sc;
        _stack.AddChild(sc);
        Callable.From(() => {
            if (GodotObject.IsInstanceValid(sc) && sc == _pileScroll && sc.IsInsideTree())
                sc.ScrollVertical = y;
        }).CallDeferred();
        var list = Vertical(sc, 4);
        list.SizeFlagsHorizontal = Grow;
        if (total == 0) TextCell(list, pile == Pile.Relics ? "尚未持有遗物" : "此时牌堆为空", 16, Muted);
        if (pile == Pile.Relics)
        {
            var hand = ai ? null : Current;
            foreach (var relic in inv!.Relics!)
            {
                var old = prev?.Relics?.FirstOrDefault(r => r.Pos == relic.Pos && r.Id == relic.Id);
                var chip = hand == null ? null : CombatRelicBar.Item(hand, relic);
                InventoryRelic(list, relic, old, prev?.Relics != null && old != relic, chip);
            }
        }
        else
        {
            var cards = Cards(inv, pile)!;
            var before = Cards(prev, pile);
            bool hasKnown = cards.Any(c => c.Pos.HasValue);
            bool firstUnknown = true;
            if (hasKnown) TextCell(list, "当时已知的位置", 14, Mark);
            for (int i = 0; i < cards.Count; i++)
            {
                var card = cards[i];
                if (hasKnown && !card.Pos.HasValue && firstUnknown)
                {
                    firstUnknown = false;
                    RuleAB(list);
                    TextCell(list, "其余卡牌 · 顺序未知", 14, Muted);
                }
                InventoryCard(list, card, i, total.Value, before != null && !before.Contains(card));
            }
        }
        RuleAB(_stack);
        if (Cards(prev, pile) is { } last && Cards(inv, pile) is { } now)
        {
            // Include cards that disappeared, even when there is no row left to highlight.
            var deltas = new Dictionary<PileCard, int>();
            void Add(PileCard card, int count)
            {
                var key = card with { Count = 0, Pos = null, Cost = "", Stars = null };
                deltas[key] = deltas.GetValueOrDefault(key) + count;
            }
            foreach (var c in last) Add(c, -c.Count);
            foreach (var c in now) Add(c, c.Count);
            var changes = deltas.Where(d => d.Value != 0).Select(d =>
                $"{d.Key.Title}{(d.Key.Enchant == null ? "" : "·" + d.Key.Enchant.Label)}" +
                $"{(d.Key.Affliction == null ? "" : "·" + d.Key.Affliction.Label)} {d.Value:+#;-#}").ToArray();
            if (changes.Length > 0)
            {
                var line = TextCell(_stack, "较上一手  " + string.Join("、", changes), 14, Green);
                line.TooltipText = "与上一手操作前相比\n" + string.Join("\n", changes);
            }
        }
        var hint = pile switch {
            Pile.Draw => "仅标出已知位置 · 点击查看说明",
            Pile.Relics => "按持有顺序排列 · 点击查看说明",
            _ => "相同卡牌合并显示 · 点击查看说明"
        };
        TextCell(_stack, hint, 14, Muted);
    }

    private static string ItemTip(string title, string state, string description)
    {
        string head = title + (state.Length > 0 ? "  ·  " + state : "");
        return head + (description.Length == 0 ? "" : "\n图鉴  " + description);
    }

    private static void Artwork(Node parent, Texture2D? icon, int width, int height, bool dim = false)
    {
        if (icon == null) return;
        parent.AddChild(new TextureRect {
            Texture = icon, CustomMinimumSize = new Vector2(width, height),
            TextureFilter = CanvasItem.TextureFilterEnum.Linear,
            ExpandMode = TextureRect.ExpandModeEnum.IgnoreSize,
            StretchMode = TextureRect.StretchModeEnum.KeepAspectCentered,
            Modulate = dim ? DimmedRelicIcon : Colors.White
        });
    }

    private void InventoryEntry(Node parent, string key, string tip, bool changed, int height, Action<HBoxContainer> build)
    {
        var expanded = _openEntry == key;
        var button = Pick(parent, "", () => {
            _openEntry = expanded ? null : key;
            _revealEntry = !expanded;
            _dirty = true;
        },
            expanded, tip: tip);
        button.AccessibilityName = tip.Split('\n')[0];
        button.CustomMinimumSize = new Vector2(0, height);
        button.MouseDefaultCursorShape = Control.CursorShape.PointingHand;
        button.AddThemeStyleboxOverride("normal", Box(expanded ? AmberShade : changed ? new Color("293931") : Slate,
            expanded ? Gold : changed ? Green : Rule, 1, 0));
        var row = Row(button, 6);
        row.SetAnchorsAndOffsetsPreset(Control.LayoutPreset.FullRect);
        row.OffsetLeft = 6;
        row.OffsetRight = -7;
        build(row);
        IgnoreMouse(row);
        if (expanded)
        {
            var desc = TextCell(parent, tip, 14, Ink, wrap: true);
            desc.MouseFilter = Control.MouseFilterEnum.Ignore;
            // Only a new click should scroll to the description. Background
            // refreshes and returning from practice preserve the user's scroll.
            if (!_revealEntry) return;
            _revealEntry = false;
            Callable.From(() => {
                if (GodotObject.IsInstanceValid(desc) && desc.IsInsideTree())
                    _pileScroll?.EnsureControlVisible(desc);
            }).CallDeferred();
        }
    }

    private void InventoryRelic(Node parent, BattleRelic relic, BattleRelic? old, bool changed, CombatRelicBar.Chip? chip)
    {
        var art = _itemArt.Get("RELIC", relic.Id);
        var dim = chip?.Dim ?? (relic.Used || relic.Melted || relic.Status == "Disabled");
        var counter = chip?.Counter ?? relic.Counter?.ToString() ?? "";
        var tip = ItemTip(relic.Name, counter, art.Text);
        var badge = counter;
        if (!dim && relic.Counter is int n && old?.Counter is int prev && n != prev)
            badge = $"{prev} → {n}";
        InventoryEntry(parent, $"r{relic.Pos}", tip, changed, Compact ? 39 : 44, row => {
            int iconSize = Compact ? 36 : 38;
            Artwork(row, art.Icon, iconSize, iconSize, dim);
            TextCell(row, relic.Name, 16, dim ? Muted : Ink);
            if (badge.Length > 0)
                TextCell(row, badge, 14, dim ? Muted : Green, badge.Length > 7 ? 95 : 72, true);
        });
    }

    private void InventoryCard(Node parent, PileCard card, int index, int total, bool changed)
    {
        var art = _itemArt.Get("CARD", card.Id, card.Level);
        var pos = card.Pos switch { null => "", 0 => "牌顶", int i when i == total - 1 => "牌底",
                                    int i => $"第 {i + 1} 张" };
        var parts = new List<string>();
        if (card.Cost != "-1") parts.Add("能量 " + card.Cost);
        if (card.Stars != null) parts.Add("星辉 " + card.Stars);
        if (pos.Length > 0) parts.Add(pos);
        if (card.Enchant != null) parts.Add("附魔 " + card.Enchant.Label);
        if (card.Affliction != null) parts.Add("负面效果 " + card.Affliction.Label);
        var title = card.Title + (card.Count > 1 ? $" ×{card.Count}" : "");
        var tip = ItemTip(title, string.Join(" · ", parts), art.Text);
        var modified = card.Enchant != null || card.Affliction != null;
        InventoryEntry(parent, $"c{index}", tip, changed, modified ? 51 : Compact ? 34 : 38, row => {
            Artwork(row, art.Icon, 39, 30);
            var labels = Vertical(row, 0);
            labels.SizeFlagsHorizontal = Grow;
            labels.SizeFlagsVertical = Control.SizeFlags.ShrinkCenter;
            TextCell(labels, card.Title, 16, card.Level > 0 ? Green : Ink);
            if (modified)
            {
                var mods = Row(labels, 3);
                void AddModifier(CardModifier? mod, string category, Color color)
                {
                    if (mod == null) return;
                    if (category == "ENCHANTMENT") Artwork(mods, _itemArt.Get(category, mod.Id).Icon, 16, 16);
                    TextCell(mods, mod.Label, 13, color);
                }
                AddModifier(card.Enchant, "ENCHANTMENT", AiPurple);
                AddModifier(card.Affliction, "AFFLICTION", Red);
            }
            if (pos.Length > 0) TextCell(row, pos, 14, Mark, 63, true);
            if (card.Count > 1) TextCell(row, $"×{card.Count}", 16, Mark, 40, true);
        });
    }
}
