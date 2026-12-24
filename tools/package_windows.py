"""Create the Windows installer ZIP from the built mod and replay binaries."""

import argparse
import hashlib
import json
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile
from doctor.build import NAME, compile_tool


ROOT = Path(__file__).resolve().parents[1]
MOD = "SpireReviewInGame"
ENGINE = Path(MOD, "replay-engine")
HOST_ASSEMBLIES = (
    "SpireHost", "SpireHost.Core", "SpireHost.Driver", "SpireHost.Driver.Combat",
    "SpireHost.Driver.Events", "SpireHost.Driver.Rooms", "SpireHost.Fidelity",
    "SpireHost.Obs", "SpireHost.Replay", "SpireHost.Search",
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mod-dll", type=Path, required=True)
    parser.add_argument("--spirenet-root", type=Path, required=True)
    parser.add_argument("--dotnet-runtime", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    parser.add_argument("--test-doctor", action="store_true", help="Also compile and run the offline diagnostic tests")
    args = parser.parse_args()

    manifest = ROOT / MOD / f"{MOD}.json"
    version = json.loads(manifest.read_text(encoding="utf-8-sig"))["version"]
    host = args.spirenet_root / "host"
    host_build = host / "out/bin/SpireHost/release"
    runtime = args.dotnet_runtime
    files = {
        Path("README.md"): ROOT / "README.md",
        Path("LICENSE"): ROOT / "LICENSE",
        Path("CHANGELOG.md"): ROOT / "CHANGELOG.md",
        Path("install.py"): ROOT / "install.py",
        Path("compatibility.json"): ROOT / "compatibility.json",
        Path("Install-InGame-Review.cmd"): ROOT / "Install-InGame-Review.cmd",
        Path(MOD, manifest.name): manifest,
        Path(MOD, f"{MOD}.dll"): args.mod_dll,
        ENGINE / "prepare_game_dir.py": host / "tools/prepare_game_dir.py",
        ENGINE / "SpireAdvisor-LICENSE.txt": ROOT / "third_party/SpireAdvisor-LICENSE.txt",
        ENGINE / "SpireHost-LICENSE.txt": ROOT / "third_party/SpireNet-LICENSE.txt",
    }
    sys.path.insert(0, str(ROOT / MOD / "bridge"))
    from recording_source import frozen_path
    for folder in (ROOT / MOD / "bridge", frozen_path()):
        for path in folder.glob("*.py"):
            files[path.relative_to(ROOT)] = path
    for name in (*[f"{assembly}.dll" for assembly in HOST_ASSEMBLIES],
                 "SpireHost.deps.json", "SpireHost.runtimeconfig.json"):
        files[ENGINE / "host" / name] = host_build / name
    for name in ("dotnet.exe", "LICENSE.txt", "ThirdPartyNotices.txt"):
        files[ENGINE / "dotnet" / name] = runtime / name

    hostfxr = sorted((runtime / "host/fxr").glob("9.0.*/hostfxr.dll"))
    frameworks = sorted((runtime / "shared/Microsoft.NETCore.App").glob("9.0.*"))
    if len(hostfxr) != 1 or len(frameworks) != 1:
        parser.error("--dotnet-runtime must contain one Windows x64 .NET 9 runtime")
    for path in (hostfxr[0], *sorted(frameworks[0].rglob("*"))):
        if path.is_file():
            files[ENGINE / "dotnet" / path.relative_to(runtime)] = path

    missing = [str(path) for path in files.values() if not path.is_file()]
    if missing:
        parser.error("Missing build files: " + ", ".join(missing))

    output = args.output_dir / f"SpireReview-InGame-v{version}.zip"
    output.parent.mkdir(exist_ok=True)
    if args.test_doctor:
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            test = Path(tmp) / "DoctorTests.exe"
            compile_tool(test, files, tests=True)
            subprocess.run([str(test), str(output.parent.resolve())], check=True)
    doctor = output.parent / NAME
    compile_tool(doctor, files)
    files[Path(NAME)] = doctor
    print(doctor)
    temporary = output.with_suffix(".zip.tmp")
    try:
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED, compresslevel=6) as archive:
            for relative, path in sorted(files.items()):
                archive.write(path, (Path(MOD) / relative).as_posix())
        with ZipFile(temporary) as archive:
            invalid_file = archive.testzip()
            if invalid_file is not None:
                raise RuntimeError(f"Could not verify ZIP entry {invalid_file}")
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    with output.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    output.with_suffix(".zip.sha256").write_text(f"{digest}  {output.name}\n", encoding="ascii")
    print(output)


if __name__ == "__main__":
    main()
