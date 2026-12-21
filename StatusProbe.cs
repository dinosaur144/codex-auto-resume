using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.IO.Pipes;
using System.Linq;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using System.Web.Script.Serialization;

// One read-only snapshot. The caller persists the list and start time between checks.
internal sealed class StatusProbe
{
    private readonly DateTimeOffset started;
    private readonly string codexHome;
    private readonly HashSet<string> watched = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
    private readonly string pipe;
    private string anchor;

    private static int Main()
    {
        var utf8 = new UTF8Encoding(false, true);
        try
        {
            string line = new StreamReader(Console.OpenStandardInput(), utf8).ReadLine();
            if (String.IsNullOrWhiteSpace(line))
                throw new IOException("缺少监看参数。");
            var probe = new StatusProbe(Json.Parse(line));
            string result = Json.Serializer().Serialize(probe.Read());
            using (var output = new StreamWriter(Console.OpenStandardOutput(), utf8))
                output.WriteLine(result);
            return 0;
        }
        catch (Exception ex)
        {
            var error = ex.GetBaseException();
            string message = error is IOException || error is TimeoutException
                ? error.Message : "无法读取桌面任务状态，请检查监看参数和 Codex 版本。";
            if (error is UnauthorizedAccessException)
                message = "访问 Codex 桌面端被拒绝，请用相同的 Windows 用户和权限运行。";
            using (var output = new StreamWriter(Console.OpenStandardError(), utf8))
                output.WriteLine(message.Replace('\r', ' ').Replace('\n', ' '));
            return 1;
        }
    }

    private StatusProbe(Dictionary<string, object> session)
    {
        object stamp = Json.Property(session, "started");
        if (!(stamp is long || stamp is int) || Convert.ToInt64(stamp) < 0)
            throw new IOException("监看开始时间无效。");
        started = DateTimeOffset.FromUnixTimeMilliseconds(Convert.ToInt64(stamp));
        foreach (object value in Json.Array(session, "watched"))
        {
            string id = value as string;
            if (String.IsNullOrWhiteSpace(id))
                throw new IOException("监看的会话标识无效。");
            watched.Add(id);
        }
        string originalPipe = Json.NullableString(session, "pipe");
        pipe = Win32.FindCodexPipe();
        if (originalPipe != null && originalPipe != pipe)
            throw new IOException("Codex 已重新启动，请重新勾选关机选项。");
        string configured = Environment.GetEnvironmentVariable("CODEX_HOME");
        codexHome = String.IsNullOrWhiteSpace(configured)
            ? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".codex")
            : configured;
    }

    private object Snapshot(bool safe, string message)
    {
        return new { safe, message, watched = watched.ToArray(), pipe };
    }

    private object Read()
    {
        var rpc = new CodexReadOnlyRpc(pipe);
        Dictionary<string, object> page = FirstPage(rpc);
        var threads = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var seenCursors = new HashSet<string>();
        int active = 0;
        int errors = 0;
        while (true)
        {
            foreach (object entry in Json.Array(page, "threads"))
            {
                var thread = Json.Object(entry);
                string id = Json.String(thread, "id");
                string status = Json.String(thread, "status");
                if (Json.String(thread, "hostId") != "local" || Json.String(thread, "kind") != "codex")
                    throw new IOException("任务列表包含未知来源。");
                if (!threads.Add(id))
                    throw new IOException("检查期间任务列表发生变化，将在下次复查。");

                if (status == "active")
                    active++;
                else if (status == "systemError")
                    errors++;
                else if (status != "idle" && status != "notLoaded")
                    throw new IOException("Codex 返回了未知任务状态。");

                if (status == "active" || Json.Number(thread, "updatedAt") >= started.ToUnixTimeSeconds())
                    watched.Add(id);
            }

            string next = Json.NullableString(page, "nextCursor");
            if (next == null)
                break;
            if (!seenCursors.Add(next))
                throw new IOException("Codex 的任务列表分页重复。");
            page = ListPage(rpc, anchor, next);
        }

        if (threads.Count == 0)
            return Snapshot(false, "未读取到本机 Codex 会话。");
        if (errors != 0)
            return Snapshot(false, String.Format("有 {0} 个 Codex 会话发生系统错误。", errors));
        if (active != 0)
            return Snapshot(false, String.Format("还有 {0} 个 Codex 任务在运行或等待操作。", active));

        var unresolved = new List<string>();
        foreach (string id in watched)
        {
            var result = rpc.ReadLatestTurn(anchor, id);
            string status = GetTurnState(result, id, started, threads.Contains(id));
            if (status != null)
                unresolved.Add(status);
        }
        if (unresolved.Count != 0)
            return Snapshot(false, "仍有任务未完成（" + String.Join("、", unresolved.Distinct()) + "）。");

        return Snapshot(true, watched.Count == 0
            ? "本机 Codex 桌面会话均空闲。"
            : String.Format("已确认监看期间涉及的 {0} 个会话均已完成。", watched.Count));
    }

    internal static string GetTurnState(Dictionary<string, object> result, string id, DateTimeOffset started, bool visible)
    {
        var thread = Json.Object(Json.Property(result, "thread"));
        if (!String.Equals(Json.String(thread, "id"), id, StringComparison.OrdinalIgnoreCase) ||
            Json.String(thread, "hostId") != "local" || Json.String(thread, "kind") != "codex")
            throw new IOException("Codex 返回了不匹配的任务详情。");

        string state = Json.String(Json.Object(Json.Property(thread, "status")), "type");
        if (state == "active")
            return "执行中或等待操作";
        if (state == "systemError")
            return "发生错误";
        if (state != "idle" && state != "notLoaded")
            return "状态未知";

        object[] turns = Json.Array(result, "turns");
        if (turns.Length == 0)
            return "缺少执行结果";
        if (turns.Length != 1)
            throw new IOException("Codex 返回了不明确的最新执行结果。");

        var turn = Json.Object(turns[0]);
        string outcome = Json.String(turn, "status");
        if (outcome == "completed")
            return null;

        object ended;
        // A rename can update a conversation's listing without running a new turn.
        if (visible && (outcome == "failed" || outcome == "interrupted") &&
            turn.TryGetValue("completedAt", out ended) && ended != null &&
            Json.Number(turn, "completedAt") < started.ToUnixTimeSeconds())
            return null;

        if (outcome == "failed")
            return "任务失败";
        if (outcome == "interrupted")
            return "任务已中断";
        if (outcome == "inProgress")
            return "执行中";
        return "结果未知";
    }

    private Dictionary<string, object> FirstPage(CodexReadOnlyRpc rpc)
    {
        Exception last = null;
        foreach (string id in AnchorCandidates().Distinct(StringComparer.OrdinalIgnoreCase).Take(12))
        {
            try
            {
                var page = ListPage(rpc, id, null);
                anchor = id;
                return page;
            }
            catch (CodexRpcRejected ex)
            {
                last = ex;
            }
        }
        if (last != null)
            throw new IOException("无法读取本机 Codex 任务列表。 " + last.Message, last);
        throw new IOException("请保持 Codex 桌面端打开，并至少保留一个本机会话。");
    }

    private IEnumerable<string> AnchorCandidates()
    {
        Guid parsed;
        foreach (string id in new[] { anchor, Environment.GetEnvironmentVariable("CODEX_THREAD_ID") })
        {
            if (Guid.TryParseExact(id, "D", out parsed))
                yield return id;
        }
        string locks = Path.Combine(codexHome, "thread-writer-locks");
        if (Directory.Exists(locks))
        {
            foreach (FileInfo file in new DirectoryInfo(locks).GetFiles("*.lock").OrderByDescending(f => f.LastWriteTimeUtc).Take(8))
            {
                string id = Path.GetFileNameWithoutExtension(file.Name);
                if (Guid.TryParseExact(id, "D", out parsed))
                    yield return id;
            }
        }

        string index = Path.Combine(codexHome, "session_index.jsonl");
        if (!File.Exists(index))
            yield break;

        using (var file = new FileStream(index, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
        {
            file.Seek(Math.Max(0, file.Length - 32768), SeekOrigin.Begin);
            using (var reader = new StreamReader(file, Encoding.UTF8))
            {
                if (file.Position > 0)
                    reader.ReadLine();
                var ids = new List<string>();
                string line;
                while ((line = reader.ReadLine()) != null)
                {
                    try
                    {
                        string id = Json.String(Json.Parse(line), "id");
                        if (Guid.TryParseExact(id, "D", out parsed))
                            ids.Add(id);
                    }
                    catch (ArgumentException) { }
                    catch (InvalidOperationException) { }
                    catch (IOException) { }
                }
                ids.Reverse();
                foreach (string id in ids)
                    yield return id;
            }
        }
    }

    private static Dictionary<string, object> ListPage(CodexReadOnlyRpc rpc, string id, string cursor)
    {
        var parameters = new Dictionary<string, object> {
            {"mode", "history"}, {"source", "codex"}, {"hostId", "local"}, {"limit", 50}
        };
        if (cursor != null)
            parameters.Add("cursor", cursor);
        return rpc.Call(id, "list_threads", parameters);
    }
}

internal sealed class CodexRpcRejected : IOException
{
    internal CodexRpcRejected(string tool, string code = null)
        : base("Codex 拒绝了" + (tool == "list_threads" ? "任务列表" : "任务结果") +
            "查询" + (code == null ? "。" : "（错误 " + code + "）。")) { }
}

internal sealed class CodexReadOnlyRpc
{
    private const int MaxFrame = 8 * 1024 * 1024;
    private readonly string pipeName;

    internal CodexReadOnlyRpc(string pipeName) { this.pipeName = pipeName; }

    internal Dictionary<string, object> ReadLatestTurn(string anchor, string id)
    {
        return Call(anchor, "read_thread", new Dictionary<string, object> {
            {"threadId", id}, {"hostId", "local"}, {"includeTurns", true}, {"includeOutputs", false},
            {"turnLimit", 1}, {"itemLimit", 1}, {"maxOutputCharsPerItem", 0}
        });
    }

    internal Dictionary<string, object> Call(string anchor, string tool, Dictionary<string, object> args)
    {
        if (tool != "list_threads" && tool != "read_thread")
            throw new ArgumentException("仅支持任务状态查询。");

        string requestId = "codex-status-" + Guid.NewGuid().ToString("N");
        var request = new Dictionary<string, object> {
            {"jsonrpc", "2.0"}, {"id", 1}, {"method", "tools/call"},
            {"params", new Dictionary<string, object> {
                {"namespace", "codex_app"}, {"tool", tool}, {"arguments", args},
                {"hostId", "local"}, {"callerSource", "codex"}, {"threadId", anchor},
                {"callId", requestId}, {"turnId", requestId}
            }}
        };
        byte[] payload = Encoding.UTF8.GetBytes(Json.Serializer().Serialize(request));
        byte[] frame = new byte[payload.Length + 4];
        Buffer.BlockCopy(BitConverter.GetBytes(payload.Length), 0, frame, 0, 4);
        Buffer.BlockCopy(payload, 0, frame, 4, payload.Length);

        using (var pipe = new NamedPipeClientStream(".", pipeName, PipeDirection.InOut,
            PipeOptions.Asynchronous, TokenImpersonationLevel.Impersonation))
        {
            pipe.Connect(4000);
            var timeout = Stopwatch.StartNew();
            Await(pipe.WriteAsync(frame, 0, frame.Length), timeout);
            int size = BitConverter.ToInt32(Read(pipe, 4, timeout), 0);
            if (size <= 0 || size > MaxFrame)
                throw new IOException("Codex 返回的数据长度异常。");
            var reply = Json.Parse(Encoding.UTF8.GetString(Read(pipe, size, timeout)));
            if (Json.Number(reply, "id") != 1 || Json.String(reply, "jsonrpc") != "2.0")
                throw new IOException("Codex 返回了无效的响应。");
            object error;
            if (reply.TryGetValue("error", out error))
            {
                var details = Json.Object(error);
                string code = Json.Number(details, "code").ToString(CultureInfo.InvariantCulture);
                throw new CodexRpcRejected(tool, code);
            }
            var result = Json.Object(Json.Property(reply, "result"));
            if (!Object.Equals(Json.Property(result, "success"), true))
                throw new CodexRpcRejected(tool);
            object[] items = Json.Array(result, "contentItems");
            if (items.Length != 1)
                throw new IOException("Codex 返回了未知的任务数据格式。");
            return Json.Parse(Json.String(Json.Object(items[0]), "text"));
        }
    }

    private static byte[] Read(Stream pipe, int size, Stopwatch timeout)
    {
        var bytes = new byte[size];
        int offset = 0;
        while (offset < bytes.Length)
        {
            Task<int> reading = pipe.ReadAsync(bytes, offset, bytes.Length - offset);
            Await(reading, timeout);
            int count = reading.Result;
            if (count == 0)
                throw new EndOfStreamException("Codex 在状态读取完成前断开连接。");
            offset += count;
        }
        return bytes;
    }

    private static void Await(Task task, Stopwatch clock)
    {
        TimeSpan remaining = TimeSpan.FromSeconds(12) - clock.Elapsed;
        if (remaining <= TimeSpan.Zero || !task.Wait(remaining))
            throw new TimeoutException("读取 Codex 状态超时。");
    }
}

internal static class Json
{
    internal static JavaScriptSerializer Serializer()
    {
        return new JavaScriptSerializer { MaxJsonLength = 8 * 1024 * 1024 };
    }

    internal static Dictionary<string, object> Parse(string value)
    {
        return Object(Serializer().DeserializeObject(value));
    }

    internal static Dictionary<string, object> Object(object value)
    {
        var parsed = value as Dictionary<string, object>;
        if (parsed == null)
            throw new IOException("无法识别 Codex 对象数据。");
        return parsed;
    }

    internal static object Property(Dictionary<string, object> value, string key)
    {
        object item;
        if (!value.TryGetValue(key, out item))
            throw new IOException("Codex 状态缺少字段 " + key + "。");
        return item;
    }

    internal static object[] Array(Dictionary<string, object> value, string key)
    {
        var array = Property(value, key) as object[];
        if (array == null)
            throw new IOException("Codex 列表格式异常。");
        return array;
    }

    internal static string NullableString(Dictionary<string, object> value, string key)
    {
        object item = Property(value, key);
        if (item == null)
            return null;
        var parsed = item as string;
        if (string.IsNullOrWhiteSpace(parsed))
            throw new IOException("Codex 文本格式异常。");
        return parsed;
    }

    internal static string String(Dictionary<string, object> value, string key)
    {
        var item = NullableString(value, key);
        if (item == null)
            throw new IOException("Codex 缺少文本字段 " + key + "。");
        return item;
    }

    internal static double Number(Dictionary<string, object> value, string key)
    {
        object item = Property(value, key);
        if (!(item is int || item is long || item is decimal || item is double))
            throw new IOException("Codex 数值格式异常。");
        return Convert.ToDouble(item, CultureInfo.InvariantCulture);
    }
}

internal static class Win32
{
    private static readonly Regex PipePattern = new Regex(
        @"^codex-app-tools-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", RegexOptions.IgnoreCase);

    internal static string FindCodexPipe()
    {
        FindData data;
        IntPtr handle = FindFirstFile(@"\\.\pipe\codex-app-tools-*", out data);
        if (handle == new IntPtr(-1))
            throw new IOException("没有找到 Codex 桌面端。请保持 Codex 打开。");
        var names = new List<string>();
        try
        {
            do
            {
                if (PipePattern.IsMatch(data.Name))
                    names.Add(data.Name);
            } while (FindNextFile(handle, out data));
            if (Marshal.GetLastWin32Error() != 18)
                throw new IOException("无法完整枚举 Codex 本地接口。");
        }
        finally
        {
            FindClose(handle);
        }
        if (names.Count != 1)
            throw new IOException("无法唯一识别 Codex 桌面端。请只保留一个 Codex 实例。");
        return names[0];
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct FindData
    {
        public uint Attributes;
        public System.Runtime.InteropServices.ComTypes.FILETIME Created, Accessed, Written;
        public uint SizeHigh, SizeLow, Reserved0, Reserved1;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)] public string Name;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 14)] public string AlternateName;
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr FindFirstFile(string path, out FindData data);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool FindNextFile(IntPtr handle, out FindData data);
    [DllImport("kernel32.dll")] private static extern bool FindClose(IntPtr handle);
}
