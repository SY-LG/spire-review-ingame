"""Compile the mod against installed game types and check practice reward identity.

Usage: python test_practice_rewards_cs.py PATH_TO_DOTNET_SDK_EXE GAME_DIRECTORY
"""
from pathlib import Path
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET


PROGRAM = r"""
using System;
using System.Collections.Generic;
using System.Runtime.CompilerServices;
using HarmonyLib;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Merchant;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Events;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Models.Cards;
using MegaCrit.Sts2.Core.Models.Events;
using MegaCrit.Sts2.Core.Rewards;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;
using SpireReviewInGame;

static T Empty<T>() => (T)RuntimeHelpers.GetUninitializedObject(typeof(T));
static void Set(object obj, string field, object value) => AccessTools.Field(obj.GetType(), field).SetValue(obj, value);
static CardModel MakeCard(int level)
{
    var card = Empty<StrikeIronclad>();
    Set(card, "<Id>k__BackingField", new ModelId("CARD", "STRIKE_IRONCLAD"));
    Set(card, "_currentUpgradeLevel", level);
    return card;
}
static CardReward Offer(params int[] levels)
{
    var reward = Empty<CardReward>();
    var cards = new List<CardCreationResult>();
    foreach (var level in levels) cards.Add(new CardCreationResult(MakeCard(level)));
    Set(reward, "_cards", cards);
    return reward;
}

var history = new PracticeLiveHistory(new PracticeLaunchSpec(), false, 7, 3, new string('a', 64));
byte[] Frame(int step)
{
    var buffer = new byte[70];
    BitConverter.GetBytes(7).CopyTo(buffer, 20);
    BitConverter.GetBytes(step).CopyTo(buffer, 24);
    buffer[64] = (byte)step;
    return buffer;
}
var first = Frame(4);
if (!history.Record(101, first, 3, 0) || history.CanRecover(101)) throw new Exception("premature recovery");
first[64] = 99;
if (!history.Record(103, Frame(5), 4, 2) || history.CanRecover(102) || !history.CanRecover(103) ||
    history.LastCompletedStep != 4 || history.Record(104, Frame(7), 5, 0) || history.Record(104, Frame(6), 4, 0) ||
    history.Record(104, Frame(6), 5, -1)) throw new Exception("practice recovery gap");
var payload = System.Text.Json.JsonSerializer.SerializeToElement(history.Payload);
if (payload.GetProperty("history")[0].GetProperty("frame").GetBytesFromBase64()[64] != 4 ||
    payload.GetProperty("history")[0].GetProperty("chosen").GetInt32() != 2)
    throw new Exception("did not capture player's actual choice");
Console.WriteLine("PASS practice recovery preserves actual decisions, detects missing or stale steps");

var special = Empty<SpecialCardReward>();
Set(special, "_card", MakeCard(0));
var gold = Empty<GoldReward>();
Set(gold, "<Amount>k__BackingField", 15);
var basic = Offer(0);
var upgraded = Offer(1);
var duplicate = Offer(0);
var menu = new List<Reward> { gold, special, basic, upgraded, duplicate };
var claimed = new HashSet<Reward>(ReferenceEqualityComparer.Instance);
var matcher = AccessTools.Method(typeof(PracticeBranch), "FindMatchingReward");
var step = new PracticeRoomStep { Kind = "RewardClaim", Label = "SpecialCardReward", RewardId = "STRIKE_IRONCLAD" };
void Check(Reward? expected, string reason)
{
    var result = matcher.Invoke(null, new object[] { menu, claimed, step });
    if (!ReferenceEquals(result, expected)) throw new Exception(reason);
}

Check(null, "missing special upgrade treated as basic");
step.SubLabel = step.RewardId;
step.SubUpgrade = 0;
step.Cards.Add(new PracticeCardSpec { Id = step.RewardId, Upgrade = 0 });
Check(special, "special confused with ordinary card reward");
Set(special, "_card", MakeCard(1));
Check(null, "wrong special upgrade");
step.Cards[0].Upgrade = step.SubUpgrade = 1;
Check(special, "upgraded special");
var second = Empty<SpecialCardReward>();
Set(second, "_card", MakeCard(1));
menu.Add(second);
Check(null, "ambiguous special");
step.Index = 1;
Check(special, "exact special position");
menu.Remove(second);
step.RewardId = "OTHER";
Check(null, "wrong special identity");
step.RewardId = "";
Check(null, "missing special identity");
step.Kind = "OpenCardReward";
step.RewardId = "STRIKE_IRONCLAD";
Check(null, "attempt to open a special as a card selection");
step = new PracticeRoomStep { Kind = "OpenCardReward", Label = "CardReward" };
Check(null, "ambiguous open");
step.Index = 1;
Check(null, "position points at special");
step.Index = 4;
Check(duplicate, "position not retained");
claimed.Add(gold);
claimed.Add(basic);
Check(duplicate, "claimed entries shifted position");
step.Index = 2;
Check(null, "already claimed");
step.Index = 5;
Check(null, "invalid position");
step.Index = -1;
Set(duplicate, "<SuccessfullySelected>k__BackingField", true);
Check(upgraded, "claimed or removed duplicate not filtered");
Set(duplicate, "<SuccessfullySelected>k__BackingField", false);
claimed.Clear();
step = new PracticeRoomStep { Kind = "RewardClaim", Label = "CardReward", SubLabel = "STRIKE_IRONCLAD" };
Check(null, "multiple rewards with same card");
step.SubUpgrade = 1;
Check(upgraded, "exact upgrade did not disambiguate");
step.Index = 2;
Check(null, "position conflicts with upgrade");
step.Index = 3;
step.RewardId = "OTHER";
Check(null, "conflicting explicit identity");
step.RewardId = "";
step.SubUpgrade = 0;
menu[3] = Offer(0, 0);
Check(null, "ambiguous card within offer");
step.SubLabel = "";
Check(null, "missing card silently became skip");
step.Skip = true;
Check(menu[3], "explicit skip");
step = new PracticeRoomStep { Kind = "RewardClaim", Label = "GoldReward", Amount = 15, Index = 0 };
Check(gold, "gold amount");
step.Amount++;
Check(null, "wrong gold amount");
Console.WriteLine("PASS exact special/normal card rewards, duplicate positions, upgrade, skip and amount");

var shop = AccessTools.Method(typeof(PracticeBranch), "FindShopEntry");
var inventory = new List<MerchantEntry> { Empty<MerchantCardEntry>(), Empty<MerchantCardEntry>() };
var player = Empty<Player>();
var run = Empty<RunState>();
Set(run, "_currentRooms", new List<AbstractRoom>());
Set(player, "_runState", run);
foreach (var entry in inventory)
{
    Set(entry, "_player", player);
    Set(entry, "_cost", 75);
    Set(entry, "<CreationResult>k__BackingField", new CardCreationResult(MakeCard(0)));
}
step = new PracticeRoomStep { Kind = "ShopBuy", Label = "STRIKE_IRONCLAD", Price = 75 };
object? Product() => shop.Invoke(null, new object[] { inventory, step });
if (Product() != null) throw new Exception("ambiguous purchase");
step.Index = 1;
if (!ReferenceEquals(Product(), inventory[1])) throw new Exception("wrong shop slot");
step.Price++;
if (Product() != null) throw new Exception("shop price changed");

var findEvent = AccessTools.Method(typeof(PracticeBranch), "FindEventOption");
var trial = Empty<Trial>();
Set(trial, "<IsMutable>k__BackingField", true);
Set(trial, "<Id>k__BackingField", new ModelId("EVENT", "TRIAL"));
var options = new List<EventOption> { Empty<EventOption>(), Empty<EventOption>() };
foreach (var option in options) Set(option, "<TextKey>k__BackingField", "TRIAL.BUTTON");
Set(trial, "_currentOptions", options);
step = new PracticeRoomStep { Kind = "EventChoose", Label = "TRIAL.BUTTON", EventId = "TRIAL", Index = 1 };
int Option() => (int)findEvent.Invoke(null, new object[] { trial, step })!;
if (Option() != 1) throw new Exception("event without history");
step.EventId = "OTHER";
if (Option() >= 0) throw new Exception("wrong event");
step.EventId = "TRIAL";
step.EventRelicId = "OTHER";
if (Option() >= 0) throw new Exception("wrong event relic");
step.EventRelicId = null;
Set(options[1], "<IsLocked>k__BackingField", true);
if (Option() >= 0) throw new Exception("locked option or slot fallback");
Set(options[1], "<IsLocked>k__BackingField", false);
Set(options[1], "<IsProceed>k__BackingField", true);
if (Option() >= 0) throw new Exception("trial confirmation cannot be fast-forwarded");
Console.WriteLine("PASS shop duplicate, price, event identity and locked choice");
"""


def main():
    root = Path(__file__).resolve().parents[1]
    dotnet, game = sys.argv[1:]
    with tempfile.TemporaryDirectory() as folder:
        dest = Path(folder)
        (dest / "Program.cs").write_text(PROGRAM, encoding="utf8")
        (dest / "NuGet.Config").write_text("<configuration><packageSources><clear/></packageSources></configuration>")
        project = ET.parse(root / "SpireReviewInGame.csproj")
        ET.SubElement(project.find("PropertyGroup"), "OutputType").text = "Exe"
        for tag in ("Compile", "EmbeddedResource"):
            for item in project.iter(tag):
                item.set("Include", str(root / item.get("Include")))
        ET.SubElement(project.find("ItemGroup"), "Compile", Include="Program.cs")
        for ref in project.iter("Reference"):
            ref.set("Private", "true")
        project.write(dest / "RewardCheck.csproj")
        subprocess.run([dotnet, "run", "-c", "Release", f"-p:GameDir={game}"],
                       cwd=dest, check=True, timeout=90)


if __name__ == "__main__":
    main()
