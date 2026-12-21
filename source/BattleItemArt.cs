using System;
using System.Collections.Generic;
using Godot;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Models;

namespace SpireReviewInGame;

// Only catalogue art and reference text are shared. Combat state belongs to the selected frame.
internal sealed class BattleItemArt
{
    private readonly Dictionary<(string kind, string id, int level), (Texture2D? Icon, string Text)> _items = new();

    public (Texture2D? Icon, string Text) Get(string kind, string id, int level = 0)
    {
        if (id.Length == 0) return (null, "");
        var key = (kind, id, level);
        if (_items.TryGetValue(key, out var cached)) return cached;
        Texture2D? icon = null;
        string text = "";
        string? template = null;
        try
        {
            var model = new ModelId(kind, id);
            switch (kind)
            {
                case "RELIC" when ModelDb.GetByIdOrNull<RelicModel>(model) is { } relic:
                    // Some catalogue entries only supply the large inventory image.
                    icon = ResourceLoader.Exists(relic.IconPath) ? relic.Icon : relic.BigIcon;
                    var description = relic.DynamicDescription;
                    text = description.GetFormattedText();
                    if (text.Contains("[img", StringComparison.Ordinal)) template = description.GetRawText();
                    break;
                case "CARD" when ModelDb.GetByIdOrNull<CardModel>(model) is { } card:
                    icon = card.HasPortrait ? card.Portrait : AlternatePortrait(card);
                    // Detached preview. No live owner, pile, combat actions or effects.
                    var preview = card.ToMutable();
                    for (int i = 0; i < level && preview.CurrentUpgradeLevel < preview.MaxUpgradeLevel; ++i)
                    {
                        preview.UpgradeInternal(silent: true);
                        preview.FinalizeUpgradeInternal();
                    }
                    if (preview.CurrentUpgradeLevel == level)
                    {
                        text = preview.GetDescriptionForPile(PileType.Deck);
                        if (text.Contains("[img", StringComparison.Ordinal)) template = preview.Description.GetRawText();
                    }
                    break;
                case "ENCHANTMENT" when ModelDb.GetByIdOrNull<EnchantmentModel>(model) is { } enchant:
                    icon = enchant.Icon;
                    break;
            }
        }
        catch (Exception)
        {
            // Some descriptions require an active owner. Keep the recorded data and any usable art.
        }
        return _items[key] = (icon, BattleItemText.Plain(text, template));
    }

    private static Texture2D? AlternatePortrait(CardModel card)
    {
        var path = card.HasBetaPortrait ? card.BetaPortraitPath : CardModel.MissingPortraitPath;
        if (ResourceLoader.Exists(path)) return ResourceLoader.Load<Texture2D>(path);
        // A beta portrait can ship as a standalone texture without an atlas entry.
        string packed = path.Replace("res://images/atlases/card_atlas.sprites/", "res://images/packed/card_portraits/")
            .GetBaseName() + ".png";
        return ResourceLoader.Exists(packed) ? ResourceLoader.Load<Texture2D>(packed) : null;
    }
}
