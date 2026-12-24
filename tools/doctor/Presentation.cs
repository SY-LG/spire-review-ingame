using System;
using System.IO;
using System.Windows.Documents;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Imaging;

namespace Doctor;

internal static class Presentation
{
    private static Brush Color(string s) => (Brush)new BrushConverter().ConvertFromString(s);
    private static TextBlock Label(string text, double size, string color, bool strong = false) => new()
    {
        Text = text, TextWrapping = TextWrapping.Wrap, FontSize = size, Foreground = Color(color),
        FontWeight = strong ? FontWeights.SemiBold : FontWeights.Normal, LineHeight = Math.Ceiling(size * 1.5)
    };
    private static string Accent(State state) => state switch {
        State.Fail => "#A13625", State.Warn => "#925209", State.Ok => "#0D6A57", _ => "#536B79"
    };

    // The window and PNG use the same complete report, rendered independently of the
    // visible scroll region and of anything else on the player's screen.
    internal static FrameworkElement Sheet(Report report, bool export)
    {
        var content = new StackPanel();
        var shell = new Border { Background=Brushes.White, Child=content,
            CornerRadius=new CornerRadius(export ? 0 : 11), Padding=new Thickness(22,18,22,14),
            SnapsToDevicePixels=true, UseLayoutRounding=true };
        TextElement.SetFontFamily(shell, new FontFamily("Microsoft YaHei UI"));
        if (export)
        {
            var mark = Label("▲  尖塔复盘    /    安装自检", 17, "#0B685C", true);
            mark.Margin = new Thickness(0,0,0,9);
            content.Children.Add(mark);
        }
        var head = new DockPanel();
        var id = Label("#" + report.Id, 13, "#527170");
        DockPanel.SetDock(id, Dock.Right);
        head.Children.Add(id);
        head.Children.Add(Label(report.Header, 13, "#526B6B"));
        content.Children.Add(head);
        var title = Label(report.Title, 22, Accent(report.Main?.State ?? (report.Partial ? State.Info : State.Ok)), true);
        title.Margin = new Thickness(0,8,0,4);
        content.Children.Add(title);
        content.Children.Add(Label(report.Advice, 15, "#203C3C"));
        var meta = new Border {Background=Color("#EFF5F4"), CornerRadius=new CornerRadius(5),
            Margin=new Thickness(0,13,0,4), Padding=new Thickness(10,7,10,7),
            Child=Label(report.SystemLine, 13, "#355757")};
        content.Children.Add(meta);
        foreach (var item in report.Rows)
        {
            var row = new Grid { Margin = new Thickness(0,9,0,9) };
            row.ColumnDefinitions.Add(new ColumnDefinition {Width = new GridLength(66)});
            row.ColumnDefinitions.Add(new ColumnDefinition());
            var tint = Accent(item.State);
            var badge = Label(item.Badge, 13, tint, true);
            badge.TextAlignment = TextAlignment.Center;
            row.Children.Add(new Border {
                Child=badge, CornerRadius=new CornerRadius(5), Margin=new Thickness(0,1,10,0),
                VerticalAlignment=VerticalAlignment.Top, Padding=new Thickness(0,2,0,2),
                Background = Color(item.State switch {State.Fail => "#FDECE7", State.Warn => "#FFF2D9",
                    State.Ok => "#E3F5EE", _ => "#EDF2F5"})
            });
            var details = new StackPanel();
            Grid.SetColumn(details, 1);
            var caption = new DockPanel();
            var code = Label(item.Code, 12, "#577071");
            code.Margin = new Thickness(10,2,0,0);
            DockPanel.SetDock(code,Dock.Right);
            caption.Children.Add(code);
            caption.Children.Add(Label(item.Title, 15, "#1D3233", true));
            details.Children.Add(caption);
            details.Children.Add(Label(item.Evidence, 14, "#415959"));
            row.Children.Add(details);
            content.Children.Add(new Border {Child=row, BorderBrush=Color("#DEE9E6"), BorderThickness=new Thickness(0,0,0,1)});
        }
        var end = Label("仅含检查摘要和版本信息  ·  无用户名、个人路径、对局内容或原始日志", 12, "#526B6B");
        end.Margin = new Thickness(0,10,0,0);
        content.Children.Add(end);
        return shell;
    }

    internal static BitmapSource Picture(Report report)
    {
        var sheet = Sheet(report, true);
        const int width = 744;
        sheet.Measure(new Size(width, double.PositiveInfinity));
        int height = (int)Math.Ceiling(sheet.DesiredSize.Height);
        sheet.Arrange(new Rect(0,0,width,height));
        sheet.UpdateLayout();
        var image = new RenderTargetBitmap(width*2, height*2, 192,192, PixelFormats.Pbgra32);
        image.Render(sheet);
        image.Freeze();
        return image;
    }

    internal static void Save(BitmapSource image, Stream stream)
    {
        var encoder = new PngBitmapEncoder();
        encoder.Frames.Add(BitmapFrame.Create(image));
        encoder.Save(stream);
    }

    internal static DataObject ClipboardImage(Report report)
    {
        var bitmap = Picture(report);
        var data = new DataObject();
        data.SetImage(bitmap);
        var png = new MemoryStream();
        Save(bitmap, png);
        png.Position = 0;
        data.SetData("PNG", png);
        return data;
    }
}
