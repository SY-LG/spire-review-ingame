using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;
using Microsoft.Win32;

namespace Doctor;

internal sealed class Probe
{
    private readonly Dictionary<string, string> tokens = new();
    public string Get(string name) => tokens.TryGetValue(name, out var value) ? value : "";
    public int Number(string key) => int.TryParse(Get(key), out var i) && i >= 0 ? i : -1;
    public int Exit = -1;
    public int Millis;
    public string Result = "start";
    public bool Success => Result == "ok" && Exit == 0;
    public string Duration => $"{Millis / 1000.0:0.0} 秒";
    public static string Reason(string token) => token switch
    {
        "ok" => "通过", "missing" => "缺少", "dependency" => "缺少间接依赖", "denied" => "拒绝访问",
        "native" => "DLL 加载失败", "timeout" => "超时", "closed" => "连接中断", "io" => "读写失败",
        "different" => "与本版不符", "memory" => "内存不足", "format" => "结果格式异常",
        "start" => "无法启动", "exit" => "提前退出", "error" => "执行失败", _ => "未返回"
    };
    public string Failure => Reason(Result) + (Exit == -1 ? "" : $"，退出码 {Exit}") + "，" + Duration;

    public static Probe Run(string exe, object config, int seconds, CancellationToken token)
    {
        var result = new Probe();
        var watch = Stopwatch.StartNew();
        try
        {
            token.ThrowIfCancellationRequested();
            var start = new ProcessStartInfo(exe, "-B -u -X utf8 -")
            {
                WorkingDirectory = Environment.SystemDirectory, UseShellExecute = false,
                CreateNoWindow = true, RedirectStandardInput = true, RedirectStandardOutput = true,
                RedirectStandardError = true, StandardOutputEncoding = Encoding.UTF8
            };
            start.EnvironmentVariables["SPIRE_REVIEW_PROBE"] = new JavaScriptSerializer().Serialize(config);
            start.EnvironmentVariables["PYTHONSAFEPATH"] = "1";
            start.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            using var p = new Process {StartInfo = start};
            p.Start();
            try
            {
                var stdout = p.StandardOutput.ReadToEndAsync();
                _ = p.StandardError.BaseStream.CopyToAsync(Stream.Null);
                var script = Encoding.UTF8.GetBytes(Data.Resource("probe.py"));
                var input = p.StandardInput.BaseStream.WriteAsync(script, 0, script.Length);
                bool sent = false;
                while (!p.WaitForExit(80))
                {
                    token.ThrowIfCancellationRequested();
                    if (!sent && input.IsCompleted) { p.StandardInput.Close(); sent = true; }
                    if (watch.Elapsed.TotalSeconds > seconds)
                    {
                        result.Result = "timeout";
                        break;
                    }
                }
                if (result.Result == "timeout") p.Kill();
                else result.Exit = p.ExitCode;
                if (stdout.Wait(1200))
                    foreach (var line in stdout.Result.Split('\n'))
                    {
                        var match = Regex.Match(line.TrimEnd('\r'), @"^@sr ([a-zA-Z]+)=([-+.a-zA-Z0-9]{1,32})$");
                        if (match.Success) result.tokens[match.Groups[1].Value] = match.Groups[2].Value;
                    }
                if (result.Result != "timeout")
                    result.Result = result.Get("result") == "" ? "exit" : result.Get("result");
            }
            finally
            {
                if (!p.HasExited) { p.Kill(); p.WaitForExit(1500); }
            }
        }
        catch (OperationCanceledException) { throw; }
        catch (Exception) { result.Result = "start"; }
        result.Millis = (int)watch.ElapsedMilliseconds;
        return result;
    }
}

internal sealed class PythonEnv
{
    public readonly string File;
    public readonly List<string> Sources = new();
    public Probe Test;
    public PythonEnv(string file) { File = file; }
    public bool Windowed => Trusted(Path.Combine(Path.GetDirectoryName(File), "pythonw.exe"), "pythonw.exe");
    public bool CanInfer => Test != null && Test.Success && Version.TryParse(Data.Version(Test.Get("version")), out var v)
        && v >= new Version(Data.Rules.Value("python")) && Test.Number("bits") == 64
        && Package("numpy") && Package("torch");
    public bool Usable => CanInfer && Windowed;
    private bool Package(string key) => Data.Version(Test.Get(key)) != "?";
    private string Describe(string key) => key + " " + (Package(key) ? Data.Version(Test.Get(key)) : Probe.Reason(Test.Get(key)));
    public string Info => $"{string.Join("/", Sources)} · Python {Data.Version(Test.Get("version"))} " +
        (Test.Number("bits") is 32 or 64 ? $"{Test.Number("bits")} 位" : "") +
        $" · {Describe("numpy")} · {Describe("torch")} · pythonw {(Windowed ? "存在" : "不可用")}" +
        (Test.Success ? "" : " · " + Test.Failure);

    // Do not run an arbitrary command from a config file, a UNC path, Store alias or shell.
    public static bool Trusted(string path, string expected = "python.exe")
    {
        try
        {
            if (string.IsNullOrWhiteSpace(path) || !Regex.IsMatch(path, @"^[A-Za-z]:[\\/]") ||
                !Path.GetFileName(path).Equals(expected, StringComparison.OrdinalIgnoreCase) ||
                path.IndexOf(@"\Microsoft\WindowsApps\", StringComparison.OrdinalIgnoreCase) >= 0 ||
                new DriveInfo(Path.GetPathRoot(path)).DriveType != DriveType.Fixed || !System.IO.File.Exists(path)) return false;
            var info = FileVersionInfo.GetVersionInfo(path);
            return info.CompanyName == "Python Software Foundation" &&
                (string.Equals(info.OriginalFilename, expected, StringComparison.OrdinalIgnoreCase) ||
                 info.OriginalFilename == "venvlauncher.exe" || info.OriginalFilename == "venvwlauncher.exe");
        }
        catch { return false; }
    }

    public static string OnPath()
    {
        foreach (var d in (Environment.GetEnvironmentVariable("PATH") ?? "").Split(';'))
        {
            try
            {
                var p = Path.Combine(d.Trim('"'), "python.exe");
                if (System.IO.File.Exists(p) && Path.IsPathRooted(p)) return p;
            }
            catch (ArgumentException) { }
        }
        return "";
    }

    public static string Launcher311()
    {
        var exe = new[] {Environment.GetFolderPath(Environment.SpecialFolder.Windows),
                         Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), @"Programs\Python\Launcher")}
            .Select(d => Path.Combine(d, "py.exe")).FirstOrDefault(p => Trusted(p, "py.exe"));
        if (exe == null) return "";
        try
        {
            var psi = new ProcessStartInfo(exe, "-3.11 -I -S -X utf8 -c \"import sys;print(sys.executable)\"") {
                UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true,
                RedirectStandardError = true, StandardOutputEncoding = Encoding.UTF8, WorkingDirectory = Environment.SystemDirectory };
            using var proc = Process.Start(psi);
            var text = proc.StandardOutput.ReadToEndAsync();
            if (!proc.WaitForExit(4000)) { proc.Kill(); return ""; }
            return proc.ExitCode == 0 && text.Wait(1000) ? text.Result.Trim() : "";
        }
        catch { return ""; }
    }

    public static IEnumerable<string> Registered()
    {
        foreach (var hive in new[] { Registry.CurrentUser, Registry.LocalMachine })
        {
            using var key = hive.OpenSubKey(@"Software\Python\PythonCore");
            if (key == null) continue;
            foreach (var name in key.GetSubKeyNames().OrderByDescending(s => s))
            {
                using var sub = key.OpenSubKey(name + @"\InstallPath");
                if (sub?.GetValue("ExecutablePath") is string path) yield return path;
            }
        }
    }
}
