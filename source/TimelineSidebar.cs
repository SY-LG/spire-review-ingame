using Godot;

namespace SpireReviewInGame;

internal sealed partial class ReviewView
{
    private const int SidebarWidth=301;
    private Button _collapse=null!;
    private bool SideList=>(_pile.HasValue || !_collapsed) && !_showSide;
    private float DetailWidth=>_tree.Root.GetVisibleRect().Size.X*.93f-38-
        (_showSide || SideList ? SidebarWidth+16 : 0);
    private bool Tight=>DetailWidth<740;

    private void MountOverview(HBoxContainer tabs,Control side)
    {
        var columns=side.GetParent();
        _overview=Surface(columns,SidebarWidth,false);
        columns.MoveChild(_overview,side.GetIndex()+1);
        _stack=Vertical(_overview,8);
        _collapse=Pick(tabs,"收起总览",()=>{
            if(_pile.HasValue){ CloseInventory(); return; }
            _collapsed=!_collapsed;
            _dirty=_reveal=true;
        });
        _tree.Root.SizeChanged+=OnOverviewResize;
    }
    private void ToggleRunList()
    {
        CloseInventory();
        _showSide=!_showSide;
        _dirty=_reveal=true;
    }
    private void OnOverviewResize()
    {
        if(InLab)_dirty=_reveal=true;
    }
    private void ShowLists(bool battleTab)
    {
        // The run picker and timeline occupy the same slot, including while loading.
        bool ready=battleTab && _report!=null;
        bool wasVisible=_side.Visible;
        _side.Visible=!ready || _showSide;
        _overview.Visible=ready && SideList;
        _collapse.Visible=ready && !_showSide;
        _sideSwitch.Visible=ready;
        _collapse.Text=_pile.HasValue?"收起明细":_collapsed?"展开总览":"收起总览";
        _sideSwitch.Text=_showSide?"返回战斗":"对局列表";
        _runTitle.Visible=ready && DetailWidth>595;
        if(_side.Visible && _selectedRun>=0 && _selectedRun<_runs.ItemCount &&
            (!wasVisible || !_runs.IsSelected(_selectedRun))){
            if(!_runs.IsSelected(_selectedRun))_runs.Select(_selectedRun);
            Callable.From(()=>{
                if(GodotObject.IsInstanceValid(_runs) && _runs.IsVisibleInTree())_runs.EnsureCurrentIsVisible();
            }).CallDeferred();
        }
    }
    private void PickRun(int index)
    {
        if(index<0 || index>=_index.Runs.Count || _listTask!=null)return;
        _selectedRun=index;
        Browse();
    }
}
