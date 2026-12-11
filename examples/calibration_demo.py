#!/usr/bin/env python3
"""Standalone walkthrough of the tail-shaft calibration retest feature.

Run from the repository root:

    python3 examples/calibration_demo.py

It uses a temporary SQLite database and the same Application/action surface as
the CLI and HTTP service, prints the headline numbers from the operating brief,
and fails with a non-zero status if any invariant does not hold.
"""
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from service.application import Application  # noqa: E402
from service.domain import workflow  # noqa: E402
from service.errors import ServiceError  # noqa: E402

FINE_LINES = [142] + [149] * 7
POINTS = ["pa", "q1", "q2", "q3"]
COMBOS = [(0, 0, 0), (0, 0, 1), (0, 1, 0), (0, 1, 1),
          (1, 0, 0), (1, 0, 1), (1, 1, 0)]


def eight_cards():
    cards = [{"id": "common", "frequency": 65, "powers": list(FINE_LINES),
              "lamps": {"pa": 1, "q1": 1, "q2": 1, "q3": 1}}]
    for i, (a, b, c) in enumerate(COMBOS, 1):
        cards.append({"id": f"rare{i}", "frequency": 5, "powers": list(FINE_LINES),
                      "lamps": {"pa": 0, "q1": a, "q2": b, "q3": c}})
    return cards


def opening_cards():
    return [
        {"id": "C-true", "frequency": 100, "powers": list(FINE_LINES), "lamps": {"probe": 1}},
        {"id": "C-d1", "frequency": 0, "powers": [140] + [149] * 7, "lamps": {"probe": 0}},
        {"id": "C-d2", "frequency": 0, "powers": [149] * 8, "lamps": {"probe": 0}},
        {"id": "C-d3", "frequency": 0, "powers": [142] + [148] * 7, "lamps": {"probe": 0}},
    ]


def main():
    directory = tempfile.TemporaryDirectory()
    db = Path(directory.name) / "calibration-demo.sqlite3"
    app = Application(db, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
    call = lambda action, data: app.dispatch(action, data)[0]  # noqa: E731
    failures = []

    def check(label, condition, detail=""):
        print(f"[{'OK' if condition else 'FAIL'}] {label} {detail}")
        if not condition:
            failures.append(label)

    # 1. Opening anecdote: fine and coarse scales both recognize the true card.
    fine = call("calibration-match",
                {"scale": 1, "lines": FINE_LINES, "total": 1185,
                 "points": ["probe"], "cards": opening_cards()})
    check("细表只认出 C-true", fine["matched_ids"] == ["C-true"], str(fine["matched_ids"]))
    coarse = call("calibration-match",
                  {"scale": 100, "lines": [1] * 8, "total": 12,
                   "points": ["probe"], "cards": opening_cards()})
    check("粗表两档同一真卡被认出且异常清除",
          "C-true" in coarse["matched_ids"] and coarse["energy_anomaly"] is False,
          f"matches={coarse['matched_ids']} verdict={coarse['verdict']}")

    # 2. Coarse total 13 matches nothing.
    try:
        call("create-calibration-retest-order",
             {"order_id": "rt-bad13", "scale": 100, "lines": [1] * 8, "total": 13,
              "points": ["probe"], "cards": opening_cards(), "max_wirings": 4})
        check("粗表总数13开单被拒", False)
    except ServiceError as exc:
        check("粗表总数13报读数不合", exc.code == "readings_mismatch" and exc.status == 422,
              exc.code)

    # 3. Eight matching cards: optimized sheet and the two predicted numbers.
    order = call("create-calibration-retest-order",
                 {"order_id": "rt-example", "scale": 100, "lines": [1] * 8, "total": 12,
                  "points": POINTS, "cards": eight_cards(), "max_wirings": 4,
                  "target_total": 200, "target_max_depth": 3})
    plan = order["plan"]
    check("八卡相符开出复测单", order["outcome"] == "issued" and order["matched_count"] == 8)
    check("预计总接线 200、最慢一趟 4",
          plan["total_wirings"] == 200 and plan["max_wirings"] == 4,
          f"W={plan['total_wirings']} D={plan['max_wirings']}")
    check("常见卡第1步pa亮即认", plan["depths"]["common"] == 1)
    check("帕累托前沿含 (200,4)/(300,3)",
          {(f["total_wirings"], f["max_wirings"]) for f in plan["pareto_frontier"]}
          == {(200, 4), (300, 3)})
    print("  复测单首条说明：", plan["instructions"][0])

    # 4. Walk the rare7 route (pa 灭 -> q1 亮 -> q2 亮), retry, and recover.
    for rid, step, point, lamp in [("d-r7-1", 1, "pa", 0),
                                  ("d-r7-2", 2, "q1", 1),
                                  ("d-r7-3", 3, "q2", 1)]:
        ack = call("report-calibration-lamp",
                   {"order_id": "rt-example", "report_id": rid, "step": step,
                    "point": point, "lamp": lamp})
        check(f"报灯 {point}={lamp} 接受", ack["accepted"] is True)
    retry = call("report-calibration-lamp",
                 {"order_id": "rt-example", "report_id": "d-r7-3", "step": 3,
                  "point": "q2", "lamp": 1})
    check("原报灯号重试不重复登记", retry["report_replayed"] is True)
    recovered = Application(db, workflow.configure, workflow.ACTIONS,
                            workflow.REPLAY_ACTIONS)
    view = recovered.dispatch("get-calibration-retest-order",
                             {"order_id": "rt-example"})[0]
    check("重启后查到认定卡 rare7 与 3 条灯色",
          view["status"] == "completed" and view["identified_card"] == "rare7"
          and view["reported_count"] == 3,
          f"{view['status']}/{view['identified_card']}")

    directory.cleanup()
    if failures:
        print(f"\nDEMO FAILED: {len(failures)} check(s): {failures}")
        return 1
    print("\nCALIBRATION DEMO OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
