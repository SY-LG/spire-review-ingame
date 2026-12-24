"""Check real game patch sites and room commits without launching the game.

Usage: python test_room_action_recorder.py PATH_TO_DOTNET_SDK_EXE GAME_DIRECTORY
"""
from pathlib import Path
import subprocess
import sys
import tempfile
from xml.sax.saxutils import escape


PROGRAM = r"""
using System.Reflection.Emit;
using System.Runtime.CompilerServices;
using System.Text.Json;
using HarmonyLib;
using MegaCrit.Sts2.Core.Commands;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Merchant;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Entities.RestSite;
using MegaCrit.Sts2.Core.Events;
using MegaCrit.Sts2.Core.Events.Custom.CrystalSphereEvent;
using MegaCrit.Sts2.Core.GameActions;
using MegaCrit.Sts2.Core.GameActions.Multiplayer;
using MegaCrit.Sts2.Core.Map;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Models.Cards;
using MegaCrit.Sts2.Core.Models.Events;
using MegaCrit.Sts2.Core.Models.Potions;
using MegaCrit.Sts2.Core.Models.Relics;
using MegaCrit.Sts2.Core.Multiplayer.Game;
using MegaCrit.Sts2.Core.Rewards;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Runs.History;
using SpireReviewInGame;

static T Empty<T>() => (T)RuntimeHelpers.GetUninitializedObject(typeof(T));
static void Set(object obj, string field, object value) => AccessTools.Field(obj.GetType(), field).SetValue(obj, value);
static void Check(bool ok, string message)
{
    if (!ok) throw new Exception(message + " gaps=" + string.Join(", ", RunJournal.Gaps));
}
using (var recorder = new RoomActionRecorder())
{
    Check(Harmony.GetAllPatchedMethods().Count() == 14, "room hooks missing");

    // Execute the real AddVisitedMapCoord on a minimal, in-memory RunState.
    var run = Empty<RunState>();
    Set(run, "_visitedMapCoords", new List<MapCoord>());
    Set(run, "_mapPointHistory", new List<List<MapPointHistoryEntry>> { new() { new() } });
    Set(RunManager.Instance, "<State>k__BackingField", run);
    Check(run.AddVisitedMapCoord(new(2, 6)) && !run.AddVisitedMapCoord(new(2, 6)), "travel changed");
    var move = RunJournal.Rows.Single();
    Check(move.kind == "MAP" && move.verb == "TRAVEL" && move.data.GetProperty("row").GetInt32() == 6 &&
        move.data.GetProperty("col").GetInt32() == 2, "map duplicate or wrong coordinate");
    PracticeSandbox.IsIsolated = true;
    Check(run.AddVisitedMapCoord(new(2, 7)), "practice travel changed");
    PracticeSandbox.IsIsolated = false;
    Check(RunJournal.Rows.Count == 1, "practice leaked");

    // Replace only the game bodies that would otherwise invoke networking/UI.
    // The actual Harmony prefixes, postfixed choices and finalizers still run.
    var network = new Harmony("Test.LocalGame");
    void Substitute(Type type, string name, string body) => network.Patch(AccessTools.Method(type, name),
        transpiler: new HarmonyMethod(typeof(LocalGame), body));
    Substitute(typeof(RestSiteSynchronizer), "GetLocalOptions", nameof(LocalGame.MockOptions));
    Substitute(typeof(RestSiteSynchronizer), "ChooseLocalOption", nameof(LocalGame.MockOperation));
    Substitute(typeof(PlayerChoiceSynchronizer), "SyncLocalChoice", nameof(LocalGame.MockSync));
    Substitute(typeof(DiscardPotionGameAction), "ExecuteAction", nameof(LocalGame.MockOperation));
    var rest = Empty<RestSiteSynchronizer>();
    var sync = Empty<PlayerChoiceSynchronizer>();
    var player = Empty<Player>();
    var deck = Empty<CardPile>();
    Set(player, "<Deck>k__BackingField", deck);
    CardModel[] cards = { Empty<StrikeIronclad>(), Empty<StrikeIronclad>() };
    foreach (var card in cards) Set(card, "<Id>k__BackingField", new ModelId("CARD", "STRIKE_IRONCLAD"));
    Set(deck, "_cards", cards.ToList());
    foreach (var denied in new[] { Task.FromResult(false), Task.FromCanceled<bool>(new CancellationToken(true)) })
    {
        LocalGame.Execute = () => denied;
        Check(ReferenceEquals(rest.ChooseLocalOption(0), denied), "game Task was replaced");
    }
    Check(RunJournal.Rows.Count == 1 && RunJournal.Gaps.Count == 0, "canceled operation logged");

    // Fast input: two accepted actions finish in the reverse order. Both
    // select an identical card, and the card changes before parent completion.
    var gates = new[] { new TaskCompletionSource(), new TaskCompletionSource() };
    Task<bool> Start(int i)
    {
        LocalGame.Execute = async () =>
        {
            await gates[i].Task;
            sync.SyncLocalChoice(player, (uint)i, PlayerChoiceResult.FromMutableDeckCards(new[] { cards[i] }));
            Set(cards[i], "_currentUpgradeLevel", 1);
            return true;
        };
        return rest.ChooseLocalOption(i);
    }
    var first = Start(0);
    var second = Start(1);
    Check(RunJournal.Rows.Count == 1, "input committed before settlement");
    gates[1].SetResult();
    Check(await second && !first.IsCompleted, "overlap changed");
    gates[0].SetResult();
    Check(await first, "first result changed");
    Check(RunJournal.Rows.Count == 3 && RunJournal.Rows[1].id > RunJournal.Rows[2].id, "commit order");
    foreach (var row in RunJournal.Rows.Skip(1))
    {
        var target = row.data.GetProperty("cards").EnumerateArray().Single();
        Check(row.kind == "REST" && row.verb == "CHOOSE_OPTION" &&
            target.GetProperty("deckIndex").GetInt32() == row.data.GetProperty("pos").GetInt32() &&
            target.GetProperty("upgrade").GetInt32() == 0, "crossed or late deck selection");
    }
    var potion = Empty<BloodPotion>();
    Set(potion, "<Id>k__BackingField", new ModelId("POTION", "BLOOD_POTION"));
    var slots = new List<PotionModel?> { null, potion };
    Set(player, "_potionSlots", slots);
    var discard = AccessTools.Method(typeof(DiscardPotionGameAction), "ExecuteAction");
    LocalGame.Execute = () => Task.FromResult(true);
    discard.Invoke(new DiscardPotionGameAction(player, 1, false), null);
    Check(RunJournal.Rows.Count == 3, "discard logged while potion still owned");
    LocalGame.Execute = () => { slots[1] = null; return Task.FromResult(true); };
    discard.Invoke(new DiscardPotionGameAction(player, 1, false), null);
    Check(RunJournal.Rows.Count == 4 && RunJournal.Rows.Last().verb == "DISCARD_POTION" &&
        RunJournal.Rows.Last().data.GetProperty("slot").GetInt32() == 1, "accepted discard missing");
    Substitute(typeof(CardSelectCmd), "FromChooseABundleScreen", nameof(LocalGame.MockBundle));
    var bundles = new CardModel[][] { new[] { cards[0] }, new[] { cards[1] } };
    foreach (var index in new[] { 1, -1 })
    {
        LocalGame.Select = () =>
        {
            sync.SyncLocalChoice(player, 0, PlayerChoiceResult.FromIndex(index));
            return index < 0 ? Array.Empty<CardModel>() : bundles[index];
        };
        await CardSelectCmd.FromChooseABundleScreen(player, bundles, true);
    }
    Check(RunJournal.Rows.Count == 6 && RunJournal.Rows[4].kind == "BUNDLE" &&
        RunJournal.Rows[4].data.GetProperty("pos").GetInt32() == 1 &&
        RunJournal.Rows[5].verb == "SKIP", "bundle mismatched");
    Substitute(typeof(TreasureRoomRelicSynchronizer), "OnPicked", nameof(LocalGame.MockVote));
    var treasure = Empty<TreasureRoomRelicSynchronizer>();
    var relic = Empty<BurningBlood>();
    Set(relic, "<Id>k__BackingField", new ModelId("RELIC", "BURNING_BLOOD"));
    Set(treasure, "_currentRelics", new List<RelicModel> { relic });
    LocalGame.Vote = () => {};
    treasure.OnPicked(player, 0, 0);
    Check(RunJournal.Rows.Count == 6, "unaccepted vote was committed");
    LocalGame.Vote = () => Set(treasure, "_currentRound", 1);
    treasure.OnPicked(player, 0, 0);
    LocalGame.Vote = () => Set(treasure, "_singleplayerSkipped", true);
    treasure.OnPicked(player, null, 1);
    treasure.OnPicked(player, null, 1);
    Check(RunJournal.Rows.Count == 8 && RunJournal.Rows[6].kind == "TREASURE" &&
        RunJournal.Rows[6].data.GetProperty("id").GetString() == "BURNING_BLOOD" &&
        RunJournal.Rows[7].verb == "SKIP", "treasure skip lost or repeated");

    // EventOption.Chosen is the real method. A native IsProceed option can
    // change gameplay. It can also open a separate reward transaction.
    Substitute(typeof(RewardsSetSynchronizer), "SelectLocalReward", nameof(LocalGame.MockOperation));
    Substitute(typeof(EventSynchronizer), "GetLocalEvent", nameof(LocalGame.MockEvent));
    Set(RunManager.Instance, "<EventSynchronizer>k__BackingField", Empty<EventSynchronizer>());
    var trial = LocalGame.Model = Empty<Trial>();
    Set(trial, "<IsMutable>k__BackingField", true);
    Set(trial, "<Id>k__BackingField", new ModelId("EVENT", "TRIAL"));
    var option = Empty<EventOption>();
    Set(option, "<IsProceed>k__BackingField", true);
    Set(option, "<DisableOnChosen>k__BackingField", true);
    Set(option, "<TextKey>k__BackingField", "TRIAL.DOUBLE_DOWN");
    Set(trial, "_currentOptions", new List<EventOption> { option });
    var upgrade = Empty<CardUpgradeReward>();
    Set(option, "<OnChosen>k__BackingField", (Func<Task>)(() =>
        Empty<RewardsSetSynchronizer>().SelectLocalReward(upgrade)));
    LocalGame.Execute = () =>
    {
        sync.SyncLocalChoice(player, 42, PlayerChoiceResult.FromMutableDeckCards(new[] { cards[1] }));
        return Task.FromResult(true);
    };
    await option.Chosen();
    await option.Chosen();
    Check(RunJournal.Rows.Count == 9 && RunJournal.Rows.Last().kind == "EVENT" &&
        RunJournal.Rows.Last().data.GetProperty("cards").GetArrayLength() == 0 &&
        RewardActionRecorder.Selected == upgrade && RewardActionRecorder.Cards[0].GetProperty("deckIndex").GetInt32() == 1,
        "reward target attributed to event or duplicate event recorded");

    Substitute(typeof(MerchantSynchronizer), "GetLocalInventory", nameof(LocalGame.MockInventory));
    Substitute(typeof(MerchantSynchronizer), "PurchaseLocalEntry", nameof(LocalGame.MockOperation));
    var merchant = Empty<MerchantSynchronizer>();
    var entry = Empty<MerchantCardRemovalEntry>();
    Set(run, "_currentRooms", new List<AbstractRoom>());
    Set(player, "_runState", run);
    Set(entry, "_player", player);
    Set(entry, "_cost", 75);
    LocalGame.Inventory = new MerchantInventory(player, new(), new(), new(), new(), entry, new());
    LocalGame.Execute = () =>
    {
        sync.SyncLocalChoice(player, 43, PlayerChoiceResult.FromMutableDeckCards(new[] { cards[0] }));
        Set(entry, "_cost", 100);
        return Task.FromResult(true);
    };
    await merchant.PurchaseLocalEntry(entry);
    var purchase = RunJournal.Rows.Last();
    Check(purchase.kind == "SHOP" && purchase.data.GetProperty("price").GetInt32() == 75 &&
        purchase.data.GetProperty("id").GetString() == "CARD_REMOVAL" &&
        purchase.data.GetProperty("cards")[0].GetProperty("deckIndex").GetInt32() == 0, "shop price or target changed");
    var gatesForBundle = new TaskCompletionSource();
    var count = RunJournal.Rows.Count;
    var offered = Empty<StrikeIronclad>();
    Set(offered, "<Id>k__BackingField", new ModelId("CARD", "STRIKE_IRONCLAD"));
    var offer = new[] { new CardModel[] { offered } };
    LocalGame.Select = () =>
    {
        sync.SyncLocalChoice(player, 50, PlayerChoiceResult.FromIndex(0));
        return offer[0];
    };
    LocalGame.Execute = async () =>
    {
        await CardSelectCmd.FromChooseABundleScreen(player, offer, false);
        await gatesForBundle.Task;
        Set(offered, "_currentUpgradeLevel", 1);
        RunJournal.Applied = true;
        return true;
    };
    var delayed = rest.ChooseLocalOption(0);
    Check(RunJournal.Rows.Count == count, "bundle was committed before the caller added its cards");
    gatesForBundle.SetResult();
    await delayed;
    var pair = RunJournal.Rows.Skip(count).ToList();
    Check(pair.Count == 2 && pair[0].kind == "REST" && pair[1].kind == "BUNDLE" &&
        pair[1].parent == pair[0].id && pair.All(r => r.applied) &&
        pair[1].data.GetProperty("cards")[0].GetProperty("upgrade").GetInt32() == 0,
        "bundle lost pre-choice offer or post-application state");
    LocalGame.Execute = async () =>
    {
        await CardSelectCmd.FromChooseABundleScreen(player, offer, false);
        return false;
    };
    await rest.ChooseLocalOption(1);
    Check(RunJournal.Rows.Count == count + 2, "bundle leaked from rejected parent");

    // Indexed grid selections can be returned asynchronously and the caller
    // can change the cards before it commits. Preserve original offer levels.
    Substitute(typeof(CardSelectCmd), "FromSimpleGridForRewards", nameof(LocalGame.MockGrid));
    Substitute(typeof(CardSelectCmd), "FromSimpleGrid", nameof(LocalGame.MockGrid));
    count = RunJournal.Rows.Count;
    var menu = cards.Select(card => new CardCreationResult(card)).ToList();
    Set(cards[0], "_currentUpgradeLevel", 0);
    var selectedGrid = new TaskCompletionSource<IEnumerable<CardModel>>();
    LocalGame.Grid = () => selectedGrid.Task;
    LocalGame.Execute = async () =>
    {
        await CardSelectCmd.FromSimpleGridForRewards(null!, menu, player, default);
        Set(cards[0], "_currentUpgradeLevel", 1);
        return true;
    };
    var choosing = rest.ChooseLocalOption(0);
    Check(RunJournal.Rows.Count == count, "unsettled grid was logged");
    selectedGrid.SetResult(new[] { cards[1], cards[0] });
    await choosing;
    var picks = RunJournal.Rows.Last().data.GetProperty("cards");
    Check(RunJournal.Rows.Count == count + 1 && picks.GetArrayLength() == 2 &&
        picks[0].GetProperty("upgrade").GetInt32() == 1 && picks[1].GetProperty("upgrade").GetInt32() == 0 &&
        picks[0].GetProperty("deckIndex").ValueKind == JsonValueKind.Null, "indexed grid targets incorrect");
    LocalGame.Execute = async () =>
    {
        await CardSelectCmd.FromSimpleGrid(null!, cards, player, default);
        return false;
    };
    await rest.ChooseLocalOption(0);
    Check(RunJournal.Rows.Count == count + 1, "grid escaped rejected operation");

    // Real minigame logic, only empty cells. One large-tool click reveals
    // several cells but must produce exactly one journal operation.
    count = RunJournal.Rows.Count;
    var game = Empty<CrystalSphereMinigame>();
    var grid = new CrystalSphereCell[7,7];
    for (int x = 0; x < 7; ++x)
        for (int y = 0; y < 7; ++y) grid[x, y] = new CrystalSphereCell(x, y);
    Set(game, "cells", grid);
    Set(game, "_divinationCount", 3);
    Set(game, "_completionSource", new TaskCompletionSource());
    Set(game, "<CrystalSphereTool>k__BackingField", CrystalSphereMinigame.CrystalSphereToolType.Small);
    await game.CellClicked(grid[1, 0]);
    await game.CellClicked(grid[1, 0]); // already visible, no legal click
    Set(game, "<CrystalSphereTool>k__BackingField", CrystalSphereMinigame.CrystalSphereToolType.Big);
    await game.CellClicked(grid[3, 3]);
    var clicks = RunJournal.Rows.Skip(count).ToArray();
    Check(clicks.Length == 2 && clicks.All(r => r.kind == "CRYSTAL" && r.verb == "CRYSTAL_CLICK") &&
        clicks[0].data.GetProperty("x").GetInt32() == 1 && clicks[0].data.GetProperty("y").GetInt32() == 0 &&
        clicks[0].data.GetProperty("tool").GetString() == "Small" &&
        clicks[0].data.GetProperty("divinations").GetInt32() == 3 &&
        clicks[1].data.GetProperty("tool").GetString() == "Big" &&
        clicks[1].data.GetProperty("divinations").GetInt32() == 1 &&
        grid.Cast<CrystalSphereCell>().Count(c => !c.IsHidden) > 2, "wrong crystal tool, cell or count");
    Check(RunJournal.Gaps.Count == 0, "unexpected gap");
    network.UnpatchAll(network.Id);
}
Check(!Harmony.GetAllPatchedMethods().Any(m => Harmony.GetPatchInfo(m).Owners.Contains("SpireReview.RoomActions")),
    "room hooks leaked after dispose");
Console.WriteLine("PASS room hooks, travel, practice, cancellation, async targets, potions, bundles, treasure, event, reward, shop and crystal");

static class LocalGame
{
    internal static Func<Task<bool>> Execute = null!;
    internal static Func<IEnumerable<CardModel>> Select = null!;
    internal static Func<Task<IEnumerable<CardModel>>> Grid = null!;
    internal static Action Vote = null!;
    internal static EventModel Model = null!;
    internal static MerchantInventory Inventory = null!;
    static Task<bool> Choose() => Execute();
    static Task<IEnumerable<CardModel>> Bundle() => Task.FromResult(Select());
    static Task<IEnumerable<CardModel>> SelectGrid() => Grid();
    static void Pick() => Vote();
    static IReadOnlyList<RestSiteOption> Options() =>
        new RestSiteOption[] { new HealRestSiteOption(null!), new HealRestSiteOption(null!) };
    public static IEnumerable<CodeInstruction> MockOperation(IEnumerable<CodeInstruction> instructions) =>
        new[] { CodeInstruction.Call(typeof(LocalGame), nameof(Choose)), new CodeInstruction(OpCodes.Ret) };
    public static IEnumerable<CodeInstruction> MockOptions(IEnumerable<CodeInstruction> instructions) =>
        new[] { CodeInstruction.Call(typeof(LocalGame), nameof(Options)), new CodeInstruction(OpCodes.Ret) };
    public static IEnumerable<CodeInstruction> MockSync(IEnumerable<CodeInstruction> instructions) => new[] { new CodeInstruction(OpCodes.Ret) };
    public static IEnumerable<CodeInstruction> MockBundle(IEnumerable<CodeInstruction> instructions) =>
        new[] { CodeInstruction.Call(typeof(LocalGame), nameof(Bundle)), new CodeInstruction(OpCodes.Ret) };
    public static IEnumerable<CodeInstruction> MockGrid(IEnumerable<CodeInstruction> instructions) =>
        new[] { CodeInstruction.Call(typeof(LocalGame), nameof(SelectGrid)), new CodeInstruction(OpCodes.Ret) };
    public static IEnumerable<CodeInstruction> MockVote(IEnumerable<CodeInstruction> instructions) =>
        new[] { CodeInstruction.Call(typeof(LocalGame), nameof(Pick)), new CodeInstruction(OpCodes.Ret) };
    public static IEnumerable<CodeInstruction> MockEvent(IEnumerable<CodeInstruction> instructions) =>
        new[] { CodeInstruction.LoadField(typeof(LocalGame), nameof(Model)), new CodeInstruction(OpCodes.Ret) };
    public static IEnumerable<CodeInstruction> MockInventory(IEnumerable<CodeInstruction> instructions) =>
        new[] { CodeInstruction.LoadField(typeof(LocalGame), nameof(Inventory)), new CodeInstruction(OpCodes.Ret) };
}

namespace SpireReviewInGame
{
    internal static class PracticeSandbox { internal static bool IsIsolated { get; set; } }
    internal static class RewardActionRecorder
    {
        internal static Reward? Selected;
        internal static JsonElement Cards;
        internal static void Targets(Reward reward, object[] cards) =>
            (Selected, Cards) = (reward, JsonSerializer.SerializeToElement(cards));
    }
    internal static class RunJournal
    {
        internal record Stamp(string Stream, long Id);
        static long id;
        internal static bool Applied;
        internal static List<(long id, string kind, string verb, JsonElement data, long? parent, bool applied)> Rows = new();
        internal static List<string> Gaps = new();
        internal static bool IsRecording => true;
        internal static Stamp? Capture() => new("live", ++id);
        internal static void Commit(Stamp? stamp, string kind, string verb, object data, long? parent = null) =>
            Rows.Add((stamp!.Id, kind, verb, JsonSerializer.SerializeToElement(data), parent, Applied));
        internal static void Gap(string reason, Stamp? stamp = null) => Gaps.Add(reason);
    }
}
"""


def main():
    root = Path(__file__).resolve().parents[1]
    dotnet, game = sys.argv[1:]
    with tempfile.TemporaryDirectory() as folder:
        dest = Path(folder)
        (dest / "Program.cs").write_text(PROGRAM, encoding="utf8")
        (dest / "NuGet.Config").write_text("<configuration><packageSources><clear/></packageSources></configuration>")
        refs = escape(str(Path(game) / "data_sts2_windows_x86_64"))
        (dest / "Observer.csproj").write_text(f"""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><TargetFramework>net9.0</TargetFramework><Nullable>enable</Nullable>
    <ImplicitUsings>enable</ImplicitUsings><OutputType>Exe</OutputType></PropertyGroup>
  <ItemGroup>
    <Compile Include="{escape(str(root))}/source/RoomActionRecorder.cs" />
    <Reference Include="sts2" HintPath="{refs}/sts2.dll" />
    <Reference Include="0Harmony" HintPath="{refs}/0Harmony.dll" />
    <Reference Include="GodotSharp" HintPath="{refs}/GodotSharp.dll" />
  </ItemGroup></Project>""", encoding="utf8")
        subprocess.run([dotnet, "run", "-c", "Release"], cwd=dest, check=True, timeout=75)


if __name__ == "__main__":
    main()
