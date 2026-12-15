"""Run the production C# scheduling methods without launching Godot.

Only UI widgets and the view's worker are replaced. The real worker is also
tested against a tiny Python process that acknowledges cancellation after cleanup.
Usage: python test_review_switching.py PATH_TO_DOTNET_SDK_EXE
"""
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
source = (ROOT / "source/ReviewMod.cs").read_text(encoding="utf-8")
worker = source[source.index("internal sealed class ReviewWorker"):source.index("internal sealed class ReviewView")]
models = source[source.index("internal sealed class RunIndex"):]
view = source[source.index("    private RunChoice? SelectedRun"):source.index("    private void Display(Report report")]
view = view.replace("ReviewWorker.ReadSaved", "FakeWorker.ReadSaved")
details = source[source.index("    private static IEnumerable<string> CombatDetails("):source.index("    private static string? GapBetween(")]
details += source[source.index("    private static string Percent("):source.index("    private static Font CreateFont(")]

harness = r'''
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Threading;
using System.Threading.Tasks;

class Widget {
    public string Text = "", TooltipText = "";
    public bool Visible, Disabled;
    public void Clear() { }
    public void AddItem(string value) { }
    public void Select(int value) { }
}
class GD { public static void PushWarning(string text) { } }
class Recorder { public string Status = ""; }
class FakeWorker {
    public Report? Preview;
    public int Starts, Stops;
    public TaskCompletionSource<Report> Job = new();
    public static TaskCompletionSource<Report?> Read = new();
    public static Task<Report?> ReadSaved(string path, int format, int revision) => Read.Task;
    public Report? TakePreview() { var value = Preview; Preview = null; return value; }
    public void CancelAnalysis() { Stops++; }
    public Task<Report> Analyze(string path, bool refresh) { Starts++; Job = new(); return Job.Task; }
}
class ViewTests {
    FakeWorker _worker = new();
    Task<RunIndex>? _listTask;
    Task<Report>? _reportTask;
    Task<Report?>? _readTask;
    RunChoice? _analysisRun, _pendingAnalysis, _readRun;
    Report? _analysisPreview, _report;
    bool _pendingRefresh, _readMayAnalyze, _analysisBlocked;
    string? _reviewedRun;
    int _selectedRun;
    RunIndex _index = new();
    Dictionary<string, Report> _saved = new();
    Widget _headline = new(), _mainStatus = new(), _notes = new(), _runs = new(),
        _backgroundStatus = new(), _captureStatus = new(), _refresh = new(),
        _analyze = new(), _reanalyze = new();
    Recorder? _checkpoints;
    enum Tab { Curve }
    void Switch(Tab tab) { }
    void Display(Report report, bool preserveSelection = false) { _report = report; }
    public static void Check(bool condition, string name) {
        if (!condition) throw new Exception(name);
        Console.WriteLine("PASS " + name);
    }
    static ViewTests Setup() {
        var view = new ViewTests();
        view._index.Runs.AddRange(new[] {
            new RunChoice { Path = "A", Title = "A" },
            new RunChoice { Path = "B", Title = "B" },
            new RunChoice { Path = "C", Title = "C" }
        });
        view._reviewedRun = "A";
        view.StartAnalysis(view._index.Runs[0], false);
        return view;
    }
    public static void Run() {
        var v = Setup();
        v.Browse();
        Check(v._readTask is null && v._worker.Starts == 1 && v._mainStatus.Text == "正在分析这局…",
            "double-clicking an active run does not reopen it before its first preview");
        var b = new Report { Title = "B saved" };
        v._saved["B"] = b;
        v._selectedRun = 1; v.Browse();
        Check(v._report == b && v._worker.Stops == 0 && v._worker.Starts == 1, "browse cached B while A continues");
        var partial = new Report { Title = "A partial" };
        v._worker.Preview = partial; v.CompletePending();
        Check(v._report == b, "A preview cannot replace B");
        v._selectedRun = 0; v.Browse();
        Check(v._report == partial, "return to latest A preview");
        v._selectedRun = 1; v.Browse();
        var done = new Report { Title = "A finished" };
        v._worker.Job.SetResult(done); v.CompletePending();
        Check(v._report == b && v._saved["A"] == done, "A final result saved without replacing B");

        v = Setup(); FakeWorker.Read = new();
        v._selectedRun = 1; v.Browse();
        var stale = FakeWorker.Read;
        FakeWorker.Read = new(); v._selectedRun = 2; v.Browse();
        stale.SetResult(b); v.CompletePending();
        Check(v._report is null && v._reviewedRun == "C", "late B disk read cannot replace C");
        FakeWorker.Read.SetResult(null); v.CompletePending();
        Check(v._mainStatus.Text.Contains("没有分析结果") && v._worker.Starts == 1 && !v._analyze.Disabled,
            "uncached C stays idle with explicit switch button");
        v.Analyze();
        Check(v._worker.Stops == 1 && v._worker.Starts == 1, "switch waits for old analysis cleanup");
        v._saved["B"] = b; v._selectedRun = 1; v.Browse();
        v._worker.Job.SetCanceled(); v.CompletePending();
        Check(v._worker.Starts == 2 && v._analysisRun?.Path == "C" && v._report == b,
            "queued C starts after stop while B stays visible");

        v = Setup(); v._selectedRun = 1; v.Analyze();
        v._worker.Job.SetException(new Exception("cleanup failed")); v.CompletePending();
        Check(v._worker.Starts == 1 && v._analysisBlocked && v._backgroundStatus.Text.Contains("未开始"),
            "failed shutdown blocks queued and manual analysis");

        v = Setup(); FakeWorker.Read = new(); v._selectedRun = 0; v.Browse();
        v._worker.Preview = partial; v.CompletePending();
        FakeWorker.Read.SetResult(new Report { Title = "old saved A" }); v.CompletePending();
        Check(v._report == partial, "live preview wins over late disk cache");
    }
__VIEW__
}

class Program {
    static async Task Main(string[] args) {
        ViewTests.Run();
        DetailTests.Run();
        using var worker = new ReviewWorker(args[0]);
        worker.ParallelFloors = true;
        worker.ChoicesFirst = true;
        var job = worker.Analyze("A", false);
        worker.ParallelFloors = false;
        worker.ChoicesFirst = false;
        bool refused = false;
        try { worker.Analyze("B", false); } catch (InvalidOperationException) { refused = true; }
        ViewTests.Check(refused, "real worker refuses overlapping analyses");
        for (int n = 0; n < 100 && worker.TakePreview() is null; n++) await Task.Delay(50);
        worker.CancelAnalysis();
        try { await job.WaitAsync(TimeSpan.FromSeconds(10)); throw new Exception("expected cancellation"); }
        catch (OperationCanceledException) { }
        ViewTests.Check(File.Exists(Path.Combine(args[0], "bridge", "cleaned")), "worker cancellation waits for child cleanup");
        var result = await worker.Analyze("B", false).WaitAsync(TimeSpan.FromSeconds(10));
        ViewTests.Check(result.Title == "B", "real worker can start next analysis after cleanup");

        var run = Path.Combine(args[0], "cache-test.run");
        File.WriteAllText(run, Guid.NewGuid().ToString());
        var hash = Convert.ToHexString(SHA256.HashData(File.ReadAllBytes(run))).ToLowerInvariant();
        var cached = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "SpireReview", "reports", hash + ".json");
        Directory.CreateDirectory(Path.GetDirectoryName(cached)!);
        try {
            File.WriteAllText(cached, """{"cache_format":3,"room_replay_revision":17,"saved_at":"2026-12-10","title":"cached", "decisions":[{"pwin":0.5,"model":"test"}]}""");
            var read = await ReviewWorker.ReadSaved(run, 3, 17);
            ViewTests.Check(read?.Title == "cached" && read.FromCache, "read exact run cache independently");
            ViewTests.Check(await ReviewWorker.ReadSaved(run, 3, 18) is null, "reject outdated replay revision");
            ViewTests.Check(await ReviewWorker.ReadSaved(run, 4, 17) is null, "reject outdated cache format");
            File.WriteAllText(cached, "broken json");
            ViewTests.Check(await ReviewWorker.ReadSaved(run, 3, 17) is null, "corrupt cache remains readable as missing");
        } finally { File.Delete(cached); }
    }
}
class DetailTests {
    public static void Run() {
        CheckChoiceLoss();
        CheckComparisonRefresh();
        var pos = new Position { Hp = 45, MaxHp = 80, Chosen = "实选牌", Pwin = .35, ActionAfterPwin = .38,
            Context = new HandContext { Block = 12, Energy = 0, Buffs = new() { "虚弱 1" },
                Hand = new() { "打击" }, Potions = new() { "火焰药水" }, Enemies = new() {
                    new() { Name = "测试敌人", Number = 1, Health = "30 / 50", Block = 8, Alive = true,
                        Buffs = new() { "力量 2" }, Intents = new() { "攻击 8×2" } },
                    new() { Name = "测试敌人", Number = 2, Health = "20 / 50", Block = 0, Alive = true,
                        Buffs = new(), Intents = new() { "隐藏" } }
                } }
        };
        var text = string.Join("\n", CombatDetails(pos));
        ViewTests.Check(text.Contains("测试敌人①  30 / 50    格挡 8") &&
            text.Contains("测试敌人②  20 / 50    格挡 0"), "enemy health and block share a line; duplicate names numbered");
        ViewTests.Check(text.Contains("血量  45 / 80    格挡 12") && text.Contains("能量  0    Buff：虚弱 1"),
            "player block next to health and zero energy remains visible");
        ViewTests.Check(text.Contains("手牌  打击") && text.Contains("药水  火焰药水") &&
            text.Contains("实选牌  ·  实选") && text.Contains("35.0% → 38.0%"), "hand potions actual choice and win-rate arrow retained");
        ViewTests.Check(text.Contains("Buff：无") && text.Contains("意图：隐藏"), "empty buffs and hidden intent are distinct");
        pos.Context = null;
        text = string.Join("\n", CombatDetails(pos));
        ViewTests.Check(text.Contains("敌人状态未记录") && text.Contains("药水  未记录"), "missing combat data never claims empty inventory");
    }

    static void CheckComparisonRefresh() {
        var options = new JsonSerializerOptions { PropertyNameCaseInsensitive = true };
        var pos = JsonSerializer.Deserialize<Position>("""
            {"id":"12/rest","review_kind":"choice","choice_results":[
             {"action":2,"label":"休息","played":true,"win":0.9517},
             {"action":3,"label":"锻造","win":0.8896,"targets":[{"label":"电击","ai":true}]}]}
            """, options)!;
        var state = new ComparisonState(pos.Id, pos.ChoiceResults[1].Action, -1, false, false);
        ViewTests.Check(ComparisonState.Resolve(pos, null).Expanded == null,
            "rest initially leaves the smith alternative closed");
        for (int n = 0; n < 7; n++) {
            pos = JsonSerializer.Deserialize<Position>(JsonSerializer.Serialize(pos))!;
            pos.ChoiceResults.Reverse();
            var opened = ComparisonState.Resolve(pos, state).Expanded;
            ViewTests.Check(opened?.Targets.Single().Label == "电击" && opened.Action == 3,
                "new preview preserves the smith alternative " + n);
        }
        var smith = pos.ChoiceResults.Single(c => c.Action == 3);
        pos.PlayedOperation!.Played = false;
        smith.Played = true;
        ViewTests.Check(ComparisonState.Resolve(pos, null).Expanded == smith &&
            ComparisonState.Resolve(pos, state with { Action = null }).Expanded == null,
            "explicit collapse remains distinct from default expansion");
        for (int n = 0; n < 10; n++) smith.Targets.Add(new Choice());
        var paging = state with { Page = 1, MoreOptions = true };
        var refreshed = ComparisonState.Resolve(pos, paging);
        ViewTests.Check(refreshed.Expanded == smith && refreshed.Page == 1 && refreshed.MoreOptions,
            "pagination and more options survive preview refreshes");
        var other = ComparisonState.Resolve(pos, paging with { Node = "16/rest" });
        ViewTests.Check(other.Page == -1 && !other.MoreOptions, "do not carry state to another node");
        pos.Initial = new Position { ChoiceResults = new() { new Choice { Action = 3,
            Targets = new() { new Choice { Label = "电击" } } } } };
        var initial = ComparisonState.Resolve(pos, paging with { UseInitial = true });
        ViewTests.Check(initial.UseInitial && initial.Expanded?.Targets.Count == 1 && initial.Page == -1,
            "initial comparison resolves fresh targets and clamps stale pages");
    }

    static void CheckChoiceLoss() {
        static Position ChoicePoint(string label, double before, double actual, double? other) => new() {
            ReviewKind = "choice", ReviewLabel = label, ReviewBefore = before, Pwin = actual,
            Comparison = "stable",
            ChoiceResults = new() { new() { Label = label, Win = actual, Played = true, ReplaySamples = 4 },
                                     new() { Label = "备选", Win = other, ReplaySamples = 4 } }
        };
        var rest = ChoicePoint("休息", .6609, .6329, .3112);
        var card = ChoicePoint("双重打击", .8277, .8305, .8455);
        var skip = ChoicePoint("跳过", .7666, .6933, .7486);
        var route = ChoicePoint("右路", .70, .67, .70);
        route.ReviewKind = "route";
        var tie = ChoicePoint("并列", .7, .6, .6);
        var fire = ChoicePoint("锻造", .9536, .9489, .9528);
        var smith = fire.ChoiceResults[0];
        smith.Win = .9511;
        smith.TargetCount = 8;
        smith.TargetComparison = "stable";
        smith.TargetLoss = .0022;
        smith.Targets.Add(new Choice { Label="防御", Win=.9511, Ai=true, ReplaySamples=4 });
        smith.Targets.Add(new Choice { Label="内核加速", Win=.9489, Played=true, ReplaySamples=4 });
        ViewTests.Check(Math.Abs(fire.OperationLoss!.Value-.0017)<1e-10 &&
            Math.Abs(fire.ChoiceLoss!.Value-.0039)<1e-10 && fire.PartialTargets &&
            Position.OrderChoices(new[]{fire},ReviewOrder.Loss).Count()==1,
            "operation and target gaps counted once on one point");
        ViewTests.Check(ComparisonSummary(fire).EndsWith("选择损失  0.39 个百分点\n操作 0.17　·　选牌 0.22") &&
            LossText(fire, fire.ChoiceLoss!.Value) == "0.39 个百分点",
            "partial card coverage keeps the measured loss without a suffix");
        ViewTests.Check(ComparisonRows(fire).Count()==2 && ComparisonRows(fire).Last().Peak &&
            !ComparisonRows(fire).First().Peak && TargetRows(smith).Last().Delta=="+0.22" &&
            !TargetRows(smith).Any(c => c.Peak) && ComparisonRows(fire).Last().Delta=="+0.17",
            "different baselines, partial targets have no diamond");
        var shopEntry = ChoicePoint("充电", .9091, .9087, .9101);
        shopEntry.ChoiceResults[0].Ai = true;
        var removal = new Choice { Label="移除卡牌", Win=.9016, TargetCount=2, TargetComparison="stable",
            Targets=new(){new Choice{Label="双重释放",Win=.9016,Ai=true,ReplaySamples=4},
                          new Choice{Label="打击",Win=.8991,ReplaySamples=4}} };
        shopEntry.ChoiceResults.Add(removal);
        var entryRows = ComparisonRows(shopEntry).ToList();
        ViewTests.Check(entryRows.Single(r=>r.Ai).Played && !entryRows.Single(r=>r.Peak).Ai &&
            !entryRows.Last().Ai && !TargetRows(removal).Any(t=>t.Ai) &&
            TargetRows(removal).First() is {Peak:true, Role:"备选", Label:"双重释放"},
            "a different shop operation keeps its card peak without showing a second recommendation");
        shopEntry.ChoiceResults[0].Ai = false;
        removal.Ai = true;
        ViewTests.Check(TargetRows(removal).Single(t=>t.Ai) is {Peak:true, Played:false, Label:"双重释放"},
            "the recommended operation can pass its marker to its unique preferred card");
        removal.Targets[1].Ai = true;
        ViewTests.Check(!TargetRows(removal).Any(t=>t.Ai), "ambiguous targets cannot take the operation marker");
        removal.Targets[1].Ai = false;
        removal.Played = removal.Targets[0].Played = true;
        removal.Targets[1].Win = .9016;
        ViewTests.Check(TargetRows(removal).First() is {Ai:true, Played:true, Peak:false, Role:"实选", Label:"双重释放"},
            "played policy target retains its role and a tie has no diamond");
        removal.Ai = false;
        removal.Played = removal.Targets[0].Played = false;
        shopEntry.ChoiceResults.Add(new Choice { Label="低胜率推荐", Win=.5, Ai=true });
        shopEntry.ChoiceResults.Add(new Choice { Label="其他", Win=.4 });
        shopEntry.Pwin = .85;
        var folded = ComparisonRows(shopEntry).ToList();
        ViewTests.Check(!folded.Single(r=>r.Actual).Ai && FoldedAlternatives(folded).Single().Label=="其他" &&
            folded.Single(r=>r.Ai).Label=="低胜率推荐", "keep a lower-ranked AI pick visible without marking outcomes");
        rest.ChoiceResults[0].Ai = true;
        ViewTests.Check(ComparisonRows(rest).First() is { Played:true, Ai:true, Peak:true },
            "played choice, policy and highest estimate can coincide");
        ViewTests.Check(!ComparisonRows(tie).Any(c => c.Peak) &&
            !ComparisonRows(ChoicePoint("近似",.8,.60611,.60612)).Any(c=>c.Peak),
            "ties and indistinguishable displayed rates get no unique mark");
        fire.Pwin = .86;
        ViewTests.Check(ComparisonRows(fire).Single(r=>r.Actual).Delta=="-8.89" &&
            Math.Abs(fire.ChoiceLoss!.Value-.0039)<1e-10, "random outcomes never inflate staged loss");
        smith.TargetLoss = .12;
        ViewTests.Check(fire.ChoiceLoss is null, "reject inflated target loss");
        smith.TargetComparison = "uncompared";
        smith.TargetLoss = null;
        smith.Targets.RemoveAt(1);
        smith.Targets[0].Played = true;
        ViewTests.Check(fire.ChoiceLoss == fire.OperationLoss && smith.VerifiedTargetLoss == 0 &&
            ComparisonSummary(fire).EndsWith("选择损失  0.17 个百分点\n操作 0.17　·　选牌 0.00") &&
            LossText(fire, fire.ChoiceLoss!.Value) == "0.17 个百分点" && smith.TargetLoss is null,
            "one evaluated card gives a zero card gap without overwriting the report");
        fire.ChoiceResults[1].Win = .9;
        ViewTests.Check(fire.ChoiceLoss == 0 && fire.PartialTargets &&
            ComparisonSummary(fire).EndsWith("选择损失  0.00 个百分点\n操作 0.00　·　选牌 0.00") &&
            !Position.OrderChoices(new[]{fire},ReviewOrder.Loss).Any(),
            "zero within one evaluated card stays out of the mistake ranking");
        smith.Targets[0].Ai = false;
        ViewTests.Check(fire.ChoiceLoss is null && ComparisonSummary(fire).Contains("暂无完整估值"),
            "missing AI pick cannot become a zero loss");
        smith.Targets[0].Ai = true;
        smith.Targets[0].ReplaySamples = 8;
        ViewTests.Check(fire.ChoiceLoss is null, "mismatched single-target samples stay invalid");
        smith.Targets[0].ReplaySamples = 4;
        smith.Targets[0].Win = .7;
        ViewTests.Check(fire.ChoiceLoss is null, "mismatched single-target estimate stays invalid");
        smith.Conditional = true;
        ViewTests.Check(fire.ChoiceLoss == 0, "a revealed menu compares only the evaluated cards in that branch");
        smith.Conditional = false;
        smith.Targets[0].Win = smith.Win;
        smith.Targets.Add(new Choice { Label="另一张牌", Win=.9509, ReplaySamples=4 });
        ViewTests.Check(fire.ChoiceLoss is null, "uncompared status must describe a single evaluated card");
        smith.TargetComparison = "uncertain";
        ViewTests.Check(fire.ChoiceLoss is null && ComparisonSummary(fire).Contains("选择损失  暂无法确定优劣"),
            "uncertain comparison cannot become a zero card gap");
        fire.ChoiceResults[1].Win = .9528;
        ViewTests.Check(fire.ChoiceLoss == fire.OperationLoss &&
            ComparisonSummary(fire).EndsWith("操作 0.17　·　选牌 暂无法确定优劣"),
            "retain proven operation loss when card comparison is uncertain");
        smith.Targets.RemoveAt(1);
        smith.TargetComparison = "uncompared";
        var shop = ChoicePoint("购买遗物", .93, .8288, .9481);
        shop.ChoiceResults.Add(new Choice {Label="删牌",Win=.91,TargetCount=21, ReplaySamples=4,
            Targets=new(){new Choice{Win=.91, Ai=true, ReplaySamples=4}}});
        ViewTests.Check(shop.PartialTargets && ComparisonSummary(shop).EndsWith("选择损失  11.93 个百分点") &&
            LossText(shop, shop.ChoiceLoss!.Value)=="11.93 个百分点",
            "unselected partial removal does not add a qualifier to purchase loss");
        fire.Initial = new Position { ChoiceResults = tie.ChoiceResults, Comparison = "stable" };
        ViewTests.Check(fire.InitialView().ChoiceLoss==0 && fire.ChoiceLoss>0,
            "looking at the initial comparison never resets ranking");
        var incomplete = ChoicePoint("部分估值", .82, .75, .79);
        incomplete.ChoiceResults.Add(new Choice { Label = "未完成" });
        var fight = ChoicePoint("战斗", .85, .4, .8);
        fight.ReviewKind = "fight";
        var shopExit = ChoicePoint("离开商店", .6, .4, .8);
        shopExit.ReviewKind = "shop";
        var rows = new[] { rest, card, skip, tie, incomplete, fight, route, shopExit };
        ViewTests.Check(rest.Change < 0 && rest.ChoiceLoss == 0 && tie.ChoiceLoss == 0,
            "best and tied choices have zero loss even after a drop");
        ViewTests.Check(card.Change > 0 && Math.Abs(card.ChoiceLoss!.Value - .015) < 1e-9,
            "a rising curve can still miss a better option");
        ViewTests.Check(incomplete.ChoiceLoss is null && fight.ChoiceLoss is null && shopExit.ChoiceLoss is null,
            "partial estimates, fights and shop summaries are unranked");
        ViewTests.Check(Position.OrderChoices(rows, ReviewOrder.Loss).SequenceEqual(new[] { skip, route, card }),
            "rank only positive gaps, in descending order, including routes");
        ViewTests.Check(Position.OrderChoices(rows, ReviewOrder.Change).First() == fight &&
            Position.OrderChoices(rows, ReviewOrder.Floor).SequenceEqual(rows),
            "change sorting and timeline retain non-choice points");
        var broken = ChoicePoint("实选不唯一", .6, .5, .7);
        broken.ChoiceResults[1].Played = true;
        ViewTests.Check(broken.ChoiceLoss is null, "duplicate actual choices have no loss estimate");
        broken.ChoiceResults.ForEach(option => option.Played = false);
        ViewTests.Check(broken.ChoiceLoss is null, "missing actual choice has no loss estimate");
        var random = JsonSerializer.Deserialize<Position>("""
            {"review_kind":"choice","review_label":"给他共生病毒","review_before":0.85296666,
             "pwin":0.80806762,"comparison":"stable","effects":["获得遗物「双截棍」","获得遗物「小血瓶」"],
             "choice_results":[{"label":"给他100金币","win":0.792882,"replay_samples":64},
               {"label":"给他共生病毒","played":true,"win":0.828217,"replay_samples":64},
               {"label":"给他能力药水","win":0.810266,"replay_samples":64}]}
            """, new JsonSerializerOptions { PropertyNameCaseInsensitive = true })!;
        var display = ComparisonRows(random).ToList();
        ViewTests.Check(ComparisonSummary(random) == "胜率变化  85.30% → 80.81%  ·  -4.49 个百分点\n选择损失  0.00 个百分点",
            "actual before and after rates share one line, loss starts a new line");
        var reward = ChoicePoint("跳过", .7332, .5905, .7825);
        reward.ChoiceResults[1].Label = "光束射线+";
        reward.ChoiceResults[1].GoldGain = 15;
        ViewTests.Check(ComparisonRows(reward).Select(item => item.Label).SequenceEqual(
            new[] {"跳过", "光束射线+（+15金）"}), "only a gold-earning alternative is annotated");
        reward.ChoiceResults[0].GoldGain = 15;
        ViewTests.Check(ComparisonRows(reward).First().Label == "跳过（+15金）",
            "gold annotations apply to played choices as well");
        shopExit.GoldBefore = 514;
        shopExit.GoldAfter = 225;
        ViewTests.Check(ReviewDetails(shopExit).Contains("本次购物金币  514 → 225"),
            "shop summary describes whole-visit gold");
        ViewTests.Check(random.ChoiceLoss == 0 && ComparisonSummary(random).Contains("-4.49 个百分点") &&
            ComparisonSummary(random).Contains("选择损失  0.00 个百分点"),
            "lower realized win rate leaves the best expected choice at zero loss");
        ViewTests.Check(display.Count == 4 && display[0].Played && display[0].Win == .828217 &&
            display[1].Actual && display[1].Win == random.Pwin && display[1].Label.Contains("双截棍") &&
            display[1].Delta == "-2.01", "played expectation first and recorded outcome directly beneath");
        ViewTests.Check(display[2].Label == "给他能力药水" && display[2].Delta == "-1.80" &&
            display[3].Delta == "-3.53", "alternatives sorted by expected value with common baseline");
        ViewTests.Check(ComparisonRows(skip).Count() == 2 && ComparisonRows(route).Count() == 2,
            "identical results and routes have no extra outcome row");
        ViewTests.Check(!ComparisonSummary(skip).Contains("估计") && !ComparisonSummary(random).Contains("最高"),
            "no redundant verdict after choice loss");
        card.Pwin = .99;
        ViewTests.Check(Math.Abs(card.ChoiceLoss!.Value - .015) < 1e-9 && ComparisonRows(card).ElementAt(1).Actual,
            "a lucky outcome never reduces the loss");
        card.Comparison = "uncertain";
        ViewTests.Check(card.ChoiceLoss is null && !Position.OrderChoices(new[] {card}, ReviewOrder.Loss).Any()
            && ComparisonSummary(card).Contains("暂无法确定优劣"), "no ranking for ambiguous comparisons");
        var conservative = JsonSerializer.Deserialize<Position>("""
            {"review_kind":"choice","review_label":"A","review_before":0.87,"pwin":0.84,
             "comparison":"conservative","conservative_loss":0.0335,
             "choice_results":[{"label":"A","played":true,"win":0.84,"replay_samples":32},
               {"label":"B","win":0.875,"replay_samples":32},
               {"label":"C","win":0.874,"replay_samples":32}]}
            """, new JsonSerializerOptions { PropertyNameCaseInsensitive = true })!;
        ViewTests.Check(ComparisonSummary(conservative).Contains("3.35 个百分点（保守）") &&
            Position.OrderChoices(new[]{route, conservative, skip}, ReviewOrder.Loss)
                .SequenceEqual(new[]{skip, conservative, route}), "rank and show discounted loss only");
        conservative.ConservativeLoss = .04;
        ViewTests.Check(conservative.ChoiceLoss is null, "discounted loss cannot exceed observed gap");
        conservative.ConservativeLoss = null;
        ViewTests.Check(conservative.ChoiceLoss is null, "no fallback to mean for missing discount");
        random.ChoiceResults[0].ReplaySamples--;
        ViewTests.Check(random.ChoiceLoss is null, "mismatched sample counts are unrankable");
        random.ChoiceResults[0].ReplaySamples++;
        random.ReplayStatus = "未完成";
        ViewTests.Check(random.ChoiceLoss is null, "failed simulations cannot enter ranking");
        route.Pwin = .99;
        ViewTests.Check(route.ChoiceLoss is null, "route must use the constrained route result");
    }
__DETAILS__
}
__WORKER__
__MODELS__
'''.replace("__VIEW__", view).replace("__DETAILS__", details).replace("__WORKER__", worker).replace("__MODELS__", models)

def main():
    with tempfile.TemporaryDirectory(prefix="spire-switch-test-") as folder:
        root = Path(folder)
        (root / "Test.csproj").write_text('''<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup>
            <OutputType>Exe</OutputType><TargetFramework>net9.0</TargetFramework><Nullable>enable</Nullable>
            <NoWarn>CS0649;CS4014</NoWarn></PropertyGroup></Project>''')
        (root / "Program.cs").write_text(harness, encoding="utf-8")
        (root / "bridge").mkdir()
        (root / "bridge/python.path").write_text(sys.executable)
        (root / "bridge/bridge.py").write_text('''
import argparse, json, os, time
from pathlib import Path
p = argparse.ArgumentParser()
p.add_argument('command')
for name in ('output', 'run', 'preview', 'priority', 'cancel'): p.add_argument('--' + name)
for name in ('progressive', 'desktop-replay', 'refresh'): p.add_argument('--' + name, action='store_true')
a = p.parse_args()
assert os.environ["SPIRE_REVIEW_WORKERS"] == ("2" if a.run == "A" else "1")
assert os.environ["SPIRE_REVIEW_PRIORITY"] == ("choices" if a.run == "A" else "normal")
if a.run == 'A':
    Path(a.preview).write_text(json.dumps({'title': 'A preview'}))
    until = time.monotonic() + 8
    while not Path(a.cancel).exists():
        if time.monotonic() > until: raise RuntimeError('cancel marker missing')
        time.sleep(.01)
    time.sleep(.15)
    Path('cleaned').touch()
Path(a.output).write_text(json.dumps({'title': a.run}))
''', encoding="utf-8")
        subprocess.run([sys.argv[1], "run", "--project", str(root / "Test.csproj"),
                        "-p:UseSharedCompilation=false", "--", str(root)], check=True)


if __name__ == "__main__":
    main()
