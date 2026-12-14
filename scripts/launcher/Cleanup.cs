// 卸载器和启动器共用的清理逻辑：
//   1. 结束这个文件夹里的助手进程，以及助手自己打开的浏览器（按命令行里的本文件夹路径识别，
//      用户平时用的浏览器命令行里没有这个路径，不会被关掉）；
//   2. 删除整个助手文件夹；
//   3. 有文件删不掉时，查出是哪个程序占着它，让用户关掉后重试。
// 正在运行的 exe 删不掉自己，所以真正的清理由复制到临时目录的副本完成（见 StartWorker）。
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Management;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

static class Cleanup
{
    public const string WorkerFlag = "--cleanup-worker";
    const string AppName = "学习通作业助手";
    const string UninstallerName = "卸载学习通作业助手";

    // 入口文件最后删：前面还有文件没删掉时保留它们，用户之后还能再双击卸载器或启动器来清理。
    static readonly string[] EntryNames = { "启动学习通作业助手.cmd", "学习通作业助手.exe", UninstallerName + ".exe" };

    static readonly HashSet<string> BrowserNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
        "msedge.exe", "chrome.exe", "brave.exe", "vivaldi.exe", "chromium.exe", "opera.exe", "opera_gx.exe",
    };
    // 这些宿主进程的命令行里出现本文件夹路径时，说明它们正在运行助手的脚本。
    static readonly HashSet<string> HostNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
        "python.exe", "pythonw.exe", "py.exe", "pyw.exe", "powershell.exe", "pwsh.exe", "cmd.exe",
    };

    // ---------- 文件夹检查 ----------

    static string P(string root, params string[] parts)
    {
        string path = root;
        foreach (string part in parts) path = Path.Combine(path, part);
        return path;
    }

    public static string Normalize(string root)
    {
        string full = Path.GetFullPath(root);
        return full.Length > 3 ? full.TrimEnd('\\') : full;
    }

    static bool HasAppFiles(string root)
    {
        return File.Exists(P(root, "scripts", "portable.ps1")) && File.Exists(P(root, "src", "homework_app.py"));
    }

    // 只有运行过的助手文件夹才会有这些。
    static bool HasRuntimeTraces(string root)
    {
        return File.Exists(P(root, ".venv", ".homework-environment.json")) || Directory.Exists(P(root, "data"));
    }

    // 要删除整个文件夹，所以必须确认这里确实是助手文件夹。
    static bool LooksLikeApp(string root)
    {
        return File.Exists(P(root, "scripts", "portable.ps1")) || File.Exists(P(root, "src", "homework_app.py")) ||
               File.Exists(P(root, "ui", "ui.html")) || Directory.Exists(P(root, "vendor", "wheels")) ||
               HasRuntimeTraces(root);
    }

    /// <summary>运行过、但程序文件已经缺了：多半是之前删除时有文件被占用，只删掉了一部分。</summary>
    public static bool IsIncomplete(string root)
    {
        return !HasAppFiles(root) && HasRuntimeTraces(root) && !IsProtectedFolder(root);
    }

    // 桌面、下载、用户目录、磁盘根目录等：助手被直接解压到这些地方时，删除"整个文件夹"会删掉用户的其他文件。
    static bool IsProtectedFolder(string root)
    {
        if (string.Equals(root, Path.GetPathRoot(root), StringComparison.OrdinalIgnoreCase)) return true;
        var folders = new List<string>();
        foreach (Environment.SpecialFolder folder in new[] {
            Environment.SpecialFolder.UserProfile, Environment.SpecialFolder.Desktop,
            Environment.SpecialFolder.DesktopDirectory, Environment.SpecialFolder.CommonDesktopDirectory,
            Environment.SpecialFolder.MyDocuments, Environment.SpecialFolder.Windows,
            Environment.SpecialFolder.System, Environment.SpecialFolder.ProgramFiles,
            Environment.SpecialFolder.ProgramFilesX86, Environment.SpecialFolder.ApplicationData,
            Environment.SpecialFolder.LocalApplicationData })
        {
            try { folders.Add(Environment.GetFolderPath(folder)); } catch { }
        }
        try
        {
            string profile = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
            folders.Add(Path.Combine(profile, "Downloads"));
            folders.Add(Path.Combine(profile, "Desktop"));
            folders.Add(Path.Combine(profile, "OneDrive"));
            folders.Add(Path.Combine(profile, "OneDrive", "Desktop"));
            folders.Add(Path.GetTempPath());
        }
        catch { }
        foreach (string folder in folders)
        {
            if (string.IsNullOrEmpty(folder)) continue;
            try
            {
                if (string.Equals(Normalize(folder), root, StringComparison.OrdinalIgnoreCase)) return true;
            }
            catch { }
        }
        return false;
    }

    /// <summary>不能在这里卸载时返回原因，可以卸载时返回 null。</summary>
    public static string CheckRoot(string root)
    {
        if (IsProtectedFolder(root))
            return "「" + UninstallerName + "」现在位于「" + root + "」，这不是单独的助手文件夹。\n\n" +
                   "为了不误删你的其他文件，不会在这里删除任何东西。请把助手放在单独的文件夹里。";
        if (!LooksLikeApp(root))
            return "这个文件夹里找不到" + AppName + "，没有需要卸载的内容。\n\n文件夹：" + root;
        return null;
    }

    // ---------- 启动清理副本 ----------

    /// <summary>把当前 exe 复制到临时目录并从那里运行清理，这样文件夹里的 exe 也能被删掉。</summary>
    public static bool StartWorker(string root)
    {
        try
        {
            string copy = Path.Combine(Path.GetTempPath(), "xxt-cleanup-" + Guid.NewGuid().ToString("N") + ".exe");
            File.Copy(Application.ExecutablePath, copy);
            var info = new ProcessStartInfo(copy,
                WorkerFlag + " \"" + root + "\" " + Process.GetCurrentProcess().Id.ToString());
            info.UseShellExecute = false;
            info.WorkingDirectory = Path.GetTempPath();
            Process.Start(info);
            return true;
        }
        catch (Exception error)
        {
            Warn("无法开始清理：" + error.Message);
            return false;
        }
    }

    // ---------- 清理副本 ----------

    public static int RunWorker(string[] args)
    {
        try
        {
            if (args.Length < 2) return 2;
            string root = Normalize(args[1]);
            int parent;
            if (args.Length > 2 && int.TryParse(args[2], out parent))
            {
                try { Process.GetProcessById(parent).WaitForExit(10000); } catch { }
            }
            string problem = CheckRoot(root);
            if (problem != null)
            {
                Warn(problem);
                return 1;
            }
            while (true)
            {
                Result result = null;
                try { RunWithProgress(() => result = Remove(root)); }
                catch (Exception error)
                {
                    Warn("清理时出错：" + error.Message);
                    return 1;
                }
                if (result.Remaining.Count == 0)
                {
                    MessageBox.Show(AppName + "已卸载，整个文件夹已删除。", AppName, MessageBoxButtons.OK, MessageBoxIcon.Information);
                    return 0;
                }
                string text = "还有 " + result.Remaining.Count + " 个文件或文件夹没删掉：\n" + Preview(result.Remaining);
                text += result.Lockers.Count > 0
                    ? "\n\n它们正被这些程序占用：" + string.Join("、", result.Lockers.ToArray()) + "\n请先关闭这些程序，然后点「重试」。"
                    : "\n\n可能有程序正在使用它们。请关闭正在打开这个文件夹的窗口或程序，然后点「重试」。";
                text += "\n\n点「取消」也可以，之后再双击文件夹里的「" + UninstallerName + "」继续清理。";
                if (MessageBox.Show(text, AppName, MessageBoxButtons.RetryCancel, MessageBoxIcon.Warning) != DialogResult.Retry)
                    return 1;
            }
        }
        finally
        {
            DeleteSelfLater();
        }
    }

    class Result
    {
        public List<string> Remaining = new List<string>();
        public List<string> Lockers = new List<string>();
    }

    static Result Remove(string root)
    {
        var result = new Result();
        var failed = new List<string>();
        for (int round = 0; round < 3; round++)
        {
            StopProcesses(root);
            failed.Clear();
            foreach (string item in ItemsBeforeEntries(root)) DeleteWithRetry(item, failed);
            if (failed.Count == 0) break;
            Thread.Sleep(800);
        }
        if (failed.Count == 0)
        {
            foreach (string name in EntryNames) DeleteWithRetry(P(root, name), failed);
        }
        if (failed.Count == 0) DeleteWithRetry(root, failed);  // 最后删文件夹本身
        result.Remaining.AddRange(failed);
        if (failed.Count > 0) result.Lockers.AddRange(FindLockers(failed));
        return result;
    }

    // 文件夹里除入口文件以外的全部内容。
    static IEnumerable<string> ItemsBeforeEntries(string root)
    {
        string[] entries;
        try { entries = Directory.GetFileSystemEntries(root); } catch { entries = new string[0]; }
        foreach (string entry in entries)
        {
            if (Array.IndexOf(EntryNames, Path.GetFileName(entry)) < 0) yield return entry;
        }
    }

    static string Preview(List<string> items)
    {
        var lines = new StringBuilder();
        for (int i = 0; i < items.Count && i < 6; i++) lines.AppendLine("  " + items[i]);
        if (items.Count > 6) lines.AppendLine("  …共 " + items.Count + " 项");
        return lines.ToString().TrimEnd();
    }

    // ---------- 结束进程 ----------

    class ProcessEntry
    {
        public int Id;
        public string Name, ExecutablePath, CommandLine;
    }

    static List<ProcessEntry> ListProcesses()
    {
        var list = new List<ProcessEntry>();
        try
        {
            using (var searcher = new ManagementObjectSearcher(
                "SELECT ProcessId, Name, ExecutablePath, CommandLine FROM Win32_Process"))
            using (var results = searcher.Get())
            {
                foreach (ManagementBaseObject item in results)
                {
                    using (item)
                    {
                        list.Add(new ProcessEntry {
                            Id = Convert.ToInt32(item["ProcessId"]),
                            Name = item["Name"] as string ?? "",
                            ExecutablePath = item["ExecutablePath"] as string,
                            CommandLine = item["CommandLine"] as string,
                        });
                    }
                }
            }
        }
        catch
        {
            // WMI 不可用时退回到只看程序路径。
            foreach (Process process in Process.GetProcesses())
            {
                string path = null;
                try { path = process.MainModule.FileName; } catch { }
                list.Add(new ProcessEntry { Id = process.Id, Name = process.ProcessName + ".exe", ExecutablePath = path });
                process.Dispose();
            }
        }
        return list;
    }

    static bool Contains(string text, string value)
    {
        return text != null && text.IndexOf(value, StringComparison.OrdinalIgnoreCase) >= 0;
    }

    static bool BelongsToApp(ProcessEntry entry, string prefix)
    {
        if (entry.ExecutablePath != null && entry.ExecutablePath.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
            return true;  // 例如 .venv 里的 python、Playwright 自带的 node
        if ((BrowserNames.Contains(entry.Name) || HostNames.Contains(entry.Name)) && Contains(entry.CommandLine, prefix))
            return true;  // 助手的浏览器（--user-data-dir 在 data 里），或正在运行助手脚本的 python/PowerShell
        return false;
    }

    static void StopProcesses(string root)
    {
        string prefix = root + "\\";
        int self = Process.GetCurrentProcess().Id;
        for (int round = 0; round < 3; round++)
        {
            var targets = new List<ProcessEntry>();
            foreach (ProcessEntry entry in ListProcesses())
                if (entry.Id != self && BelongsToApp(entry, prefix)) targets.Add(entry);
            if (targets.Count == 0) return;
            // 先结束助手本身，免得它在浏览器被关掉后又把浏览器打开。
            targets.Sort((a, b) => BrowserNames.Contains(a.Name).CompareTo(BrowserNames.Contains(b.Name)));
            foreach (ProcessEntry entry in targets)
            {
                try
                {
                    using (Process process = Process.GetProcessById(entry.Id))
                    {
                        process.Kill();
                        process.WaitForExit(5000);
                    }
                }
                catch { }  // 已经退出，或没有权限
            }
            Thread.Sleep(300);
        }
    }

    // ---------- 删除文件 ----------

    const uint InvalidAttributes = 0xFFFFFFFF;
    const uint AttributeReadOnly = 0x1;
    const uint AttributeDirectory = 0x10;
    const uint AttributeReparsePoint = 0x400;
    // 重解析标记里的"名称代理"位：目录链接、符号链接都有这一位，OneDrive 等云文件夹没有。
    const uint ReparseTagNameSurrogate = 0x20000000;

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct FindData
    {
        public uint Attributes;
        public System.Runtime.InteropServices.ComTypes.FILETIME Created, Accessed, Written;
        public uint SizeHigh, SizeLow, Reserved0, Reserved1;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)] public string FileName;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 14)] public string AlternateFileName;
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern uint GetFileAttributesW(string path);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool SetFileAttributesW(string path, uint attributes);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool DeleteFileW(string path);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool RemoveDirectoryW(string path);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr FindFirstFileW(string pattern, out FindData data);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool FindNextFileW(IntPtr handle, out FindData data);
    [DllImport("kernel32.dll")]
    static extern bool FindClose(IntPtr handle);

    // 浏览器配置目录里的路径可能超过 260 个字符，加 \\?\ 前缀后 Windows 不再限制长度。
    static string Long(string path)
    {
        if (path.StartsWith(@"\\?\")) return path;
        if (path.StartsWith(@"\\")) return @"\\?\UNC\" + path.Substring(2);
        return @"\\?\" + path;
    }

    static void DeleteWithRetry(string path, List<string> failed)
    {
        // 杀毒软件、搜索索引会短暂打开文件，稍等再试通常就能删掉。
        for (int attempt = 0; attempt < 5; attempt++)
        {
            var errors = new List<string>();
            DeleteTree(path, errors);
            if (errors.Count == 0) return;
            if (attempt == 4)
            {
                failed.AddRange(errors);
                return;
            }
            Thread.Sleep(400);
        }
    }

    // 是目录链接或符号链接：只删链接本身，绝不进入它指向的地方。
    static bool IsLink(string longPath, uint attributes)
    {
        if ((attributes & AttributeReparsePoint) == 0) return false;
        FindData data;
        IntPtr handle = FindFirstFileW(longPath, out data);
        if (handle == new IntPtr(-1)) return true;  // 判断不了时按链接处理，更安全
        FindClose(handle);
        return (data.Reserved0 & ReparseTagNameSurrogate) != 0;
    }

    static void DeleteTree(string path, List<string> errors)
    {
        string longPath = Long(path);
        int before = errors.Count;
        uint attributes = GetFileAttributesW(longPath);
        if (attributes == InvalidAttributes) return;  // 已经不存在
        if ((attributes & AttributeReadOnly) != 0) SetFileAttributesW(longPath, attributes & ~AttributeReadOnly);
        bool directory = (attributes & AttributeDirectory) != 0;
        if (directory && !IsLink(longPath, attributes))
        {
            FindData data;
            IntPtr handle = FindFirstFileW(longPath + "\\*", out data);
            if (handle != new IntPtr(-1))
            {
                try
                {
                    do
                    {
                        if (data.FileName == "." || data.FileName == "..") continue;
                        DeleteTree(path + "\\" + data.FileName, errors);
                    } while (FindNextFileW(handle, out data));
                }
                finally { FindClose(handle); }
            }
        }
        bool ok = directory ? RemoveDirectoryW(longPath) : DeleteFileW(longPath);
        if (!ok && GetFileAttributesW(longPath) != InvalidAttributes && errors.Count == before)
            errors.Add(path);
    }

    // ---------- 查出占用文件的程序（Windows 重启管理器） ----------

    [StructLayout(LayoutKind.Sequential)]
    struct RmUniqueProcess
    {
        public int ProcessId;
        public System.Runtime.InteropServices.ComTypes.FILETIME StartTime;
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct RmProcessInfo
    {
        public RmUniqueProcess Process;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 256)] public string AppName;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 64)] public string ServiceName;
        public int ApplicationType, AppStatus, TSSessionId;
        [MarshalAs(UnmanagedType.Bool)] public bool Restartable;
    }

    [DllImport("rstrtmgr.dll", CharSet = CharSet.Unicode)]
    static extern int RmStartSession(out uint session, int flags, StringBuilder key);
    [DllImport("rstrtmgr.dll")]
    static extern int RmEndSession(uint session);
    [DllImport("rstrtmgr.dll", CharSet = CharSet.Unicode)]
    static extern int RmRegisterResources(uint session, uint fileCount, string[] files, uint appCount,
                                          RmUniqueProcess[] apps, uint serviceCount, string[] services);
    [DllImport("rstrtmgr.dll")]
    static extern int RmGetList(uint session, out uint needed, ref uint count, [In, Out] RmProcessInfo[] list, ref uint reasons);

    static List<string> FindLockers(List<string> paths)
    {
        var names = new List<string>();
        var files = new List<string>();
        foreach (string path in paths)
        {
            if (File.Exists(path)) files.Add(path);
            if (files.Count >= 64) break;
        }
        if (files.Count == 0) return names;
        uint session;
        if (RmStartSession(out session, 0, new StringBuilder(64)) != 0) return names;
        try
        {
            if (RmRegisterResources(session, (uint)files.Count, files.ToArray(), 0, null, 0, null) != 0) return names;
            uint needed, count = 0, reasons = 0;
            int status = RmGetList(session, out needed, ref count, null, ref reasons);
            if (status != 234 || needed == 0) return names;  // 234：需要更大的缓冲区，说明有占用者
            var list = new RmProcessInfo[needed];
            count = needed;
            if (RmGetList(session, out needed, ref count, list, ref reasons) != 0) return names;
            for (int i = 0; i < count; i++)
            {
                string name = list[i].AppName;
                if (string.IsNullOrWhiteSpace(name))
                {
                    try { using (Process process = Process.GetProcessById(list[i].Process.ProcessId)) name = process.ProcessName + ".exe"; }
                    catch { name = "进程 " + list[i].Process.ProcessId; }
                }
                if (!names.Contains(name)) names.Add(name);
            }
        }
        catch { }
        finally { RmEndSession(session); }
        return names;
    }

    // ---------- 界面 ----------

    static void RunWithProgress(Action work)
    {
        var form = new Form();
        form.AutoScaleDimensions = new SizeF(96F, 96F);
        form.AutoScaleMode = AutoScaleMode.Dpi;
        form.Text = AppName;
        form.FormBorderStyle = FormBorderStyle.FixedDialog;
        form.MaximizeBox = false;
        form.MinimizeBox = false;
        form.ControlBox = false;  // 清理到一半不让关
        form.StartPosition = FormStartPosition.CenterScreen;
        form.ClientSize = new Size(380, 110);
        form.BackColor = Color.FromArgb(250, 249, 245);
        form.Font = new Font("Microsoft YaHei UI", 9.5f);
        try { form.Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }

        var title = new Label();
        title.Text = "正在卸载学习通作业助手…";
        title.Font = new Font("Microsoft YaHei UI", 11f, FontStyle.Bold);
        title.ForeColor = Color.FromArgb(31, 30, 29);
        title.AutoSize = true;
        title.Location = new Point(22, 18);

        var bar = new ProgressBar();
        bar.Style = ProgressBarStyle.Marquee;
        bar.MarqueeAnimationSpeed = 30;
        bar.Location = new Point(24, 62);
        bar.Size = new Size(332, 14);

        form.Controls.Add(title);
        form.Controls.Add(bar);

        Exception failure = null;
        var thread = new Thread(() =>
        {
            try { work(); }
            catch (Exception error) { failure = error; }
            finally { try { form.BeginInvoke((Action)form.Close); } catch { } }
        });
        thread.IsBackground = true;
        form.Shown += (s, e) => thread.Start();
        Application.Run(form);
        thread.Join();
        if (failure != null) throw failure;
    }

    static void Warn(string message)
    {
        MessageBox.Show(message, AppName, MessageBoxButtons.OK, MessageBoxIcon.Warning);
    }

    // 临时目录里的副本退出后再删掉自己。
    static void DeleteSelfLater()
    {
        try
        {
            string self = Application.ExecutablePath;
            if (!Path.GetFileName(self).StartsWith("xxt-cleanup-", StringComparison.OrdinalIgnoreCase)) return;
            string powershell = Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0\powershell.exe");
            var info = new ProcessStartInfo(powershell,
                "-NoProfile -NonInteractive -WindowStyle Hidden -Command \"Start-Sleep -Seconds 3; Remove-Item -LiteralPath '" +
                self.Replace("'", "''") + "' -Force -ErrorAction SilentlyContinue\"");
            info.UseShellExecute = false;
            info.CreateNoWindow = true;
            Process.Start(info);
        }
        catch { }
    }
}
