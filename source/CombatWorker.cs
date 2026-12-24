using System;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

namespace SpireReviewInGame;

/// <summary>One serial request stream per battle worker. All process I/O runs off the UI thread.</summary>
internal sealed class CombatWorker(string python, string bridge, string path) : IDisposable
{
    internal string RunPath => path;
    private readonly string _cancel = Path.Combine(Path.GetTempPath(), $"spire-review-{Guid.NewGuid():N}.cancel");
    private Process? _process;
    private Task<string>? _stderr;
    private static readonly Encoding Utf8 = new UTF8Encoding(false);
    private sealed class RequestError(string? message) : Exception(message);

    private Process Start()
    {
        var info = new ProcessStartInfo(python)
        {
            UseShellExecute = false, CreateNoWindow = true, RedirectStandardInput = true,
            RedirectStandardOutput = true, RedirectStandardError = true,
            StandardInputEncoding = Utf8, StandardOutputEncoding = Utf8, StandardErrorEncoding = Utf8
        };
        info.Environment["PYTHONUTF8"] = "1";
        info.Environment["PYTHONIOENCODING"] = "utf-8";
        foreach (string value in new[] {
            "-B", "-X", "utf8", "-u", Path.Combine(Path.GetDirectoryName(bridge)!, "combat_worker.py"),
            "--run", path, "--desktop-replay", "--cancel", _cancel
        }) info.ArgumentList.Add(value);
        var process = Process.Start(info) ?? throw new IOException("无法启动战斗复盘进程。");
        _stderr = process.StandardError.ReadToEndAsync();
        return process;
    }

    internal async Task<JsonElement> Send(int floor, int start, int[]? floors,
        Action<string> progress, CancellationToken token)
    {
        const string resultTag = "@result ", progressTag = "@progress ";
        token.ThrowIfCancellationRequested();
        if (_process is { HasExited: true }) Dispose();
        File.Delete(_cancel);
        var process = _process ??= Start();
        using var timeout = new CancellationTokenSource();
        using var registration = token.Register(() =>
        {
            try { File.WriteAllText(_cancel, "1"); } catch (IOException) { } catch (UnauthorizedAccessException) { }
            timeout.CancelAfter(TimeSpan.FromSeconds(8));
        });
        try
        {
            string request = floors == null ? JsonSerializer.Serialize(new { floor, start })
                                            : JsonSerializer.Serialize(new { floors });
            await process.StandardInput.WriteLineAsync(request).ConfigureAwait(false);
            while (true)
            {
                string? line = await process.StandardOutput.ReadLineAsync(timeout.Token).AsTask()
                    .WaitAsync(TimeSpan.FromMinutes(3)).ConfigureAwait(false);
                if (line == null)
                {
                    string error = (await _stderr!.ConfigureAwait(false)).Trim();
                    throw new IOException(error.Length == 0 ? "战斗复盘进程已退出。" : error.Split('\n')[^1]);
                }
                if (line.StartsWith(progressTag, StringComparison.Ordinal))
                    progress(line[progressTag.Length..]);
                if (!line.StartsWith(resultTag, StringComparison.Ordinal)) continue;

                token.ThrowIfCancellationRequested();
                using var doc = JsonDocument.Parse(line.AsMemory(resultTag.Length));
                var result = doc.RootElement;
                if (result.TryGetProperty("cancelled", out _)) throw new OperationCanceledException();
                if (result.TryGetProperty("error", out var failure) && failure.ValueKind == JsonValueKind.String)
                    throw new RequestError(failure.GetString());
                if (floors == null)
                {
                    if (!Matches(result, floor, start))
                        throw new InvalidDataException("战斗复盘结果与请求不匹配。");
                }
                else
                {
                    foreach (var hit in result.GetProperty("hits").EnumerateArray())
                    {
                        int f = hit.GetProperty("floor").GetInt32();
                        if (Array.IndexOf(floors, f) < 0 || !hit.GetProperty("fromCache").GetBoolean() ||
                            !Matches(hit, f, hit.GetProperty("mode").GetString() == "diff" ? 0 : 1))
                            throw new InvalidDataException("战斗缓存与请求不匹配。");
                    }
                }
                return result.Clone();
            }
        }
        catch (RequestError)
        {
            // A fully received error (e.g. failed player verification) leaves the channel reusable.
            token.ThrowIfCancellationRequested();
            throw;
        }
        catch
        {
            registration.Dispose();
            Dispose();
            token.ThrowIfCancellationRequested();
            throw;
        }
    }

    private static bool Matches(JsonElement result, int floor, int start) =>
        result.GetProperty("ok").GetBoolean() && result.GetProperty("floor").GetInt32() == floor &&
        (start == 0 ? result.GetProperty("mode").GetString() == "diff" :
            result.GetProperty("mode").GetString() == "takeover" &&
            result.GetProperty("fromTurn").GetInt32() == start && result.GetProperty("maxTurns").GetInt32() == 0);

    public void Dispose()
    {
        using var process = _process;
        _process = null;
        _stderr = null;
        if (process != null)
        {
            try { process.StandardInput.Close(); } catch (IOException) { }
            try
            {
                if (!process.WaitForExit(5000)) process.Kill(entireProcessTree: true);
            }
            catch (InvalidOperationException) { }
            catch (System.ComponentModel.Win32Exception) { }
        }
        try { File.Delete(_cancel); } catch (IOException) { } catch (UnauthorizedAccessException) { }
    }
}
