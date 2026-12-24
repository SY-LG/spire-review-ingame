using Godot;
using System;
using System.Collections.Generic;
using System.Linq;
using System.IO;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

namespace SpireReviewInGame;

internal sealed partial class ReviewView
{
    private static readonly string ReviewHome = Path.Combine(
        System.Environment.GetFolderPath(System.Environment.SpecialFolder.LocalApplicationData),"SpireReview");
    private static string ParallelBattlePath => Path.Combine(ReviewHome,"parallel-battles.enabled");
    private bool _paused, _queueDirty, _cacheScanned;
    // Only battles opened in this report are queued for an independent comparison.
    private readonly List<int> _diffRequested = new();
    private string? _queueRun;
    private int[] _jobs = Array.Empty<int>();
    private CancellationTokenSource? _scanCancel;
    private sealed record RecordedFight(string Attempt, string Session)
    {
        public int? Hp;
        public List<string> PotionIds { get; } = new();
    }
    private Task<Dictionary<int,RecordedFight>>? _scan;
    private Dictionary<int,RecordedFight>? _recorded;
    private string _scanError = "";
    private ulong _statusAt;
    private Label _autoInfo = null!;
    private Button _pause = null!;

    private void SetBattleParallel(bool on)
    {
        _combatPanel.Parallel=on;
        _dirty=_queueDirty=true;
        try {
            Directory.CreateDirectory(ReviewHome);
            if(on) File.WriteAllText(ParallelBattlePath,"on");
            else File.Delete(ParallelBattlePath);
        } catch(Exception ex) {
            _notes.Text="战斗复盘加速设置仅本次生效，无法保存："+ex.Message;
            _notes.Visible=true;
        }
    }

    // Older reports may lack counters even when combat-actions.jsonl is available.
    private bool MissingLegacyCombat(int floor) => _report?.Legacy == true &&
        (_queueRun != _reviewedRun || _recorded == null ? _report.CacheFormat == 12 : !_recorded.ContainsKey(floor));

    // Only pair an explicit end with the same final attempt. Missing HP stays unknown.
    // The bridge independently verifies the baseline and validates persistent cache.
    private static Dictionary<int,RecordedFight> RecordedFloors(string path,CancellationToken token)
    {
        using var run = JsonDocument.Parse(File.ReadAllText(path));
        var seed=Field(run.RootElement,"seed").ToString();
        var start=Field(run.RootElement,"start_time").ToString();
        var found=new Dictionary<int,RecordedFight>();
        var log=Path.Combine(ReviewHome,"combat-actions.jsonl");
        if(!File.Exists(log)) return found;
        using var stream=new FileStream(log,FileMode.Open,System.IO.FileAccess.Read,FileShare.ReadWrite|FileShare.Delete);
        using var reader=new StreamReader(stream);
        while(reader.ReadLine() is {} line){
            token.ThrowIfCancellationRequested();
            if(!line.Contains("combat_begin",StringComparison.Ordinal) && !line.Contains("combat_end",StringComparison.Ordinal)
                && !line.Contains("use_potion",StringComparison.Ordinal))continue;
            try {
                using var doc=JsonDocument.Parse(line);
                var x=doc.RootElement;
                string kind=Field(x,"type").ToString(), attempt=Field(x,"attempt").ToString();
                if(attempt.Length==0 || Num(x,"floor") is not int floor) continue;
                var when=Field(x,"start").ToString();
                if(seed.Length>0 && Field(x,"seed").ToString()!=seed)continue;
                if(start.Length>0 && when.Length>0 && when!="0" && when!=start)continue;
                if(kind=="combat_begin"){
                    found[floor]=new RecordedFight(attempt,Field(x,"session").ToString());
                }else if(found.TryGetValue(floor,out var fight) && fight.Attempt==attempt){
                    if(kind=="combat_end") fight.Hp=Num(x,"hp");
                    else if(kind=="action" && Field(x,"verb").ToString()=="use_potion"
                        && Field(Field(x,"data"),"potionId") is { ValueKind: JsonValueKind.String } id
                        && !string.IsNullOrWhiteSpace(id.GetString()))
                        fight.PotionIds.Add(id.GetString()!);
                }
            } catch(JsonException) { continue; }
        }
        return found;
    }
    // A queued use can occur between Advisor observations. Resolve game titles on the UI thread.
    private IEnumerable<string>? ActualPotions(Position p)
    {
        var listed=p.Battle?.PotionsUsed;
        var fight=_queueRun==_reviewedRun ? _recorded?.GetValueOrDefault(p.Floor) : null;
        if(fight?.Hp is not int hp || p.Battle?.Actual!=hp || fight.Session.Length==0
            || fight.Session!=p.Session || fight.PotionIds.Count<=(listed?.Count??0))return listed;
        return fight.PotionIds.Select(id=>CombatReviewPanel.ResolvePotionName(id,id)).ToArray();
    }

    private static Position[] Battles(Report r) =>
        r.Points.Where(p=>p.ReviewKind=="fight" || p.Battle!=null)
            .Concat(r.Decisions.Where(p=>p.Combat)).Where(p=>p.Floor>0)
            .GroupBy(p=>p.Floor).OrderBy(g=>g.Key).Select(g=>g.First()).ToArray();

    private void MountQueue(HBoxContainer header)
    {
        _autoInfo=TextCell(header,"",15,AiPurple,260,true);
        _pause=Pick(header,"暂停",()=>{
            _paused=!_paused;
            if(_paused) _combatPanel.StopAutomatic();
            _dirty=_queueDirty=true;
        });
        _autoInfo.Hide();_pause.Hide();
        header.MoveChild(_autoInfo,1);header.MoveChild(_pause,2);
    }

    private void TickReplayQueue(bool pauseOnReturn = false)
    {
        string? path=_overlay.Visible && _report!=null ? _reviewedRun : null;
        if(_queueRun!=path){
            _combatPanel.DropOtherRun(path);
            _scanCancel?.Cancel(); _scanCancel?.Dispose(); _scanCancel=null;
            _scan=null; _recorded=null; _scanError="";
            _diffRequested.Clear();
            _queueRun=path; _paused=_cacheScanned=false; _jobs=Array.Empty<int>();
            _queueDirty=_dirty=true;
            if (path != null && _report?.Legacy == false && !pauseOnReturn)
                foreach (var key in _resultsAB.Keys.Where(k => k.path == path && k.start is 0 or 1).ToArray())
                    _resultsAB.Remove(key);
            if(path!=null)
                foreach(var k in _errorsAB.Keys.Where(k=>k.path==path && k.start is 0 or 1).ToArray())
                    _errorsAB.Remove(k);
        }
        if(path==null){
            _autoInfo.Hide();_pause.Hide();return;
        }
        if(pauseOnReturn){
            _paused=true;
            _combatPanel.StopAutomatic();
            _queueDirty=_dirty=true;
        }
        if(InLab && _run==path && _floor>0 && !_diffRequested.Contains(_floor)){
            _diffRequested.Add(_floor);
            _queueDirty=_dirty=true;
        }
        // Progress and counts do not need a redraw on every game frame.
        ulong now=Time.GetTicksMsec();
        if(!_queueDirty && _scan is {IsCompleted:true} && _recorded!=null &&
           now<_statusAt && (!_combatPanel.Busy || _combatPanel.Automatic))return;
        _statusAt=now+150;
        if(_queueDirty){
            _jobs=Battles(_report!).Select(f=>f.Floor).ToArray();
            _queueDirty=false;
        }
        if(_jobs.Length==0){_autoInfo.Hide();_pause.Hide();return;}
        _autoInfo.Visible=true;
        if(_recorded==null && _scanError.Length==0){
            if(_scan==null){
                _scanCancel=new CancellationTokenSource();
                var token=_scanCancel.Token;
                _scan=Task.Run(()=>RecordedFloors(path,token),token);
            }
            if(!_scan.IsCompleted){_autoInfo.Text="检查战斗录制…";_pause.Hide();return;}
            try { _recorded=_scan.GetAwaiter().GetResult(); }
            catch(Exception e){ _scanError="无法读取战斗录制："+e.Message; }
            _dirty=true;
        }
        bool legacy = _report!.Legacy;
        if (!legacy && !_cacheScanned && !_paused && !_combatPanel.Busy && _recorded is { Count: > 0 })
        {
            _cacheScanned = true;
            _combatPanel.ReadCaches(path, _jobs.Where(_recorded.ContainsKey).ToArray());
        }
        int focus = InLab && _run == path ? _floor : 0;
        var replay = QueueStatus(path, _jobs, 1, legacy ? 0 : focus);
        var diff = QueueStatus(path, _diffRequested, 0, focus);
        if (!legacy && !_paused && _cacheScanned && _combatPanel.CanSchedule)
            DispatchBattles(path, focus);
        // Only the legacy analyzer waits for the report and all automatic replays.
        bool analyzing = _reportTask!=null || _pendingAnalysis!=null || _readTask!=null || _listTask!=null;
        if (legacy && (analyzing || replay.Next > 0) && _combatPanel.AutomaticDiff)
            _combatPanel.StopAutomatic();
        // Keep the active job. At the next free slot, prefer the visible fight,
        // then requested comparisons over background replays. Either can run first.
        bool focusedReplay = focus > 0 && replay.Next == focus && diff.Next != focus;
        bool preferDiff = !legacy && diff.Next > 0 && !focusedReplay;
        bool comparing = _combatPanel.AutomaticDiff || (!_combatPanel.AutomaticReplay &&
            (preferDiff || replay.Next == 0 && diff.Total > 0));
        var pending = comparing ? diff : replay;
        bool waiting = legacy && comparing && analyzing;
        if(legacy && pending.Next>0 && !_paused && !waiting && !_combatPanel.Busy){
            _combatPanel.Request(path, pending.Next, comparing ? 0 : 1, automatic:true, legacy:true);
            _dirty=true;
        }
        _pause.Visible=pending.Next>0;
        _pause.Text=_paused?"继续":"暂停";
        string state=_combatPanel.ReadingCaches ? "读取缓存中" : pending.Next!=0 ? _paused?"已暂停":_combatPanel.ManualBusy?"手动优先":
            waiting?"等待整局分析":$"第 {pending.Next} 层" :
            pending.Failed+pending.Missing>0 ? $"{pending.Failed+pending.Missing} 场无结果" : "完成";
        _autoInfo.Text=$"{(comparing?"AI 分歧":AiTakeover)}  {pending.Done}/{pending.Total}   ·   {state}";
        _autoInfo.TooltipText=_scanError.Length>0?_scanError:
            $"成功 {pending.Done} 场，失败 {pending.Failed} 场，缺录制 {pending.Missing} 场。"+(_combatPanel.Busy?"\n"+_combatPanel.Progress:"");
        if(!legacy && !_paused && pending.Next>0 && !_combatPanel.ManualBusy){
            if(_combatPanel.LimitReason.Length>0){
                _autoInfo.TooltipText=_autoInfo.Text+"\n"+_autoInfo.TooltipText;
                if(_combatPanel.LimitDetail.Length>0) _autoInfo.TooltipText+="\n"+_combatPanel.LimitDetail;
                _autoInfo.Text=_combatPanel.LimitReason+"，已改为逐场分析";
            } else if(_combatPanel.ParallelProgress is {Length:>0} progress) {
                _autoInfo.Text=progress;
                _autoInfo.TooltipText=$"{AiTakeover} {replay.Done}/{replay.Total} · AI 分歧 {diff.Done}/{diff.Total}\n"+_combatPanel.Progress;
            }
        }
    }

    private void DispatchBattles(string path, int focus)
    {
        if (_recorded == null) return;
        void Offer(int floor, int start)
        {
            var key = (path, floor, start);
            if (!_recorded.ContainsKey(floor) || _resultsAB.ContainsKey(key) || _errorsAB.ContainsKey(key)) return;
            if (_combatPanel.TrySchedule(path, floor, start)) _dirty = true;
        }

        // Each slot takes a different battle. Keep the focus and open-only rules
        // even when the other slot is still processing a previous selection.
        if (focus > 0)
        {
            if (_diffRequested.Contains(focus)) Offer(focus, 0);
            if (_jobs.Contains(focus)) Offer(focus, 1);
        }
        foreach (int floor in _diffRequested)
        {
            if (!_combatPanel.CanSchedule) return;
            if (floor != focus) Offer(floor, 0);
        }
        foreach (int floor in _jobs)
        {
            if (!_combatPanel.CanSchedule) return;
            if (floor != focus) Offer(floor, 1);
        }
    }

    private (int Next,int Done,int Failed,int Missing,int Total) QueueStatus(string path, IReadOnlyList<int> floors, int start, int focus)
    {
        int next=0, done=0, failed=0, missing=0;
        foreach(var floor in floors){
            var key=(path,floor,start);
            if(_errorsAB.ContainsKey(key)) failed++;
            else if(_resultsAB.ContainsKey(key)) done++;
            else if(_recorded==null || !_recorded.ContainsKey(floor)) missing++;
            else if(next==0 || _combatPanel.Running(path,floor,start)
                || (floor==focus && !_combatPanel.Busy)) next=floor;
        }
        return (next,done,failed,missing,floors.Count);
    }

    private enum SortBy { Floor, Win, Gap, Damage }
    private SortBy _order;
    private bool _collapsed, _reveal=true;
    private PanelContainer _overview=null!;
    private VBoxContainer _stack=null!;
    private ScrollContainer? _battleScroll, _detailArea;
    private static readonly string[] Orders={"按楼层","按胜率变化","按与 AI 的战后血量差","按实际掉血"};
    private void OrderByMetric(int i){_order=(SortBy)i;_dirty=_reveal=true;}

    private sealed record Fight(Position Node,string Name,double? Win,double? End,double? Ai,string State,string Reason)
    {
        public int Floor=>Node.Floor;
        public double? Start=>Node.Battle?.StartHp;
        public double? Damage=>Start-End;
        public double? Gap=>End-Ai;
    }
    private Fight Describe(Position p)
    {
        var key=(_run!,p.Floor,1);
        var sim=_resultsAB.GetValueOrDefault(key);
        var record=_queueRun==_run?_recorded?.GetValueOrDefault(p.Floor)?.Hp:null;
        var actual=p.Battle?.Actual??record;
        var end=Num(sim,"playerFinalHp");
        var ai=Num(sim,"modelFinalHp");
        bool failed=_errorsAB.TryGetValue(key,out var reason);
        bool missing=_queueRun==_run && _recorded!=null && !_recorded.ContainsKey(p.Floor);
        string state=reason==CombatReviewPanel.Stopped?"已停止":failed?"重打失败":Valid(sim)?"缺血量":_scanError!=""?"读取失败":missing?"缺录制":
            _combatPanel.Running(_run,p.Floor,1)?"重打中":_paused?"已暂停":"排队中";
        if(failed || !Yes(sim,"ok") || Num(sim,"floor")!=p.Floor || Num(sim,"fromTurn")!=1 || Num(sim,"maxTurns")!=0)
            ai=null;
        if(actual.HasValue && end.HasValue && actual.Value!=end.Value){
            ai=null;state="血量不符";reason="实战血量与重放校验值不一致，未计入血量差。";
        }
        string name=p.Encounter.Length>0?p.Encounter:p.Stage.Length>0?p.Stage:"战斗";
        if(name.StartsWith('与') && name.EndsWith("战斗") && name.Length>3)name=name[1..^2];
        var win=p.ReviewKind=="fight"?p.Change:p.Battle?.ActualWin-p.Battle?.Before;
        return new Fight(p,name,win,actual,ai,state,reason??(_scanError!=""?_scanError:missing?"缺少本场战斗动作录制":""));
    }
    private double? Metric(Fight f)=>_order switch{
        SortBy.Gap=>f.Gap,SortBy.Damage=>-f.Damage,_=>f.Win
    };
    private Fight[] Sorted(Report r)
    {
        var rows=Battles(r).Select(Describe);
        return (_order==SortBy.Floor?rows.OrderBy(f=>f.Floor):
            rows.OrderBy(f=>Metric(f)??double.PositiveInfinity).ThenBy(f=>f.Floor)).ToArray();
    }
    private static string Signed(double? n,string suffix)=>n.HasValue?n.Value.ToString("+0.##;-0.##;0")+suffix:"—";
    private static string WinText(double? win)=>win.HasValue?(win.Value*100).ToString("+0.00;-0.00;0.00"):"—";
    private static Color Tint(double? n)=>n>0?Green:n<0?Red:Muted;
    private string Value(Fight f)=>_order switch{
        SortBy.Gap=>!f.Ai.HasValue?f.State:!f.End.HasValue?"缺实录":Signed(f.Gap," HP"),
        SortBy.Damage=>f.Damage is not {} d?"缺实录":d<0?$"回 {Number(-d)}":$"掉 {Number(d)}",
        _=>f.Win.HasValue?WinText(f.Win):"缺估值"
    };
    private string Detail(Fight f)=>_order switch{
        SortBy.Gap=>$"实战 {Number(f.End)}   AI {Number(f.Ai)}",
        SortBy.Damage=>$"{Number(f.Start)} → {Number(f.End)} HP",
        _=>$"{Percent(f.Node.ReviewBefore)} → {Percent(f.Node.Pwin)}"
    };
    private string MetricName=>_order switch{
        SortBy.Gap=>"实战 − AI",SortBy.Damage=>"净掉血",_=>"胜率变化"
    };
    private string Hint(Fight f)=>
        $"第 {f.Floor} 层  ·  {f.Name}\n预计通关率  {Pc(f.Node.ReviewBefore)} → {Pc(f.Node.Pwin)}  ({WinText(f.Win)} 个百分点)\n"+
        $"实战  {Number(f.Start)} → {Number(f.End)} HP    AI 战后  {(f.Ai.HasValue?Number(f.Ai)+" HP":f.State)}\n"+
        $"实战 − AI  {Signed(f.Gap," HP")}    实战药水  {Join(ActualPotions(f.Node))}"+
        (f.Node.Battle?.Actual==null && f.End.HasValue?"\n战后血量来自同一场战斗的结束记录。":"") +
        (f.Reason.Length>0?"\n"+f.Reason:"");

    private static void ClearChildren(Node parent){
        foreach(var c in parent.GetChildren()){parent.RemoveChild(c);c.QueueFree();}
    }

    private string? ScaleCaption=>_order switch{
        SortBy.Gap=>"战后血量差  ·  实战减 AI",
        SortBy.Damage=>"战前减战后  ·  含回血",
        _=>null
    };

    private void Overview(Fight[] fights,int at)
    {
        int previous=_battleScroll?.ScrollVertical??_savedBattleScroll;
        _savedBattleScroll=previous;
        _battleScroll=null;
        ClearChildren(_stack);
        if(!SideList){_reveal=false;return;}
        if(_pile.HasValue){ InventorySidebar(); _reveal=false;return; }
        var top=Row(_stack,6);
        TextCell(top,"战斗总览",21,Gold);
        TextCell(top,$"{at+1} / {fights.Length}",16,Muted,76,true);
        Menu(_stack,Orders,(int)_order,OrderByMetric,200);
        var head=Row(_stack,6);
        TextCell(head,"  楼层与遭遇",14,Muted);
        TextCell(head,MetricName+"  ",14,Muted,99,true);
        RuleAB(_stack);
        var sc=new ScrollContainer{
            HorizontalScrollMode=ScrollContainer.ScrollMode.Disabled,
            VerticalScrollMode=ScrollContainer.ScrollMode.Auto,
            SizeFlagsHorizontal=Grow,SizeFlagsVertical=Grow,
            CustomMinimumSize=new Vector2(0,90)
        };
        _battleScroll=sc;_stack.AddChild(sc);
        Button? current=null;
        var list=Vertical(sc,4);
        list.SizeFlagsHorizontal=Grow;
        double max=fights.Select(f=>Math.Abs(Metric(f)??0)).DefaultIfEmpty().Max();
        for(int k=0;k<fights.Length;k++){
            var f=fights[k]; bool sel=k==at;
            var b=FightPick(list,f,sel);
            b.CustomMinimumSize=new Vector2(0,Compact?59:69);
            TimelineEntry(b,f,sel,k>0,k+1<fights.Length,max);
            if(sel)current=b;
        }
        bool reveal=_reveal;
        Callable.From(()=>{if(!GodotObject.IsInstanceValid(sc)||!sc.IsInsideTree()||current==null||
            !GodotObject.IsInstanceValid(current)||!current.IsInsideTree())return;
            sc.ScrollVertical=previous;
            if(reveal)sc.EnsureControlVisible(current);
        }).CallDeferred();
        if(ScaleCaption is {} caption){
            RuleAB(_stack);
            TextCell(_stack,caption,14,Muted);
        }
        _reveal=false;
    }
    private Button FightPick(Node into,Fight f,bool selected)
    {
        var b=Pick(into,"",()=>{
            if(_floor!=f.Floor)ResetBattle(f.Floor);
        },selected,tip:Hint(f));
        b.AccessibilityName=$"第 {f.Floor} 层 {f.Name}";
        b.MouseDefaultCursorShape=Control.CursorShape.PointingHand;
        var bg=selected?AmberShade:Inner;
        b.AddThemeStyleboxOverride("normal",Box(bg,selected?Gold:bg,selected?1:0,4));
        return b;
    }
    private void TimelineEntry(Button b,Fight f,bool sel,bool before,bool after,double max)
    {
        var row=Row(b,7);Fill(row);row.OffsetLeft=8;row.OffsetRight=-8;
        var metric=Metric(f);
        var color=Tint(metric);
        var pin=new Control{CustomMinimumSize=new Vector2(31,0)};
        row.AddChild(pin);
        pin.Draw+=()=>{
            var mid=pin.Size/2;
            if(before)pin.DrawLine(new(mid.X,0),new(mid.X,mid.Y-14),Line,2);
            if(after)pin.DrawLine(new(mid.X,mid.Y+14),new(mid.X,pin.Size.Y),Line,2);
            pin.DrawCircle(mid,14,sel?Gold:Slate);
            pin.DrawArc(mid,14,0,Mathf.Tau,48,sel?Mark:Line,1.2f,true);
        };
        var floor=TextCell(pin,f.Floor.ToString(),15,sel?Inner:Ink);
        Fill(floor);floor.HorizontalAlignment=HorizontalAlignment.Center;
        var v=Vertical(row,3);v.SizeFlagsHorizontal=Grow;v.SizeFlagsVertical=Control.SizeFlags.ShrinkCenter;
        TextCell(Row(v,4),f.Name,16,sel?Mark:Ink);
        var bottom=Row(v,3);
        TextCell(bottom,Detail(f),14,Muted);
        TextCell(bottom,Value(f),15,color,74,true);
        var bar=new Control{CustomMinimumSize=new Vector2(0,3)};
        v.AddChild(bar);
        bar.Draw+=()=>{
            float w=bar.Size.X*.5f;
            bar.DrawRect(new Rect2(0,0,w*2,3),Rule);
            if(metric is {} d && max>0){
                float x=(float)(d/max)*w;
                bar.DrawRect(new Rect2(w+Math.Min(0,x),0,Math.Abs(x),3),color);
            }
            bar.DrawRect(new Rect2(w-1,0,2,3),Muted);
        };
        IgnoreMouse(row);
    }
    private static void IgnoreMouse(Control c){
        c.MouseFilter=Control.MouseFilterEnum.Ignore;
        foreach(var n in c.GetChildren().OfType<Control>())IgnoreMouse(n);
    }
    private void BattleHeader(Fight[] fights,int at)
    {
        var f=fights[at];
        var line=Row(_lab,6);
        Pick(line,"←",()=>ResetBattle(fights[at-1].Floor),disabled:at==0,tip:"上一场战斗");
        Pick(line,"→",()=>ResetBattle(fights[at+1].Floor),disabled:at==fights.Length-1,tip:"下一场战斗");
        var title=TextCell(line,$"第 {f.Floor} 层   {f.Name}",21,Mark);
        title.TooltipText=Hint(f);
        BattleSummary(DetailWidth >= 975 ? line : Row(_lab, 6), f);
        ComparisonControls(line);
    }
}
