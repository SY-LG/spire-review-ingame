using System;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Text.Unicode;
using System.Threading;
using System.Threading.Tasks;

namespace SpireReviewInGame;

internal sealed record ReviewRelease(Version Version, string Notes)
{
    internal const string Repository = "hjhxe/spire-review-ingame";
    public string Tag => $"v{Version}";
    public string Page => $"https://github.com/{Repository}/releases/tag/{Tag}";

    // Both URLs and the command are built from a numeric version, never from release text.
    public string Command => "powershell -NoProfile -Command \"& ([scriptblock]::Create(" +
        $"[Text.Encoding]::UTF8.GetString((Invoke-WebRequest -UseBasicParsing https://github.com/{Repository}/releases/download/{Tag}/install.ps1)" +
        $".RawContentStream.ToArray()))) -Tag {Tag}\"";

    public static bool IsStable(string? value, out Version version)
    {
        version = new Version();
        if (!Version.TryParse(value, out var parsed) || parsed.Build < 0 || parsed.Revision >= 0 ||
            parsed.ToString() != value) return false;
        version = parsed;
        return true;
    }

    public static bool IsNewer(Version release, string local)
    {
        var dev = local.EndsWith("-dev", StringComparison.Ordinal);
        return IsStable(dev ? local[..^4] : local, out var installed) &&
            (release > installed || (dev && release == installed));
    }

    // Do not present a second, unpinned install command from the Markdown release notes.
    private static string Summary(string body)
    {
        var lines = body.Replace("\r", "").Split('\n').Select(line => line.Trim())
            .TakeWhile(line => !line.StartsWith("```", StringComparison.Ordinal) &&
                !line.TrimStart('#', ' ').StartsWith("一键更新", StringComparison.Ordinal))
            .Where(line => line.Length > 0 && !line.StartsWith("# v", StringComparison.Ordinal))
            .Select(line => line.TrimStart('#', ' ').Replace("**", "").Replace("`", ""));
        var summary = string.Join("\n", lines);
        return summary.Length <= 900 ? summary : summary[..900] + "…";
    }

    public static async Task<ReviewRelease?> FindAsync(HttpClient http, string installed, CancellationToken token)
    {
        // Leave most of the ten-second check for the API if the static host is unreachable.
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(token);
        timeout.CancelAfter(TimeSpan.FromSeconds(3));
        try
        {
            using var request = new HttpRequestMessage(HttpMethod.Get,
                $"https://raw.githubusercontent.com/{Repository}/main/update.json");
            request.Headers.UserAgent.ParseAdd("SpireReview-UpdateCheck");
            using var response = await http.SendAsync(request, HttpCompletionOption.ResponseHeadersRead,
                timeout.Token).ConfigureAwait(false);
            response.EnsureSuccessStatusCode();
            await response.Content.LoadIntoBufferAsync(16 * 1024, timeout.Token).ConfigureAwait(false);
            var bytes = await response.Content.ReadAsByteArrayAsync(timeout.Token).ConfigureAwait(false);
            var info = JsonSerializer.Deserialize<Manifest>(bytes, ManifestJson);
            if (info?.Notes == null || info.Notes.Any(line => line == null) ||
                !IsStable(info.Version, out var version) || info.Tag != $"v{version}")
                throw new JsonException("Invalid update manifest");

            return IsNewer(version, installed) ? new ReviewRelease(version, Summary(string.Join("\n", info.Notes))) : null;
        }
        catch (Exception ex) when (ex is HttpRequestException or IOException or JsonException or OperationCanceledException)
        {
            token.ThrowIfCancellationRequested();
            return await FindOnGitHubAsync(http, installed, token).ConfigureAwait(false);
        }
    }

    // Only the publisher writes this file. Never accept commands or download URLs from it.
    private sealed record Manifest(string Version, string Tag, string[] Notes);
    private static readonly JsonSerializerOptions ManifestJson = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
        Encoder = JavaScriptEncoder.Create(UnicodeRanges.All),
        WriteIndented = true
    };

    internal string ToManifest() => JsonSerializer.Serialize(new Manifest(Version.ToString(), Tag,
        Notes.Split('\n', StringSplitOptions.RemoveEmptyEntries)), ManifestJson);

    internal static async Task<ReviewRelease?> FindOnGitHubAsync(HttpClient http, string? installed, CancellationToken token)
    {
        async Task<JsonElement> Get(string path)
        {
            using var request = new HttpRequestMessage(HttpMethod.Get, $"https://api.github.com/repos/{Repository}/{path}");
            request.Headers.UserAgent.ParseAdd("SpireReview-UpdateCheck");
            request.Headers.Accept.ParseAdd("application/vnd.github+json");
            using var response = await http.SendAsync(request, token).ConfigureAwait(false);
            response.EnsureSuccessStatusCode();
            return JsonSerializer.Deserialize<JsonElement>(await response.Content.ReadAsByteArrayAsync(token).ConfigureAwait(false));
        }

        // A repository-wide "latest" release may be from another branch. Also, when the tag
        // already exists GitHub can ignore target_commitish. Verify the actual tag's ancestry.
        const int pageSize = 30;
        ReviewRelease? latest = null;
        for (var page = 1; ; page++)
        {
            var releases = await Get($"releases?per_page={pageSize}&page={page}").ConfigureAwait(false);
            foreach (var item in releases.EnumerateArray())
            {
                if (item.GetProperty("draft").GetBoolean() || item.GetProperty("prerelease").GetBoolean() ||
                    item.GetProperty("published_at").ValueKind != JsonValueKind.String) continue;
                var tag = item.GetProperty("tag_name").GetString();
                var target = item.GetProperty("target_commitish").GetString() ?? "";
                if (tag is not ['v', ..] || !IsStable(tag[1..], out var version) ||
                    (installed != null && !IsNewer(version, installed)) ||
                    (latest != null && version <= latest.Version) ||
                    (target != "main" && !Regex.IsMatch(target, @"\A[0-9a-f]{40}\z"))) continue;
                var assets = item.GetProperty("assets").EnumerateArray()
                    .Where(a => a.GetProperty("state").GetString() == "uploaded")
                    .Select(a => a.GetProperty("name").GetString()).ToHashSet();
                var zip = $"SpireReview-InGame-{tag}.zip";
                if (!assets.Contains(zip) || !assets.Contains(zip + ".sha256") || !assets.Contains("install.ps1")) continue;

                var check = await Get($"compare/{tag}...main?per_page=1").ConfigureAwait(false);
                var sha = check.GetProperty("base_commit").GetProperty("sha").GetString();
                if (check.GetProperty("status").GetString() is not ("identical" or "ahead") ||
                    sha is not { Length: 40 } || check.GetProperty("merge_base_commit").GetProperty("sha").GetString() != sha ||
                    (target != "main" && target != sha)) continue;

                latest = new ReviewRelease(version, Summary(item.GetProperty("body").GetString() ?? ""));
                // The publisher checks all pages for the highest stable version, even after a backport.
                if (installed != null) return latest;
            }
            if (releases.GetArrayLength() < pageSize) return latest;
        }
    }
}

internal sealed class UpdatePreferences
{
    public bool Automatic { get; set; } = true;
    public DateTimeOffset? LastCheck { get; set; }
    public bool LastCheckFailed { get; set; }
    public string? Skipped { get; set; }
    public ReviewRelease? Available { get; set; }

    public bool Due(DateTimeOffset now) => Automatic &&
        (LastCheck is not { } last || now < last || now - last >= TimeSpan.FromDays(1));

    // A failed refresh or disabling scheduled checks doesn't dismiss a known update.
    public bool Notify => Available is { } release && Skipped != release.Tag;

    public void Checked(ReviewRelease? release, DateTimeOffset now, bool failed = false)
    {
        LastCheck = now;
        LastCheckFailed = failed;
        if (!failed) Available = release;
    }

    public static UpdatePreferences Load(string path, string installed)
    {
        if (!File.Exists(path)) return new();
        var value = JsonSerializer.Deserialize<UpdatePreferences>(File.ReadAllText(path)) ?? new();
        if (value.Available is { } cached && (cached.Version is null || cached.Notes is null ||
            !ReviewRelease.IsStable(cached.Version.ToString(), out _) || !ReviewRelease.IsNewer(cached.Version, installed)))
            value.Available = null;
        return value;
    }

    public void Save(string path)
    {
        Directory.CreateDirectory(Path.GetDirectoryName(path)!);
        var temp = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            File.WriteAllText(temp, JsonSerializer.Serialize(this, new JsonSerializerOptions { IgnoreReadOnlyProperties = true }));
            File.Move(temp, path, overwrite: true);
        }
        finally { if (File.Exists(temp)) File.Delete(temp); }
    }
}
