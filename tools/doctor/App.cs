using System;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Markup;
using Microsoft.Win32;

namespace Doctor;

internal sealed class App
{
    private readonly Context ctx;
    private CancellationTokenSource stop;
    private Report report;
    internal readonly Window Window;
    private T Get<T>(string name) where T : FrameworkElement => (T)Window.FindName(name);
    private Button Button(string name) => Get<Button>(name);
    private void Notice(string s) => Get<TextBlock>("Notice").Text = s;
    private readonly ComboBox symptom;
    private static readonly string[] Symptoms = {"自动判断", "安装失败", "按 F4 没反应", "列表没有对局", "分析或重放失败", "游戏内问题"};

    internal App(Context context)
    {
        ctx = context;
        Window = (Window)XamlReader.Parse(Data.Resource("Window.xaml"));
        Window.Height = Math.Min(Window.Height, SystemParameters.WorkArea.Height - 28);
        symptom = Get<ComboBox>("Symptom");
        symptom.ItemsSource = Symptoms;
        symptom.SelectedItem = ctx.Symptom;
        symptom.SelectionChanged += (_, _) =>
        {
            ctx.Symptom = (string)symptom.SelectedItem;
            if (report != null) Start();
        };
        Window.Loaded += (_, _) => Start();
        Window.Closed += (_, _) => stop?.Cancel();
        Button("Again").Click += (_, _) => {
            if (stop == null) Start();
            else { stop.Cancel(); Button("Again").IsEnabled = false; }
        };
        Button("Copy").Click += (_, _) => Copy(true);
        Button("Text").Click += (_, _) => Copy(false);
        Button("Save").Click += (_, _) => SavePicture();
    }

    private async void Start()
    {
        if (stop != null) return;
        stop = new CancellationTokenSource();
        report = null;
        symptom.IsEnabled = false;
        Get<StackPanel>("Share").IsEnabled = false;
        Get<ScrollViewer>("Results").Visibility = Visibility.Collapsed;
        Get<Border>("Busy").Visibility = Visibility.Visible;
        Button("Again").Content = "停止检查";
        Notice("只在这台电脑上检查，不上传文件，不修改游戏设置和存档。");
        var updates = new Progress<(int n,string text)>(s =>
        {
            Get<TextBlock>("Step").Text = s.text;
            Get<ProgressBar>("Progress").Value = s.n;
        });
        IProgress<(int,string)> output = updates;
        try
        {
            var scan = new Scan(ctx, stop.Token, (i,s) => output.Report((i,s)));
            report = await Task.Run(scan.Run);
        }
        catch
        {
            report = new Report();
            report.Add(State.Fail, "CHECK", "自检意外中止", "无法完成检查。", "请把本图发给作者。");
        }
        finally { stop.Dispose(); stop = null; }
        Display(report);
    }

    internal void Display(Report value)
    {
        report = value;
        var results = Get<ScrollViewer>("Results");
        results.Content = Presentation.Sheet(value, false);
        results.ScrollToTop();
        Get<Border>("Busy").Visibility = Visibility.Collapsed;
        results.Visibility = Visibility.Visible;
        Get<StackPanel>("Share").IsEnabled = true;
        symptom.IsEnabled = true;
        Button("Again").Content = "重新检查";
        Button("Again").IsEnabled = true;
        Notice("点击「复制诊断图片」，到微信或 QQ 按 Ctrl + V 粘贴给作者。图片会自动包含全部结果。");
    }

    private void Copy(bool image)
    {
        try
        {
            if (image) Clipboard.SetDataObject(Presentation.ClipboardImage(report), true);
            else Clipboard.SetText(report.Text());
            Notice((image ? "图片" : "文字") + "已复制。回到微信或 QQ 聊天框，按 Ctrl + V 粘贴，再点发送。");
        }
        catch { Notice("暂时无法复制，请点「保存图片」后把图片发给作者。"); }
    }

    private void SavePicture()
    {
        var dialog = new SaveFileDialog { FileName="尖塔复盘自检-" + report.Id + ".png",
            Filter="PNG 诊断图片|*.png", DefaultExt=".png", Title="保存诊断图片", OverwritePrompt=true };
        if (dialog.ShowDialog(Window) != true) return;
        try
        {
            var image = Presentation.Picture(report);
            using (var stream = dialog.OpenFile()) Presentation.Save(image, stream);
            Notice("已保存。请把选中的诊断图片发给作者。");
            try { Process.Start("explorer.exe", "/select,\"" + dialog.FileName + "\"")?.Dispose(); }
            catch { Notice("图片已保存到所选位置。"); }
        }
        catch { Notice("保存失败，请换到可写入的文件夹，或点「复制文字」。"); }
    }

    [STAThread]
    public static int Main(string[] args)
    {
        try
        {
            var ctx = Context.From(args);
            if (args.Length == 2 && args[0] == "--export")
            {
                var dir = Directory.CreateDirectory(args[1]);
                var result = new Scan(ctx, CancellationToken.None, (_,_)=>{}).Run();
                var file = Path.Combine(dir.FullName, "SpireReview-" + result.Id);
                using (var stream = new FileStream(file + ".png", FileMode.CreateNew))
                    Presentation.Save(Presentation.Picture(result), stream);
                File.WriteAllText(file + ".txt", result.Text(), new UTF8Encoding(true));
                return 0;
            }
            var app = new Application();
            return app.Run(new App(ctx).Window);
        }
        catch
        {
            if (!args.Contains("--export"))
                MessageBox.Show("自检程序无法启动。请重新下载完整的自检工具。", "尖塔复盘");
            return 1;
        }
    }
}
