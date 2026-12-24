using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using Microsoft.Win32;
using static Doctor.Data;
using static Doctor.State;
using static System.IO.Path;

namespace Doctor;

internal sealed partial class Scan
{
    private readonly Context ctx;
    private readonly CancellationToken cancel;
    private readonly Action<int, string> progress;
    private readonly Report report = new();
    private string game, advisor, installed, root;
    private bool staged, advisorOk, gameOk, bridgeOk, packageOk;
    private PythonEnv active;
    private readonly List<string> roles = new();
    private static readonly string[] Roles = { "IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER", "FOOL" };
    private static readonly string[] AdvisorFiles = { "SpireAdvisor.json", "SpireAdvisor.dll", "server/infer.py",
        "vocab/vocab.json", "vocab/catalog.json", "vocab/fair-localization-eng.json" };
    private bool InstallCheck => ctx.Installing || ctx.Symptom == "安装失败";
    internal Scan(Context context, CancellationToken token, Action<int, string> onProgress)
    {
        ctx = context; cancel = token; progress = onProgress;
        report.Origin = ctx.Entry switch { "manual" => "手动安装", "online" => "一键安装", "game" => "游戏内",
            _ => ctx.IsPackage ? "安装包" : "独立运行" };
        report.Symptom = ctx.Symptom;
    }

    public Report Run()
    {
        var steps = new (string name, Action check)[] {
            ("读取最近一次安装记录", History), ("核对安装包", Package),
            ("查找 Steam 游戏和版本", Locate), ("检查 Advisor 的文件和目录", Advisor),
            ("检查游戏设置和录制开关", Settings), ("核对复盘文件", Review),
            ("检查 Python 和分析组件", Python), ("检查六个角色的模型", Models),
            ("核实游戏内启动记录", Session), ("测试读取对局列表", ListRuns),
            ("测试后台重放程序", Replay)
        };
        for (int i = 0; i < steps.Length; ++i)
        {
            if (cancel.IsCancellationRequested) break;
            progress(i * 100 / steps.Length, steps[i].name);
            try { steps[i].check(); }
            catch (OperationCanceledException) { break; }
            catch (Exception e)
            {
                report.Add(Warn, "CHECK-" + (i + 1), steps[i].name + "未完成", Problem(e) + $"（0x{e.HResult:X8}）",
                    "请把诊断图片发给作者，已保留其他检查的结果。", 42);
            }
        }
        if (cancel.IsCancellationRequested)
            report.Add(Warn, "PARTIAL", "本次自检已停止", "只包含停止前完成的项目。", "可先发送这份结果，或重新检查。", 1);
        return report;
    }

    private static IEnumerable<string> Games()
    {
        yield return Environment.GetEnvironmentVariable("SPIRE_REVIEW_GAME");
        foreach (var key in new[] { @"HKEY_CURRENT_USER\Software\Valve\Steam", @"HKEY_LOCAL_MACHINE\SOFTWARE\WOW6432Node\Valve\Steam" })
        {
            foreach (var field in new[] { "SteamPath", "InstallPath" })
            {
                if (!(Registry.GetValue(key, field, null) is string steam) || !LocalPath(steam)) continue;
                yield return Combine(steam, @"steamapps\common\Slay the Spire 2");
                var file = Combine(steam, @"steamapps\libraryfolders.vdf");
                if (!File.Exists(file)) continue;
                foreach (Match m in Regex.Matches(Read(file), "\"path\"\\s+\"([^\"]+)\""))
                    yield return Combine(m.Groups[1].Value.Replace(@"\\", @"\"), @"steamapps\common\Slay the Spire 2");
            }
        }
    }

    private static bool LocalPath(string path) => !string.IsNullOrEmpty(path) && Regex.IsMatch(path, @"^[a-zA-Z]:[\\/]");
    private void Locate()
    {
        var home = new DirectoryInfo(ctx.Home);
        var local = home.Name == Mod && home.Parent?.Name == "mods" ? home.Parent.Parent?.FullName : ctx.Home;
        var configured = Environment.GetEnvironmentVariable("SPIRE_REVIEW_GAME");
        var candidates = Games().Prepend(local).Where(LocalPath).Select(p => GetFullPath(p).TrimEnd('\\'))
            .Distinct(StringComparer.OrdinalIgnoreCase).Where(p => File.Exists(Combine(p, "SlayTheSpire2.exe")) ||
            File.Exists(Combine(p, "release_info.json"))).ToArray();
        var chosen = candidates.FirstOrDefault(p => string.Equals(p, local?.TrimEnd('\\'), StringComparison.OrdinalIgnoreCase)) ??
            candidates.FirstOrDefault(p => LocalPath(configured) &&
                string.Equals(p, GetFullPath(configured).TrimEnd('\\'), StringComparison.OrdinalIgnoreCase));
        Locate(candidates, chosen);
    }

    internal void Locate(string[] roots, string chosen)
    {
        if (roots.Length == 0)
        {
            report.Add(Fail, "GAME-MISSING", "没有定位到游戏", "已检查指定目录和 Steam 库，未找到游戏程序或版本文件。",
                "请确认游戏已在 Steam 安装。也可以把自检工具放到游戏目录里再打开。", 97);
            return;
        }
        if (roots.Length > 1 && chosen == null)
        {
            report.Add(Fail, "GAME-MULTIPLE", "找到了多份游戏", $"发现 {roots.Length} 个位置，无法确认使用哪份。",
                "在 Steam 打开游戏的本地文件，把自检工具放到实际游戏目录再运行。", 98);
            return;
        }
        game = chosen ?? roots[0];
        advisor = Combine(game, "mods", "SpireAdvisor");
        installed = Combine(game, "mods", Mod);
        string version = Version(Json(Combine(game, "release_info.json")).Value("version"));
        var missing = new[] { "SlayTheSpire2.exe", "data_sts2_windows_x86_64/sts2.dll" }
            .Where(x => !File.Exists(Combine(game, x))).ToArray();
        gameOk = version == Rules.Value("game") && missing.Length == 0;
        var running = Context.Running();
        var evidence = $"游戏 {version} · 要求 {Rules.Value("game")} · 找到 {roots.Length} 份 · " +
            (running ? "正在运行" : "已退出");
        if (missing.Length > 0) evidence += " · 缺少 " + string.Join("、", missing);
        report.Add(gameOk ? Ok : Fail, gameOk ? "GAME" : "GAME-VERSION", gameOk ? "游戏版本与文件" : "游戏版本或文件不符合要求",
            evidence, "请检查游戏版本，并在 Steam 验证游戏文件完整性。", 95);
        if (running && InstallCheck)
            report.Add(Fail, "GAME-OPEN", "安装时游戏仍在运行", "检测到游戏进程。", "保存进度并正常退出游戏，再运行安装程序。", 99);
    }

    internal void Advisor()
    {
        if (game == null) { report.Add(Skip, "ADV", "Advisor 文件", "尚未确定游戏目录。"); return; }
        var inner = Combine(advisor, "mod", "SpireAdvisor");
        var direct = Combine(advisor, "SpireAdvisor");
        var mods = Combine(game, "mods");
        var options = new List<string> { advisor, inner, direct };
        if (Directory.Exists(mods))
            options.AddRange(Directory.EnumerateDirectories(mods).Where(d => GetFileName(d).IndexOf("advisor", StringComparison.OrdinalIgnoreCase) >= 0)
                .SelectMany(d => new[] {d, Combine(d, "SpireAdvisor"), Combine(d, "mod", "SpireAdvisor")}));
        var matches = options.Distinct(StringComparer.OrdinalIgnoreCase)
            .Where(d => File.Exists(Combine(d, "SpireAdvisor.json")) || File.Exists(Combine(d, "server/infer.py"))).ToList();
        if (matches.Count > 1 || (matches.Count == 1 && matches[0] != advisor &&
            new[] {"SpireAdvisor.dll", "SpireAdvisor.config.json", "server", "vocab"}.Any(f =>
                File.Exists(Combine(advisor, f)) || Directory.Exists(Combine(advisor, f)))))
        {
            report.Add(Fail, "ADV-CONFLICT", "发现多份或混合的 Advisor 文件", "标准位置和其他位置的文件冲突，未移动任何文件。",
                "请保留现有文件，把这张图发给作者确认应保留哪一份。", 91);
            return;
        }
        var folder = matches.FirstOrDefault() ?? advisor;
        var missing = AdvisorFiles.Where(f => !File.Exists(Combine(folder, f))).ToArray();
        if (missing.Length != 0)
        {
            var absent = !Directory.Exists(folder);
            report.Add(Fail, absent ? "ADV-MISSING" : "ADV-FILES", absent ? "找到了游戏，未找到 Advisor" : "Advisor 文件不完整",
                absent ? "mods 下未发现匹配的模组目录。" : "缺少 " + string.Join("、", missing),
                "请把完整的官方 SpireAdvisor " + Rules.Value("advisor") + " 文件夹放到游戏的 mods 目录。", 90);
            return;
        }
        var manifest = Json(Combine(folder, "SpireAdvisor.json"));
        string ver = Version(manifest.Value("version"));
        var valid = ver == Rules.Value("advisor") && manifest.Value("id") == "SpireAdvisor";
        if (folder != advisor)
        {
            var nested = folder == inner || folder == direct;
            var place = folder == inner ? "mods/SpireAdvisor/mod/SpireAdvisor" :
                        folder == direct ? "mods/SpireAdvisor/SpireAdvisor" : "mods 的其他子目录";
            report.Add(Fail, nested ? "ADV-NESTED" : "ADV-PATH",
                nested ? "Advisor 文件夹多套了一层" : "Advisor 在其他目录",
                $"{place} 找到了关键文件 · 版本 {ver} · 标准位置缺少推理入口。",
                "游戏和 Advisor 都找到了。先保留现有文件，把诊断图片发给作者即可。", 92);
        }
        if (!valid)
            report.Add(Fail, "ADV-VERSION", "Advisor 版本或标识不匹配", $"检测到 {ver} · 要求 {Rules.Value("advisor")}。",
                "请使用这版复盘对应的官方 Advisor。", 90);
        if (folder != advisor || !valid) return;
        advisorOk = true;
        report.Add(Ok, "ADV", "Advisor 目录和版本", $"{ver} · 清单、DLL、推理入口和三份词表均存在。");
        var cfg = Combine(advisor, "SpireAdvisor.config.json");
        var data = File.Exists(cfg) ? Json(cfg) : null;
        bool frames = data.Flag("dump_frames"), log = data.Flag("log_decisions");
        bool existing = Directory.Exists(installed);
        report.Add(log && frames ? Ok : existing ? Warn : Info, "RECORD",
            existing && !(log && frames) ? "Advisor 录制尚未完整开启" : "Advisor 录制设置",
            $"决策日志 {(log ? "开" : "关")} · 画面录制 {(frames ? "开" : "关")}" +
            (!existing ? " · 首次安装时会设置。" : ""), "请开启 Advisor 决策日志和画面录制，之后再开始新对局。", 28);
    }

    internal void Settings()
    {
        var steam = Combine(ctx.Roaming, "SlayTheSpire2", "steam");
        var files = Directory.Exists(steam) ? Directory.EnumerateDirectories(steam).Where(p => Regex.IsMatch(GetFileName(p), @"^\d+$"))
            .Select(p => Combine(p, "settings.save")).Where(File.Exists).ToArray() : Array.Empty<string>();
        if (files.Length != 1)
        {
            report.Add(InstallCheck || files.Length == 0 ? Fail : Warn, files.Length == 0 ? "SET-NONE" : "SET-MULTIPLE",
                files.Length == 0 ? "未找到游戏设置" : "无法确定安装用的 Steam 设置",
                $"可用的 settings.save 共 {files.Length} 份。安装器需要唯一一份。",
                files.Length == 0 ? "从 Steam 启动一次游戏，启用模组并正常退出。" : "请保留所有档案，交给作者确认。", 66);
            return;
        }
        Json(files[0]).TryGetValue("mod_settings", out var obj);
        var settings = obj as Dictionary<string,object>;
        var enabled = settings.Flag("mods_enabled");
        object list = null;
        settings?.TryGetValue("mod_list", out list);
        bool On(string id) => (list as object[] ?? Array.Empty<object>()).OfType<Dictionary<string, object>>()
            .Any(item => item.Value("id") == id && item.Flag("is_enabled"));
        var adv = On("SpireAdvisor");
        var review = On(Mod);
        bool required = Directory.Exists(installed) && !InstallCheck;
        var settingsOk = enabled && adv && (!required || review);
        report.Add(settingsOk ? Ok : Fail, settingsOk ? "SET" : "SET-OFF", settingsOk ? "模组开关" : "游戏设置中有模组未开启",
            $"模组总开关 {(enabled ? "开" : "关")} · Advisor {(adv ? "开" : "关")} · 复盘 {(review ? "开" : required ? "关" : "安装时启用")}",
            "请在游戏设置中开启模组和 SpireAdvisor。已经安装复盘时也要启用尖塔复盘。", 67);
    }

    private string CheckFiles(string folder, string group, string prefix)
    {
        var hashes = (Dictionary<string, object>)Rules[group];
        foreach (var file in hashes.Keys.Where(k => k.StartsWith(prefix, StringComparison.Ordinal)))
        {
            cancel.ThrowIfCancellationRequested();
            var path = Combine(folder, file);
            if (!File.Exists(path)) return "未找到 " + file;
            using var input = File.OpenRead(path);
            using var algorithm = SHA256.Create();
            var hex = BitConverter.ToString(algorithm.ComputeHash(input)).Replace("-", "");
            if (!string.Equals(hex, hashes.Value(file), StringComparison.OrdinalIgnoreCase))
                return file + " 与此版自检校验值不一致";
        }
        return null;
    }

    private void Package()
    {
        if (!ctx.IsPackage)
        {
            report.Add(Info, "PKG", "安装包", "独立自检或已安装目录，未提供原安装包。");
            return;
        }
        var mismatch = CheckFiles(ctx.Home, "package", "") ??
                       CheckFiles(Combine(ctx.Home, Mod), "hashes", "");
        packageOk = mismatch == null;
        report.Add(packageOk ? Ok : Fail, packageOk ? "PKG" : "PKG-FILES",
            packageOk ? "安装包关键文件完整" : "安装包文件缺失或不匹配",
            mismatch ?? "已核对安装器、复盘、分析器、重放程序和运行库。", "请先把同一版本的压缩包完整解压到新目录。", 94);
    }

    private void Review()
    {
        var installedManifest = installed == null ? null : Combine(installed, Mod + ".json");
        var hasMod = File.Exists(installedManifest) && File.Exists(Combine(installed, Mod + ".dll"));
        var ver = File.Exists(installedManifest) ? Version(Json(installedManifest).Value("version")) : "未找到";
        if (game != null)
        {
            var partial = !hasMod && Directory.Exists(installed);
            report.Add(hasMod ? Ok : partial || !ctx.IsPackage && !InstallCheck ? Fail : Info,
                hasMod ? "MOD" : partial ? "MOD-FILES" : "MOD-NONE", hasMod ? "已安装的尖塔复盘" :
                partial ? "复盘目录缺少 DLL 或清单" : "尚未发现已安装的复盘",
                $"已装 {ver} · 自检目标 {Rules.Value("target")}",
                "完全退出游戏后，解压完整安装包并双击 Install-InGame-Review.cmd。", 45);
        }
        staged = packageOk && (InstallCheck || !hasMod);
        root = staged ? Combine(ctx.Home, Mod) : hasMod ? installed : null;
        if (root == null) return;
        string problem = staged ? null : CheckFiles(root, "hashes", "bridge/") ?? CheckFiles(root, "hashes", "legacy_0143/");
        bridgeOk = problem == null;
        report.Add(bridgeOk ? Ok : Warn, bridgeOk ? "BRIDGE" : "BRIDGE-DIFF", bridgeOk ? "分析程序文件" : "分析程序与本工具版本不同或缺失",
            problem ?? (staged ? "已核对待安装文件。" : "已核对当前与旧版分析器。"),
            "请核对复盘版本，使用与安装包一起提供的自检工具。", 60);
    }
}
