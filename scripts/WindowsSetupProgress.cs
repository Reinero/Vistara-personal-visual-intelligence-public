using System;
using System.ComponentModel;
using System.Drawing;
using System.IO;
using System.Windows.Forms;

internal sealed class SetupProgress : Form
{
    private readonly Func<WindowsInstallState, bool, Action<string, string>, WindowsInstallState> install;
    private readonly TextBox location = new TextBox();
    private readonly Button browse = new Button();
    private WindowsInstallState chosen;
    private readonly Label stage = new Label();
    private readonly TextBox detail = new TextBox();
    private readonly ProgressBar bar = new ProgressBar();
    private readonly Button primary = new Button();
    private readonly Button close = new Button();
    private readonly Timer timer = new Timer();
    private WindowsInstallState installed;
    private string download;
    private bool busy;
    internal int ExitCode { get; private set; }

    internal SetupProgress(Func<WindowsInstallState, bool, Action<string, string>, WindowsInstallState> install,
                           WindowsInstallState initial)
    {
        this.install = install;
        chosen = initial;
        Text = "Vistara-pvi 安装";
        StartPosition = FormStartPosition.CenterScreen;
        ClientSize = new Size(565, 327);
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false;
        Font = SystemFonts.MessageBoxFont;
        var icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
        if (icon != null) Icon = icon;

        stage.SetBounds(22, 18, 514, 24);
        stage.Text = "程序安装目录";
        stage.AutoEllipsis = true;
        location.SetBounds(22, 45, 405, 27);
        location.ReadOnly = true;
        location.Text = chosen.Root;
        browse.SetBounds(434, 44, 109, 28);
        browse.Text = "选择目录…";
        browse.Enabled = chosen.Read()[0] == "";
        browse.Click += (_, __) => ChooseDirectory();
        bar.SetBounds(22, 85, 521, 10);
        bar.Style = ProgressBarStyle.Continuous;
        detail.SetBounds(22, 110, 521, 148);
        detail.Multiline = true;
        detail.ReadOnly = true;
        detail.ScrollBars = ScrollBars.Vertical;
        detail.Text = LocationDescription();
        primary.SetBounds(344, 270, 106, 32);
        close.SetBounds(459, 270, 84, 32);
        primary.Text = "安装";
        close.Text = "关闭";
        Controls.AddRange(new Control[] { stage, location, browse, bar, detail, primary, close });
        close.Click += (_, __) => Close();
        primary.Click += (_, __) => {
            if (installed == null) StartInstall();
            else
            {
                try { installed.Launch(false); Close(); }
                catch (Exception error) { detail.Text = "应用已安装。打开失败：" + error.Message; }
            }
        };
        FormClosing += (_, e) => { if (busy) e.Cancel = true; };
        timer.Interval = 350;
        timer.Tick += (_, __) => RefreshDownload();
    }

    private void ChooseDirectory()
    {
        using (var dialog = new FolderBrowserDialog {
            Description = "请选择程序安装文件夹。已有内容的目录可新建子文件夹。",
            ShowNewFolderButton = true
        })
        {
            var parent = Path.GetDirectoryName(chosen.Root);
            if (Directory.Exists(parent)) dialog.SelectedPath = parent;
            if (dialog.ShowDialog(this) != DialogResult.OK) return;
            try
            {
                var parentOrEmpty = dialog.SelectedPath;
                var directory = Directory.GetFileSystemEntries(parentOrEmpty).Length == 0
                    ? parentOrEmpty : Path.Combine(parentOrEmpty, WindowsInstallState.Product);
                var selected = new WindowsInstallState(directory);
                selected.ValidateNewDirectory();
                chosen = selected;
                location.Text = chosen.Root;
                detail.Text = LocationDescription();
            }
            catch (Exception error)
            {
                detail.Text = error.Message;
            }
        }
    }

    private string LocationDescription()
    {
        return "新建图库的数据库、缩略图、预览缓存和扫描结果默认放在：\r\n" +
            Path.Combine(chosen.Root, "library-data") +
            "\r\n已配置图库仍使用原位置。原图保留在用户登记的目录。";
    }

    private void StartInstall()
    {
        busy = true;
        primary.Enabled = close.Enabled = browse.Enabled = false;
        primary.Text = "正在安装";
        bar.Style = ProgressBarStyle.Marquee;
        download = null;
        detail.Text = "";
        timer.Start();
        var worker = new BackgroundWorker();
        worker.DoWork += (_, e) => {
            e.Result = install(chosen, false, (message, path) => BeginInvoke(new Action(() => {
                stage.Text = message;
                download = path;
                detail.Text = path == null ? "正在处理，请稍候。" : "等待下载响应…";
            })));
        };
        worker.RunWorkerCompleted += (_, e) => {
            busy = false;
            timer.Stop();
            bar.Style = ProgressBarStyle.Continuous;
            bar.Value = e.Error == null ? 100 : 0;
            ExitCode = e.Error == null ? 0 : 1;
            installed = e.Error == null ? (WindowsInstallState)e.Result : null;
            stage.Text = installed == null ? "安装未完成" : "安装完成";
            detail.Text = installed == null ? e.Error.Message : "可以打开 Vistara-pvi。开始菜单也提供 Web 入口。安装目录中可双击 Uninstall-PVI.exe 卸载。";
            primary.Text = installed == null ? "重试安装" : "打开应用";
            primary.Enabled = close.Enabled = true;
            primary.Focus();
            worker.Dispose();
        };
        worker.RunWorkerAsync();
    }

    private void RefreshDownload()
    {
        if (download == null) return;
        try
        {
            var file = new FileInfo(download);
            if (file.Exists)
                detail.Text = String.Format("已下载 {0:N2} MiB（正在下载当前文件）", file.Length / 1048576.0);
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
    }

    protected override void Dispose(bool disposing)
    {
        if (disposing) timer.Dispose();
        base.Dispose(disposing);
    }
}
