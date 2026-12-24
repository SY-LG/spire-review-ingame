"""Build the standalone Windows diagnostic with SDK Roslyn and inbox WPF."""
from pathlib import Path
import hashlib
import json
import os
import shutil
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
NAME = "尖塔复盘自检.exe"


def compile_tool(output, files, tests=False):
    dotnet = shutil.which("dotnet")
    if not dotnet:
        raise RuntimeError("需要 .NET SDK 构建自检程序。")
    sdks = subprocess.check_output([dotnet, "--list-sdks"], text=True).splitlines()
    if not sdks:
        raise RuntimeError("未找到 .NET SDK，请先把 SDK 的目录加入 PATH。")
    version, base = sdks[-1].split(" [", 1)
    compiler = Path(base.rstrip("]")) / version / "Roslyn/bincore/csc.dll"
    fx = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319"
    references = ("mscorlib", "System", "System.Core", "System.Web.Extensions", "System.Xml",
                  "System.Xaml", "WPF/WindowsBase", "WPF/PresentationCore", "WPF/PresentationFramework")
    options = ["-target:winexe", "-main:Doctor.App"]
    if tests:
        options = ["-target:exe", "-main:Doctor.Tests", str(HERE / "tests/Tests.cs")]
    manifest = json.loads((ROOT / "SpireReviewInGame/SpireReviewInGame.json").read_text("utf-8-sig"))
    rules = json.loads((ROOT / "compatibility.json").read_text("utf-8"))
    rules["target"] = manifest["version"]
    rules["hashes"] = {
        name.as_posix().split("/", 1)[1]: hashlib.sha256(path.read_bytes()).hexdigest()
        for name, path in files.items()
        if name.parts[0] == "SpireReviewInGame" and len(name.parts) > 2
        and name.parts[1] in ("bridge", "legacy_0143", "replay-engine")
    }
    rules["package"] = {
        name.as_posix(): hashlib.sha256(files[name].read_bytes()).hexdigest()
        for name in (Path("install.py"), Path("compatibility.json"), Path("Install-InGame-Review.cmd"),
                     Path("SpireReviewInGame/SpireReviewInGame.dll"), Path("SpireReviewInGame/SpireReviewInGame.json"))
    }
    with tempfile.TemporaryDirectory() as temp:
        data = Path(temp) / "rules.json"
        data.write_text(json.dumps(rules, sort_keys=True), encoding="utf-8")
        subprocess.run([dotnet, str(compiler), "-nologo", "-nostdlib+", "-platform:x64",
                        "-langversion:latest", "-optimize+", "-deterministic", "-warnaserror+",
                        *options, *["-r:" + str(fx / (r + ".dll")) for r in references],
                        "-out:" + str(output), "-resource:" + str(data) + ",rules.json",
                        "-resource:" + str(HERE / "probe.py") + ",probe.py",
                        "-resource:" + str(HERE / "Window.xaml") + ",Window.xaml",
                        "-win32manifest:" + str(HERE / "app.manifest"),
                        *map(str, sorted(HERE.glob("*.cs")))], check=True)
