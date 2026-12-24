"""Install the review mod beside the user's existing local SpireAdvisor."""
from __future__ import annotations

import json
import os
import shutil
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
PACKAGE = HERE / "SpireReviewInGame"
sys.path.insert(0, str(PACKAGE / "bridge"))
import review

MOD_ID = "SpireReviewInGame"
_step = "begin"
_rollback = ""
_target = ""


def trace(step, status="running", kind=""):
    """Last milestone only. No paths, Python output or unfiltered error text."""
    global _step
    _step = step
    try:
        folder = review.OUTPUT / "diagnostics"
        folder.mkdir(parents=True, exist_ok=True)
        origin = "online" if os.environ.get("SPIRE_REVIEW_INSTALL_SOURCE") == "online" else "manual"
        temp = folder / f"install-{os.getpid()}.tmp"
        temp.write_text("|".join((step, status, kind, origin, _target)), encoding="utf-8")
        temp.replace(folder / "install.txt")
    except OSError:
        pass


def check_game_closed():
    tasks = subprocess.run(
        ["tasklist.exe", "/FI", "IMAGENAME eq SlayTheSpire2.exe", "/NH"],
        text=True, capture_output=True, errors="replace", check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if any(line.strip().lower().startswith("slaythespire2.exe ") for line in tasks.stdout.splitlines()):
        raise RuntimeError("请先彻底退出《杀戮尖塔 2》，然后再双击安装文件。")


def find_settings():
    steam = review.ROAMING / "SlayTheSpire2" / "steam"
    files = [folder / "settings.save" for folder in steam.iterdir() if folder.name.isdigit() and folder.is_dir()]
    candidates = [file for file in files if file.is_file()]
    if len(candidates) != 1:
        raise RuntimeError("无法确定唯一的 Steam 游戏设置。")
    return candidates[0]


def replace_bytes(path, payload):
    temporary = path.with_name(path.name + ".spire-review-rollback")
    temporary.write_bytes(payload)
    temporary.replace(path)


def inside(path, directory):
    target = path.resolve()
    if target == directory or not target.is_relative_to(directory):
        raise RuntimeError(f"安装路径越出游戏目录：{path}")
    return target


def installed_version(target):
    manifest = target / f"{MOD_ID}.json"
    if manifest.is_file():
        version = str(review.read_json(manifest).get("version", ""))
        if re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}(?:[-+][a-zA-Z0-9.-]+)?", version):
            return "v" + version
    return "unknown" if target.exists() else "first-install"


def prepare_replay(staged, game, advisor):
    engine = staged / "replay-engine"
    if not (engine / "dotnet/dotnet.exe").is_file() or not (engine / "host/SpireHost.dll").is_file():
        raise RuntimeError("安装包缺少房间重放程序，请解压完整安装包。")
    result = subprocess.run(
        [sys.executable, "-B", str(engine / "prepare_game_dir.py"), str(game), "--out", str(engine / "game")],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if result.returncode:
        raise RuntimeError("无法准备房间重放所需的游戏文件：" + result.stderr.strip())
    vocab = engine / "host/vocab"
    vocab.mkdir(exist_ok=True)
    for name in ("vocab.json", "catalog.json", "fair-localization-eng.json"):
        shutil.copy2(advisor / "vocab" / name, vocab / name)
    return engine


def verify_replay_launch(engine):
    from replay_desktop import DesktopReplay

    worker = DesktopReplay(engine)
    try:
        # The native host boots before it can report a missing checkpoint.
        print("正在验证桌面重放程序能否启动…", flush=True)
        worker.request(engine / "startup-check.save", [], 0)
    finally:
        worker.close()


def install():
    global _target, _rollback
    trace("begin")
    requirements = json.loads((HERE / "compatibility.json").read_text(encoding="utf-8-sig"))
    _target = installed_version(PACKAGE)
    trace("game")
    check_game_closed()
    trace("advisor")
    advisor = review.search_game()
    if advisor is None:
        raise RuntimeError("没有找到本机已安装的 SpireAdvisor。")
    mods = advisor.parent.resolve()
    game = mods.parent
    trace("versions")
    version = review.read_json(game / "release_info.json").get("version")
    if version != requirements["game"]:
        raise RuntimeError(f"这版复盘 Mod 对应游戏 {requirements['game']}。检测到 {version}。")
    if review.read_json(advisor / "SpireAdvisor.json").get("version") != requirements["advisor"]:
        raise RuntimeError(f"没有检测到已验证的 SpireAdvisor {requirements['advisor']}。")
    trace("files")
    doctor = HERE / "尖塔复盘自检.exe"
    if not doctor.is_file():
        raise RuntimeError("安装包缺少自检程序，请完整解压。")
    if not (PACKAGE / f"{MOD_ID}.dll").is_file():
        raise RuntimeError("没有找到 Mod 的 DLL，请先解压完整安装包。")
    from recording_source import frozen_path
    frozen_path()
    package_version = review.read_json(PACKAGE / f"{MOD_ID}.json")["version"]
    trace("numpy")
    import numpy
    trace("torch")
    import torch
    if not numpy.__version__ or not torch.__version__:
        raise RuntimeError("Python 环境缺少本地模型依赖。")

    trace("settings")
    settings_path = find_settings()
    settings_before = settings_path.read_bytes()
    settings = review.read_json(settings_path)
    mod_settings = settings.get("mod_settings")
    if not mod_settings or not mod_settings.get("mods_enabled"):
        raise RuntimeError("请先在游戏内启用 Mod，再退出游戏运行安装。")
    entries = mod_settings.get("mod_list", [])
    if not any(entry.get("id") == "SpireAdvisor" and entry.get("is_enabled") for entry in entries):
        raise RuntimeError("游戏设置里没有开启 SpireAdvisor。")
    mod_settings["mod_list"] = [entry for entry in entries if entry.get("id") != MOD_ID]
    mod_settings["mod_list"].append({"id": MOD_ID, "is_enabled": True, "source": "mods_directory"})

    trace("backup")
    advisor_config = advisor / "SpireAdvisor.config.json"
    config_before = advisor_config.read_bytes() if advisor_config.is_file() else None
    target = inside(mods / MOD_ID, mods)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup_root = inside(game / "SpireReviewBackups" / installed_version(target) / stamp, game)
    backup_root.mkdir(parents=True)
    (backup_root / "settings.save").write_bytes(settings_before)
    if config_before is not None:
        (backup_root / "SpireAdvisor.config.json").write_bytes(config_before)
    prior = inside(backup_root / MOD_ID, game)

    with tempfile.TemporaryDirectory(prefix="spire-review-staging-", dir=game, ignore_cleanup_errors=True) as work:
        staged = inside(Path(work) / MOD_ID, game)
        trace("prepare")
        shutil.copytree(PACKAGE, staged)
        shutil.copy2(doctor, staged / "SpireReviewDoctor.exe")
        engine = prepare_replay(staged, game, advisor)
        trace("launch")
        verify_replay_launch(engine)
        trace("replace")
        (staged / "bridge" / "python.path").write_text(str(Path(sys.executable).resolve()), encoding="utf-8")
        moved_prior = False
        installed_new = False
        settings_written = False
        try:
            if target.exists():
                target.rename(prior)
                moved_prior = True
            staged.rename(target)
            installed_new = True
            trace("config")
            review.write_json(settings_path, settings)
            settings_written = True
            if not moved_prior:
                review.edit_recording()
            elif not review.review_ready(advisor):
                config = review.read_json(advisor_config) if advisor_config.is_file() else {}
                config.update(log_decisions=True, dump_frames=True)
                review.write_json(advisor_config, config)
        except Exception:
            _rollback = "rollback"
            if installed_new and target.exists():
                target.rename(staged)
            if moved_prior and prior.exists():
                prior.rename(target)
            if settings_written:
                replace_bytes(settings_path, settings_before)
            if config_before is not None:
                replace_bytes(advisor_config, config_before)
            elif advisor_config.is_file():
                advisor_config.unlink()
            _rollback = "rolledback"
            raise
    trace("done", "ok")
    print(f"已安装尖塔复盘 Mod v{package_version}。")
    if moved_prior:
        print(f"旧版已保留在 {backup_root}。")
    print("从 Steam 启动游戏，在主菜单或一局结束后按 F4 打开。")


if __name__ == "__main__":
    try:
        install()
    except Exception as error:
        trace(_step, "failed", _rollback or type(error).__name__)
        print(f"安装失败：{error}")
        sys.exit(1)
