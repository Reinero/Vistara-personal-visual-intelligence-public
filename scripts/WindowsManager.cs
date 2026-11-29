using System;
using System.IO;
using System.Windows.Forms;

internal static class WindowsManager
{
    [STAThread]
    private static int Main(string[] args)
    {
        bool quiet = args.Length == 2 && args[1] == "--quiet";
        if (args.Length != 1 && !quiet) return 2;
        try
        {
            var state = new WindowsInstallState();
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
                        if (!quiet && MessageBox.Show(
                            "移除本安装器管理的应用版本和快捷方式？图库、原图、配置和模型会保留。",
                            WindowsInstallState.Product, MessageBoxButtons.OKCancel, MessageBoxIcon.Question
                        ) != DialogResult.OK) return 0;
                        state.Uninstall();
                        if (!quiet) MessageBox.Show("应用已卸载。图库、原图、配置和模型已保留。", WindowsInstallState.Product);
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
}
