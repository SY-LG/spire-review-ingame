"""Check the audit itself without starting a game."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_event_coverage import inspect_episode, inspect_sweep, review


s = review.RecordingBackend(review.search_game()).schema


def step(kind, key=None, **fields):
    return dict(k=kind, c=kind + "Context", v="ChooseOption", key=key,
                id="TEST" if kind == "Event" else None, f=False, **fields)


class CoverageTests(unittest.TestCase):
    def test_page_and_combat_boundaries_exclude_post_fight_rewards(self):
        episode = dict(id="TEST", steps=[step("Event", "entry"), step("Reward"), step("CardReward"),
                                         step("Reward"), step("Event", "fight"), step("Combat"), step("Reward")])
        self.assertEqual(list(inspect_episode(episode, s)), [
            ("entry", "Reward > CardReward > Reward > Event"), ("fight", "Combat")])

    def test_terminal_and_incomplete_menus_are_distinct(self):
        episode = dict(id="TEST", outcome="Loss", steps=[step("Event", "select"), step("CardSelect")])
        self.assertEqual(list(inspect_episode(episode, s)), [("select", "CardSelect > Loss")])
        with self.assertRaises(ValueError):
            list(inspect_episode(dict(episode, outcome="scenario"), s))
        with self.assertRaises(ValueError):
            list(inspect_episode(dict(episode, steps=[step("Event", "entry"), step("Rest")]), s))

    def test_missing_native_event_or_incomplete_trace_fails(self):
        vocab = {"categories": {"event": {"entries": ["TEST"]}}}
        catalog = {"categories": {"event": {"0": {"option_keys": ["entry"]}}}}
        event = dict(id="TEST", episodes=1, passed=1, options=["Event:entry"], not_chosen=[],
                     allowed_in=["base"], failures=[], locked_seen=[])
        report = dict(event_types_in_game=3, sweep=dict(events=1, per_event=[event]))
        trace = dict(id="TEST", passed=True, steps=[step("Event", "entry"), step("Combat")])
        self.assertEqual(inspect_sweep(report, vocab, catalog, s, [trace])["TEST"]["paths"], {"Combat": 1})
        with self.assertRaises(ValueError):
            inspect_sweep(report, vocab, catalog, s, [])
        with self.assertRaises(ValueError):
            inspect_sweep(report, vocab, catalog, s, [trace, trace])
        report["sweep"]["per_event"].clear()
        with self.assertRaises(ValueError):
            inspect_sweep(report, vocab, catalog, s)


if __name__ == "__main__":
    unittest.main()
