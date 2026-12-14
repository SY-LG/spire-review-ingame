"""Freeze a local reference package for the performance suite. No game data is published."""
from pathlib import Path
import argparse
import hashlib
import shutil
import json
import sys

ROOT = Path(__file__).resolve().parents[1]
LAB = ROOT / "build/perf-lab"


def snapshot(package, destination):
    if not (package / "bridge/progressive.py").is_file():
        raise ValueError("找不到完整的复盘计算模块")
    json.loads((package / "SpireReviewInGame.json").read_text(encoding="utf-8-sig"))
    destination.mkdir(parents=True, exist_ok=False)
    stage = destination / "SpireReviewInGame"
    (stage / "bridge").mkdir(parents=True)
    for script in (package / "bridge").glob("*.py"):
        shutil.copy2(script, stage / "bridge")
    for name in ("SpireReviewInGame.json", "SpireReviewInGame.dll"):
        if (package / name).is_file():
            shutil.copy2(package / name, stage)
    hashes = []
    for path in sorted(p for p in stage.rglob("*") if p.is_file()):
        hashes.append(hashlib.sha256(path.read_bytes()).hexdigest() + "  " + path.relative_to(destination).as_posix())
    (destination / "SHA256SUMS").write_text("\n".join(hashes)+"\n", encoding="ascii")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True, help="已解压的包中直接包含 bridge 的目录")
    parser.add_argument("--output", type=Path, required=True, help="尚不存在的本地快照目录")
    parser.add_argument("--engine", type=Path, default=LAB / "replay-engine")
    args = parser.parse_args()
    if not args.engine.exists():
        sys.path.insert(0, str(ROOT / "SpireReviewInGame/bridge"))
        import review
        advisor = review.search_game()
        if advisor is None:
            parser.error("找不到本机的 SpireAdvisor")
        engine = advisor.parent / "SpireReviewInGame/replay-engine"
        if not (engine / "game/sts2.dll").is_file():
            parser.error("需要完整安装的重放引擎")
        shutil.copytree(engine, args.engine)
    snapshot(args.package, args.output)
    print("已冻结", args.output)


if __name__ == "__main__":
    main()
