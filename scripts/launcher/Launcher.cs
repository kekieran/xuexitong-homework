// 学习通作业助手启动器：双击即启动，不显示命令行窗口。
// 它只做两件事：
//   1. 在后台运行 scripts\portable.ps1 -Mode start（准备运行环境并启动助手，助手会自己打开窗口）；
//   2. 启动较慢时（比如第一次准备运行环境）显示一个小的「正在启动」窗口，失败时用对话框说明原因。
// 构建方法见同目录 build.ps1（只用 Windows 自带的 .NET Framework 编译器）。
using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

[assembly: AssemblyTitle("学习通作业助手")]
[assembly: AssemblyProduct("学习通作业助手")]
[assembly: AssemblyDescription("学习通作业助手启动器")]
[assembly: AssemblyVersion("1.0.0.0")]
[assembly: AssemblyFileVersion("1.0.0.0")]

static class Launcher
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
        string exe = Application.ExecutablePath;
        string root = Path.GetDirectoryName(exe);
        if (Cleanup.IsIncomplete(Cleanup.Normalize(root)))
        {
            AskCleanup(Cleanup.Normalize(root));
            return 1;
        }
        string script = Path.Combine(root, "scripts", "portable.ps1");
        if (!File.Exists(script))
        {
            Fail("找不到 scripts\\portable.ps1。\n请把整个文件夹完整解压后，再双击「" + AppName + "」。");
            return 1;
        }
        bool firstRun = !File.Exists(Path.Combine(root, ".venv", ".homework-environment.json"));

        string powershell = Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0\powershell.exe");
        var info = new ProcessStartInfo(powershell,
            "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File \"" + script + "\" -Mode start");
        info.WorkingDirectory = root;
        info.UseShellExecute = false;
        info.CreateNoWindow = true;
        info.RedirectStandardOutput = true;
        info.RedirectStandardError = true;

        var output = new StringBuilder();
        Process process;
        try
        {
            process = Process.Start(info);
        }
        catch (Exception error)
        {
            Fail("无法启动 Windows PowerShell：" + error.Message);
            return 1;
        }
        DataReceivedEventHandler collect = (s, e) => { if (e.Data != null) lock (output) output.AppendLine(e.Data); };
        process.OutputDataReceived += collect;
        process.ErrorDataReceived += collect;
        process.BeginOutputReadLine();
        process.BeginErrorReadLine();

        // 一秒多还没结束才显示「正在启动」，平时一闪而过的启动不打扰。
        if (!process.WaitForExit(1200))
            ShowSplashUntilExit(process, firstRun);
        // 只等进程本身结束：不带参数的 WaitForExit() 还会等输出管道关闭，
        // 若有子进程继承了管道就会一直等下去。
        while (!process.WaitForExit(500)) { }
        Thread.Sleep(150);

        if (process.ExitCode != 0)
        {
            string text;
            lock (output) text = output.ToString().Trim();
            Fail(Explain(text));
            return process.ExitCode;
        }
        return 0;
    }

    static void ShowSplashUntilExit(Process process, bool firstRun)
    {
        var form = new Form();
        // 按屏幕缩放（125%、150%…）放大窗口和控件，文字不会被截掉。
        form.AutoScaleDimensions = new SizeF(96F, 96F);
        form.AutoScaleMode = AutoScaleMode.Dpi;
        form.Text = AppName;
        form.FormBorderStyle = FormBorderStyle.FixedDialog;
        form.MaximizeBox = false;
        form.MinimizeBox = false;
        form.StartPosition = FormStartPosition.CenterScreen;
        form.ClientSize = new Size(380, 128);
        form.BackColor = Color.FromArgb(250, 249, 245);
        form.Font = new Font("Microsoft YaHei UI", 9.5f);
        form.ShowInTaskbar = true;
        try { form.Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }

        var title = new Label();
        title.Text = "正在启动学习通作业助手…";
        title.Font = new Font("Microsoft YaHei UI", 11f, FontStyle.Bold);
        title.ForeColor = Color.FromArgb(31, 30, 29);
        title.AutoSize = true;
        title.Location = new Point(22, 18);

        var detail = new Label();
        detail.Text = firstRun ? "第一次启动需要准备运行环境，大约一分钟，请稍候。" : "马上就好。";
        detail.ForeColor = Color.FromArgb(87, 82, 74);
        detail.AutoSize = true;
        detail.MaximumSize = new Size(334, 0);  // 太长时换行
        detail.Location = new Point(23, 48);

        var bar = new ProgressBar();
        bar.Style = ProgressBarStyle.Marquee;
        bar.MarqueeAnimationSpeed = 30;
        bar.Location = new Point(24, 98);
        bar.Size = new Size(332, 10);

        form.Controls.Add(title);
        form.Controls.Add(detail);
        form.Controls.Add(bar);

        var timer = new System.Windows.Forms.Timer();
        timer.Interval = 200;
        timer.Tick += (s, e) => { if (process.HasExited) { timer.Stop(); form.Close(); } };
        form.Shown += (s, e) => timer.Start();
        // 等待中关掉这个小窗口不影响启动，只是不再显示进度。
        Application.Run(form);
    }

    static string Explain(string output)
    {
        if (output.Contains("Python 3.10-3.14 is required"))
            return "需要先安装 64 位 Python（3.10 到 3.14 之间的版本）。\n\n已为你打开 Python 官方下载页面。安装时请勾选「Add python.exe to PATH」，装好后再双击「" + AppName + "」。";
        if (output.Contains("Another installation/startup is preparing"))
            return "助手还在准备中（第一次启动可能需要一两分钟），请稍候，窗口会自动出现。";
        if (output.Contains("Python environment is still in use"))
            return "上一次的助手还没有完全退出。请等几秒后再双击「" + AppName + "」。";
        string tail = output.Length > 1200 ? "…" + output.Substring(output.Length - 1200) : output;
        return "启动失败。\n\n" + (tail.Length > 0 ? tail : "没有收到错误信息。") +
               "\n\n可以双击文件夹里的「启动学习通作业助手.cmd」查看完整信息。";
    }

    // 文件夹运行过但程序文件不全：多半是之前删除文件夹时有文件正被占用，只删掉了一部分。
    static void AskCleanup(string root)
    {
        string question =
            "「" + AppName + "」所在的文件夹不完整，可能是之前删除时有文件正被占用，没有删干净。\n\n" +
            "要现在把它删干净吗？会关闭助手和它打开的浏览器窗口，并删除下面这整个文件夹和里面的所有文件（包括账号和作业记录）。\n\n" +
            "如果这是刚下载的助手，请选「否」，然后把压缩包完整解压后再打开。\n\n文件夹：" + root;
        if (MessageBox.Show(question, AppName, MessageBoxButtons.YesNo, MessageBoxIcon.Warning,
                            MessageBoxDefaultButton.Button2) == DialogResult.Yes)
            Cleanup.StartWorker(root);
    }

    static void Fail(string message)
    {
        MessageBox.Show(message, AppName, MessageBoxButtons.OK, MessageBoxIcon.Warning);
    }
}
