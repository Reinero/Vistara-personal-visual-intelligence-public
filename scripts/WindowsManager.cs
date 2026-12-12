using System;
using System.IO;
using System.Drawing;
using System.Windows.Forms;

internal static class WindowsManager
{
    [STAThread]
    private static int Main(string[] args)
    {
        string exe = Application.ExecutablePath;
        if (args.Length == 3 && args[0] == "--finish-uninstall" &&
            String.Equals(Path.GetDirectoryName(exe), Path.GetTempPath().TrimEnd(Path.DirectorySeparatorChar),
                          StringComparison.OrdinalIgnoreCase) &&
            System.Text.RegularExpressions.Regex.IsMatch(Path.GetFileName(exe), @"^PVI-uninstall-worker-[a-f0-9]{32}\.exe$"))
        {
            try
            {
                new WindowsInstallState(args[2]).FinishLauncherCleanup(exe, Int32.Parse(args[1]));
                return 0;
            }
            catch (Exception error)
            {
                Console.Error.WriteLine(error.Message);
                return 1;
            }
        }
        if (args.Length == 0 && String.Equals(Path.GetFileName(exe), WindowsInstallState.UninstallerName,
                                               StringComparison.OrdinalIgnoreCase))
            args = new[] { "--uninstall" };
        bool quiet = args.Length == 2 && args[1] == "--quiet";
        if (args.Length != 1 && !quiet) return 2;
        try
        {
            var state = new WindowsInstallState(Path.GetDirectoryName(exe));
            string action = args[0];
            if (action == "--maintenance")
            {
                var choice = MessageBox.Show(
                    "选择「是」切回上一个版本。「否」进入卸载确认。图库和原图会保留。",
                    WindowsInstallState.Product, MessageBoxButtons.YesNoCancel, MessageBoxIcon.Question);
                if (choice == DialogResult.Cancel) return 0;
                action = choice == DialogResult.Yes ? "--rollback" : "--uninstall";
            }

            using (state.Lock())
            {
                switch (action)
                {
                    case "--desktop":
                    case "--web":
                        state.Launch(action == "--web");
                        break;
                    case "--pixai":
                        var active = state.Read()[0];
                        if (!state.Ready(active)) throw new IOException("请先安装 Vistara-pvi。");
                        var app = state.App(active);
                        System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo {
                            FileName = WindowsInstallState.Python(app, true),
                            Arguments = "-m scripts.install_pixai",
                            WorkingDirectory = app,
                            UseShellExecute = false,
                            CreateNoWindow = true
                        });
                        break;
                    case "--rollback":
                        var versions = state.Read();
                        if (!state.Ready(versions[1])) throw new IOException("没有可回退的已安装版本。");
                        state.EnsureNotInUse(state.App(versions[0]));
                        // The target Core checks schema on launch. Never downgrade a live database.
                        if (!quiet && MessageBox.Show(
                            "切回上一个程序版本？如果旧版无法读取现有图库，请使用升级前备份恢复到独立目录。现有图库文件会保留。",
                            WindowsInstallState.Product, MessageBoxButtons.OKCancel, MessageBoxIcon.Question
                        ) != DialogResult.OK) return 0;
                        state.Activate(versions[1], versions[0]);
                        if (!quiet) MessageBox.Show("程序版本已切换。请重新打开应用。", WindowsInstallState.Product);
                        break;
                    case "--uninstall":
                        bool removeConfig = false;
                        bool removeModels = false;
                        if (!quiet && !ConfirmUninstall(out removeConfig, out removeModels)) return 0;
                        state.Uninstall(removeConfig, removeModels);
                        state.ScheduleLauncherCleanup(exe);
                        if (!quiet) MessageBox.Show(
                            "程序已卸载。图库和原图已保留。卸载窗口关闭后会移除维护程序。",
                            WindowsInstallState.Product);
                        break;
                    default: return 2;
                }
            }
            return 0;
        }
        catch (Exception error)
        {
            if (quiet) Console.Error.WriteLine(error.Message);
            else MessageBox.Show(error.Message, WindowsInstallState.Product, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
    private static bool ConfirmUninstall(out bool removeConfig, out bool removeModels)
    {
        using (var dialog = new Form {
            Text = "卸载 Vistara-pvi", StartPosition = FormStartPosition.CenterScreen,
            ClientSize = new Size(520, 206), FormBorderStyle = FormBorderStyle.FixedDialog,
            MaximizeBox = false, MinimizeBox = false, Font = SystemFonts.MessageBoxFont,
        })
        {
            var note = new Label {
                Text = "程序将被移除。图库数据库、原图及安装前已有文件会保留。",
                Bounds = new Rectangle(20, 16, 480, 48),
            };
            var config = new CheckBox {
                Text = "删除本安装新增的配置", Checked = true, FlatStyle = FlatStyle.System,
                Bounds = new Rectangle(20, 68, 480, 28),
            };
            var models = new CheckBox {
                Text = "删除本安装新增的模型及对应环境", Checked = true, FlatStyle = FlatStyle.System,
                Bounds = new Rectangle(20, 102, 480, 28),
            };
            var remove = new Button {
                Text = "卸载", DialogResult = DialogResult.OK,
                Bounds = new Rectangle(319, 151, 84, 30),
            };
            var cancel = new Button {
                Text = "取消", DialogResult = DialogResult.Cancel,
                Bounds = new Rectangle(416, 151, 84, 30),
            };
            dialog.Controls.AddRange(new Control[] { note, config, models, remove, cancel });
            dialog.CancelButton = cancel;
            dialog.AcceptButton = cancel;
            bool confirmed = dialog.ShowDialog() == DialogResult.OK;
            removeConfig = config.Checked;
            removeModels = models.Checked;
            return confirmed;
        }
    }
}
