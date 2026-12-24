"""Headless Harmony smoke test using installed game assemblies and in-memory fixtures.

Usage: python tools/test_run_journal_cs.py DOTNET_SDK_EXE GAME_DIRECTORY
"""
from pathlib import Path
import hashlib
import json
import subprocess
import sys
import tempfile
from xml.sax.saxutils import escape


PROGRAM = r'''
using System.Runtime.CompilerServices;
using System.Text;
using HarmonyLib;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Models.Cards;
using MegaCrit.Sts2.Core.Rewards;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Runs.History;
using MegaCrit.Sts2.Core.Saves;
using MegaCrit.Sts2.Core.Saves.Runs;
using SpireAdvisor.Net;
using SpireReviewInGame;

// No real game state or save files are read. Populate only the fields queried
// by the recorder and drive lifecycle callbacks that normally need Godot.
static T Blank<T>() => (T)RuntimeHelpers.GetUninitializedObject(typeof(T));
static void Set(object o, string key, object value) =>
    AccessTools.Field(o.GetType(), key.StartsWith('_') ? key : $"<{key}>k__BackingField").SetValue(o, value);
static void Call(Type type, string name, params object?[] args) =>
    AccessTools.Method(type, name).Invoke(null, args);
static void Journal(string name, params object?[] args) => Call(typeof(RunJournal), name, args);
static void RewardHook(string name, params object?[] args) => Call(typeof(RewardActionRecorder), name, args);

var root = Environment.CurrentDirectory;
using var journal = new RunJournal(root);
using var rewards = new RewardActionRecorder();
using var checkpoints = new ReplayCheckpointRecorder(Path.Combine(root, "checkpoints"), typeof(GodotFileIo));
var manager = RunManager.Instance;
var player = Blank<Player>();
var deck = Blank<CardPile>();
Set(deck, "_cards", new List<CardModel>());
Set(player, "Deck", deck);
Set(player, "Creature", Blank<Creature>());
Set(player, "_potionSlots", new List<PotionModel>());
Set(player, "_relics", new List<RelicModel>());
Set(player, "_gold", 10);
var run = Blank<RunState>();
var rng = Blank<RunRngSet>();
Set(rng, "StringSeed", "TEST");
Set(run, "Rng", rng);
Set(run, "_players", new List<Player> {player});
var history = new List<List<MapPointHistoryEntry>> { new() };
Set(run, "_mapPointHistory", history);
Set(manager, "_startTime", 789L);
Set(manager, "State", run);
Set(player, "_runState", run);
Journal("NewRun", run);
Journal("Launch", manager);
if (RunJournal.Capture() != null) throw new Exception("action recorded before first room");
history[0].Add(Blank<MapPointHistoryEntry>());
var req = new Request { Serial=23, Frame=new byte[256] };
req.Frame[64]=4;
req.Header["op"]="infer";
req.Header["game"]="independent";
req.Header["peek"]=true;
Journal("Frame", req);
req.Frame[64]=0; // the archived payload must already be immutable
var gold = Blank<GoldReward>();
Set(gold, "Player", player);
Set(gold, "Amount", 12);
var set = Blank<RewardsSet>();
Set(set, "Rewards", new List<Reward> { Blank<GoldReward>(), Blank<GoldReward>(), gold });
RewardHook("SetPrefix", set);
RewardHook("BeginPrefix", gold);
Set(player, "_gold", 22);
AccessTools.PropertySetter(typeof(Reward), "SuccessfullySelected").Invoke(gold, new object[] { true });
var dto = Blank<SerializableRun>();
Journal("Snapshot", dto);
var stale = RunJournal.Capture()!;
if (stale.Serial != 0) throw new Exception("reused a consumed frame");
RunJournal.Commit(stale, "EVENT", "CHOOSE_OPTION", new { pos=2 });
history[0].Add(Blank<MapPointHistoryEntry>());
RunJournal.Gap("late callback", stale);
history[0].RemoveAt(1);
var bytes = Encoding.UTF8.GetBytes("""{"start_time":789,"rng":{"seed":"TEST"},"current_act_index":0,"visited_map_coords":[]}""");
var write = new TaskCompletionSource();
Journal("BeginSave", dto, false, null);
await Task.Yield();
Call(typeof(ReplayCheckpointRecorder), "AfterWriteAsync", "current_run.save", bytes, write.Task);
Journal("EndSave", (object?)null);
write.SetResult();
var result = Blank<ReadSaveResult<SerializableRun>>();
var loaded = Blank<SerializableRun>();
Set(result, "SaveData", loaded);
Journal("BeginRead", (object?)null);
Journal("ReadFile", "current_run.save", Encoding.UTF8.GetString(bytes));
Journal("ReadResult", result);
Journal("EndRead", (object?)null);
Journal("LoadRun", run, loaded);
Journal("Launch", manager);
RunJournal.Commit(stale, "EVENT", "CHOOSE_OPTION", new { pos=3 });
RunJournal.Gap("stale", stale);
PracticeSandbox.IsIsolated = true;
if (RunJournal.Capture() != null) throw new Exception("practice capture");
Journal("Frame", req);
PracticeSandbox.IsIsolated = false;
var current = RunJournal.Capture()!;
if (current.Session != "" || current.Serial != 0) throw new Exception("cross-stream serial");
RunJournal.Combat("final", null);
RunJournal.Combat("final", true);
var stats = Blank<PlayerMapPointHistoryEntry>();
Set(stats, "CardChoices", new List<CardChoiceHistoryEntry>());
Set(history[0][0], "PlayerStats", new List<PlayerMapPointHistoryEntry> { stats });
var cardReward = Blank<CardReward>();
Set(cardReward, "Player", player);
var offers = new List<CardCreationResult>();
Set(cardReward, "_cards", offers);
CardModel Offer(string name)
{
    var model = Blank<StrikeIronclad>();
    var id = Blank<ModelId>();
    Set(id, "Entry", name);
    Set(model, "Id", id);
    var creation = Blank<CardCreationResult>();
    Set(creation, "_modifiedCard", model);
    offers.Add(creation);
    return model;
}
void Input(string? alternative, CardModel? model) =>
    AccessTools.Method(typeof(RewardActionRecorder), "RecordCardInput")
        .Invoke(rewards, new object?[] { null, alternative, model });
Offer("ORIGINAL");
set.Rewards.Add(cardReward);
RewardHook("SetPrefix", set);
RewardHook("BeginPrefix", cardReward);
Input("REROLL", null);
offers.Clear();
Offer("OTHER");
var picked = Offer("CHOSEN");
RewardHook("RerolledPostfix", cardReward);
Input(null, picked);
((List<CardModel>)deck.Cards).Add(picked);
var serialized = Blank<SerializableCard>();
Set(serialized, "Id", picked.Id);
stats.CardChoices.Add(new CardChoiceHistoryEntry { Card=serialized, wasPicked=true });
AccessTools.PropertySetter(typeof(Reward), "SuccessfullySelected").Invoke(cardReward, new object[] { true });
RewardHook("BeginPrefix", cardReward);
Input("Skip", null);
RewardHook("SelectPostfix", cardReward, Task.FromResult(false));
RewardHook("BeginPrefix", cardReward);
RewardHook("SelectPostfix", cardReward, Task.FromResult(false)); // backing out isn't Skip
RewardHook("BeginPrefix", cardReward);
Input("Skip", null);
RewardHook("SelectPostfix", cardReward, Task.FromCanceled<bool>(new CancellationToken(true)));
Journal("Snapshot", loaded);
Journal("BeginSave", loaded, false, null);
var late = RunJournal.CurrentSave;
Journal("EndSave", (object?)null);
var ended = Blank<RunHistory>();
Set(ended, "StartTime", 789L);
Set(ended, "Seed", "TEST");
Set(ended, "Win", true);
Journal("EndRun", ended);
RunJournal.Saved(late, bytes);
if (RunJournal.IsRecording) throw new Exception("recording after end");
if (RunJournal.Error != null) throw new Exception(RunJournal.Error);
namespace SpireReviewInGame { static class PracticeSandbox { public static bool IsIsolated; } }
'''


def main():
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "SpireReviewInGame/bridge"))
    import run_journal

    sdk, game = sys.argv[1:]
    data = Path(game) / "data_sts2_windows_x86_64"
    refs = [data / (name + ".dll") for name in ("GodotSharp", "0Harmony", "sts2")]
    refs.append(Path(game) / "mods/SpireAdvisor/SpireAdvisor.dll")
    sources = ("RunJournal", "RewardActionRecorder", "ReplayCheckpointRecorder", "RelicEvidence")
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        items = "".join(f'<Reference Include="{p.stem}" HintPath="{escape(str(p))}"/>' for p in refs)
        items += "".join(f'<Compile Include="{escape(str(root))}/source/{s}.cs"/>' for s in sources)
        (folder / "Program.cs").write_text(PROGRAM, encoding="utf8")
        (folder / "NuGet.Config").write_text("<configuration><packageSources><clear/></packageSources></configuration>")
        (folder / "Fixture.csproj").write_text(f"""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><TargetFramework>net9.0</TargetFramework><Nullable>enable</Nullable>
    <ImplicitUsings>enable</ImplicitUsings><OutputType>Exe</OutputType></PropertyGroup>
  <ItemGroup>{items}</ItemGroup></Project>""", encoding="utf8")
        subprocess.run([sdk, "run", "-c", "Release"], cwd=folder, timeout=90, check=True)
        assert not (folder / "reward-actions.jsonl").exists()
        key = hashlib.sha256(b"TEST").hexdigest()[:16].upper()
        assert (folder / "recordings" / f"789-{key}.journal").read_text().strip() == "0.15.0"
        events = [json.loads(line) for line in (folder / "run-journal.jsonl").read_bytes().splitlines()]
        assert [e["type"] for e in events] == [
            "start", "frame", "action", "action", "gap", "save", "load", "combat_begin", "combat_end",
            "action", "action", "action", "action", "action", "end"
        ], events
        start, frame, claim, _, gap, save, load, *_ = events
        assert gap["floor"] == 1
        assert start["floor"] == 0 and frame["floor"] == 1
        obs = (folder / "observations" / frame["stream"] / "2.bin").read_bytes()
        assert obs[64] == 4 and frame["sha"] == hashlib.sha256(obs).hexdigest().upper()
        assert claim["serial"] == 23 and claim["capturedThrough"] == 2
        assert claim["data"]["pos"] == 2 and claim["data"]["amount"] == 12
        assert (claim["before"]["gold"], claim["after"]["gold"]) == (10, 22)
        assert save["through"] == load["through"] == 3
        assert save["checkpoint"] == load["checkpoint"] and save["stream"] == load["parentStream"]
        assert save["stream"] != load["stream"] and load["seq"] == 1
        menu, reroll, pick, menu2, skip = events[9:14]
        assert menu["kind"] == "REWARD" and menu["id"] == reroll["parent"] == pick["parent"]
        assert reroll["data"]["alternative"] == "REROLL" and reroll["data"]["offers"][0]["id"] == "ORIGINAL"
        assert pick["verb"] == "PICK_OFFER_CARD" and pick["data"]["slot"] == 1
        assert pick["before"]["deck"] == [] and pick["after"]["deck"] == [{"id": "CHOSEN", "upgrade": 0}]
        assert skip["verb"] == "SKIP" and menu2["id"] == skip["parent"]
        assert events[-1]["won"] is True
        plan = run_journal.load(folder, dict(seed="TEST", start_time=789, win=True))
        assert plan.discarded == 1 and plan.reloads == [1] and not plan.unsafe
        assert len(plan.actions) == 6 and all(e["kind"] != "EVENT" for e in plan.actions)
        assert plan.attempts[1] == ["final"]
        assert len(plan.checkpoints(list((folder / "checkpoints").rglob("*.save")))) == 1
        print("PASS: Harmony, reward positions, reroll/pick/skip, independent states, save cursor, reload, isolation and end")


if __name__ == "__main__":
    main()
