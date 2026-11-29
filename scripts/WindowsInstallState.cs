using System;
using System.Diagnostics;
using System.IO;
using System.Security.Cryptography;
using System.Text.RegularExpressions;
using System.Threading;
using Microsoft.Win32;

internal sealed class WindowsInstallState
{
    internal const string Product = "Vistara-pvi";
    internal const string ManagerName = "PVI.Maintenance.exe";
    private const string UninstallKey = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\VistaraPvi";
    private static readonly Regex Package = new Regex(@"^\d+\.\d+\.\d+-[a-f0-9]{12}(?:\.[1-9][0-9]*)?$");
    private static readonly Regex Legacy = new Regex(@"^legacy-(\d+\.\d+\.\d+)$");
    internal readonly string Root;
    internal string Versions { get { return Path.Combine(Root, "versions"); } }
    private string StateFile { get { return Path.Combine(Root, "active.txt"); } }
    internal string Manager { get { return Path.Combine(Root, ManagerName); } }

    internal WindowsInstallState()
    {
        string local = Environment.GetEnvironmentVariable("LOCALAPPDATA");
        if (String.IsNullOrEmpty(local) || !Path.IsPathRooted(local))
            throw new IOException("找不到本机用户应用目录。");
        Root = Path.GetFullPath(Path.Combine(local, "Programs", "PVI"));
        AssertPlain(Root);
        AssertPlain(Versions);
    }

    internal static void AssertPlain(string path)
    {
        if ((Directory.Exists(path) || File.Exists(path)) &&
            (File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
            throw new IOException("安装路径不能是链接：" + path);
    }

    internal IDisposable Lock()
    {
        string name;
        using (SHA256 hash = SHA256.Create())
            name = BitConverter.ToString(hash.ComputeHash(System.Text.Encoding.UTF8.GetBytes(Root.ToUpperInvariant())));
        return new InstallLock("Local\\VistaraPvi-" + name);
    }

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

    internal void Register(string version)
    {
        string folder = LinkFolder;
        AssertPlain(folder);
        Directory.CreateDirectory(folder);
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
        Shortcut(shell, folder, Product, "--desktop");
        Shortcut(shell, folder, "Vistara-pvi Web", "--web");
        Shortcut(shell, folder, "Vistara-pvi 安装维护", "--maintenance");
        using (RegistryKey key = Registry.CurrentUser.CreateSubKey(UninstallKey))
        {
            key.SetValue("DisplayName", Product);
            key.SetValue("DisplayVersion", version);
            key.SetValue("InstallLocation", Root);
            key.SetValue("DisplayIcon", Manager + ",0");
            key.SetValue("UninstallString", "\"" + Manager + "\" --uninstall");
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
        foreach (var name in new[] { Product, "Vistara-pvi Web", "Vistara-pvi 安装维护" })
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
                DeleteTree(file);
        }
        File.Delete(manifest);
    }

    private static void RemoveEmpty(string directory)
    {
        if ((File.GetAttributes(directory) & FileAttributes.ReparsePoint) != 0) return;
        foreach (var child in Directory.GetDirectories(directory)) RemoveEmpty(child);
        if (Directory.GetFileSystemEntries(directory).Length == 0) Directory.Delete(directory);
    }

    internal void Uninstall()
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
        File.Delete(StateFile);
        Unregister();
    }

    internal static void DeleteTree(string path)
    {
        var attributes = File.GetAttributes(path);
        if ((attributes & FileAttributes.Directory) != 0)
        {
            if ((attributes & FileAttributes.ReparsePoint) == 0)
                foreach (var child in Directory.GetFileSystemEntries(path)) DeleteTree(child);
            Directory.Delete(path, false);
        }
        else
        {
            if ((attributes & (FileAttributes.ReparsePoint | FileAttributes.ReadOnly)) == FileAttributes.ReadOnly)
                File.SetAttributes(path, attributes & ~FileAttributes.ReadOnly);
            File.Delete(path);
        }
    }
}
