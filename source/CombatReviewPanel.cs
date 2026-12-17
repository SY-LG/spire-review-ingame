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
using Godot;
using MegaCrit.Sts2.Core.Models;

namespace SpireReviewInGame;

/// <summary>
/// Manages in-game combat model takeover (full / mid-combat) and per-turn state diff UI
/// inside ReviewView's detail panel, with strict per-(run, floor) state isolation and
/// native ModelDb Chinese localization.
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
    private readonly VBoxContainer _root;
    private readonly HBoxContainer _buttons;
    private readonly Button _fullBtn;
    private readonly Button _midBtn;
    private readonly Button _diffBtn;
    private readonly Button _cancelBtn;
    private readonly Label _status;
    private readonly Label _output;

    // Currently viewed combat node
    private string _runPath = "";
    private int _floor;
    private int _turn = 1;

    // Currently running background task ownership
    private string _activeRunPath = "";
    private int _activeFloor;
    private CancellationTokenSource? _cts;
    private Task<string>? _activeTask;
    private volatile string _progressText = "";

    // In-memory cache of completed outputs keyed by (runPath, floor) so switching tabs/floors
    // never cross-contaminates another floor and switching back restores the result cleanly.
    private readonly Dictionary<(string Run, int Floor), (string Status, string Output)> _results = new();

    public CombatReviewPanel(
        VBoxContainer parent,
        string bridgePath,
        string pythonPath,
        Func<string, Button> makeButton,
        Func<string, int, Color, bool, Label> makeLabel,
        Color gold,
        Color ink,
        Color muted,
        Color line)
    {
        _bridge = bridgePath;
        _python = pythonPath;

        _root = new VBoxContainer { Visible = false };
        _root.AddThemeConstantOverride("separation", 6);
        parent.AddChild(_root);

        _root.AddChild(new ColorRect
        {
            Color = line,
            CustomMinimumSize = new Vector2(0, 1),
            MouseFilter = Control.MouseFilterEnum.Ignore,
        });
        _root.AddChild(makeLabel("战斗模型复盘", 17, gold, false));

        var btnMargin = new MarginContainer();
        btnMargin.AddThemeConstantOverride("margin_left", 3);
        btnMargin.AddThemeConstantOverride("margin_top", 3);
        btnMargin.AddThemeConstantOverride("margin_bottom", 3);
        _root.AddChild(btnMargin);

        _buttons = new HBoxContainer();
        _buttons.AddThemeConstantOverride("separation", 6);
        btnMargin.AddChild(_buttons);

        _fullBtn = makeButton("模型整场重打");
        _fullBtn.Pressed += () => StartTask("combat-takeover", 1);
        _buttons.AddChild(_fullBtn);

        _midBtn = makeButton("自第 1 回合接管");
        _midBtn.Pressed += () => StartTask("combat-takeover", Math.Max(1, _turn));
        _buttons.AddChild(_midBtn);

        _diffBtn = makeButton("逐回合分歧分析");
        _diffBtn.Pressed += () => StartTask("combat-diff", 1);
        _buttons.AddChild(_diffBtn);

        _cancelBtn = makeButton("停止");
        _cancelBtn.Visible = false;
        _cancelBtn.Pressed += CancelActive;
        _buttons.AddChild(_cancelBtn);

        _status = makeLabel("", 15, muted, true);
        _root.AddChild(_status);

        _output = makeLabel("", 15, ink, true);
        _root.AddChild(_output);
    }

    private bool IsViewingActive() =>
        _activeTask is not null &&
        _floor > 0 &&
        _floor == _activeFloor &&
        string.Equals(_runPath, _activeRunPath, StringComparison.OrdinalIgnoreCase);

    public void Hide()
    {
        _root.Visible = false;
    }

    public void ShowForCombat(string runPath, int floor, int turn)
    {
        _runPath = runPath;
        _floor = floor;
        _turn = Math.Max(1, turn);
        _root.Visible = !string.IsNullOrEmpty(runPath) && floor > 0;
        _midBtn.Visible = _turn > 1;
        _midBtn.Text = $"自第 {_turn} 回合接管";
        RefreshViewForCurrentFloor();
    }

    private void RefreshViewForCurrentFloor()
    {
        if (IsViewingActive())
        {
            _status.Text = string.IsNullOrEmpty(_progressText) ? "正在分析中…" : _progressText;
            _output.Text = "";
        }
        else if (_results.TryGetValue((_runPath, _floor), out var saved))
        {
            _status.Text = _activeTask is not null
                ? $"{saved.Status}（后台正在分析第 {_activeFloor} 层…）"
                : saved.Status;
            _output.Text = saved.Output;
        }
        else
        {
            _status.Text = _activeTask is not null
                ? $"后台正在分析第 {_activeFloor} 层，完成后可切回查看或点击停止。"
                : "点击上方按钮可由 AI 重打本场战斗或逐回合排查分歧。";
            _output.Text = "";
        }
        UpdateButtons();
    }

    public void Tick()
    {
        if (_activeTask is null)
            return;
        if (IsViewingActive() && !string.IsNullOrEmpty(_progressText))
            _status.Text = _progressText;
        if (!_activeTask.IsCompleted)
            return;

        var finished = _activeTask;
        var doneRun = _activeRunPath;
        var doneFloor = _activeFloor;
        _activeTask = null;
        _activeRunPath = "";
        _activeFloor = 0;
        _cts?.Dispose();
        _cts = null;

        try
        {
            var text = finished.GetAwaiter().GetResult();
            _results[(doneRun, doneFloor)] = ("分析完成", text);
        }
        catch (OperationCanceledException)
        {
            if (!_results.ContainsKey((doneRun, doneFloor)))
                _results[(doneRun, doneFloor)] = ("已停止战斗复盘。", "");
        }
        catch (Exception ex)
        {
            _results[(doneRun, doneFloor)] = ("战斗复盘失败：" + ex.Message, "");
        }

        // Only update the visible UI according to whichever floor the user is currently viewing.
        RefreshViewForCurrentFloor();
    }

    private void StartTask(string task, int fromTurn)
    {
        if (_activeTask is not null || string.IsNullOrEmpty(_runPath) || _floor <= 0)
            return;
        _cts = new CancellationTokenSource();
        var token = _cts.Token;
        _activeRunPath = _runPath;
        _activeFloor = _floor;
        var runPath = _runPath;
        var floor = _floor;
        _progressText = task == "combat-diff"
            ? $"正在对第 {floor} 层运行逐回合分歧分析…"
            : $"正在由模型从第 {fromTurn} 回合接管第 {floor} 层战斗…";
        _activeTask = Task.Run(() => ExecuteBridgeTask(task, runPath, floor, fromTurn, token), token);
        RefreshViewForCurrentFloor();
    }

    private void CancelActive()
    {
        _cts?.Cancel();
        _progressText = "正在停止…";
        if (IsViewingActive())
            _status.Text = _progressText;
    }

    private void UpdateButtons()
    {
        bool busy = _activeTask is not null;
        _fullBtn.Disabled = busy;
        _midBtn.Disabled = busy;
        _diffBtn.Disabled = busy;
        _cancelBtn.Visible = busy;
    }

    private async Task<string> ExecuteBridgeTask(
        string task,
        string runPath,
        int floor,
        int fromTurn,
        CancellationToken token)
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

            return task == "combat-diff"
                ? FormatCombatDiff(root)
                : FormatCombatTakeover(root);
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

    private static string FormatCombatTakeover(JsonElement root)
    {
        var sb = new StringBuilder();
        int floor = GetInt(root, "floor");
        int fromTurn = GetInt(root, "fromTurn");
        bool fromCache = GetBool(root, "fromCache");
        bool pWon = GetBool(root, "playerWon");
        bool mWon = GetBool(root, "modelWon");
        string pHp = GetHpText(root, "playerFinalHp", pWon);
        string mHp = GetHpText(root, "modelFinalHp", mWon);
        int pTurns = GetInt(root, "playerTurns");
        int mTurns = GetInt(root, "modelTurns");
        double elapsedMs = root.TryGetProperty("elapsedMs", out var msEl) && msEl.ValueKind == JsonValueKind.Number
            ? msEl.GetDouble() : 0;

        sb.AppendLine($"第 {floor} 层 · 自第 {fromTurn} 回合接管{(fromCache ? "（本地缓存）" : $"（{elapsedMs / 1000.0:F1}s）")}");
        sb.AppendLine($"玩家：{(pWon ? "胜利" : "战败")} · 战后 {pHp} HP（{pTurns} 回合）   |   模型：{(mWon ? "胜利" : "战败")} · 战后 {mHp} HP（接管 {mTurns} 回合）");

        if (root.TryGetProperty("turns", out var turns) && turns.ValueKind == JsonValueKind.Array)
        {
            foreach (var t in turns.EnumerateArray())
            {
                int turnNum = GetInt(t, "turn");
                var acts = new List<string>();
                if (t.TryGetProperty("actions", out var actArr) && actArr.ValueKind == JsonValueKind.Array)
                {
                    foreach (var a in actArr.EnumerateArray())
                        acts.Add(FormatModelAction(a));
                }
                sb.AppendLine($"T{turnNum}：{string.Join("  ·  ", acts)}");
            }
        }
        return sb.ToString().TrimEnd();
    }

    private static string FormatCombatDiff(JsonElement root)
    {
        var sb = new StringBuilder();
        int floor = GetInt(root, "floor");
        int total = GetInt(root, "totalTurns");
        int diffs = GetInt(root, "diffTurns");
        bool fromCache = GetBool(root, "fromCache");
        sb.AppendLine($"第 {floor} 层逐回合状态对比：共 {total} 回合 · {diffs} 个实质分歧{(fromCache ? "（本地缓存）" : "")}");

        if (root.TryGetProperty("turns", out var turns) && turns.ValueKind == JsonValueKind.Array)
        {
            foreach (var t in turns.EnumerateArray())
            {
                int turnNum = GetInt(t, "turn");
                bool isDiff = GetBool(t, "isDiff");
                string badge = isDiff ? "[分歧]" : "[等价]";
                string pHp = GetNullableInt(t, "playerHpAfter");
                string mHp = GetNullableInt(t, "modelHpAfter");
                var reasons = new List<string>();
                bool playerEnded = GetBool(t, "playerEnded");
                bool modelEnded = GetBool(t, "modelEnded");
                if (t.TryGetProperty("reasons", out var rArr) && rArr.ValueKind == JsonValueKind.Array)
                {
                    foreach (var r in rArr.EnumerateArray())
                    {
                        var key = r.GetString() ?? "";
                        if (key == "combat_ended")
                        {
                            if (playerEnded && !modelEnded)
                                reasons.Add("玩家本回合结束战斗，模型未结束");
                            else if (!playerEnded && modelEnded)
                                reasons.Add("模型本回合结束战斗，玩家未结束");
                            else
                                reasons.Add("战斗结束时机");
                        }
                        else
                        {
                            reasons.Add(ReasonLabels.GetValueOrDefault(key, key));
                        }
                    }
                }
                string reasonText = reasons.Count > 0 ? "  差异：" + string.Join("、", reasons) : "";
                sb.AppendLine($"T{turnNum} {badge}  末态血量 玩家 {pHp} / 模型 {mHp}{reasonText}");
                if (isDiff)
                {
                    var pActs = new List<string>();
                    if (t.TryGetProperty("playerActions", out var pArr) && pArr.ValueKind == JsonValueKind.Array)
                    {
                        foreach (var a in pArr.EnumerateArray())
                            pActs.Add(FormatPlayerAction(a));
                    }
                    if (pActs.Count > 0)
                        sb.AppendLine($"   玩家打法：{string.Join("  ·  ", pActs)}");
                    var mActs = new List<string>();
                    if (t.TryGetProperty("modelActions", out var mArr) && mArr.ValueKind == JsonValueKind.Array)
                    {
                        foreach (var a in mArr.EnumerateArray())
                            mActs.Add(FormatModelAction(a));
                    }
                    if (mActs.Count > 0)
                        sb.AppendLine($"   模型打法：{string.Join("  ·  ", mActs)}");
                }
            }
        }
        return sb.ToString().TrimEnd();
    }

    private static string FormatPlayerAction(JsonElement a)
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

    private static string FormatModelAction(JsonElement a)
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

    private static string ResolvePotionName(string potionId, string fallbackFromBridge)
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

    private static string GetNullableInt(JsonElement obj, string prop) =>
        obj.TryGetProperty(prop, out var el) && el.ValueKind == JsonValueKind.Number ? el.GetInt32().ToString() : "—";

    private static string GetHpText(JsonElement obj, string prop, bool won) =>
        obj.TryGetProperty(prop, out var el) && el.ValueKind == JsonValueKind.Number ? el.GetInt32().ToString() : (won ? "—" : "0");

    public void Dispose()
    {
        CancelActive();
        _cts?.Dispose();
        _cts = null;
    }
}
