using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Entities.Relics;
using MegaCrit.Sts2.Core.Models;
using SpireHost.Driver;
using SpireHost.Obs;
using SpireHost.Obs.Encoding;
using SpireReview.Protocol;

namespace SpireHost.Search;

/// <summary>
/// Replays a single combat from its room-entry checkpoint save for baseline verification
/// and (in P4) model takeover / per-turn comparison.
/// </summary>
public static class CombatCheckpointReplay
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
                var response = HandleRequest(session, melted, request.RootElement, output);
                output.WriteLine("@combat-replay " + JsonSerializer.Serialize(response));
            }
            catch (Exception exception)
            {
                output.WriteLine("@combat-replay " + JsonSerializer.Serialize(new { ok = false, error = exception.Message }));
            }
        }
        return 0;
    }

    private static object HandleRequest(HostSession session, RestoreMeltedRelics melted, JsonElement data, TextWriter output)
    {
        var source = data.GetProperty("save").GetString()!;
        var mode = data.TryGetProperty("mode", out var modeEl) ? (modeEl.GetString() ?? "baseline") : "baseline";
        var flags = data.TryGetProperty("flags", out var flagsEl) ? flagsEl.GetInt32() : 134216475;
        melted.Disabled = data.TryGetProperty("disabledMelted", out var dmEl)
            ? (dmEl.Deserialize<MeltedSlot[]>() ?? [])
            : [];
        var eventActions = data.TryGetProperty("eventActions", out var evEl)
            ? evEl.EnumerateArray().Select(item => item.GetInt32()).ToArray()
            : [];
        var eventChoiceKeys = data.TryGetProperty("eventChoiceKeys", out var eckEl)
            ? eckEl.EnumerateArray().Where(item => item.ValueKind == JsonValueKind.String).Select(item => item.GetString()!).ToArray()
            : [];
        var recordedActions = data.TryGetProperty("actions", out var actEl)
            ? actEl.EnumerateArray().Select(ParseRecordedAction).ToArray()
            : [];

        if (mode == "baseline")
        {
            bool captureFrames = data.TryGetProperty("captureFrames", out var cfEl) && cfEl.ValueKind == JsonValueKind.True;
            return RunBaseline(session, melted, source, flags, eventActions, eventChoiceKeys, recordedActions, captureFrames);
        }

        if (mode == "takeover")
        {
            int fromTurn = data.TryGetProperty("fromTurn", out var ftEl) ? ftEl.GetInt32() : 1;
            int maxTurns = data.TryGetProperty("maxTurns", out var mtEl) ? mtEl.GetInt32() : 0;
            int maxSteps = data.TryGetProperty("maxSteps", out var msEl) ? msEl.GetInt32() : 250;
            return RunTakeover(session, melted, source, flags, eventActions, eventChoiceKeys, recordedActions, fromTurn, maxTurns, maxSteps, output);
        }

        return new { ok = false, error = $"unsupported combat replay mode: {mode}" };
    }

    // The first post-combat decision is the only admissible observation.
    // Failing to encode it must not invalidate a verified action sequence.
    private static string? RewardFrame(ObsEncoder encoder, Decision decision, int step)
    {
        if (decision.Kind != DecisionKind.Reward) return null;
        try
        {
            encoder.EncodeDecision(decision, 1, step, 0);
            return Convert.ToBase64String(encoder.Payload);
        }
        catch (Exception)
        {
            return null; // The bridge reports the missing estimate separately.
        }
    }

    private static object RunBaseline(
        HostSession session,
        RestoreMeltedRelics lifecycle,
        string savePath,
        int flags,
        int[] eventActions,
        string[] eventChoiceKeys,
        RecordedAction[] recordedActions,
        bool captureFrames)
    {
        var encoder = ObsRuntime.NewEncoder(ObsModule.Current);
        encoder.Options = EncoderOptions.FromResetFlags(flags, 0, -1);

        int eventIdx = 0;
        int eventKeyIdx = 0;
        int actIdx = 0;
        int hostStep = 0;
        int lastTurnCaptured = -1;
        bool combatStarted = false;
        bool combatFinished = false;
        bool? combatWon = null;
        string? error = null;

        var pendingChoiceItems = new Queue<ChoicePick>();
        bool pendingChoiceNeedsConfirm = false;

        var turnStartSnapshots = new Dictionary<int, object>();
        var stepMismatches = new List<string>();
        var frameDigests = new List<object>();
        var stepFrames = new List<object>();
        var resolvedHostActions = new List<int>();
        object? finalSnapshot = null;
        string? openingDigest = null, rewardFrame = null;

        // A queued potion can share the final CardSelect observation with the choice.
        // It still executes as its own matched action, with no intervening Advisor poll.
        RecordedAction? queuedChoice = null;
        int choiceStartStep = -1;

        void RecordDigest(RecordedAction rec, long serial)
        {
            if (serial <= 0 || encoder.Payload.Length <= 64) return;
            var bodySha = Convert.ToHexString(SHA256.HashData(encoder.Payload.Slice(64))).ToLowerInvariant();
            frameDigests.Add(new { seq = rec.Seq, serial, session = rec.Session, bodySha });
        }

        // actIdx advances once per committed input. While draining a selection it
        // stays immediately after its owner, including the optional confirmation.
        int actionStartStep = 0;
        void RecordStepFrame(int turn, int chosenAction, string phase)
        {
            if (queuedChoice is { } choice)
                RecordDigest(choice, choice.Serial - choice.CombatCards!.Length + (hostStep - choiceStartStep));
            if (captureFrames && encoder.Payload.Length > 0)
            {
                stepFrames.Add(new
                {
                    turn,
                    step = hostStep,
                    seq = recordedActions[actIdx - 1].Seq,
                    substep = hostStep - actionStartStep,
                    phase,
                    action = chosenAction,
                    frame = Convert.ToBase64String(encoder.Payload),
                });
            }
        }

        var policy = new ReplayPolicy(decision =>
        {
            var run = decision.Episode.Run;
            var player = run.Players[0];
            var combat = CombatManager.Instance.DebugOnlyGetState();
            bool inCombat = combat is not null && CombatManager.Instance.IsInProgress;

            // 1. Pre-combat event room choices (if room-entry save starts in an EventRoom)
            if (!inCombat && !combatStarted)
            {
                if (TryMatchPreCombatEvent(decision, eventActions, ref eventIdx, eventChoiceKeys, ref eventKeyIdx, out int evAct, out string? evErr))
                    return evAct;
                error = evErr ?? $"expected combat to start from checkpoint, still in {decision.Kind}";
                throw new PolicyStopException(error);
            }

            // 2. Combat has ended -> capture final post-combat snapshot and stop cleanly
            if (!inCombat && combatStarted)
            {
                combatFinished = true;
                combatWon = player.Creature.IsAlive;
                finalSnapshot = CaptureSnapshot(player, null);
                if (captureFrames) rewardFrame = RewardFrame(encoder, decision, hostStep);
                throw new PolicyStopException("combat_finished");
            }

            combatStarted = true;
            int curTurn = combat!.RoundNumber;
            if (queuedChoice is null && !pendingChoiceNeedsConfirm && actIdx < recordedActions.Length
                && recordedActions[actIdx].QueuedFromPick >= 0)
            {
                queuedChoice = recordedActions[actIdx];
                choiceStartStep = hostStep;
            }

            PotionModel? pendingPotion = null;
            bool applyingQueuedPotion = false;
            if (queuedChoice is { } choice)
            {
                int pick = hostStep - choiceStartStep;
                int count = choice.CombatCards?.Length ?? 0;
                int useIndex = pick == 0 ? actIdx + 1 : actIdx;
                var use = useIndex < recordedActions.Length ? recordedActions[useIndex] : null;
                applyingQueuedPotion = pick == count + 1;
                if (choice.Verb != "choice_result" || count == 0 || choice.QueuedFromPick > count
                    || choice.Round != curTurn || choice.Serial <= count || choice.Session.Length == 0
                    || use is null || use.Verb != "use_potion" || use.Seq != choice.Seq + 1
                    || use.Session != choice.Session || use.Serial != choice.Serial || use.Round != curTurn
                    || use.Slot < 0 || use.Slot >= player.PotionSlots.Count
                    || player.PotionSlots[use.Slot] is not { } potion || potion.Id.Entry != use.PotionId
                    || (applyingQueuedPotion ? decision.Kind != DecisionKind.Combat : decision.Kind != DecisionKind.CardSelect)
                    || (pick == count && FindVerb(decision, Verb.ConfirmSelection) < 0))
                {
                    error = $"seq={choice.Seq} T{curTurn}: queued potion or selection phase mismatch";
                    throw new PolicyStopException(error);
                }
                if (!applyingQueuedPotion && pick >= choice.QueuedFromPick)
                    pendingPotion = potion;
            }

            // Restore the live request flag only while observing the selection. EnqueueManualUse
            // here would also schedule an effect, duplicating the subsequent use_potion action.
            bool wasQueued = pendingPotion?.IsQueued ?? false;
            // Compare the independent openings before restoring a queued player input.
            if (captureFrames && hostStep == 0 && pendingPotion is not null)
            {
                encoder.EncodeDecision(decision, 1, hostStep, 0);
                openingDigest = Convert.ToHexString(SHA256.HashData(encoder.Payload.Slice(64)));
            }
            try
            {
                if (pendingPotion is not null) pendingPotion.IsQueued = true;
                encoder.EncodeDecision(decision, 1, hostStep, 0);
                if (captureFrames && hostStep == 0)
                    openingDigest ??= Convert.ToHexString(SHA256.HashData(encoder.Payload.Slice(64)));
            }
            finally
            {
                if (pendingPotion is not null) pendingPotion.IsQueued = wasQueued;
            }

            // Capture unified turn boundary snapshot: first player decision of turn T
            if (curTurn > lastTurnCaptured)
            {
                lastTurnCaptured = curTurn;
                turnStartSnapshots[curTurn] = CaptureSnapshot(player, combat);
            }

            // 3. Continue draining an active multi-card choice_result
            if (pendingChoiceItems.Count > 0 || pendingChoiceNeedsConfirm)
            {
                if (decision.Kind == DecisionKind.CardSelect)
                {
                    if (pendingChoiceItems.Count > 0)
                    {
                        var pick = pendingChoiceItems.Dequeue();
                        int idx = MatchChoicePick(decision, pick);
                        if (idx < 0)
                        {
                            error = $"choice_result item mismatch at T{curTurn} ({DescribePick(pick)})";
                            throw new PolicyStopException(error);
                        }
                        RecordStepFrame(curTurn, idx, "pick");
                        resolvedHostActions.Add(idx);
                        hostStep++;
                        return idx;
                    }
                    if (pendingChoiceNeedsConfirm)
                    {
                        pendingChoiceNeedsConfirm = false;
                        int confirmIdx = FindVerb(decision, Verb.ConfirmSelection);
                        if (confirmIdx >= 0)
                        {
                            RecordStepFrame(curTurn, confirmIdx, "confirm");
                            resolvedHostActions.Add(confirmIdx);
                            hostStep++;
                            return confirmIdx;
                        }
                    }
                }
                else
                {
                    // Selection closed automatically after picking the last required card
                    if (pendingChoiceItems.Count != 0)
                    {
                        error = $"seq={recordedActions[actIdx-1].Seq} T{curTurn}: selection closed with unconsumed picks";
                        throw new PolicyStopException(error);
                    }
                    pendingChoiceNeedsConfirm = false;
                }
            }

            // Auto-skip/confirm if host offers a single forced ConfirmSelection not separately recorded
            if (actIdx >= recordedActions.Length)
            {
                error = $"recorded actions exhausted at T{curTurn} ({decision.Kind}, actions={decision.Actions.Count})";
                throw new PolicyStopException(error);
            }

            var rec = recordedActions[actIdx++];
            actionStartStep = hostStep;

            // Expand choice_result into sub-picks
            if (rec.Verb == "choice_result")
            {
                CheckStepState(rec, player, curTurn, -1, stepMismatches);
                if (decision.Kind != DecisionKind.CardSelect)
                {
                    error = $"seq={rec.Seq} T{curTurn}: recorded choice_result but host is in {decision.Kind}";
                    throw new PolicyStopException(error);
                }
                var picks = BuildChoicePicks(rec);
                if (picks.Count == 0)
                {
                    int skipIdx = FindVerb(decision, Verb.Skip);
                    if (skipIdx < 0) skipIdx = FindVerb(decision, Verb.ConfirmSelection);
                    if (skipIdx < 0)
                    {
                        error = $"seq={rec.Seq} T{curTurn}: empty choice_result with no skip/confirm";
                        throw new PolicyStopException(error);
                    }
                    RecordStepFrame(curTurn, skipIdx, "empty");
                    resolvedHostActions.Add(skipIdx);
                    hostStep++;
                    return skipIdx;
                }
                for (int i = 1; i < picks.Count; i++)
                    pendingChoiceItems.Enqueue(picks[i]);
                pendingChoiceNeedsConfirm = true;
                int firstIdx = MatchChoicePick(decision, picks[0]);
                if (firstIdx < 0)
                {
                    error = $"seq={rec.Seq} T{curTurn}: choice_result first pick mismatch ({DescribePick(picks[0])})";
                    throw new PolicyStopException(error);
                }
                RecordStepFrame(curTurn, firstIdx, "pick");
                resolvedHostActions.Add(firstIdx);
                hostStep++;
                return firstIdx;
            }

            int matched = MatchRecordedAction(decision, rec, combat);
            if (matched < 0)
            {
                error = $"seq={rec.Seq} T{curTurn}: could not match {rec.Verb} card={rec.CardId} potion={rec.PotionId} target={rec.TargetSlot ?? rec.TargetModel} in {decision.Kind}";
                throw new PolicyStopException(error);
            }

            int cardCost = -1;
            if (rec.Verb == "play_card" && decision.Actions[matched].Source.Kind == RefKind.Card)
            {
                var c = decision.Actions[matched].Source.Card;
                cardCost = c.EnergyCost.CostsX ? (player.PlayerCombatState?.Energy ?? 0) : Math.Max(0, c.EnergyCost.GetAmountToSpend());
            }
            CheckStepState(rec, player, curTurn, cardCost, stepMismatches);

            if (applyingQueuedPotion)
                queuedChoice = null; // The shared serial belongs to the preceding confirmation.
            else
                RecordDigest(rec, rec.Serial);

            RecordStepFrame(curTurn, matched, "action");
            resolvedHostActions.Add(matched);
            hostStep++;
            return matched;
        });

        var spec = new EpisodeSpec { Characters = Array.Empty<string>(), SavedRunJson = File.ReadAllText(savePath) };
        var options = new EpisodeOptions
        {
            AutoSingle = false,
            AutoGold = false,
            AllowAbandon = false,
            MaxPolicyDecisions = Math.Max(300, recordedActions.Length * 4 + eventActions.Length + 20),
        };
        lifecycle.OnEpisodeEndCallback = ctx =>
        {
            if (combatStarted && finalSnapshot is null)
                finalSnapshot = CaptureSnapshot(ctx.LocalPlayer, CombatManager.Instance.DebugOnlyGetState());
        };
        EpisodeResult result;
        try
        {
            result = session.RunEpisode(spec, policy, options);
        }
        finally
        {
            lifecycle.OnEpisodeEndCallback = null;
        }

        // Strict termination classification: never silently treat engine Abort or incomplete replay as normal defeat
        if (error is null)
        {
            if (result.Abort is not null)
            {
                error = "engine_aborted:" + result.Abort.Signature;
            }
            else if (!combatStarted)
            {
                error = "combat_never_started:" + result.Outcome;
            }
            else if (!combatFinished)
            {
                if (result.Outcome == EpisodeOutcome.Loss)
                {
                    combatFinished = true;
                    combatWon = false;
                }
                else if (result.Outcome == EpisodeOutcome.Win)
                {
                    combatFinished = true;
                    combatWon = true;
                }
                else
                {
                    error = $"combat_terminated_unexpectedly:{result.Outcome}({result.TruncatedBy})";
                }
            }
            if (error is null && actIdx < recordedActions.Length)
            {
                error = $"unconsumed_recorded_actions:{actIdx}/{recordedActions.Length}";
            }
            if (error is null && pendingChoiceItems.Count > 0)
                error = $"unconsumed_choice_picks:{pendingChoiceItems.Count}";
        }

        return new
        {
            ok = error is null && combatStarted && combatFinished && stepMismatches.Count == 0,
            mode = "baseline",
            error,
            combatStarted,
            combatFinished,
            combatWon,
            outcome = result.Outcome.ToString(),
            truncatedBy = result.TruncatedBy,
            stepsRecorded = recordedActions.Length,
            stepsConsumed = actIdx,
            hostSteps = hostStep,
            stepMismatches,
            turnStartSnapshots,
            finalSnapshot,
            openingDigest,
            rewardFrame,
            frameDigests,
            stepFrames = captureFrames ? stepFrames : null,
            resolvedHostActions,
            abort = result.Abort?.Signature,
        };
    }

    private static object RunTakeover(
        HostSession session,
        RestoreMeltedRelics lifecycle,
        string savePath,
        int flags,
        int[] eventActions,
        string[] eventChoiceKeys,
        RecordedAction[] recordedActions,
        int fromTurn,
        int maxTurns,
        int maxSteps,
        TextWriter output)
    {
        if (fromTurn < 1) fromTurn = 1;
        var encoder = ObsRuntime.NewEncoder(ObsModule.Current);
        encoder.Options = EncoderOptions.FromResetFlags(flags, 0, -1);

        int eventIdx = 0;
        int eventKeyIdx = 0;
        int actIdx = 0;
        int hostStep = 0;
        int modelSteps = 0;
        int prevModelAction = -1;
        int lastTurnSeen = -1;
        bool combatStarted = false;
        bool combatFinished = false;
        bool stoppedAtTurnLimit = false;
        bool inTakeover = false;
        bool? combatWon = null;
        string? error = null;

        var pendingChoiceItems = new Queue<ChoicePick>();
        bool pendingChoiceNeedsConfirm = false;

        object? startSnapshot = null;
        object? takeoverStartSnapshot = null;
        object? postTurnSnapshot = null;
        object? finalSnapshot = null;
        string? rewardFrame = null;
        var turnLogs = new Dictionary<int, List<object>>();
        var turnEndSnapshots = new Dictionary<int, object>();
        long lastHeartbeatTick = Environment.TickCount64;

        var policy = new ReplayPolicy(decision =>
        {
            var run = decision.Episode.Run;
            var player = run.Players[0];
            var combat = CombatManager.Instance.DebugOnlyGetState();
            bool inCombat = combat is not null && CombatManager.Instance.IsInProgress;

            if (!inCombat && !combatStarted)
            {
                if (TryMatchPreCombatEvent(decision, eventActions, ref eventIdx, eventChoiceKeys, ref eventKeyIdx, out int evAct, out string? evErr))
                    return evAct;
                error = evErr ?? $"expected combat to start from checkpoint, still in {decision.Kind}";
                throw new PolicyStopException(error);
            }

            if (!inCombat && combatStarted)
            {
                combatFinished = true;
                combatWon = player.Creature.IsAlive;
                finalSnapshot = CaptureSnapshot(player, null);
                if (fromTurn == 1 && maxTurns == 0) rewardFrame = RewardFrame(encoder, decision, hostStep);
                if (maxTurns > 0)
                    postTurnSnapshot = finalSnapshot;
                throw new PolicyStopException("combat_finished");
            }

            combatStarted = true;
            int curTurn = combat!.RoundNumber;
            startSnapshot ??= CaptureSnapshot(player, combat);

            // Periodic heartbeat every 2 seconds
            long nowTick = Environment.TickCount64;
            if (nowTick - lastHeartbeatTick >= 2000)
            {
                lastHeartbeatTick = nowTick;
                output.WriteLine("@combat-heartbeat " + JsonSerializer.Serialize(new
                {
                    stage = inTakeover ? "takeover" : "prefix",
                    turn = curTurn,
                    step = hostStep,
                }));
            }

            // Unified turn boundary: first player decision of turn T
            if (curTurn > lastTurnSeen)
            {
                if (inTakeover && lastTurnSeen >= fromTurn)
                {
                    turnEndSnapshots[lastTurnSeen] = CaptureSnapshot(player, combat);
                }
                lastTurnSeen = curTurn;

                // Stop cleanly before first player decision of turn (fromTurn + maxTurns)
                if (inTakeover && maxTurns > 0 && curTurn >= fromTurn + maxTurns)
                {
                    stoppedAtTurnLimit = true;
                    postTurnSnapshot = CaptureSnapshot(player, combat);
                    throw new PolicyStopException("turn_limit_reached");
                }

                // Transition from prefix replay to model takeover at turn == fromTurn
                if (!inTakeover && curTurn >= fromTurn)
                {
                    inTakeover = true;
                    pendingChoiceItems.Clear();
                    pendingChoiceNeedsConfirm = false;
                    takeoverStartSnapshot = CaptureSnapshot(player, combat);
                }
            }

            // Prefix phase: replay recorded player actions for turns < fromTurn
            if (!inTakeover)
            {
                if (pendingChoiceItems.Count > 0 || pendingChoiceNeedsConfirm)
                {
                    if (decision.Kind == DecisionKind.CardSelect)
                    {
                        if (pendingChoiceItems.Count > 0)
                        {
                            var pick = pendingChoiceItems.Dequeue();
                            int idx = MatchChoicePick(decision, pick);
                            if (idx < 0)
                            {
                                error = $"prefix choice_result mismatch at T{curTurn} ({DescribePick(pick)})";
                                throw new PolicyStopException(error);
                            }
                            hostStep++;
                            return idx;
                        }
                        if (pendingChoiceNeedsConfirm)
                        {
                            pendingChoiceNeedsConfirm = false;
                            int confirmIdx = FindVerb(decision, Verb.ConfirmSelection);
                            if (confirmIdx >= 0)
                            {
                                hostStep++;
                                return confirmIdx;
                            }
                        }
                    }
                    else
                    {
                        pendingChoiceItems.Clear();
                        pendingChoiceNeedsConfirm = false;
                    }
                }

                if (actIdx >= recordedActions.Length)
                {
                    error = $"prefix actions exhausted before reaching turn {fromTurn} (at T{curTurn})";
                    throw new PolicyStopException(error);
                }

                var rec = recordedActions[actIdx++];
                if (rec.Verb == "choice_result")
                {
                    if (decision.Kind != DecisionKind.CardSelect)
                    {
                        error = $"prefix seq={rec.Seq} T{curTurn}: expected CardSelect, got {decision.Kind}";
                        throw new PolicyStopException(error);
                    }
                    var picks = BuildChoicePicks(rec);
                    if (picks.Count == 0)
                    {
                        int skipIdx = FindVerb(decision, Verb.Skip);
                        if (skipIdx < 0) skipIdx = FindVerb(decision, Verb.ConfirmSelection);
                        if (skipIdx < 0)
                        {
                            error = $"prefix seq={rec.Seq} T{curTurn}: empty choice_result";
                            throw new PolicyStopException(error);
                        }
                        hostStep++;
                        return skipIdx;
                    }
                    for (int i = 1; i < picks.Count; i++)
                        pendingChoiceItems.Enqueue(picks[i]);
                    pendingChoiceNeedsConfirm = true;
                    int firstIdx = MatchChoicePick(decision, picks[0]);
                    if (firstIdx < 0)
                    {
                        error = $"prefix seq={rec.Seq} T{curTurn}: choice mismatch ({DescribePick(picks[0])})";
                        throw new PolicyStopException(error);
                    }
                    hostStep++;
                    return firstIdx;
                }

                int matched = MatchRecordedAction(decision, rec, combat);
                if (matched < 0)
                {
                    error = $"prefix seq={rec.Seq} T{curTurn}: could not match {rec.Verb} {rec.CardId}";
                    throw new PolicyStopException(error);
                }
                hostStep++;
                return matched;
            }

            // Model takeover phase: interactive decision loop with Python bridge
            if (modelSteps >= maxSteps)
            {
                error = $"model_step_limit_exceeded:{maxSteps}";
                throw new PolicyStopException(error);
            }

            encoder.EncodeDecision(decision, 1, hostStep, 0);
            output.WriteLine("@combat-decision " + JsonSerializer.Serialize(new
            {
                step = modelSteps,
                turn = curTurn,
                kind = (int)decision.Kind,
                prevAction = prevModelAction,
                frame = Convert.ToBase64String(encoder.Payload),
            }));

            string? reply = Console.ReadLine();
            if (reply is null)
            {
                error = "bridge closed stdin during combat takeover";
                throw new PolicyStopException(error);
            }
            using var replyDoc = JsonDocument.Parse(reply);
            var root = replyDoc.RootElement;
            if (root.TryGetProperty("cancel", out var cancelEl) && cancelEl.ValueKind == JsonValueKind.True)
            {
                error = "cancelled";
                throw new PolicyStopException(error);
            }
            int chosen = root.GetProperty("action").GetInt32();
            double pwin = root.TryGetProperty("pwin", out var pwEl) && pwEl.ValueKind == JsonValueKind.Number ? pwEl.GetDouble() : 0.0;
            double prob = root.TryGetProperty("prob", out var prEl) && prEl.ValueKind == JsonValueKind.Number ? prEl.GetDouble() : 0.0;

            if ((uint)chosen >= (uint)decision.Actions.Count)
            {
                error = $"model action {chosen} out of range (count={decision.Actions.Count}) at T{curTurn}";
                throw new PolicyStopException(error);
            }

            if (!turnLogs.TryGetValue(curTurn, out var actionsInTurn))
            {
                actionsInTurn = new List<object>();
                turnLogs[curTurn] = actionsInTurn;
            }
            actionsInTurn.Add(DescribeLegalAction(decision.Actions[chosen], chosen, pwin, prob));

            prevModelAction = chosen;
            modelSteps++;
            hostStep++;
            return chosen;
        });

        var spec = new EpisodeSpec { Characters = Array.Empty<string>(), SavedRunJson = File.ReadAllText(savePath) };
        var options = new EpisodeOptions
        {
            AutoSingle = false,
            AutoGold = false,
            AllowAbandon = false,
            MaxPolicyDecisions = Math.Max(400, recordedActions.Length * 4 + maxSteps + eventActions.Length + 20),
        };
        lifecycle.OnEpisodeEndCallback = ctx =>
        {
            if (combatStarted && finalSnapshot is null)
                finalSnapshot = CaptureSnapshot(ctx.LocalPlayer, CombatManager.Instance.DebugOnlyGetState());
        };
        EpisodeResult result;
        try
        {
            result = session.RunEpisode(spec, policy, options);
        }
        finally
        {
            lifecycle.OnEpisodeEndCallback = null;
        }

        if (error is null)
        {
            if (result.Abort is not null)
            {
                error = "engine_aborted:" + result.Abort.Signature;
            }
            else if (!combatStarted)
            {
                error = "combat_never_started:" + result.Outcome;
            }
            else if (!inTakeover)
            {
                error = $"never_reached_from_turn:{fromTurn}";
            }
            else if (!combatFinished && !stoppedAtTurnLimit)
            {
                if (result.Outcome == EpisodeOutcome.Loss)
                {
                    combatFinished = true;
                    combatWon = false;
                }
                else if (result.Outcome == EpisodeOutcome.Win)
                {
                    combatFinished = true;
                    combatWon = true;
                }
                else
                {
                    error = $"takeover_terminated_unexpectedly:{result.Outcome}({result.TruncatedBy})";
                }
            }
        }

        var turnsList = turnLogs.OrderBy(kv => kv.Key).Select(kv => new
        {
            turn = kv.Key,
            actions = kv.Value,
            endState = turnEndSnapshots.GetValueOrDefault(kv.Key),
        }).ToArray();

        return new
        {
            ok = error is null && combatStarted && inTakeover && (combatFinished || stoppedAtTurnLimit),
            mode = "takeover",
            error,
            fromTurn,
            maxTurns,
            combatStarted,
            inTakeover,
            combatFinished,
            stoppedAtTurnLimit,
            combatWon,
            outcome = result.Outcome.ToString(),
            truncatedBy = result.TruncatedBy,
            modelSteps,
            startSnapshot,
            takeoverStartSnapshot,
            postTurnSnapshot,
            finalSnapshot,
            rewardFrame,
            turns = turnsList,
            abort = result.Abort?.Signature,
        };
    }

    private static bool TryMatchPreCombatEvent(
        Decision decision,
        int[] eventActions,
        ref int eventIdx,
        string[] eventChoiceKeys,
        ref int eventKeyIdx,
        out int chosenAction,
        out string? error)
    {
        chosenAction = -1;
        error = null;
        if (eventIdx < eventActions.Length)
        {
            int evAct = eventActions[eventIdx++];
            if ((uint)evAct >= (uint)decision.Actions.Count)
            {
                error = $"event prefix action {evAct} out of range (count={decision.Actions.Count})";
                return false;
            }
            chosenAction = evAct;
            return true;
        }
        if (eventKeyIdx < eventChoiceKeys.Length)
        {
            string key = eventChoiceKeys[eventKeyIdx++];
            for (int i = 0; i < decision.Actions.Count; i++)
            {
                var a = decision.Actions[i];
                if (a.Source.Kind != RefKind.EventOption) continue;
                var opt = a.Source.EventOption;
                if (string.Equals(opt.TextKey, key, StringComparison.Ordinal) ||
                    string.Equals(opt.Title?.LocEntryKey, key, StringComparison.Ordinal))
                {
                    chosenAction = i;
                    return true;
                }
            }
            error = $"event option '{key}' not found in {decision.Kind}";
            return false;
        }
        return false;
    }

    private static object DescribeLegalAction(LegalAction action, int row, double pwin, double prob)
    {
        string card = action.Source.Kind == RefKind.Card ? action.Source.Card.Id.Entry : "";
        int level = action.Source.Kind == RefKind.Card ? action.Source.Card.CurrentUpgradeLevel : 0;
        string potion = "";
        int slot = -1;
        if (action.Source.Kind == RefKind.PotionSlot)
        {
            slot = action.Source.Index;
            var owner = action.Source.PotionOwner;
            if (slot >= 0 && slot < owner.PotionSlots.Count)
                potion = owner.PotionSlots[slot]?.Id.Entry ?? "";
        }
        string targetModel = action.Target.Kind == RefKind.Creature ? (action.Target.Creature.ModelId?.Entry ?? "") : "";
        string targetSlot = action.Target.Kind == RefKind.Creature
            ? (!string.IsNullOrEmpty(action.Target.Creature.SlotName) ? action.Target.Creature.SlotName : ("id:" + action.Target.Creature.CombatId))
            : "";
        return new
        {
            row,
            verb = action.Verb.ToString(),
            verbId = (int)action.Verb,
            card,
            level,
            potion,
            slot,
            targetModel,
            targetSlot,
            pwin = Math.Round(pwin, 5),
            prob = Math.Round(prob, 4),
        };
    }

    private static void CheckStepState(RecordedAction rec, Player player, int curTurn, int cardCost, List<string> stepMismatches)
    {
        if (rec.Hp < 0 || rec.Energy < 0)
            return;
        int hostHp = player.Creature.CurrentHp;
        int hostBlock = player.Creature.Block;
        int hostEnergy = player.PlayerCombatState?.Energy ?? 0;
        // OnPlayWrapper runs after SpendResources, where X-cost / Star-spending / relic / power hooks
        // (e.g. Child of the Stars gaining block on SpendStars) can mutate energy and block before
        // OnPlayPrefix runs; only enforce energy/block on play_card when preEnergy/preBlock were recorded.
        bool checkEnergy = rec.Verb != "play_card" || rec.PreEnergy >= 0;
        int expectedEnergy = rec.PreEnergy >= 0 ? rec.PreEnergy : rec.Energy;
        bool energyOk = !checkEnergy || hostEnergy == expectedEnergy;
        bool checkBlock = rec.Verb != "play_card" || rec.PreBlock >= 0;
        int expectedBlock = rec.PreBlock >= 0 ? rec.PreBlock : rec.Block;
        bool blockOk = !checkBlock || hostBlock == expectedBlock;
        if (hostHp != rec.Hp || !blockOk || !energyOk)
        {
            stepMismatches.Add(
                $"seq={rec.Seq} T{curTurn} {rec.Verb}: host(hp={hostHp},blk={hostBlock},en={hostEnergy},cost={cardCost}) != rec(hp={rec.Hp},blk={expectedBlock},en={expectedEnergy})");
        }
    }

    private static int MatchRecordedAction(Decision decision, RecordedAction rec, CombatState combat)
    {
        var actions = decision.Actions;
        if (rec.Verb == "end_turn")
            return FindVerb(decision, Verb.EndTurn);

        if (rec.Verb == "play_card")
        {
            var candidates = new List<(int ActionIdx, int HandPos, CardModel Card)>();
            bool hasTarget = !string.IsNullOrEmpty(rec.TargetSlot) || !string.IsNullOrEmpty(rec.TargetModel) || rec.TargetCombatId > 0;
            for (int i = 0; i < actions.Count; i++)
            {
                var a = actions[i];
                if (a.Verb != Verb.PlayCard) continue;
                var card = a.Source.Card;
                if (!string.Equals(card.Id.Entry, rec.CardId, StringComparison.Ordinal)) continue;
                if (rec.UpgradeLevel >= 0 && card.CurrentUpgradeLevel != rec.UpgradeLevel) continue;

                if (hasTarget)
                {
                    if (a.Target.Kind != RefKind.Creature) continue;
                    var creature = a.Target.Creature;
                    if (!MatchesTargetStrict(creature, rec, combat)) continue;
                }
                else if (a.Target.Kind == RefKind.Creature)
                {
                    continue;
                }
                candidates.Add((i, a.Source.Index, card));
            }
            if (candidates.Count == 0)
                return -1;
            if (candidates.Count == 1)
                return candidates[0].ActionIdx;
            // Exact handPos match first
            if (rec.HandPos >= 0)
            {
                var exact = candidates.FirstOrDefault(c => c.HandPos == rec.HandPos);
                if (exact.Card is not null)
                    return exact.ActionIdx;
            }
            // Only allow fallback among mechanically identical hand copies; refuse ambiguous non-identical copies
            var firstSig = CardMechanicalKey(candidates[0].Card);
            if (candidates.All(c => CardMechanicalKey(c.Card) == firstSig))
                return candidates[0].ActionIdx;
            return -1;
        }

        if (rec.Verb == "use_potion")
        {
            bool hasTarget = !string.IsNullOrEmpty(rec.TargetSlot) || !string.IsNullOrEmpty(rec.TargetModel) || rec.TargetCombatId > 0;
            for (int i = 0; i < actions.Count; i++)
            {
                var a = actions[i];
                if (a.Verb != Verb.UsePotion) continue;
                var owner = a.Source.PotionOwner;
                int slot = a.Source.Index;
                if (rec.Slot >= 0 && slot != rec.Slot) continue;
                var pot = slot >= 0 && slot < owner.PotionSlots.Count ? owner.PotionSlots[slot] : null;
                if (!string.IsNullOrEmpty(rec.PotionId) &&
                    !string.Equals(pot?.Id.Entry, rec.PotionId, StringComparison.Ordinal))
                    continue;

                if (hasTarget)
                {
                    if (a.Target.Kind != RefKind.Creature) continue;
                    if (!MatchesTargetStrict(a.Target.Creature, rec, combat)) continue;
                }
                else if (a.Target.Kind == RefKind.Creature)
                {
                    continue;
                }
                return i;
            }
            return -1;
        }

        if (rec.Verb == "discard_potion")
        {
            for (int i = 0; i < actions.Count; i++)
            {
                if (actions[i].Verb == Verb.DiscardPotion && (rec.Slot < 0 || actions[i].Source.Index == rec.Slot))
                    return i;
            }
            return -1;
        }

        return -1;
    }

    private static bool MatchesTargetStrict(Creature creature, RecordedAction rec, CombatState combat)
    {
        if (!string.IsNullOrEmpty(rec.TargetModel) &&
            !string.Equals(creature.ModelId?.Entry, rec.TargetModel, StringComparison.Ordinal))
            return false;
        if (!string.IsNullOrEmpty(rec.TargetSlot))
            return string.Equals(creature.SlotName, rec.TargetSlot, StringComparison.Ordinal);
        if (rec.TargetCombatId > 0 && creature.CombatId == rec.TargetCombatId)
            return true;
        if (rec.TargetEnemyPos >= 0)
            return IndexOfEnemy(combat, creature) == rec.TargetEnemyPos;
        return true;
    }

    private static string CardMechanicalKey(CardModel c)
    {
        var sb = new StringBuilder();
        sb.Append(c.Id.Entry).Append('|')
          .Append(c.CurrentUpgradeLevel).Append('|')
          .Append(c.EnergyCost.GetAmountToSpend()).Append('|')
          .Append(c.Enchantment?.Id.Entry ?? "").Append('|')
          .Append(c.Enchantment?.Amount ?? 0);
        if (c.DynamicVars is not null)
        {
            foreach (var kv in c.DynamicVars.OrderBy(x => x.Key, StringComparer.Ordinal))
                sb.Append('|').Append(kv.Key).Append('=').Append(kv.Value.BaseValue);
        }
        return sb.ToString();
    }

    private static int MatchChoicePick(Decision decision, ChoicePick pick)
    {
        var actions = decision.Actions;
        if (pick.Index >= 0)
        {
            int seen = 0;
            for (int i = 0; i < actions.Count; i++)
            {
                if (actions[i].Verb != Verb.SelectCard) continue;
                if (seen == pick.Index) return i;
                seen++;
            }
        }
        if (!string.IsNullOrEmpty(pick.CardId))
        {
            int bestIdx = -1;
            int bestScore = int.MaxValue;
            for (int i = 0; i < actions.Count; i++)
            {
                var a = actions[i];
                if (a.Verb != Verb.SelectCard || a.Source.Kind != RefKind.Card) continue;
                var card = a.Source.Card;
                if (!string.Equals(card.Id.Entry, pick.CardId, StringComparison.Ordinal)) continue;
                if (pick.UpgradeLevel >= 0 && card.CurrentUpgradeLevel != pick.UpgradeLevel) continue;
                int actualPilePos = -1;
                if (card.Pile?.Cards is { } pileCards)
                {
                    for (int p = 0; p < pileCards.Count; p++)
                    {
                        if (ReferenceEquals(pileCards[p], card))
                        {
                            actualPilePos = p;
                            break;
                        }
                    }
                }
                int score = pick.PilePos >= 0
                    ? (actualPilePos == pick.PilePos ? 0 : (a.Source.Index == pick.PilePos ? 1 : 2))
                    : 0;
                if (score < bestScore)
                {
                    bestScore = score;
                    bestIdx = i;
                }
            }
            return bestIdx;
        }
        return -1;
    }

    private static int FindVerb(Decision decision, Verb verb)
    {
        for (int i = 0; i < decision.Actions.Count; i++)
        {
            if (decision.Actions[i].Verb == verb)
                return i;
        }
        return -1;
    }

    private static int IndexOfEnemy(CombatState combat, Creature target)
    {
        var enemies = combat.Enemies;
        for (int i = 0; i < enemies.Count; i++)
        {
            if (ReferenceEquals(enemies[i], target))
                return i;
        }
        return -1;
    }

    private static object CaptureSnapshot(Player player, CombatState? state)
    {
        var pcs = player.PlayerCombatState;
        RelicEvidence? relicEvidence = null;
        try { relicEvidence = RelicEvidence.Capture(player); } catch { }
        return new
        {
            hp = player.Creature.CurrentHp,
            maxHp = player.Creature.MaxHp,
            block = player.Creature.Block,
            energy = pcs?.Energy ?? 0,
            gold = player.Gold,
            stars = pcs?.Stars ?? 0,
            orbCapacity = pcs?.OrbQueue?.Capacity ?? 0,
            orbs = (pcs?.OrbQueue?.Orbs ?? []).Select(o => new
            {
                id = o.Id.Entry,
                passive = (int)o.PassiveVal,
                evoke = (int)o.EvokeVal,
            }).ToArray(),
            powers = player.Creature.Powers.OrderBy(p => p.Id.Entry, StringComparer.Ordinal).Select(SnapshotPower).ToArray(),
            relicEvidence,
            potions = player.PotionSlots.Select(p => p?.Id.Entry ?? "").ToArray(),
            allies = (state?.Allies ?? []).Where(a => !ReferenceEquals(a, player.Creature)).Select(a => new
            {
                model = a.ModelId?.Entry ?? "",
                hp = a.CurrentHp,
                maxHp = a.MaxHp,
                block = a.Block,
                alive = a.IsAlive,
                powers = a.Powers.OrderBy(p => p.Id.Entry, StringComparer.Ordinal).Select(SnapshotPower).ToArray(),
            }).ToArray(),
            enemies = (state?.Enemies ?? []).Select(e => new
            {
                slot = !string.IsNullOrEmpty(e.SlotName) ? e.SlotName : ("id:" + e.CombatId),
                combatId = e.CombatId,
                model = e.ModelId?.Entry ?? "",
                hp = e.CurrentHp,
                maxHp = e.MaxHp,
                block = e.Block,
                alive = e.IsAlive,
                powers = e.Powers.OrderBy(p => p.Id.Entry, StringComparer.Ordinal).Select(SnapshotPower).ToArray(),
                intents = SnapshotIntents(e),
            }).ToArray(),
            drawPile = (pcs?.DrawPile?.Cards ?? []).Select(SnapshotCard).ToArray(),
            hand = (pcs?.Hand?.Cards ?? []).Select(SnapshotCard).ToArray(),
            discardPile = (pcs?.DiscardPile?.Cards ?? []).Select(SnapshotCard).ToArray(),
            exhaustPile = (pcs?.ExhaustPile?.Cards ?? []).Select(SnapshotCard).ToArray(),
            deck = PileType.Deck.GetPile(player).Cards.Select(SnapshotCard).ToArray(),
        };
    }

    private static object SnapshotPower(PowerModel p) => new { id = p.Id.Entry, amount = p.Amount };

    private static object[] SnapshotIntents(Creature enemy)
    {
        var move = enemy.Monster?.NextMove;
        if (move?.Intents is null)
            return [];
        var targets = enemy.CombatState?.Allies;
        return move.Intents.Select(intent =>
        {
            int damage = -1;
            int hits = 0;
            if (intent is MegaCrit.Sts2.Core.MonsterMoves.Intents.AttackIntent atk && targets is not null)
            {
                try
                {
                    damage = atk.GetSingleDamage(targets, enemy);
                    hits = Math.Max(1, atk.Repeats);
                }
                catch { }
            }
            return (object)new
            {
                type = intent.IntentType.ToString(),
                name = intent.GetType().Name,
                damage,
                hits,
            };
        }).ToArray();
    }

    private static object SnapshotCard(CardModel c)
    {
        var vars = new Dictionary<string, decimal>();
        if (c.DynamicVars is not null)
        {
            foreach (var kv in c.DynamicVars)
            {
                vars[kv.Key] = kv.Value.BaseValue;
            }
        }
        return new
        {
            card = c.Id.Entry,
            level = c.CurrentUpgradeLevel,
            cost = c.EnergyCost.GetAmountToSpend(),
            enchant = c.Enchantment?.Id.Entry ?? "",
            enchantAmount = c.Enchantment?.Amount ?? 0,
            vars,
        };
    }

    private static RecordedAction ParseRecordedAction(JsonElement el)
    {
        var rec = new RecordedAction
        {
            QueuedFromPick = GetInt(el, "queuedFromPick", -1),
            Seq = el.TryGetProperty("seq", out var sEl) ? sEl.GetInt64() : 0,
            Round = el.TryGetProperty("round", out var rEl) ? rEl.GetInt32() : 0,
            Verb = el.TryGetProperty("verb", out var vEl) ? (vEl.GetString() ?? "") : "",
            Hp = el.TryGetProperty("hp", out var hpEl) && hpEl.ValueKind == JsonValueKind.Number ? hpEl.GetInt32() : -1,
            Block = el.TryGetProperty("block", out var blkEl) && blkEl.ValueKind == JsonValueKind.Number ? blkEl.GetInt32() : -1,
            Energy = el.TryGetProperty("energy", out var enEl) && enEl.ValueKind == JsonValueKind.Number ? enEl.GetInt32() : -1,
            PreEnergy = el.TryGetProperty("preEnergy", out var peEl) && peEl.ValueKind == JsonValueKind.Number ? peEl.GetInt32() : -1,
            PreBlock = el.TryGetProperty("preBlock", out var pbEl) && pbEl.ValueKind == JsonValueKind.Number ? pbEl.GetInt32() : -1,
            Session = el.TryGetProperty("session", out var sesEl) && sesEl.ValueKind == JsonValueKind.String ? (sesEl.GetString() ?? "") : "",
            Serial = el.TryGetProperty("serial", out var serEl) && serEl.ValueKind == JsonValueKind.Number ? serEl.GetInt64() : 0,
        };
        if (el.TryGetProperty("data", out var d) && d.ValueKind == JsonValueKind.Object)
        {
            rec.CardId = GetString(d, "cardId");
            rec.UpgradeLevel = GetInt(d, "upgradeLevel", -1);
            rec.HandPos = GetInt(d, "handPos", -1);
            rec.TargetModel = GetString(d, "targetModel");
            rec.TargetSlot = GetString(d, "targetSlot");
            rec.TargetEnemyPos = GetInt(d, "targetEnemyPos", -1);
            rec.TargetCombatId = d.TryGetProperty("targetCombatId", out var tcidEl) && tcidEl.ValueKind == JsonValueKind.Number ? tcidEl.GetUInt32() : 0;
            rec.PotionId = GetString(d, "potionId");
            rec.Slot = GetInt(d, "slot", -1);
            if (d.TryGetProperty("indexes", out var idxEl) && idxEl.ValueKind == JsonValueKind.Array)
                rec.Indexes = idxEl.EnumerateArray().Select(x => x.GetInt32()).ToArray();
            if (d.TryGetProperty("canonicalCards", out var canEl) && canEl.ValueKind == JsonValueKind.Array)
                rec.CanonicalCards = canEl.EnumerateArray().Select(x => x.GetString() ?? "").ToArray();
            if (d.TryGetProperty("combatCards", out var ccEl) && ccEl.ValueKind == JsonValueKind.Array)
            {
                rec.CombatCards = ccEl.EnumerateArray().Select(x => new ChoicePick
                {
                    CardId = GetString(x, "cardId"),
                    UpgradeLevel = GetInt(x, "upgradeLevel", -1),
                    PilePos = GetInt(x, "pilePos", -1),
                }).ToArray();
            }
        }
        return rec;
    }

    private static List<ChoicePick> BuildChoicePicks(RecordedAction rec)
    {
        var list = new List<ChoicePick>();
        if (rec.CombatCards is { Length: > 0 })
            list.AddRange(rec.CombatCards);
        else if (rec.CanonicalCards is { Length: > 0 })
            list.AddRange(rec.CanonicalCards.Select(c => new ChoicePick { CardId = c }));
        else if (rec.Indexes is { Length: > 0 })
            list.AddRange(rec.Indexes.Where(i => i >= 0).Select(i => new ChoicePick { Index = i }));
        return list;
    }

    private static string DescribePick(ChoicePick p) =>
        p.Index >= 0 ? $"index={p.Index}" : $"card={p.CardId}+{(p.UpgradeLevel >= 0 ? p.UpgradeLevel : 0)}@{p.PilePos}";

    private static string GetString(JsonElement obj, string prop) =>
        obj.TryGetProperty(prop, out var el) && el.ValueKind == JsonValueKind.String ? (el.GetString() ?? "") : "";

    private static int GetInt(JsonElement obj, string prop, int fallback) =>
        obj.TryGetProperty(prop, out var el) && el.ValueKind == JsonValueKind.Number ? el.GetInt32() : fallback;

    private sealed class RecordedAction
    {
        public int QueuedFromPick = -1;
        public long Seq;
        public int Round;
        public string Verb = "";
        public int Hp = -1;
        public int Block = -1;
        public int Energy = -1;
        public int PreEnergy = -1;
        public int PreBlock = -1;
        public string Session = "";
        public long Serial;
        public string CardId = "";
        public int UpgradeLevel = -1;
        public int HandPos = -1;
        public string TargetModel = "";
        public string TargetSlot = "";
        public int TargetEnemyPos = -1;
        public uint TargetCombatId;
        public string PotionId = "";
        public int Slot = -1;
        public int[]? Indexes;
        public string[]? CanonicalCards;
        public ChoicePick[]? CombatCards;
    }

    private sealed class ChoicePick
    {
        public int Index = -1;
        public string CardId = "";
        public int UpgradeLevel = -1;
        public int PilePos = -1;
    }

    private sealed record MeltedSlot(int pos, string id);

    private sealed class RestoreMeltedRelics : IRunLifecycle
    {
        public string Name => "review:restore-melted-relics-combat";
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

        public Action<RunContext>? OnEpisodeEndCallback { get; set; }

        public void OnRoomEntered(RunContext ctx) { }
        public void OnEpisodeEnd(RunContext ctx) => OnEpisodeEndCallback?.Invoke(ctx);
    }

    private sealed class ReplayPolicy(Func<Decision, int> decide) : IPolicy
    {
        public int Decide(Decision decision) => decide(decision);
    }
}
