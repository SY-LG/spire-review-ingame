"""Cancelled menu visits must agree in inference, previews and the final timeline."""
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import review
from choice_flow import resolve_choices
from review_nodes import timeline

mod = review.search_game()
if mod is None:
    raise RuntimeError("Install SpireAdvisor before running these checks.")
sys.path.insert(0, str(mod / "server"))
from spire import schema as s


KINDS = {"BUNDLE": s.Kind.BUNDLE, "REST": s.Kind.REST, "SHOP": s.Kind.SHOP, "EVENT": s.Kind.EVENT,
         "CARDSELECT": s.Kind.CARD_SELECT, "CONFIRM": s.Kind.CONFIRM,
         "MAP": s.Kind.MAP, "REWARD": s.Kind.REWARD, "CARDREWARD": s.Kind.CARD_REWARD,
         "CRYSTAL": s.Kind.CRYSTAL}


def record(serial, kind, state, action="CHOOSE_OPTION", *, floor=16, episode=1,
           evidence="relic-state", automatic=False):
    globals_ = defaultdict(int, {s.G.TOTAL_FLOOR: floor, s.G.N_SEATS: 1})
    actions = np.zeros((1, s.N_COLS[s.Table.ACTIONS]), dtype='<i4')
    actions[0, s.ActionCol.VERB] = getattr(s.Verb, action)
    frame = SimpleNamespace(kind=KINDS[kind], episode_id=episode, step_id=serial,
                            vocab_hash=1, gvals=globals_, n_actions=1, relic_digest=evidence,
                            payload=bytes(s.GLOBAL_OFFSET) + state.encode(),
                            table=lambda t: actions if t == s.Table.ACTIONS else
                            np.zeros((0, s.N_COLS[t]), dtype='<i4'))
    return serial, kind, automatic, frame, {"chosen_label": f"action {serial}"}, 0


class Backend:
    schema = s
    mod = None

    def vocab(self):
        return None

    def evaluate(self, *args):
        return {"pwin": .5, "model": "test"}


def flows(records, previews=()):
    return resolve_choices(records, s, lambda a, pick, b: review.branch_waits(a, pick, b, Backend()), previews)


def scan(records, *, inference=True, deferred=False, route_picks=None):
    scheduled = []

    def score(backend, pending, following, session, serial, *args):
        scheduled.append((pending[3]['serial'], serial))
        yield
        return [{"label": "actual", "played": True, "win": .5}]

    errors = []
    backend = Backend()
    with (patch.object(review, "recorded_decisions", return_value=iter(records)),
          patch.object(review, "SpireNetBackend", Backend if inference else type("OtherBackend", (), {})),
          patch.object(review, "capture_branch_context", return_value=None),
          patch.object(review, "iter_choice_scores", side_effect=score)):
        rows = []
        jobs = []
        for row, work in review.scan_frames(Path('test-session'), [1], backend, {}, 'FOOL', errors,
                                            defer=deferred, route_picks=route_picks):
            rows.append(row)
            jobs.extend((next(r for r in rows if r["id"] == origin), field, job) for origin, field, job in work)
        for row, field, job in jobs:
            row[field] = review.finish_scores(job)
    return rows, scheduled, errors


class PolicyTests(unittest.TestCase):
    def test_leave_is_an_alternative_at_a_rest_site_or_shop_only(self):
        from room_replay import RoomReplay

        for kind, label in (("REST", "离开火堆"), ("SHOP", "离开商店"), ("EVENT", None)):
            with self.subTest(kind=kind):
                frame = record(1, kind, "open")[3]
                actions = np.repeat(frame.table(s.Table.ACTIONS), 4, axis=0)
                actions[:, s.ActionCol.VERB] = [s.Verb.DISCARD_POTION, s.Verb.PROCEED,
                                                s.Verb.CHOOSE_OPTION, s.Verb.USE_POTION]
                frame.table = lambda t: actions
                frame.n_actions = len(actions)
                self.assertEqual(review.room_choice_actions(frame, s), [1, 2] if label else [2])
                if label:
                    self.assertEqual(RoomReplay._label(Backend(), frame, 1, {}, None), label)

    def test_rest_exit_alone_does_not_open_a_comparison(self):
        records = [record(1, "REST", "finished", "PROCEED"), record(2, "MAP", "map", "TRAVEL")]
        rows, jobs, errors = scan(records)
        self.assertFalse(jobs)
        self.assertFalse(errors)
        self.assertFalse(any(p.get("review_kind") == "choice" for p in timeline(rows, [])[0]))

    def test_partial_room_scores_cannot_stand_in_for_the_whole_menu(self):
        before = record(1, "REST", "open")[3]
        actions = np.repeat(before.table(s.Table.ACTIONS), 3, axis=0)
        actions[2, s.ActionCol.VERB] = s.Verb.PROCEED
        before.table = lambda t: actions
        before.n_actions = len(actions)
        for indices in ([0, 1], [0, 1, 1], [0, 1, 3], [2, 0, 1]):
            with self.subTest(indices=indices):
                source = dict(serial=1)
                scores = [dict(action=i, win=.6) for i in indices]

                def choices(*args):
                    yield
                    return scores

                job = review.iter_choice_scores(Backend(), (before, 0, {}, source, None), None, "s", 2,
                                                "DEFECT", replay=SimpleNamespace(choices=choices))
                complete = sorted(indices) == [0, 1, 2]
                self.assertEqual(review.finish_scores(job), scores if complete else [])
                self.assertEqual(bool(source.get("replay_status")), not complete)

    def test_only_valid_weighted_decisions_can_receive_the_marker(self):
        actions = [dict(row=0, prob=1, banned=True), dict(row=3, prob=.8),
                   dict(row=2, prob=.3), dict(row=1, prob=.7)]
        self.assertEqual(review.preferred_action(actions, 3), 1)
        self.assertIsNone(review.preferred_action([dict(row=0), dict(row=1, prob=float('nan'))], 2))
        self.assertEqual(review.preferred_action([dict(row=1, prob=.5), dict(row=0, prob=.5)], 2), 1)


class FirstEventTests(unittest.TestCase):
    def test_rewards_are_children_of_any_event_even_before_model_initialization(self):
        before = record(1, "EVENT", "first", "CHOOSE_OPTION")[3]
        after = record(2, "REWARD", "reward", "PROCEED")[3]
        self.assertTrue(review.branch_waits(before, 0, after, Backend()))
        before.kind = s.Kind.CARD_REWARD
        self.assertFalse(review.branch_waits(before, 0, after, Backend()))

    def test_reward_chain_closes_child_and_parent_at_different_boundaries(self):
        for start in ('REWARD', 'CRYSTAL'):
            rows = [record(2, 'EVENT', 'start'), record(5, start, 'first'),
                    record(7, 'REWARD', 'coins'), record(8, 'CARDREWARD', 'pick', 'SKIP'),
                    record(9, 'REWARD', 'rest', 'PROCEED'), record(10, 'EVENT', 'next'),
                    record(12, 'MAP', 'exit', 'TRAVEL')]
            self.assertEqual({sn: flow.end for sn, flow in flows(rows).items()}, {2: 10, 8: 9, 10: 12})
            self.assertEqual(flows(rows[:5])[2].status, 'incomplete')
            for end in (5, 9, 12, None):
                journal = SimpleNamespace(settlements={('room', 2): end})
                result = resolve_choices(rows, s, lambda *_: False, journal=journal, session='room')
                self.assertEqual(result[2].status, 'incomplete')

    def test_room_owns_bonus_rewards_but_a_card_pick_ends_at_the_list(self):
        for kind in ("REST", "SHOP", "EVENT"):
            with self.subTest(kind=kind):
                rows = [record(1, kind, "start"), record(4, "REWARD", "full", "USE_POTION"),
                        record(6, "REWARD", "free slot"), record(7, "CARDREWARD", "offer", "SKIP"),
                        record(9, "REWARD", "remaining", "PROCEED"), record(10, kind, "done", "PROCEED")]
                self.assertEqual({sn: f.end for sn, f in flows(rows).items()}, {1: 10, 7: 9})
                self.assertEqual(flows(rows[:-1])[1].status, "incomplete")
                rows[2][3].kind = s.Kind.NONE
                self.assertEqual(flows(rows)[1].status, "incomplete")

    def test_rest_bonus_is_not_a_result_in_preview_or_floor_workers(self):
        records = [record(1, "REST", "start"), record(2, "REWARD", "full", "USE_POTION"),
                   record(3, "REWARD", "take"), record(4, "REWARD", "skip", "PROCEED"),
                   record(5, "REST", "return", "PROCEED")]
        for inference, deferred in ((False, False), (True, False), (True, True)):
            rows, scheduled, errors = scan(records, inference=inference, deferred=deferred)
            self.assertFalse(errors)
            self.assertEqual(rows[0]["choice_result"], "test-session:5")
            self.assertEqual(scheduled, [(1, 5)] if inference else [])

    def test_combat_picker_is_the_entry_to_battle_and_unknown_menu_stays_unresolved(self):
        rows = [record(1, 'EVENT', 'start'), record(2, 'CARDSELECT', 'combat', 'SELECT_CARD')]
        rows[1][3].gvals[s.G.IN_COMBAT] = 1
        self.assertEqual(flows(rows)[1].end, 2)
        rows[1][3].gvals[s.G.IN_COMBAT] = 0
        rows[1][3].kind = s.Kind.NONE
        self.assertEqual(flows(rows)[1].status, 'incomplete')

    def test_potions_do_not_create_a_choice_but_single_card_targets_do(self):
        rows = [record(1, 'EVENT', 'start'), record(2, 'CARDSELECT', 'upgrade', 'SELECT_CARD'),
                record(3, 'EVENT', 'outcome', 'PROCEED')]
        first = rows[0][3]
        actions = np.repeat(first.table(s.Table.ACTIONS), 3, axis=0)
        actions[1:, s.ActionCol.VERB] = [s.Verb.DISCARD_POTION, s.Verb.USE_POTION]
        first.table = lambda _: actions
        first.n_actions = len(actions)
        self.assertTrue(review.forced_event(rows, 0, 3, s))
        rows[1][3].gvals.update({s.G.SEL_MIN: 1, s.G.SEL_MAX: 1, s.G.KIND_SUB: s.CardSelectSub.DECK_UPGRADE})
        self.assertFalse(review.forced_event(rows, 0, 3, s))
        actions[1, s.ActionCol.VERB] = s.Verb.CHOOSE_OPTION
        self.assertFalse(review.forced_event(rows, 0, 2, s))


class RouteTests(unittest.TestCase):
    def test_policy_can_differ_from_selected_route_and_result_frame(self):
        records = self.branch(chosen=1)
        def evaluate(backend, frame, *args):
            return dict(pwin=.5, model="test", actions=[dict(row=0, prob=.9), dict(row=1, prob=.1)]
                        if frame.kind == s.Kind.MAP else [])
        with patch.object(Backend, "evaluate", evaluate):
            rows, _, _ = scan(records, inference=False)
        points, _ = timeline(rows, [])
        route = next(p for p in points if p.get("review_kind") == "route")
        self.assertEqual([(o["played"], o["ai"]) for o in route["choice_results"]],
                         [(False, True), (True, False)])

    def branch(self, chosen=-1, end=2):
        start = record(1, "MAP", "map", "TRAVEL", floor=9)
        finish = record(end, "EVENT", "room", "PROCEED", floor=10)
        for index, rec in enumerate((start, finish)):
            f = rec[3]
            f.step_id = 7  # A missing action need not increment the decision counter.
            f.gvals[s.G.ACT_FLOOR] = 9 + index
            f.tables = {t: f.table(t) for t in (s.Table.ACTIONS, s.Table.MAP_NODES, s.Table.MAP_EDGES)}
            f.table = lambda t, old=f.table, tables=f.tables: tables[t] if t in tables else old(t)
            nodes = np.zeros((3, s.N_COLS[s.Table.MAP_NODES]), dtype="<i4")
            nodes[:, s.MapNodeCol.ROW] = [8, 9, 9]
            nodes[:, s.MapNodeCol.COL] = [1, 0, 1]
            st = s.MapNodeState
            nodes[:, s.MapNodeCol.STATE] = ([st.CURRENT, st.REACHABLE, st.REACHABLE] if not index
                                           else [st.VISITED, st.NORMAL, st.CURRENT])
            f.tables[s.Table.MAP_NODES] = nodes
            f.tables[s.Table.MAP_EDGES] = np.array([[0, 1], [0, 2]], dtype="<i4")
        f = start[3]
        actions = np.repeat(f.table(s.Table.ACTIONS), 2, axis=0)
        actions[:, s.ActionCol.SRC_TABLE] = s.Table.MAP_NODES
        actions[:, s.ActionCol.SRC_ROW] = [1, 2]
        f.tables[s.Table.ACTIONS] = actions
        f.n_actions = 2
        return [(*start[:4], {"chosen": chosen}, chosen), finish]

    def test_landing_survives_floor_split_without_future_room_data(self):
        records = self.branch()
        picks = {}
        for subset in [records, records[:1]]:
            rows, _, _ = scan(subset, inference=False, route_picks=picks)
            self.assertEqual([o["label"] for o in rows[0]["route_options"] if o["played"]], ["右路"])
            self.assertTrue(rows[0]["route_confirmed_by_landing"])
        self.assertEqual(picks, {("test-session", 1): 1})
        rows, _, _ = scan(records[:1], inference=False, route_picks={("another-session", 1): 1})
        self.assertNotIn("route_options", rows[0])

    def test_existing_log_is_not_overridden(self):
        rows, _, _ = scan(self.branch(chosen=0), inference=False)
        self.assertTrue(rows[0]["route_options"][0]["played"])
        self.assertNotIn("route_confirmed_by_landing", rows[0])

    def test_require_adjacent_unique_reachable_landing_on_same_map(self):
        for problem in ("gap", "episode", "preview", "act", "layout", "edges", "disconnected", "ambiguous", "duplicate"):
            with self.subTest(problem=problem):
                records = self.branch(end=3 if problem == "gap" else 2)
                start, end = [r[3] for r in records]
                if problem == "episode":
                    end.episode_id += 1
                if problem == "preview":
                    end.gvals[s.G.TOTAL_FLOOR] = 9
                if problem == "act":
                    end.gvals[s.G.ACT_INDEX] += 1
                if problem == "layout":
                    end.table(s.Table.MAP_NODES)[1, s.MapNodeCol.COL] += 1
                if problem == "edges":
                    end.table(s.Table.MAP_EDGES)[0, s.MapEdgeCol.TO_NODE_ROW] = 2
                if problem == "disconnected":
                    for f in [start, end]:
                        f.table(s.Table.MAP_EDGES)[1, s.MapEdgeCol.FROM_NODE_ROW] = 1
                if problem == "ambiguous":
                    end.table(s.Table.MAP_NODES)[1, s.MapNodeCol.STATE] = s.MapNodeState.CURRENT
                if problem == "duplicate":
                    start.table(s.Table.ACTIONS)[0, s.ActionCol.SRC_ROW] = 2
                rows, _, _ = scan(records, inference=False)
                self.assertNotIn("route_options", rows[0])


class ShopMapTests(unittest.TestCase):
    def purchase(self, visits=1, price=25):
        before = record(1, 'SHOP', 'stock')
        records = [before]
        for _ in range(visits):
            for kind in ('MAP', 'SHOP'):
                r = record(len(records) + 1, kind, 'stock')
                r[3].step_id = 2 if kind == 'MAP' else 1
                records.append((*r[:4], {}, -1))
        result = record(len(records) + 1, 'SHOP', 'sold', 'PROCEED', evidence='new')
        result[3].step_id = 2
        records.append(result)
        for r in records:
            frame = r[3]
            seats = np.zeros((1, s.N_COLS[s.Table.SEATS]), dtype='<i4')
            seats[0, s.SeatCol.GOLD] = 100 - (price if r is result else 0)
            options = np.zeros((2, s.N_COLS[s.Table.OPTIONS]), dtype='<i4')
            options[:, s.OptionCol.POS] = [0, 1]
            options[:, s.OptionCol.FLAGS] = s.OptionFlag.STOCKED
            options[:, s.OptionCol.PRICE] = price
            if r is result:
                options[1, s.OptionCol.FLAGS] = 0
            tables = {s.Table.SEATS: seats, s.Table.OPTIONS: options}
            frame.table = lambda t, get=frame.table, data=tables: data[t] if t in data else get(t)
            frame.table(s.Table.ACTIONS)[0, [s.ActionCol.SRC_TABLE, s.ActionCol.SRC_ROW]] = s.Table.OPTIONS, 1
        return records

    def test_sale_after_map_uses_only_the_verified_result_once(self):
        for visits, price in ((1, 25), (2, 0)):
            records = self.purchase(visits, price)
            self.assertEqual(flows(records)[1].end, len(records))
            with patch.object(Backend, 'vocab', return_value=SimpleNamespace(name=lambda *_: 'CARD')):
                for deferred in (False, True):
                    rows, jobs, errors = scan(records, deferred=deferred)
                    self.assertEqual(errors, [])
                    self.assertEqual(jobs, [(1, len(records))])
                    choices = [p for p in timeline(rows, [])[0] if p.get('review_kind') == 'choice']
                    self.assertEqual([(p['gold_before'], p['gold_after']) for p in choices], [(100, 100 - price)])

    def test_reject_unproven_or_interrupted_return(self):
        for at, name, value in ((1, 'relic_digest', None), (1, 'episode_id', 2), (2, 'step_id', 2),
                                (2, 'payload', b'changed'), (2, 'relic_digest', 'changed'), (3, 'step_id', 3)):
            records = self.purchase()
            setattr(records[at][3], name, value)
            self.assertEqual(flows(records)[1].status, 'incomplete')
        for at in (1, 2):
            records = self.purchase()
            records[at] = (*records[at][:4], {'chosen': 0}, 0)
            self.assertEqual(flows(records)[1].status, 'incomplete')
            self.assertEqual(flows(self.purchase()[:at + 1])[1].status, 'incomplete')

    def test_reject_wrong_slot_payment_and_later_sale(self):
        for sold in ([], [0], [0, 1]):
            records = self.purchase()
            options = records[-1][3].table(s.Table.OPTIONS)
            options[:, s.OptionCol.FLAGS] = s.OptionFlag.STOCKED
            options[sold, s.OptionCol.FLAGS] = 0
            self.assertEqual(flows(records)[1].status, 'incomplete')
        records = self.purchase()
        records[-1][3].table(s.Table.SEATS)[0, s.SeatCol.GOLD] += 1
        valid = self.purchase()[-1]
        records.append((5, *valid[1:]))
        self.assertEqual(flows(records)[1].status, 'incomplete')


class ChoiceFlowTests(unittest.TestCase):
    def test_forced_dialogue_is_a_recorded_action_without_alternatives(self):
        import journal_timeline
        records = [record(5, 'EVENT', 'entry'), record(8, 'EVENT', 'next', 'PROCEED', automatic=True)]
        key = 'example', 5
        op = dict(id=4, stream="first", seq=7, kind='EVENT', before=dict(gold=9), after=dict(gold=9))
        journal = SimpleNamespace(bindings={key: (op, 0)}, blocked={}, settlements={},
                                  frames={key: dict(peek=True)}, order={key: 0, ('example', 8): 2},
                                  actions=[op], missing={}, restored=set())
        ledger = SimpleNamespace(journal=journal)

        def analyze():
            with patch('journal_bind.verify_state', return_value=True):
                rows = [row for row, _ in review.scan_frames(Path('example'), [], Backend(), {}, 'DEFECT', [],
                                                             prepared=records, ledger=ledger)]
            return journal_timeline.timeline(journal, rows, {})

        rows = analyze()
        self.assertEqual(rows[0]['journal_id'], 'first/7')
        self.assertEqual(rows[0]['choice_status'], 'completed')
        points, _ = timeline(rows, [])
        self.assertEqual([p.get('review_kind') for p in points if p.get('review_source')], ['action'])
        journal.frames[key]['peek'] = False
        self.assertTrue(analyze()[0]["forced_continuation"])

    def test_forced_event_does_not_report_a_missing_alternative(self):
        before = record(1, "EVENT", "entry")[3]
        after = record(2, "MAP", "exit")[3]
        source = {"serial": 1}
        work = review.iter_choice_scores(Backend(), (before, 0, {}, source, None), after, "a", 2, "DEFECT")
        self.assertEqual(review.finish_scores(work), [])
        self.assertNotIn("replay_status", source)

    def test_replayed_dialogue_is_not_a_choice_but_the_next_branch_still_is(self):
        import journal_timeline
        records = [record(5, "EVENT", "first"), record(100, "EVENT", "second"),
                   record(6, "EVENT", "result", "PROCEED", automatic=True)]
        for entry in records[:2]:
            frame = entry[3]
            actions = np.repeat(frame.table(s.Table.ACTIONS), 2, axis=0)
            actions[1, s.ActionCol.VERB] = s.Verb.DISCARD_POTION
            frame.table = lambda t, a=actions, get=frame.table: a if t == s.Table.ACTIONS else get(t)
            frame.n_actions = 2
        first, second, end = (("example", sn) for sn in (5, 100, 6))
        ops = [dict(id=n, stream="s", seq=n+1, kind="EVENT", after={}) for n in (1, 2)]
        plan = SimpleNamespace(bindings={first: (ops[0], 0), second: (ops[1], 0)}, blocked={},
                               settlements={first: 100, second: 6}, order={first: 0, second: 1.5, end: 3},
                               frames={first: {}, second: {}, end: {}}, actions=ops, missing={}, restored={second})

        def analyze():
            with patch("journal_bind.verify_state", return_value=True):
                rows = [r for r, _ in review.scan_frames(Path("example"), [], Backend(), {}, "DEFECT", [],
                                                         prepared=records, ledger=SimpleNamespace(journal=plan))]
            rows = journal_timeline.timeline(plan, rows, {})
            self.assertTrue(rows[1]["journal_recovered"])
            self.assertEqual([r.get("choice_status") for r in rows[:2]], ["completed", "completed"])
            return [p["review_kind"] for p in timeline(rows, [])[0] if p.get("review_source")]

        self.assertEqual(analyze(), ["action", "action"])
        records[1][3].table(s.Table.ACTIONS)[1, s.ActionCol.VERB] = s.Verb.CHOOSE_OPTION
        self.assertEqual(analyze(), ["action", "choice"])

    def test_cancel_then_rest_in_preview_sync_and_progressive_analysis(self):
        records = [record(1, 'REST', 'start'), record(2, 'CARDSELECT', 'menu', 'CANCEL'),
                   record(3, 'REST', 'start'), record(4, 'REST', 'healed', 'PROCEED')]
        for inference, deferred in [(False, False), (True, False), (True, True)]:
            with self.subTest(inference=inference, deferred=deferred):
                rows, jobs, errors = scan(records, inference=inference, deferred=deferred)
                points, _ = timeline(rows, [])
                choices = [p for p in points if p.get('review_kind') == 'choice']
                self.assertEqual([p['review_source'] for p in choices], ['test-session:3'])
                self.assertEqual(rows[0]['choice_status'], 'cancelled')
                self.assertNotIn('estimates', rows[0])
                self.assertEqual(jobs, [(3, 4)] if inference else [])
                self.assertEqual(errors, [])

    def test_cancelled_submenu_in_each_room(self):
        for kind in ('REST', 'SHOP', 'EVENT'):
            with self.subTest(kind=kind):
                result = flows([record(1, kind, 'root'), record(2, 'CARDSELECT', 'menu', 'CANCEL'),
                                record(3, kind, 'root', 'PROCEED')])
                self.assertEqual(result[1].status, 'cancelled')

    def test_repeated_cancel_then_confirm_keeps_only_completed_attempt(self):
        records = [record(1, 'REST', 'root'), record(2, 'CARDSELECT', 'menu', 'CANCEL'),
                   record(3, 'REST', 'root'), record(4, 'CARDSELECT', 'menu', 'CANCEL'),
                   record(5, 'REST', 'root'), record(6, 'CARDSELECT', 'menu', 'SELECT_CARD'),
                   record(7, 'CARDSELECT', 'selected', 'CONFIRM_SELECTION'),
                   record(8, 'REST', 'upgraded', 'PROCEED')]
        rows, jobs, _ = scan(records)
        self.assertEqual(jobs, [(5, 8)])
        points, _ = timeline(rows, [])
        self.assertEqual([p['review_source'] for p in points if p.get('review_kind') == 'choice'], ['test-session:5'])

    def test_cancel_inner_confirmation_then_retry_does_not_cancel_parent(self):
        records = [record(1, 'REST', 'root'), record(2, 'CARDSELECT', 'menu', 'SELECT_CARD'),
                   record(3, 'CONFIRM', 'confirm', 'CANCEL'),
                   record(4, 'CARDSELECT', 'menu', 'SELECT_CARD'),
                   record(5, 'CONFIRM', 'confirm', 'CONFIRM_SELECTION'),
                   record(6, 'REST', 'upgraded', 'PROCEED')]
        self.assertEqual(flows(records)[1].end, 6)
        self.assertEqual(scan(records)[1], [(1, 6)])

    def test_completed_purchase_before_cancelled_removal_survives(self):
        records = [record(1, 'SHOP', 'before-buy'), record(2, 'SHOP', 'after-buy'),
                   record(3, 'CARDSELECT', 'remove-menu', 'CANCEL'),
                   record(4, 'SHOP', 'after-buy', 'PROCEED')]
        result = flows(records)
        self.assertEqual(result[1].end, 2)
        self.assertEqual(result[2].status, 'cancelled')
        self.assertEqual(scan(records)[1], [(1, 2)])

    def test_cancel_after_committed_change_does_not_undo_parent(self):
        records = [record(1, 'SHOP', 'before-buy'), record(2, 'CARDSELECT', 'bonus-menu', 'CANCEL'),
                   record(3, 'SHOP', 'after-buy', 'PROCEED')]
        self.assertEqual(flows(records)[1].end, 3)

    def test_nested_event_back_cancels_only_abandoned_stages(self):
        records = [record(1, 'EVENT', 'initial'), record(2, 'EVENT', 'category'),
                   record(3, 'EVENT', 'detail', 'CANCEL'), record(4, 'EVENT', 'category'),
                   record(5, 'EVENT', 'result', 'PROCEED')]
        result = flows(records)
        self.assertEqual(result[1].end, 2)
        self.assertEqual(result[2].status, 'cancelled')
        self.assertEqual(result[4].end, 5)
        self.assertEqual(scan(records)[1], [(1, 2), (4, 5)])

    def test_distinct_event_stages_are_not_collapsed(self):
        records = [record(1, 'EVENT', 'initial'), record(2, 'EVENT', 'category'),
                   record(3, 'EVENT', 'detail'), record(4, 'EVENT', 'result', 'PROCEED')]
        self.assertEqual(scan(records)[1], [(1, 2), (2, 3), (3, 4)])

    def test_identical_state_without_cancel_does_not_erase_completed_choices(self):
        records = [record(1, 'EVENT', 'root'), record(2, 'EVENT', 'root'),
                   record(3, 'EVENT', 'root', 'PROCEED')]
        self.assertEqual(scan(records)[1], [(1, 2), (2, 3)])

    def test_two_purchases_and_another_cancel_are_separate(self):
        records = [record(1, 'SHOP', 'before'), record(2, 'SHOP', 'bought-one'),
                   record(3, 'SHOP', 'bought-two'), record(4, 'CARDSELECT', 'menu', 'CANCEL'),
                   record(5, 'SHOP', 'bought-two', 'PROCEED')]
        self.assertEqual(scan(records)[1], [(1, 2), (2, 3)])
        # A shop action may be free. The timeline must use the resolved flow,
        # not require gold to change or alternatives to finish first.
        for inference in (False, True):
            rows, _, _ = scan(records, inference=inference)
            for row in rows:
                row.update(gold=100, shop_purchase=row['kind'] == 'SHOP')
            points, _ = timeline(rows, [])
            self.assertEqual([p['review_source'] for p in points if p.get('review_kind') == 'choice'],
                             ['test-session:1', 'test-session:2'])

    def test_changed_relic_evidence_does_not_prove_cancellation(self):
        records = [record(1, 'EVENT', 'root'), record(2, 'CARDSELECT', 'menu', 'CANCEL'),
                   record(3, 'EVENT', 'root', 'PROCEED', evidence='changed')]
        self.assertEqual(flows(records)[1].status, 'completed')

    def test_room_or_session_boundary_never_completes_or_cancels_previous_action(self):
        for change in ({'floor': 17}, {'episode': 2}):
            records = [record(1, 'REST', 'root'), record(2, 'CARDSELECT', 'menu', 'CANCEL'),
                       record(3, 'REST', 'root', 'PROCEED', **change)]
            self.assertEqual(flows(records)[1].status, 'incomplete')

    def test_visible_bundle_and_parent_keep_separate_jobs_at_same_result(self):
        records = [record(1, 'EVENT', 'trade'), record(2, 'BUNDLE', 'visible-packs'),
                   record(3, 'EVENT', 'settled', 'PROCEED')]
        for deferred in (True, False):
            rows, jobs, errors = scan(records, deferred=deferred)
            self.assertEqual(errors, [])
            self.assertEqual(jobs, [(1, 3), (2, 3)])
            self.assertIn("estimates", rows[0])
            self.assertIn("estimates", rows[1])
            self.assertIsNot(rows[0]["estimates"], rows[1]["estimates"])
            points, _ = timeline(rows, [])
            self.assertEqual([p["review_source"] for p in points if p.get("review_kind") == "choice"],
                             ["test-session:1", "test-session:2"])

    def test_missing_result_is_visible_and_not_scored(self):
        records = [record(1, 'REST', 'root'), record(2, 'CARDSELECT', 'menu', 'CANCEL')]
        rows, jobs, errors = scan(records)
        self.assertEqual(jobs, [])
        self.assertEqual(errors, [])
        self.assertIn('当前版本无法复盘', rows[0]['replay_status'])
        self.assertEqual(timeline(rows, [])[0], [])
        report = review.assemble_report({}, Path('test.run'), [], [], rows, errors)
        self.assertTrue(any('当前版本无法复盘' in message for message in report['warnings']))

    def test_long_selection_does_not_complete_after_arbitrary_step_limit(self):
        records = [record(1, 'REST', 'root')]
        records += [record(i, 'CARDSELECT', f'selected-{i}', 'SELECT_CARD') for i in range(2, 22)]
        records += [record(22, 'REST', 'upgraded', 'PROCEED')]
        self.assertEqual(flows(records)[1].end, 22)

    def test_automatic_snapshot_does_not_hide_cancelled_return(self):
        records = [record(1, 'REST', 'root'), record(2, 'CARDSELECT', 'menu', 'CANCEL'),
                   record(3, 'REST', 'root', automatic=True), record(4, 'REST', 'root', 'PROCEED')]
        self.assertEqual(flows(records)[1].status, 'cancelled')

    def test_reward_preview_uses_same_cancellation_result(self):
        records = [record(1, 'CARDREWARD', 'offer', 'SKIP'), record(2, 'REWARD', 'reward', 'PROCEED')]
        self.assertEqual(flows(records, previews={1})[1].status, 'cancelled')


if __name__ == '__main__':
    unittest.main()
