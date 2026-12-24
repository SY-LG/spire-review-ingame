"""Run real release filtering and local preferences against an offline GitHub handler.

Usage: python -B tools/test_updates_cs.py PATH_TO_DOTNET_SDK_EXE
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]

TEST = r'''
using System.Net;
using System.Text.Json;
using SpireReviewInGame;

class Updates
{
    const string Sha = "1111111111111111111111111111111111111111";
    static int count;
    static void Check(bool ok, string name)
    {
        if (!ok) throw new Exception(name);
        Console.WriteLine($"PASS {++count} {name}");
    }

    static object Release(string tag, string branch = "main", bool draft = false, bool prerelease = false,
        string? published = "2026-01-01", string? omit = null, string? zip = null)
    {
        zip ??= $"SpireReview-InGame-{tag}.zip";
        return new { tag_name = tag, target_commitish = branch, draft, prerelease, published_at = published,
            html_url = "https://other.invalid", body = "# v1\n**修复存档**\n\n## 一键更新（Windows）\nunsafe",
            assets = new[]{ zip, zip + ".sha256", "install.ps1" }.Where(name => name != omit)
                .Select(name => new {name, state = "uploaded", browser_download_url = "https://other.invalid"}) };
    }

    class Fake : HttpMessageHandler
    {
        public object[] Items = Array.Empty<object>();
        public string Status = "ahead", Base = Sha;
        public string? Manifest;
        public bool Stall;
        public HttpStatusCode Code = HttpStatusCode.OK;
        public List<string> Calls = new();
        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken token)
        {
            token.ThrowIfCancellationRequested();
            var url = request.RequestUri!;
            if (request.Headers.UserAgent.Count == 0 || request.Headers.Authorization != null || request.Method != HttpMethod.Get)
                throw new Exception("unexpected request");
            if (url.AbsoluteUri == "https://raw.githubusercontent.com/hjhxe/spire-review-ingame/main/update.json")
            {
                Calls.Add("update.json");
                if (Stall) await Task.Delay(Timeout.Infinite, token);
                return Manifest == null ? new HttpResponseMessage(HttpStatusCode.NotFound) :
                    new HttpResponseMessage(HttpStatusCode.OK) { Content = new StringContent(Manifest) };
            }
            if (!url.AbsoluteUri.StartsWith("https://api.github.com/repos/hjhxe/spire-review-ingame/"))
                throw new Exception("unexpected host");
            var path = url.PathAndQuery.Split("spire-review-ingame/")[1];
            Calls.Add(path);
            var text = path.StartsWith("releases?") ? JsonSerializer.Serialize(path.EndsWith("page=1") ?
                Items.Take(30) : Items.Skip(30)) :
                JsonSerializer.Serialize(new { status = Status, base_commit = new {sha = Sha}, merge_base_commit = new {sha = Base} });
            return new HttpResponseMessage(Code) { Content = new StringContent(text) };
        }
    }

    static async Task Main()
    {
        var fake = new Fake();
        using var client = new HttpClient(fake);
        Task<ReviewRelease?> Search(string local = "0.15.0")
        {
            fake.Calls.Clear();
            return ReviewRelease.FindAsync(client, local, CancellationToken.None);
        }
        foreach (var bad in new[] {"01.2.3","1.2","1.2.3.4","1.2.3-dev","1.2.3+test","1.2.3\n","1.2.3;foo","-1.0.0"})
            Check(!ReviewRelease.IsStable(bad,out _), "reject " + bad.Trim());
        Check(ReviewRelease.IsNewer(new Version(0,15,10),"0.15.9"), "numeric order");
        Check(!ReviewRelease.IsNewer(new Version(0,15,9),"0.15.10"), "no downgrade");
        Check(!ReviewRelease.IsNewer(new Version(0,15,0),"0.15.0"), "no duplicate");
        Check(ReviewRelease.IsNewer(new Version(0,15,0),"0.15.0-dev"), "stable replaces same dev");
        Check(!ReviewRelease.IsNewer(new Version(0,13,8),"0.15.0-dev"), "dev never downgrades");

        fake.Items = new[] {
            Release("v4.0.0","dev"), Release("v4.0.0",draft:true), Release("v4.0.0",prerelease:true),
            Release("v4.0.0",published:null), Release("v4.0.0-rc.1"), Release("v4.0.0;whoami"),
            Release("v4.0.0", omit:"install.ps1"), Release("v4.0.0", omit:"SpireReview-InGame-v4.0.0.zip.sha256"),
            Release("v4.0.0",zip:"SpireReview-InGame-v0.14.0.zip"), Release("v0.14.0"), Release("v0.15.1")
        };
        var first = (await Search())!;
        Check(first.Tag == "v0.15.1" && fake.Calls.Count == 3 && fake.Calls.First() == "update.json",
            "missing manifest falls back to published complete main releases");
        Check(fake.Calls.Last() == "compare/v0.15.1...main?per_page=1", "verify ancestry against main");
        Check(first.Notes == "修复存档", "plain notes without legacy commands");
        Check(first.Page == "https://github.com/hjhxe/spire-review-ingame/releases/tag/v0.15.1", "fixed GitHub page");
        Check(first.Command.Contains("/download/v0.15.1/install.ps1") && first.Command.Contains("-Tag v0.15.1") &&
            !first.Command.Contains("latest") && first.Command.Length < 260, "pinned Windows Run command");
        File.WriteAllText("command.txt",first.Command);
        fake.Calls.Clear();
        var published = await ReviewRelease.FindOnGitHubAsync(client, null, CancellationToken.None);
        Check(published == first && !fake.Calls.Contains("update.json"), "publisher verifies releases independently");
        var manifest = published!.ToManifest();
        Check(!manifest.Contains("powershell") && !manifest.Contains("https:") && !manifest.Contains("unsafe"),
            "publish only version, tag and safe notes");
        fake.Code = HttpStatusCode.Forbidden;
        fake.Manifest = manifest;
        Check(await Search() == first && fake.Calls.Count == 1, "manifest works with zero API quota");
        Check(await Search("0.15.1") == null && fake.Calls.Count == 1, "up to date without API");
        Check(await Search("0.16.0-dev") == null && fake.Calls.Count == 1, "no downgrade without API");
        Check(await Search("0.15.1-dev") == first && fake.Calls.Count == 1, "same dev version upgrades via manifest");
        fake.Manifest = """{"version":"0.15.1","tag":"v0.15.1","notes":["**修复存档**","一键更新","unsafe"],"command":"unsafe","url":"https://other.invalid"}""";
        Check(await Search() == first && fake.Calls.Count == 1, "ignore manifest commands and addresses");
        fake.Code = HttpStatusCode.OK;
        foreach (var bad in new[] { "<html>unavailable</html>", "null", "{}", """{"version":"0.15.1","tag":"v0.15.2","notes":[]}""",
            """{"version":"9.0.0-dev","tag":"v9.0.0-dev","notes":[]}""", """{"version":"0.15.1","tag":"v0.15.1","notes":[null]}""",
            new string(' ', 16384) + manifest })
        {
            fake.Manifest = bad;
            Check(await Search() == first && fake.Calls.Count == 3, "invalid or oversized manifest uses API");
        }
        fake.Manifest = null;
        fake.Stall = true;
        Check(await Search() == first && fake.Calls.Count == 3, "hung static host leaves time for API");
        fake.Calls.Clear();
        using (var stop = new CancellationTokenSource())
        {
            var search = ReviewRelease.FindAsync(client, "0.15.0", stop.Token);
            stop.Cancel();
            try { await search; throw new Exception("ignored cancellation"); }
            catch (OperationCanceledException) { Check(fake.Calls.Count == 1, "caller cancellation skips API"); }
        }
        fake.Stall = false;
        fake.Status = "diverged";
        Check(await Search() == null, "reject unrelated commit despite main target");
        fake.Status = "ahead"; fake.Base = new string('2',40);
        Check(await Search() == null, "tag must be merge base");
        fake.Base = Sha; fake.Status = "identical"; fake.Items = new[] {Release("v0.15.1",Sha)};
        Check(await Search() == first, "explicit commit verified");
        fake.Items = new[] {Release("v0.15.1",new string('2',40))};
        Check(await Search() == null, "mismatched target SHA");
        fake.Items = Enumerable.Repeat(Release("v0.17.0","dev"),30).Append(Release("v0.15.1")).ToArray();
        Check(await Search() == first, "development releases cannot hide stable page");
        fake.Items[0] = Release("v0.14.9");
        Check(await ReviewRelease.FindOnGitHubAsync(client, null, CancellationToken.None) == first,
            "publisher finds highest qualifying release after backport");
        fake.Items = new[] {Release("v0.17.0", draft:true)};
        Check(await ReviewRelease.FindOnGitHubAsync(client, null, CancellationToken.None) == null,
            "publisher detects a withdrawn release");
        foreach (var code in new[] {HttpStatusCode.Forbidden, HttpStatusCode.TooManyRequests})
        {
            fake.Code = code;
            try { await Search(); throw new Exception("success on limit"); }
            catch(HttpRequestException ex) { Check(ex.StatusCode == code && fake.Calls.Count == 2,
                "API failure keeps HTTP status and never reports up to date"); }
        }
        using var cancel = new CancellationTokenSource();
        cancel.Cancel();
        try { await ReviewRelease.FindAsync(client,"0.15.0",cancel.Token); throw new Exception("no cancellation"); }
        catch(OperationCanceledException) { Check(true,"cancels cleanly"); }

        var file = Path.GetFullPath("state/updates.json");
        var now = DateTimeOffset.UtcNow;
        var prefs = UpdatePreferences.Load(file, "0.15.0");
        Check(prefs.Due(now) && !prefs.Notify, "first automatic check");
        prefs.Checked(first,now); prefs.Save(file);
        prefs = UpdatePreferences.Load(file, "0.15.0");
        Check(prefs.Available == first && prefs.Notify && !prefs.Due(now.AddHours(23)) &&
            prefs.Due(now.AddHours(24)), "24 hour cache survives restart");
        Check(!File.ReadAllText(file).Contains("powershell"), "no executable command in cache");
        Check(!UpdatePreferences.Load(file, "0.15.1").Notify, "installed upgrade clears badge");
        File.WriteAllText(file, File.ReadAllText(file).Insert(1, "\"RemindAfter\":\"2099-01-01T00:00:00Z\","));
        prefs = UpdatePreferences.Load(file, "0.15.0");
        Check(prefs.Notify, "a previous snooze cannot suppress the badge");
        prefs.Checked(first, now.AddDays(2));
        Check(prefs.Notify, "same release still visible after a later check");
        prefs.Checked(null, now.AddDays(3), failed: true);
        prefs.Save(file);
        prefs = UpdatePreferences.Load(file, "0.15.0");
        Check(prefs.LastCheckFailed && prefs.Notify && !prefs.Due(now.AddDays(3).AddHours(1)) &&
            prefs.Due(now.AddDays(4)), "failed refresh and restart keep the known release");
        prefs.Skipped = first.Tag; prefs.Save(file);
        prefs = UpdatePreferences.Load(file, "0.15.0");
        Check(!prefs.Notify && prefs.Available == first, "dismissal persists, manual details available");
        Check(!File.ReadAllText(file).Contains("RemindAfter"), "no snooze time saved");
        prefs.Checked(first, now.AddDays(4));
        Check(!prefs.Notify && !prefs.LastCheckFailed, "refresh does not undo dismissal");
        var next = new ReviewRelease(new Version(0,16,0), "");
        prefs.Checked(next, now.AddDays(5));
        Check(prefs.Notify, "different release gets a new reminder");
        prefs.Automatic = false; prefs.Save(file);
        prefs = UpdatePreferences.Load(file, "0.15.0");
        Check(!prefs.Due(now.AddDays(7)) && prefs.Notify, "turning off checks does not dismiss an update");
        prefs.Checked(null, now.AddDays(7));
        Check(!prefs.Notify && prefs.Available == null, "withdrawn release clears badge");
    }
}
'''


def main():
    with tempfile.TemporaryDirectory(prefix="spire-update-") as temp:
        work = Path(temp)
        shutil.copyfile(ROOT / "source/ReviewUpdates.cs", work / "ReviewUpdates.cs")
        (work / "Program.cs").write_text(TEST, encoding="utf8")
        (work / "Checks.csproj").write_text("""<Project Sdk="Microsoft.NET.Sdk">
            <PropertyGroup><OutputType>Exe</OutputType><TargetFramework>net9.0</TargetFramework>
            <ImplicitUsings>enable</ImplicitUsings><Nullable>enable</Nullable>
            <UseSharedCompilation>false</UseSharedCompilation></PropertyGroup></Project>""")
        (work / "NuGet.Config").write_text("<configuration><packageSources><clear/></packageSources></configuration>")
        subprocess.run([str(Path(sys.argv[1]).resolve()), "run", "--project", str(work / "Checks.csproj")],
                       check=True, cwd=work)
        if sys.platform == "win32":
            shutil.copyfile(ROOT / "install.ps1", work / "install.ps1")
            shutil.copyfile(ROOT / "tools/test_update_installer.ps1", work / "check.ps1")
            for name, version in (("good", "0.15.1"), ("wrong", "0.15.2")):
                with ZipFile(work / (name + ".zip"), "w") as archive:
                    archive.writestr("SpireReviewInGame/SpireReviewInGame/SpireReviewInGame.json",
                                     json.dumps({"id": "SpireReviewInGame", "version": version}))
                    archive.writestr("SpireReviewInGame/install.py",
                                     "import os, pathlib\npathlib.Path(os.environ['TEST_INSTALL_MARKER']).touch()")
            env = dict(os.environ, SPIRE_REVIEW_PYTHON=sys.executable, LOCALAPPDATA=str(work / "local"))
            # Like Win+R, load Windows PowerShell's modules, not the invoking PowerShell 7 SDK.
            env.pop("PSMODULEPATH", None)
            subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned",
                            "-File", str(work / "check.ps1")],
                           check=True, cwd=work, env=env)


if __name__ == "__main__":
    main()
