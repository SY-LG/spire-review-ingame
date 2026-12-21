"""Run with python tools/test_battle_item_text_cs.py PATH_TO_DOTNET_SDK_EXE."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


PROGRAM = r'''
using SpireReviewInGame;

const string star = "[img]res://images/packed/sprite_fonts/star_icon.png[/img]";
const string energy = "[img]res://images/packed/sprite_fonts/colorless_energy_icon.png[/img]";
void Check(string text, string template, string expected) {
    var actual = BattleItemText.Plain(text, template);
    if (actual != expected) throw new Exception($"{text}: expected {expected}, got {actual}");
    Console.WriteLine("PASS " + actual);
}
Check($"获得{star}{star}{star}。", "{Stars:starIcons()}", "获得3点辉星。");
Check($"获得7{star}。", "{Stars:starIcons()}", "获得7点辉星。");
Check($"每消耗[blue]10[/blue]点{star}", "{singleStarIcon}", "每消耗10点辉星");
Check($"首次花费{star}时", "{singleStarIcon}", "首次花费辉星时");
Check($"未花费的{energy}", "{energyPrefix:energyIcons(1)}", "未花费的能量");
Check($"额外获得1点{energy}", "{Energy:energyIcons()}", "额外获得1点能量");
Check($"失去{energy}{energy}，获得{energy}", "{LoseEnergy:energyIcons()}{GainEnergy:energyIcons()}",
      "失去2点能量，获得1点能量");
Check($"获得[blue]{energy}{energy}{energy}{energy}[/blue]", "{Energy:energyIcons()}", "获得4点能量");
Check($"获得{energy}与{star}", "{Energy:energyIcons()}{Stars:starIcons()}", "获得1点能量与1点辉星");
Check($"每当你花费或获得{star}时", "{singleStarIcon}", "每当你花费或获得辉星时");
Check($"耗能为0{energy}", "{energyPrefix:energyIcons(1)}", "耗能为0点能量");
Check(energy.Replace("colorless", "necrobinder"), "{Energy:energyIcons()}", "1点能量");
Check(" 获得[blue]3[/blue]点[gold]格挡[/gold]。 ", "", "获得3点格挡。");
'''


def main():
    source = Path(__file__).resolve().parents[1] / "source" / "BattleItemText.cs"
    with tempfile.TemporaryDirectory(prefix="spire-text-test-") as folder:
        root = Path(folder)
        shutil.copyfile(source, root / source.name)
        (root / "Program.cs").write_text(PROGRAM, encoding="utf-8")
        (root / "NuGet.Config").write_text("<configuration><packageSources><clear/></packageSources></configuration>")
        (root / "Text.csproj").write_text("""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><OutputType>Exe</OutputType><TargetFramework>net9.0</TargetFramework>
    <Nullable>enable</Nullable><ImplicitUsings>enable</ImplicitUsings></PropertyGroup>
</Project>""", encoding="utf-8")
        subprocess.run([sys.argv[1], "run", "-c", "Release", "-p:UseSharedCompilation=false"],
                       cwd=root, check=True, timeout=75)


if __name__ == "__main__":
    main()
