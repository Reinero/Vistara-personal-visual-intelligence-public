using System;
using System.Diagnostics;
using System.Collections.Generic;
using System.Text;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Windows.Forms;
using Microsoft.Win32;

internal static class WindowsSetup
{
    [STAThread]
    private static int Main(string[] args)
    {
        bool quiet = args.Length > 0 && args[0] == "--quiet";
        string directory = quiet && args.Length == 3 && args[1] == "--install-dir" ? args[2] : null;
        if (!(args.Length == 0 || (quiet && args.Length == 1) || directory != null)) return 2;

        if (!quiet)
        {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            try
            {
                using (var window = new SetupProgress((state, defer, progress) => Install(state, false, progress, defer), new WindowsInstallState()))
                {
                    Application.Run(window);
                    return window.ExitCode;
                }
            }
            catch (Exception error)
            {
                MessageBox.Show(error.Message, "Vistara-pvi 安装失败");
                return 1;
            }
        }
        try
        {
            var state = directory == null ? new WindowsInstallState() : new WindowsInstallState(directory);
            Install(state, true, (_, __) => { });
            return 0;
        }
        catch (Exception error)
        {
            Console.Error.WriteLine(error.Message);
            return 1;
        }
    }

    private static WindowsInstallState Install(WindowsInstallState state, bool quiet, Action<string, string> progress, bool deferLibrary = false)
    {
        progress("检查安装环境", null);
        if (!Environment.Is64BitOperatingSystem) throw new IOException("此安装包需要 Windows x64。");
        using (state.Lock())
        {
            var current = new WindowsInstallState();
            if (!String.Equals(current.Root, state.Root, StringComparison.OrdinalIgnoreCase))
            {
                if (current.Read()[0] != "")
                    throw new IOException("已有安装。更新会沿用原安装目录。");
            }
            Directory.CreateDirectory(state.Versions);
            string id = state.SelectInstallId(ReleaseIdentity.Version, ReleaseIdentity.Revision);
            var app = state.App(id);
            var previous = state.Read();
            if (previous[0] != "" && previous[0] != id)
                state.EnsureNotInUse(state.App(previous[0]));
            progress("准备应用文件", null);
            InstallFiles(state.Versions, app);
            VerifyFile(Path.Combine(app, "PVI.exe"), ReleaseIdentity.HostHash);
            VerifyFile(Path.Combine(app, WindowsInstallState.ManagerName), ReleaseIdentity.ManagerHash);
            progress("检查 WebView2", null);
            EnsureWebView(app, progress);
            if (!state.Ready(id))
            {
                state.PreparePrivateRuntime();
                state.RecordDependencyFiles(true);
                try { InstallRuntime(app, state.PrivateRuntime, progress, deferLibrary); }
                finally { state.RecordDependencyFiles(false); }
                progress("校验已安装环境", null);
                WindowsInstallState.RecordEnvironment(app);
                WindowsInstallState.ReplaceFile(Path.Combine(app, ".pvi-ready"),
                    path => File.WriteAllText(path, ReleaseIdentity.Revision));
            }
            progress("准备桌面与 Web 入口", null);
            InstallManager(state, app);
            if (!quiet || state.IsRegistered()) state.Register(ReleaseIdentity.Version);
            var fallback = previous[0] == id ? previous[1] : previous[0];
            if (fallback == "")
            {
                string legacy = "legacy-" + ReleaseIdentity.Version;
                if (state.Ready(legacy)) fallback = legacy;
            }
            state.Activate(id, fallback);
        }
        return state;
    }

    private static void InstallManager(WindowsInstallState state, string app)
    {
        string included = Path.Combine(app, WindowsInstallState.ManagerName);
        foreach (var localExe in new[] { state.Manager, Path.Combine(state.Root, WindowsInstallState.UninstallerName) })
        {
            WindowsInstallState.AssertPlain(localExe);
            if (!File.Exists(localExe) || WindowsInstallState.Digest(localExe) != ReleaseIdentity.ManagerHash)
                WindowsInstallState.ReplaceFile(localExe, path => File.Copy(included, path));
        }
    }

    private static void InstallFiles(string parent, string app)
    {
        WindowsInstallState.AssertPlain(app);
        string stamp = Path.Combine(app, ".pvi-release");
        if (Directory.Exists(app))
        {
            WindowsInstallState.AssertPlain(stamp);
            if (File.Exists(stamp) && File.ReadAllText(stamp) == ReleaseIdentity.Revision) return;
            throw new IOException("目标版本目录已有其他内容：" + app);
        }
        string staging = Path.Combine(parent, ".setup-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(staging);
        try
        {
            using (Stream payload = Assembly.GetExecutingAssembly().GetManifestResourceStream("PVI.Payload.zip"))
            using (ZipArchive zip = new ZipArchive(payload, ZipArchiveMode.Read))
            using (var inventory = new StreamWriter(Path.Combine(staging, ".pvi-content")))
            {
                string prefix = staging + Path.DirectorySeparatorChar;
                foreach (ZipArchiveEntry entry in zip.Entries)
                {
                    string path = Path.GetFullPath(Path.Combine(staging, entry.FullName));
                    if (!path.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                        throw new InvalidDataException("安装包条目路径无效。");
                    if (entry.Name.Length == 0) Directory.CreateDirectory(path);
                    else
                    {
                        Directory.CreateDirectory(Path.GetDirectoryName(path));
                        using (Stream source = entry.Open())
                        using (Stream target = File.Open(path, FileMode.CreateNew)) source.CopyTo(target);
                        WindowsInstallState.RecordOwned(inventory, staging, path);
                    }
                }
            }
            File.WriteAllText(Path.Combine(staging, ".pvi-release"), ReleaseIdentity.Revision);
            File.WriteAllText(Path.Combine(staging, ".pvi-in-use"), "");
            Directory.Move(staging, app);
        }
        finally
        {
            if (Directory.Exists(staging)) WindowsInstallState.DeleteTree(staging);
        }
    }

    private static bool HasWebView()
    {
        const string client = @"Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}";
        using (RegistryKey machine = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry32))
        using (RegistryKey machineRuntime = machine.OpenSubKey(client))
        using (RegistryKey userRuntime = Registry.CurrentUser.OpenSubKey(client))
        {
            return ValidVersion(machineRuntime) || ValidVersion(userRuntime);
        }
    }

    private static bool ValidVersion(RegistryKey key)
    {
        Version version;
        return key != null && Version.TryParse(key.GetValue("pv") as string, out version) &&
            version.CompareTo(new Version(0, 0, 0, 0)) > 0;
    }

    private static void EnsureWebView(string app, Action<string, string> progress)
    {
        if (HasWebView()) return;
        progress("下载并安装 WebView2", null);
        string bootstrapper = Path.Combine(app, "MicrosoftEdgeWebView2Setup.exe");
        VerifyFile(bootstrapper, ReleaseIdentity.WebViewHash);
        int code = WindowsInstallState.Run(bootstrapper, "/silent /install", app);
        if (code != 0 || !HasWebView())
            throw new IOException("无法准备 Microsoft Edge WebView2（退出码 " + code + "）。请检查网络或安装 WebView2 后重试 Setup。");
    }

    private static void VerifyFile(string path, string expected)
    {
        WindowsInstallState.AssertPlain(path);
        if (!File.Exists(path) || WindowsInstallState.Digest(path) != expected)
            throw new InvalidDataException("安装文件校验失败：" + Path.GetFileName(path));
    }

    private static void InstallRuntime(string app, string dependencies, Action<string, string> progress, bool deferLibrary)
    {
        string powershell = Path.Combine(Environment.SystemDirectory, "WindowsPowerShell", "v1.0", "powershell.exe");
        string log = Path.Combine(app, "setup.log");
        string args = "-NoProfile -ExecutionPolicy Bypass -File scripts\\install_windows.ps1 -LogPath \"" + log + "\"";
        if (deferLibrary) args += " -DeferLibrary";
        progress("准备 Python 与模型", null);
        string reason = null;
        var diagnostics = new Queue<string>();
        Action<string> remember = line => {
            if (String.IsNullOrWhiteSpace(line) || line.TrimStart().StartsWith("#")) return;
            lock (diagnostics)
            {
                if (diagnostics.Count == 40) diagnostics.Dequeue();
                diagnostics.Enqueue(line);
            }
        };
        using (var process = new Process())
        {
            process.StartInfo = new ProcessStartInfo(powershell, args) {
                WorkingDirectory = app, UseShellExecute = false, CreateNoWindow = true,
                RedirectStandardOutput = true, RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
            };
            process.StartInfo.EnvironmentVariables["UV_PYTHON_INSTALL_DIR"] = Path.Combine(dependencies, "python");
            process.StartInfo.EnvironmentVariables["UV_CACHE_DIR"] = Path.Combine(dependencies, "cache");
            process.OutputDataReceived += (_, line) => {
                if (line.Data == null) return;
                if (!line.Data.StartsWith("PVI_SETUP|", StringComparison.Ordinal))
                {
                    remember(line.Data);
                    return;
                }
                var fields = line.Data.Split(new[] { '|' }, 4);
                if (fields.Length != 4) return;
                if (fields[1] == "error") reason = fields[2];
                else if (fields[1] == "stage" || fields[1] == "download")
                    progress(fields[2], fields[1] == "download" ? fields[3] : null);
            };
            process.ErrorDataReceived += (_, line) => remember(line.Data);
            process.Start();
            process.BeginOutputReadLine();
            process.BeginErrorReadLine();
            process.WaitForExit();
            if (process.ExitCode != 0)
            {
                // Redirected child output may bypass PowerShell transcription.
                // Save a bounded tail after the transcript closes.
                File.AppendAllLines(log, diagnostics, Encoding.UTF8);
                foreach (var line in diagnostics)
                    if (line.IndexOf("Network connectivity is disabled", StringComparison.OrdinalIgnoreCase) >= 0)
                    {
                        reason = "网络访问已禁用，且缓存缺少所需依赖。恢复连接后可重试。";
                        break;
                    }
                throw new IOException(String.Format(
                    "依赖准备失败（退出码 {0}）。{1}\r\n日志：{2}",
                    process.ExitCode, reason ?? "请查看安装日志中的错误原因。", log));
            }
        }
    }
}
