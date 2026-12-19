using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using Godot;

namespace SpireReviewInGame;

// Local layouts share the report, the bridge task and a cursor. 0 = independent
// rounds, positive = a continuous takeover starting at that turn.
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
    private bool _showSide, _dirty, _lastBusy, _leftDown, _rightDown;
    private int _floor, _round = 1, _first = 1;
    private string? _run, _handId;
    private Lens _lens=Lens.Hands;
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
        _lastBusy=false;
    }
    private void ReceiveCombat(string run,int floor,int start,JsonElement result,string error)
    {
        var key=(run,floor,start);
        if(run!=_reviewedRun) return;
        if(error.Length!=0) _errorsAB[key]=error;
        else { _errorsAB.Remove(key); _resultsAB[key]=result; }
        _dirty=true;
    }
    private void SwitchLab(Tab tab,ref string? selection)
    {
        bool next = tab is Tab.Battles;
        bool changed = _run != _reviewedRun;
        if(changed) { _run=_reviewedRun; _floor=0; _round=1; _first=1; _handId=null; _showSide=false; _collapsed=false; _order=SortBy.Floor; _lens=Lens.Hands; _reveal=true; }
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
        _classicPlot.Visible=_classicList.Visible=!next;
        _previousPoint.Shortcut=next ? null : ArrowShortcut(Key.Left);
        _nextPoint.Shortcut=next ? null : ArrowShortcut(Key.Right);
    }
    private void TickLab()
    {
        bool left=Input.IsPhysicalKeyPressed(Key.Left),right=Input.IsPhysicalKeyPressed(Key.Right);
        if(InLab && _overlay.Visible && _activeDialog==null && _tree.Root.GetViewport().GuiGetFocusOwner() is not OptionButton)
        {
            int dir=left && !_leftDown ? -1 : right && !_rightDown ? 1 : 0;
            if(dir!=0) StepLab(dir);
        }
        _leftDown=left; _rightDown=right;
        if(!InLab || !_overlay.Visible) return;
        if((_lastBusy!=_combatPanel.ManualBusy || _dirty) && !AnyPopup(_lab) && !AnyPopup(_stack) && !Input.IsMouseButtonPressed(MouseButton.Left)) RenderLab();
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
        _floor=floor; _reveal=true; _round=1; _handId=null; _first=1; _dirty=true;
    }
    private void ChooseRound(int t)
    {
        _round=t; _handId=_hands.FirstOrDefault(h=>h.Round==t)?.Id; _dirty=true;
    }
    private void ChooseHand(Position h)
    {
        _handId=h.Id; _round=Math.Max(1,h.Round); _lens=Lens.Hands; _dirty=true;
    }
    private void StepLab(int dir)
    {
        if(_lens==Lens.Hands)
        {
            var idx=Array.FindIndex(_hands,h=>h.Id==_handId)+dir;
            if(idx>=0 && idx<_hands.Length) ChooseHand(_hands[idx]);
        }
        else {
            int idx=Array.IndexOf(_rounds,_round)+dir;
            if(idx>=0 && idx<_rounds.Length) ChooseRound(_rounds[idx]);
        }
    }
    private void RequestLab(int start,bool force=false)
    {
        if(_combatPanel.ManualBusy || string.IsNullOrEmpty(_run)) return;
        _errorsAB.Remove((_run,_floor,start));
        _combatPanel.Request(_run,_floor,start,force);
        _dirty=true;
    }
    private void ReplayAt(int first)
    {
        _first=first; ChooseRound(first); _lens=Lens.Replay;
        if(!Valid(Result(first))) RequestLab(first);
    }
    private void Mode(Lens lens) { _lens=lens;_dirty=true; }
    private void RenderLab()
    {
        _dirty=false; _lastBusy=_combatPanel.ManualBusy; _labStatus=null; _loadingRun=null;
        _hands=Array.Empty<Position>(); _rounds=Array.Empty<int>();
        _runTitle.Text=_report==null?_mainStatus.Text:$"{_report.Title}  ·  {_report.Result}     {_report.Date}";
        if(DetailWidth<808 && _report is {} currentRun)
            _runTitle.Text="  "+currentRun.Title+"  ·  "+currentRun.Result;
        _runTitle.TooltipText=_headline.Text+"\n"+_mainStatus.Text;
        int y=_reveal?0:_detailArea?.ScrollVertical??0;
        _detailArea=null;
        _practiceBar.Hide();
        ClearChildren(_lab);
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
        _rounds=(_lens==Lens.Replay ? real.Concat(Many(replay,"turns").Select(t=>Num(t,"turn")??0)) : real)
            .Where(t=>t>0).Distinct().Order().ToArray();
        if(!_rounds.Contains(_round)) _round=_rounds[0];
        if(Current==null || Math.Max(1,Current.Round)!=_round)
            _handId=_hands.FirstOrDefault(h=>Math.Max(1,h.Round)==_round)?.Id;
        if(_hands.Length>0 && Current==null && _lens==Lens.Hands) {
            _handId=_hands[0].Id; _round=Math.Max(1,_hands[0].Round);
        }
        // Only recorded hands and real rounds are valid practice starts.
        if (_lens == Lens.Hands && Current is { } hand)
            _practiceBar.ShowForPoint(_run, hand, isCombat: true, isCombatStepTab: true);
        else if (_lens == Lens.Rounds)
            _practiceBar.ShowForPoint(_run, new Position { Floor = _floor, Round = _round },
                isCombat: true, isCombatStepTab: false);
        Overview(floors,at);
        BattleHeader(floors,at);
        if(_combatPanel.ManualBusy){
            var job=Row(_lab,8);
            _labStatus=TextCell(job,_combatPanel.Progress,16,Mark);
            Pick(job,"停止",_combatPanel.Stop);
        }
        var key=(_run,_floor,_lens==Lens.Replay?_first:0);
        if(_lens!=Lens.Hands && _errorsAB.TryGetValue(key,out var msg))
            TextCell(_lab,msg,15,Red,wrap:true);
        if(_lens==Lens.Hands && _hands.Length>0) PlotHands();
        if(_lens==Lens.Replay) ReplayHeader(real,replay);
        var nav=Row(_lab,8);
        if(_lens==Lens.Hands) HandNav(nav);
        else RoundNav(nav,diff,replay);
        var content=Row(_lab,10); content.SizeFlagsVertical=Grow;
        if(UseRail && _lens!=Lens.Hands) Rail(content,diff,replay);
        var area=new ScrollContainer{SizeFlagsHorizontal=Grow,SizeFlagsVertical=Grow,
            CustomMinimumSize=new Vector2(230,178),HorizontalScrollMode=ScrollContainer.ScrollMode.Disabled};
        content.AddChild(area);
        _detailArea=area;
        if(y>0)Callable.From(()=>{if(GodotObject.IsInstanceValid(area)&&area.IsInsideTree())area.ScrollVertical=y;}).CallDeferred();
        var body=Vertical(area,9);body.SizeFlagsHorizontal=Grow;body.SizeFlagsVertical=Grow;
        if(_lens==Lens.Hands) Hands(body);
        else if(_lens==Lens.Rounds) Compare(body,diff);
        else ReplayBody(body,replay);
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
    private Button Pick(Node p,string caption,Action on,bool active=false,bool disabled=false,string tip="")
    {
        var b=Button(caption);
        b.CustomMinimumSize=new Vector2(33,30);
        b.AddThemeFontSizeOverride("font_size",15);
        b.Disabled=disabled; b.FocusMode=Control.FocusModeEnum.None;
        b.TooltipText=tip;
        b.AddThemeStyleboxOverride("normal",Box(active?AmberShade:Inner,active?Gold:Line,1,6));
        b.AddThemeStyleboxOverride("hover",Box(active?AmberShade:Slate,Gold,1,6));
        b.AddThemeStyleboxOverride("pressed",Box(AmberShade,Gold,1,6));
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
    private VBoxContainer Sheet(Node p,string name,Color accent,float ratio=1f)
    {
        var panel=Surface(p,120);
        panel.SizeFlagsStretchRatio=ratio; panel.SizeFlagsVertical=Grow;
        var v=Vertical(panel,Compact?4:7);
        var r=Row(v,7);
        r.AddChild(new ColorRect{Color=accent,CustomMinimumSize=new Vector2(3,18),SizeFlagsVertical=Control.SizeFlags.ShrinkCenter});
        TextCell(r,name,18,accent);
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
    private void Tags(Node p,string key,IReadOnlyList<string>? labels,Color color,string chosen="")
    {
        var line=Row(p,7);
        TextCell(line,key,15,Muted,40);
        if(labels==null || labels.Count==0){ TextCell(line,labels==null?"未记录":"无",15,Muted);return; }
        var tags=new HFlowContainer{SizeFlagsHorizontal=Grow};
        tags.AddThemeConstantOverride("h_separation",5); tags.AddThemeConstantOverride("v_separation",4);
        line.AddChild(tags);
        foreach(string s in labels){
            var picked=chosen==s;
            string hint=s;
            if(key=="手牌" && Current is {} current){
                var lines=current.Top.Where(o=>Clean(o.Label).Split(" → ")[0]==s)
                    .Select(o=>Clean(o.Label)+"  ·  权重 "+Pc(o.Prob));
                hint=string.Join("\n",new[]{s+(picked?"  ·  实选牌名":"")}.Concat(lines));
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
        var plot=new Control{CustomMinimumSize=new Vector2(200,Compact?77:111),MouseDefaultCursorShape=Control.CursorShape.PointingHand,MouseFilter=Control.MouseFilterEnum.Stop};
        _lab.AddChild(plot);
        var series=_hands;
        var selected=Array.FindIndex(series,h=>h.Id==_handId);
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
                plot.TooltipText=$"第 {h.Round} 回合 · {ActionOf(h)}  {Pc(h.Pwin)}"+(diffs.Contains(h.Round)?"\n此回合末状态有分歧":"");plot.QueueRedraw();
            }
            if(e is InputEventMouseButton {Pressed:true, ButtonIndex:MouseButton.Left} click){
                ChooseHand(series[Index(click.Position.X)]);plot.AcceptEvent();
            }
        };
    }
    private void HandNav(HBoxContainer nav)
    {
        int k=Array.FindIndex(_hands,h=>h.Id==_handId);
        Pick(nav,"←",()=>StepLab(-1),disabled:k<=0,tip:"上一手 · 键盘 ←");
        Pick(nav,"→",()=>StepLab(1),disabled:k<0||k>=_hands.Length-1,tip:"下一手 · 键盘 →");
        var roundIds=_rounds;
        Menu(nav,roundIds.Select(t=>$"第 {t} 回合").ToList(),Array.IndexOf(roundIds,_round),i=>ChooseRound(roundIds[i]),115);
        var count=k<0?"无逐手记录":$"第 {k+1} / {_hands.Length} 手";
        var caption=count+"   ·   预计通关率 "+Pc(Current?.Pwin)+(Valid(Result(0))?"    • 标记分歧回合":"");
        string shown=k<0?count:!Tight?caption:DetailWidth<590?$"{k+1}/{_hands.Length} 手":count;
        TextCell(nav,shown,16,ResultBlue,wrap:true).TooltipText=caption;
        Pick(nav,$"从 T{_round} 重打",()=>ReplayAt(_round),disabled:_combatPanel.ManualBusy);
    }
    private void Hands(VBoxContainer body)
    {
        if(Current is not { } h){ TextCell(body,"本回合缺少逐手记录，可以切换到回合对比。",17,Muted,wrap:true);return; }
        BoxContainer split=Tight?Vertical(body,10):Row(body,10);
        split.SizeFlagsVertical=Grow;
        var left=Sheet(split,"操作前的局面",Mark,1.09f);
        var right=Sheet(split,"实选与 AI 推荐",Mark);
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
        Tags(left,"手牌",h.Context?.Hand,Ink,ActionOf(h).Split(" → ")[0]);
        Tags(left,"药水",h.Context?.Potions,Green);
        var delta=h.ActionAfterPwin-h.Pwin;
        TextCell(right,ActionOf(h),19,Mark,wrap:true);
        if(h.Reconstructed) TextCell(right,"按实战操作重放后补算",14,Muted);
        else if(h.LiveResult) TextCell(right,"实战时保存的 AI 结果",14,Muted);
        if(Compact && (Tight || DetailWidth>=855)){
            var move=Row(right,5);
            TextCell(move,$"{Pc(h.Pwin)}  →  {Pc(h.ActionAfterPwin)}",18,ResultBlue);
            if(delta is {} d) TextCell(move,Delta(d),15,d==0?Muted:d>0?Green:Red,right:true);
        } else {
            TextCell(right,$"{Pc(h.Pwin)}  →  {Pc(h.ActionAfterPwin)}",20,ResultBlue);
            if(delta is {} d) TextCell(right,Delta(d),15,d==0?Muted:d>0?Green:Red);
        }
        if(h.QueuedExecution || h.Observation is "temporary_pick" or "deselect") return;
        RuleAB(right);
        var title=Row(right,5);TextCell(title,"操作与目标",14,Muted);TextCell(title,"推荐权重",14,Muted,83,true);
        var sorted=h.Top.OrderByDescending(o=>o.Prob).ToList();
        for(int i=0;i<sorted.Count;i++){
            var op=sorted[i];var row=Row(right,4);
            TextCell(row,Clean(op.Label),16,op.Played?Mark:Ink,wrap:true);
            if(op.Played)TextCell(row,"实选",14,Mark,34,true);
            if(i==0 && op.Prob.HasValue)TextCell(row,"权重最高",14,AiPurple,60,true);
            TextCell(row,Pc(op.Prob),16,AiPurple,67,true);
            if(op.Prob is {} q){
                var bar=new Control{CustomMinimumSize=new Vector2(0,4),TooltipText="AI 推荐权重，不代表通关率"};
                right.AddChild(bar);bar.Draw+=()=>{
                    bar.DrawRect(new Rect2(Vector2.Zero,bar.Size),Rule);
                    bar.DrawRect(new Rect2(0,0,(float)Math.Clamp(q,0,1)*bar.Size.X,bar.Size.Y),op.Played?Gold:AiPurple);
                };
            }
        }
        if(sorted.Count==0)TextCell(right,"本节点没有推荐记录",15,Muted);
    }

    private void RoundNav(HBoxContainer nav,JsonElement diff,JsonElement replay)
    {
        var idx=Array.IndexOf(_rounds,_round);
        Pick(nav,"←",()=>StepLab(-1),disabled:idx<=0);
        Pick(nav,"→",()=>StepLab(1),disabled:idx>=_rounds.Length-1);
        if(!UseRail){
            var turns=_rounds;
            Menu(nav,turns.Select(i=>$"第 {i} 回合").ToList(),idx,i=>ChooseRound(turns[i]),117);
        }
        if(_lens==Lens.Rounds){
            string hint=Valid(diff)?$"共 {Num(diff,"totalTurns")} 回合   ·   {Num(diff,"diffTurns")} 处分歧"+(Yes(diff,"fromCache")?"   ·   本地结果":""):
                "从实战各回合的开局出发，AI 每次只打一回合";
            string shortHint=Valid(diff)?$"{Num(diff,"totalTurns")} 回合 · {Num(diff,"diffTurns")} 处分歧":"AI 按实战开局，逐回合独立模拟";
            TextCell(nav,Tight?shortHint:hint,15,Muted,wrap:true).TooltipText=hint;
            if(Valid(diff)) Pick(nav,"重新对比",()=>RequestLab(0,true),disabled:_combatPanel.ManualBusy);
            Pick(nav,$"从 T{_round} 重打",()=>ReplayAt(_round),disabled:_combatPanel.ManualBusy);
        } else {
            string summary=Valid(replay)?$"实战  {Outcome(replay,"player")}     ·     AI  {Outcome(replay,"model")}     ·     接管 {Num(replay,"modelTurns")} 回合"+(Yes(replay,"fromCache")?"   ·   本地结果":""):
                $"从第 {_first} 回合起，AI 连续打到战斗结束";
            string compact=Valid(replay)?$"实战 {Outcome(replay,"player")}  ·  AI {Outcome(replay,"model")}  ·  接管 {Num(replay,"modelTurns")} 回合":summary;
            TextCell(nav,Tight?compact:summary,Tight?15:16,Valid(replay)?Mark:Muted,wrap:true).TooltipText=summary;
        }
    }
    private static string Outcome(JsonElement v,string who)
    {
        var win=Field(v,who+"Won").ValueKind switch {JsonValueKind.True=>"胜",JsonValueKind.False=>"负",_=>"—"};
        return $"{win}  {Number(Num(v,who+"FinalHp"))} HP";
    }
    private void ReplayHeader(int[] real,JsonElement replay)
    {
        var line=Row(_lab,8);
        TextCell(line,"重打起点",16,Muted,68);
        var choices=real.Append(1).Distinct().Order().ToArray();
        Menu(line,choices.Select(t=>t==1?"战斗开始":$"第 {t} 回合开始").ToList(),Array.IndexOf(choices,_first),
            i=>{_first=choices[i];ChooseRound(_first);},169);
        Pick(line,Valid(replay)?"重新模拟":"开始 AI 重打",()=>{ChooseRound(_first);RequestLab(_first,Valid(replay));},true,_combatPanel.ManualBusy);
        TextCell(line,_first==1?"AI 整场独立重打":$"前 {_first-1} 回合沿用玩家实战",15,Muted,wrap:true);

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
    private void Rail(HBoxContainer parent,JsonElement diff,JsonElement replay)
    {
        var isReplay=_lens==Lens.Replay;
        var rail=Vertical(Surface(parent,241,false),6);
        TextCell(rail,isReplay?"连续重打":"回合一览",17,Gold);
        var title=Row(rail,2);
        TextCell(title,"回合",14,Muted,44);
        TextCell(title,"实战",14,ResultBlue,44,true);
        TextCell(title,"AI",14,AiPurple,46,true);
        TextCell(title,isReplay?"路线":"结果",14,Muted,right:true);
        RuleAB(rail);
        var sc=new ScrollContainer{SizeFlagsVertical=Grow,HorizontalScrollMode=ScrollContainer.ScrollMode.Disabled,CustomMinimumSize=new Vector2(0,164)};
        rail.AddChild(sc);
        var rows=Vertical(sc,3);rows.SizeFlagsHorizontal=Grow;
        foreach(int t in _rounds){
            var e=Turn(diff,t);
            var player=ActualHp(t,diff);
            var model=isReplay?ReplayHp(replay,t):Num(e,"modelHpAfter");
            bool has=Valid(e)&&Yes(e,"ok"),different=has && Yes(e,"isDiff");
            var tag=isReplay?(t<_first?"实战":model.HasValue?"接管":"—"):has?(different?"分歧":"等价"):"未比";
            var b=Pick(rows,"",()=>ChooseRound(t),t==_round,tip:$"第 {t} 回合 · 回合末血量");
            b.CustomMinimumSize=new Vector2(0,Compact?33:39);
            var line=Row(b,2); Fill(line);line.OffsetLeft=5;line.OffsetRight=-5;
            line.MouseFilter=Control.MouseFilterEnum.Ignore;
            TextCell(line,"T"+t,16,t==_round?Mark:Ink,39);
            TextCell(line,Number(player),16,ResultBlue,44,true);
            TextCell(line,Number(model),16,AiPurple,46,true);
            TextCell(line,tag,14,isReplay && model.HasValue?AiPurple:!isReplay && different?Gold:Muted,right:true);
            foreach(var c in line.GetChildren().OfType<Control>())c.MouseFilter=Control.MouseFilterEnum.Ignore;
            if(t==_round){
                Callable.From(()=>{if(GodotObject.IsInstanceValid(sc)&&sc.IsInsideTree()&&GodotObject.IsInstanceValid(b)&&b.IsInsideTree())sc.EnsureControlVisible(b);}).CallDeferred();
            }
        }
        TextCell(rail,"回合末血量 · HP",14,Muted);
    }
    private void Compare(VBoxContainer body,JsonElement diff)
    {
        var t=Turn(diff,_round);
        var have=Valid(t)&&Yes(t,"ok");
        string reason=!have?"尚未对比":!Yes(t,"isDiff")?"结果等价":
            "分歧  ·  "+string.Join("、",Many(t,"reasons").Select(v=>CombatReviewPanel.Reason(v.GetString()??"")));
        var head=Row(body,8);
        TextCell(head,$"第 {_round} 回合",18,Mark,118);
        TextCell(head,reason,16,have && Yes(t,"isDiff")?Gold:Muted,right:true,wrap:true);
        var hp=Num(t,"playerHpAfter");var ai=Num(t,"modelHpAfter");
        var beginning=_hands.FirstOrDefault(h=>h.Round==_round)?.Hp;
        var note=have?"从相同局面出发":"当前显示实战记录";
        if(beginning.HasValue) note+=$"   ·   起始 {Number(beginning)} HP";
        if(hp.HasValue&&ai.HasValue)note+=hp==ai?"   ·   回合末血量相同":$"   ·   AI 回合末 {(ai>hp?"多":"少")} {Math.Abs(ai.Value-hp.Value)} HP";
        TextCell(body,note,15,Muted,wrap:true);
        BoxContainer cards=Tight?Vertical(body,10):Row(body,10);cards.SizeFlagsVertical=Grow;
        var real=Sheet(cards,"实战    "+Number(ActualHp(_round,diff))+" HP",Mark);
        PlayerSequence(real,t);
        var model=Sheet(cards,"AI 单回合    "+Number(ai)+" HP",AiPurple);
        if(have)Sequence(model,Many(t,"modelActions").Select(CombatReviewPanel.FormatModelAction),true);
        else if(_combatPanel.ManualBusy)TextCell(model,"等待分析完成…",16,Muted);
        else {
            TextCell(model,"从每个回合开头独立模拟，对照双方的打法和回合末状态。",16,Muted,wrap:true);
            Pick(model,"分析本场分歧",()=>RequestLab(0),true);
        }
    }
    private void ReplayBody(VBoxContainer body,JsonElement replay)
    {
        var t=Turn(replay,_round);
        TextCell(body,$"第 {_round} 回合    ·    "+(_round<_first?"接管前":_first==1?"整场重打":$"第 {_first} 回合开始接管"),17,Mark);
        BoxContainer cards=Tight?Vertical(body,10):Row(body,10);cards.SizeFlagsVertical=Grow;
        var original=Turn(Result(0),_round);
        var real=Sheet(cards,"实战    "+Number(ActualHp(_round,Result(0)))+" HP",Mark);
        PlayerSequence(real,original);
        var model=Sheet(cards,"AI 连续重打    "+Number(ReplayHp(replay,_round))+" HP",AiPurple);
        if(Valid(t)) Sequence(model,Many(t,"actions").Select(CombatReviewPanel.FormatModelAction),true);
        else TextCell(model,_round<_first?"该回合保留玩家实战。":Valid(replay)?"没有对应的接管回合。":_combatPanel.ManualBusy?"正在计算…":_first==1 && _combatPanel.Automatic && _combatPanel.BusyFloor==_floor?"正在自动重打…":"选择起点，点击「开始 AI 重打」。",16,Muted,wrap:true);
        TextCell(body,"连续重打时，双方可能从不同局面开始本回合。",14,Muted);
    }
    private void PlayerSequence(VBoxContainer col,JsonElement turn)
    {
        if(Valid(turn) && Field(turn,"playerActions").ValueKind==JsonValueKind.Array){
            var actions=Many(turn,"playerActions").ToList();
            Position? Match(JsonElement a){
                int? serial=Num(a,"serial");
                var session=Field(a,"session").ToString();
                var verb=Field(a,"verb").ToString();
                if(serial is >0 && session.Length>0 && Num(a,"seq") is int seq){
                    var matched=_hands.Where(h=>h.Session==session && h.Round==_round && h.Serial==serial &&
                        h.CombatSequence==seq && !h.Automatic && string.Equals(h.Verb,verb,StringComparison.OrdinalIgnoreCase)).ToArray();
                    if(matched.Length==1) return matched[0];
                }
                if(serial is not >0 || session.Length==0 || actions.Count(x=>Num(x,"serial")==serial && Field(x,"session").ToString()==session)!=1) return null;
                var exact=_hands.Where(h=>h.Round==_round && h.Session==session && h.Serial==serial &&
                    !h.Automatic && string.Equals(h.Verb,verb,StringComparison.OrdinalIgnoreCase)).ToArray();
                return exact.Length==1 ? exact[0] : null;
            }
            Sequence(col,actions.Select(CombatReviewPanel.FormatPlayerAction),false,actions.Select(Match).ToArray());
        }
        else{
            TextCell(col,"实录决策画面",14,Muted);
            var rows=_hands.Where(h=>h.Round==_round).ToArray();
            Sequence(col,rows.Select(ActionOf),false,rows);
        }
    }
    private void Sequence(VBoxContainer p,IEnumerable<string> actions,bool ai,Position?[]? links=null)
    {
        int k=0;
        foreach(var action in actions){
            var row=Row(p,6);
            TextCell(row,(++k).ToString("00"),14,Muted,26);
            bool end=action=="结束回合";
            var formatted=Clean(action);
            int target=formatted.LastIndexOf('(');
            if(target>0 && formatted.EndsWith(')')) formatted=formatted[..target]+" → "+formatted[(target+1)..^1];
            var link=links?[k-1];
            if(link==null)
                TextCell(row,formatted,16,end?Muted:ai?AiPurple:Ink,wrap:true);
            else{
                var button=Pick(row,formatted+"   ›",()=>ChooseHand(link),tip:$"{formatted}\n逐手查看   {Pc(link.Pwin)} → {Pc(link.ActionAfterPwin)}");
                button.SizeFlagsHorizontal=Grow;button.ClipText=true;button.CustomMinimumSize=new Vector2(0,23);
                button.Alignment=HorizontalAlignment.Left;
                button.AddThemeFontSizeOverride("font_size",16);
                button.AddThemeStyleboxOverride("normal",new StyleBoxEmpty());
                button.AddThemeStyleboxOverride("hover",Box(Slate,Rule,0,0));
                button.AddThemeStyleboxOverride("pressed",Box(AmberShade,Rule,0,0));
                button.AddThemeColorOverride("font_color",Mark);
                if(link.ActionAfterPwin-link.Pwin is {} change && Math.Abs(change)>=.0001)
                {
                    var cell=TextCell(row,$"{change*100:+0.00;-0.00} 个百分点",14,change>0?Green:Red,112,true);
                    cell.TooltipText="实战预计通关率变化  ·  "+Delta(change);
                }
            }
            RuleAB(p);
        }
        if(k==0)TextCell(p,"没有操作记录",15,Muted);
    }
}
