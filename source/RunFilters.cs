using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.Json;

namespace SpireReviewInGame;

// Keep the follow-current preference distinct from the number it resolves to.
// A slot number alone is ambiguous across Steam accounts and vanilla/modded saves.
internal readonly record struct RunProfile(int Number, string? Parent)
{
    public string? History(int slot) => Parent is not null && slot is >= 1 and <= 3
        ? Path.Combine(Parent, $"profile{slot}", "saves", "history") : null;

    public string Label(string path)
    {
        var history = Path.GetDirectoryName(path);
        var saves = Path.GetDirectoryName(history);
        var profile = Path.GetDirectoryName(saves);
        if (profile is null || !string.Equals(Path.GetFileName(history), "history", StringComparison.OrdinalIgnoreCase)
            || !string.Equals(Path.GetFileName(saves), "saves", StringComparison.OrdinalIgnoreCase))
            return "档案未知";
        var name = Path.GetFileName(profile).ToLowerInvariant();
        if (name is not ("profile1" or "profile2" or "profile3")) return "档案未知";
        var group = Path.GetDirectoryName(profile);
        var prefix = string.Equals(group, Parent, StringComparison.OrdinalIgnoreCase) ? ""
            : string.Equals(Path.GetFileName(group), "modded", StringComparison.OrdinalIgnoreCase) ? "模组" : "原版";
        return $"{prefix}档案 {name[^1]}";
    }
}

internal sealed class RunFilters
{
    public const int All = -1, Current = 0;
    public static readonly string[] Outcomes = { "", "won", "lost", "abandoned" };
    public int Profile { get; set; } = All;
    public HashSet<string> Characters { get; set; } = new();
    public string Outcome { get; set; } = "";

    public List<RunChoice> Match(List<RunChoice> runs, RunProfile active)
    {
        var history = active.History(Profile == Current ? active.Number : Profile);
        if (Profile != All && history is null) return new();
        return runs.Where(run =>
            (Profile == All || string.Equals(Path.GetDirectoryName(run.Path), history, StringComparison.OrdinalIgnoreCase)) &&
            (Characters.Count == 0 || Characters.Contains(run.Character)) &&
            (Outcome.Length == 0 || Outcome == run.Outcome)).ToList();
    }

    public static RunFilters Load(string path)
    {
        if (!File.Exists(path)) return new();
        var value = JsonSerializer.Deserialize<RunFilters>(File.ReadAllText(path));
        if (value is null || value.Profile is < All or > 3 || !Outcomes.Contains(value.Outcome)
            || value.Characters is null || value.Characters.Any(c => c is null))
            throw new InvalidDataException("对局筛选设置无效");
        return value;
    }

    public void Save(string path)
    {
        Directory.CreateDirectory(Path.GetDirectoryName(path)!);
        var tmp = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            File.WriteAllText(tmp, JsonSerializer.Serialize(this));
            File.Move(tmp, path, overwrite: true);
        }
        finally
        {
            if (File.Exists(tmp)) File.Delete(tmp);
        }
    }
}
