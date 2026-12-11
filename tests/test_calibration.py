"""Behavioral specification for the calibration-spectrum retest feature.

Covers the worked tail-shaft example, exact card/frame matching under
independent half-up rounding, exact Pareto tree synthesis and the two-party
selection rule, durable orders, first-wins concurrent lamp reports, report
idempotency, restart recovery, frame isolation, determinism and the 60 ms query
budget, plus HTTP and CLI entry points.
"""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import random
from contextlib import redirect_stdout
from http.client import HTTPConnection
from pathlib import Path
import tempfile
import threading
import time
import unittest

from service.application import Application
from service.cli import main as cli_main
from service.domain import calibration_core as core
from service.domain import workflow
from service.errors import ServiceError
from service.http_api import ApiServer
from tests import FIXTURE_DIRECTORY
from service.scenario import load_steps, play


FINE_LINES = [142] + [149] * 7
FINE_TOTAL = 1185
COARSE_LINES = [1] * 8
COARSE_TOTAL = 12
BAD_COARSE_TOTAL = 13

POINTS = ["pa", "q1", "q2", "q3"]
RARE_COMBOS = [(0, 0, 0), (0, 0, 1), (0, 1, 0), (0, 1, 1),
               (1, 0, 0), (1, 0, 1), (1, 1, 0)]


def example_cards(shared_powers=None):
    powers = shared_powers or FINE_LINES
    cards = [{"id": "common", "frequency": 65, "powers": list(powers),
              "lamps": {"pa": 1, "q1": 1, "q2": 1, "q3": 1}}]
    for index, combo in enumerate(RARE_COMBOS, 1):
        a, b, c = combo
        cards.append({"id": f"rare{index}", "frequency": 5, "powers": list(powers),
                      "lamps": {"pa": 0, "q1": a, "q2": b, "q3": c}})
    return cards


def opening_card_set():
    """The opening anecdote: one true fine card plus coarse-only decoys."""
    return [
        {"id": "C-true", "frequency": 100, "powers": list(FINE_LINES),
         "lamps": {"probe": 1}},
        {"id": "C-d1", "frequency": 0, "powers": [140] + [149] * 7,
         "lamps": {"probe": 0}},
        {"id": "C-d2", "frequency": 0, "powers": [149] * 8,
         "lamps": {"probe": 0}},
        {"id": "C-d3", "frequency": 0, "powers": [142] + [148] * 7,
         "lamps": {"probe": 0}},
    ]


def navigate(tree, path):
    node = tree
    for step in path:
        assert node["type"] == "query"
        assert node["point"] == step["point"]
        node = node["on"] if step["lamp"] == 1 else node["off"]
    return node


def verify_sheet(cards, points, plan):
    """Every route must replay against the card lamp table to its named leaf."""
    by_id = {card["id"]: card for card in cards}
    depths = core.tree_depths(plan["tree"])
    assert set(depths) == set(by_id)
    for route in plan["routes"]:
        card = by_id[route["card"]]
        for index, step in enumerate(route["route"], 1):
            assert step["step"] == index
            assert card["lamps"][step["point"]] == step["lamp"]
        leaf = navigate(plan["tree"], route["route"])
        assert leaf["type"] == "leaf" and leaf["card"] == route["card"]
        assert depths[route["card"]] == len(route["route"])
    assert plan["max_wirings"] == max(depths.values())
    assert plan["total_wirings"] == sum(by_id[cid]["frequency"] * depth
                                        for cid, depth in depths.items())


class RoundingAndMatchingTests(unittest.TestCase):
    def test_half_up_rounding_boundaries(self):
        reading = core.meter_reading
        self.assertEqual(reading(142, 100), 1)
        self.assertEqual(reading(149, 100), 1)
        self.assertEqual(reading(50, 100), 1)   # 0.5 rounds up
        self.assertEqual(reading(49, 100), 0)
        self.assertEqual(reading(150, 100), 2)
        self.assertEqual(reading(0, 100), 0)
        self.assertEqual(reading(FINE_TOTAL, 100), 12)
        self.assertEqual(reading(FINE_TOTAL, 1), 1185)
        self.assertEqual(reading(10, 3), 3)      # 3.333 -> 3
        self.assertEqual(reading(11, 3), 4)      # 3.666 -> 4

    def test_fine_and_coarse_both_recognize_true_card(self):
        cards = opening_card_set()
        fine = core.parse_frame(FINE_LINES, FINE_TOTAL, 1)
        coarse = core.parse_frame(COARSE_LINES, COARSE_TOTAL, 100)
        fine_matches = core.match_cards(fine, cards)
        coarse_matches = core.match_cards(coarse, cards)
        self.assertEqual([c["id"] for c in fine_matches], ["C-true"])
        self.assertIn("C-true", [c["id"] for c in coarse_matches])
        self.assertEqual(len(coarse_matches), 4)  # independent rounding widens the net
        diag_fine = core.diagnose_frame(fine, cards)
        diag_coarse = core.diagnose_frame(coarse, cards)
        self.assertFalse(diag_fine["energy_anomaly"])
        self.assertEqual(diag_fine["verdict"], "normal")
        self.assertTrue(diag_coarse["raw_energy_anomaly"])  # 8 vs 12 naive gap
        self.assertFalse(diag_coarse["energy_anomaly"])     # calibration clears it
        self.assertEqual(diag_coarse["verdict"], "rounding_explained")

    def test_coarse_total_13_matches_nothing(self):
        frame = core.parse_frame(COARSE_LINES, BAD_COARSE_TOTAL, 100)
        diag = core.diagnose_frame(frame, opening_card_set())
        self.assertEqual(diag["matched_count"], 0)
        self.assertEqual(diag["verdict"], "readings_mismatch")
        self.assertTrue(diag["energy_anomaly"])

    def test_total_meter_must_match_independently(self):
        card = example_cards()[:1]
        # Lines project correctly on coarse but a wrong total must reject.
        frame = core.parse_frame(COARSE_LINES, 11, 100)
        self.assertEqual(core.match_cards(frame, card), [])
        frame_ok = core.parse_frame(COARSE_LINES, COARSE_TOTAL, 100)
        self.assertEqual(len(core.match_cards(frame_ok, card)), 1)

    def test_eight_lines_are_required(self):
        with self.assertRaises(core.CalibrationInput):
            core.parse_frame([1, 2, 3], 6, 1)
        with self.assertRaises(core.CalibrationInput):
            core.normalize_cards([{"id": "c", "powers": [1] * 7, "lamps": {}}])


class OptimizerTests(unittest.TestCase):
    def test_canonical_eight_card_example_metrics(self):
        cards = example_cards()
        opening = core.evaluate_opening(
            core.parse_frame(COARSE_LINES, COARSE_TOTAL, 100),
            cards, POINTS, limit=4, target_total=200, target_max_depth=3)
        self.assertEqual(opening["outcome"], "issued")
        plan = opening["plan"]
        verify_sheet(cards, POINTS, plan)
        self.assertEqual(plan["total_wirings"], 200)   # 65*1 + 5*(3 + 6*4)
        self.assertEqual(plan["max_wirings"], 4)
        self.assertEqual(plan["depths"]["common"], 1)
        self.assertEqual(plan["depths"]["rare7"], 3)
        for cid in [f"rare{i}" for i in range(1, 7)]:
            self.assertEqual(plan["depths"][cid], 4)
        frontier = {(row["total_wirings"], row["max_wirings"])
                    for row in plan["pareto_frontier"]}
        self.assertEqual(frontier, {(200, 4), (300, 3)})
        self.assertEqual(plan["selection"]["rationale"],
                         "targets_conflict_service_arbitration")
        self.assertFalse(plan["selection"]["target_total"]["achieved"])  # 200 < 200 false
        self.assertTrue(plan["selection"]["target_total"]["within_target"])

    def test_both_targets_met_is_honored_together(self):
        cards = example_cards()
        opening = core.evaluate_opening(
            core.parse_frame(COARSE_LINES, COARSE_TOTAL, 100),
            cards, POINTS, limit=4, target_total=201, target_max_depth=5)
        plan = opening["plan"]
        self.assertEqual(plan["selection"]["rationale"], "both_targets_achieved")
        self.assertEqual(plan["total_wirings"], 200)
        self.assertEqual(plan["max_wirings"], 4)
        self.assertTrue(plan["selection"]["target_total"]["achieved"])
        self.assertTrue(plan["selection"]["target_max_depth"]["achieved"])

    def test_single_match_is_direct(self):
        card = example_cards()[:1]
        opening = core.evaluate_opening(
            core.parse_frame(FINE_LINES, FINE_TOTAL, 1), card, POINTS, limit=4)
        self.assertEqual(opening["outcome"], "direct")
        self.assertEqual(opening["identified_card"], "common")
        self.assertEqual(opening["plan"]["max_wirings"], 0)
        self.assertEqual(opening["plan"]["routes"][0]["route"], [])

    def test_indistinguishable_and_limit_cases(self):
        same = [{"id": "A", "frequency": 50, "powers": [10] * 8,
                 "lamps": {"p1": 0, "p2": 1}},
                {"id": "B", "frequency": 50, "powers": [10] * 8,
                 "lamps": {"p1": 0, "p2": 1}}]
        opening = core.evaluate_opening(
            core.parse_frame([10] * 8, 80, 1), same, ["p1", "p2"], limit=5)
        self.assertEqual(opening["outcome"], "unworkable")
        self.assertEqual(opening["reason"], "cards_are_not_distinguishable_by_the_points")

        three = [
            {"id": "A", "frequency": 1, "powers": [10] * 8, "lamps": {"p1": 0, "p2": 0}},
            {"id": "B", "frequency": 1, "powers": [10] * 8, "lamps": {"p1": 0, "p2": 1}},
            {"id": "C", "frequency": 1, "powers": [10] * 8, "lamps": {"p1": 1, "p2": 0}},
        ]
        too_tight = core.evaluate_opening(
            core.parse_frame([10] * 8, 80, 1), three, ["p1", "p2"], limit=1)
        self.assertEqual(too_tight["outcome"], "unworkable")
        self.assertEqual(too_tight["reason"], "wiring_limit_too_small")
        self.assertEqual(too_tight["min_max_depth"], 2)
        feasible = core.evaluate_opening(
            core.parse_frame([10] * 8, 80, 1), three, ["p1", "p2"], limit=2)
        self.assertEqual(feasible["outcome"], "issued")
        verify_sheet(three, ["p1", "p2"], feasible["plan"])

    def test_frontier_matches_independent_exhaustive_search(self):
        rng = random.Random(20261211)

        def exhaustive_pairs(cards, points):
            m = len(cards)
            bits = [[card["lamps"][p] for p in points] for card in cards]
            weights = [card["frequency"] for card in cards]
            memo = {}

            def enum(mask):
                if mask in memo:
                    return memo[mask]
                members = [j for j in range(m) if mask & (1 << j)]
                if len(members) == 1:
                    memo[mask] = {(0, 0)}
                    return memo[mask]
                pairs = set()
                subset_weight = sum(weights[j] for j in members)
                for qi in range(len(points)):
                    zero = one = 0
                    for j in members:
                        if bits[j][qi] == 0:
                            zero |= 1 << j
                        else:
                            one |= 1 << j
                    if not zero or not one:
                        continue
                    for cz, hz in enum(zero):
                        for co, ho in enum(one):
                            pairs.add((subset_weight + cz + co, 1 + max(hz, ho)))
                memo[mask] = pairs
                return pairs

            return enum((1 << m) - 1)

        def pareto(pairs):
            return {(w, h) for w, h in pairs
                    if not any((ow <= w and oh <= h and (ow < w or oh < h))
                               for ow, oh in pairs)}

        for trial in range(80):
            m = rng.randint(2, 5)
            distinct = trial % 3 == 0
            # Unique binary signatures need 2**p >= m.
            p = rng.randint(m.bit_length(), 5) if distinct else rng.randint(1, 5)
            points = [f"P{i}" for i in range(p)]
            cards = []
            signatures = set()
            for j in range(m):
                if distinct:
                    sig = tuple(rng.randint(0, 1) for _ in range(p))
                    while sig in signatures:
                        sig = tuple(rng.randint(0, 1) for _ in range(p))
                    signatures.add(sig)
                else:
                    sig = tuple(rng.randint(0, 1) for _ in range(p))
                cards.append({"id": f"c{j}", "frequency": rng.randint(0, 100),
                              "powers": [1] * 8,
                              "lamps": {point: bit for point, bit in zip(points, sig)}})
            frontier = core.synthesize_frontier(cards, points)
            brute = pareto(exhaustive_pairs(cards, points))
            got = {(row["w"], row["h"]) for row in frontier}
            if len({tuple(c["lamps"][p] for p in points) for c in cards}) < m:
                continue  # inseparable tables legitimately yield no tree
            self.assertEqual(got, brute, f"trial {trial} mismatch")
            chosen, _ = core.select_plan(frontier, None, None)
            self.assertEqual((chosen["w"], chosen["h"]),
                             min((row["w"], row["h"]) for row in frontier))
            envelope = core.make_plan_envelope(
                cards, points, chosen, frontier, "test", None, None, 12)
            verify_sheet(cards, points, envelope)

    def test_swap_rule_only_mandates_dominating_replacement(self):
        held = {"total_wirings": 200, "max_wirings": 4}
        better_total = {"total_wirings": 180, "max_wirings": 4}
        better_both = {"total_wirings": 190, "max_wirings": 3}
        tradeoff = {"total_wirings": 150, "max_wirings": 6}  # one side worse
        self.assertEqual(core.swap_recommendation(held, [tradeoff]), None)
        self.assertEqual(core.swap_recommendation(held, [better_total])["total_wirings"], 180)
        pick = core.swap_recommendation(held, [tradeoff, better_both, better_total])
        self.assertEqual((pick["total_wirings"], pick["max_wirings"]), (180, 4))


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "retest.sqlite3"
        self.app = Application(self.db, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)
        self.cards = example_cards()
        self.payload = {"scale": 100, "lines": COARSE_LINES, "total": COARSE_TOTAL,
                        "cards": self.cards, "points": POINTS, "max_wirings": 4,
                        "target_total": 200, "target_max_depth": 3}

    def dispatch(self, action, data, request_id=None):
        return self.app.dispatch(action, data, request_id)[0]

    def test_scenario_fixture_plays_all_steps(self):
        app = Application(Path(self.directory.name) / "scenario.sqlite3",
                          workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        steps = load_steps(FIXTURE_DIRECTORY / "calibration-retest.json")
        played = play(app, steps)
        self.assertEqual(played["passed"], len(steps))

    def test_twenty_repeated_judgments_identical_and_fast(self):
        timings = []
        first = None
        for _ in range(20):
            started = time.perf_counter()
            result = self.dispatch("calibration-match", self.payload)
            timings.append((time.perf_counter() - started) * 1000)
            rendered = json.dumps(result, sort_keys=True, ensure_ascii=False)
            if first is None:
                first = rendered
            self.assertEqual(rendered, first)
        self.assertEqual(result["match_count"], 8)
        self.assertGreaterEqual(sum(ms <= 60 for ms in timings), 19, timings)

    def test_create_lists_all_matching_cards_and_metrics(self):
        view = self.dispatch("create-calibration-retest-order",
                             {**self.payload, "order_id": "ord-1"})
        self.assertEqual(view["order_id"], "ord-1")
        self.assertEqual(view["matched_count"], 8)
        self.assertEqual([c["id"] for c in view["matched_cards"]],
                         ["common"] + [f"rare{i}" for i in range(1, 8)])
        self.assertEqual(view["next_point"], "pa")
        self.assertEqual(view["plan"]["total_wirings"], 200)
        self.assertEqual(view["plan"]["max_wirings"], 4)
        self.assertFalse(view["diagnosis"]["energy_anomaly"])

    def test_mismatch_and_unworkable_are_reported_not_orders(self):
        with self.assertRaises(ServiceError) as caught:
            self.dispatch("create-calibration-retest-order",
                          {**self.payload, "order_id": "bad", "total": 13})
        self.assertEqual(caught.exception.status, 422)
        self.assertEqual(caught.exception.code, "readings_mismatch")
        self.assertEqual(caught.exception.details["outcome"], "mismatch")
        preview = self.dispatch("calibration-retest-preview", {**self.payload, "total": 13})
        self.assertEqual(preview["outcome"], "mismatch")
        self.assertFalse(preview["order_creatable"])
        self.assertEqual(self.dispatch("list-calibration-retest-orders", {})["count"], 0)

    def test_single_match_directly_recognizes_card(self):
        data = {"scale": 1, "lines": FINE_LINES, "total": FINE_TOTAL,
                "points": ["pa"],
                "cards": [{"id": "C-true", "frequency": 100, "powers": list(FINE_LINES),
                           "lamps": {"pa": 1}}]}
        view = self.dispatch("create-calibration-retest-order", data)
        self.assertEqual(view["outcome"], "direct")
        self.assertEqual(view["status"], "completed")
        self.assertEqual(view["identified_card"], "C-true")
        self.assertIsNone(view["next_point"])

    def test_full_walk_reports_and_wrong_point_rejected(self):
        view = self.dispatch("create-calibration-retest-order",
                             {**self.payload, "order_id": "walk"})
        # Wrong point for the current step.
        with self.assertRaises(ServiceError) as caught:
            self.dispatch("report-calibration-lamp",
                           {"order_id": "walk", "report_id": "bad-point",
                            "point": "q1", "lamp": 0})
        self.assertEqual(caught.exception.code, "wrong_point")
        # Follow the rare7 route: pa=灭, q1=亮, q2=亮.
        ack1 = self.dispatch("report-calibration-lamp",
                              {"order_id": "walk", "report_id": "w1", "step": 1,
                               "point": "pa", "lamp": 0})
        self.assertEqual(ack1["next_point"], "q1")
        ack2 = self.dispatch("report-calibration-lamp",
                              {"order_id": "walk", "report_id": "w2", "step": 2,
                               "point": "q1", "lamp": 1})
        self.assertEqual(ack2["next_point"], "q2")
        ack3 = self.dispatch("report-calibration-lamp",
                              {"order_id": "walk", "report_id": "w3", "step": 3,
                               "point": "q2", "lamp": 1})
        self.assertEqual(ack3["status"], "completed")
        self.assertEqual(ack3["identified_card"], "rare7")
        view = self.dispatch("get-calibration-retest-order", {"order_id": "walk"})
        self.assertEqual([r["point"] for r in view["reports"]], ["pa", "q1", "q2"])
        self.assertEqual(view["path"][-1]["lamp_label"], "亮")
        # Reporting after completion is rejected.
        with self.assertRaises(ServiceError) as caught:
            self.dispatch("report-calibration-lamp",
                          {"order_id": "walk", "report_id": "late", "point": "q2", "lamp": 1})
        self.assertEqual(caught.exception.status, 409)

    def test_original_report_id_retry_registers_once(self):
        self.dispatch("create-calibration-retest-order", {**self.payload, "order_id": "idem"})
        body = {"order_id": "idem", "report_id": "lamp-no-42", "step": 1,
                "point": "pa", "lamp": 1}
        first = self.dispatch("report-calibration-lamp", body)
        second = self.dispatch("report-calibration-lamp", body)
        self.assertFalse(first["report_replayed"])
        self.assertTrue(second["report_replayed"])
        view = self.dispatch("get-calibration-retest-order", {"order_id": "idem"})
        self.assertEqual(view["reported_count"], 1)
        self.assertEqual(view["identified_card"], "common")
        # Same report id with changed content is a conflict.
        with self.assertRaises(ServiceError) as caught:
            self.dispatch("report-calibration-lamp",
                          {**body, "lamp": 0})
        self.assertEqual(caught.exception.code, "report_key_conflict")

    def test_concurrent_opposite_reports_have_one_winner(self):
        self.dispatch("create-calibration-retest-order",
                      {**self.payload, "order_id": "race"})
        outcomes = []
        errors = []
        lock = threading.Lock()

        def report(lamp, report_id):
            try:
                ack = self.dispatch("report-calibration-lamp",
                                    {"order_id": "race", "report_id": report_id,
                                     "point": "pa", "lamp": lamp})
                with lock:
                    outcomes.append((lamp, ack["accepted"], ack["step"]))
            except ServiceError as exc:
                with lock:
                    errors.append((lamp, exc.status, exc.code))

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(report, 1, "race-a"), pool.submit(report, 0, "race-b")]
            for future in futures:
                future.result()
        self.assertEqual(len(outcomes), 1, outcomes)
        self.assertEqual(len(errors), 1, errors)
        self.assertEqual(errors[0][1], 409)
        view = self.dispatch("get-calibration-retest-order", {"order_id": "race"})
        self.assertEqual(view["reported_count"], 1)
        self.assertEqual(view["reports"][0]["lamp"], outcomes[0][0])

        # The winner can walk the sheet to its leaf using the returned next point.
        while view["status"] == "open":
            current = navigate(view["plan"]["tree"], view["path"])
            self.assertEqual(view["next_point"], current["point"])
            ack = self.dispatch("report-calibration-lamp",
                                {"order_id": "race", "report_id": f"walk-{view['reported_count']}",
                                 "point": view["next_point"], "lamp": 0})
            view = self.dispatch("get-calibration-retest-order", {"order_id": "race"})
            self.assertEqual(ack["order"]["status"], view["status"])
        self.assertIsNotNone(view["identified_card"])
        leaf = navigate(view["plan"]["tree"], view["path"])
        self.assertEqual(leaf["card"], view["identified_card"])

    def test_state_and_next_point_survive_restart(self):
        self.dispatch("create-calibration-retest-order",
                      {**self.payload, "order_id": "restart"})
        self.dispatch("report-calibration-lamp",
                      {"order_id": "restart", "report_id": "rr1", "point": "pa", "lamp": 0})
        restarted = Application(self.db, workflow.configure, workflow.ACTIONS,
                                workflow.REPLAY_ACTIONS)
        view = restarted.dispatch("get-calibration-retest-order",
                                  {"order_id": "restart"})[0]
        self.assertEqual(view["status"], "open")
        self.assertEqual(view["reported_count"], 1)
        self.assertEqual(view["reports"][0]["point"], "pa")
        self.assertEqual(view["next_point"], "q1")
        ack = restarted.dispatch("report-calibration-lamp",
                                 {"order_id": "restart", "report_id": "rr2",
                                  "point": "q1", "lamp": 1})[0]
        self.assertEqual(ack["next_point"], "q2")

    def test_two_orders_bind_their_own_frames_and_new_frames_do_not_change_them(self):
        self.dispatch("receive-calibration-frame",
                      {"frame_id": "frm-coarse", "scale": 100,
                       "lines": COARSE_LINES, "total": COARSE_TOTAL})
        self.dispatch("receive-calibration-frame",
                      {"frame_id": "frm-fine", "scale": 1,
                       "lines": FINE_LINES, "total": FINE_TOTAL})
        self.dispatch("register-calibration-cards", {"cards": self.cards})
        self.dispatch("create-calibration-retest-order",
                      {"order_id": "order-coarse", "frame_id": "frm-coarse",
                       "card_ids": ["common"] + [f"rare{i}" for i in range(1, 8)],
                       "max_wirings": 4})
        self.dispatch("create-calibration-retest-order",
                      {"order_id": "order-fine", "frame_id": "frm-fine",
                       "card_ids": ["common"] + [f"rare{i}" for i in range(1, 8)],
                       "max_wirings": 4})
        # A newer frame arrives after both orders are open.
        self.dispatch("receive-calibration-frame",
                      {"frame_id": "frm-new", "scale": 100, "lines": [7] * 8, "total": 700})
        self.dispatch("report-calibration-lamp",
                      {"order_id": "order-coarse", "report_id": "oc1",
                       "point": "pa", "lamp": 1})
        coarse_view = self.dispatch("get-calibration-retest-order",
                                     {"order_id": "order-coarse"})
        fine_view = self.dispatch("get-calibration-retest-order",
                                  {"order_id": "order-fine"})
        self.assertEqual(coarse_view["status"], "completed")
        self.assertEqual(coarse_view["identified_card"], "common")
        self.assertEqual(coarse_view["frame"]["scale"], 100)
        self.assertEqual(fine_view["status"], "open")
        self.assertEqual(fine_view["reports"], [])
        self.assertEqual(fine_view["frame"]["scale"], 1)
        self.assertEqual(fine_view["frame"]["lines"], FINE_LINES)
        # Walk the fine order to rare7; the coarse order stays untouched.
        for report_id, point, lamp in [("of1", "pa", 0), ("of2", "q1", 1), ("of3", "q2", 1)]:
            self.dispatch("report-calibration-lamp",
                          {"order_id": "order-fine", "report_id": report_id,
                           "point": point, "lamp": lamp})
        fine_done = self.dispatch("get-calibration-retest-order", {"order_id": "order-fine"})
        coarse_again = self.dispatch("get-calibration-retest-order", {"order_id": "order-coarse"})
        self.assertEqual(fine_done["identified_card"], "rare7")
        self.assertEqual(coarse_again["identified_card"], "common")
        self.assertEqual(coarse_again["reported_count"], 1)
        frames = self.dispatch("list-calibration-frames", {"limit": 10})["frames"]
        self.assertEqual({frame["frame_id"] for frame in frames},
                         {"frm-coarse", "frm-fine", "frm-new"})

    def test_transport_level_idempotency_key_creates_once(self):
        data = {**self.payload, "order_id": "keyed"}
        first, replayed_first = self.app.dispatch(
            "create-calibration-retest-order", data, "create-key-1")
        second, replayed_second = self.app.dispatch(
            "create-calibration-retest-order", data, "create-key-1")
        self.assertFalse(replayed_first)
        self.assertTrue(replayed_second)
        self.assertEqual(first["order_id"], second["order_id"])
        self.assertEqual(self.dispatch("list-calibration-retest-orders", {})["count"], 1)

    def test_current_diagnosis_reads_latest_frame_and_catalog(self):
        with self.assertRaises(ServiceError) as caught:
            self.dispatch("current-calibration-diagnosis", {})
        self.assertEqual(caught.exception.code, "no_calibration_frame")
        self.dispatch("register-calibration-cards", {"cards": self.cards})
        self.dispatch("receive-calibration-frame",
                      {"frame_id": "frm-coarse", "scale": 100,
                       "lines": COARSE_LINES, "total": COARSE_TOTAL})
        self.dispatch("receive-calibration-frame",
                      {"frame_id": "frm-latest", "scale": 100,
                       "lines": COARSE_LINES, "total": BAD_COARSE_TOTAL})
        latest = self.dispatch("current-calibration-diagnosis", {})
        self.assertEqual(latest["frame_id"], "frm-latest")
        self.assertEqual(latest["match_count"], 0)
        self.assertEqual(latest["verdict"], "readings_mismatch")
        chosen = self.dispatch("current-calibration-diagnosis", {"frame_id": "frm-coarse"})
        self.assertEqual(chosen["frame_id"], "frm-coarse")
        self.assertEqual(chosen["match_count"], 8)
        self.assertFalse(chosen["energy_anomaly"])
        # Twenty identical judgments against the stored current diagnosis.
        rendered = None
        slow = 0
        for _ in range(20):
            started = time.perf_counter()
            result = self.dispatch("current-calibration-diagnosis", {"frame_id": "frm-coarse"})
            slow += (time.perf_counter() - started) > 0.060
            text = json.dumps(result, sort_keys=True, ensure_ascii=False)
            if rendered is None:
                rendered = text
            self.assertEqual(text, rendered)
        self.assertLessEqual(slow, 1)


class HttpAndCliTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "http.sqlite3"
        self.app = Application(self.db, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)
        self.server = ApiServer(("127.0.0.1", 0), self.app)
        self.addCleanup(self.server.server_close)
        self.worker = threading.Thread(target=self.server.serve_forever,
                                        kwargs={"poll_interval": 0.02}, daemon=True)
        self.worker.start()
        self.addCleanup(self.worker.join, 2)
        self.addCleanup(self.server.shutdown)
        self.base = f"127.0.0.1:{self.server.server_address[1]}"

    def request(self, method, path, body=None, headers=None):
        conn = HTTPConnection(self.base, timeout=5)
        self.addCleanup(conn.close)
        raw = json.dumps(body).encode() if body is not None else b"{}"
        conn.request(method, path, raw, headers or {"Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_actions_discoverable_and_full_http_flow(self):
        status, body = self.request("GET", "/v1/actions")
        self.assertEqual(status, 200)
        self.assertIn("create-calibration-retest-order", body["actions"])
        self.assertIn("report-calibration-lamp", body["actions"])

        create_body = {
            "order_id": "http-ord", "scale": 1,
            "lines": [5] * 8, "total": 40, "points": ["p"], "max_wirings": 2,
            "cards": [
                {"id": "A", "frequency": 7, "powers": [5] * 8, "lamps": {"p": 0}},
                {"id": "B", "frequency": 3, "powers": [5] * 8, "lamps": {"p": 1}},
            ],
        }
        status, body = self.request("POST", "/v1/actions/create-calibration-retest-order",
                                    create_body)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["next_point"], "p")
        self.assertEqual(body["result"]["plan"]["total_wirings"], 10)  # 7*1+3*1

        report = {"order_id": "http-ord", "report_id": "http-r1", "point": "p", "lamp": 1}
        headers = {"Content-Type": "application/json", "Idempotency-Key": "http-lamp-key"}
        status, body1 = self.request("POST", "/v1/actions/report-calibration-lamp",
                                     report, headers)
        self.assertEqual(status, 200, body1)
        self.assertEqual(body1["result"]["identified_card"], "B")
        self.assertFalse(body1["replayed"])
        status, body2 = self.request("POST", "/v1/actions/report-calibration-lamp",
                                     report, headers)
        self.assertEqual(status, 200)
        self.assertTrue(body2["replayed"])

        status, body = self.request("POST", "/v1/actions/create-calibration-retest-order",
                                    {**create_body, "order_id": "http-bad", "total": 999})
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "readings_mismatch")
        self.assertIn("details", body["error"])

        status, body = self.request("GET", "/v1/actions/missing-action")
        # GET on action route is not routed; POST unknown action gives 404 below.
        self.assertIn(status, (404, 405))
        status, body = self.request("POST", "/v1/actions/no-such-action", {})
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "unknown_action")

    def test_cli_action_json_entrypoint(self):
        payload = {"scale": 1, "lines": FINE_LINES, "total": FINE_TOTAL,
                   "points": ["probe"],
                   "cards": [{"id": "C-true", "frequency": 100,
                              "powers": list(FINE_LINES), "lamps": {"probe": 1}}]}
        stdout = io.StringIO()
        argv = ["--db", str(self.db), "calibration-match", "--json", json.dumps(payload)]
        with redirect_stdout(stdout):
            code = cli_main(argv)
        self.assertEqual(code, 0)
        envelope = json.loads(stdout.getvalue())
        self.assertEqual(envelope["result"]["matched_ids"], ["C-true"])
        self.assertFalse(envelope["replayed"])


if __name__ == "__main__":
    unittest.main()
