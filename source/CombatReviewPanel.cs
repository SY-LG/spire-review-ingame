using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using MegaCrit.Sts2.Core.Models;

namespace SpireReviewInGame;

/// <summary>
/// Schedules AI replays and turn comparisons for the battle tab. The view owns the results.
/// </summary>
internal sealed class CombatReviewPanel : IDisposable
{
    private static readonly Regex RichTagRegex = new(@"\[/?[^\]]+\]", RegexOptions.Compiled);
    private static readonly Regex PlaceholderRegex = new(@"\s*#?[A-Za-z]?\{[^}]+\}", RegexOptions.Compiled);
    private static readonly Regex SuffixNumberRegex = new(@"(\s+#\d+)$", RegexOptions.Compiled);

    private static readonly Dictionary<string, string> ReasonLabels = new(StringComparer.Ordinal)
    {
        ["hp"] = "血量",
        ["maxHp"] = "最大血量",
        ["gold"] = "金币",
        ["potions"] = "药水",
        ["relics"] = "遗物状态",
        ["deck"] = "永久牌组",
        ["block"] = "格挡",
        ["energy"] = "能量",
        ["stars"] = "星辉",
        ["orbCapacity"] = "充能球栏位",
        ["orbs"] = "充能球",
        ["powers"] = "能力/Buff",
        ["allies"] = "友军",
        ["enemies"] = "敌人状态/意图",
        ["drawPile"] = "抽牌堆",
        ["drawPile_order"] = "抽牌堆顺序",
        ["hand"] = "手牌",
        ["discardPile"] = "弃牌堆",
        ["exhaustPile"] = "消耗堆",
        ["combat_ended"] = "战斗结束时机",
        ["combat_outcome"] = "战斗胜负",
    };

    private static readonly Dictionary<string, string> CharacterNames = new(StringComparer.OrdinalIgnoreCase)
    {
        ["IRONCLAD"] = "铁甲战士",
        ["SILENT"] = "静默猎手",
        ["DEFECT"] = "故障机器人",
        ["REGENT"] = "储君",
        ["NECROBINDER"] = "亡灵契师",
        ["FOOL"] = "愚者",
    };

    private readonly string _bridge;
    private readonly string _python;

    // Currently running background task ownership
    private string _activeRunPath = "";
    private int _activeFloor;
    private CancellationTokenSource? _cts;
    private Task<JsonElement>? _activeTask;
    private int _start;
    public bool Busy => _activeTask is not null;
    public int BusyFloor => _activeFloor;
    public string Progress => _progressText;
    public event Action<string,int,int,JsonElement,string>? Finished;
    public bool Automatic { get; private set; }
    private (string path, int floor, int start, bool force)? _priority;
    public bool ManualBusy => Busy && (!Automatic || _priority.HasValue);
    public void Stop() { _priority=null; CancelActive(); }
    public void StopAutomatic() { if (Automatic) CancelActive(); }
    public void DropOtherRun(string? path)
    {
        if (_priority?.path != path) _priority = null;
        if (Busy && _activeRunPath != path) CancelActive();
    }
    public void Request(string path, int floor, int start, bool refresh, bool automatic = false)
    {
        if (string.IsNullOrEmpty(path) || floor <= 0) return;
        if (Busy)
        {
            if (!automatic && Automatic && !_priority.HasValue)
            {
                if (!refresh && start == 1 && path == _activeRunPath && floor == _activeFloor && !_cts!.IsCancellationRequested)
                    Automatic = false;
                else
                {
                    _priority = (path, floor, start, refresh);
                    CancelActive();
                }
            }
            return;
        }
        Automatic = automatic;
        Launch(path, floor, start, refresh);
    }
    private volatile string _progressText = "";

    public CombatReviewPanel(string bridgePath, string pythonPath)
    {
        _bridge = bridgePath;
        _python = pythonPath;
    }

    public void Tick()
    {
        if (_activeTask is not { IsCompleted: true })
            return;

        var finished = _activeTask;
        var doneRun = _activeRunPath;
        var doneFloor = _activeFloor;
        bool automatic = Automatic;
        Automatic = false;
        _activeTask = null;
        _activeRunPath = "";
        _activeFloor = 0;
        _cts?.Dispose();
        _cts = null;

        JsonElement data = default;
        string failure = "";
        bool cancelled = false;
        try
        {
            data = finished.GetAwaiter().GetResult();
        }
        catch (OperationCanceledException)
        {
            cancelled = true;
            failure = "已停止战斗复盘。";
        }
        catch (Exception ex)
        {
            failure = "战斗复盘失败：" + ex.Message;
        }

        if (!automatic || !cancelled)
            Finished?.Invoke(doneRun, doneFloor, _start, data, failure);
        if (_priority is {} next)
        {
            _priority = null;
            Request(next.path, next.floor, next.start, next.force);
        }
    }

    private void Launch(string runPath, int floor, int start, bool refresh)
    {
        var task = start == 0 ? "combat-diff" : "combat-takeover";
        var fromTurn = Math.Max(1, start);
        _cts = new CancellationTokenSource();
        var token = _cts.Token;
        _activeRunPath = runPath;
        _activeFloor = floor;
        _progressText = task == "combat-diff"
            ? $"正在对第 {floor} 层运行逐回合分歧分析…"
            : $"正在由模型从第 {fromTurn} 回合接管第 {floor} 层战斗…";
        _start = task == "combat-diff" ? 0 : fromTurn;
        _activeTask = Task.Run(() => ExecuteBridgeTask(task, runPath, floor, fromTurn, token, refresh), token);
    }

    private void CancelActive()
    {
        _cts?.Cancel();
        _progressText = "正在停止…";
    }

    private async Task<JsonElement> ExecuteBridgeTask(
        string task,
        string runPath,
        int floor,
        int fromTurn,
        CancellationToken token, bool refresh)
    {
        var scratch = Path.Combine(
            System.Environment.GetFolderPath(System.Environment.SpecialFolder.LocalApplicationData),
            "SpireReview", "game-cache");
        var job = Directory.CreateDirectory(Path.Combine(scratch, "combat-" + Guid.NewGuid().ToString("N")));
        var output = Path.Combine(job.FullName, "result.json");
        var cancelFile = Path.Combine(job.FullName, "cancel");
        try
        {
            var start = new ProcessStartInfo(_python)
            {
                UseShellExecute = false,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                CreateNoWindow = true,
                StandardOutputEncoding = Encoding.UTF8,
                StandardErrorEncoding = Encoding.UTF8,
            };
            start.Environment["PYTHONUTF8"] = "1";
            start.Environment["PYTHONIOENCODING"] = "utf-8";
            start.ArgumentList.Add("-B");
            start.ArgumentList.Add("-X");
            start.ArgumentList.Add("utf8");
            start.ArgumentList.Add("-u");
            start.ArgumentList.Add(_bridge);
            start.ArgumentList.Add(task);
            start.ArgumentList.Add("--run");
            start.ArgumentList.Add(runPath);
            start.ArgumentList.Add("--floor");
            start.ArgumentList.Add(floor.ToString());
            if (task == "combat-takeover")
            {
                start.ArgumentList.Add("--from-turn");
                start.ArgumentList.Add(fromTurn.ToString());
            }
            start.ArgumentList.Add("--output");
            start.ArgumentList.Add(output);
            start.ArgumentList.Add("--desktop-replay");
            if (refresh) start.ArgumentList.Add("--refresh");
            start.ArgumentList.Add("--cancel");
            start.ArgumentList.Add(cancelFile);

            using var process = Process.Start(start)
                ?? throw new InvalidOperationException("无法启动 Python 战斗复盘进程。");
            using var reg = token.Register(() =>
            {
                try { File.WriteAllText(cancelFile, "1"); } catch { }
            });

            var stderrTask = process.StandardError.ReadToEndAsync();
            while (await process.StandardOutput.ReadLineAsync().ConfigureAwait(false) is { } line)
            {
                if (!string.IsNullOrWhiteSpace(line))
                    _progressText = line.Trim();
            }
            await process.WaitForExitAsync().ConfigureAwait(false);
            var err = await stderrTask.ConfigureAwait(false);
            token.ThrowIfCancellationRequested();

            if (process.ExitCode != 0 || !File.Exists(output))
            {
                var last = err.Split('\n', StringSplitOptions.RemoveEmptyEntries).LastOrDefault();
                throw new InvalidOperationException(last ?? "战斗复盘进程未返回结果。");
            }

            await using var fs = new FileStream(
                output, FileMode.Open, System.IO.FileAccess.Read,
                FileShare.ReadWrite | FileShare.Delete, 16384, useAsync: true);
            using var doc = await JsonDocument.ParseAsync(fs, cancellationToken: token).ConfigureAwait(false);
            var root = doc.RootElement;
            if (root.TryGetProperty("cancelled", out var cEl) && cEl.ValueKind == JsonValueKind.True)
                throw new OperationCanceledException();

            if (!GetBool(root, "ok")) throw new InvalidOperationException(GetStr(root, "error"));
            return root.Clone();
        }
        finally
        {
            foreach (var f in job.EnumerateFiles())
            {
                try { f.Delete(); } catch { }
            }
            try { job.Delete(); } catch { }
        }
    }

    internal static string FormatPlayerAction(JsonElement a)
    {
        var verb = GetStr(a, "verb");
        if (verb == "end_turn") return "结束回合";
        var hasData = a.TryGetProperty("data", out var d) && d.ValueKind == JsonValueKind.Object;
        if (verb == "play_card" && hasData)
        {
            var card = ResolveCardName(GetStr(d, "cardId"), GetStr(d, "cardName"));
            int lvl = GetInt(d, "upgradeLevel");
            var tgt = ResolveTargetName(GetStr(d, "targetModel"), GetStr(d, "targetName"));
            var name = lvl > 0 ? $"{card}+{lvl}" : card;
            return string.IsNullOrEmpty(tgt) ? name : $"{name}({tgt})";
        }
        if (verb == "use_potion" && hasData)
        {
            var pot = ResolvePotionName(GetStr(d, "potionId"), GetStr(d, "potionName"));
            var tgt = ResolveTargetName(GetStr(d, "targetModel"), GetStr(d, "targetName"));
            return string.IsNullOrEmpty(tgt) ? $"药水:{pot}" : $"药水:{pot}({tgt})";
        }
        if (verb == "discard_potion") return "弃药水";
        if (verb == "choice_result")
        {
            if (hasData)
            {
                if (GetBool(d, "skipped")) return "跳过";
                if (d.TryGetProperty("indexes", out var idxArr) && idxArr.ValueKind == JsonValueKind.Array)
                {
                    bool anyIdx = false;
                    bool allNeg = true;
                    foreach (var it in idxArr.EnumerateArray())
                    {
                        if (it.ValueKind == JsonValueKind.Number)
                        {
                            anyIdx = true;
                            if (it.GetInt32() >= 0) allNeg = false;
                        }
                    }
                    if (anyIdx && allNeg) return "跳过";
                }
                var picked = new List<string>();
                if (d.TryGetProperty("combatCards", out var cc) && cc.ValueKind == JsonValueKind.Array)
                {
                    foreach (var item in cc.EnumerateArray())
                    {
                        if (item.ValueKind != JsonValueKind.Object) continue;
                        var cid = GetStr(item, "cardId");
                        var cname = ResolveCardName(cid, GetStr(item, "cardName"));
                        int clvl = GetInt(item, "upgradeLevel");
                        if (!string.IsNullOrEmpty(cname))
                            picked.Add(clvl > 0 ? $"{cname}+{clvl}" : cname);
                    }
                }
                else if (d.TryGetProperty("canonicalCards", out var can) && can.ValueKind == JsonValueKind.Array)
                {
                    foreach (var item in can.EnumerateArray())
                    {
                        if (item.ValueKind != JsonValueKind.String) continue;
                        var cid = item.GetString() ?? "";
                        var cname = ResolveCardName(cid, "");
                        if (!string.IsNullOrEmpty(cname))
                            picked.Add(cname);
                    }
                }
                if (picked.Count > 0)
                    return $"选:{string.Join("/", picked)}";
            }
            return "选牌";
        }
        return verb;
    }

    internal static string FormatModelAction(JsonElement a)
    {
        var verb = GetStr(a, "verb");
        var card = ResolveCardName(GetStr(a, "card"), GetStr(a, "cardName"));
        int lvl = GetInt(a, "level");
        var pot = ResolvePotionName(GetStr(a, "potion"), GetStr(a, "potionName"));
        var tgt = ResolveTargetName(GetStr(a, "targetModel"), GetStr(a, "targetName"));

        if (verb == "EndTurn") return "结束回合";
        if (verb == "PlayCard")
        {
            var name = lvl > 0 ? $"{card}+{lvl}" : card;
            return string.IsNullOrEmpty(tgt) ? name : $"{name}({tgt})";
        }
        if (verb == "UsePotion")
            return string.IsNullOrEmpty(tgt) ? $"药水:{pot}" : $"药水:{pot}({tgt})";
        if (verb == "SelectCard")
        {
            var name = lvl > 0 ? $"{card}+{lvl}" : card;
            return string.IsNullOrEmpty(name) ? "选牌" : $"选:{name}";
        }
        if (verb == "ConfirmSelection")
            return "确认";
        if (verb == "Skip")
            return "跳过";
        return verb;
    }

    /// <summary>
    /// Resolve monster/character name via native in-game ModelDb (handles multi-segment bosses like
    /// DECIMILLIPEDE_SEGMENT_MIDDLE / BACK that share a base loc key), preserving any " #N" suffix.
    /// </summary>
    internal static string Reason(string key) => ReasonLabels.GetValueOrDefault(key, key);

    private static string ResolveTargetName(string modelId, string fallbackFromBridge)
    {
        string suffix = "";
        if (!string.IsNullOrEmpty(fallbackFromBridge))
        {
            var m = SuffixNumberRegex.Match(fallbackFromBridge);
            if (m.Success) suffix = m.Groups[1].Value;
        }
        if (!string.IsNullOrEmpty(modelId))
        {
            if (CharacterNames.TryGetValue(modelId, out var charName))
                return charName;
            try
            {
                var monster = ModelDb.Monsters.FirstOrDefault(x => string.Equals(x.Id.Entry, modelId, StringComparison.Ordinal));
                if (monster is not null)
                {
                    var title = CleanLoc(monster.Title.GetFormattedText());
                    if (!string.IsNullOrEmpty(title))
                    {
                        if (string.IsNullOrEmpty(suffix))
                        {
                            if (modelId.EndsWith("_FRONT", StringComparison.Ordinal)) suffix = "·前";
                            else if (modelId.EndsWith("_MIDDLE", StringComparison.Ordinal)) suffix = "·中";
                            else if (modelId.EndsWith("_BACK", StringComparison.Ordinal)) suffix = "·后";
                        }
                        return title + suffix;
                    }
                }
            }
            catch { }
        }
        var cleaned = CleanLoc(fallbackFromBridge);
        return !string.IsNullOrEmpty(cleaned) ? cleaned : modelId;
    }

    private static string ResolveCardName(string cardId, string fallbackFromBridge)
    {
        if (!string.IsNullOrEmpty(cardId))
        {
            try
            {
                var card = ModelDb.AllCards.FirstOrDefault(x => string.Equals(x.Id.Entry, cardId, StringComparison.Ordinal));
                if (card is not null)
                {
                    var title = CleanLoc(card.Title);
                    if (!string.IsNullOrEmpty(title))
                        return title;
                }
            }
            catch { }
        }
        return !string.IsNullOrEmpty(fallbackFromBridge) ? CleanLoc(fallbackFromBridge) : cardId;
    }

    internal static string ResolvePotionName(string potionId, string fallbackFromBridge)
    {
        if (!string.IsNullOrEmpty(potionId))
        {
            try
            {
                var pot = ModelDb.AllPotions.FirstOrDefault(x => string.Equals(x.Id.Entry, potionId, StringComparison.Ordinal));
                if (pot is not null)
                {
                    var title = CleanLoc(pot.Title.GetFormattedText());
                    if (!string.IsNullOrEmpty(title))
                        return title;
                }
            }
            catch { }
        }
        return !string.IsNullOrEmpty(fallbackFromBridge) ? CleanLoc(fallbackFromBridge) : potionId;
    }

    private static string CleanLoc(string text)
    {
        if (string.IsNullOrEmpty(text))
            return "";
        var stripped = RichTagRegex.Replace(text, "");
        stripped = PlaceholderRegex.Replace(stripped, "");
        return stripped.Trim();
    }

    private static string GetStr(JsonElement obj, string prop) =>
        obj.TryGetProperty(prop, out var el) && el.ValueKind == JsonValueKind.String ? (el.GetString() ?? "") : "";

    private static int GetInt(JsonElement obj, string prop) =>
        obj.TryGetProperty(prop, out var el) && el.ValueKind == JsonValueKind.Number ? el.GetInt32() : 0;

    private static bool GetBool(JsonElement obj, string prop) =>
        obj.TryGetProperty(prop, out var el) && el.ValueKind == JsonValueKind.True;

    public void Dispose()
    {
        CancelActive();
        _cts?.Dispose();
        _cts = null;
    }
}
