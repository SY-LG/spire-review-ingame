using System;
using System.IO;
using System.Linq;
using System.Text;
using System.Threading.Tasks;
using MegaCrit.Sts2.Core.Saves;

namespace SpireReviewInGame;

/// <summary>
/// Pure-local ISaveStore confined strictly to a per-session temporary directory under
/// %LOCALAPPDATA%\SpireReview\practice\&lt;sessionId&gt;\. Never touches official profile
/// directories or CloudSaveStore.
/// </summary>
internal sealed class PracticeSaveStore : ISaveStore
{
    private readonly string _rootDir;
    private readonly string _normalizedRoot;

    public string RootDirectory => _rootDir;

    public PracticeSaveStore(string sessionDirectory)
    {
        if (string.IsNullOrWhiteSpace(sessionDirectory))
            throw new ArgumentException("Session directory must not be empty.", nameof(sessionDirectory));
        _rootDir = Path.GetFullPath(sessionDirectory);
        _normalizedRoot = _rootDir.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar)
            + Path.DirectorySeparatorChar;
        Directory.CreateDirectory(_rootDir);
    }

    public static string GetPracticeBaseDirectory() =>
        Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "SpireReview",
            "practice");

    /// <summary>
    /// Removes orphaned practice session directories left behind by a previous crash or force-quit.
    /// </summary>
    public static int CleanupOrphanedSessions(string? activeSessionDir = null)
    {
        var baseDir = GetPracticeBaseDirectory();
        if (!Directory.Exists(baseDir))
            return 0;
        var activeFull = string.IsNullOrWhiteSpace(activeSessionDir)
            ? null
            : Path.GetFullPath(activeSessionDir).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
        int removed = 0;
        foreach (var dir in Directory.GetDirectories(baseDir))
        {
            var full = Path.GetFullPath(dir).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
            if (activeFull is not null && string.Equals(full, activeFull, StringComparison.OrdinalIgnoreCase))
                continue;
            try
            {
                Directory.Delete(full, recursive: true);
                removed++;
            }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
        }
        return removed;
    }

    public void DeleteSessionDirectory()
    {
        try
        {
            if (Directory.Exists(_rootDir))
                Directory.Delete(_rootDir, recursive: true);
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
    }

    public string GetFullPath(string filename)
    {
        if (string.IsNullOrWhiteSpace(filename))
            return _rootDir;

        var relative = filename.Replace('\\', '/').Trim();
        // Strip Godot user:// or rooted prefixes so every path maps strictly inside _rootDir.
        if (relative.StartsWith("user://", StringComparison.OrdinalIgnoreCase))
            relative = relative["user://".Length..];
        if (Path.IsPathRooted(relative))
        {
            // If caller passed a path already inside _rootDir, keep relative; otherwise strip root.
            var fullCandidate = Path.GetFullPath(relative);
            if (fullCandidate.StartsWith(_normalizedRoot, StringComparison.OrdinalIgnoreCase))
                return fullCandidate;
            var root = Path.GetPathRoot(relative) ?? "";
            relative = relative[root.Length..];
        }
        relative = relative.TrimStart('/', '\\');
        var segments = relative
            .Split(new[] { '/', '\\' }, StringSplitOptions.RemoveEmptyEntries)
            .Where(s => s != "." && s != "..")
            .ToArray();
        var combined = segments.Length == 0 ? _rootDir : Path.Combine(new[] { _rootDir }.Concat(segments).ToArray());
        var resolved = Path.GetFullPath(combined);
        if (!string.Equals(resolved, _rootDir, StringComparison.OrdinalIgnoreCase) &&
            !resolved.StartsWith(_normalizedRoot, StringComparison.OrdinalIgnoreCase))
        {
            throw new InvalidOperationException($"PracticeSaveStore path escaped sandbox root: {filename}");
        }
        return resolved;
    }

    public string? ReadFile(string path)
    {
        var full = GetFullPath(path);
        return File.Exists(full) ? File.ReadAllText(full, Encoding.UTF8) : null;
    }

    public async Task<string?> ReadFileAsync(string path)
    {
        var full = GetFullPath(path);
        return File.Exists(full) ? await File.ReadAllTextAsync(full, Encoding.UTF8).ConfigureAwait(false) : null;
    }

    public void WriteFile(string path, string content)
    {
        var full = GetFullPath(path);
        EnsureParentDirectory(full);
        AtomicWrite(full, Encoding.UTF8.GetBytes(content));
    }

    public void WriteFile(string path, byte[] content)
    {
        var full = GetFullPath(path);
        EnsureParentDirectory(full);
        AtomicWrite(full, content);
    }

    public Task WriteFileAsync(string path, string content)
    {
        WriteFile(path, content);
        return Task.CompletedTask;
    }

    public Task WriteFileAsync(string path, byte[] content)
    {
        WriteFile(path, content);
        return Task.CompletedTask;
    }

    public bool FileExists(string path) => File.Exists(GetFullPath(path));

    public bool DirectoryExists(string path) => Directory.Exists(GetFullPath(path));

    public void DeleteFile(string path)
    {
        var full = GetFullPath(path);
        if (File.Exists(full))
            File.Delete(full);
    }

    public void RenameFile(string sourcePath, string destinationPath)
    {
        var src = GetFullPath(sourcePath);
        var dst = GetFullPath(destinationPath);
        if (!File.Exists(src))
            return;
        EnsureParentDirectory(dst);
        File.Move(src, dst, overwrite: true);
    }

    public string[] GetFilesInDirectory(string directoryPath)
    {
        var full = GetFullPath(directoryPath);
        if (!Directory.Exists(full))
            return Array.Empty<string>();
        return Directory.GetFiles(full)
            .Select(f => Path.GetRelativePath(_rootDir, f).Replace('\\', '/'))
            .ToArray();
    }

    public string[] GetDirectoriesInDirectory(string directoryPath)
    {
        var full = GetFullPath(directoryPath);
        if (!Directory.Exists(full))
            return Array.Empty<string>();
        return Directory.GetDirectories(full)
            .Select(d => Path.GetRelativePath(_rootDir, d).Replace('\\', '/'))
            .ToArray();
    }

    public void CreateDirectory(string directoryPath)
    {
        Directory.CreateDirectory(GetFullPath(directoryPath));
    }

    public void DeleteDirectory(string directoryPath)
    {
        var full = GetFullPath(directoryPath);
        if (string.Equals(full, _rootDir, StringComparison.OrdinalIgnoreCase))
            return;
        if (Directory.Exists(full))
            Directory.Delete(full, recursive: true);
    }

    public void DeleteTemporaryFiles(string directoryPath)
    {
        var full = GetFullPath(directoryPath);
        if (!Directory.Exists(full))
            return;
        foreach (var file in Directory.GetFiles(full, "*.tmp"))
        {
            try { File.Delete(file); } catch (IOException) { }
        }
    }

    public DateTimeOffset GetLastModifiedTime(string path)
    {
        var full = GetFullPath(path);
        return File.Exists(full) ? new DateTimeOffset(File.GetLastWriteTimeUtc(full), TimeSpan.Zero) : DateTimeOffset.MinValue;
    }

    public int GetFileSize(string path)
    {
        var full = GetFullPath(path);
        return File.Exists(full) ? (int)Math.Min(int.MaxValue, new FileInfo(full).Length) : 0;
    }

    public void SetLastModifiedTime(string path, DateTimeOffset time)
    {
        var full = GetFullPath(path);
        if (File.Exists(full))
            File.SetLastWriteTimeUtc(full, time.UtcDateTime);
    }

    private static void EnsureParentDirectory(string fullPath)
    {
        var dir = Path.GetDirectoryName(fullPath);
        if (!string.IsNullOrEmpty(dir))
            Directory.CreateDirectory(dir);
    }

    private static void AtomicWrite(string fullPath, byte[] bytes)
    {
        var tmp = fullPath + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            File.WriteAllBytes(tmp, bytes);
            File.Move(tmp, fullPath, overwrite: true);
        }
        finally
        {
            if (File.Exists(tmp))
            {
                try { File.Delete(tmp); } catch (IOException) { }
            }
        }
    }
}
