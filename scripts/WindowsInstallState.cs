using System;
using System.Diagnostics;
using System.Collections.Generic;
using System.Linq;
using System.Text;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.IO;
using System.Security.Cryptography;
using System.Text.RegularExpressions;
using System.Threading;
using Microsoft.Win32;

internal sealed class WindowsInstallState
{
    internal const string Product = "Vistara-pvi";
    internal const string ManagerName = "PVI.Maintenance.exe";
    internal const string UninstallerName = "Uninstall-PVI.exe";
    private const string UninstallKey = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\VistaraPvi";
    private static readonly Regex Package = new Regex(@"^\d+\.\d+\.\d+-[a-f0-9]{12}(?:\.[1-9][0-9]*)?$");
    private static readonly Regex Legacy = new Regex(@"^legacy-(\d+\.\d+\.\d+)$");
    internal readonly string Root;
    internal string Versions { get { return Path.Combine(Root, "versions"); } }
    private string StateFile { get { return Path.Combine(Root, "active.txt"); } }
    internal string Manager { get { return Path.Combine(Root, ManagerName); } }

    private static string DefaultRoot()
    {
        string local = Environment.GetEnvironmentVariable("LOCALAPPDATA");
        if (String.IsNullOrEmpty(local) || !Path.IsPathRooted(local))
            throw new IOException("找不到本机用户应用目录。");
        return Path.GetFullPath(Path.Combine(local, "Programs", "PVI"));
    }

    private static string SelectedRoot()
    {
        string fallback = DefaultRoot();
        using (var key = Registry.CurrentUser.OpenSubKey(UninstallKey))
        {
            // An isolated LOCALAPPDATA (for example, setup QA) must keep its own state.
            if (key != null && String.Equals(key.GetValue("DefaultInstallRoot") as string,
                                             fallback, StringComparison.OrdinalIgnoreCase))
                return key.GetValue("InstallLocation") as string ?? fallback;
        }
        return fallback;
    }

    internal WindowsInstallState() : this(SelectedRoot()) { }

    internal WindowsInstallState(string root)
    {
        if (String.IsNullOrWhiteSpace(root) || !Path.IsPathRooted(root) ||
            root.StartsWith(@"\\", StringComparison.Ordinal))
            throw new IOException("请选择本机磁盘上的安装目录。");
        Root = Path.GetFullPath(root).TrimEnd(Path.DirectorySeparatorChar);
        if (Root.Length <= Path.GetPathRoot(root).Length)
            throw new IOException("请选择磁盘中的一个文件夹。");
        for (var path = new DirectoryInfo(Root); path != null; path = path.Parent)
            AssertPlain(path.FullName);
        AssertPlain(Versions);
    }

    internal void ValidateNewDirectory()
    {
        if (File.Exists(Root) || (Directory.Exists(Root) && Directory.GetFileSystemEntries(Root).Length != 0))
            throw new IOException("请选择新的 Vistara-pvi 安装文件夹。目标目录必须为空。");
    }

    internal static void AssertPlain(string path)
    {
        if ((Directory.Exists(path) || File.Exists(path)) &&
            (File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
            throw new IOException("安装路径不能是链接：" + path);
    }

    private static string LockName()
    {
        string name;
        using (SHA256 hash = SHA256.Create())
            name = BitConverter.ToString(hash.ComputeHash(System.Text.Encoding.UTF8.GetBytes(DefaultRoot().ToUpperInvariant())));
        return "Local\\VistaraPvi-" + name;
    }

    internal IDisposable Lock() { return new InstallLock(LockName()); }

    private sealed class InstallLock : IDisposable
    {
        private readonly Mutex mutex;
        internal InstallLock(string name)
        {
            mutex = new Mutex(false, name);
            bool acquired;
            try { acquired = mutex.WaitOne(TimeSpan.FromSeconds(2)); }
            catch (AbandonedMutexException) { acquired = true; }
            if (!acquired)
            {
                mutex.Dispose();
                throw new IOException("另一个安装或维护操作正在进行。");
            }
        }
        public void Dispose() { mutex.ReleaseMutex(); mutex.Dispose(); }
    }

    internal string[] Read()
    {
        AssertPlain(StateFile);
        if (!File.Exists(StateFile)) return new[] { "", "" };
        var rows = File.ReadAllLines(StateFile);
        if (rows.Length != 2 || !ValidId(rows[0]) || (rows[1] != "" && !ValidId(rows[1])))
            throw new IOException("安装版本记录无法读取。");
        return rows;
    }

    private static bool ValidId(string id) { return Package.IsMatch(id) || Legacy.IsMatch(id); }

    internal string App(string id)
    {
        if (Package.IsMatch(id)) return Path.Combine(Versions, id);
        Match match = Legacy.Match(id);
        if (match.Success) return Path.Combine(Root, match.Groups[1].Value);
        throw new IOException("没有可启动的已安装版本。");
    }

    internal static string Python(string app, bool windowed)
    {
        return Path.Combine(app, ".venv", "Scripts", windowed ? "pythonw.exe" : "python.exe");
    }

    internal bool Ready(string id)
    {
        if (!ValidId(id)) return false;
        string app = App(id);
        AssertPlain(app);
        string stamp = Path.Combine(app, ".pvi-release");
        if (!File.Exists(stamp) || !File.Exists(Python(app, false))) return false;
        AssertPlain(stamp);
        string revision = File.ReadAllText(stamp).Trim();
        if (!Regex.IsMatch(revision, @"^[a-f0-9]{40}$")) return false;
        if (Legacy.IsMatch(id)) return true;
        var packageId = id.Split('-');
        var installedRevision = packageId[1].Split('.')[0];
        return installedRevision == revision.Substring(0, 12) &&
            File.Exists(Path.Combine(app, ".pvi-ready")) && File.Exists(Path.Combine(app, "PVI.exe"));
    }

    internal string SelectInstallId(string version, string revision)
    {
        string stem = version + "-" + revision.Substring(0, 12);
        // Reinstall beside preserved files left by uninstall. A failed attempt
        // is reused only when its staged stamp belongs to this same build.
        for (int index = 0; index < 1000; index++)
        {
            string id = index == 0 ? stem : stem + "." + index;
            string app = App(id);
            AssertPlain(app);
            if (!Directory.Exists(app) && !File.Exists(app)) return id;
            string stamp = Path.Combine(app, ".pvi-release");
            AssertPlain(stamp);
            if (File.Exists(stamp) && File.ReadAllText(stamp) == revision) return id;
        }
        throw new IOException("找不到可用的版本安装目录。");
    }

    internal void Activate(string current, string previous)
    {
        if (!Ready(current)) throw new IOException("目标版本尚未安装完成。");
        ReplaceFile(StateFile, temp => File.WriteAllLines(temp, new[] { current, previous }));
    }

    internal static void ReplaceFile(string path, Action<string> write)
    {
        AssertPlain(path);
        string temp = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            write(temp);
            if (File.Exists(path)) File.Replace(temp, path, null);
            else File.Move(temp, path);
        }
        finally { if (File.Exists(temp)) File.Delete(temp); }
    }

    internal static int Run(string exe, string args, string cwd)
    {
        using (Process process = Process.Start(new ProcessStartInfo(exe, args) {
            WorkingDirectory = cwd, UseShellExecute = false, CreateNoWindow = true
        }))
        {
            process.WaitForExit();
            return process.ExitCode;
        }
    }

    internal void Launch(bool web)
    {
        var id = Read()[0];
        if (!Ready(id)) throw new IOException("请重新运行安装程序。");
        var app = App(id);
        string desktop = Path.Combine(app, "PVI.exe");
        bool browser = web || !File.Exists(desktop);
        Process.Start(new ProcessStartInfo(browser ? Python(app, true) : desktop, browser ? "." : "") {
            WorkingDirectory = app, UseShellExecute = false
        });
    }

    private string LinkFolder
    {
        get
        {
            string programs = Environment.GetFolderPath(Environment.SpecialFolder.Programs);
            if (String.IsNullOrEmpty(programs)) throw new IOException("找不到用户开始菜单。");
            return Path.Combine(programs, Product);
        }
    }

    internal bool IsRegistered()
    {
        using (var key = Registry.CurrentUser.OpenSubKey(UninstallKey))
            return key != null && String.Equals(key.GetValue("InstallLocation") as string, Root,
                StringComparison.OrdinalIgnoreCase) && String.Equals(
                key.GetValue("DefaultInstallRoot") as string, DefaultRoot(), StringComparison.OrdinalIgnoreCase);
    }

    internal void Register(string version)
    {
        string folder = LinkFolder;
        AssertPlain(folder);
        Directory.CreateDirectory(folder);
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
        Shortcut(shell, folder, Product, "--desktop");
        Shortcut(shell, folder, "Vistara-pvi Web", "--web");
        Shortcut(shell, folder, "Vistara-pvi 安装维护", "--maintenance");
        Shortcut(shell, folder, "Vistara-pvi AI 组件", "--components");
        string legacyLink = Path.Combine(folder, "Vistara-pvi 安装 PixAI.lnk");
        if (File.Exists(legacyLink))
        {
            AssertPlain(legacyLink);
            dynamic legacy = shell.CreateShortcut(legacyLink);
            if (String.Equals((string)legacy.TargetPath, Manager, StringComparison.OrdinalIgnoreCase)
                && (string)legacy.Arguments == "--pixai")
                File.Delete(legacyLink);
        }
        using (RegistryKey key = Registry.CurrentUser.CreateSubKey(UninstallKey))
        {
            key.SetValue("DisplayName", Product);
            key.SetValue("DisplayVersion", version);
            key.SetValue("InstallLocation", Root);
            key.SetValue("DefaultInstallRoot", DefaultRoot());
            key.SetValue("DisplayIcon", Manager + ",0");
            key.SetValue("UninstallString", "\"" + Path.Combine(Root, UninstallerName) + "\"");
            key.SetValue("NoModify", 1);
            key.SetValue("NoRepair", 1);
        }
    }

    private void Shortcut(dynamic shell, string folder, string label, string args)
    {
        dynamic link = shell.CreateShortcut(Path.Combine(folder, label + ".lnk"));
        link.TargetPath = Manager;
        link.Arguments = args;
        link.WorkingDirectory = Root;
        link.IconLocation = Manager + ",0";
        link.Save();
    }

    internal void Unregister()
    {
        string recorded;
        using (var key = Registry.CurrentUser.OpenSubKey(UninstallKey))
            recorded = key == null ? null : key.GetValue("InstallLocation") as string;
        if (!String.Equals(recorded, Root, StringComparison.OrdinalIgnoreCase)) return;
        string folder = LinkFolder;
        AssertPlain(folder);
        foreach (var name in new[] { Product, "Vistara-pvi Web", "Vistara-pvi 安装维护", "Vistara-pvi 安装 PixAI", "Vistara-pvi AI 组件" })
            File.Delete(Path.Combine(folder, name + ".lnk"));
        if (Directory.Exists(folder) && Directory.GetFileSystemEntries(folder).Length == 0)
            Directory.Delete(folder);
        Registry.CurrentUser.DeleteSubKeyTree(UninstallKey, false);
    }

    internal void EnsureNotInUse(string app)
    {
        string lease = Path.Combine(app, ".pvi-in-use");
        AssertPlain(lease);
        if (!File.Exists(lease)) return;
        try
        {
            using (File.Open(lease, FileMode.Open, FileAccess.ReadWrite, FileShare.None)) { }
        }
        catch (IOException)
        {
            throw new IOException("此版本仍在运行。请先从托盘安全退出，包括后台服务。");
        }
    }

    internal static string Digest(string path)
    {
        using (Stream input = File.OpenRead(path))
        using (SHA256 sha = SHA256.Create())
            return BitConverter.ToString(sha.ComputeHash(input)).Replace("-", "").ToLowerInvariant();
    }

    internal static void RecordOwned(TextWriter inventory, string app, string file)
    {
        inventory.WriteLine(Digest(file) + "\t" + file.Substring(app.Length + 1));
    }

    internal static void RecordEnvironment(string app)
    {
        ReplaceFile(Path.Combine(app, ".pvi-environment"), temp => {
            using (var inventory = new StreamWriter(temp))
                RecordDirectory(inventory, app, Path.Combine(app, ".venv"));
        });
    }

    private static void RecordDirectory(TextWriter inventory, string app, string directory)
    {
        foreach (var child in Directory.GetFileSystemEntries(directory))
        {
            var attributes = File.GetAttributes(child);
            if ((attributes & FileAttributes.ReparsePoint) != 0) continue;
            if ((attributes & FileAttributes.Directory) != 0) RecordDirectory(inventory, app, child);
            else RecordOwned(inventory, app, child);
        }
    }

    private static string OwnedPath(string app, string relative)
    {
        string path = Path.GetFullPath(Path.Combine(app, relative));
        if (!path.StartsWith(app + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
            throw new IOException("安装文件清单包含无效路径。");
        var directory = Path.GetDirectoryName(path);
        while (!String.Equals(directory, app, StringComparison.OrdinalIgnoreCase))
        {
            AssertPlain(directory);
            directory = Path.GetDirectoryName(directory);
        }
        AssertPlain(path);
        return path;
    }

    private static void RemoveOwned(string app, string name)
    {
        var manifest = Path.Combine(app, name);
        AssertPlain(manifest);
        if (!File.Exists(manifest)) return;
        foreach (string entry in File.ReadLines(manifest))
        {
            if (entry.Length <= 65 || entry[64] != '\t')
                throw new IOException("安装文件清单无法读取。");
            string file = OwnedPath(app, entry.Substring(65));
            if (File.Exists(file) && Digest(file) == entry.Substring(0, 64))
            {
                if (Path.GetExtension(file) == ".py")
                {
                    string cache = Path.Combine(Path.GetDirectoryName(file), "__pycache__");
                    AssertPlain(cache);
                    if (Directory.Exists(cache))
                        foreach (string cached in Directory.GetFiles(cache, Path.GetFileNameWithoutExtension(file) + ".cpython-*.pyc"))
                        {
                            AssertPlain(cached);
                            DeleteTree(cached);
                        }
                }
                DeleteTree(file);
            }
        }
        File.Delete(manifest);
    }

    private static void RemoveEmpty(string directory)
    {
        if ((File.GetAttributes(directory) & FileAttributes.ReparsePoint) != 0) return;
        foreach (var child in Directory.GetDirectories(directory)) RemoveEmpty(child);
        if (Directory.GetFileSystemEntries(directory).Length == 0) Directory.Delete(directory);
    }

    private static string LocalPath(string relative)
    {
        return Path.GetFullPath(Path.Combine(Environment.GetEnvironmentVariable("LOCALAPPDATA"), relative));
    }

    private static bool Reparse(string path)
    {
        return (File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0;
    }

    private static IEnumerable<string> LocalFiles(string directory)
    {
        if (!Directory.Exists(directory)) yield break;
        AssertPlain(directory);
        foreach (var child in Directory.GetFileSystemEntries(directory))
        {
            if (Reparse(child)) continue;
            if (Directory.Exists(child))
            {
                foreach (var file in LocalFiles(child)) yield return file;
            }
            else yield return child.Substring(LocalPath("").TrimEnd(Path.DirectorySeparatorChar).Length + 1);
        }
    }

    private static IEnumerable<string> SettingsFiles()
    {
        return LocalFiles(LocalPath(@"PVI\config"));
    }

    private static IEnumerable<string> ModelFiles()
    {
        var files = new[] { @"PVI-models\tags", @"PVI-models\people", @"PVI-models\tools" }
            .SelectMany(path => LocalFiles(LocalPath(path)));
        const string lockFile = @"PVI-models\windows-install.lock";
        return File.Exists(LocalPath(lockFile)) ? files.Concat(new[] { lockFile }) : files;
    }

    private void RecordNewLocalFiles(string kind, IEnumerable<string> files, bool starting)
    {
        string baseline = Path.Combine(Root, ".pvi-before-" + kind);
        string inventory = Path.Combine(Root, ".pvi-local-" + kind);
        string local = LocalPath("").TrimEnd(Path.DirectorySeparatorChar);
        AssertPlain(baseline);
        if (starting)
        {
            if (!File.Exists(baseline)) ReplaceFile(baseline, path => File.WriteAllLines(path, files));
            return;
        }
        var before = new HashSet<string>(File.ReadAllLines(baseline), StringComparer.OrdinalIgnoreCase);
        ReplaceFile(inventory, temp => {
            using (var writer = new StreamWriter(temp))
                foreach (var relative in files)
                    if (!before.Contains(relative)) RecordOwned(writer, local, OwnedPath(local, relative));
        });
    }

    internal void RecordDependencyFiles(bool starting)
    {
        RecordNewLocalFiles("config", SettingsFiles(), starting);
        RecordNewLocalFiles("models", ModelFiles(), starting);
    }

    internal string PrivateRuntime
    {
        get { return Path.Combine(Root, ".pvi-dependencies"); }
    }

    internal void PreparePrivateRuntime()
    {
        string dir = PrivateRuntime;
        AssertPlain(dir);
        string marker = Path.Combine(dir, ".pvi-owned");
        AssertPlain(marker);
        if (Directory.Exists(dir) && !File.Exists(marker))
            throw new IOException("专用依赖目录已有其他内容。");
        Directory.CreateDirectory(dir);
        if (!File.Exists(marker)) File.WriteAllText(marker, Product);
    }

    private void CleanPrivateRuntime(bool removeModels)
    {
        string dir = PrivateRuntime;
        if (!Directory.Exists(dir)) return;
        AssertPlain(dir);
        var marker = Path.Combine(dir, ".pvi-owned");
        AssertPlain(marker);
        if (!File.Exists(marker) || File.ReadAllText(marker) != Product)
            throw new IOException("专用依赖目录缺少安装器标记。");
        foreach (var child in new[] { "cache", "python" })
        {
            if (child == "python" && !removeModels) continue;
            string target = Path.Combine(dir, child);
            AssertPlain(target);
            if (Directory.Exists(target)) DeleteTree(target);
        }
        if (removeModels)
        {
            File.Delete(marker);
            RemoveEmpty(dir);
        }
    }

    internal void ScheduleLauncherCleanup(string executable)
    {
        string temp = Path.GetTempPath();
        string helper = Path.Combine(temp, "PVI-uninstall-worker-" + Guid.NewGuid().ToString("N") + ".exe");
        File.Copy(executable, helper);
        try
        {
            using (Process.Start(new ProcessStartInfo(helper, String.Format("--finish-uninstall {0} \"{1}\"",
                Process.GetCurrentProcess().Id, Root)) {
                UseShellExecute = false, CreateNoWindow = true, WorkingDirectory = temp,
            })) { }
        }
        catch
        {
            File.Delete(helper);
            throw;
        }
    }

    internal void FinishLauncherCleanup(string helper, int parentPid)
    {
        try
        {
            Process parent = null;
            try { parent = Process.GetProcessById(parentPid); }
            catch (ArgumentException) { }
            if (parent != null)
                using (parent)
                    if (!parent.WaitForExit(120000)) return;

            using (Lock())
            {
                if (!Directory.Exists(Root) || Read()[0] != "") return;
                string expected = Digest(helper);
                foreach (var path in new[] {Manager, Path.Combine(Root, UninstallerName)})
                {
                    AssertPlain(path);
                    if (!File.Exists(path) || Digest(path) != expected) continue;
                    for (int attempt = 0; ; attempt++)
                    {
                        try { File.Delete(path); break; }
                        catch (IOException) { if (attempt >= 15) throw; }
                        catch (UnauthorizedAccessException) { if (attempt >= 15) throw; }
                        Thread.Sleep(250);
                    }
                }
                if (Directory.GetFileSystemEntries(Root).Length == 0) Directory.Delete(Root);
            }
        }
        finally
        {
            string path = helper.Replace("'", "''");
            string script = String.Format("Wait-Process -Id {0} -ErrorAction SilentlyContinue; " +
                "Start-Sleep -Milliseconds 350; Remove-Item -LiteralPath '{1}' -ErrorAction SilentlyContinue",
                Process.GetCurrentProcess().Id, path);
            string powershell = Path.Combine(Environment.SystemDirectory, "WindowsPowerShell", "v1.0", "powershell.exe");
            using (Process.Start(new ProcessStartInfo(powershell, "-NoProfile -NonInteractive -EncodedCommand " +
                Convert.ToBase64String(Encoding.Unicode.GetBytes(script))) {
                UseShellExecute = false, CreateNoWindow = true, WorkingDirectory = Path.GetTempPath()
            })) { }
        }
    }

    internal void Uninstall(bool removeConfig, bool removeModels)
    {
        var paths = new System.Collections.Generic.List<string>();
        if (Directory.Exists(Versions))
            foreach (var path in Directory.GetDirectories(Versions))
            {
                if (!Package.IsMatch(Path.GetFileName(path))) continue;
                AssertPlain(path);
                var stamp = Path.Combine(path, ".pvi-release");
                AssertPlain(stamp);
                if (!File.Exists(stamp)) continue;
                EnsureNotInUse(path);
                if (!File.Exists(Path.Combine(path, ".pvi-content")))
                    throw new IOException("此版本没有卸载文件清单，安装目录已保留。");
                paths.Add(path);
            }
        foreach (var path in paths)
        {
            var lease = Path.Combine(path, ".pvi-in-use");
            AssertPlain(lease);
            using (File.Open(lease, FileMode.Open, FileAccess.ReadWrite, FileShare.None))
            {
                RemoveOwned(path, ".pvi-environment");
                RemoveOwned(path, ".pvi-content");
                foreach (var file in new[] {".pvi-ready", ".pvi-release", "setup.log"})
                    File.Delete(Path.Combine(path, file));
            }
            File.Delete(lease);
            RemoveEmpty(path);
        }
        CleanupOwnedLocal("config", removeConfig);
        CleanupOwnedLocal("models", removeModels);
        CleanPrivateRuntime(removeModels);
        if (Directory.Exists(Versions)) RemoveEmpty(Versions);
        File.Delete(StateFile);
        Unregister();
    }

    private void CleanupOwnedLocal(string kind, bool selected)
    {
        var inventory = Path.Combine(Root, ".pvi-local-" + kind);
        AssertPlain(inventory);
        if (selected && File.Exists(inventory))
        {
            string local = LocalPath("").TrimEnd(Path.DirectorySeparatorChar);
            foreach (var entry in File.ReadLines(inventory))
            {
                if (entry.Length <= 65 || entry[64] != '\t')
                    throw new IOException("安装文件清单无法读取。");
                string relative = entry.Substring(65);
                string file = OwnedPath(local, relative);
                var permitted = kind == "config" ? new[] { LocalPath(@"PVI\config") }
                    : new[] { LocalPath(@"PVI-models\tags"), LocalPath(@"PVI-models\people"), LocalPath(@"PVI-models\tools") };
                bool lockFile = kind == "models" && String.Equals(file,
                    LocalPath(@"PVI-models\windows-install.lock"), StringComparison.OrdinalIgnoreCase);
                var boundary = permitted.FirstOrDefault(path =>
                    file.StartsWith(path + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase));
                if (boundary == null && !lockFile)
                    throw new IOException("安装配置和模型清单包含无效路径。");
                if (File.Exists(file) && Digest(file) == entry.Substring(0, 64))
                {
                    DeleteTree(file);
                    if (boundary != null) PruneParents(file, boundary);
                }
            }
        }
        if (selected) File.Delete(inventory);
        if (File.Exists(inventory)) return; // Keep provenance while the user elects to retain data.
        File.Delete(Path.Combine(Root, ".pvi-before-" + kind));
    }

    private static void PruneParents(string file, string boundary)
    {
        for (string dir = Path.GetDirectoryName(file); dir != null; dir = Path.GetDirectoryName(dir))
        {
            if (!Directory.Exists(dir) || Directory.GetFileSystemEntries(dir).Length != 0) break;
            AssertPlain(dir);
            Directory.Delete(dir);
            if (String.Equals(dir, boundary, StringComparison.OrdinalIgnoreCase)) break;
        }
    }

    private const uint DirectoryAttribute = 0x10;
    private const uint ReparseAttribute = 0x400;
    private const uint ReadOnlyAttribute = 0x1;

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct FindData
    {
        internal uint Attributes;
        private System.Runtime.InteropServices.ComTypes.FILETIME created, accessed, changed;
        private uint sizeHigh, sizeLow, reserved0, reserved1;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)]
        internal string Name;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 14)]
        private string alternateName;
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true, ExactSpelling = true)]
    private static extern uint GetFileAttributesW(string name);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true, ExactSpelling = true)]
    private static extern bool SetFileAttributesW(string name, uint attributes);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true, ExactSpelling = true)]
    private static extern IntPtr FindFirstFileW(string pattern, out FindData data);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true, ExactSpelling = true)]
    private static extern bool FindNextFileW(IntPtr handle, out FindData data);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool FindClose(IntPtr handle);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true, ExactSpelling = true)]
    private static extern bool RemoveDirectoryW(string name);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true, ExactSpelling = true)]
    private static extern bool DeleteFileW(string name);

    internal static void DeleteTree(string path)
    {
        // The installer has already confined this path to its own manifest or
        // private directory. Extended paths handle deeply nested Python caches.
        var extended = new string(Path.DirectorySeparatorChar, 2) + "?" + Path.DirectorySeparatorChar + Path.GetFullPath(path);
        uint attributes = GetFileAttributesW(extended);
        if (attributes == uint.MaxValue) throw new Win32Exception(Marshal.GetLastWin32Error());
        DeleteExtended(extended, attributes);
    }

    private static void DeleteExtended(string path, uint attributes)
    {
        if ((attributes & DirectoryAttribute) != 0)
        {
            if ((attributes & ReparseAttribute) == 0)
            {
                FindData data;
                IntPtr search = FindFirstFileW(path + Path.DirectorySeparatorChar + "*", out data);
                if (search == new IntPtr(-1))
                {
                    int error = Marshal.GetLastWin32Error();
                    if (error != 2) throw new Win32Exception(error);
                }
                else
                {
                    try
                    {
                        do
                        {
                            if (data.Name != "." && data.Name != "..")
                                DeleteExtended(path + Path.DirectorySeparatorChar + data.Name, data.Attributes);
                        } while (FindNextFileW(search, out data));
                        int error = Marshal.GetLastWin32Error();
                        if (error != 18) throw new Win32Exception(error);
                    }
                    finally { FindClose(search); }
                }
            }
            if (!RemoveDirectoryW(path)) throw new Win32Exception(Marshal.GetLastWin32Error());
        }
        else
        {
            if ((attributes & (ReparseAttribute | ReadOnlyAttribute)) == ReadOnlyAttribute &&
                !SetFileAttributesW(path, attributes & ~ReadOnlyAttribute))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            if (!DeleteFileW(path)) throw new Win32Exception(Marshal.GetLastWin32Error());
        }
    }
}
