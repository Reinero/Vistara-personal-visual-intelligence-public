using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Windows.Forms;

internal sealed class SetupProgress : Form
{
    private readonly Func<WindowsInstallState, bool, Action<string, string>, WindowsInstallState> install;
    private WindowsInstallState chosen;
    private readonly TextBox location = new TextBox();
    private readonly Label stage = new Label();
    private readonly TextBox detail = new TextBox();
    private readonly ProgressBar bar = new ProgressBar();
    private readonly Button browse = new Button();
    private readonly Button primary = new Button();
    private readonly Button skip = new Button();
    private readonly Button close = new Button();
    private readonly Button check = new Button();
    private readonly CheckBox pixai = new CheckBox();
    private readonly CheckBox enable = new CheckBox();
    private readonly CheckBox advanced = new CheckBox();
    private readonly ComboBox mode = new ComboBox();
    private readonly ComboBox gpu = new ComboBox();
    private readonly Timer timer = new Timer();
    private readonly List<string> devices = new List<string>();
    private string hardware = "";
    private string technical = "";
    private string download;
    private bool busy, baseReady, ready, componentFailed, newInstall;
    private volatile bool cancelled;
    private bool pixaiReady;
    private volatile bool canCancel;
    private string cancelPath;
    private readonly object childLock = new object();
    internal int ExitCode { get; private set; }

    [StructLayout(LayoutKind.Sequential)]
    private struct MemoryStatus
    {
        public uint Size, Load;
        public ulong Total, Available, TotalPage, AvailablePage, TotalVirtual, AvailableVirtual, Extended;
    }

    [DllImport("kernel32.dll")]
    private static extern bool GlobalMemoryStatusEx(ref MemoryStatus status);

    internal SetupProgress(Func<WindowsInstallState, bool, Action<string, string>, WindowsInstallState> install,
                           WindowsInstallState initial)
    {
        this.install = install;
        chosen = initial;
        newInstall = install != null && chosen.Read()[0] == "";
        Text = install == null ? "Vistara-pvi · AI 组件" : "Vistara-pvi 安装";
        StartPosition = FormStartPosition.CenterScreen;
        ClientSize = new Size(650, 466);
        AutoScaleMode = AutoScaleMode.Font;
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false;
        Font = SystemFonts.MessageBoxFont;
        var icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
        if (icon != null) Icon = icon;

        stage.SetBounds(24, 16, 600, 24);
        stage.AutoEllipsis = true;
        location.SetBounds(24, 49, 483, 27);
        location.ReadOnly = true;
        location.Text = chosen.Root;
        browse.SetBounds(515, 48, 110, 28);
        browse.Text = "选择目录…";
        browse.Enabled = newInstall;
        browse.Click += (_, __) => ChooseDirectory();
        pixai.SetBounds(24, 88, 601, 28);
        enable.SetBounds(24, 119, 601, 25);
        enable.Text = "为新建的默认空图库启用 PixAI";
        enable.Checked = newInstall;
        enable.Visible = newInstall;

        mode.DropDownStyle = gpu.DropDownStyle = ComboBoxStyle.DropDownList;
        mode.SetBounds(24, 154, 341, 27);
        mode.Items.AddRange(new object[] {
            "自动选择 · 优先使用显卡", "仅 NVIDIA GPU · 不切换到 CPU", "仅 CPU · 预测较慢"
        });
        mode.SelectedIndex = 0;
        check.SetBounds(379, 152, 119, 28);
        check.Text = "检查设备";
        advanced.SetBounds(512, 153, 113, 28);
        advanced.Text = "技术详情";
        gpu.SetBounds(24, 187, 601, 27);
        bar.SetBounds(24, 227, 601, 10);
        detail.SetBounds(24, 249, 601, 147);
        detail.Multiline = detail.ReadOnly = true;
        detail.ScrollBars = ScrollBars.Vertical;
        skip.SetBounds(275, 414, 112, 31);
        skip.Text = "跳过 PixAI";
        skip.Visible = false;
        primary.SetBounds(396, 414, 117, 31);
        close.SetBounds(522, 414, 103, 31);
        close.Text = "关闭";
        Controls.AddRange(new Control[] { stage, location, browse, pixai, enable, mode, check,
            advanced, gpu, bar, detail, skip, primary, close });

        string modelFolder = Path.Combine(Environment.GetEnvironmentVariable("LOCALAPPDATA"),
            @"PVI-models\pixai\pillow13-cu128");
        bool found = File.Exists(Path.Combine(modelFolder, "ready.json"));
        pixai.Text = found
            ? "检查或重选 PixAI 设备（已有安装记录，默认保留）"
            : "安装 PixAI · 增强识别，提供第二个标签来源（可选）";
        pixai.Checked = install == null;
        pixai.CheckedChanged += (_, __) => {
            if (pixai.Checked && hardware == "") Detect();
            else Describe();
        };
        advanced.CheckedChanged += (_, __) => Describe();
        mode.SelectedIndexChanged += (_, __) => Describe();
        check.Click += (_, __) => Detect();
        skip.Click += (_, __) => StartInstall(false);
        primary.Click += (_, __) => {
            if (!ready) StartInstall(pixai.Checked);
            else
            {
                try { chosen.Launch(false); Close(); }
                catch (Exception error) { detail.Text = "应用已安装。打开失败：" + error.Message; }
            }
        };
        close.Click += (_, __) => { if (busy) CancelComponent(); else Close(); };
        FormClosing += (_, e) => {
            if (busy) { e.Cancel = true; CancelComponent(); }
            else if (newInstall && baseReady && !ready)
            {
                e.Cancel = true;
                StartInstall(false);
            }
        };
        timer.Interval = 350;
        timer.Tick += (_, __) => RefreshProgress();
        if (pixai.Checked) Shown += (_, __) => Detect();
        Describe();
    }

    private void ChooseDirectory()
    {
        using (var dialog = new FolderBrowserDialog {
            Description = "请选择程序安装文件夹。已有内容的目录可新建子文件夹。", ShowNewFolderButton = true
        })
        {
            var parent = Path.GetDirectoryName(chosen.Root);
            if (Directory.Exists(parent)) dialog.SelectedPath = parent;
            if (dialog.ShowDialog(this) != DialogResult.OK) return;
            try
            {
                var path = dialog.SelectedPath;
                var selected = new WindowsInstallState(Directory.GetFileSystemEntries(path).Length == 0
                    ? path : Path.Combine(path, WindowsInstallState.Product));
                selected.ValidateNewDirectory();
                chosen = selected;
                location.Text = chosen.Root;
                Describe();
            }
            catch (Exception error) { detail.Text = error.Message; }
        }
    }

    private void Describe()
    {
        if (busy || ready) return;
        mode.Enabled = check.Enabled = advanced.Enabled = pixai.Checked;
        enable.Enabled = pixai.Checked;
        gpu.Visible = pixai.Checked && mode.SelectedIndex == 1 && devices.Count > 1;
        stage.Text = componentFailed ? "PixAI 准备未完成，可重试或跳过"
            : install == null ? "添加或检查 PixAI"
            : newInstall ? "选择安装位置与 AI 功能" : "更新程序与 AI 功能";
        primary.Text = componentFailed ? "重试" : install == null ? "准备组件" : newInstall ? "开始安装" : "开始更新";
        primary.Enabled = install != null || pixai.Checked;
        skip.Visible = componentFailed;
        detail.Text = (install != null
            ? "包含 WD 基础插画标签识别、人物检测与相似角色聚类。已有组件及图库配置会保留。\r\n" : "") +
            (pixai.Checked
            ? "首次准备 PixAI 需联网，运行包约 3.5 GB、模型约 1.95 GB。建议预留 20 GiB 磁盘和 8 GiB 可用内存。\r\n"
                + "设备检查用于推荐执行方式。安装后才会实际加载模型并验证预测。\r\n"
                + hardware + (advanced.Checked ? "\r\n" + technical : "")
            : "PixAI 可稍后从开始菜单「Vistara-pvi AI 组件」添加。");
    }

    private async void Detect()
    {
        check.Enabled = false;
        detail.Text = "正在检查显卡、可用内存和模型目录所在磁盘…";
        var result = await System.Threading.Tasks.Task.Run(() => InspectHardware());
        if (IsDisposed || busy || ready) return;
        hardware = result.Item1;
        technical = result.Item2;
        devices.Clear();
        gpu.Items.Clear();
        gpu.Items.Add("自动选择符合条件的显卡");
        foreach (var pair in result.Item3)
        {
            devices.Add(pair.Key);
            gpu.Items.Add(pair.Value);
        }
        gpu.SelectedIndex = 0;
        Describe();
    }

    private static Tuple<string, string, Dictionary<string, string>> InspectHardware()
    {
        var report = new StringBuilder();
        var diagnostics = new StringBuilder("GPU 需要兼容的 CUDA 算子和原生 BF16。CPU 使用 FP32。\r\n");
        var memory = new MemoryStatus { Size = (uint)Marshal.SizeOf(typeof(MemoryStatus)) };
        if (GlobalMemoryStatusEx(ref memory))
        {
            var available = memory.Available / 1073741824.0;
            report.AppendFormat("可用内存 {0:N1} GiB（{1}）。", available, available >= 8 ? "满足建议" : "请先释放内存");
        }
        try
        {
            var path = Environment.GetEnvironmentVariable("LOCALAPPDATA");
            var free = new DriveInfo(Path.GetPathRoot(path)).AvailableFreeSpace / 1073741824.0;
            report.AppendFormat("模型磁盘可用 {0:N1} GiB（{1}）。\r\n", free,
                free >= 20 ? "满足首次安装建议" : "首次安装空间不足，已有环境仍可检查");
        }
        catch (IOException) { report.AppendLine("无法读取模型磁盘空间。"); }

        var cards = new Dictionary<string, string>();
        int usable = 0;
        try
        {
            var args = "--query-gpu=uuid,name,compute_cap,memory.total,memory.free,driver_version --format=csv,noheader,nounits";
            using (var probe = Process.Start(new ProcessStartInfo("nvidia-smi.exe", args) {
                UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true
            }))
            {
                var output = probe.StandardOutput.ReadToEndAsync();
                if (!probe.WaitForExit(4000)) { probe.Kill(); throw new IOException(); }
                foreach (var row in output.GetAwaiter().GetResult().Split('\n'))
                {
                    var fields = row.Trim().Split(',');
                    if (fields.Length != 6) continue;
                    string uuid = fields[0].Trim(), name = fields[1].Trim(), capability = fields[2].Trim();
                    int total, free;
                    Version driver;
                    if (!Regex.IsMatch(uuid, @"^GPU-[a-fA-F0-9-]+$")) continue;
                    if (!Int32.TryParse(fields[3], out total) || !Int32.TryParse(fields[4], out free)) continue;
                    string reason = !Version.TryParse(fields[5].Trim(), out driver) || driver < new Version(572, 61)
                        ? "驱动需更新" : !Regex.IsMatch(capability, @"^(8\.[069]|9\.0|12\.0)$")
                        ? "当前显卡加速组合未验证" : total < 4864 ? "总显存不足"
                        : free < 4864 ? "空闲显存不足" : "可尝试加速";
                    cards[uuid] = name + " · " + reason;
                    if (reason == "可尝试加速") ++usable;
                    report.AppendLine(cards[uuid]);
                    diagnostics.AppendFormat("{0} · CUDA {1} · 驱动 {2} · 空闲 {3}/{4} MiB\r\n",
                        name, capability, fields[5].Trim(), free, total);
                }
            }
        }
        catch (Win32Exception) { }
        catch (IOException) { }
        report.AppendLine(usable > 0 ? "建议选择自动，由自检确认可用方式。" : "当前没有通过初步检查的显卡，建议尝试 CPU。");
        diagnostics.Append("加载检查需要至少 4,864 MiB 空闲显存，包含桌面余量。");
        return Tuple.Create(report.ToString(), diagnostics.ToString(), cards);
    }

    private void StartInstall(bool selected)
    {
        if (busy) return;
        busy = true;
        cancelled = false;
        primary.Enabled = close.Enabled = browse.Enabled = skip.Enabled = false;
        pixai.Enabled = enable.Enabled = mode.Enabled = gpu.Enabled = advanced.Enabled = check.Enabled = false;
        primary.Text = "正在准备";
        bar.Style = ProgressBarStyle.Marquee;
        download = null;
        detail.Text = "";
        timer.Start();
        string policy = new[] { "AUTO", "GPU_ONLY", "CPU_ONLY" }[mode.SelectedIndex];
        string preferred = policy == "GPU_ONLY" && gpu.SelectedIndex > 0 ? devices[gpu.SelectedIndex - 1] : "";
        bool activate = enable.Checked && newInstall;
        bool deferred = newInstall;
        var worker = new BackgroundWorker();
        worker.DoWork += (_, e) => {
            if (!baseReady && install != null)
            {
                chosen = install(chosen, deferred, (message, path) => ShowProgress(message, path));
                baseReady = true;
            }
            using (chosen.Lock())
            {
                var active = chosen.Read()[0];
                if (!chosen.Ready(active)) throw new IOException("请先安装 Vistara-pvi。");
                var app = chosen.App(active);
                if (selected || deferred)
                {
                    chosen.EnsureNotInUse(app);
                    var lease = Path.Combine(app, ".pvi-in-use");
                    WindowsInstallState.AssertPlain(lease);
                    using (File.Open(lease, FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None))
                    {
                        if (selected)
                        {
                            ShowProgress("准备 PixAI", null);
                            string ignored;
                            if (RunPython(app, "scripts.install_pixai --supervise " + policy + " " + (preferred == "" ? "auto" : preferred),
                                          true, out ignored) != 0 || cancelled)
                            {
                                e.Result = null;
                                return;
                            }
                            pixaiReady = true;
                        }
                        if (deferred)
                        {
                            ShowProgress("配置新图库", null);
                            string result;
                            var flag = selected && activate && pixaiReady ? " --enable-pixai" : "";
                            if (RunPython(app, "scripts.initialize_windows_models default-library" + flag, false,
                                          out result) != 0)
                                throw new IOException("默认图库配置未完成，可重试。已有图库仍按原配置打开。");
                            e.Result = result.Contains("PVI_SETUP_PIXAI_ENABLED");
                            return;
                        }
                    }
                }
            }
            e.Result = false;
        };
        worker.RunWorkerCompleted += (_, e) => {
            busy = false;
            timer.Stop();
            bar.Style = ProgressBarStyle.Continuous;
            ready = e.Error == null && e.Result != null;
            componentFailed = !ready && (baseReady || install == null);
            ExitCode = ready ? 0 : 1;
            bar.Value = ready ? 100 : 0;
            close.Enabled = true;
            close.Text = "关闭";
            if (ready)
            {
                stage.Text = selected && pixaiReady ? "程序与 PixAI 已准备完成" : "程序可使用";
                detail.Text = (bool)e.Result ? "PixAI 和 WD 已为新建默认图库启用。可打开 Vistara-pvi 添加图片。"
                    : selected && pixaiReady
                    ? (newInstall && !activate
                        ? "PixAI 已安装，目前尚未启用。可在「标签 → 扫描范围 → 设置」启用。"
                        : "PixAI 自检通过。已有图库的来源配置已保留。需要启用时，在「标签 → 扫描范围 → 设置」核对兼容提示。")
                    : "可以打开 Vistara-pvi。PixAI 可随时从开始菜单的「Vistara-pvi AI 组件」准备。";
                skip.Visible = false;
                primary.Text = "打开应用";
                primary.Enabled = true;
            }
            else
            {
                pixai.Enabled = true;
                browse.Enabled = newInstall && !baseReady;
                skip.Enabled = true;
                Describe();
                if (e.Error != null) detail.Text = e.Error.Message;
                else if (cancelled) detail.Text = "PixAI 准备已取消。可更换设备重试，或跳过并使用 WD。已下载文件可复用。";
                else detail.Text = failureDetail + "\r\n可更换设备重试，或跳过并使用 WD。";
            }
            worker.Dispose();
        };
        worker.RunWorkerAsync();
    }

    private string failureDetail;

    private int RunPython(string app, string args, bool cancellable, out string output)
    {
        var result = new StringBuilder();
        using (var process = new Process {
            StartInfo = new ProcessStartInfo(WindowsInstallState.Python(app, false), "-u -m " + args) {
                WorkingDirectory = app, UseShellExecute = false, CreateNoWindow = true,
                RedirectStandardOutput = true, RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
            }
        })
        {
            process.StartInfo.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            process.OutputDataReceived += (_, e) => {
                if (String.IsNullOrWhiteSpace(e.Data)) return;
                string latest = e.Data;
                if (latest.StartsWith("安装失败")) failureDetail = latest;
                if (cancellable)
                {
                    string title = latest.StartsWith("正在") || latest.StartsWith("已就绪") ? latest : null;
                    ShowProgress(title, null, latest);
                }
                else if (latest == "PVI_SETUP_PIXAI_ENABLED") result.AppendLine(latest);
            };
            process.ErrorDataReceived += (_, e) => {
                if (String.IsNullOrWhiteSpace(e.Data)) return;
                ShowProgress(null, null, e.Data);
                if (cancellable && !failureDetail.StartsWith("安装失败"))
                    failureDetail = e.Data;
            };
            failureDetail = "PixAI 自检或安装进程未完成。";
            var signal = cancellable ? Path.Combine(Path.GetTempPath(), "pvi-pixai-" + Guid.NewGuid().ToString("N")) : null;
            if (signal != null)
                process.StartInfo.Arguments += " \"" + signal + "\" " + Process.GetCurrentProcess().Id;
            try
            {
                lock (childLock)
                {
                    process.Start();
                    cancelPath = signal;
                    canCancel = cancellable;
                }
                process.BeginOutputReadLine();
                process.BeginErrorReadLine();
                process.WaitForExit();
                output = result.ToString();
                if (cancellable && process.ExitCode != 0 && !cancelled)
                    failureDetail += "（退出码 " + process.ExitCode + "）";
                return process.ExitCode;
            }
            finally
            {
                lock (childLock) { canCancel = false; cancelPath = null; }
                if (signal != null) File.Delete(signal);
            }
        }
    }

    private void CancelComponent()
    {
        lock (childLock)
        {
            if (!canCancel || cancelled || cancelPath == null) return;
            try
            {
                File.WriteAllBytes(cancelPath, new byte[0]);
                cancelled = true;
                stage.Text = "正在取消 PixAI 准备";
                close.Enabled = false;
            }
            catch (IOException error) { detail.AppendText("\r\n无法发送取消请求：" + error.Message); }
        }
    }

    private void ShowProgress(string message, string path, string line = null)
    {
        BeginInvoke(new Action(() => {
            if (!busy || cancelled) return;
            if (message != null) stage.Text = message;
            download = path;
            if (line != null)
            {
                if (detail.TextLength > 4000) detail.Clear();
                detail.AppendText(line + "\r\n");
            }
            else detail.Text = path == null ? "正在处理，请稍候。" : "等待下载响应…";
        }));
    }

    private void RefreshProgress()
    {
        close.Enabled = canCancel && !cancelled;
        close.Text = canCancel ? "取消 PixAI" : "关闭";
        if (download == null) return;
        try
        {
            var file = new FileInfo(download);
            if (file.Exists) detail.Text = String.Format("当前文件已下载 {0:N2} MiB", file.Length / 1048576.0);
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
