"""Run with python tools/test_combat_relics_cs.py PATH_TO_DOTNET_SDK_EXE."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


PROGRAM = r'''
using System.Text.Json;
using SpireReviewInGame;

void Check(bool ok, string label) {
    if (!ok) throw new Exception(label);
    Console.WriteLine("PASS " + label);
}

var inv = new BattleInventory { CanGainGold=true, Marked=true, RoomType="Boss" };
var hand = new Position { Context=new() { Inventory=inv } };
CombatRelicBar.Chip? At(string key, int turn=1, string phase="Play", int? trigger=null, int? count=null,
                        int? ready=null, string status="Normal", RelicStart? start=null) {
    inv.PlayerTurn = turn;
    inv.PlayerPhase = phase;
    inv.Relics = [new(key, key, 0, count, status, false, false, start, trigger, LastArmedTurn:ready)];
    return CombatRelicBar.Items(hand).SingleOrDefault();
}

const string snake = "RING_OF_THE_SNAKE", drake = "RING_OF_THE_DRAKE";
Check(!At(snake, 1, "Start")!.Dim && At(snake, 1, "Start", 1) is { Dim:true, Hint:"已触发" } &&
      !At("GAMBLING_CHIP", 1, "Start")!.Dim, "only confirmed changes during opening choices");
Check(At(snake) is { Dim:true, Hint:"开场已结束" } && At(snake, 1, "AutoPrePlay")!.Dim &&
      At(snake, 2, "Start")!.Dim && !At(snake, 1, "Start")!.Dim, "expiry and rewind without a flash");
Check(At(snake, 1, "") is { Dim:false, Hint:"待核实" } && !At(snake, 0)!.Dim &&
      !At("VENERABLE_TEA_SET")!.Dim && At("VENERABLE_TEA_SET", start:new(false, null, false)) == null,
      "no assumption on unknown phase, turn or gate");
Check(At("DIVINE_RIGHT", 1, "Start")!.Dim && !At("BLOOD_VIAL", 1, "Start")!.Dim,
      "room entry and late opening hooks are distinct");
Check(!At(drake, 2)!.Dim && !At(drake, 3, "Start")!.Dim && At(drake, 3, "Start", 3)!.Dim &&
      At(drake, 3)!.Dim && !At(drake, 2, trigger:3)!.Dim, "only last draw expires a finite bonus");
Check(!At("HORN_CLEAT", 2, "Start")!.Dim && At("HORN_CLEAT", 2)!.Dim &&
      !At("STONE_CALENDAR", 7, "End")!.Dim && At("STONE_CALENDAR", 8, "Start")!.Dim,
      "start and end windows close at different boundaries");
Check(!At("MUSIC_BOX")!.Dim && At("MUSIC_BOX", ready:1)!.Dim && !At("MUSIC_BOX", 2, ready:1)!.Dim &&
      At("PERMAFROST", 2, ready:1)!.Dim && !At("PERMAFROST", 1, ready:2)!.Dim,
      "positive ready evidence, turn resets and combat-wide use");
Check(At("DEMON_TONGUE", trigger:1)!.Dim && !At("DEMON_TONGUE", 2, trigger:1)!.Dim &&
      At("DEMON_TONGUE", 2, trigger:2)!.Dim, "extra turns reset per-player effects");
Check(At("PAELS_LEGION", count:2) is { Dim:true, Counter:"2" } && !At("PAELS_LEGION", status:"Active")!.Dim &&
      At("PEN_NIB", count:0) is { Dim:false, Counter:"0" }, "cooldown preserves count and unrelated zero");
Check(!At("POCKETWATCH", count:3)!.Dim && At("POCKETWATCH", count:4)!.Dim &&
      !At("BRILLIANT_SCARF", count:5)!.Dim && At("BRILLIANT_SCARF", count:6)!.Dim &&
      !At("METRONOME", count:6)!.Dim && At("METRONOME", count:7)!.Dim, "verified counter limits");
Check(At("ART_OF_WAR")!.Dim && !At("ART_OF_WAR", 2, status:"Active")!.Dim && !At("ICE_CREAM")!.Dim &&
      !At("FUR_COAT", trigger:1)!.Dim, "only listed active-state effects are dimmed");

using var doc = JsonDocument.Parse(File.ReadAllText("combat_relics.json"));
var groups = doc.RootElement.GetProperty("groups");
int visible = 0, hidden = 0, opening = 0;
foreach (var item in doc.RootElement.GetProperty("relics").EnumerateObject()) {
    string group = item.Value.GetProperty("group").GetString()!;
    inv.RoomType = item.Value.TryGetProperty("gate", out var gate) && gate.GetString()=="elite" ? "Elite" : "Boss";
    var chip = At(item.Name, start:new(false, 1, true));
    if ((chip != null) != groups.GetProperty(group).GetProperty("show").GetBoolean()) throw new Exception(item.Name);
    if (chip != null) visible++; else hidden++;
    if (group == "open") {
        if (chip is not { Dim:true } || chip.Hint == "已触发") throw new Exception(item.Name);
        opening++;
    }
}
Check(visible > 0 && hidden > 0 && opening > 0, $"{visible} visible, {hidden} inventory only, {opening} opening");
'''


def main():
    repo = Path(__file__).resolve().parents[1]
    source = (repo / "source/ReviewMod.cs").read_text(encoding="utf-8")
    models = source[source.index("internal sealed class HandContext"):source.index("internal sealed class Battle\n")]
    with tempfile.TemporaryDirectory(prefix="spire-relic-test-") as folder:
        root = Path(folder)
        shutil.copyfile(repo / "source/CombatRelicBar.cs", root / "CombatRelicBar.cs")
        shutil.copyfile(repo / "data/combat_relics.json", root / "combat_relics.json")
        (root / "Program.cs").write_text(PROGRAM, encoding="utf-8")
        (root / "Models.cs").write_text("""namespace SpireReviewInGame;
internal sealed class Position {
    public HandContext? Context { get; set; }
    public double? Hp { get; set; }
    public double? MaxHp { get; set; }
}
""" + models, encoding="utf-8")
        (root / "NuGet.Config").write_text("<configuration><packageSources><clear/></packageSources></configuration>")
        (root / "Relics.csproj").write_text("""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><OutputType>Exe</OutputType><TargetFramework>net9.0</TargetFramework>
    <Nullable>enable</Nullable><ImplicitUsings>enable</ImplicitUsings></PropertyGroup>
  <ItemGroup><EmbeddedResource Include="combat_relics.json" LogicalName="combat_relics.json"/></ItemGroup>
</Project>""", encoding="utf-8")
        subprocess.run([sys.argv[1], "run", "-c", "Release", "-p:UseSharedCompilation=false"],
                       cwd=root, check=True, timeout=75)


if __name__ == "__main__":
    main()
