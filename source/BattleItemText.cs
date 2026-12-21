using System;
using System.Text.RegularExpressions;

namespace SpireReviewInGame;

// The inventory labels and Godot tooltips are plain text. Resource images in
// formatted descriptions carry quantities, unlike the surrounding colour tags.
internal static class BattleItemText
{
    private static readonly Regex Style = new(@"\[(?!/?img\b)/?[^\]]+\]");
    private static readonly Regex Images = new(@"(?<one>\[img[^\]]*\](?<path>[^\[]*)\[/img\])\k<one>*");
    private static readonly Regex Fields = new(@"\{(?:singleStarIcon|\w+:(?:energy|star)Icons\(\d*\))\}");

    internal static string Plain(string? formatted, string? template)
    {
        if (string.IsNullOrEmpty(formatted)) return "";
        var text = Style.Replace(formatted, "");
        if (!text.Contains("[img", StringComparison.Ordinal)) return text.Trim();
        // The same sprite denotes both a quantity (Stars:starIcons()) and
        // a unit (singleStarIcon). Conditional card text may omit some fields.
        var fields = Fields.Matches(template ?? "");
        bool aligned = fields.Count == Images.Count(text);
        int index = 0;
        return Images.Replace(text, match =>
        {
            var field = aligned ? fields[index++].Value : "";
            var path = match.Groups["path"].Value;
            var unit = path.EndsWith("/star_icon.png", StringComparison.Ordinal) ? "辉星"
                : path.EndsWith("_energy_icon.png", StringComparison.Ordinal) ? "能量" : "";
            if (unit.Length == 0) return "";

            // A run of identical sprites is one amount. Larger amounts may
            // already be printed as a number followed by just one sprite.
            int count = match.Length / match.Groups["one"].Length;
            if (count > 1) return $"{count}点{unit}";
            var before = text.AsSpan(0, match.Index).TrimEnd();
            if (before.Length > 0 && char.IsDigit(before[^1])) return "点" + unit;

            if (before.EndsWith("点") || before.EndsWith("个")) return unit;
            // Some cards also use the unit symbol directly for a gain of one.
            bool amount = field.EndsWith("Icons()}", StringComparison.Ordinal) ||
                          (before.EndsWith("获得") && !before.EndsWith("或获得"));
            return amount ? "1点" + unit : unit;
        }).Trim();
    }
}
