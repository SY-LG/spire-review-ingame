using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text.RegularExpressions;
using static Doctor.Data;
using static Doctor.State;
using static System.IO.Path;

namespace Doctor;

internal sealed partial class Scan
{
    private static readonly Dictionary<string,string> Steps = new()
    {
        ["release"]="获取发布信息", ["download"]="下载安装包", ["checksum"]="验证安装包", ["extract"]="解压安装包",
        ["manifest"]="核对版本", ["python"]="寻找 Python", ["begin"]="启动安装器", ["game"]="检查游戏是否退出",
        ["advisor"]="定位 Advisor", ["versions"]="核对游戏与 Advisor", ["files"]="检查模组文件",
        ["numpy"]="导入 numpy", ["torch"]="导入 torch", ["settings"]="读取游戏设置", ["backup"]="备份",
        ["prepare"]="准备重放程序", ["launch"]="启动重放程序", ["replace"]="替换文件", ["config"]="写入设置",
        ["done"]="安装结束", ["missing"]="缺少安装脚本"
    };
    private void History()
    {
        var file = Combine(ctx.Diagnostics, "install.txt");
        var fields = File.Exists(file) && File.GetLastWriteTimeUtc(file) > DateTime.UtcNow.AddDays(-7)
            ? Read(file, 1024).Split('|') : Array.Empty<string>();
        var stage = ctx.Failure;
        var state = "failed";
        var kind = "";
        var source = "";
        var target = "";
        if ((stage == "" || stage == "trace") && fields.Length == 5)
        {
            stage = fields[0]; state = fields[1];
            kind = fields[2] switch {
                "PermissionError" => " · 拒绝访问", "FileNotFoundError" => " · 文件缺失",
                "ModuleNotFoundError" => " · 缺少依赖", "OSError" => " · 读写或加载失败",
                "ImportError" => " · 导入异常", "rolledback" => " · 已回滚", "rollback" => " · 回滚未完成", _ => "" };
            source = fields[3] == "online" ? "一键安装" : "手动安装";
            target = Version(fields[4]) == "?" ? "" : " " + Version(fields[4]);
        }
        if (!Steps.TryGetValue(stage, out var label))
        {
            if (ctx.Installing) report.Add(Fail, "INST-UNKNOWN", "安装未完成", "没有获取到这次安装的具体停止位置。",
                "可直接把诊断图发给作者。", 37);
            return;
        }
        var success = state == "ok" && stage == "done";
        var recent = File.GetLastWriteTimeUtc(file) > DateTime.UtcNow.AddMinutes(-10);
        var history = !ctx.Installing && !InstallCheck && (success || !recent || ctx.Entry == "game");
        string status = success ? "通过" : state == "failed" ? "失败" : "无后续记录";
        var tip = stage switch {
            "release" or "download" => "请检查访问发布页的网络连接，或使用已下载的完整安装包。",
            "checksum" or "extract" or "manifest" or "missing" => "请重新下载同一版本的完整压缩包并全部解压。",
            "game" => "请完全退出游戏，再运行安装器。",
            _ => "请把检查结果发给作者，报告中已保留上次失败的步骤。"
        };
        var p = stage is "release" or "download" or "checksum" or "extract" or "manifest" or "missing" ? 110 : 49;
        report.Add(success || history || (!recent && !ctx.Installing) ? Info : ctx.Installing ? Fail : Warn, "INST-" + stage.ToUpperInvariant(),
            "最近安装 · " + label + status, (source == "" ? report.Origin : source) + target + kind +
            (ctx.Installing ? " · 已记录最后一步。" : " · 历史记录，当前结果见复测。"), tip, p);
    }

    private static readonly Dictionary<string,string> Events = new()
    {
        ["init"]="开始加载", ["ready"]="界面就绪", ["attach_failed"]="挂载失败", ["f4"]="收到 F4",
        ["menu"]="打开复盘", ["list_start"]="请求列表", ["list_ok"]="列表成功", ["list_fail"]="列表失败",
        ["analyze_start"]="请求分析", ["analyze_ok"]="分析成功", ["analyze_fail"]="分析失败",
        ["list_timeout"]="列表超时", ["analyze_timeout"]="分析超时", ["journal_failed"]="主线录制异常"
    };
    private void Session()
    {
        string path = Combine(ctx.Diagnostics, "game.txt");
        var lines = File.Exists(path) && File.GetLastWriteTimeUtc(path) >= DateTime.UtcNow.AddDays(-7)
            ? Read(path, 8192).Split('\n') : Array.Empty<string>();
        bool current = false;
        var ps = Process.GetProcessesByName("SlayTheSpire2");
        try
        {
            foreach (var p in ps)
                if (lines.Length != 0 && lines[0].Trim() == p.Id + "|" + p.StartTime.ToUniversalTime().Ticks)
                    current = true;
        }
        finally { foreach (var p in ps) p.Dispose(); }
        bool relevant = ctx.Symptom == "按 F4 没反应";
        if (lines.Length < 2 || (!current && ps.Length != 0))
        {
            report.Add(relevant ? Warn : Skip, "UI-UNKNOWN", "无法核实本次游戏加载",
                "没有匹配的启动记录。游戏未启动或旧版复盘也可能没有记录。",
                "请从 Steam 启动游戏，在主菜单按 F4 后再检查。", 35);
            return;
        }
        var events = new Dictionary<string,string>();
        foreach (var line in lines.Skip(1))
        {
            var fields = line.Trim().Split('|');
            if (!Events.TryGetValue(fields[0], out var label)) continue;
            var group = fields[0].Split('_')[0];
            string detail = fields.Length == 3 && int.TryParse(fields[1], out var code) &&
                int.TryParse(fields[2], out var ms) && ms >= 0 ? $"（退出码 {code}，{ms}ms）" : "";
            events[group] = label + detail;
        }
        bool ready = events.ContainsKey("ready");
        var evidence = (current ? "当前进程" : "最近一次记录，游戏已退出") + " · " + string.Join(" → ", events.Values);
        if (ready && !events.ContainsKey("f4")) evidence += " · 未记录到 F4";
        bool error = events.Values.Any(v => v.Contains("失败") || v.Contains("超时") || v.Contains("异常"));
        report.Add(error || !ready || relevant && !events.ContainsKey("f4") ? Warn : Info,
            "UI", !ready ? "未确认界面挂载" : error ? "游戏内有失败记录" : "游戏内加载记录",
            evidence, "请把诊断图发给作者。独立读取列表成功也不能证明游戏已经收到了按键。", 48);
    }
}
