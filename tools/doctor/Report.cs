using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Text;
using System.Text.RegularExpressions;
using System.Web.Script.Serialization;

namespace Doctor;

internal static class Data
{
    public const string Mod = "SpireReviewInGame";
    public static readonly string Home = AppDomain.CurrentDomain.BaseDirectory;
    public static readonly Dictionary<string, object> Rules = Parse(Resource("rules.json"));
    public static string Resource(string name)
    {
        using var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream(name);
        using var reader = new StreamReader(stream, Encoding.UTF8);
        return reader.ReadToEnd();
    }

    public static Dictionary<string, object> Parse(string json) =>
        new JavaScriptSerializer { MaxJsonLength = 4194304, RecursionLimit = 48 }
            .DeserializeObject(json) as Dictionary<string, object> ?? throw new InvalidDataException();

    public static string Read(string path, int limit = 4194304)
    {
        using var file = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete);
        if (file.Length > limit) throw new InvalidDataException();
        using var reader = new StreamReader(file, Encoding.UTF8);
        return reader.ReadToEnd().Trim();
    }

    public static Dictionary<string, object> Json(string path) => Parse(Read(path));
    public static string Value(this Dictionary<string, object> dict, string key) =>
        dict != null && dict.TryGetValue(key, out var value) && value is string text ? text : "";
    public static bool Flag(this Dictionary<string, object> dict, string key) =>
        dict != null && dict.TryGetValue(key, out var value) && value is true;

    // Only version numbers, never a manifest's free-form text or arbitrary suffix.
    public static string Version(string s) =>
        Regex.IsMatch(s ?? "", @"\Av?[0-9]{1,4}(\.[0-9]{1,5}){1,3}(-dev|\+cpu|\+cu[0-9]{2,4})?\z") ? s : "?";

    public static string Problem(Exception e) => e switch
    {
        UnauthorizedAccessException => "拒绝访问",
        FileNotFoundException or DirectoryNotFoundException => "文件不存在",
        IOException => "无法读写文件",
        InvalidDataException or ArgumentException or InvalidOperationException => "文件格式异常",
        _ => "未完成检查"
    };
}

internal enum State { Ok, Info, Skip, Warn, Fail }
internal sealed class Item
{
    public readonly State State;
    public readonly string Code, Title, Evidence, Action;
    public readonly int Priority;
    public Item(State state, string code, string title, string evidence, string action, int priority)
    {
        State = state; Code = code; Title = title; Evidence = evidence; Action = action; Priority = priority;
    }
    public string Badge => State switch
    {
        State.Fail => "异常", State.Warn => "注意", State.Skip => "未验证", State.Info => "信息", _ => "通过"
    };
}

// Shareable evidence is built from fixed descriptions, validated numbers and enums.
// No paths, environment strings, saved games, exception text or process output enter this model.
internal sealed class Report
{
    public readonly List<Item> Items = new();
    public readonly DateTime Created = DateTime.Now;
    public readonly string Id = Guid.NewGuid().ToString("N").Substring(0, 8).ToUpperInvariant();
    public string Origin = "独立运行";
    public string Symptom = "自动判断";
    public string Header => $"{Created:yyyy-MM-dd HH:mm}   ·   {Origin}   ·   {Symptom}";
    public string SystemLine => $"目标复盘 {Data.Rules.Value("target")}   /   Windows {Environment.OSVersion.Version.Build} x64   /   自检 1.0";
    public void Add(State state, string code, string title, string evidence, string action = "", int priority = 0) =>
        Items.Add(new Item(state, code, title, evidence, action, priority));
    public Item Main => Items.Where(x => x.State == State.Fail || x.State == State.Warn)
        .OrderByDescending(x => x.Priority).FirstOrDefault();
    public bool Partial => Items.Any(x => x.State == State.Skip);
    private bool AwaitGame => Partial && Items.All(x => x.State != State.Skip || x.Code == "UI-UNKNOWN");
    public string Title => Main?.Title ?? (AwaitGame ? "安装检查通过，游戏内加载待确认" :
        Partial ? "已完成可用检查，仍有项目未验证" : "本次检查未发现安装异常");
    public string Advice => Main?.Action is { Length: > 0 } action ? action :
        AwaitGame ? "从 Steam 启动游戏，在主菜单按 F4。如果没有反应，请在游戏运行时再检查。" :
        "如果问题还在，请复制诊断图片，粘贴到和作者的聊天中。";
    public IEnumerable<Item> Rows => Items.OrderByDescending(i => i == Main).ThenByDescending(i => i.State);
    public string Text()
    {
        var text = new StringBuilder();
        text.AppendLine("尖塔复盘 · 安装自检  #" + Id).AppendLine(Header).AppendLine(SystemLine)
            .AppendLine(Title).AppendLine(Advice);
        foreach (var row in Rows)
            text.AppendLine($"[{row.Badge}] {row.Code}  {row.Title}").AppendLine("  " + row.Evidence);
        return text.ToString();
    }
}

internal sealed class Context
{
    public string Local = Environment.GetEnvironmentVariable("LOCALAPPDATA") ?? Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
    public string Roaming = Environment.GetEnvironmentVariable("APPDATA") ?? Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData);
    public string Home = Data.Home;
    public string Entry = "standalone";
    public string Symptom = "自动判断";
    public string Failure = "";
    public string Diagnostics => Path.Combine(Local, "SpireReview", "diagnostics");
    public bool Installing => Entry == "manual" || Entry == "online";
    public bool IsPackage => File.Exists(Path.Combine(Home, "install.py")) ||
                             File.Exists(Path.Combine(Home, "Install-InGame-Review.cmd"));

    public static Context From(string[] args)
    {
        var ctx = new Context();
        if (args.Length >= 2 && args[0] == "--from" && new[] { "game", "manual", "online" }.Contains(args[1]))
        {
            ctx.Entry = args[1];
            ctx.Symptom = ctx.Installing ? "安装失败" : "游戏内问题";
            if (ctx.Installing && args.Length > 2) ctx.Failure = args[2];
        }
        return ctx;
    }

    public static bool Running()
    {
        var ps = Process.GetProcessesByName("SlayTheSpire2");
        foreach (var p in ps) p.Dispose();
        return ps.Length > 0;
    }
}
