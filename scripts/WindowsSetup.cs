using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Windows.Forms;

internal static class WindowsSetup
{
    [STAThread]
    private static int Main(string[] args)
    {
        bool quiet = args.Length == 1 && args[0] == "--quiet";
        if (args.Length != 0 && !quiet) return 2;
        if (!quiet && MessageBox.Show(
            "Install Personal Visual Intelligence for this user?\n\n" +
            "Setup needs Internet access to install Python and download about 710 MB of model files.",
            "Install Personal Visual Intelligence", MessageBoxButtons.OKCancel, MessageBoxIcon.Question
        ) != DialogResult.OK) return 0;

        try
        {
            string local = Environment.GetEnvironmentVariable("LOCALAPPDATA");
            if (String.IsNullOrEmpty(local) || !Path.IsPathRooted(local))
                throw new InvalidOperationException("LOCALAPPDATA is unavailable.");
            string parent = Path.GetFullPath(Path.Combine(local, "Programs", "PVI"));
            Directory.CreateDirectory(parent);
            string app = Path.Combine(parent, ReleaseIdentity.Version);
            InstallFiles(parent, app);
            InstallRuntime(app);
            if (!quiet)
            {
                string python = Path.Combine(app, ".venv", "Scripts", "pythonw.exe");
                CreateShortcut(app, python);
                Process.Start(new ProcessStartInfo(python, ".") { WorkingDirectory = app, UseShellExecute = false });
            }
            return 0;
        }
        catch (Exception error)
        {
            if (quiet) Console.Error.WriteLine(error.Message);
            else MessageBox.Show(error.Message, "PVI installation failed", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    private static void InstallFiles(string parent, string app)
    {
        string stamp = Path.Combine(app, ".pvi-release");
        if (Directory.Exists(app))
        {
            if (File.Exists(stamp) && File.ReadAllText(stamp) == ReleaseIdentity.Revision) return;
            throw new IOException("The target folder contains a different installation: " + app);
        }
        string staging = Path.Combine(parent, ".setup-" + Guid.NewGuid());
        Directory.CreateDirectory(staging);
        try
        {
            using (Stream payload = Assembly.GetExecutingAssembly().GetManifestResourceStream("PVI.Payload.zip"))
            using (ZipArchive zip = new ZipArchive(payload, ZipArchiveMode.Read))
            {
                string prefix = staging + Path.DirectorySeparatorChar;
                foreach (ZipArchiveEntry entry in zip.Entries)
                {
                    string path = Path.GetFullPath(Path.Combine(staging, entry.FullName));
                    if (!path.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                        throw new InvalidDataException("Invalid installer archive entry.");
                    if (entry.Name.Length == 0) Directory.CreateDirectory(path);
                    else
                    {
                        Directory.CreateDirectory(Path.GetDirectoryName(path));
                        using (Stream source = entry.Open())
                        using (FileStream target = new FileStream(path, FileMode.CreateNew))
                            source.CopyTo(target);
                    }
                }
            }
            File.WriteAllText(Path.Combine(staging, ".pvi-release"), ReleaseIdentity.Revision);
            Directory.Move(staging, app);
        }
        finally
        {
            // Only the unique staging sibling created above is eligible for cleanup.
            if (Directory.Exists(staging)) Directory.Delete(staging, true);
        }
    }

    private static void InstallRuntime(string app)
    {
        string powershell = Path.Combine(Environment.SystemDirectory, "WindowsPowerShell", "v1.0", "powershell.exe");
        string log = Path.Combine(app, "setup.log");
        var command = new ProcessStartInfo(
            powershell, "-NoProfile -ExecutionPolicy Bypass -File scripts\\install_windows.ps1 -LogPath \"" + log + "\""
        ) { WorkingDirectory = app, UseShellExecute = false };
        using (Process process = Process.Start(command))
        {
            process.WaitForExit();
            if (process.ExitCode != 0)
                throw new InvalidOperationException(
                    "Runtime or model setup failed (exit " + process.ExitCode + "). " +
                    "See " + log + ", then run this setup again to retry."
                );
        }
    }

    private static void CreateShortcut(string app, string python)
    {
        string programs = Environment.GetFolderPath(Environment.SpecialFolder.Programs);
        if (String.IsNullOrEmpty(programs))
            throw new IOException("Cannot locate the Start menu Programs folder.");
        string path = Path.Combine(programs, "Personal Visual Intelligence.lnk");
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
        dynamic link = shell.CreateShortcut(path);
        link.TargetPath = python;
        link.Arguments = ".";
        link.WorkingDirectory = app;
        link.Description = "Open Personal Visual Intelligence";
        link.Save();
    }
}
