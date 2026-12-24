using System;
using System.IO;
using System.Linq;
using System.Threading;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using static System.IO.Path;

namespace Doctor;

internal sealed partial class Scan
{
    internal Report Output => report;
    internal void FakeInstall(string dir)
    {
        Locate(new[] {dir}, dir);
        Advisor();
        Settings();
        History();
        Session();
    }
}

internal static class Tests
{
    private static int count;
    private static void Assert(bool condition, string test)
    {
        if (!condition) throw new Exception(test);
        Console.WriteLine("PASS " + test);
        count++;
    }

    [STAThread]
    public static void Main(string[] args)
    {
        string temp = Directory.CreateDirectory(Combine(GetTempPath(), "sr-test-" + Guid.NewGuid().ToString("N"))).FullName;
        try { Run(temp, args[0]); }
        finally { Directory.Delete(temp, true); }
        Console.WriteLine($"{count} diagnostic checks passed.");
    }

    private static void Run(string tmp, string output)
    {
        var ctx = new Context { Local=tmp, Roaming=tmp, Home=tmp, Entry="manual", Failure="trace", Symptom="安装失败" };
        var test = new Func<Scan>(() => new Scan(ctx, CancellationToken.None, (_,_)=>{}));
        void FileAt(string path, string data="")
        {
            Directory.CreateDirectory(GetDirectoryName(path));
            File.WriteAllText(path, data);
        }
        var scan = test();
        scan.Locate(Array.Empty<string>(), null);
        Assert(scan.Output.Main.Code=="GAME-MISSING", "missing game");
        scan=test(); scan.Locate(new[]{"a","b"}, null);
        Assert(scan.Output.Main.Code=="GAME-MULTIPLE", "two games, no automatic choice");
        string game=Combine(tmp, "UnsharedUsername", "游戏目录");
        FileAt(Combine(game,"release_info.json"), "{\"version\":\"v0.115.0\"}");
        FileAt(Combine(game,"SlayTheSpire2.exe"));
        FileAt(Combine(game,"data_sts2_windows_x86_64","sts2.dll"));
        var trace=Combine(ctx.Diagnostics,"install.txt");
        FileAt(trace, "advisor|failed|D:\\UnsharedUsername\\bad|manual|v0.15.0-dev");
        Report Inspect() { var job=test(); job.FakeInstall(game); return job.Output; }
        var data=Inspect();
        Assert(data.Items.Any(x=>x.Code=="ADV-MISSING"), "missing Advisor separated from missing game");
        Assert(data.Items.Any(x=>x.Code=="SET-NONE"), "missing settings");
        var installation=Combine(game,"mods","SpireAdvisor");
        string settings=Combine(tmp,"SlayTheSpire2","steam","76561112345678901","settings.save");
        FileAt(settings,"{\"mod_settings\":{\"mods_enabled\":true,\"mod_list\":[{\"id\":\"SpireAdvisor\",\"is_enabled\":true}]}}");
        string nested=Combine(installation,"mod","SpireAdvisor");
        FileAt(Combine(nested,"SpireAdvisor.json"),"{\"id\":\"SpireAdvisor\",\"version\":\"1.9.0\"}");
        foreach(string f in new[]{"SpireAdvisor.dll","server/infer.py","vocab/vocab.json","vocab/catalog.json","vocab/fair-localization-eng.json"})
            FileAt(Combine(nested, f));
        var example=Inspect();
        Assert(example.Main.Code=="ADV-NESTED", "nested mod and confirmed game");
        Assert(example.Items.Any(x=>x.Code=="SET" && x.State==State.Ok), "first install doesn't require review to be enabled");
        Assert(example.Items.Any(x=>x.Code=="INST-ADVISOR"),"installer stage");
        Assert(!example.Text().Contains("UnsharedUsername") && !example.Text().Contains("76561112345678901")
            && !example.Text().Contains(tmp) && !example.Text().Contains("D:\\"), "no paths, account ids or unfiltered exceptions");
        FileAt(Combine(installation,"SpireAdvisor.dll"));
        Assert(Inspect().Main.Code=="ADV-CONFLICT", "mixed folders");
        File.Delete(Combine(installation,"SpireAdvisor.dll"));
        File.Delete(Combine(nested,"vocab","vocab.json"));
        Assert(Inspect().Main.Code=="ADV-FILES", "partial nested files do not imply confirmed layout");
        FileAt(Combine(tmp,"SlayTheSpire2","steam","2345","settings.save"),"{}");
        Assert(Inspect().Items.Any(x=>x.Code=="SET-MULTIPLE"),"ambiguous Steam accounts");
        FileAt(trace,"checksum|failed||online|v0.15.0");
        Assert(Inspect().Main.Code=="INST-CHECKSUM","checksum failure prioritized");
        File.SetLastWriteTimeUtc(trace,DateTime.UtcNow.AddDays(-9));
        Assert(Inspect().Items.All(x=>x.Code!="INST-CHECKSUM"),"expired attempt ignored");
        Assert(Data.Version(@"C:\private\path")=="?" && Data.Version("76561112345678901")=="?" &&
            Data.Version("3.11.5")=="3.11.5", "version allowlist");
        Assert(!PythonEnv.Trusted(@"\\host\share\python.exe") && !PythonEnv.Trusted(@"C:\Windows\System32\cmd.exe"),
            "shell and network targets refused");
        Assert(!PythonEnv.Trusted(Combine(tmp,"python.exe")), "missing Python not executed");
        var stop=new CancellationTokenSource();
        stop.Cancel();
        var partial = new Scan(ctx, stop.Token, (_,_)=>{}).Run();
        Assert(partial.Main.Code=="PARTIAL","cancel returns usable report");
        Assert(!new Report().Partial && example.Partial,"unverified stages visible");
        var empty = new Scan(new Context {Symptom="列表没有对局"},CancellationToken.None,(_,_)=>{});
        empty.AddList(0,0,"1 秒");
        Assert(empty.Output.Main.Code=="LIST-EMPTY","empty result is not a listing crash");
        var filtered = new Scan(new Context {Symptom="列表没有对局"},CancellationToken.None,(_,_)=>{});
        filtered.AddList(8,3,"1 秒");
        Assert(filtered.Output.Main.Code=="LIST-FILTER" && filtered.Output.Advice.Contains("清空筛选"),"suggest clearing filters only after a nonempty result");
        var app = new Application();
        var desktop = new App(ctx);
        desktop.Display(example);
        var panel = (FrameworkElement)desktop.Window.Content;
        var size = new Size(755,580);
        panel.Measure(size);
        panel.Arrange(new Rect(size));
        panel.UpdateLayout();
        var copy=(Button)desktop.Window.FindName("Copy");
        Assert(copy.IsEnabled && copy.ActualHeight>30 && copy.ActualWidth>90,"photo button fits small windows");
        var screenshot = new RenderTargetBitmap(755,580,96,96,PixelFormats.Pbgra32);
        screenshot.Render(panel);
        using(var file=File.Create(Combine(output,"demo-window.png"))) Presentation.Save(screenshot,file);
        var image = Presentation.ClipboardImage(example);
        Assert(image.ContainsImage() && image.GetDataPresent("PNG"),"bitmap and PNG clipboard payload");
        var stream=(MemoryStream)image.GetData("PNG");
        using (var file=File.Create(Combine(output,"demo-report.png"))) stream.WriteTo(file);
        var png = new PngBitmapDecoder(new MemoryStream(stream.ToArray()),BitmapCreateOptions.None,BitmapCacheOption.OnLoad);
        Assert(png.Frames[0].PixelWidth==1488 && png.Frames[0].PixelHeight>800, "valid full-size PNG");
        for (int i=0;i<15;++i) example.Add(State.Info,"LONG","换行检查",new string('测',104));
        Assert(Presentation.Picture(example).PixelHeight>png.Frames[0].PixelHeight+1500,"scrolling does not truncate long reports");
        desktop.Window.Close();
        app.Shutdown();
    }
}
