"""Calibration-spectrum retest: pure rules and exact decision-tree synthesis.

The tail-shaft test bench has eight spectral lines.  A calibration card stores
the measured power of every line in *fine grids* (noise floor zero) together with
the on/off lamp pattern of each bench probe point and the number of times the
operating condition appeared in the last hundred runs.

Meter blocks round independently with 四舍五入 (round half up).  A frame is a
group of displayed line readings plus the displayed total and the meter scale
(fine grids represented by one displayed grid).

Everything in this module is deterministic and side-effect free so the same
cards, scale and frame always yield the same judgment quickly.
"""
from __future__ import annotations

from typing import Any

LINE_COUNT = 8
MAX_CARDS = 8
MAX_POINTS = 12
MAX_FREQUENCY = 100
MAX_READING = 10**12
DEFAULT_SCALE = 1
DEFAULT_LIMIT = MAX_POINTS

LAMP_WORDS = {
    "1": 1, "true": 1, "on": 1, "lit": 1, "亮": 1, "亮灯": 1, "灯亮": 1,
    "0": 0, "false": 0, "off": 0, "unlit": 0, "灭": 0, "灭灯": 0, "灯灭": 0,
}


class CalibrationInput(ValueError):
    """The calibration request is structurally invalid (maps to HTTP 422)."""


# ---------------------------------------------------------------------------
# Numeric helpers
# ---------------------------------------------------------------------------

def is_plain_int(value: Any) -> bool:
    return type(value) is int  # bool is a subclass of int but must not be accepted


def normalize_scale(value: Any) -> int:
    if value is None:
        return DEFAULT_SCALE
    if isinstance(value, bool) or not is_plain_int(value):
        raise CalibrationInput("scale must be a positive integer (fine grids per displayed grid)")
    if not 1 <= value <= MAX_READING:
        raise CalibrationInput(f"scale must be between 1 and {MAX_READING}")
    return value


def normalize_lamp(value: Any, label: str = "lamp") -> int:
    if isinstance(value, bool):
        return int(value)
    if is_plain_int(value) and value in (0, 1):
        return value
    if isinstance(value, str):
        token = value.strip().casefold()
        if token in LAMP_WORDS:
            return LAMP_WORDS[token]
    raise CalibrationInput(f"{label} must be 0 (off/灭) or 1 (on/亮)")


def round_half_up_div(numerator: int, denominator: int) -> int:
    """Round the non-negative rational ``numerator / denominator`` half up."""
    if numerator < 0 or denominator <= 0:
        raise CalibrationInput("rounding inputs must be non-negative with a positive scale")
    return (2 * numerator + denominator) // (2 * denominator)


def meter_reading(power_fine: int, scale: int) -> int:
    """What one independently rounding meter block displays for a fine power."""
    return round_half_up_div(power_fine, scale)


# ---------------------------------------------------------------------------
# Request normalization
# ---------------------------------------------------------------------------

def parse_frame(lines: Any, total: Any, scale: Any = None) -> dict:
    scale = normalize_scale(scale)
    if not isinstance(lines, list) or len(lines) != LINE_COUNT:
        raise CalibrationInput(f"lines must contain exactly {LINE_COUNT} integer readings")
    clean_lines = []
    for index, value in enumerate(lines):
        if not is_plain_int(value) or not 0 <= value <= MAX_READING:
            raise CalibrationInput(f"lines[{index}] must be a non-negative integer")
        clean_lines.append(value)
    if not is_plain_int(total) or not 0 <= total <= MAX_READING:
        raise CalibrationInput("total must be a non-negative integer reading")
    return {"lines": clean_lines, "total": total, "scale": scale}


def frame_from_request(data: dict) -> dict:
    """Extract a frozen frame from an action request.

    Accepts ``{scale, lines, total}`` at top level or a nested ``frame`` object,
    and an explicit top-level ``scale`` always wins over the frame's own scale.
    """
    nested = data.get("frame")
    if nested is not None:
        if not isinstance(nested, dict):
            raise CalibrationInput("frame must be an object")
        frame = parse_frame(
            nested.get("lines", data.get("lines")),
            nested.get("total", data.get("total")),
            nested.get("scale", data.get("scale")),
        )
    else:
        frame = parse_frame(data.get("lines"), data.get("total"), data.get("scale"))
    if data.get("scale") is not None:
        frame["scale"] = normalize_scale(data["scale"])
    return frame


def _point_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CalibrationInput(f"{label} must be a non-empty point identifier")
    clean = value.strip()
    if len(clean) > 64:
        raise CalibrationInput(f"{label} is at most 64 characters")
    return clean


def _lamp_map(raw_card: dict, canonical_points: list[str] | None) -> dict:
    lamps = raw_card.get("lamps", raw_card.get("lights", raw_card.get("patterns")))
    if lamps is None:
        raise CalibrationInput("card lamps must be provided as a point->state object or list")
    if isinstance(lamps, dict):
        result = {}
        for key, value in lamps.items():
            point = _point_id(key, "lamp point")
            result[point] = normalize_lamp(value, f"lamp {point}")
        return result
    if isinstance(lamps, list):
        if canonical_points is None:
            raise CalibrationInput("list-form lamps require an explicit ordered points list")
        if len(lamps) != len(canonical_points):
            raise CalibrationInput("lamp list length must match the number of points")
        return {point: normalize_lamp(value, f"lamp {point}")
                for point, value in zip(canonical_points, lamps, strict=True)}
    raise CalibrationInput("card lamps must be an object or a list")


def normalize_cards(raw_cards: Any, points: Any = None) -> tuple[list[dict], list[str]]:
    """Validate cards and return ``(cards, canonical_points)``.

    Each returned card is ``{id, powers[8], lamps: {point: 0|1}, frequency}``.
    The canonical point order is the explicit ``points`` list when given,
    otherwise first-seen order across the card lamp maps.
    """
    if not isinstance(raw_cards, list) or not 1 <= len(raw_cards) <= MAX_CARDS:
        raise CalibrationInput(f"cards must contain 1–{MAX_CARDS} calibration cards")

    explicit_points = None
    if points is not None:
        if not isinstance(points, list) or not 1 <= len(points) <= MAX_POINTS:
            raise CalibrationInput(f"points must contain 1–{MAX_POINTS} identifiers")
        explicit_points = [_point_id(p, "point") for p in points]
        if len(set(explicit_points)) != len(explicit_points):
            raise CalibrationInput("point identifiers must be unique")

    parsed = []
    derived_order: list[str] = []
    seen_points: set[str] = set()
    for position, raw in enumerate(raw_cards):
        if not isinstance(raw, dict):
            raise CalibrationInput(f"cards[{position}] must be an object")
        card_id = _point_id(raw.get("id", raw.get("card_id")), f"cards[{position}].id")
        powers = raw.get("powers", raw.get("power", raw.get("spectrum")))
        if not isinstance(powers, list) or len(powers) != LINE_COUNT:
            raise CalibrationInput(f"card {card_id} powers must contain exactly {LINE_COUNT} values")
        clean_powers = []
        for index, value in enumerate(powers):
            if not is_plain_int(value) or not 0 <= value <= MAX_READING:
                raise CalibrationInput(f"card {card_id} powers[{index}] must be a non-negative integer")
            clean_powers.append(value)
        lamps = _lamp_map(raw, explicit_points)
        for point in lamps:
            if point not in seen_points:
                seen_points.add(point)
                derived_order.append(point)
        frequency = raw.get("frequency", raw.get("count", raw.get("weight", raw.get("appearances", 0))))
        if isinstance(frequency, bool) or not is_plain_int(frequency) or not 0 <= frequency <= MAX_FREQUENCY:
            raise CalibrationInput(f"card {card_id} frequency must be an integer between 0 and {MAX_FREQUENCY}")
        parsed.append({"id": card_id, "powers": clean_powers, "lamps": lamps,
                       "frequency": frequency, "_position": position})

    ids = [card["id"] for card in parsed]
    if len(set(ids)) != len(ids):
        raise CalibrationInput("card identifiers must be unique")

    canonical = explicit_points if explicit_points is not None else derived_order
    if len(canonical) > MAX_POINTS:
        raise CalibrationInput(f"at most {MAX_POINTS} measurement points are supported")
    for card in parsed:
        missing = [point for point in canonical if point not in card["lamps"]]
        if missing:
            raise CalibrationInput(f"card {card['id']} lacks lamp states for points: {', '.join(missing)}")
        card.pop("_position", None)
    return parsed, canonical


# ---------------------------------------------------------------------------
# Card/frame matching under independent block rounding
# ---------------------------------------------------------------------------

def project_card(card: dict, scale: int) -> tuple[list[int], int]:
    lines = [meter_reading(power, scale) for power in card["powers"]]
    total = meter_reading(sum(card["powers"]), scale)
    return lines, total


def match_cards(frame: dict, cards: list[dict]) -> list[dict]:
    """Return every card whose independently rounded readings equal the frame."""
    scale = frame["scale"]
    matches = []
    for card in cards:
        lines, total = project_card(card, scale)
        if lines == frame["lines"] and total == frame["total"]:
            matches.append({
                **card,
                "projected_lines": lines,
                "projected_total": total,
            })
    return matches


def diagnose_frame(frame: dict, cards: list[dict]) -> dict:
    """Reconcile the raw meter reading with the calibration cards.

    ``raw_energy_anomaly`` is the naive line-sum versus total check of the old
    diagnosis.  Once a calibration card explains the group through independent
    rounding the service clears the energy anomaly for the retestable frame.
    """
    matches = match_cards(frame, cards)
    line_sum = sum(frame["lines"])
    gap = frame["total"] - line_sum
    raw_anomaly = gap != 0
    if not matches:
        verdict = "readings_mismatch"
        energy_anomaly = raw_anomaly
    elif raw_anomaly:
        verdict = "rounding_explained"
        energy_anomaly = False
    else:
        verdict = "normal"
        energy_anomaly = False
    return {
        "scale": frame["scale"],
        "lines": frame["lines"],
        "total": frame["total"],
        "line_sum": line_sum,
        "total_gap": gap,
        "raw_energy_anomaly": raw_anomaly,
        "energy_anomaly": energy_anomaly,
        "verdict": verdict,
        "matched_count": len(matches),
        "matched_ids": [card["id"] for card in matches],
        "matched_cards": matches,
    }


# ---------------------------------------------------------------------------
# Exact binary decision-tree synthesis over the lamp points
# ---------------------------------------------------------------------------

def _mask_members(mask: int, count: int) -> list[int]:
    return [index for index in range(count) if mask & (1 << index)]


def tree_depths(tree: dict) -> dict[str, int]:
    """Absolute wiring depth (number of connected points) for every leaf card."""
    depths: dict[str, int] = {}

    def walk(node: dict, depth: int) -> None:
        if node["type"] == "leaf":
            depths[node["card"]] = depth
            return
        walk(node["off"], depth + 1)
        walk(node["on"], depth + 1)

    walk(tree, 0)
    return depths


def build_routes(tree: dict, points: list[str]) -> list[dict]:
    """One ordered route per card: the points to connect and expected lamp."""
    routes: list[dict] = []

    def walk(node: dict, steps: list[dict]) -> None:
        if node["type"] == "leaf":
            routes.append({"card": node["card"], "route": list(steps)})
            return
        point = node["point"]
        walk(node["off"], steps + [{"step": len(steps) + 1, "point": point, "lamp": 0, "lamp_label": "灭"}])
        walk(node["on"], steps + [{"step": len(steps) + 1, "point": point, "lamp": 1, "lamp_label": "亮"}])

    walk(tree, [])
    routes.sort(key=lambda row: row["card"])
    return routes


def build_nodes(tree: dict) -> list[dict]:
    """Flat, id-addressed retest sheet: at each node the next point per lamp."""
    nodes: list[dict] = []

    def walk(node: dict, node_id: str, parent: str | None, branch_lamp: int | None, depth: int) -> str:
        if node["type"] == "leaf":
            nodes.append({"id": node_id, "kind": "leaf", "card": node["card"],
                          "parent": parent, "branch_lamp": branch_lamp, "depth": depth})
            return node_id
        off_id = f"{node_id}.off"
        on_id = f"{node_id}.on"
        nodes.append({"id": node_id, "kind": "query", "point": node["point"],
                      "step": depth + 1, "parent": parent, "branch_lamp": branch_lamp,
                      "next_off": off_id, "next_on": on_id})
        walk(node["off"], off_id, node_id, 0, depth + 1)
        walk(node["on"], on_id, node_id, 1, depth + 1)
        return node_id

    walk(tree, "root", None, None, 0)
    return nodes


def render_instructions(tree: dict) -> list[str]:
    """Operator-facing Chinese lines: which point to connect and where each lamp leads."""
    lines: list[str] = []

    def target_text(node: dict) -> str:
        if node["type"] == "leaf":
            return f"直接认出标定卡 {node['card']}"
        return f"下一次接测点 {node['point']}"

    def walk(node: dict, depth: int) -> None:
        if node["type"] == "leaf":
            return
        lines.append(
            f"第 {depth + 1} 次接线：接测点 {node['point']}；"
            f"见到亮（1）则{target_text(node['on'])}；"
            f"见到灭（0）则{target_text(node['off'])}。")
        walk(node["off"], depth + 1)
        walk(node["on"], depth + 1)

    walk(tree, 0)
    return lines


def _pareto_frontier(entries: dict[tuple[int, int], dict]) -> list[dict]:
    """Keep pairs ``(weighted_cost, max_depth)`` not dominated in both."""
    rows = list(entries.values())
    survivors = []
    for candidate in rows:
        dominated = False
        for other in rows:
            if other is candidate:
                continue
            if (other["c"] <= candidate["c"] and other["h"] <= candidate["h"]
                    and (other["c"] < candidate["c"] or other["h"] < candidate["h"])):
                dominated = True
                break
        if not dominated:
            survivors.append(candidate)
    survivors.sort(key=lambda row: (row["h"], row["c"]))
    return survivors


def synthesize_frontier(cards: list[dict], points: list[str]) -> list[dict]:
    """Enumerate the nondominated decision trees for the matched cards.

    A DP over card subsets keeps, for each subset, the Pareto frontier of
    ``(relative weighted wiring cost, relative worst depth)`` with a concrete
    tree.  With at most eight cards and twelve points the search is tiny and
    exact; no heuristic or random choice is involved.
    """
    count = len(cards)
    bits = [[card["lamps"][point] for point in points] for card in cards]
    weights = [card["frequency"] for card in cards]
    dp: dict[int, dict[tuple[int, int], dict]] = {}

    def solve(mask: int) -> dict[tuple[int, int], dict]:
        cached = dp.get(mask)
        if cached is not None:
            return cached
        members = _mask_members(mask, count)
        if len(members) == 1:
            card_id = cards[members[0]]["id"]
            leaf = {"type": "leaf", "card": card_id}
            dp[mask] = {(0, 0): {"c": 0, "h": 0, "tree": leaf}}
            return dp[mask]

        subset_weight = sum(weights[index] for index in members)
        candidates: dict[tuple[int, int], dict] = {}
        for point_index, point in enumerate(points):
            zero_mask = 0
            one_mask = 0
            for index in members:
                if bits[index][point_index] == 0:
                    zero_mask |= 1 << index
                else:
                    one_mask |= 1 << index
            if zero_mask == 0 or one_mask == 0:
                continue  # This point does not split the current subset.
            for left in solve(zero_mask).values():
                for right in solve(one_mask).values():
                    cost = subset_weight + left["c"] + right["c"]
                    height = 1 + max(left["h"], right["h"])
                    tree = {"type": "query", "point": point,
                            "off": left["tree"], "on": right["tree"]}
                    key = (cost, height)
                    candidates.setdefault(key, {"c": cost, "h": height, "tree": tree})
        dp[mask] = {(row["c"], row["h"]): row for row in _pareto_frontier(candidates)}
        return dp[mask]

    full_mask = (1 << count) - 1
    return [{"w": row["c"], "h": row["h"], "tree": row["tree"]}
            for row in solve(full_mask).values()]


def goal_status(actual: int, target: int | None) -> dict | None:
    if target is None:
        return None
    return {"target": target, "actual": actual,
            "achieved": actual < target, "within_target": actual <= target,
            "gap": actual - target}


def select_plan(frontier: list[dict], target_total: int | None,
                target_max_depth: int | None) -> tuple[dict, str]:
    """Pick the sheet the service issues.

    If a frontier plan strictly beats both reported targets it is chosen,
    preferring the smallest weighted total then slowest trip.  Otherwise the
    two goals conflict and the service arbitrates: the shipyard is paid per
    actual wiring and card frequencies weight the rerun cost, so the weighted
    total is minimized first, with the slowest trip as the deterministic
    tie-break.  The hard per-trip limit has already been applied by the caller.
    Every returned plan is on the Pareto frontier, so no alternative can improve
    one party without worsening the other (the mandated swap rule).
    """
    def meets_both(row: dict) -> bool:
        total_goal = goal_status(row["w"], target_total)
        depth_goal = goal_status(row["h"], target_max_depth)
        total_ok = total_goal is None or total_goal["achieved"]
        depth_ok = depth_goal is None or depth_goal["achieved"]
        return total_ok and depth_ok

    meeting = [row for row in frontier if meets_both(row)]
    if meeting:
        chosen = min(meeting, key=lambda row: (row["w"], row["h"]))
        return chosen, "both_targets_achieved"
    chosen = min(frontier, key=lambda row: (row["w"], row["h"]))
    return chosen, "targets_conflict_service_arbitration"


def swap_recommendation(held: dict, alternatives: list[dict]) -> dict | None:
    """Apply the explicit Pareto-swap rule to a held plan's metrics.

    A candidate mandates a swap when it is strictly better in at least one
    metric and no worse in the other.  Among mandatory swaps the one with the
    best lexicographic ``(total_wirings, max_wirings)`` is returned.
    """
    best = None
    for candidate in alternatives:
        better_total = candidate["total_wirings"] < held["total_wirings"]
        better_depth = candidate["max_wirings"] < held["max_wirings"]
        worse_total = candidate["total_wirings"] > held["total_wirings"]
        worse_depth = candidate["max_wirings"] > held["max_wirings"]
        if (better_total or better_depth) and not (worse_total or worse_depth):
            if best is None or (candidate["total_wirings"], candidate["max_wirings"]) < \
                    (best["total_wirings"], best["max_wirings"]):
                best = candidate
    return best


def make_plan_envelope(cards: list[dict], points: list[str], chosen: dict,
                       frontier: list[dict], rationale: str,
                       target_total: int | None, target_max_depth: int | None,
                       limit: int) -> dict:
    tree = chosen["tree"]
    depths = tree_depths(tree)
    routes = build_routes(tree, points)
    nodes = build_nodes(tree)
    frontier_summary = []
    for row in sorted(frontier, key=lambda item: (item["w"], item["h"])):
        frontier_summary.append({
            "total_wirings": row["w"],
            "max_wirings": row["h"],
            "depths": tree_depths(row["tree"]),
            "chosen": row is chosen,
        })
    return {
        "tree": tree,
        "nodes": nodes,
        "instructions": render_instructions(tree),
        "routes": routes,
        "depths": depths,
        "total_wirings": chosen["w"],
        "max_wirings": chosen["h"],
        "hard_limit": limit,
        "selection": {
            "policy": "pareto_frontier_then_targets",
            "rationale": rationale,
            "swap_rule": "chosen plan is nondominated; a dominating alternative would replace it",
            "target_total": goal_status(chosen["w"], target_total),
            "target_max_depth": goal_status(chosen["h"], target_max_depth),
        },
        "pareto_frontier": frontier_summary,
    }


def direct_plan_envelope(card: dict) -> dict:
    """A single matching card is recognized immediately with no wiring."""
    tree = {"type": "leaf", "card": card["id"]}
    return {
        "tree": tree,
        "nodes": build_nodes(tree),
        "instructions": [f"只有一张标定卡 {card['id']} 与读数相符，无需接线，直接认卡。"],
        "routes": [{"card": card["id"], "route": []}],
        "depths": {card["id"]: 0},
        "total_wirings": 0,
        "max_wirings": 0,
        "hard_limit": None,
        "selection": {"policy": "single_match_direct_recognition", "rationale": "only_one_matching_card",
                     "swap_rule": "no wiring required",
                     "target_total": None, "target_max_depth": None},
        "pareto_frontier": [{"total_wirings": 0, "max_wirings": 0,
                             "depths": {card["id"]: 0}, "chosen": True}],
    }


def evaluate_opening(frame: dict, cards: list[dict], points: list[str],
                     limit: int, target_total: int | None = None,
                     target_max_depth: int | None = None) -> dict:
    """Pure opening decision used by both the preview and the create action.

    Returns ``outcome`` one of ``mismatch`` / ``direct`` / ``unworkable`` /
    ``issued`` with the diagnosis and a ready-to-store plan envelope.
    """
    diagnosis = diagnose_frame(frame, cards)
    matches = diagnosis["matched_cards"]
    base = {"frame": frame, "points": points, "cards": cards, "diagnosis": diagnosis,
            "limit_wirings": limit,
            "targets": {"total": target_total, "max_depth": target_max_depth}}
    if not matches:
        return {**base, "outcome": "mismatch", "plan": None,
                "reason": "no_card_matches_the_frame"}
    if len(matches) == 1:
        return {**base, "outcome": "direct", "matched_cards": matches,
                "identified_card": matches[0]["id"],
                "plan": direct_plan_envelope(matches[0])}

    frontier = synthesize_frontier(matches, points)
    if not frontier:
        return {**base, "outcome": "unworkable", "matched_cards": matches, "plan": None,
                "reason": "cards_are_not_distinguishable_by_the_points", "min_max_depth": None}
    min_depth = min(row["h"] for row in frontier)
    feasible = [row for row in frontier if row["h"] <= limit]
    if not feasible:
        return {**base, "outcome": "unworkable", "matched_cards": matches, "plan": None,
                "reason": "wiring_limit_too_small", "min_max_depth": min_depth}
    chosen, rationale = select_plan(feasible, target_total, target_max_depth)
    plan = make_plan_envelope(matches, points, chosen, feasible, rationale,
                              target_total, target_max_depth, limit)
    return {**base, "outcome": "issued", "matched_cards": matches,
            "identified_card": None, "plan": plan, "min_max_depth": min_depth}
