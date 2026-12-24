using System.Net.Http.Headers;
using SpireReviewInGame;

// Run after publication. A failed API check must leave the previous file untouched.
using var http = new HttpClient();
if (Environment.GetEnvironmentVariable("GITHUB_TOKEN") is { Length: > 0 } token)
    http.DefaultRequestHeaders.Authorization = new AuthenticationHeaderValue("Bearer", token);

var release = await ReviewRelease.FindOnGitHubAsync(http, installed: null, CancellationToken.None);
if (release == null)
    File.Delete("update.json"); // No eligible release remains. Clients will check the API.
else
    File.WriteAllText("update.json", release.ToManifest() + "\n");
