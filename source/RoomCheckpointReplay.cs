using System;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using MegaCrit.Sts2.Core.Entities.Relics;
using SpireReview.Protocol;
using SpireHost.Driver;
using SpireHost.Obs;
using SpireHost.Obs.Encoding;
using SpireHost.Obs.Schema;

namespace SpireHost.Search;

/// <summary>Replays one saved room and its recorded actions for offline review.</summary>
public static class RoomCheckpointReplay
{
    public static int Serve(HostSession session)
    {
        var melted = new RestoreMeltedRelics();
        session.Registry.SetLifecycle(melted);
        using var output = new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false), leaveOpen: true) { AutoFlush = true };
        string? line;
        while ((line = Console.ReadLine()) is not null)
        {
            try
            {
                using var request = JsonDocument.Parse(line);
                var data = request.RootElement;
                var source = data.GetProperty("save").GetString()!;
                melted.Disabled = data.GetProperty("disabledMelted").Deserialize<MeltedSlot[]>()!;
                var counters = data.GetProperty("counterStates").Deserialize<CounterState[]>()!;
                var page = data.TryGetProperty("pageNumber", out var number)
                    ? number.Deserialize<PageNumber>() : null;
                var prefix = data.GetProperty("actions").EnumerateArray().Select(item => item.GetInt32()).ToArray();
                var fork = data.GetProperty("fork").GetInt32();
                var seed = data.GetProperty("seed").GetUInt64();
                var flags = data.GetProperty("flags").GetInt32();
                var encoder = ObsRuntime.NewEncoder(ObsModule.Current);
                encoder.Options = EncoderOptions.FromResetFlags(flags, 0, -1);
                int step = 0;
                byte[]? frame = null;
                RelicEvidence? evidence = null;
                string? error = null;
                void Encode(Decision decision)
                {
                    if (step != 0 || page is null)
                    {
                        encoder.EncodeDecision(decision, 1, step, 0);
                        return;
                    }
                    // PageVars is the rendered description. Never write to the
                    // event model, an option, or the state seen by the game.
                    if (decision.Kind != DecisionKind.Event || decision.Context is not EventContext ec ||
                        ec.Finished || ec.EventId != page.eventId || ec.PageKey != page.pageKey ||
                        ec.Options.Count < 2 || ec.Options.Any(b => b.Vars.Any(v => v.Key == page.key)) ||
                        ec.PageVars.Count(v => v.Key == page.key) != 1 ||
                        RelicEvidence.Capture(decision.Episode.Run.Players.Single())?.digest != page.digest)
                        throw new InvalidDataException("Unverified event description at room entry.");
                    int index = ec.PageVars.FindIndex(v => v.Key == page.key);
                    var original = ec.PageVars[index];
                    try
                    {
                        ec.PageVars[index] = new(original.Key, page.value);
                        encoder.EncodeDecision(decision, 1, step, 0);
                    }
                    finally { ec.PageVars[index] = original; }
                    var body = encoder.Payload[(SchemaV1.HeaderLen * 4)..];
                    if (Convert.ToHexString(SHA256.HashData(body)) != page.bodySha)
                        throw new InvalidDataException("Event opening differs from the recorded observation.");
                }
                var policy = new ReplayPolicy(decision =>
                {
                    // A transient status can also be absent on a relic with no
                    // displayed counter. Restore only the room entry, before any
                    // actions or forks. Later changes belong to the game itself.
                    if (step == 0 && counters.Length != 0)
                        RestoreCounters(decision, counters);
                    Encode(decision);
                    if (step == prefix.Length)
                    {
                        frame = encoder.Payload.ToArray();
                        if (frame[64 + 19 * 4] == 0 && decision.Episode.Run.Players.Count == 1)
                            evidence = RelicEvidence.Capture(decision.Episode.Run.Players[0]);
                        throw new PolicyStopException("captured room decision");
                    }
                    if (step == fork)
                    {
                        var before = encoder.Payload.ToArray();
                        var player = before[64 + 19 * 4] == 0 && decision.Episode.Run.Players.Count == 1
                            ? decision.Episode.Run.Players[0] : null;
                        var relicsBefore = player is null ? null : RelicEvidence.Capture(player);
                        Resampler.Rerandomise(decision.Episode, encoder, seed, PileOrder.Canonical, resampleMacroState: true);
                        Encode(decision);
                        var relicsAfter = player is null ? null : RelicEvidence.Capture(player);
                        if (!SearchExtension.SameFrame(encoder.Payload, before) ||
                            (player is not null && (relicsBefore is null || relicsBefore.digest != relicsAfter?.digest)))
                        {
                            error = "resampling changed the visible position";
                            throw new PolicyStopException(error);
                        }
                    }
                    int action = prefix[step++];
                    if ((uint)action >= (uint)decision.Actions.Count)
                    {
                        error = "recorded action is unavailable";
                        throw new PolicyStopException(error);
                    }
                    return action;
                });
                var spec = new EpisodeSpec { Characters = Array.Empty<string>(), SavedRunJson = File.ReadAllText(source) };
                var options = new EpisodeOptions { AutoSingle = false, AutoGold = false, AllowAbandon = false,
                    MaxPolicyDecisions = prefix.Length + 2 };
                var result = session.RunEpisode(spec, policy, options);
                // Only an executed branch with a confirmed single-player death is a scored terminal.
                // A missing observation can also mean an abort, truncation or an incomplete prefix.
                bool death = frame is null && error is null && fork >= 0 && fork < prefix.Length
                    && step == prefix.Length && result.Outcome == EpisodeOutcome.Loss
                    && result.Abort is null && result.FinalHps is [<= 0];
                if (frame is null && !death)
                    error ??= result.Abort?.Signature ?? "run ended before next decision";
                Respond(output, frame, error, evidence, death);
            }
            catch (Exception exception)
            {
                Respond(output, null, exception.Message);
            }
        }
        return 0;
    }

    private static void Respond(TextWriter output, byte[]? frame, string? error, RelicEvidence? evidence = null,
        bool death = false)
    {
        output.WriteLine("@room-replay " + JsonSerializer.Serialize(new { frame, error, evidence, death }));
    }

    private sealed record MeltedSlot(int pos, string id);

    private sealed record PageNumber(string eventId, string pageKey, string key, int value, string digest, string bodySha);

    private sealed record CounterState(int pos, string id, int counter, string was, string status, string digest);

    private static void RestoreCounters(Decision decision, CounterState[] states)
    {
        var player = decision.Episode.Run.Players.Single();
        var evidence = RelicEvidence.Capture(player)
            ?? throw new InvalidDataException("Missing relic evidence at room entry.");
        if (states.Select(state => state.pos).Distinct().Count() != states.Length)
            throw new InvalidDataException("Duplicate relic status at room entry.");
        foreach (var state in states)
        {
            if (state.digest != evidence.digest || (uint)state.pos >= (uint)evidence.ids.Length ||
                state.id != evidence.ids[state.pos] || state.counter != evidence.counters[state.pos])
                throw new InvalidDataException("Relic counter does not match the checkpoint.");
            var relic = player.Relics[state.pos];
            if (relic.IsMelted || relic.IsUsedUp || relic.Status.ToString() != state.was)
                throw new InvalidDataException("Unexpected relic state at room entry.");
            relic.Status = (relic.Status, state.status, state.counter) switch
            {
                (RelicStatus.Active, nameof(RelicStatus.Normal), >= 0) => RelicStatus.Normal,
                (RelicStatus.Normal, nameof(RelicStatus.Active), >= 0) => RelicStatus.Active,
                (RelicStatus.Normal, nameof(RelicStatus.Disabled), -1) when !relic.ShowCounter => RelicStatus.Disabled,
                _ => throw new InvalidDataException("Invalid relic activation change.")
            };
        }
    }

    // Saves persist IsMelted but not the runtime Status. Some relics reset to
    // Normal after melting. Only restore Disabled when recorded at room start.
    private sealed class RestoreMeltedRelics : IRunLifecycle
    {
        public string Name => "review:restore-melted-relics";
        public MeltedSlot[] Disabled { get; set; } = [];

        public void OnRunSetUp(RunContext ctx)
        {
            RelicEvidence.RestoreAfterLoad(ctx.LocalPlayer, static (relic, status) => relic.Status = status);
            foreach (var slot in Disabled)
            {
                var relic = ctx.LocalPlayer.Relics[slot.pos];
                if (relic.Id.Entry != slot.id || !relic.IsWax || !relic.IsMelted)
                    throw new InvalidDataException("Melted relic does not match the checkpoint.");
                if (relic.Status == RelicStatus.Normal)
                    relic.Status = RelicStatus.Disabled;
            }
        }

        public void OnRoomEntered(RunContext ctx) { }
        public void OnEpisodeEnd(RunContext ctx) { }
    }

    private sealed class ReplayPolicy(Func<Decision, int> decide) : IPolicy
    {
        public int Decide(Decision decision) => decide(decision);
    }
}
