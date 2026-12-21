using System;
using System.Collections.Generic;
using System.IO;

internal static class MonitorChecks
{
    private const string Id = "watch-id";

    private static int Main(string[] args)
    {
        try
        {
            RunDecisionChecks();
            return 0;
        }
        catch (Exception ex)
        {
            Console.WriteLine(ex.GetType().Name + ": " + ex.Message);
            return 1;
        }
    }

    private static void RunDecisionChecks()
    {
        var started = DateTimeOffset.FromUnixTimeSeconds(100);
        Expect(null, State("idle", "completed", 110, true, started), "successful idle turn");
        Expect(null, State("notLoaded", "completed", 110, true, started), "successful unloaded turn");
        Expect("执行中或等待操作", State("active", "completed", 110, true, started), "new work during countdown");
        Expect("任务失败", State("idle", "failed", 110, true, started), "new failure");
        Expect("任务已中断", State("idle", "interrupted", 110, true, started), "interrupted");
        Expect("执行中", State("idle", "inProgress", 110, true, started), "running turn in idle response");
        Expect("缺少执行结果", State("idle", null, 110, true, started), "missing turn");
        Expect(null, State("idle", "failed", 90, true, started), "old failure with updated listing");
        Expect("任务失败", State("idle", "failed", 90, false, started), "missing tracked thread");
        MustReject(Json.Parse("{\"thread\":" + Thread("idle") + "}"), Id, started, "missing turn list");
        MustReject(Json.Parse("{\"thread\":" + Thread("idle") + ",\"turns\":[{},{}]}"), Id, started, "ambiguous turn list");
        MustReject(Json.Parse("{\"thread\":" + Thread("idle") + ",\"turns\":[]}"), "different-id", started, "mismatched identity");
        Expect("发生错误", State("systemError", "completed", 110, true, started), "error after completion");
        Console.WriteLine("13 checks passed.");
    }

    private static string Thread(string state)
    {
        return "{\"id\":\"" + Id + "\",\"hostId\":\"local\",\"kind\":\"codex\",\"status\":{\"type\":\"" + state + "\"}}";
    }

    private static string State(string thread, string turn, int end, bool visible, DateTimeOffset started)
    {
        string result = turn == null ? "" : "{\"status\":\"" + turn + "\",\"completedAt\":" + end + "}";
        string json = "{\"thread\":" + Thread(thread) + ",\"turns\":[" + result + "]}";
        return StatusProbe.GetTurnState(Json.Parse(json), Id, started, visible);
    }

    private static void MustReject(Dictionary<string, object> data, string id, DateTimeOffset started, string scenario)
    {
        try { StatusProbe.GetTurnState(data, id, started, true); }
        catch (IOException) { return; }
        throw new Exception(scenario + ": expected an IOException.");
    }

    private static void Expect(string expected, string actual, string scenario)
    {
        if (expected != actual)
            throw new Exception(scenario + ": expected " + expected + ", got " + actual);
    }
}
