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
worker = source[source.index("internal sealed class ReviewWorker"):source.index("internal sealed partial class ReviewView")]
models = source[source.index("internal sealed class RunIndex"):]
filters = (ROOT / "source/RunFilters.cs").read_text(encoding="utf-8")
models += filters.split("namespace SpireReviewInGame;", 1)[1]
for part in ("RunRating.cs", "RunLuck.cs"):
    models += (ROOT / "source" / part).read_text(encoding="utf-8").split("namespace SpireReviewInGame;", 1)[1]
view = source[source.index("    private RunChoice? SelectedRun"):source.index("    private void Display(Report report")]
view = view.replace("ReviewWorker.ReadSaved", "FakeWorker.ReadSaved")
details = source[source.index("    private static string Delta("):source.index("    private static string? GapBetween(")]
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
static class RunJournal { public static string? Error { get; set; } }
class FakeWorker {
    public Report? Preview;
    public int Starts, Stops;
    public TaskCompletionSource<Report> Job = new();
    public static TaskCompletionSource<Report?> Read = new();
    public static Task<Report?> ReadSaved(string path, int format, int revision, string bucket) => Read.Task;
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
    bool _pendingRefresh, _readMayAnalyze, _analysisBlocked, _deepAnalysis, _dirty;
    readonly Dictionary<string, string> _analysisIssues = new(StringComparer.OrdinalIgnoreCase);
    string? _reviewedRun;
    int _selectedRun, _pageStart, _pageSize=3;
    RunIndex _index = new();
    RunFilters _filters = new();
    RunProfile _profile = new(1, Path.Combine("steam", "123", "modded"));
    List<RunChoice> _visibleRuns = new();
    void LoadRunChoices() { }
    void ShowFilteredRuns() { _pageStart=0; UpdateActions(); }
    Dictionary<string, Report> _saved = new();
    Widget _headline = new(), _mainStatus = new(), _notes = new(), _emptyRuns = new(), _runCount = new(),
        _backgroundStatus = new(), _captureStatus = new(), _refresh = new(), _diagnose = new(),
        _analyze = new(), _reanalyze = new();
    Recorder? _checkpoints;
    enum Tab { Curve, Battles, Rating }
    Tab _tab;
    void Switch(Tab tab) { _tab=tab; }
    void Display(Report report, bool preserveSelection = false) { _report = report; }
    public static void Check(bool condition, string name) {
        if (!condition) throw new Exception(name);
        Console.WriteLine("PASS " + name);
    }
    static ViewTests Setup() {
        var view = new ViewTests();
        view._index.Runs.AddRange(new[] {
            new RunChoice { Path = "A", Title = "A", Character = "SILENT", Outcome = "won" },
            new RunChoice { Path = "B", Title = "B", Character = "IRONCLAD", Outcome = "lost" },
            new RunChoice { Path = "C", Title = "C", Character = "SILENT", Outcome = "abandoned" }
        });
        view.ApplyRunFilters();
        view._reviewedRun = "A";
        view.StartAnalysis(view._index.Runs[0], false);
        return view;
    }
    public static void Run() {
        var v = Setup();
        Check(v.RecommendationProgress()=="正在计算推荐…", "first analysis computes recommendations");
        v._deepAnalysis=true;
        Check(v.RecommendationProgress()==null, "deep choice analysis does not compute combat recommendations");
        v._deepAnalysis=false;
        v.Browse();
        Check(v._readTask is null && v._worker.Starts == 1 && v._mainStatus.Text == "正在分析这局…",
            "double-clicking an active run does not reopen it before its first preview");
        v._tab=Tab.Battles;
        var b = new Report { Title = "B saved" };
        v._saved["B"] = b;
        v._selectedRun = 1; v.Browse();
        Check(v._tab==Tab.Battles,"browse from battle timeline preserves battle tab");
        Check(v._report == b && v._worker.Stops == 0 && v._worker.Starts == 1, "browse cached B while A continues");
        Check(v.RecommendationProgress()==null, "A cannot mark cached B as computing");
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
        Check(v.RecommendationProgress()==null, "browsing does not queue C");
        v.Analyze();
        Check(v.RecommendationProgress()=="等待计算…" && v._mainStatus.Text=="等待计算…", "C is now queued");
        Check(v._worker.Stops == 1 && v._worker.Starts == 1, "switch waits for old analysis cleanup");
        v._saved["B"] = b; v._selectedRun = 1; v.Browse();
        v._worker.Job.SetCanceled(); v.CompletePending();
        Check(v._worker.Starts == 2 && v._analysisRun?.Path == "C" && v._report == b,
            "queued C starts after stop while B stays visible");

        v = Setup(); v._selectedRun = 1; v.Analyze();
        v._worker.Job.SetException(new Exception("cleanup failed")); v.CompletePending();
        Check(v._worker.Starts == 1 && v._analysisBlocked && v._backgroundStatus.Text.Contains("未开始"),
            "failed shutdown blocks queued and manual analysis");
        Check(v.RecommendationProgress()==null && !v._mainStatus.Text.Contains("等待"), "discarded job loses waiting label");

        v = Setup();
        v._worker.Preview = partial; v.CompletePending();
        v._dirty = false;
        v._worker.Job.SetCanceled(); v.CompletePending();
        Check(v._dirty && v.RecommendationProgress()=="分析已停止", "cancellation retires the progress label");
        v.Analyze(true);
        Check(v.RecommendationProgress()=="正在计算推荐…", "retry clears stopped status");
        v._dirty = false;
        v._worker.Job.SetException(new Exception("model unavailable")); v.CompletePending();
        Check(v._dirty && v.RecommendationProgress()=="计算失败，请重试" &&
            v._backgroundStatus.Text.Contains("model unavailable") && v._diagnose.Visible,
            "failed analysis retains detail and offers diagnostics");
        v.Analyze(true);
        Check(v.RecommendationProgress()=="正在计算推荐…", "retry clears failure");
        v._worker.Job.SetResult(done); v.CompletePending();
        Check(v._report==done && v.RecommendationProgress()==null, "final result replaces progress in place");

        v = Setup(); FakeWorker.Read = new(); v._selectedRun = 0; v.Browse();
        v._worker.Preview = partial; v.CompletePending();
        FakeWorker.Read.SetResult(new Report { Title = "old saved A" }); v.CompletePending();
        Check(v._report == partial, "live preview wins over late disk cache");

        v = Setup();
        v._filters.Characters.Add("IRONCLAD");
        v.ApplyRunFilters();
        Check(v.SelectedRun?.Path=="B" && v._reviewedRun==null && v._worker.Starts==1 && v._worker.Stops==0,
            "filtering A leaves A running without opening the new first match");
        v._saved["B"]=b;
        v.Browse();
        v._worker.Job.SetResult(done); v.CompletePending();
        Check(v._report==b && v._reviewedRun=="B" && v._saved["A"]==done,"filtered row uses correct path on completion");
        v._filters.Characters.Add("SILENT"); v.ApplyRunFilters();
        Check(v._selectedRun==1 && v.SelectedRun?.Path=="B" && v._report==b, "multi-select reindexes by path");
        v._pageStart = 2; v.UpdateActions(); v.Analyze(true);
        Check(v._analyze.Disabled && v._reanalyze.Disabled && v._worker.Starts==1 && v._report==b,
            "paging away keeps the report but cannot run actions on a hidden selection");
        v._filters.Outcome="abandoned"; v.ApplyRunFilters();
        Check(v._visibleRuns.Single().Path=="C" && v._report==null,"abandoned is distinct from loss");
        FakeWorker.Read=new(); v.Browse();
        v._filters.Characters.Remove("SILENT"); v.ApplyRunFilters();
        FakeWorker.Read.SetResult(null); v.CompletePending();
        Check(v.SelectedRun==null && v._readTask==null && v._analyze.Disabled && v._reanalyze.Disabled
            && v._worker.Starts==1, "empty result detaches hidden read and never starts analysis");
        v._filters = new(); v.ApplyRunFilters();
        Check(v._visibleRuns.Count==3 && v.SelectedRun?.Path=="A","clearing filters restores full list");
        v._filters.Outcome="abandoned"; v.ApplyRunFilters();
        v._filters=new(); v.ApplyRunFilters();
        Check(v.SelectedRun?.Path=="A", "clearing returns to the newest run if no report was opened");
        TestProfiles();
    }
    static void TestProfiles() {
        var root=Path.Combine("steam","123","modded");
        var one=new RunProfile(1,root);
        var two=new RunProfile(2,root);
        RunChoice Row(string group, string profile, string file="a.run") =>
            new() {Path=Path.Combine(group,profile,"saves","history",file)};
        var records=new List<RunChoice>{Row(root,"profile1"),Row(root,"profile2"),Row(root,"profile10"),
            Row(Path.Combine("steam","123"),"profile1"),Row(Path.Combine("steam","456","modded"),"profile1"),
            new() {Path="unscoped.run"}};
        var f=new RunFilters {Profile=RunFilters.Current};
        Check(f.Match(records,one).Single()==records[0] && f.Match(records,two).Single()==records[1],
            "follow actual slot, account and modded namespace");
        Check(f.Match(records,default).Count==0,"unknown active profile never widens scope");
        f.Profile=1;
        Check(f.Match(records,two).Single()==records[0],"fixed profile survives a profile change");
        Check(one.Label(records[0].Path)=="档案 1" && one.Label(records[3].Path)=="原版档案 1" &&
            one.Label(records[5].Path)=="档案未知","profile labels are explicit");
        f.Characters.UnionWith(new[]{"SILENT","EXTRA"}); f.Outcome="won";
        var file=Path.Combine(Environment.GetCommandLineArgs()[1],"test-filters.json");
        f.Save(file);
        var saved=RunFilters.Load(file);
        Check(saved.Characters.SetEquals(f.Characters) && saved.Profile==1 && saved.Outcome=="won","filter preferences round trip");
        File.WriteAllText(file, "{\"Profile\":99}");
        try {RunFilters.Load(file); throw new Exception("invalid preference accepted");}
        catch(InvalidDataException){Check(true,"reject invalid preference");}
    }
__VIEW__
}

class Program {
    static async Task Main(string[] args) {
        ViewTests.Run();
        DetailTests.Run();
        // In-game scheduling stays in recording order even if a benchmark set this variable.
        Environment.SetEnvironmentVariable("SPIRE_REVIEW_PRIORITY", "choices");
        using var worker = new ReviewWorker(args[0]);
        worker.ParallelFloors = true;
        var job = worker.Analyze("A", false);
        worker.ParallelFloors = false;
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
        var cached = Path.Combine(args[0],
            "SpireReview", "reports", "battle-inventory", hash + ".json");
        Directory.CreateDirectory(Path.GetDirectoryName(cached)!);
        try {
            File.WriteAllText(cached, """{"cache_format":3,"room_replay_revision":17,"saved_at":"2026-12-10","title":"cached", "decisions":[{"pwin":0.5,"model":"test"}]}""");
            var read = await ReviewWorker.ReadSaved(run, 3, 17);
            ViewTests.Check(read?.Title == "cached" && read.FromCache, "read exact run cache independently");
            ViewTests.Check(await ReviewWorker.ReadSaved(run, 3, 18) is null, "reject outdated replay revision");
            ViewTests.Check(await ReviewWorker.ReadSaved(run, 4, 17) is null, "reject outdated cache format");
            var reports = Directory.GetParent(Path.GetDirectoryName(cached)!)!.FullName;
            foreach (var (bucket, format, original) in new[] {
                ("original", 12, true), ("original", 13, true), ("original", 17, true),
                ("battle-inventory", 22, false), ("legacy-0143", 22, false), ("journal-0150", 23, false),
                ("journal-0150/24", 24, false)
            })
            {
                var file = Path.Combine(reports, original ? "" : bucket, hash + ".json");
                Directory.CreateDirectory(Path.GetDirectoryName(file)!);
                File.WriteAllText(file, JsonSerializer.Serialize(new { cache_format=format, room_replay_revision=24,
                    saved_at="2026-12-10", decisions=new[]{new{pwin=.5,model="test"}} }));
                var stored = await ReviewWorker.ReadSaved(run, format, 0, bucket);
                ViewTests.Check(stored?.FromCache == true && stored.Original == original && stored.Legacy == (format < 23),
                    $"read {bucket} format {format}");
                if (format is 23 or 24)
                    ViewTests.Check((await ReviewWorker.ReadSaved(run, format, 24, bucket) != null) == (format == 24),
                        $"only reuse single-card weights when replay is available, format {format}");
            }
            ViewTests.Check(await ReviewWorker.ReadSaved(run, 22, 0, "../reports/legacy-0143") is null, "reject unknown cache folder");
            File.WriteAllText(cached, "broken json");
            ViewTests.Check(await ReviewWorker.ReadSaved(run, 3, 17) is null, "corrupt cache remains readable as missing");
        } finally { File.Delete(cached); }
    }
}
class DetailTests {
    // No background battle scan in this view-only harness.
    private IEnumerable<string>? ActualPotions(Position p) => p.Battle?.PotionsUsed;
    public static void Run() {
        CheckChoiceLoss();
        CheckRatings();
        CheckOutcomeLuck();
        CheckCampfireRatings();
        CheckComparisonRefresh();
        var opt = new JsonSerializerOptions { PropertyNameCaseInsensitive = true };
        var report = JsonSerializer.Deserialize<Report>("""{"character":"REGENT","decisions":[{"context":{"stars":3,"energy":0}},{"context":{"stars":0}},{"context":{}}]}""", opt)!;
        ViewTests.Check(report.Character=="REGENT" && report.Decisions[0].Context?.Stars==3 && report.Decisions[0].Context?.Energy==0,"independent resources");
        ViewTests.Check(report.Decisions[1].Context?.Stars==0 && report.Decisions[2].Context?.Stars is null,"zero and missing stars remain distinct");
    }

    static void CheckRatings() {
        static RunRating Rate(params Position[] points) => RunRating.Decisions(new Report { Points = points.ToList() });
        static Position ChoiceAt(double chosen, double other) => new Position {
            ReviewKind = "route", Pwin = chosen, ReviewBefore = .7,
            ChoiceResults = new() { new() { Played=true, Ai=true, Win=chosen }, new() { Win=other } }
        };
        var best = ChoiceAt(.6, .4);
        var close = ChoiceAt(.3, .302);
        var loss = ChoiceAt(.3, .332);
        var unknown = ChoiceAt(.6, .4);
        unknown.Pwin = null;
        var empty = Rate(close, unknown, new Position { ReviewKind="fight" });
        ViewTests.Check(empty.Total == 2 && empty.Count == 0 && empty.Score == null &&
            empty.Coverage("次").Contains("0.2") && empty.Coverage("次").Contains("估值未核实"), "zero valid decisions, tolerance inclusive");
        var options = Enumerable.Repeat(best, 10).Append(loss).Append(close).ToArray();
        var decisions = Rate(options);
        double expected = 100 * Math.Pow(2, -(.8/11 + .2/2));
        ViewTests.Check(decisions.Count == 11 && Math.Abs(decisions.Score!.Value - expected) < 1e-9,
            "decision losses aggregated before conversion, worst two of eleven");
        var nested = ChoiceAt(.6, .6);
        var played = nested.ChoiceResults[0];
        played.TargetCount = 2;
        played.Targets.Add(new Choice { Played = true, Win = .568, ReplaySamples = 4 });
        ViewTests.Check(Rate(nested).Pending == 1, "incomplete targets do not fabricate a best choice");
        played.Targets.Add(new Choice { Ai = true, Win = .6, ReplaySamples = 4 });
        played.TargetComparison = "stable";
        played.TargetLoss = .032;
        var deep = Rate(nested);
        ViewTests.Check(deep.Total == 1 && Math.Abs(deep.Score!.Value - 50) < 1e-9, "one decision includes target spread and target loss");
        played.Conditional = true;
        played.Targets[0].Win = .4;
        played.Targets[1].Win = .401;
        played.TargetLoss = .001;
        ViewTests.Check(Rate(nested).Score == null, "conditional targets compare only with each other");

        static Position Fight(int floor, double q=.4, int hp=10) => new Position {
            ReviewKind="fight", Floor=floor, Model="m", Hp=hp, Pwin=q, Kind=hp > 0 ? "REWARD" : "COMBAT",
            Battle=new Battle { Floor=floor, Actual=hp, ActualWin=q }
        };
        static JsonElement Replay(int floor, double player=.4, double ai=.3, int start=1,
                bool victory=false, int hp=10, int aiHp=10) => JsonSerializer.SerializeToElement(new {
            ok=true, mode="takeover", floor, model="m", fromTurn=start, maxTurns=0, modelEnded=true,
            playerWon=hp>0, modelWon=aiHp>0, playerFinalHp=hp, modelFinalHp=aiHp,
            postCombat=new {player, ai, victory, attempt="verified"}
        });
        var fights = Enumerable.Range(1,11).Select(f => Fight(f)).ToArray();
        var combat = RunRating.Combat(fights, f => (Replay(f, ai:f==2 ? .432 : .4), null));
        ViewTests.Check(combat.Count == 11 && Math.Abs(combat.Score!.Value - (.8*1050/11 + .2*75)) < 1e-9,
            "combat converts each fight before weighting the lowest two of eleven");
        static double Single(double ai) =>
            RunRating.Combat(new[] { Fight(1) }, f => (Replay(f, ai:ai), null)).Score!.Value;
        ViewTests.Check(RunRating.CombatBaseline == 100 && Single(.4) == 100 &&
            Single(.398) == 100 && Single(.402) == 100, "AI baseline and both tolerance boundaries");
        ViewTests.Check(Math.Abs(Single(.368) - 150) < 1e-9 && Math.Abs(Single(.432) - 50) < 1e-9 &&
            Math.Abs(Single(.338) - 175) < 1e-9 && Math.Abs(Single(.462) - 25) < 1e-9,
            "advantages mirror deficits around 100 after tolerance");
        var ahead = RunRating.Combat(fights.Take(10), f => (Replay(f, ai:f==2 ? .368 : .4), null));
        ViewTests.Check(Math.Abs(ahead.Score!.Value - 104) < 1e-9,
            "one win and nine ties can take the whole run above the AI baseline");
        var allAhead = RunRating.Combat(fights, f => (Replay(f, ai:f==2 ? .368 : .338), null));
        ViewTests.Check(Math.Abs(allAhead.Score!.Value - (.8*1900/11 + .2*162.5)) < 1e-9,
            "lowest two are the smallest advantages when every fight beats AI");
        var death = Fight(8, 0, 0);
        var lost = RunRating.Combat(new[] { death }, f => (Replay(f, 0, 0, hp:0, aiHp:0), null));
        ViewTests.Check(lost.Score == null && lost.Coverage("场").Contains("均阵亡"), "both lost is excluded");
        ViewTests.Check(RunRating.Combat(new[] { death }, f => (Replay(f, 0, .032, hp:0), null)).Score == 50,
            "death with surviving AI counts");
        ViewTests.Check(RunRating.Combat(new[] { Fight(49,.999) }, f => (Replay(f, 1, 1, victory:true), null)).Score == 100,
            "verified final victory overrides legacy reward estimate");
        var soloWin = RunRating.Combat(new[] { Fight(49,.999) }, f => (Replay(f, 1, 0, victory:true, aiHp:0), null));
        ViewTests.Check(soloWin.Score is > 199.9 and < 200, "verified victory over a dead AI approaches 200");
        var missing = RunRating.Combat(fights, f => f switch {
            1 => (Replay(f, start:2), null), 2 => (Replay(f, .5), null), 3 => (Replay(2), null),
            4 => (default, "重放未核实"), 5 => (Replay(f, ai:1.2), null), _ => default
        });
        ViewTests.Check(missing.Score == null && missing.Total == 11 && missing.Pending == 6,
            "late, mismatched, failed or unverified takeover cannot inflate scores");

        static bool Near(double? a, double b) => a.HasValue && Math.Abs(a.Value - b) < 1e-9;
        static Position Step(string kind, int floor, double p, string id="") =>
            new() { Kind=kind, Floor=floor, Pwin=p, Id=id, Session="s", Model="m" };
        static Position Travel(int floor, double before, double reveal) {
            var map=Step("MAP",floor,before,"map"+floor);
            map.Verb="TRAVEL"; map.ActionAfterPwin=reveal;
            return map;
        }
        var map=Travel(7,.70,.51);
        var open=Step("COMBAT",8,.51,"start");
        var r=new Report {Decisions=[map,open], Points=[death]};
        death.ReviewSource=open.Id; death.Session=open.Session; death.ReviewBefore=open.Pwin;
        var result=Replay(8,0,0,hp:0,aiHp:0);
        RunRating Luck() => RunRating.Luck(r, _ => (result,null));
        ViewTests.Check(Near(Luck().Score,50-20/Math.Sqrt(4+.84*.84)),
            "confirmed double death counts for luck with loss capped at five points");
        var win=Fight(8);
        win.ReviewSource=open.Id; win.Session=open.Session; win.ReviewBefore=open.Pwin;
        r.Points=[win];
        result=Replay(8,ai:.49);
        var route=Step("MAP",7,.5);
        route.ReviewKind="route"; route.ReviewSource=map.Id;
        r.Points.Add(route);
        map.RouteOptions=[new Choice {Win=.7},new Choice {Played=true,Win=.5}];
        ViewTests.Check(Near(Luck().Score,50+4*.52/Math.Sqrt(5)),
            "battle luck starts at the chosen exit and ends at AI post-combat, excluding the player's fight");
        map.RouteOptions[0].Played=true;
        ViewTests.Check(Luck().Score==null,"ambiguous route rejected");
        map.RouteOptions[0].Played=false;
        route.Pwin=.52;
        ViewTests.Check(Luck().Score==null,"route point must agree with selected exit");
        route.Pwin=.5;
        open.CombatAttempt="wrong";
        ViewTests.Check(Luck().Score==null,"entry attempt mismatched");
        open.CombatAttempt="verified";
        result=Replay(8, start:2);
        ViewTests.Check(Luck().Score==null && Luck().Pending==0,"partial takeover cannot affect luck");
        result=default;
        ViewTests.Check(Luck().Score==null && Luck().Pending==1 && Luck().Total==1,
            "no AI outcome leaves luck pending without substituting player score or neutral");
        result=Replay(8,ai:.49);
        win.ReviewBefore=.62;
        ViewTests.Check(Luck().Score==null, "mismatched start frame cannot affect luck");
        var eventMap=Travel(1,.25,.26);
        var evt=Step("EVENT",2,.26);
        var shop=Step("CHOICE",3,.55); shop.ScreenKind="SHOP";
        var reward=Step("REWARD",4,.5);
        reward.Verb="CHOOSE_OPTION"; reward.ActionAfterPwin=.544;
        var offer=Step("CARDREWARD",4,.544);
        offer.CardOptions=[new Choice{Label="a"},new Choice{Label="b"}];
        var relic=new Position{Observation="relic_counter"};
        var ancient=Step("EVENT",5,.1); ancient.Ancient=true;
        r=new Report {Decisions=[eventMap,relic,evt,Travel(2,.5,.55),shop,reward,offer,reward,offer,Travel(4,.5,.1),ancient]};
        var combined=RunRating.Luck(r, _=>throw new Exception("noncombat luck must not request replays"));
        ViewTests.Check(combined.Count==3 && combined.Total==3 &&
            Near(combined.Score,50+4*(.55-.30+1)/Math.Sqrt(4+.75*.75+2)) &&
            Near(combined.LuckParts.Sum(x=>x.Points),combined.Score!.Value-50),
            "event, shop and first card offer use weighted baselines and ignore relic observations, ancient and reopen");
        offer.CardOptions.Reverse();
        var changed=Step("CARDREWARD",4,.544);
        changed.CardOptions=[new Choice{Label="a"},new Choice{Label="b"}];
        r.Decisions=[reward,offer,reward,changed];
        ViewTests.Check(Luck().Count==2, "changed ordered offer is a new reveal");
        r.Decisions=[evt,offer,reward,offer];
        ViewTests.Check(Luck().Total==1 && Luck().Count==0, "a reopened offer cannot replace a missing initial reveal");
        r.Decisions=[offer,reward,offer];
        ViewTests.Check(Luck().Total==1 && Luck().Count==0, "a recording starting inside an offer cannot count its reopening");
        r.Decisions=[reward,offer];
        offer.CardOptions=null;
        ViewTests.Check(Luck().Total==1 && Luck().Count==0, "missing card identities cannot be used to infer a new offer");
        r.Decisions=[eventMap,evt];
        eventMap.Session="other";
        ViewTests.Check(Luck().Score==null, "cross-session reveal rejected");
        eventMap.Session="s"; evt.Model="other";
        ViewTests.Check(Luck().Score==null, "cross-model reveal rejected");
        evt.Model="m"; eventMap.ActionAfterPwin=.27;
        ViewTests.Check(Luck().Score==null, "unlinked estimates rejected");
        foreach(double after in new[] {0.0,1.0}) {
            r.Decisions=Enumerable.Range(0,40).SelectMany(i=>new[]{Travel(i,.5,after),Step("EVENT",i+1,after)}).ToList();
            ViewTests.Check(Luck().Score==100*after, "luck stays inside the score ring at "+after);
        }

        var chosenRoute = ChoiceAt(.6, .4);
        chosenRoute.ChoiceResults[0].Ai = false;
        chosenRoute.ChoiceResults[1].Ai = true;
        var comebackRun = new Report { Result="通关", Points=[chosenRoute, new Position { Pwin=.5 }] };
        var player = RunRating.Decisions(comebackRun);
        var ai = RunRating.Decisions(comebackRun, aiFirst:true);
        var tied = RunRating.Combat(fights, f => (Replay(f, ai:.4), null));
        r.Decisions = [Travel(1,1,.8),Step("EVENT",2,.8),Travel(2,1,.8),Step("EVENT",3,.8)];
        var threshold = Luck();
        ViewTests.Check(threshold.Score==30 && RunRating.Earned(comebackRun,player,player,tied,threshold)==RunAchievements.None,
            "ties, exactly 30 luck, exactly 50 percent and unplayed alternatives give no award");
        ViewTests.Check(RunRating.Earned(comebackRun,player,ai,tied,threshold)==RunAchievements.Decisions,
            "winning a decision comparison uses the AI first choice");
        ViewTests.Check(RunRating.Earned(comebackRun,player,empty,ahead,empty)==RunAchievements.Combat,
            "combat above 100 earns its own award even without comparable decision or luck scores");
        comebackRun.Points.Add(new Position { Pwin=.4999 });
        r.Decisions.AddRange([Travel(3,1,.8),Step("EVENT",4,.8)]);
        var unlucky = Luck();
        ViewTests.Check(unlucky.Score<30 && RunRating.Earned(comebackRun,player,ai,ahead,unlucky)==
            (RunAchievements.Decisions | RunAchievements.Combat | RunAchievements.BadLuck | RunAchievements.Comeback),
            "all four achievements can coexist");
        foreach (string resultText in new[]{"未通关","弃局",""}) {
            var notWon = new Report { Result=resultText, Points=comebackRun.Points };
            ViewTests.Check(RunRating.Earned(notWon,ai,player,combat,unlucky)==RunAchievements.BadLuck,
                "only a confirmed win qualifies for a comeback: "+resultText);
        }
        var noData = new Report { Result="通关", Points=[new(), new() { Pwin=-.1 }], Decisions=[death] };
        ViewTests.Check(RunRating.Earned(noData,empty,empty,empty,empty)==RunAchievements.None,
            "missing scores, invalid estimates and unrelated frames cannot earn achievements");
        var partial = ChoiceAt(.4,.6);
        partial.ChoiceResults[0].TargetCount=1;
        var waiting = Rate(best,partial);
        var fighting = RunRating.Combat(fights, f => f==1 ? (Replay(f),null) : default);
        r.Decisions.AddRange([Travel(7,.70,.51),open]);
        r.Points=[death];
        var rolling = RunRating.Luck(r, _=>default);
        ViewTests.Check(waiting.Score>ai.Score && fighting.Score>100 && rolling.Score<30 && rolling.Pending==1 &&
            RunRating.Earned(comebackRun,waiting,ai,fighting,rolling)==RunAchievements.Comeback,
            "provisional scores wait independently while a confirmed comeback remains visible");
        ViewTests.Check(RunRating.Earned(comebackRun,player,Rate(loss,partial),tied,threshold)==RunAchievements.Comeback,
            "a provisional AI score cannot award a decision win");
    }

    static void CheckOutcomeLuck() {
        static Position Frame(int index, string kind, double p) => new() {
            Id="s:"+index, Session="s", Continuity="s", Serial=index, Floor=1, Model="m", Kind=kind, Pwin=p
        };
        var start=Frame(1,"EVENT",.8740637302398682);
        var menu=Frame(2,"CARDSELECT",.9104227423667908);
        var end=Frame(3,"EVENT",.8901705145835876);
        start.Ancient=true; start.Verb="CHOOSE_OPTION"; start.ChoiceStatus="completed"; start.ChoiceResult=end.Id;
        menu.Verb="SELECT_CARD"; menu.Top=[new(){Played=true},new()];
        var point=Frame(3,"EVENT",end.Pwin!.Value);
        point.ReviewKind="choice"; point.ReviewCategory="ancient"; point.ReviewBefore=start.Pwin;
        point.ReviewSource=start.Id; point.Comparison="uncertain";
        var pick=new Choice {Label="沉重石板", Played=true, Win=.865066658705473, ReplaySamples=32};
        point.ChoiceResults=[new(){Ai=true,Win=.8816854357719421,ReplaySamples=32},pick];
        var r=new Report{Points=[point], Decisions=[start,menu,end]};
        RunRating Luck() => RunRating.Luck(r,_=>throw new Exception("unnecessary combat lookup"));
        bool Match(double expected,double delta) {
            var value=Luck();
            double w=4*expected*(1-expected);
            double contribution=4*delta/Math.Sqrt(4+w*w);
            var part=value.LuckParts.Single(t=>t.Name=="随机结果");
            return value.Count==1 && value.Total==1 && part.Count==1 &&
                Math.Abs(contribution-part.Points)<1e-9 && Math.Abs(value.Score!.Value-50-contribution)<1e-9;
        }
        ViewTests.Check(Match(.865066658705473,2.51038558781146) && point.ChoiceLoss==null,
            "ancient reward uses the played mean even if ranking is uncertain, without inventing a decision loss");
        menu.Top.Reverse();
        ViewTests.Check(Luck().Count==0 && Luck().Score==null,"different follow-up cannot become random luck");
        menu.Top.Clear();
        ViewTests.Check(Luck().Score==null,"unverified continuation is not assumed to match");
        menu.Top=[new(){Played=true}]; menu.Kind="CARDREWARD";
        ViewTests.Check(Luck().Score==null,"outer reward cannot duplicate a separately revealed card offer");
        menu.Kind="BUNDLE"; menu.ChoiceStatus="completed";
        ViewTests.Check(Luck().Score==null,"nested decision excluded from parent settlement");
        r.Decisions=[start,end];
        point.Comparison="stable"; start.Ancient=false; point.ReviewCategory="event";
        pick.Win=.5; end.Pwin=point.Pwin=.95;
        ViewTests.Check(Match(.5,5),"positive settlement capped before scaling");
        end.Pwin=point.Pwin=.3;
        ViewTests.Check(Match(.5,-5),"negative settlement capped before scaling");
        end.Pwin=point.Pwin=.5;
        ViewTests.Check(Luck().Count==0 && Luck().Total==0 && Luck().Score==null,
            "deterministic choices do not add a neutral sample");
        end.Pwin=point.Pwin=.49;
        var map=new Position{Kind="MAP",Verb="TRAVEL",Session="s",Model="m",Pwin=start.Pwin,ActionAfterPwin=start.Pwin};
        r.Decisions.Insert(0,map);
        var both=Luck();
        ViewTests.Check(both.Count==2 && both.LuckParts.Single(t=>t.Name=="事件").Count==1 &&
            both.LuckParts.Single(t=>t.Name=="随机结果").Count==1, "event entry and its random settlement are distinct");
        r.Decisions.RemoveAt(0);
        r.Points.Add(point);
        ViewTests.Check(Luck().Count==0, "ambiguous duplicate source cannot score twice");
        r.Points.RemoveAt(1);
        point.ReplayStatus="重放失败";
        ViewTests.Check(Luck().Score==null,"failed replay rejected even with a displayed estimate");
        point.ReplayStatus=""; pick.ReplaySamples=1;
        ViewTests.Check(Luck().Score==null,"a single observed result is not a simulated mean");
        pick.ReplaySamples=32; point.ChoiceResults[0].Played=true;
        ViewTests.Check(Luck().Score==null,"ambiguous actual option rejected");
        point.ChoiceResults[0].Played=false; end.Model="other";
        ViewTests.Check(Luck().Score==null,"cross-model settlement rejected");
        end.Model="m"; end.Session="another";
        ViewTests.Check(Luck().Score==null,"cross-session settlement rejected");
        end.Session="s"; end.RoomReloaded=true;
        ViewTests.Check(Luck().Score==null,"reload cannot supply a random result");
        end.RoomReloaded=false; start.RoomReloaded=true;
        ViewTests.Check(Match(.5,-1),"a fully recorded choice after re-entering a room remains eligible");
        start.RoomReloaded=false; start.ChoiceResult="missing";
        ViewTests.Check(Luck().Score==null,"unmatched settlement rejected");
        start.ChoiceResult=end.Id; menu.Kind="CARDSELECT"; menu.ChoiceStatus=null;
        menu.Observation="relic_counter";
        r.Decisions=[start,menu,end];
        ViewTests.Check(Match(.5,-1),"a relic observation between choice and result is not an extra action");
        menu.Observation=null;
        r.Decisions=[start,end,end];
        ViewTests.Check(Luck().Score==null,"two frames with the same result id cannot identify one settlement");
        r.Decisions=[start,menu,end];
        menu.Top=[new(),new(){Played=true}];
        pick.TargetCount=3;
        pick.Targets=[new(){Played=true,Win=.48,ReplaySamples=32},new(){Ai=true,Win=.5,ReplaySamples=32}];
        ViewTests.Check(Match(.48,1),"transform uses actual target even when it differs from the AI and others are pending");
        var confirm=Frame(3,"CARDSELECT",.48);
        confirm.Verb="CONFIRM_SELECTION"; end.Serial=point.Serial=4;
        confirm.Id="s:confirm"; r.Decisions.Insert(2,confirm);
        ViewTests.Check(Match(.48,1),"forced target confirmation does not add a second choice");
        pick.Conditional=true; pick.Targets[1].Win=.53;
        ViewTests.Check(Match(.5,4),"conditional menu credits the AI-policy branch and the actual pick residual once");
        pick.Targets[1].Win=.57; end.Pwin=point.Pwin=.44;
        ViewTests.Check(Match(.5,3),"opposite conditional residuals cancel before applying the cap");
        pick.Targets[0].Win=null;
        ViewTests.Check(Luck().Score==null,"missing actual target estimate cannot fall back to parent");
    }

    static void CheckCampfireRatings() {
        static Report Camp() {
            var report = JsonSerializer.Deserialize<Report>("""
                {"decisions":[
                  {"id":"r1","serial":1,"decision_verb":"CHOOSE_OPTION","choice_status":"completed","choice_result":"r2"},
                  {"id":"r2","serial":2,"decision_verb":"CHOOSE_OPTION","choice_status":"completed","choice_result":"r5"},
                  {"id":"r5","serial":5,"decision_verb":"PROCEED"}],
                 "points":[
                  {"review_source":"r1","serial":2,"choice_results":[
                    {"played":true,"win":0.368,"replay_samples":4},
                    {"ai":true,"win":0.4,"replay_samples":4}]},
                  {"review_source":"r2","serial":5,"choice_results":[
                    {"played":true,"ai":true,"win":0.6,"replay_samples":4,
                     "target_count":2,"target_comparison":"stable","target_loss":0.032,"targets":[
                      {"played":true,"win":0.568,"replay_samples":4},{"ai":true,"win":0.6,"replay_samples":4}]},
                    {"win":0.8,"replay_samples":4}]}]}
                """, new JsonSerializerOptions { PropertyNameCaseInsensitive=true })!;
            foreach(var row in report.Decisions.Concat(report.Points)) {
                row.Kind="REST"; row.Floor=39; row.Session="s"; row.Continuity="c";
            }
            foreach(var p in report.Points) {
                p.ReviewKind="choice"; p.ReviewCategory="rest"; p.ReviewBefore=.45; p.Pwin=.55; p.Comparison="stable";
            }
            return report;
        }
        static bool Near(double? score, double expected) => score.HasValue && Math.Abs(score.Value-expected)<1e-9;
        var r = Camp();
        var rated = RunRating.Decisions(r);
        var ai = RunRating.Decisions(r, aiFirst:true);
        ViewTests.Check(rated.Total==2 && rated.Count==1 && Near(rated.Score,50) && rated.Coverage("次").Contains("顺序不计分"),
            "linked actions exclude order from both the loss and the denominator");
        ViewTests.Check(ai.Count==1 && Near(ai.Score,100) && Near(r.Points[1].ChoiceLoss,.232),
            "same campfire rule for AI, original review keeps both losses");
        r.Points[0].ChoiceResults[1].TargetCount=3;
        ViewTests.Check(RunRating.Decisions(r).Pending==0 && Near(RunRating.Decisions(r).Score,50),
            "unplayed campfire target does not trigger a rating expansion");
        var pick = r.Points[1].PlayedOperation!;
        pick.TargetCount=3;
        ViewTests.Check(RunRating.Decisions(r).Pending==1 && RunRating.Decisions(r).Score==null,
            "played campfire target still waits for all candidate cards");
        pick.TargetCount=2;
        pick.Targets[0].Win=.598; pick.TargetLoss=.002;
        ViewTests.Check(RunRating.Decisions(r).Score==null && RunRating.Decisions(r,aiFirst:true).Count==0,
            "large outer spread cannot make a negligible target spread count");
        pick.Targets[0].Win=.568; pick.TargetLoss=.032; pick.TargetComparison="uncertain";
        ViewTests.Check(RunRating.Decisions(r).Score==null, "uncertain target cannot fall back to the operation loss");
        pick.TargetComparison="stable"; pick.TargetLoss=.02;
        ViewTests.Check(RunRating.Decisions(r).Score==null, "unverified target loss is not scored");
        pick.TargetComparison="conservative";
        ViewTests.Check(Near(RunRating.Decisions(r).Score,100*Math.Pow(2,-.6)) && RunRating.Decisions(r,aiFirst:true).Count==0,
            "conservative loss belongs only to the verified card");
        r = Camp();
        r.Points[1].ChoiceResults[0].Ai=false;
        r.Points[1].ChoiceResults[1].Ai=true;
        ViewTests.Check(RunRating.Decisions(r,aiFirst:true).Count==0 && Near(RunRating.Decisions(r).Score,50),
            "AI choosing a different action cannot inherit a hypothetical target");
        r = Camp();
        r.Decisions[2].Verb="CHOOSE_OPTION"; r.Decisions[2].ChoiceStatus="completed"; r.Decisions[2].ChoiceResult="r6";
        r.Decisions.Add(new Position {Id="r6",Kind="REST",Session="s",Continuity="c",Serial=6,Floor=39,Verb="PROCEED"});
        var last = Camp().Points[0]; last.ReviewSource="r5"; last.Serial=6;
        r.Points.Add(last);
        ViewTests.Check(RunRating.Decisions(r).Count==1 && Near(RunRating.Decisions(r).Score,50),
            "three consecutive actions still score one real target");
        r = Camp();
        r.Points.RemoveAt(1);
        ViewTests.Check(Near(RunRating.Decisions(r).Score,50) && Near(RunRating.Decisions(r,aiFirst:true).Score,100),
            "single recorded campfire choice keeps its operation loss");
        static bool Separate(Action<Report> change) {
            var report = Camp();
            change(report);
            return RunRating.Decisions(report).Count==2;
        }
        ViewTests.Check(Separate(q=>q.Decisions[1].ChoiceStatus="cancelled") && Separate(q=>q.Decisions[1].ChoiceStatus="incomplete")
            && Separate(q=>q.Decisions[1].Verb="PROCEED"), "preview, incomplete step and exit do not prove multiple campfire actions");
        ViewTests.Check(Separate(q=>q.Decisions[1].RoomReloaded=true) && Separate(q=>q.Decisions[1].Session="other")
            && Separate(q=>q.Decisions[1].Continuity="other") && Separate(q=>q.Decisions[1].Floor++),
            "no joining across reloads, sessions, paths or floors");
        ViewTests.Check(Separate(q=>q.Decisions[0].ChoiceResult=null) && Separate(q=>q.Decisions.Add(q.Decisions[1]))
            && Separate(q=>q.Points[0].Serial=5) && Separate(q=>q.Points[1].ReviewCategory="shop"),
            "missing, duplicate, mismatched or non-campfire evidence keeps the prior rule");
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
        var lethal = ChoicePoint("实选", .1267, .126, 0);
        lethal.Pwin = .1657;
        var alt = lethal.ChoiceResults[1];
        ViewTests.Check(ComparisonRows(lethal).Last().Label == "备选", "model zero is not a death");
        alt.DeathSamples = 4;
        ViewTests.Check(ComparisonRows(lethal).Last() is {Label:"备选（死亡）", Win:0, Delta:"-12.60"} &&
            ComparisonRows(lethal).First().Peak && lethal.ChoiceLoss == 0, "death is a comparable outcome");
        alt.DeathSamples = 2;
        alt.Win = .06;
        ViewTests.Check(ComparisonRows(lethal).Last().Label == "备选（2/4 次死亡）",
            "partial deaths keep the mean");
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
        ViewTests.Check(new DetailTests().ReviewDetails(shopExit).Contains("本次购物金币  514 → 225"),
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
        # Keep all file-backed checks under the temporary harness directory.
        isolated = harness.replace("System.Environment.GetFolderPath(\n                System.Environment.SpecialFolder.LocalApplicationData)",
                                   "System.Environment.GetCommandLineArgs()[1]")
        (root / "Program.cs").write_text(isolated, encoding="utf-8")
        diagnostics = (ROOT / "source/ReviewDiagnostics.cs").read_text(encoding="utf-8")
        (root / "ReviewDiagnostics.cs").write_text(diagnostics.replace("namespace SpireReviewInGame;", ""), encoding="utf-8")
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
assert os.environ["SPIRE_REVIEW_PRIORITY"] == "normal"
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
