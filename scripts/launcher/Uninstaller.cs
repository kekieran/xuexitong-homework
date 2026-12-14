// 学习通作业助手卸载器：关闭助手和它打开的浏览器窗口，再删除整个助手文件夹。
// 清理逻辑在 Cleanup.cs，和启动器共用。构建方法见同目录 build.ps1。
using System;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Windows.Forms;

[assembly: AssemblyTitle("卸载学习通作业助手")]
[assembly: AssemblyProduct("学习通作业助手")]
[assembly: AssemblyDescription("学习通作业助手卸载器")]
[assembly: AssemblyVersion("1.0.0.0")]
[assembly: AssemblyFileVersion("1.0.0.0")]

static class Uninstaller
{
    const string AppName = "学习通作业助手";

    [DllImport("user32.dll")]
    static extern bool SetProcessDPIAware();

    [STAThread]
    static int Main(string[] args)
    {
        try { SetProcessDPIAware(); } catch { }
        Application.EnableVisualStyles();
        if (args.Length > 0 && args[0] == Cleanup.WorkerFlag)
            return Cleanup.RunWorker(args);

        string root = Cleanup.Normalize(Path.GetDirectoryName(Application.ExecutablePath));
        string problem = Cleanup.CheckRoot(root);
        if (problem != null)
        {
            MessageBox.Show(problem, AppName, MessageBoxButtons.OK, MessageBoxIcon.Warning);
            return 1;
        }
        string question =
            "确定要卸载" + AppName + "吗？\n\n" +
            "• 会关闭助手，以及助手自己打开的浏览器窗口（你平时用的浏览器不受影响）；\n" +
            "• 会删除下面这整个文件夹和里面的所有文件，包括账号、登录信息、作业记录和答案草稿，删除后无法恢复。\n\n" +
            "文件夹：" + root;
        if (MessageBox.Show(question, "卸载" + AppName, MessageBoxButtons.YesNo, MessageBoxIcon.Warning,
                            MessageBoxDefaultButton.Button2) != DialogResult.Yes)
            return 0;
        return Cleanup.StartWorker(root) ? 0 : 1;
    }
}
