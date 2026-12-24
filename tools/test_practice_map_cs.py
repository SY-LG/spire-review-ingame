"""Compile the map launch contract and card selection logic without a game install.

Usage: python tools/test_practice_map_cs.py PATH_TO_DOTNET_SDK_EXE
"""
from pathlib import Path
import subprocess
import sys
import tempfile


PROGRAM = r'''
using System.Text.Json;
using System.Text.Json.Serialization;

void Check(bool ok, string name) {
    if (!ok) throw new Exception(name);
    Console.WriteLine("PASS " + name);
}
void Reject(Action check, string name) {
    try { check(); }
    catch (InvalidOperationException) { Check(true, name); return; }
    throw new Exception("accepted " + name);
}
var spec = JsonSerializer.Deserialize<PracticeLaunchSpec>("""
    {"kind":"room","openMap":true,"floor":9,"act":0,
     "roomPrefixSteps":[{"kind":"RestOption","label":"SMITH","subLabel":"A","subUpgrade":1}],
     "expectedState":{"mapX":2,"mapY":8,"mapChoices":[{"x":1,"y":9},{"x":3,"y":9}],
                      "deck":[{"id":"A","upgrade":2},{"id":"B","upgrade":0},{"id":"B","upgrade":0}],
                      "relics":["R","S"]}}
    """, new JsonSerializerOptions { PropertyNameCaseInsensitive = true })!;
var exp = spec.ExpectedState!;
Check(spec.OpenMap && !spec.OpenShopInventory && !spec.PostRoom &&
      exp.MapX == 2 && exp.MapY == 8, "route can start from room entry");
exp.VerifyMapChoices([(3, 9), (1, 9)]);
exp.VerifyRoomInventory([("B", 0), ("A", 2), ("B", 0)], ["S", "R"]);
Check(true, "exit and inventory order may vary");
Reject(() => exp.VerifyMapChoices([(3, 9)]), "missing exit");
Reject(() => exp.VerifyMapChoices([(3, 9), (1, 9), (2, 9)]), "unexpected exit");
Reject(() => exp.VerifyMapChoices([(3, 9), (1, 8)]), "exit from another row");
Reject(() => exp.VerifyRoomInventory([("A", 2), ("B", 0)], ["R", "S"]), "missing duplicate card");
Reject(() => exp.VerifyRoomInventory([("A", 1), ("B", 0), ("B", 0)], ["R", "S"]), "wrong upgrade");
Reject(() => exp.VerifyRoomInventory([("A", 2), ("B", 0), ("B", 0)], ["R", "T"]), "wrong relic");
var rest = JsonSerializer.Deserialize<PracticeExpectedState>(
    """{"restOptions":["HEAL","SMITH"],"restCanProceed":true}""",
    new JsonSerializerOptions { PropertyNameCaseInsensitive = true })!;
Check(rest.RestMenuMatches(["SMITH","HEAL"], true), "remaining rest options and proceed");
Check(!rest.RestMenuMatches(["SMITH","HEAL","COOK"], true), "previously consumed option still available");
Check(!rest.RestMenuMatches(["SMITH"], true), "missing rest option");
Check(!rest.RestMenuMatches(["SMITH","HEAL"], false), "cannot leave rest site early");

var chest = new PracticeRoomStep { Kind = "TreasureOpen" };
chest.VerifyTreasure([]);
Reject(() => chest.VerifyTreasure(["R"]), "empty chest gained a relic");
chest.Skip = true;
chest.VerifyTreasure(["R"]);
Reject(() => chest.VerifyTreasure([]), "skip on an empty chest");
chest.Skip = false;
chest.Label = "S";
chest.VerifyTreasure(["S"]);
Reject(() => chest.VerifyTreasure(["R"]), "wrong chest offer");
Reject(() => chest.VerifyTreasure(["R", "S"]), "ambiguous chest offer");

var selector = new Selector();
var smith = spec.RoomPrefixSteps.Single().RoomCardPick()!;
var a = new CardModel("A", 1);
var b = new CardModel("B", 0);
var c = new CardModel("B", 0);
Check(selector.Pick([new("A", 0), a], smith).Single() == a, "smith matches pre-upgrade level");
Reject(() => selector.Pick([a, new("A", 1, new("enchantment"))], smith), "different enchantments");
Reject(() => selector.Pick([a, new("A", 1, Props: 1)], smith), "different saved counters");
var multi = new PracticeRoomStep { Cards = [
    new() { Id = "B", Upgrade = 0 }, new() { Id = "B", Upgrade = 0 }, new() { Id = "A", Upgrade = 1 }
] }.RoomCardPick()!;
Check(selector.Pick([a, b, c], multi).SequenceEqual([b, c, a]), "one prompt can pick distinct copies");
Reject(() => selector.Pick([a, b], multi), "one copy cannot be selected twice");
Reject(() => new PracticeRoomStep { Cards = [new()] }.RoomCardPick(), "missing card identity");
Reject(() => new PracticeRoomStep { Cards = [new() { Id = "B" }] }.RoomCardPick(), "missing level is not zero");
var reward = new PracticeRoomStep { Kind = "OpenCardReward", Label = "CardReward" };
Check(reward.Index == -1 && reward.Amount == 0 && reward.RewardId == "" && reward.SubLabel == "",
      "optional reward fields");

__MODELS__
__PICK__
// Only stub game types. ResolveCards and the ambiguity check come from the mod.
record Enchantment(string Name, object? Props = null);
record CardId(string Entry);
class CardModel(string id, int level, Enchantment? enchantment = null, object? Props = null) {
    public CardId Id { get; } = new(id);
    public int CurrentUpgradeLevel { get; } = level;
    public object? Affliction => null;
    public SavedCard ToSerializable() => new(Id, CurrentUpgradeLevel, enchantment) { Props = Props };
}
record SavedCard(CardId Id, int Level, Enchantment? Enchantment) {
    public object? Props { get; init; }
    // Like the game, ordinary card equality ignores saved custom fields.
    public virtual bool Equals(SavedCard? other) =>
        other != null && Id == other.Id && Level == other.Level && Enchantment == other.Enchantment;
    public override int GetHashCode() => HashCode.Combine(Id, Level, Enchantment);
}
class Selector {
    public string? LastError { get; set; }
    public List<CardModel> Pick(List<CardModel> cards, PracticeCardPick pick) =>
        ResolveCards(cards, pick, pick.CardIds.Length, pick.CardIds.Length);
    __SELECTOR__
}
'''


def main():
    source = Path(__file__).resolve().parents[1] / "source"
    branch = (source / "PracticeBranch.cs").read_text(encoding="utf-8")
    selector = (source / "PracticeCardSelector.cs").read_text(encoding="utf-8")
    models = branch[branch.index("internal sealed class PracticeLaunchSpec"):branch.index("/// <summary>")]
    pick = selector[selector.index("internal sealed record PracticeCardPick"):selector.index("/// <summary>")]
    methods = selector[selector.index("private static bool InterchangeableDeckCards"):selector.rindex("}")]
    program = PROGRAM.replace("__MODELS__", models).replace("__PICK__", pick).replace("__SELECTOR__", methods)
    with tempfile.TemporaryDirectory(prefix="spire-map-test-") as folder:
        root = Path(folder)
        (root / "Program.cs").write_text(program, encoding="utf-8")
        (root / "NuGet.Config").write_text("<configuration><packageSources><clear/></packageSources></configuration>")
        (root / "Map.csproj").write_text("""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><OutputType>Exe</OutputType><TargetFramework>net9.0</TargetFramework>
    <Nullable>enable</Nullable><ImplicitUsings>enable</ImplicitUsings></PropertyGroup>
</Project>""", encoding="utf-8")
        subprocess.run([sys.argv[1], "run", "-c", "Release", "-p:UseSharedCompilation=false"],
                       cwd=root, check=True, timeout=75)


if __name__ == "__main__":
    main()
