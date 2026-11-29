using System;
using System.ComponentModel;
using System.Drawing;
using System.IO;
using System.Windows.Forms;

internal sealed class SetupProgress : Form
{
    private readonly Func<bool, Action<string, string>, WindowsInstallState> install;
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

    internal SetupProgress(Func<bool, Action<string, string>, WindowsInstallState> install)
    {
        this.install = install;
        Text = "Vistara-pvi 安装";
        StartPosition = FormStartPosition.CenterScreen;
        ClientSize = new Size(565, 282);
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false;
        Font = SystemFonts.MessageBoxFont;
        var icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
        if (icon != null) Icon = icon;

        stage.SetBounds(22, 18, 514, 24);
        stage.Text = "准备安装";
        stage.AutoEllipsis = true;
        bar.SetBounds(22, 52, 521, 10);
        bar.Style = ProgressBarStyle.Marquee;
        detail.SetBounds(22, 75, 521, 145);
        detail.Multiline = true;
        detail.ReadOnly = true;
        detail.ScrollBars = ScrollBars.Vertical;
        detail.Text = "安装期间可查看依赖准备和下载进度。";
        primary.SetBounds(344, 233, 106, 30);
        close.SetBounds(459, 233, 84, 30);
        close.Text = "关闭";
        Controls.AddRange(new Control[] { stage, bar, detail, primary, close });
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
        Shown += (_, __) => StartInstall();
    }

    private void StartInstall()
    {
        busy = true;
        primary.Enabled = close.Enabled = false;
        primary.Text = "正在安装";
        bar.Style = ProgressBarStyle.Marquee;
        download = null;
        detail.Text = "";
        timer.Start();
        var worker = new BackgroundWorker();
        worker.DoWork += (_, e) => {
            e.Result = install(false, (message, path) => BeginInvoke(new Action(() => {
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
            detail.Text = installed == null ? e.Error.Message : "可以打开 Vistara-pvi。开始菜单也提供 Web 入口。";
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
