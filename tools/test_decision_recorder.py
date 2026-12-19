"""Run the real Harmony observer with the installed AdvisorClient and a loopback test server.
Usage: python test_decision_recorder.py PATH_TO_DOTNET_SDK_EXE GAME_DIRECTORY
"""
from pathlib import Path
import subprocess
import sys
import tempfile

PROGRAM = r'''
using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using HarmonyLib;
using SpireAdvisor.Net;
using SpireReviewInGame;

using var listener = new TcpListener(IPAddress.Loopback, 0);
listener.Start();
string root = Environment.CurrentDirectory;
File.WriteAllText("test.pt", "weights");
using (var observer = new DecisionRecorder(root, root))
using (var client = new AdvisorClient("127.0.0.1", ((IPEndPoint)listener.LocalEndpoint).Port))
using (var peer = listener.AcceptTcpClientAsync().WaitAsync(TimeSpan.FromSeconds(5)).GetAwaiter().GetResult())
{
    PracticeSandbox.Install();
    var stream = peer.GetStream();
    stream.ReadTimeout = 3000;
    void Receive()
    {
        var len = new byte[4];
        stream.ReadExactly(len);
        stream.ReadExactly(new byte[BitConverter.ToInt32(len)]);
    }
    void Send(string text)
    {
        byte[] b = Encoding.UTF8.GetBytes(text);
        stream.Write(BitConverter.GetBytes(b.Length));
        stream.Write(b);
    }
    Receive();
    Send("{\"server\":\"advisor/1\"}");
    if (!SpinWait.SpinUntil(() => client.Connected, 3000)) throw new Exception("connection");
    void Post(long id, string session = "sample-1", bool peek = false)
    {
        var req = new Request { Serial=id, Frame=Enumerable.Repeat((byte)id, 256).ToArray() };
        req.Header["op"]="infer";
        req.Header["game"]=session;
        req.Header["peek"]=peek;
        client.Post(req);
        if (PracticeSandbox.IsIsolated && (string?)req.Header["game"] != "practice-test-1")
            throw new Exception("practice gate did not rewrite session");
    }
    void Finish(long id)
    {
        Send(JsonSerializer.Serialize(new { ok=true, id, model_file="test.pt", pwin=0.35 }));
        JsonObject? reply = null;
        if (!SpinWait.SpinUntil(() => (reply=client.TakeReply(out _)) != null, 3000)
            || (long?)reply!["id"] != id)
            throw new Exception($"missing reply {id}");
    }
    Post(10);
    Receive();
    Post(11);  // still waiting on 10
    Send("{\"ok\":true,\"id\":10,\"model_file\":\"test.pt\",\"pwin\":0.7,\"actions\":[1,2,3,4]}");
    Receive();
    JsonObject? result = null;
    if (!SpinWait.SpinUntil(() => (result=client.TakeReply(out _)) != null, 3000))
        throw new Exception("no reply");
    result!["pwin"]=0;
    Send("{\"ok\":false,\"id\":11}");
    if (!SpinWait.SpinUntil(() => client.TakeReply(out _) != null, 3000)) throw new Exception("error reply");

    Post(12);
    Receive();
    PracticeSandbox.IsIsolated = true;
    Finish(12); // an ordinary reply consumed inside practice
    PracticeSandbox.CheckHandoff();
    Post(13);
    Receive();
    Finish(13);
    Post(14, peek: true);
    Receive();
    PracticeSandbox.IsIsolated = false;
    Finish(14); // practice reply consumed after exit
    Post(15, "practice-test-2");
    Receive();
    Finish(15);
    Post(16, "sample-2");
    Receive();
    Finish(16);
}
var logs=Directory.GetFiles("decision-results", "*.jsonl");
if (logs.Length != 2) throw new Exception("unexpected logs: " + string.Join(", ", logs));
var resumed=JsonNode.Parse(File.ReadAllLines("decision-results/sample-2.jsonl").Single())!;
if ((long?)resumed["serial"] != 16) throw new Exception("recording did not resume");
var line=File.ReadAllLines("decision-results/sample-1.jsonl").Single();
var saved=JsonNode.Parse(line)!;
if ((int)saved["serial"]! != 10 || (double)saved["result"]!["pwin"]! != 0.7 ||
    saved["result"]!["actions"]!.AsArray().Count != 4 ||
    (string)saved["weights"]! != Convert.ToHexString(SHA256.HashData(File.ReadAllBytes("test.pt"))) ||
    (string)saved["sha"]! != Convert.ToHexString(SHA256.HashData(Enumerable.Repeat((byte)10,256).ToArray())))
    throw new Exception(line);
Console.WriteLine("PASS: public request/reply hooks, crossed replies, background flush, full result and digests");
Console.WriteLine("PASS: practice isolation, late replies and normal recording after exit");
namespace SpireReviewInGame {
    // Reproduce the order where DecisionRecorder observes the original session first.
    static class PracticeSandbox {
        internal static bool IsIsolated;
        internal static void Install() =>
            new Harmony("test.practice").Patch(
                AccessTools.Method(typeof(AdvisorClient), nameof(AdvisorClient.Post)),
                prefix: new HarmonyMethod(typeof(PracticeSandbox), nameof(Rewrite)) { priority=Priority.Last });
        static bool Rewrite(Request __0) => !IsIsolated || InterceptPost(__0);

        // Keep the actual first-request gate. Only the game event loop is absent here.
        enum AdvisorHandoffState { Idle, Reconstructing, Pending, Submitted, Live, Disabled }
        static readonly object Gate = new();
        static AdvisorHandoffState _state = AdvisorHandoffState.Live;
        static string _practiceGame = "practice-test-1", _targetBodySha = "";
        static int _lastAction=1, _lastStepId=2, _prefixCount=2, _lastSubmittedPrevAction;
        static long _submittedSerial;
        static Stopwatch? _submittedWatch;
        const int T0ConfirmTimeoutMs = 8000;
        static void DisableLocked(string reason, string detail) => _state = AdvisorHandoffState.Disabled;
        __INTERCEPT__
        internal static void CheckHandoff()
        {
            var req = new Request { Serial=42, Frame=new byte[160] };
            req.Header["op"]="infer";
            _targetBodySha = Convert.ToHexString(SHA256.HashData(req.Frame.AsSpan(64))).ToLowerInvariant();
            _state = AdvisorHandoffState.Pending;
            req.Frame[24] = 1; // step number changes in practice
            if (!InterceptPost(req) || _state != AdvisorHandoffState.Submitted ||
                (int?)req.Header["prev_action"] != 1 || (int?)req.Header["prev_step_id"] != 2)
                throw new Exception("matching handoff rejected");
            _state = AdvisorHandoffState.Pending;
            req.Frame[128] = 1; // actual game observation changed
            if (InterceptPost(req) || _state != AdvisorHandoffState.Disabled)
                throw new Exception("mismatched handoff accepted");
            _state = AdvisorHandoffState.Live;
            Console.WriteLine("PASS: first request checks observation and restores only verified actions");
        }
    }
}
namespace Godot { static class GD { public static void PushWarning(string msg) => Console.Error.WriteLine(msg); } }
'''


def main():
    root = Path(__file__).resolve().parents[1]
    dotnet, game = sys.argv[1:]
    with tempfile.TemporaryDirectory() as folder:
        dest = Path(folder)
        controller = (root / "source/PracticeAdvisorController.cs").read_text(encoding="utf8")
        start = controller.index("private static bool InterceptPost(")
        end = controller.index("\n    }", start) + 6
        (dest / "Program.cs").write_text(PROGRAM.replace("__INTERCEPT__", controller[start:end]), encoding="utf8")
        (dest / "NuGet.Config").write_text("<configuration><packageSources><clear/></packageSources></configuration>")
        (dest / "Observer.csproj").write_text(f"""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><TargetFramework>net9.0</TargetFramework><Nullable>enable</Nullable>
    <ImplicitUsings>enable</ImplicitUsings><OutputType>Exe</OutputType></PropertyGroup>
  <ItemGroup>
    <Compile Include="{root}/source/DecisionRecorder.cs" />
    <Reference Include="SpireAdvisor" HintPath="{game}/mods/SpireAdvisor/SpireAdvisor.dll" />
    <Reference Include="0Harmony" HintPath="{game}/data_sts2_windows_x86_64/0Harmony.dll" />
  </ItemGroup></Project>""", encoding="utf8")
        subprocess.run([dotnet, "run", "-c", "Release"], cwd=dest, check=True, timeout=75)


if __name__ == "__main__":
    main()
