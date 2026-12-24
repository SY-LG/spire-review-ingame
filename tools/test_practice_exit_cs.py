"""Run the production exit state machine with delayed saves and a simulated menu."""
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


PROGRAM = r"""
using static Harness;
await TestExit();

enum PracticeState { Idle, Preparing, Playing, Exiting }
class RunState {}
class Node { public enum ProcessModeEnum { Always, Disabled } }
class NMainMenu : Node
{
    public ProcessModeEnum ProcessMode;
    public bool IsInsideTree() => true;
    public int Refreshes;
    public void RefreshButtons()
    {
        if (Harness.Isolated || SaveManager.Instance.Progress != "official") throw new Exception("premature refresh");
        Refreshes++;
    }
}
class GodotObject { public static bool IsInstanceValid(object o) => true; }
class GD { public static void Print(string s){} public static void PushError(string s){} public static void PushWarning(string s){} }
class RunManager
{
    public static RunManager Instance = new();
    public RunState? State;
    public RunState? DebugOnlyGetState() => State;
    public void CleanUp(bool graceful) { State = null; Harness.Cleaned(); }
}
class SaveManager
{
    public static SaveManager Instance = new();
    public string Progress = "practice";
    public Task? CurrentRunSaveTask;
}
class PracticeSaveStore { public bool Deleted; public void DeleteSessionDirectory() => Deleted = true; }
class Audit { public static string FormatSummary() => ""; }

static class Harness
{
    static readonly object Gate = new();
    static bool _isIsolated = true, _allowLiveAdvisor = true, _exitingToMenuOrTimeline;
    public static bool Isolated => _isIsolated;
    static PracticeState _state = PracticeState.Playing;
    static string _sessionId = "one";
    static string? _savedOriginalProgress = "official", _pendingMenuExitReason;
    static RunState? _ownedRunState = new();
    static PracticeSaveStore? _practiceStore = new();
    static object? _practiceMigration, _practiceRunSaveManager;
    static Task? _exitTask;
    static CancellationTokenSource? _sessionCts = new();
    static (NMainMenu menu, Node.ProcessModeEnum mode)? _waitingMenu;
    static void SetAdvisorSettingsModelButtonsLocked(bool value) {}
    static event Action<string>? Exited;
    public static void Cleaned() => AfterCleanUpPostfix();

    __METHODS__

    public static async Task TestExit()
    {
        var run = RunManager.Instance;
        var save = SaveManager.Instance;
        var store = _practiceStore!;
        var menu = new NMainMenu();
        var reasons = new List<string>();
        Exited += reasons.Add;
        await ExitAsync("wrong", "old");
        Cleaned(); // an ordinary practice reload
        if (!Isolated || reasons.Count > 0) throw new Exception("stale or ordinary cleanup exited");
        var first = new TaskCompletionSource();
        var last = new TaskCompletionSource();
        save.CurrentRunSaveTask = first.Task;
        SetPendingMenuExitReason("error:abort");
        MarkExitToMenuPrefix();
        Cleaned();
        var pending = ExitAsync("duplicate", "one");
        if (pending.IsCompleted || !ReferenceEquals(pending, ExitAsync()) ||
            _allowLiveAdvisor || RefreshMenuPrefix(menu) || RefreshMenuPrefix(menu) ||
            menu.ProcessMode != Node.ProcessModeEnum.Disabled) throw new Exception("exit was not isolated");
        save.CurrentRunSaveTask = last.Task;
        first.SetResult();
        if (!Isolated || store.Deleted || save.Progress != "practice" || pending.IsCompleted)
            throw new Exception("released with pending save");
        last.SetResult();
        await pending;
        if (Isolated || !store.Deleted || save.Progress != "official" || menu.Refreshes != 1 ||
            menu.ProcessMode != Node.ProcessModeEnum.Always || !reasons.SequenceEqual(new[] {"error:abort"}))
            throw new Exception("original save/menu not restored exactly once");
        _sessionId = "two";
        _isIsolated = true;
        _savedOriginalProgress = "original";
        _ownedRunState = new();
        var unknown = run.State = new();
        await ExitAsync("leave", "two");
        if (run.State != unknown || !Isolated || !reasons.Last().StartsWith("error:"))
            throw new Exception("unowned run changed");
        run.State = _ownedRunState;
        _savedOriginalProgress = null;
        await ExitAsync();
        if (!Isolated || save.Progress != "official" || !reasons.Last().StartsWith("error:"))
            throw new Exception("lost original released isolation");
        Console.WriteLine("PASS delayed/replaced saves, duplicate exit, menu cache, SL, stale session and ownership");
    }
}
"""


if __name__ == "__main__":
    text = (Path(__file__).resolve().parents[1] / "source/PracticeSandbox.cs").read_text(encoding="utf-8")
    methods = (text[text.index("    public static Task ExitAsync"):text.index("    private static void ExitSyncImmediate")]
               + text[text.index("    public static void SetPendingMenuExitReason"):text.rindex("}")])
    with TemporaryDirectory(prefix="spire-exit-") as directory:
        root = Path(directory)
        (root / "Program.cs").write_text(PROGRAM.replace("__METHODS__", methods), encoding="utf-8")
        (root / "NuGet.Config").write_text("<configuration><packageSources><clear/></packageSources></configuration>")
        (root / "Exit.csproj").write_text("""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><OutputType>Exe</OutputType><TargetFramework>net9.0</TargetFramework>
    <Nullable>enable</Nullable><ImplicitUsings>enable</ImplicitUsings><NoWarn>0414</NoWarn></PropertyGroup>
</Project>""")
        subprocess.run([sys.argv[1], "run", "-c", "Release", "-p:UseSharedCompilation=false"],
                       cwd=root, check=True, timeout=75)
