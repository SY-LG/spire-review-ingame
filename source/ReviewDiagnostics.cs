using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Text;

namespace SpireReviewInGame;

// Keep only the newest milestone for each operation in this game process.
// Never persist Python stderr, a command line, a user path, or a run identifier.
internal static class ReviewDiagnostics
{
    private static readonly Dictionary<string, string> Events = new();
    private static string? _file;
    private static string _session = "";

    internal static void Begin(string home)
    {
        try
        {
            using var process = Process.GetCurrentProcess();
            _session = process.Id + "|" + process.StartTime.ToUniversalTime().Ticks;
            var dir = Directory.CreateDirectory(Path.Combine(home, "diagnostics"));
            _file = Path.Combine(dir.FullName, "game.txt");
            Mark("init");
        }
        catch (Exception) { _file = null; }
    }

    internal static void Mark(string step, int? code = null, long ms = 0)
    {
        if (_file == null) return;
        lock (Events)
        {
            try
            {
                var value = step + (code.HasValue ? $"|{code}|{ms}" : "");
                string key = step.Split('_')[0];
                if (Events.TryGetValue(key, out string? previous) && previous == value) return;
                Events[key] = value;
                string temp = _file + ".tmp";
                File.WriteAllText(temp, _session + "\n" + string.Join("\n", Events.Values), new UTF8Encoding(false));
                File.Move(temp, _file, true);
            }
            catch (Exception) { /* Diagnostics must not interrupt a game. */ }
        }
    }
}
