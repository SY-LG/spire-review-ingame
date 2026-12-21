using System;
using System.Collections.Generic;
using System.Linq;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Models.Relics;

namespace SpireReviewInGame;

// CombatSetUp precedes both AfterRoomEntered and BeforeCombatStart. Capture
// eligibility there, before an opening effect can consume its last charge.
internal sealed class CombatRelicRecorder : IDisposable
{
    private sealed record Entry(string id, int pos, bool spent, int? amount, bool? afterRest);
    private readonly Dictionary<RelicModel, Entry> _entries = new(ReferenceEqualityComparer.Instance);
    private readonly Dictionary<RelicModel, int> _triggers = new(ReferenceEqualityComparer.Instance);
    private readonly CombatState _combat;
    private readonly Player _player;
    private readonly List<LavaLamp> _lamps = new();

    public CombatRelicRecorder(CombatState combat, Player player)
    {
        _combat = combat;
        _player = player;
        for (var pos = 0; pos < player.Relics.Count; ++pos)
        {
            var r = player.Relics[pos];
            // Read only the public counters needed for entry conditions.
            int? amount = r is Girya or PumpkinCandle or Wuppy or Byrdpip ? r.DisplayAmount : null;
            bool? afterRest = r switch
            {
                VenerableTeaSet tea => tea.GainEnergyInNextCombat,
                FakeVenerableTeaSet fake => fake.GainEnergyInNextCombat,
                _ => null
            };
            _entries.Add(r, new(r.Id.Entry, pos, r.IsUsedUp || r.IsMelted, amount, afterRest));
            if (r is LavaLamp lamp) _lamps.Add(lamp);
        }
        foreach (var (relic, entry) in _entries)
            if (!entry.spent && CombatRelicBar.TracksTrigger(entry.id)) relic.Flashed += OnFlash;
    }

    public object? Begin(CombatState combat)
    {
        if (!ReferenceEquals(_combat, combat)) return null;
        var marked = _player.RunState.CurrentMapPointHistoryEntry?.GetEntry(_player.NetId)?.IsAffectedByFurCoat;
        var entries = _entries.Values.ToArray();
        return new { entries, marked, events = TakeEvents() };
    }

    private void OnFlash(RelicModel relic, object? targets)
    {
        if (!PracticeSandbox.IsIsolated && _entries.ContainsKey(relic))
            _triggers[relic] = _player.PlayerCombatState?.TurnNumber ?? 0;
    }

    // The game supplies exactly the models that changed the draw count.
    // A first-turn draw may precede other opening choices while still in Start.
    public void HandDrawModified(ICombatState combat, IReadOnlyCollection<AbstractModel> modifiers)
    {
        if (!ReferenceEquals(combat, _combat) || _player.PlayerCombatState is not { } state) return;
        foreach (var model in modifiers)
            if (model is RelicModel relic && _entries.TryGetValue(relic, out var entry) && !entry.spent &&
                CombatRelicBar.IsFinalDraw(entry.id, state.TurnNumber))
                _triggers[relic] = state.TurnNumber;
    }

    // Stamp a change on the first observation AFTER it happened. A trigger
    // between two decisions must never be visible on the earlier decision.
    public object[]? TakeEvents()
    {
        List<object>? updates = null;
        foreach (var (relic, triggerTurn) in _triggers)
        {
            var entry = _entries[relic];
            (updates ??= new()).Add(new { entry.id, entry.pos, triggerTurn });
        }
        _triggers.Clear();
        for (int i = _lamps.Count - 1; i >= 0; --i)
        {
            if (!_lamps[i].TookDamageThisCombat) continue;
            var entry = _entries[_lamps[i]];
            (updates ??= new()).Add(new { entry.id, entry.pos, lost = true });
            _lamps.RemoveAt(i);
        }
        return updates?.ToArray();
    }

    public void Dispose()
    {
        foreach (var (relic, entry) in _entries)
            if (!entry.spent && CombatRelicBar.TracksTrigger(entry.id)) relic.Flashed -= OnFlash;
    }
}
