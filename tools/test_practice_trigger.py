"""Exercise the production practice buttons without starting Godot.

Usage: python tools/test_practice_trigger.py PATH_TO_DOTNET_SDK_EXE
"""
from pathlib import Path
import subprocess
import sys
import tempfile


HARNESS = r'''
using System.Text.Json;
using System.Text.Json.Serialization;
using Godot;
using SpireReviewInGame;

var buttons = new List<Button>();
var view = new ReviewView();
var bar = new PracticeTriggerBar(new(), "bridge", "python", view.Prepare,
    text => { var b = new Button { Text = text }; buttons.Add(b); return b; },
    (_, _, _, _) => new(), default, default, default);
var round = buttons[0];
var exact = buttons[1];
void Show(string json) => bar.ShowForPoint("test.run",
    JsonSerializer.Deserialize<Position>(json, new JsonSerializerOptions { PropertyNameCaseInsensitive = true })!,
    isCombat: true, isCombatStepTab: true);
void Check(bool ok, string name) {
    if (!ok) throw new Exception(name);
    Console.WriteLine("PASS " + name);
}

foreach (int seq in new[] {8, 9}) {
    Show($$"""{"id":"s:34/action/{{seq}}","floor":2,"round":3,"reconstructed":true,"combat_seq":{{seq}}}""");
    exact.Click();
    Check(PracticeBranch.Args == (3, seq, "s", 34L), $"shared frame 34, exact action {seq}");
}
Show("""{"id":"s:34/action/9","floor":2,"round":3,"reconstructed":true,"combat_seq":9,"queued_execution":true}""");
Check(!exact.Visible && !round.Disabled, "queued potion resolves automatically, only offer a round restart");
round.Click();
Check(PracticeBranch.Args == (3, 0, "", 0L), "turn start drops the exact action and frame");
Show("""{"id":"combat/new/action/1","floor":17,"round":1,"combat_seq":1,"reconstructed":true}""");
Check(!exact.Visible && !round.Disabled, "a replay-only action must not borrow a nearby serial");
foreach (int seq in new[] {1, 2, 3}) {
    Show($$"""{"id":"combat/new/action/{{seq}}","kind":"COMBAT","floor":17,"round":1,"serial":0,"session":"stale","combat_attempt":"new","combat_seq":{{seq}},"reconstructed":true}""");
    exact.Click();
    Check(PracticeBranch.Args == (1, seq, "", 0L) && PracticeBranch.Attempt == "new",
          $"unobserved input {seq} uses attempt and sequence only");
}
round.Click();
Check(PracticeBranch.Attempt == "" && PracticeBranch.Args == (1, 0, "", 0L), "round entry clears exact identity");
Show("""{"kind":"COMBAT","floor":17,"round":1,"serial":0,"combat_attempt":"new","combat_seq":2}""");
Check(!exact.Visible, "no exact restart on an unverified missing input");
Show("""{"id":"s:306","floor":17,"round":1,"kind":"CARDSELECT","automatic":true,"decision_verb":"SELECT_CARD"}""");
Check(!exact.Visible && round.Visible && !round.Disabled, "no exact restart for a forced pick");
Show("""{"id":"s:306","floor":17,"round":1,"kind":"CARDSELECT","automatic":true,"decision_verb":"CONFIRM_SELECTION"}""");
Check(exact.Visible, "automatic confirmation still rewinds to a real decision");
Show("""{"id":"s:306","floor":17,"round":1,"kind":"CARDSELECT","decision_verb":"SELECT_CARD","chosen":"唯一可选"}""");
Check(exact.Visible, "labels never determine whether the player had a choice");
Show("""{"id":"s:307","floor":17,"round":1,"kind":"CARDSELECT","combat_seq":7}""");
exact.Click();
Check(exact.Text == "从本次选牌开始重打" && PracticeBranch.Label.EndsWith("选牌开始") &&
      PracticeBranch.Args == (1, 0, "s", 307L), "card selection restarts at the prompt");
Show("""{"id":"t:4","floor":18,"round":2,"kind":"COMBAT"}""");
exact.Click();
Check(exact.Text == "从此手之前重打" && PracticeBranch.Label.EndsWith("此手前") &&
      PracticeBranch.Args == (2, 0, "t", 4L), "next node clears selection and previous sequence");
Show("""{"id":"s:34/action/9","floor":2,"round":3,"reconstructed":true}""");
Check(!exact.Visible && round.Visible && !round.Disabled, "missing reconstructed sequence hides only exact launch");
Show("""{"id":"s:75","floor":2,"round":3,"automatic":true,"decision_verb":"END_TURN","combat_seq":12}""");
Check(!exact.Visible && !round.Disabled, "a forced end turn cannot be an exact handoff");
Show("""{"id":"s:75/action/13","floor":2,"round":4,"decision_verb":"PLAY_CARD","combat_seq":13,"reconstructed":true}""");
exact.Click();
Check(PracticeBranch.Args == (4, 13, "s", 75L), "next turn on the same scan keeps its own round and sequence");
bar.ShowForPoint("test.run", JsonSerializer.Deserialize<Position>(
    """{"review_kind":"route","review_source":"s:54","floor":8,"stage":"商店奖励"}""",
    new JsonSerializerOptions { PropertyNameCaseInsensitive = true })!, isCombat: false, isCombatStepTab: false);
round.Click();
Check(!exact.Visible && round.Text.Contains("选路前") &&
      PracticeBranch.Room == ("room", "route", "s:54", false, false),
      "route uses its own recorded map, without forcing a reward or shop");

Check(!view.Return() && view.Visible, "a preflight without takeover cannot schedule a return");
view.Page = "A / battle 18 / turn 2 / hand 4";
Show("""{"id":"t:4","floor":18,"round":2,"kind":"COMBAT"}""");
exact.Click();
view.Page = "another hand during bridge lookup";
PracticeSandbox.IsIsolated = true;
PracticeBranch.TakeOver!();
Check(!view.Visible && !view.Return(), "practice hides review until isolation is released");
PracticeBranch.TakeOver();
PracticeBranch.TakeOver();
view.Page = "B / turn 8";
round.Click();
PracticeBranch.TakeOver!();
NRun.Instance = new();
PracticeSandbox.IsIsolated = false;
Check(!view.Return() && !view.Visible, "do not reopen over an unloading practice scene");
NRun.Instance = null;
Check(view.Return() && view.Visible && view.Page == "A / battle 18 / turn 2 / hand 4",
      "restarts and another in-practice launch retain the original click");
Check(!view.Return(), "ordinary menu visits never reuse the consumed return");
view.Page = "C / turn 5";
round.Click();
PracticeBranch.TakeOver!();
view.Page = "D";
Check(view.Return() && view.Page == "C / turn 5", "a new session has its own return location");
round.Click();
PracticeBranch.TakeOver!();
RunManager.Instance.Active = new();
Check(!view.Return() && !view.Visible, "never reopen over an official run");
RunManager.Instance.Active = null;
Check(!view.Return(), "no delayed return after an official run ends");

namespace SpireReviewInGame {
    static class PracticeBranch {
        public static Action? TakeOver;
        public static (int, int, string, long) Args;
        public static (string, string, string, bool, bool) Room;
        public static string Label = "";
        public static string Attempt = "";
        __LAUNCH_SIGNATURE__ {
            TakeOver = closeReviewOverlay;
            Args = (turn, targetSeq, advisorSession, advisorSerial);
            Attempt = attemptId;
            Room = (kind, reviewCategory, reviewSource, postRoom, openShop);
            Label = label;
            return Task.FromResult((true, ""));
        }
    }
    static class PracticeSandbox {
        public static bool IsIsolated;
        public static PracticeState State => PracticeState.Idle;
        public static bool CanLaunch(out string reason) { reason = ""; return true; }
    }
    enum PracticeState { Idle }
    class NRun { public static NRun? Instance; }
    class RunManager {
        public static RunManager Instance = new();
        public object? Active;
        public object? DebugOnlyGetState() => Active;
    }
    class ReviewView {
        public string Page = "";
        public bool Visible => _overlay.Visible;
        public Action Prepare() => PreparePractice();
        public bool Return() => ReturnFromPractice();
        private Control _overlay = new(), _open = new();
        private Control? _activeDialog = null;
        private void TickReplayQueue() {}
        private sealed class PracticeOrigin(ReviewView view) {
            readonly string page = view.Page;
            public void Restore(ReviewView target) => target.Page = page;
        }
        __RETURN_FLOW__
    }
    __MODELS__
}
namespace Godot {
    record struct Color(float Red, float Green, float Blue);
    record struct Vector2(float X, float Y);
    class Control {
        public enum MouseFilterEnum { Ignore }
        public bool Visible = true;
        public void Show() => Visible = true;
        public void Hide() => Visible = false;
        public void AddChild(Control c) {}
        public void AddThemeConstantOverride(string name, int value) {}
    }
    class VBoxContainer : Control {}
    class HBoxContainer : Control {}
    class ColorRect : Control {
        public Color Color;
        public Vector2 CustomMinimumSize;
        public MouseFilterEnum MouseFilter;
    }
    class Label : Control {
        public string Text = "";
        public void AddThemeColorOverride(string name, Color color) {}
    }
    class Button : Control {
        public string Text = "";
        public bool Disabled;
        public event Action? Pressed;
        public void Click() {
            if (!Visible || Disabled) throw new Exception("Inactive button: " + Text);
            Pressed!();
        }
    }
}
'''


def main():
    source = Path(__file__).resolve().parents[1] / "source"
    review = (source / "ReviewMod.cs").read_text(encoding="utf-8")
    branch = (source / "PracticeBranch.cs").read_text(encoding="utf-8")
    start = branch.index("public static async Task<(bool Ok, string Message)> StartFromBridgeAsync(")
    signature = branch[start:branch.index("{", start)].replace("async ", "")
    program = HARNESS.replace("__MODELS__", review[review.index("internal enum ReviewOrder"):])
    flow = (source / "PracticeReturn.cs").read_text(encoding="utf-8")
    program = program.replace("__RETURN_FLOW__", flow[flow.index("private PracticeOrigin? _practiceOrigin;"):
                                                    flow.index("private sealed class PracticeOrigin")])
    with tempfile.TemporaryDirectory(prefix="spire-trigger-test-") as folder:
        root = Path(folder)
        (root / "Program.cs").write_text(program.replace("__LAUNCH_SIGNATURE__", signature), encoding="utf-8")
        (root / "NuGet.Config").write_text("<configuration><packageSources><clear/></packageSources></configuration>")
        (root / "Trigger.csproj").write_text(f"""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><OutputType>Exe</OutputType><TargetFramework>net9.0</TargetFramework>
    <Nullable>enable</Nullable><ImplicitUsings>enable</ImplicitUsings></PropertyGroup>
  <ItemGroup><Compile Include="{source}/PracticeTriggerBar.cs" /></ItemGroup>
</Project>""", encoding="utf-8")
        subprocess.run([sys.argv[1], "run", "-c", "Release", "-p:UseSharedCompilation=false"],
                       cwd=root, check=True, timeout=75)


if __name__ == "__main__":
    main()
