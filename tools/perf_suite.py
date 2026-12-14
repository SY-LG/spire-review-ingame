"""Run alternating full-game trials against an immutable local baseline.

Examples (repo root): python -B -X utf8 tools/perf_suite.py --runs <id1> <id2>
See PERFORMANCE.md for baseline capture, interpretation, and acceptance criteria.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
from time import monotonic

import perf_compare
import perf_probe
import perf_samples
from perf_trial import fingerprint, save

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
LAB = ROOT / "build/perf-lab"
BRIDGE = ROOT / "SpireReviewInGame/bridge"
BASELINE = LAB / "baseline-v0.12.1"
CONFIGS = {
    "A": ("file", 1, "normal"),
    "B": ("pipe", 1, "normal"),
    "C": ("file", 2, "normal"),
    "D": ("pipe", 2, "normal"),
    "E": ("pipe", 2, "choices"),
}


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def check_snapshot(root):
    listed = set()
    for line in (root / "SHA256SUMS").read_text(encoding="ascii").splitlines():
        expected, name = line.split("  ", 1)
        path = root / name
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError("基准已变化 " + name)
        listed.add(path)
    bridge = root / "SpireReviewInGame/bridge"
    if not (bridge / "progressive.py").is_file() or not set(bridge.glob("*.py")) <= listed:
        raise ValueError("未锁定所有基准模块")
    return bridge


def trace(folder):
    # Scheduling across floors is allowed to change. Values, paths and repetition
    # count of every draw may not change. Never compare just their averages.
    result = defaultdict(Counter)
    for kind, _, key, value in perf_probe.read_events(folder):
        result[kind][perf_probe.canonical([key, value])] += 1
    return result


def compare_trials(reference, candidate):
    a, b = [load(p / "metrics.json") for p in (reference, candidate)]
    if (a["run"], a["input_sha256"]) != (b["run"], b["input_sha256"]):
        return ["对局输入不同"]
    if a.get("dependency_sha256") != b.get("dependency_sha256"):
        return ["录像、存档、日志、模型或引擎指纹不一致"]
    left, right = [load(p / "report.json") for p in (reference, candidate)]
    errors = []
    for label, report, folder in [("基准", left, reference), ("候选", right, candidate)]:
        errors.extend(label + " " + error for error in perf_compare.validate_report(report)[:15])
        sample_errors = perf_samples.validate_samples(report, perf_probe.read_events(folder))
        errors.extend(label + " " + error for error in sample_errors[:15])
    errors.extend(perf_compare.compare_reports(left, right))
    if not errors and perf_compare.choice_ranking(left) != perf_compare.choice_ranking(right):
        errors.append("选择损失排行不一致")
    old, new = trace(reference), trace(candidate)
    for events, stats in ((old, a), (new, b)):
        counts = {k: sum(v.values()) for k, v in events.items()}
        if (not counts.get("evaluate") or counts != stats["calls"]
                or counts.get("request", 0) != counts.get("_native", 0)):
            errors.append("样本取证不完整")
        if not counts.get("_score_branch") or not counts.get("request"):
            errors.append("缺少有效的重放或备选分支，不能验收通信与样本")
    for kind in sorted(set(old) | set(new)):
        if old[kind] == new[kind]:
            continue
        for label, differences in [("缺少", old[kind] - new[kind]), ("新增", new[kind] - old[kind])]:
            if differences:
                errors.append(f"{kind} {label} {sum(differences.values())} 条，首项 {next(iter(differences))[:550]}")
    return errors


class Resources:
    """Estimate aggregate RSS and CPU across analysis, its workers and the Explorer-launched hosts."""
    def __init__(self, pid, engine):
        import psutil
        self.ps = psutil
        self.root = psutil.Process(pid)
        self.engine = os.path.normcase(str(engine)) if engine else None
        self.started = monotonic()
        self.cpu = {}
        self.peak = 0
        self.peers = {}
        self.next_scan = 0
        self.game_open = False

    def sample(self):
        ps = self.ps
        if monotonic() >= self.next_scan:
            self.next_scan = monotonic() + 1
            self.peers = {}
            for p in ps.process_iter(["name"]):
                name = (p.info["name"] or "").lower()
                if name == "slaythespire2.exe":
                    self.game_open = True
                if name != "pythonw.exe" or not self.engine:
                    continue
                try:
                    args = p.cmdline()
                    if (any(Path(arg).name == "replay_desktop.py" for arg in args)
                            and self.engine in [os.path.normcase(a) for a in args]):
                        self.peers[p.pid] = p
                except ps.Error:
                    pass
        group = {self.root.pid: self.root, **self.peers}
        for p in list(group.values()):
            try:
                group.update({c.pid: c for c in p.children(recursive=True)})
            except ps.Error:
                pass
        rss = 0
        for pid, p in group.items():
            try:
                info = p.cpu_times()
                self.cpu[pid] = info.user + info.system
                rss += p.memory_info().rss
            except ps.Error:
                pass
        self.peak = max(rss, self.peak)

    def result(self):
        return dict(peak_mib=round(self.peak/2**20, 1), game_open=self.game_open,
                    cpu_percent=round(100 * sum(self.cpu.values()) /
                                      max(.001, monotonic() - self.started) / (os.cpu_count() or 1), 1))


def run_trial(source, folder, run, mode, engine):
    transport, workers, priority = CONFIGS[mode]
    env = dict(os.environ, SPIRE_REVIEW_WORKERS=str(workers), SPIRE_REVIEW_TRANSPORT=transport,
               SPIRE_REVIEW_PRIORITY=priority, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    cmd = [sys.executable, "-B", "-X", "utf8", str(TOOLS / "perf_trial.py"), str(source), str(folder), run]
    if engine:
        cmd.extend(["--engine", str(engine)])
    with subprocess.Popen(cmd, env=env) as proc:
        monitor = Resources(proc.pid, engine)
        stopping = None
        try:
            while proc.poll() is None:
                monitor.sample()
                if ((folder.parents[1] / "stop").exists() or monotonic() - monitor.started > 1200):
                    if folder.is_dir() and stopping is None:
                        (folder / "stop").touch()
                        stopping = monotonic()
                    if stopping is not None and monotonic() - stopping > 125:
                        proc.kill()
                        raise TimeoutError("等待复盘清理超时，已停止本轮，结果不计入")
                try:
                    proc.wait(.35)
                except subprocess.TimeoutExpired:
                    pass
        except BaseException:
            if folder.is_dir():
                (folder / "stop").touch()
            raise
    if proc.returncode:
        raise RuntimeError(f"{run} {mode} 测试异常结束 {proc.returncode}")
    metrics = load(folder / "metrics.json")
    metrics.update(monitor.result())
    save(folder / "metrics.json", metrics)
    return metrics


def summarize(results, out, modes, runs, repeats):
    lines = ["# 复盘回归实测", "", "耗时为各局多次完整分析的中位数，含桌面中转，单位为秒。降幅为正表示更快。", "",
             "| 对局 | 组 | 次数 | 整局 | 首屏 | 一半选择可见 | 降幅 | CPU 占比 | 峰值 MiB | 分支样本/局 | 校验 |",
             "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|"]
    gains = defaultdict(list)
    for run in runs:
        groups = {m: [r for r in results if r["run"] == run and r["mode"] == m] for m in modes}
        if not groups["A"]:
            continue
        baseline = median(x["elapsed"] for x in groups["A"])
        for mode, group in groups.items():
            if not group:
                continue
            t = median(x["elapsed"] for x in group)
            first = median(x["first"] for x in group)
            half_times = [x["choices"]["half"] for x in group if x.get("choices")]
            half = f"{median(half_times):.2f}" if half_times else "—"
            samples = group[0].get("calls", {}).get("_score_branch", 0)
            cpu = median(x["cpu_percent"] for x in group)
            peak = max(x["peak_mib"] for x in group)
            gain = 100*(1-t/baseline)
            ok = not any(x["errors"] for x in group)
            if ok and len(group) == repeats and len(groups["A"]) == repeats:
                gains[mode].append(gain)
            lines.append(f"| {run} | {mode} | {len(group)} | {t:.2f} | {first:.2f} | {half} | {gain:+.1f}% | "
                         f"{cpu:.1f}% | {peak:.1f} | {samples} | {'一致' if ok else '异常'} |")
    lines += ["", "A 冻结基准，B 管道，C 文件通信加双进程，D 管道加双进程，E 在 D 上优先局外选择。", ""]
    if any(x["game_open"] for x in results):
        lines += ["检测到游戏同时运行，资源争用可能影响计时。", ""]
    for mode in modes.replace("A", ""):
        if len(gains[mode]) == len(runs):
            g = median(gains[mode])
            enough = (repeats >= 3 and len(runs) >= 6 and not any(
                x["errors"] or x["game_open"] or not x.get("dependency_sha256")
                or not x.get("calls", {}).get("_score_branch") for x in results if x["mode"] in ("A", mode)))
            state = ("达到 30% 性能目标" if g >= 30 else "未达到 30% 性能目标") if enough else "仅供初测"
            lines.append(f"- {mode} 各局耗时降幅中位数 {g:+.1f}%，{state}。")
    for x in results:
        if x["errors"]:
            lines.extend(["", f"### {x['run']} {x['mode']} 第 {x['round']} 轮", ""])
            lines.extend("- " + e for e in x["errors"])
    save(out / "results.json", results)
    (out / "summary.md").write_text("\n".join(lines)+"\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", nargs="+", required=True)
    parser.add_argument("--modes", default="ABCD")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--out", type=Path, default=LAB / datetime.now().strftime("run-%Y%m%d-%H%M%S"))
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    parser.add_argument("--engine", type=Path, default=LAB / "replay-engine")
    args = parser.parse_args()
    modes, runs = args.modes, args.runs
    if (not modes.startswith("A") or len(set(modes)) != len(modes) or not set(modes) <= CONFIGS.keys()
            or len(set(runs)) != len(runs) or not all(x.isdecimal() for x in runs) or args.repeats < 1):
        parser.error("组名须从 A 开始，各组和数字对局编号不能重复，轮数至少为 1")
    import psutil
    baseline = check_snapshot(args.baseline)
    candidate = fingerprint(BRIDGE)
    if not (args.engine / "host/SpireHost.dll").is_file():
        parser.error("请指定完整的 --engine 重放引擎目录")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    print(out, flush=True)
    results = []
    for run in runs:
        anchor = out / run / "1-A"
        for index in range(args.repeats):
            order = modes if index % 2 == 0 else modes[::-1]
            for mode in order:
                if (out / "stop").exists():
                    return 2
                folder = out / run / f"{index+1}-{mode}"
                print(f"第 {index+1}/{args.repeats} 轮 {run} {mode}", flush=True)
                metrics = run_trial(baseline if mode == "A" else BRIDGE, folder, run, mode, args.engine.resolve())
                if mode != "A" and metrics["sources"] != candidate:
                    raise RuntimeError("候选版已变化，请分开测试")
                errors = compare_trials(anchor, folder)
                results.append(dict(metrics, mode=mode, round=index+1, errors=errors))
                summarize(results, out, modes, runs, args.repeats)
                if errors:
                    print("\n".join(errors[:3]), flush=True)
                else:
                    print("逐帧、重放、逐样本和报告校验一致", flush=True)
    return int(any(x["errors"] for x in results))


if __name__ == "__main__":
    sys.exit(main())
