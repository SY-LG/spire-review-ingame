using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using Godot;

namespace SpireReviewInGame;

// One real hand cursor. Replay key 0 compares independent turns, a positive
// key takes over from that turn to the end of the fight.
internal sealed partial class ReviewView
{
    private enum Lens { Rounds, Hands, Replay }
    private static readonly Color Slate = new("2b303c"), AmberShade = new("373024"), Rule = new("393f4c");
    private const Control.SizeFlags Grow = Control.SizeFlags.ExpandFill;
    private bool InLab => _tab is Tab.Battles;
    private Control _classicPlot = null!, _classicList = null!, _side = null!;
    private ScrollContainer _reportArea = null!;
    private VBoxContainer _lab = null!;
    private Button _sideSwitch = null!;
    private Label? _labStatus, _loadingRun;
    private Label _runTitle = null!;
    private bool Compact => _tree.Root.GetVisibleRect().Size.Y < 800;
    private bool _showSide, _dirty, _leftDown, _rightDown;
    private (bool manual, bool decision, bool takeover) _lastJobs;
    private (bool, bool, bool) VisibleJobs => (_combatPanel.ManualBusy,
        _combatPanel.Running(_run,_floor,0), _combatPanel.Running(_run,_floor,_startChoice));
    private int _floor, _round = 1, _first = 1;
    private string? _run, _handId;
    private readonly Dictionary<(string path,int floor,int start),JsonElement> _resultsAB = new();
    private readonly Dictionary<(string path,int floor,int start),string> _errorsAB = new();
    private Position[] _hands = Array.Empty<Position>();
    private int[] _rounds = Array.Empty<int>();
    private Position? Current => _hands.FirstOrDefault(h => h.Id == _handId);
    private JsonElement Result(int start) => _resultsAB.GetValueOrDefault((_run ?? "",_floor,start));
    private static bool Valid(JsonElement v) => v.ValueKind == JsonValueKind.Object;
    private static JsonElement Field(JsonElement v,string k) => Valid(v) && v.TryGetProperty(k,out var x) ? x : default;
    private static int? Num(JsonElement v,string k) => Field(v,k) is { ValueKind: JsonValueKind.Number } n && n.TryGetInt32(out var i) ? i : null;
    private static bool Yes(JsonElement v,string k) => Field(v,k).ValueKind == JsonValueKind.True;
    private static IEnumerable<JsonElement> Many(JsonElement v,string k) =>
        Field(v,k) is { ValueKind: JsonValueKind.Array } a ? a.EnumerateArray() : Enumerable.Empty<JsonElement>();
    private static JsonElement Turn(JsonElement v,int t) => Many(v,"turns").FirstOrDefault(r => Num(r,"turn")==t);
    private static string Pc(double? n) => n.HasValue ? $"{n*100:0.00}%" : "—";
    private static string Join(IEnumerable<string>? list) => list == null ? "未记录" : list.Any() ? string.Join("、",list) : "无";
    private static string Clean(string s) => System.Text.RegularExpressions.Regex.Replace(
        s.Replace("打出 ", "").Replace(" -> "," → ").Replace("选:","选牌 · "),@" #(\d+)",m=>
            int.TryParse(m.Groups[1].Value,out var num) && num is >0 and <=20 ? char.ConvertFromUtf32(0x245f+num) : m.Value);
    private static string ActionOf(Position h) => h.Chosen.Length>0 ? Clean(h.Chosen) : h.Automatic ? "自动变化" : "操作未匹配";

    private void MountLab(VBoxContainer main, HBoxContainer tabs, Control plot, Control list, Control side, ScrollContainer scroll)
    {
        _classicPlot=plot; _classicList=list; _side=side; _reportArea=scroll;
        _lab=Vertical(main,8);
        _lab.SizeFlagsVertical=Grow;
        _runTitle=TextCell(tabs,"",15,Muted);
        MountOverview(tabs,side);
        _sideSwitch=Pick(tabs,"对局列表",ToggleRunList);
        _combatPanel.Finished += ReceiveCombat;
    }
    private void ReceiveCombat(string run,int floor,int start,JsonElement result,string error)
    {
        var key=(run,floor,start);
        if(run!=_reviewedRun) return;
        if(error.Length!=0) _errorsAB[key]=error;
        else { _errorsAB.Remove(key); _resultsAB[key]=result; }
        _dirty=_queueDirty=true;
    }
    private void SwitchLab(Tab tab,ref string? selection)
    {
        bool next = tab is Tab.Battles;
        bool changed = _run != _reviewedRun;
        if(changed || !next) CloseInventory();
        if(changed) {
            _run=_reviewedRun; _floor=0; _round=_first=_startChoice=1; _handId=null;
            _showSide=_collapsed=false; _expanded=_reveal=true; _order=SortBy.Floor;
        }
        if(!changed && next && !InLab && _points.FirstOrDefault(p=>p.Id==_positionId) is { } pos &&
            (pos.ReviewKind=="fight" || pos.Combat))
        {
            if(pos.Floor!=_floor) ResetBattle(pos.Floor);
        }
        if(InLab && !changed && !next)
            selection=_report?.Points.FirstOrDefault(p=>p.Floor==_floor && p.ReviewKind=="fight")?.Id;
        if(next || InLab) _reportArea.ScrollVertical=0;
        if(next && !InLab)_showSide=false;
        _lab.Visible=next;
        _headline.Visible=_mainStatus.Visible=!next;
        ShowLists(next);
        _classicPlot.Visible=_classicList.Visible=tab==Tab.Curve;
        _previousPoint.Shortcut=tab==Tab.Curve ? ArrowShortcut(Key.Left) : null;
        _nextPoint.Shortcut=tab==Tab.Curve ? ArrowShortcut(Key.Right) : null;
    }
    private void TickLab()
    {
        bool left=Input.IsPhysicalKeyPressed(Key.Left),right=Input.IsPhysicalKeyPressed(Key.Right);
        if(InLab && _overlay.Visible && _activeDialog==null && !RunMenuOpen && _tree.Root.GetViewport().GuiGetFocusOwner() is not OptionButton)
        {
            int dir=left && !_leftDown ? -1 : right && !_rightDown ? 1 : 0;
            if(dir!=0) StepLab(dir);
        }
        _leftDown=left; _rightDown=right;
        if(!InLab || !_overlay.Visible) return;
        if((_lastJobs!=VisibleJobs || _dirty) && !AnyPopup(_lab) && !AnyPopup(_stack) && !Input.IsMouseButtonPressed(MouseButton.Left)) RenderLab();
        if(_report==null && _loadingRun!=null)_loadingRun.Text=_mainStatus.Text;
        if(_combatPanel.ManualBusy && _labStatus!=null) _labStatus.Text=_combatPanel.Progress;
    }
    private static bool AnyPopup(Node n){
        foreach(Node child in n.GetChildren()){
            if(child is OptionButton menu && menu.GetPopup().Visible || AnyPopup(child))return true;
        }
        return false;
    }
    private void ResetBattle(int floor)
    {
        CloseInventory();
        _floor=floor; _reveal=true; _round=1; _handId=null; _first=_startChoice=1; _dirty=_queueDirty=true;
    }
    private void ChooseRound(int t)
    {
        if(_aiStep>=0) CloseInventory();
        _round=t; _handId=_hands.FirstOrDefault(h=>h.Round==t)?.Id; _dirty=true;
    }
    private void ChooseHand(Position h)
    {
        if(_aiStep>=0) CloseInventory();
        _handId=h.Id; _round=Math.Max(1,h.Round); _dirty=true;
    }
    private void StepLab(int dir)
    {
        if (ViewingModel)
        {
            if (AdjacentModelStep(dir) is { } next)
            {
                _round = next.Round;
                OpenPile(_pile ?? Pile.Draw, next.Index, _pileLens);
            }
            return;
        }
        var idx=HandStep(dir);
        if(idx>=0 && idx<_hands.Length) ChooseHand(_hands[idx]);
    }
    private void RequestLab(int start)
    {
        if(_combatPanel.ManualBusy || string.IsNullOrEmpty(_run)) return;
        _errorsAB.Remove((_run,_floor,start));
        _combatPanel.Request(_run,_floor,start,legacy: _report?.Legacy == true);
        _dirty=true;
    }
    private void RenderLab()
    {
        _dirty=false; _lastJobs=VisibleJobs; _labStatus=null; _loadingRun=null;
        _hands=Array.Empty<Position>(); _rounds=Array.Empty<int>();
        _runTitle.Text=_report==null?_mainStatus.Text:$"{_report.Title}  ·  {_report.Result}     {_report.Date}";
        if(DetailWidth<808 && _report is {} currentRun)
            _runTitle.Text="  "+currentRun.Title+"  ·  "+currentRun.Result;
        _runTitle.TooltipText=_headline.Text+"\n"+_mainStatus.Text;
        int y=_reveal?0:_detailArea?.ScrollVertical??0;
        _detailArea=null;
        _practiceBar.Hide();
        ClearChildren(_lab);
        _lab.AddThemeConstantOverride("separation", Compact ? 5 : 8);
        ShowLists(true);
        if(_report is not { } r || string.IsNullOrEmpty(_run)){
            _loadingRun=TextCell(_lab,_mainStatus.Text,18,Muted,wrap:true);
            return;
        }

        var battleRows=r.Decisions.Where(p=>p.Combat && p.Floor>0).ToArray();
        var floors=Sorted(r);
        if(floors.Length==0){_overview.Hide();TextCell(_lab,"这局没有可查看的战斗记录。",18,Muted);return;}
        int at=Array.FindIndex(floors,p=>p.Floor==_floor);
        if(at<0){ at=0; ResetBattle(floors[0].Floor); _dirty=false; }
        // Keep counter-only observations in the report, off the manual hand cursor.
        _hands=battleRows.Where(p=>p.Floor==_floor && p.Observation!="relic_counter").ToArray();
        var diff=Result(0); var replay=Result(_first);
        var collected=_hands.Select(h=>h.Round).Concat(Many(diff,"turns").Select(t=>Num(t,"turn")??0)).Where(t=>t>0).ToList();
        if(collected.Count==0) collected.AddRange(Enumerable.Range(1,Math.Clamp(floors[at].Node.Round,1,500)));
        var real=collected.Distinct().Order().ToArray();
        _rounds=real.Concat(Many(replay,"turns").Select(t=>Num(t,"turn")??0))
            .Where(t=>t>0).Distinct().Order().ToArray();
        if(!_rounds.Contains(_round)) _round=_rounds[0];
        if(Current==null || Math.Max(1,Current.Round)!=_round)
            _handId=_hands.FirstOrDefault(h=>Math.Max(1,h.Round)==_round)?.Id;
        // A turn simulated beyond the last real hand is never a practice start.
        var model = ReadModelStep();
        if (model == null && Current is { } hand && !MissingLegacyCombat(_floor))
            _practiceBar.ShowForPoint(_run, hand, isCombat: true, isCombatStepTab: true);
        Overview(floors,at);
        BattleHeader(floors,at);
        if(_combatPanel.ManualBusy){
            var job=Row(_lab,8);
            _labStatus=TextCell(job,_combatPanel.Progress,16,Mark);
            Pick(job,"停止",_combatPanel.Stop);
        }
        RenderBattleComparison(real,diff,replay,y,model);
    }
    private VBoxContainer HandArea(Node content,int y)
    {
        var area=new ScrollContainer{SizeFlagsHorizontal=Grow,SizeFlagsVertical=Grow,
            CustomMinimumSize=new Vector2(230,178),HorizontalScrollMode=ScrollContainer.ScrollMode.Disabled};
        content.AddChild(area);
        _detailArea=area;
        if(y>0)Callable.From(()=>{if(GodotObject.IsInstanceValid(area)&&area.IsInsideTree())area.ScrollVertical=y;}).CallDeferred();
        var body=Vertical(area,9);body.SizeFlagsHorizontal=Grow;body.SizeFlagsVertical=Grow;
        return body;
    }

    private Label TextCell(Node p,string text,int size,Color color,int width=0,bool right=false,bool wrap=false)
    {
        var l=Label(text,size,color,wrap);
        l.VerticalAlignment=VerticalAlignment.Center;
        if(right) l.HorizontalAlignment=HorizontalAlignment.Right;
        if(width>0) l.CustomMinimumSize=new Vector2(width,0); else l.SizeFlagsHorizontal=Grow;
        l.TooltipText=text;
        l.MouseFilter=Control.MouseFilterEnum.Pass;
        p.AddChild(l);
        return l;
    }
    private Button Pick(Node p,string caption,Action on,bool active=false,bool disabled=false,string tip="",int padding=6)
    {
        var b=Button(caption);
        b.CustomMinimumSize=new Vector2(33,30);
        b.AddThemeFontSizeOverride("font_size",15);
        b.Disabled=disabled; b.FocusMode=Control.FocusModeEnum.None;
        b.TooltipText=tip;
        b.AddThemeStyleboxOverride("normal",Box(active?AmberShade:Inner,active?Gold:Line,1,padding));
        b.AddThemeStyleboxOverride("hover",Box(active?AmberShade:Slate,Gold,1,padding));
        b.AddThemeStyleboxOverride("pressed",Box(AmberShade,Gold,1,padding));
        if(active) b.AddThemeColorOverride("font_color",Mark);
        b.Pressed+=on;
        p.AddChild(b);return b;
    }
    private OptionButton Menu(Node p,IReadOnlyList<string> values,int index,Action<int> change,int width)
    {
        var b=new OptionButton{FitToLongestItem=false,CustomMinimumSize=new Vector2(width,32),ClipText=true};
        b.AddThemeFontOverride("font",_font); b.AddThemeFontSizeOverride("font_size",16);
        b.GetPopup().AddThemeFontOverride("font",_font);b.GetPopup().AddThemeFontSizeOverride("font_size",16);
        b.AddThemeStyleboxOverride("normal",Box(Slate,Line,1,6));
        b.AddThemeColorOverride("font_color",Mark);
        b.FocusMode=Control.FocusModeEnum.None;
        foreach(var s in values) b.AddItem(s);
        if(index>=0) {b.Select(index);b.TooltipText=values[index];}
        b.ItemSelected+=i=>change((int)i);
        p.AddChild(b);return b;
    }
    private static void RuleAB(Node p) => p.AddChild(new ColorRect{Color=Rule,CustomMinimumSize=new Vector2(0,1),MouseFilter=Control.MouseFilterEnum.Ignore});
    private VBoxContainer Sheet(Node p,string name,Color accent,float ratio=1f,Action<HBoxContainer>? tools=null)
    {
        var panel=Surface(p,120);
        panel.SizeFlagsStretchRatio=ratio; panel.SizeFlagsVertical=Grow;
        var v=Vertical(panel,Compact?4:7);
        var r=Row(v,7);
        r.AddChild(new ColorRect{Color=accent,CustomMinimumSize=new Vector2(3,18),SizeFlagsVertical=Control.SizeFlags.ShrinkCenter});
        TextCell(r,name,18,accent);
        tools?.Invoke(r);
        RuleAB(v);return v;
    }
    private void Symbol(Node p,string kind,Color color,string tip)
    {
        var g=new Control{CustomMinimumSize=new Vector2(19,20),SizeFlagsVertical=Control.SizeFlags.ShrinkCenter,TooltipText=tip,MouseFilter=Control.MouseFilterEnum.Pass};
        p.AddChild(g);
        g.Draw+=()=>{
            if(kind=="hp"){
                g.DrawCircle(new Vector2(5.9f,7),4.4f,color);
                g.DrawCircle(new Vector2(13.1f,7),4.4f,color);
                g.DrawColoredPolygon(new Vector2[]{new(1.6f,8),new(17.4f,8),new(9.5f,17)},color);
            }else if(kind=="shield"){
                g.DrawColoredPolygon(new Vector2[]{new(2,4),new(9,1),new(17,4),new(15,13),new(9,18),new(4,13)},color);
                g.DrawLine(new(9,4),new(9,14),Inner,1.6f,true);
            }else if(kind=="stars"){
                // Four-point sparkle with a light core, distinct from the energy bolt.
                g.DrawColoredPolygon(new Vector2[]{new(9.5f,0),new(12,7),new(19,10),new(12,13),
                    new(9.5f,20),new(7,13),new(0,10),new(7,7)},color);
                g.DrawColoredPolygon(new Vector2[]{new(9.5f,4),new(12.5f,10),new(9.5f,16),new(6.5f,10)},Ink);
            }else{
                g.DrawColoredPolygon(new Vector2[]{new(10,1),new(16,1),new(11,8),new(16,8),new(5,19),new(8,11),new(3,11)},color);
            }
        };
    }
    private void Tags(Node p,string key,IReadOnlyList<string>? labels,Color color,Position? hand=null)
    {
        string chosen=hand==null?"":ActionOf(hand).Split(" → ")[0];
        var line=Row(p,7);
        TextCell(line,key,15,Muted,40);
        if(labels==null || labels.Count==0){ TextCell(line,labels==null?"未记录":"无",15,Muted);return; }
        var tags=new HFlowContainer{SizeFlagsHorizontal=Grow};
        tags.AddThemeConstantOverride("h_separation",5); tags.AddThemeConstantOverride("v_separation",4);
        line.AddChild(tags);
        foreach(string s in labels){
            var picked=chosen==s;
            string hint=s;
            if(hand!=null && (ViewingModel || _report?.CacheFormat!=23)){
                var lines=hand.Top.Where(o=>Clean(o.Label).Split(" → ")[0]==s)
                    .Select(RecommendationHint);
                hint=string.Join("\n",new[]{s+(picked?(ViewingModel?"  ·  AI 已选":"  ·  实选牌名"):"")}.Concat(lines));
            }
            var tag=new PanelContainer{TooltipText=hint,MouseFilter=Control.MouseFilterEnum.Pass};
            tag.AddThemeStyleboxOverride("panel",Box(picked?AmberShade:Slate,picked?Gold:Rule,picked?1:0,4));
            var label=Label(" "+s+" ",15,picked?Mark:color);
            label.ClipText=false; label.TextOverrunBehavior=TextServer.OverrunBehavior.NoTrimming;
            tag.AddChild(label);tags.AddChild(tag);
        }
    }
    private void PlotHands()
    {
        var height=Compact?70:96;
        var plot=new Control{CustomMinimumSize=new Vector2(200,height),MouseDefaultCursorShape=Control.CursorShape.PointingHand,MouseFilter=Control.MouseFilterEnum.Stop};
        _lab.AddChild(plot);
        var series=_hands;
        var selected=ViewingModel ? -1 : Array.FindIndex(series,h=>h.Id==_handId);
        int first=Array.FindIndex(series,h=>h.Round==_round);
        int last=Array.FindLastIndex(series,h=>h.Round==_round);
        float X(int k)=>54+(plot.Size.X-68)*(series.Length==1 ? .5f : (float)k/(series.Length-1));
        var diffs=Many(Result(0),"turns").Where(t=>Yes(t,"ok")&&Yes(t,"isDiff")).Select(t=>Num(t,"turn")).ToHashSet();
        int Index(float x)=>Math.Clamp((int)Math.Round((x-54)/Math.Max(1,plot.Size.X-68)*(series.Length-1)),0,series.Length-1);
        int hover=-1;
        var vals=series.Where(h=>h.Pwin.HasValue).Select(h=>h.Pwin!.Value).ToList();
        double min=Math.Max(0,vals.DefaultIfEmpty(0).Min()-.0025), max=Math.Min(1,vals.DefaultIfEmpty(1).Max()+.0025);
        float Y(double d)=>12+(float)((max-d)/Math.Max(.0001,max-min))*(plot.Size.Y-40);
        plot.Draw+=()=>{
            var size=plot.Size;
            plot.DrawRect(new Rect2(Vector2.Zero,size),Inner);
            if(vals.Count==0){plot.DrawString(_font,new(16,41),"本场没有可绘制的预计通关率",fontSize:16,modulate:Muted);return;}
            if(first>=0){
                float start=first==0?52:(X(first-1)+X(first))/2;
                float end=last==series.Length-1?size.X-10:(X(last)+X(last+1))/2;
                plot.DrawRect(new Rect2(start,0,end-start,size.Y),new Color(Gold,.075f));
                plot.DrawLine(new(start,size.Y-1),new(end,size.Y-1),Gold,2);
            }
            foreach(var n in new[]{min,(max+min)/2,max}){
                plot.DrawLine(new(52,Y(n)),new(size.X-10,Y(n)),Rule,1);
                plot.DrawString(_font,new(3,Y(n)+5),$"{n*100:0.0}%",fontSize:12,modulate:Muted);
            }
            float lastLabel=-50;
            for(int k=0;k<series.Length;k++){
                var h=series[k];var x=X(k);
                if(k==0||h.Round!=series[k-1].Round){
                    if(k>0)plot.DrawLine(new((x+X(k-1))/2,4),new((x+X(k-1))/2,size.Y-21),Line,1);
                    bool diff=diffs.Contains(h.Round);
                    if(x-lastLabel>43){plot.DrawString(_font,new(Math.Min(x-5,size.X-42),size.Y-5),"T"+h.Round+(diff?" •":""),fontSize:13,modulate:diff?Mark:Muted);lastLabel=x;}
                }
                if(h.Pwin is not {} win)continue;
                if(k>0 && series[k-1].Pwin is {} prev && series[k-1].Continuity==h.Continuity && series[k-1].Model==h.Model)
                    plot.DrawLine(new(X(k-1),Y(prev)),new(x,Y(win)),Gold,2.1f,true);
                if(k==selected || k==hover || series.Length<65)plot.DrawCircle(new(x,Y(win)),k==selected?5.5f:k==hover?4:2.3f,k==selected?Mark:Gold);
                if(k==selected || k==hover)plot.DrawLine(new(x,4),new(x,size.Y-22),k==selected?Mark:Muted,1);
            }
        };
        plot.Resized+=plot.QueueRedraw;
        plot.MouseExited+=()=>{hover=-1;plot.QueueRedraw();};
        plot.GuiInput+=e=>{
            if(e is InputEventMouseMotion motion){
                hover=Index(motion.Position.X);var h=series[hover];
                plot.TooltipText=$"实战 · 第 {h.Round} 回合 · {ActionOf(h)}  {Pc(h.Pwin)}"+(diffs.Contains(h.Round)?"\n此回合末状态有分歧":"");plot.QueueRedraw();
            }
            if(e is InputEventMouseButton {Pressed:true, ButtonIndex:MouseButton.Left} click){
                ChooseHand(series[Index(click.Position.X)]);plot.AcceptEvent();
            }
        };
    }
    private int HandStep(int direction)
    {
        int index=Array.FindIndex(_hands,h=>h.Id==_handId);
        if(index>=0) return index+direction;
        // AI can play on after the real fight ends. Keep arrows on the real timeline.
        return direction<0 ? Array.FindLastIndex(_hands,h=>h.Round<_round)
            : Array.FindIndex(_hands,h=>h.Round>_round);
    }
    private void HandNav(HBoxContainer nav,string comparison,ModelStep? model)
    {
        int k=Array.FindIndex(_hands,h=>h.Id==_handId);
        Pick(nav,"←",()=>StepLab(-1),disabled:model==null?HandStep(-1)<0:AdjacentModelStep(-1)==null,tip:"上一手 · 键盘 ←");
        int next=HandStep(1);
        Pick(nav,"→",()=>StepLab(1),disabled:model==null?next<0||next>=_hands.Length:AdjacentModelStep(1)==null,tip:"下一手 · 键盘 →");
        var roundIds=_rounds;
        var marks=Many(Result(0),"turns").Where(IsDivergent).Select(t=>Num(t,"turn")).ToHashSet();
        Menu(nav,roundIds.Select(t=>$"第 {t} 回合"+(marks.Contains(t)?" •":"")).ToList(),
            Array.IndexOf(roundIds,_round),i=>ChooseRound(roundIds[i]),134);
        var count=model!=null ? $"{model.Source} · 本回合第 {_aiStep+1} / {model.Count} 手"
            : k<0?"无逐手记录":$"第 {k+1} / {_hands.Length} 手";
        var point=model?.Hand ?? Current;
        string chance=point==null?"":"   ·   预计通关率 "+Pc(point.Pwin);
        string shown=count+((!Tight && (_expanded || DetailWidth>=1040))?chance:"");
        if(comparison.Length>0)shown+="    "+comparison;
        TextCell(nav,shown,DetailWidth<1100?14:16,model==null?ResultBlue:AiPurple,wrap:true).TooltipText=
            count+chance+(marks.Count>0?"    • 标记分歧回合":"");
    }
    private bool IncludesNextTurnDraw(Position hand)
    {
        if(hand.Verb!="END_TURN" || !hand.ActionAfterPwin.HasValue) return false;
        int i=Array.IndexOf(_hands,hand);
        if(i<0 || i+1>=_hands.Length) return false;
        var next=_hands[i+1];
        return next.Round==hand.Round+1 && next.Session==hand.Session && next.CombatAttempt==hand.CombatAttempt;
    }
    private void Hands(VBoxContainer body, ModelStep? model)
    {
        if((model?.Hand ?? Current) is not { } h){ TextCell(body,"本回合没有实战逐手记录。",17,Muted,wrap:true);return; }
        BoxContainer split=Tight?Vertical(body,10):Row(body,10);
        split.SizeFlagsVertical=Grow;
        var titleColor=model==null ? Mark : Ink;
        var actionColor=model==null ? Mark : AiPurple;
        bool stackBar=model!=null && !Tight && DetailWidth<1050;
        var left=Sheet(split,model==null?"操作前的局面":model.Source+" · 操作前",titleColor,1.09f,
            h.Observation=="action_only" || stackBar ? null : bar=>InventoryBar(bar,h.Context?.Inventory));
        if(stackBar) InventoryBar(left,h.Context?.Inventory);
        var right=Sheet(split,model==null?"实选与 AI 推荐":model.Source+"与备选",titleColor);
        if(model is {HasContext:false}){
            TextCell(left,"旧版录制仅提供该手的遗物和牌堆，未保存 AI 操作前的局面。",16,Muted,wrap:true);
            TextCell(right,ActionOf(h),19,actionColor,wrap:true);
            TextCell(right,"旧版录制未保存该手的备选操作。",16,Muted,wrap:true);
            return;
        }
        if(h.Observation=="action_only"){
            TextCell(left,"仅有战斗操作记录，暂无可核实的操作前局面。",16,Muted,wrap:true);
            TextCell(right,ActionOf(h),19,Mark,wrap:true);
            var reason=h.ReplayStatus is "" or "正在核对实战操作" ? "本手没有推荐记录" : h.ReplayStatus;
            TextCell(right,RecommendationProgress() ?? reason,15,Muted,wrap:true);
            return;
        }
        var head=Row(left,6);
        TextCell(head,"敌人",14,Muted);TextCell(head,"血量",14,Muted,84,true);TextCell(head,"格挡",14,Muted,42,true);TextCell(head,"意图",14,Muted,101,true);
        if(h.Context?.Enemies is not {Count:>0})TextCell(left,h.Context?.Enemies==null?"敌人未记录":"无敌人",15,Muted);
        else foreach(var enemy in h.Context.Enemies){
            var row=Row(left,6);
            var no=enemy.Number is >0 and <=20 ? char.ConvertFromUtf32(0x245f+enemy.Number.Value):enemy.Number?.ToString()??"";
            TextCell(row,enemy.Name+no,16,enemy.Alive?Ink:Muted,wrap:true);
            TextCell(row,enemy.Health,16,ResultBlue,84,true); TextCell(row,Number(enemy.Block),16,Ink,42,true);
            var intent=enemy.Alive?Join(enemy.Intents):"已击败";
            TextCell(row,intent,15,intent.Contains("攻击")?Red:Muted,101,true,true);
            if(enemy.Buffs is {Count:>0}) TextCell(left,Join(enemy.Buffs),14,Muted,wrap:true);
        }
        RuleAB(left);
        var stats=Row(left,5);
        var health=$"{Number(h.Hp)} / {Number(h.MaxHp)}";
        Symbol(stats,"hp",Red,"血量");
        var life=TextCell(stats,health,17,Ink);
        life.SizeFlagsStretchRatio=1.55f;
        life.CustomMinimumSize=new Vector2(life.GetThemeFont("font").GetStringSize(health,fontSize:17).X,0);
        Symbol(stats,"shield",ResultBlue,"格挡");TextCell(stats,Number(h.Context?.Block),17,ResultBlue);
        Symbol(stats,"energy",Gold,"能量");TextCell(stats,Number(h.Context?.Energy),17,Mark);
        if(_report?.Character=="REGENT"){
            var stars=h.Context?.Stars;
            Symbol(stats,"stars",AiPurple,"星辉");
            var amount=TextCell(stats,Number(stars),17,AiPurple);
            amount.AccessibilityName="星辉";
            amount.TooltipText=stars.HasValue?$"操作前星辉  {stars}":"星辉未记录";
        }
        Tags(left,"状态",h.Context?.Buffs,ResultBlue);
        Tags(left,"手牌",h.Context?.Hand,Ink,h);
        Tags(left,"药水",h.Context?.Potions,Green);
        BattleRelics(left, h);
        TextCell(right,ActionOf(h),19,actionColor,wrap:true);
        if(model==null || (h.Pwin.HasValue && h.ActionAfterPwin.HasValue))
            WinChange(right,h,model?.NextTurn ?? IncludesNextTurnDraw(h));
        else if(model.Finish is {} finish)
            TextCell(right,finish,15,AiPurple,wrap:true);
        if(h.QueuedExecution || h.Observation is "temporary_pick" or "deselect") return;
        Recommendations(right,h,model!=null);
    }

    private void WinChange(VBoxContainer right,Position h,bool nextTurn)
    {
        var delta=h.ActionAfterPwin-h.Pwin;
        var changeHeader=Row(right,4);
        TextCell(changeHeader,nextTurn?"胜率变化（含下回合抽牌）":"胜率变化",14,Muted,wrap:true);
        if(h.Reconstructed) TextCell(changeHeader,"按实战操作重放后补算",14,Muted,right:true,wrap:true);
        if(Compact && (Tight || DetailWidth>=855)){
            var move=Row(right,5);
            TextCell(move,$"{Pc(h.Pwin)}  →  {Pc(h.ActionAfterPwin)}",18,ResultBlue);
            if(delta is {} d) TextCell(move,Delta(d),15,d==0?Muted:d>0?Green:Red,right:true);
        } else {
            TextCell(right,$"{Pc(h.Pwin)}  →  {Pc(h.ActionAfterPwin)}",20,ResultBlue);
            if(delta is {} d) TextCell(right,Delta(d),15,d==0?Muted:d>0?Green:Red);
        }
    }

    private static string RecommendationLabel(Choice option)
    {
        var label=Clean(option.Label);
        if(option.CopyProbs is not {Count:>1} weights) return label;
        int arrow=label.IndexOf(" → ",StringComparison.Ordinal);
        return label.Insert(arrow<0 ? label.Length : arrow,$" ×{weights.Count}");
    }

    private static string RecommendationHint(Choice option)
    {
        var label=RecommendationLabel(option);
        return option.CopyProbs is {Count:>1} weights
            ? $"{label}  ·  按单张最高权重排序\n各张权重  {string.Join("、",weights.Select(Pc))}"
            : label+"  ·  权重 "+Pc(option.Prob);
    }

    private void Recommendations(VBoxContainer right,Position h,bool model)
    {
        RuleAB(right);
        bool summed=!model && _report?.CacheFormat==23;
        if(summed || h.Top.Count==0){
            var status=model ? null : RecommendationProgress();
            if(status==null && summed && SelectedRun is {ReplayAvailable:false} run && run.Path==_reviewedRun)
                status="缺少录制数据，无法计算";
            TextCell(right,status ?? "本手没有推荐记录",15,Muted,wrap:true);
            return;
        }
        var title=Row(right,5);TextCell(title,"操作与目标",14,Muted);
        TextCell(title,_report?.Legacy==true?"旧版权重":"推荐权重",14,Muted,83,true);
        var sorted=h.Top.OrderByDescending(o=>o.Prob).ToList();
        for(int i=0;i<sorted.Count;i++){
            var op=sorted[i];var row=Row(right,4);
            bool first=model ? op.Ai : i==0 && op.Prob.HasValue;
            var textColor=op.Played?Mark:Ink;
            var barColor=first?AiPurple:op.Played?Gold:Muted;
            var hint=RecommendationHint(op);
            TextCell(row,RecommendationLabel(op),16,textColor,wrap:true).TooltipText=hint;
            if(op.Played)TextCell(row,"实选",14,Mark,34,true);
            if(first)TextCell(row,model?"AI 已选":AiFirstChoice,14,AiPurple,60,true);
            TextCell(row,Pc(op.Prob),16,first?AiPurple:textColor,67,true).TooltipText=hint;
            if(op.Prob is {} q){
                var bar=new Control{CustomMinimumSize=new Vector2(0,4),TooltipText=hint+"\n推荐权重不代表通关率"};
                right.AddChild(bar);bar.Draw+=()=>{
                    bar.DrawRect(new Rect2(Vector2.Zero,bar.Size),Rule);
                    bar.DrawRect(new Rect2(0,0,(float)Math.Clamp(q,0,1)*bar.Size.X,bar.Size.Y),barColor);
                };
            }
        }
    }

    private static string Outcome(JsonElement v,string who)
    {
        var win=Field(v,who+"Won").ValueKind switch {JsonValueKind.True=>"胜",JsonValueKind.False=>"负",_=>"—"};
        return $"{win}  {Number(Num(v,who+"FinalHp"))} HP";
    }
    private int? ActualHp(int t, JsonElement d)
    {
        if(Num(Turn(d,t),"playerHpAfter") is {} hp)return hp;
        var next=_hands.FirstOrDefault(h=>h.Round==t+1);
        if(next?.Hp is {} life)return (int)life;
        if(Valid(d) && t>Num(d,"totalTurns"))return null;
        if(_hands.Length>0 && t==_hands.Max(h=>h.Round) &&
            (_report?.Points.FirstOrDefault(p=>p.Floor==_floor && p.Battle!=null)?.Battle?.Actual ?? (_queueRun==_run?_recorded?.GetValueOrDefault(_floor)?.Hp:null)) is {} final)return (int)final;
        return null;
    }
    private static int? ReplayHp(JsonElement replay,int t)
    {
        var cur=Turn(replay,t);
        if(!Valid(cur))return null;
        return Num(Field(cur,"endState"),"hp")??(Num(Many(replay,"turns").LastOrDefault(),"turn")==t?Num(replay,"modelFinalHp"):null);
    }
    private (string Action,Position? Link)[] PlayerActions(JsonElement turn)
    {
        if(Valid(turn) && Field(turn,"playerActions").ValueKind==JsonValueKind.Array){
            var actions=Many(turn,"playerActions").ToList();
            Position? Match(JsonElement a){
                int? serial=Num(a,"serial");
                var session=Field(a,"session").ToString();
                var verb=Field(a,"verb").ToString();
                var attempt=Field(a,"attempt").ToString();
                if(attempt.Length>0 && Num(a,"seq") is int seq){
                    var matched=_hands.Where(h=>h.CombatAttempt==attempt && h.Round==_round &&
                        h.CombatSequence==seq).ToArray();
                    return matched.Length==1 ? matched[0] : null;
                }
                if(serial is not >0 || session.Length==0 || actions.Count(x=>Num(x,"serial")==serial && Field(x,"session").ToString()==session)!=1) return null;
                var exact=_hands.Where(h=>h.Round==_round && h.Session==session && h.Serial==serial &&
                    !h.Automatic && string.Equals(h.Verb,verb,StringComparison.OrdinalIgnoreCase)).ToArray();
                return exact.Length==1 ? exact[0] : null;
            }
            return actions.Select(a=>(CombatReviewPanel.FormatPlayerAction(a),Match(a))).ToArray();
        }
        return _hands.Where(h=>h.Round==_round).Select(h=>(ActionOf(h),(Position?)h)).ToArray();
    }
    private static string SequenceLabel(string action)
    {
        var formatted=Clean(action);
        int target=formatted.LastIndexOf('(');
        return target>0 && formatted.EndsWith(')') ? formatted[..target]+" → "+formatted[(target+1)..^1] : formatted;
    }
}
