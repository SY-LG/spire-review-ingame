using System;
using System.IO;
using System.Linq;
using System.Text;
using System.Text.Json;
using MegaCrit.Sts2.Core.Entities.Relics;
using SpireReview.Protocol;
using SpireHost.Driver;
using SpireHost.Obs;
using SpireHost.Obs.Encoding;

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
                var policy = new ReplayPolicy(decision =>
                {
                    encoder.EncodeDecision(decision, 1, step, 0);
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
                        encoder.EncodeDecision(decision, 1, step, 0);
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
                Respond(output, frame, error ?? (frame is null ? result.Abort?.Signature ?? "run ended before next decision" : null), evidence);
            }
            catch (Exception exception)
            {
                Respond(output, null, exception.Message);
            }
        }
        return 0;
    }

    private static void Respond(TextWriter output, byte[]? frame, string? error, RelicEvidence? evidence = null)
    {
        output.WriteLine("@room-replay " + JsonSerializer.Serialize(new { frame, error, evidence }));
    }

    private sealed record MeltedSlot(int pos, string id);

    // Saves persist IsMelted but not the runtime Status. Some relics reset to
    // Normal after melting. Only restore Disabled when recorded at room start.
    private sealed class RestoreMeltedRelics : IRunLifecycle
    {
        public string Name => "review:restore-melted-relics";
        public MeltedSlot[] Disabled { get; set; } = [];

        public void OnRunSetUp(RunContext ctx)
        {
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
