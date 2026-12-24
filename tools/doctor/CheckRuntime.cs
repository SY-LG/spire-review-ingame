using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Threading;
using static Doctor.Data;
using static Doctor.State;
using static System.IO.Path;

namespace Doctor;

internal sealed partial class Scan
{
    private void Python()
    {
        var options = new List<PythonEnv>();
        PythonEnv Candidate(string path, string label)
        {
            if (!PythonEnv.Trusted(path)) return null;
            path = GetFullPath(path);
            var found = options.FirstOrDefault(o => string.Equals(o.File, path, StringComparison.OrdinalIgnoreCase));
            if (found == null)
            {
                if (options.Count >= 5) return null;
                options.Add(found = new PythonEnv(path));
            }
            found.Sources.Add(label);
            return found;
        }

        var pathFile = installed == null ? null : Combine(installed, "bridge", "python.path");
        bool saved = File.Exists(pathFile);
        var inGame = !InstallCheck && !staged && root != null;
        var recorded = saved ? Candidate(Read(pathFile, 2048), "游戏记录") : null;
        var specified = Environment.GetEnvironmentVariable("SPIRE_REVIEW_PYTHON");
        var configured = Candidate(specified, "指定环境");
        var path = Candidate(PythonEnv.OnPath(), "系统默认");
        var py = Candidate(PythonEnv.Launcher311(), "py -3.11");
        foreach (var python in PythonEnv.Registered()) Candidate(python, "已注册");

        if (options.Count == 0)
        {
            report.Add(Fail, "PY-NONE", "未找到可验证的 Python", "已查安装记录、环境变量、PATH、py 启动器和注册表。",
                "请准备 64 位官方 Python " + Rules.Value("python") + " 或更高版本，并安装 numpy 和 torch。", 87);
            return;
        }
        for (int i = 0; i < options.Count; i++)
        {
            progress(55, $"正在测试 Python 环境 {(char)('A' + i)} 的 numpy 和 torch");
            var option = options[i];
            option.Test = Probe.Run(option.File, new {task = "env"}, 40, cancel);
            report.Add(option.Usable ? Ok : Info, "PY-" + (char)('A' + i),
                option.Usable ? "Python 组件可用" : "此环境未通过组件检查", option.Info);
        }
        var good = options.FirstOrDefault(o => o.Usable);
        var a = ctx.Entry == "online" ? (path?.Usable == true ? path : py ?? path) : py ?? path;
        active = inGame ? (saved ? recorded : path) :
            !string.IsNullOrEmpty(specified) ? configured : a;
        string Label(PythonEnv item) => item == null ? "无法验证" : "环境 " + (char)('A' + options.IndexOf(item));
        string source = inGame ? (saved ? "游戏使用" : "游戏回退到") :
            ctx.Entry == "online" ? "一键安装候选" : "手动安装候选";
        var routes = $"{source} {Label(active)} · 要求 {Rules.Value("python")}+ / 64 位";
        if (inGame && !saved)
            report.Add(Warn, "PY-PATH", "缺少游戏的 Python 记录", "未找到 bridge/python.path，游戏会尝试系统默认解释器。",
                "请在游戏退出后重新运行安装器，记录可用环境。", 47);
        if (active?.Usable == true)
            report.Add(Ok, "PY-SELECT", inGame ? "复盘使用的 Python" : "安装器候选环境", routes);
        else if (good != null)
        {
            report.Add(Fail, "PY-ENV", "已有可用的 Python，当前入口没有用上", routes + " · 可用的是" + Label(good) + "。",
                "先不用重装 Python。请把诊断图发给作者，核对安装器和游戏的解释器选择。", 86);
        }
        else
            report.Add(Fail, "PY-DEPS", "Python 组件检查未通过", routes + " · 各环境的组件结果见下方。",
                "检查同一环境中的 numpy、torch 和 pythonw，再运行安装程序。", 85);
    }

    private void Models()
    {
        var dir = Combine(ctx.Local, "SpireAdvisor", "models");
        var files = Directory.Exists(dir) ? Directory.GetFiles(dir, "*.pt") : Array.Empty<string>();
        var duplicates = new List<string>();
        foreach (var role in Roles)
        {
            int n = files.Count(f => GetFileName(f).StartsWith(role + "-", StringComparison.OrdinalIgnoreCase));
            if (n > 0) roles.Add(role);
            if (n > 1) duplicates.Add(role);
        }
        var missing = Roles.Except(roles).ToArray();
        report.Add(roles.Count == 0 ? Fail : missing.Length > 0 || duplicates.Count > 0 ? Warn : Ok, "MODEL-FILES",
            roles.Count == 0 ? "没有匹配的模型文件" : missing.Length > 0 ? "部分角色缺少模型" :
            duplicates.Count > 0 ? "同一角色有多份模型" : "六个角色的模型文件齐全",
            $"SpireNet {Rules.Value("model")} · {roles.Count}/6 个角色" +
            (missing.Length > 0 ? " · 缺少 " + string.Join("、", missing) : "") +
            (duplicates.Count > 0 ? " · 重复 " + string.Join("、", duplicates) : ""),
            "请核对 Advisor 模型目录中已解压的 .pt 文件。", 57);
        if (!advisorOk || active?.CanInfer != true || roles.Count == 0)
        {
            report.Add(Skip, "MODEL-LOAD", "模型加载", "需要正确的 Advisor、Python 环境和模型文件。");
            return;
        }
        var test = Probe.Run(active.File, new {task="models", advisor, models=dir, roles}, 120, cancel);
        if (test.Get("server") == "different")
        {
            report.Add(Warn, "ADV-DIFF", "Advisor 推理程序与参考版本不同", "已跳过模型加载，未运行这个目录的推理脚本。",
                "请核对官方 Advisor 版本，或把本图发给作者。", 60);
            return;
        }
        var failed = roles.Where(r => test.Get(r) != "ok").ToArray();
        bool passed = test.Success && failed.Length == 0;
        var info = $"官方推理程序加载 {roles.Count - failed.Length}/{roles.Count} · " +
            (test.Success ? test.Duration : test.Failure);
        if (failed.Length > 0)
            info += " · " + string.Join("、", failed.Select(r => r + " " + Probe.Reason(test.Get(r))));
        report.Add(passed ? Ok : Fail, "MODEL-LOAD", passed ? "模型加载成功" : "模型加载未通过",
            info, "请核对模型和 Advisor 的版本，检查上面列出的角色。", 65);
    }

    private void ListRuns()
    {
        if (active == null || !bridgeOk || staged || !gameOk)
        {
            report.Add(Skip, "LIST", "对局列表", staged ? "尚未安装本包，不能验证游戏内列表。" : "需要可用的解释器和已核对的复盘程序。");
            return;
        }
        var result = Probe.Run(active.File, new {task="list", bridge=Combine(installed, "bridge")}, 60, cancel);
        var count = result.Number("count");
        var recorded = result.Number("captured");
        if (!result.Success || count < 0 || recorded < 0 || recorded > count)
            report.Add(Fail, "LIST-FAIL", "读取对局列表失败",
                (result.Get("stage") == "decode" ? "解析列表" : "调用列表") + " · " + result.Failure,
                "问题发生在打开列表时。请把诊断图发给作者，无需发送存档。", 71);
        else AddList(count, recorded, result.Duration);
    }

    internal void AddList(int count, int recorded, string duration)
    {
        var evidence = $"{duration} · 筛选前 {count} 局，有录制来源 {recorded} 局。未导出对局内容。";
        if (ctx.Symptom == "列表没有对局")
        {
            report.Add(Warn, count == 0 ? "LIST-EMPTY" : "LIST-FILTER",
                count == 0 ? "列表可以读取，未找到已结束的对局" : "本地读到了对局，请先检查筛选条件",
                evidence, count == 0 ? "如果已打完一局，请把图片发给作者，核对档案和历史读取情况。" :
                "在 F4 的对局列表里点「清空筛选」。如果仍不显示，请把图片发给作者。", 36);
        }
        else report.Add(Ok, count == 0 ? "LIST-EMPTY" : "LIST",
            count == 0 ? "成功读取，暂无已结束的对局" : "对局列表读取成功", evidence);
    }

    private static string ReplayStep(Probe t)
    {
        var stages = new Dictionary<string,string> { ["prepare"]="准备", ["launch"]="启动", ["connect"]="管道连接",
            ["ready"]="等待就绪", ["request"]="请求", ["reply"]="等待回复", ["shutdown"]="关闭", ["closed"]="已关闭" };
        var marks = stages.Where(s => t.Number(s.Key) >= 0).OrderBy(s => t.Number(s.Key))
            .Select(s => $"{s.Value} {t.Number(s.Key)}ms");
        return string.Join(" → ", marks) + " · " + (t.Success ? t.Duration : t.Failure);
    }

    private void Replay()
    {
        if (!bridgeOk || !gameOk || active == null || !active.Windowed || (staged && !advisorOk))
        {
            report.Add(Skip, "REPLAY", "桌面重放", "需要匹配的分析器、游戏文件、pythonw 和重放程序。");
            return;
        }
        var engine = Combine(root, "replay-engine");
        var mismatch = staged ? null : CheckFiles(root, "hashes", "replay-engine/");
        if (mismatch != null)
        {
            report.Add(Warn, "REPLAY-DIFF", "重放程序与本包不一致", mismatch + "，跳过启动测试。",
                "请使用与已装版本配套的自检程序核对。", 52);
            return;
        }
        if (!staged && !File.Exists(Combine(engine, "game", "sts2.dll")))
        {
            report.Add(Fail, "REPLAY-GAME", "缺少重放需要的游戏文件", "replay-engine/game 中未找到 sts2.dll。",
                "退出游戏后重新运行完整安装器。", 72);
            return;
        }
        Probe Test(string mode) => Probe.Run(active.File,
            new {task="replay", @base=root, mode, staged, game, advisor}, staged ? 160 : 122, cancel);
        bool file = Environment.GetEnvironmentVariable("SPIRE_REVIEW_TRANSPORT") == "file";
        var first = Test(file ? "file" : "pipe");
        var mode = (staged ? "临时副本" : "已安装") + (file ? " · 文件通信" : " · 管道通信");
        if (first.Success)
        {
            report.Add(Ok, "REPLAY", "重放程序启动、响应和关闭成功", mode + " · " + ReplayStep(first));
            return;
        }
        var evidence = mode + " · " + ReplayStep(first);
        bool compare = !file && first.Get("stage") != "prepare";
        if (compare)
        {
            progress(96, "管道测试未通过，正在用临时文件对照");
            var second = Test("file");
            report.Add(second.Success ? Ok : Fail, "REPLAY-FILE", "文件通信对照" + (second.Success ? "通过" : "失败"),
                ReplayStep(second), "请把两次结果发给作者。", 62);
            if (second.Success)
            {
                report.Add(Fail, "REPLAY-PIPE", "管道方式未通过，文件通信可用", evidence,
                    "已定位到两种通信方式的差异。请发送诊断图片，无需关闭安全软件。", 75);
                return;
            }
        }
        report.Add(Fail, "REPLAY-FAIL", "桌面重放测试失败", evidence, "请把诊断图片发给作者核对失败步骤。", 74);
    }
}
