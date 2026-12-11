"""Durable calibration-retest orders, lamp reports and the action surface.

Every order freezes its chosen frame, the supplied calibration cards, the
matching result and the synthesized decision sheet.  Newer diagnosis frames
never mutate an open order.  Lamp reports are serialized by the service's
``BEGIN IMMEDIATE`` transactions and deduplicated by the caller's report id, so
concurrent opposite reports for one step admit exactly one winner and retries
register the wiring only once.  All state lives in SQLite and survives restart.
"""
from __future__ import annotations

import json
import secrets

from ..codec import encode
from ..errors import ServiceError
from .calibration_core import (
    DEFAULT_LIMIT,
    CalibrationInput,
    diagnose_frame,
    evaluate_opening,
    frame_from_request,
    is_plain_int,
    normalize_cards,
    normalize_lamp,
)

ORDER_ID_MAX = 128


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS cal_card_catalog(
        card_id TEXT PRIMARY KEY,
        bench_id TEXT NOT NULL DEFAULT 'default',
        body TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS cal_frame(
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        frame_id TEXT NOT NULL UNIQUE,
        scale INTEGER NOT NULL,
        lines TEXT NOT NULL,
        total INTEGER NOT NULL,
        body TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS cal_order(
        order_id TEXT PRIMARY KEY,
        frame_id TEXT,
        outcome TEXT NOT NULL,
        status TEXT NOT NULL,
        identified_card TEXT,
        scale INTEGER NOT NULL,
        frame_json TEXT NOT NULL,
        cards_json TEXT NOT NULL,
        points_json TEXT NOT NULL,
        matched_json TEXT NOT NULL,
        match_json TEXT NOT NULL,
        targets_json TEXT NOT NULL,
        plan_json TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS cal_report(
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id TEXT NOT NULL REFERENCES cal_order(order_id),
        report_key TEXT UNIQUE,
        step INTEGER NOT NULL,
        point TEXT NOT NULL,
        lamp INTEGER NOT NULL CHECK(lamp IN (0,1)),
        response_json TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(order_id, step)
    )''')


# ---------------------------------------------------------------------------
# Input resolution
# ---------------------------------------------------------------------------

def _required_text(data: dict, *keys: str) -> str:
    for key in keys:
        value = data.get(key)
        if value is not None and str(value).strip():
            text = str(value).strip()
            if len(text) > ORDER_ID_MAX:
                raise CalibrationInput(f"{key} is at most {ORDER_ID_MAX} characters")
            return text
    raise CalibrationInput(f"one of {', '.join(keys)} is required")


def _optional_int(data: dict, keys: tuple[str, ...], label: str, minimum: int = 0):
    for key in keys:
        if key in data and data[key] is not None:
            value = data[key]
            if isinstance(value, bool) or not is_plain_int(value) or value < minimum:
                raise CalibrationInput(f"{label} must be an integer >= {minimum}")
            return value
    return None


def _limit(data: dict) -> int:
    value = data.get("max_wirings", data.get("limit_wirings",
                  data.get("max_connections", data.get("limit"))))
    if value is None:
        return DEFAULT_LIMIT
    if isinstance(value, bool) or not is_plain_int(value) or not 1 <= value <= 100:
        raise CalibrationInput("max_wirings must be an integer between 1 and 100")
    return value


def _new_order_id(data: dict) -> str:
    supplied = data.get("order_id") or data.get("order_no")
    if supplied is None or (isinstance(supplied, str) and not supplied.strip()):
        return "rt-" + secrets.token_hex(8)
    if not isinstance(supplied, str) or len(supplied.strip()) > ORDER_ID_MAX:
        raise CalibrationInput("order_id must be a non-empty string of at most 128 characters")
    return supplied.strip()


def _resolve(db, data: dict):
    if data.get("frame_id") and "frame" not in data and "lines" not in data:
        row = db.execute("SELECT body FROM cal_frame WHERE frame_id=?",
                         (str(data["frame_id"]).strip(),)).fetchone()
        if row is None:
            raise ServiceError(404, "frame_missing",
                               f"Frame {data['frame_id']} was not received in the diagnosis feed")
        frame = json.loads(row["body"])
        if data.get("scale") is not None:
            from .calibration_core import normalize_scale
            frame["scale"] = normalize_scale(data["scale"])
    else:
        frame = frame_from_request(data)
    if data.get("cards") is not None:
        raw_cards = data["cards"]
    elif data.get("card_ids") is not None:
        ids = data["card_ids"]
        if not isinstance(ids, list) or not ids or not all(isinstance(x, str) for x in ids):
            raise CalibrationInput("card_ids must be a non-empty list of card identifiers")
        placeholders = ",".join("?" for _ in ids)
        rows = {row["card_id"]: row for row in db.execute(
            f"SELECT card_id, body FROM cal_card_catalog WHERE card_id IN ({placeholders})", ids)}
        missing = [card_id for card_id in ids if card_id not in rows]
        if missing:
            raise ServiceError(404, "calibration_card_missing",
                               f"Unknown catalog calibration cards: {', '.join(missing)}")
        raw_cards = [json.loads(rows[card_id]["body"]) for card_id in ids]
    else:
        raise CalibrationInput("Provide inline cards or card_ids from the calibration card catalog")
    cards, points = normalize_cards(raw_cards, data.get("points"))
    return frame, cards, points


def _targets(data: dict) -> tuple[int | None, int | None]:
    total = _optional_int(data, ("target_total", "shipyard_target", "total_wiring_target"),
                          "target_total", minimum=0)
    depth = _optional_int(data, ("target_max_depth", "chief_target", "max_depth_target",
                                "target_max_wirings"), "target_max_depth", minimum=1)
    return total, depth


# ---------------------------------------------------------------------------
# Calibration card catalog and frame inbox
# ---------------------------------------------------------------------------

def register_cards(db, data):
    raw_cards = data.get("cards")
    cards, points = normalize_cards(raw_cards, data.get("points"))
    bench_id = str(data.get("bench_id", "default")).strip() or "default"
    for card in cards:
        db.execute('''INSERT INTO cal_card_catalog(card_id, bench_id, body, updated_at)
                      VALUES(?,?,?,CURRENT_TIMESTAMP)
                      ON CONFLICT(card_id) DO UPDATE SET bench_id=excluded.bench_id,
                          body=excluded.body, updated_at=CURRENT_TIMESTAMP''',
                   (card["id"], bench_id, encode(card)))
    return {"registered": [card["id"] for card in cards], "count": len(cards), "points": points,
            "bench_id": bench_id}


def list_cards(db, data):
    bench_id = data.get("bench_id")
    if bench_id:
        rows = db.execute("SELECT card_id, bench_id, body, updated_at FROM cal_card_catalog "
                          "WHERE bench_id=? ORDER BY card_id", (str(bench_id),)).fetchall()
    else:
        rows = db.execute("SELECT card_id, bench_id, body, updated_at FROM cal_card_catalog "
                          "ORDER BY card_id").fetchall()
    return {"cards": [{"card_id": row["card_id"], "bench_id": row["bench_id"],
                       "updated_at": row["updated_at"], **json.loads(row["body"])} for row in rows],
            "count": len(rows)}


def receive_frame(db, data):
    frame = frame_from_request(data)
    supplied = data.get("frame_id") or data.get("id")
    if supplied is None or (isinstance(supplied, str) and not supplied.strip()):
        frame_id = "frm-" + secrets.token_hex(8)
    else:
        frame_id = str(supplied).strip()
        if len(frame_id) > ORDER_ID_MAX:
            raise CalibrationInput("frame_id is at most 128 characters")
    body = encode(frame)
    existing = db.execute("SELECT body FROM cal_frame WHERE frame_id=?", (frame_id,)).fetchone()
    if existing is not None:
        if existing["body"] != body:
            raise ServiceError(409, "frame_id_conflict",
                               "A frame identifier cannot carry different readings")
        return {"frame_id": frame_id, "reused": True, **frame}
    db.execute("INSERT INTO cal_frame(frame_id, scale, lines, total, body) VALUES(?,?,?,?,?)",
               (frame_id, frame["scale"], encode(frame["lines"]), frame["total"], body))
    return {"frame_id": frame_id, "reused": False, **frame}


def list_frames(db, data):
    limit = _optional_int(data, ("limit",), "limit", minimum=1) or 20
    limit = min(limit, 100)
    rows = db.execute("SELECT frame_id, scale, lines, total, created_at FROM cal_frame "
                      "ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
    return {"frames": [{"frame_id": row["frame_id"], "scale": row["scale"],
                        "lines": json.loads(row["lines"]), "total": row["total"],
                        "received_at": row["created_at"]} for row in rows],
            "count": len(rows)}


def get_frame(db, data):
    frame_id = _required_text(data, "frame_id", "id")
    row = db.execute("SELECT body FROM cal_frame WHERE frame_id=?", (frame_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "frame_missing", f"Frame {frame_id} was not received")
    return {"frame_id": frame_id, **json.loads(row["body"])}


# ---------------------------------------------------------------------------
# Read-only judgments (the twenty-repeat / 60 ms query path)
# ---------------------------------------------------------------------------

def match_action(db, data):
    frame, cards, points = _resolve(db, data)
    diagnosis = diagnose_frame(frame, cards)
    return {"frame": frame, "points": points,
            "matched_ids": diagnosis["matched_ids"], "match_count": diagnosis["matched_count"],
            "matched_cards": diagnosis["matched_cards"],
            "line_sum": diagnosis["line_sum"], "total_gap": diagnosis["total_gap"],
            "raw_energy_anomaly": diagnosis["raw_energy_anomaly"],
            "energy_anomaly": diagnosis["energy_anomaly"], "verdict": diagnosis["verdict"]}


def diagnose_action(db, data):
    frame, cards, points = _resolve(db, data)
    diagnosis = diagnose_frame(frame, cards)
    return {"points": points, "match_count": diagnosis["matched_count"], **diagnosis}


def current_diagnosis(db, data):
    """Diagnose the newest frame in the inbox against the stored card catalog.

    This is the repeated "look at the current diagnosis" query: with the same
    catalog and scale it is deterministic and side-effect free apart from the
    standard audit record.  ``frame_id`` selects an older received frame.
    """
    frame_id = data.get("frame_id") or data.get("id")
    if frame_id:
        row = db.execute("SELECT body FROM cal_frame WHERE frame_id=?",
                         (str(frame_id).strip(),)).fetchone()
        if row is None:
            raise ServiceError(404, "frame_missing", f"Frame {frame_id} was not received")
        frame = json.loads(row["body"])
    else:
        row = db.execute("SELECT body, frame_id FROM cal_frame ORDER BY seq DESC LIMIT 1").fetchone()
        if row is None:
            raise ServiceError(409, "no_calibration_frame",
                               "No calibration frame has been received yet")
        frame = json.loads(row["body"])
        frame_id = row["frame_id"]
    if data.get("scale") is not None:
        from .calibration_core import normalize_scale
        frame["scale"] = normalize_scale(data["scale"])

    if data.get("card_ids") is not None:
        ids = data["card_ids"]
        placeholders = ",".join("?" for _ in ids)
        rows = {row["card_id"]: row for row in db.execute(
            f"SELECT card_id, body FROM cal_card_catalog WHERE card_id IN ({placeholders})", ids)}
        missing = [card_id for card_id in ids if card_id not in rows]
        if missing:
            raise ServiceError(404, "calibration_card_missing",
                               f"Unknown catalog calibration cards: {', '.join(missing)}")
        raw_cards = [json.loads(rows[card_id]["body"]) for card_id in ids]
    else:
        bench_id = data.get("bench_id")
        if bench_id:
            catalog = db.execute("SELECT body FROM cal_card_catalog WHERE bench_id=? ORDER BY card_id",
                                 (str(bench_id),)).fetchall()
        else:
            catalog = db.execute("SELECT body FROM cal_card_catalog ORDER BY card_id").fetchall()
        raw_cards = [json.loads(item["body"]) for item in catalog]
        if not raw_cards:
            raise ServiceError(409, "no_calibration_cards",
                               "No calibration cards are registered; register them first")
    cards, points = normalize_cards(raw_cards, data.get("points"))
    diagnosis = diagnose_frame(frame, cards)
    return {"frame_id": frame_id, "points": points,
            "match_count": diagnosis["matched_count"], **diagnosis}


def preview_action(db, data):
    frame, cards, points = _resolve(db, data)
    limit = _limit(data)
    target_total, target_max_depth = _targets(data)
    opening = evaluate_opening(frame, cards, points, limit, target_total, target_max_depth)
    return {"preview": True, "order_creatable": opening["outcome"] in ("direct", "issued"),
            **opening}


# ---------------------------------------------------------------------------
# Order lifecycle
# ---------------------------------------------------------------------------

def _order_view(db, row) -> dict:
    order_id = row["order_id"]
    frame = json.loads(row["frame_json"])
    cards = json.loads(row["cards_json"])
    matched_ids = json.loads(row["matched_json"])
    match_summaries = json.loads(row["match_json"]) if row["match_json"] else []
    points = json.loads(row["points_json"])
    targets = json.loads(row["targets_json"])
    plan = json.loads(row["plan_json"])

    report_rows = db.execute(
        "SELECT seq, report_key, step, point, lamp, created_at FROM cal_report "
        "WHERE order_id=? ORDER BY seq", (order_id,)).fetchall()
    reports = [{"seq": item["seq"], "report_id": item["report_key"], "step": item["step"],
                "point": item["point"], "lamp": item["lamp"],
                "lamp_label": "亮" if item["lamp"] == 1 else "灭",
                "reported_at": item["created_at"]} for item in report_rows]

    node = plan["tree"]
    path = []
    for item in report_rows:
        if node.get("type") != "query" or node["point"] != item["point"]:
            raise ServiceError(500, "order_state_corrupt",
                               f"Stored reports for order {order_id} do not match its sheet")
        path.append({"step": item["step"], "point": item["point"], "lamp": item["lamp"],
                     "lamp_label": "亮" if item["lamp"] == 1 else "灭"})
        node = node["on"] if item["lamp"] == 1 else node["off"]

    next_point = node["point"] if node.get("type") == "query" else None
    identified_card = row["identified_card"]
    if identified_card is None and node.get("type") == "leaf":
        identified_card = node["card"]

    diagnosis = diagnose_frame(frame, cards)
    return {
        "order_id": order_id,
        "frame_id": row["frame_id"],
        "outcome": row["outcome"],
        "status": row["status"],
        "identified_card": identified_card,
        "frame": frame,
        "points": points,
        "cards": cards,
        "matched_ids": matched_ids,
        "matched_cards": match_summaries or [
            card for card in diagnosis["matched_cards"] if card["id"] in set(matched_ids)],
        "matched_count": len(matched_ids),
        "limit_wirings": None,  # filled by callers from the stored targets envelope
        "targets": targets,
        "plan": plan,
        "reports": reports,
        "path": path,
        "reported_count": len(reports),
        "current_step": len(reports),
        "next_step": len(reports) + 1 if row["status"] == "open" else None,
        "next_point": next_point if row["status"] == "open" else None,
        "diagnosis": {key: diagnosis[key] for key in
                      ("verdict", "energy_anomaly", "raw_energy_anomaly", "line_sum", "total_gap")},
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def create_order(db, data):
    frame, cards, points = _resolve(db, data)
    limit = _limit(data)
    target_total, target_max_depth = _targets(data)
    opening = evaluate_opening(frame, cards, points, limit, target_total, target_max_depth)

    if opening["outcome"] == "mismatch":
        diagnosis = opening["diagnosis"]
        raise ServiceError(
            422, "readings_mismatch",
            f"No calibration card can read the frame at scale {frame['scale']} "
            f"(lines={frame['lines']}, total={frame['total']})",
            details={"outcome": "mismatch", "frame": frame, "points": points,
                     "matched_ids": [], "verdict": diagnosis["verdict"],
                     "energy_anomaly": diagnosis["energy_anomaly"]})

    if opening["outcome"] == "unworkable":
        raise ServiceError(
            422, "retest_unworkable",
            f"The {opening['diagnosis']['matched_count']} matching cards cannot be "
            f"distinguished within {limit} wiring(s)",
            details={"outcome": "unworkable", "reason": opening["reason"],
                     "min_max_depth": opening["min_max_depth"], "limit_wirings": limit,
                     "points": points,
                     "matched_ids": opening["diagnosis"]["matched_ids"]})

    order_id = _new_order_id(data)
    if db.execute("SELECT 1 FROM cal_order WHERE order_id=?", (order_id,)).fetchone():
        raise ServiceError(409, "order_exists", f"Retest order {order_id} already exists")

    outcome = opening["outcome"]  # direct | issued
    status = "completed" if outcome == "direct" else "open"
    identified = opening.get("identified_card")
    match_summaries = opening["diagnosis"]["matched_cards"]
    db.execute(
        '''INSERT INTO cal_order(order_id, frame_id, outcome, status, identified_card, scale,
               frame_json, cards_json, points_json, matched_json, match_json,
               targets_json, plan_json)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (order_id, data.get("frame_id") if isinstance(data.get("frame_id"), str) else None,
         outcome, status, identified, frame["scale"], encode(frame), encode(cards),
         encode(points), encode(opening["diagnosis"]["matched_ids"]), encode(match_summaries),
         encode({"total": target_total, "max_depth": target_max_depth, "limit_wirings": limit}),
         encode(opening["plan"])))
    row = db.execute("SELECT * FROM cal_order WHERE order_id=?", (order_id,)).fetchone()
    view = _order_view(db, row)
    view["limit_wirings"] = limit
    return view


def get_order(db, data):
    order_id = _required_text(data, "order_id", "order_no")
    row = db.execute("SELECT * FROM cal_order WHERE order_id=?", (order_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "order_not_found", f"Retest order {order_id} does not exist")
    view = _order_view(db, row)
    view["limit_wirings"] = json.loads(row["targets_json"]).get("limit_wirings")
    return view


def list_orders(db, data):
    limit = _optional_int(data, ("limit",), "limit", minimum=1) or 50
    limit = min(limit, 200)
    status = data.get("status")
    if status is not None and status not in ("open", "completed"):
        raise CalibrationInput("status must be 'open' or 'completed'")
    if status:
        rows = db.execute("SELECT * FROM cal_order WHERE status=? ORDER BY created_at DESC, "
                          "order_id DESC LIMIT ?", (status, limit)).fetchall()
    else:
        rows = db.execute("SELECT * FROM cal_order ORDER BY created_at DESC, order_id DESC LIMIT ?",
                          (limit,)).fetchall()
    orders = []
    for row in rows:
        view = _order_view(db, row)
        view["limit_wirings"] = json.loads(row["targets_json"]).get("limit_wirings")
        orders.append({key: view[key] for key in (
            "order_id", "outcome", "status", "identified_card", "matched_count",
            "next_point", "next_step", "reported_count", "created_at", "updated_at")})
    return {"orders": orders, "count": len(orders)}


# ---------------------------------------------------------------------------
# Lamp reports with first-wins concurrency and report-id idempotency
# ---------------------------------------------------------------------------

def report_lamp(db, data):
    order_id = _required_text(data, "order_id", "order_no")
    row = db.execute("SELECT * FROM cal_order WHERE order_id=?", (order_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "order_not_found", f"Retest order {order_id} does not exist")

    point = str(data.get("point", data.get("point_id", ""))).strip()
    if not point:
        raise CalibrationInput("point is required: the measurement point just connected")
    lamp_value = data.get("lamp", data.get("light", data.get("state", data.get("lamp_state"))))
    if lamp_value is None:
        raise CalibrationInput("lamp is required: 0/灭 or 1/亮")
    lamp = normalize_lamp(lamp_value, "lamp")

    report_key = None
    for key in ("report_id", "lamp_report_id", "report_key", "lamp_no", "灯号"):
        if data.get(key) is not None:
            report_key = str(data[key]).strip() or None
            break
    client_step = data.get("step", data.get("step_no"))
    if client_step is not None and (isinstance(client_step, bool)
                                    or not is_plain_int(client_step) or client_step < 1):
        raise CalibrationInput("step must be a positive integer")

    # Retry with the original lamp report number: return the original ack and
    # never register another wiring.
    if report_key is not None:
        prior = db.execute("SELECT * FROM cal_report WHERE report_key=?", (report_key,)).fetchone()
        if prior is not None:
            if (prior["order_id"] != order_id or prior["point"] != point
                    or prior["lamp"] != lamp
                    or (client_step is not None and client_step != prior["step"])):
                raise ServiceError(409, "report_key_conflict",
                                   "The original lamp report id was reused with different content")
            ack = json.loads(prior["response_json"])
            ack["report_replayed"] = True
            return ack

    report_rows = db.execute("SELECT * FROM cal_report WHERE order_id=? ORDER BY seq",
                             (order_id,)).fetchall()
    node = json.loads(row["plan_json"])["tree"]
    for item in report_rows:
        if node.get("type") != "query" or node["point"] != item["point"]:
            raise ServiceError(500, "order_state_corrupt",
                               f"Stored reports for order {order_id} do not match its sheet")
        node = node["on"] if item["lamp"] == 1 else node["off"]

    expected_step = len(report_rows) + 1
    if client_step is not None and client_step != expected_step:
        raise ServiceError(
            409, "step_mismatch",
            f"Order {order_id} is at step {expected_step}; the report claims step {client_step}",
            details={"order_id": order_id, "expected_step": expected_step,
                     "reported_step": client_step})

    if node.get("type") == "leaf":
        raise ServiceError(409, "order_completed",
                           f"Order {order_id} already identified card {row['identified_card']}",
                           details={"order_id": order_id, "identified_card": row["identified_card"]})

    expected_point = node["point"]
    if point != expected_point:
        # Under the serialized write transaction this is also the loser of two
        # concurrent reports for the same step: the winner already advanced.
        raise ServiceError(
            409, "wrong_point",
            f"Step {expected_step} of order {order_id} expects point {expected_point!r}; "
            f"the report names {point!r}",
            details={"order_id": order_id, "expected_step": expected_step,
                     "expected_point": expected_point, "received_point": point,
                     "reported_lamp": lamp})

    next_node = node["on"] if lamp == 1 else node["off"]
    completed = next_node["type"] == "leaf"
    identified = next_node["card"] if completed else None

    cursor = db.execute(
        "INSERT INTO cal_report(order_id, report_key, step, point, lamp, response_json) "
        "VALUES(?,?,?,?,?,?)",
        (order_id, report_key, expected_step, point, lamp, ""))
    report_seq = cursor.lastrowid
    if completed:
        db.execute("UPDATE cal_order SET status='completed', identified_card=?, "
                   "updated_at=CURRENT_TIMESTAMP WHERE order_id=?", (identified, order_id))
    else:
        db.execute("UPDATE cal_order SET status='open', updated_at=CURRENT_TIMESTAMP "
                   "WHERE order_id=?", (order_id,))

    fresh = db.execute("SELECT * FROM cal_order WHERE order_id=?", (order_id,)).fetchone()
    view = _order_view(db, fresh)
    view["limit_wirings"] = json.loads(fresh["targets_json"]).get("limit_wirings")
    ack = {"accepted": True, "report_seq": report_seq, "report_replayed": False,
           "order_id": order_id, "step": expected_step, "point": point, "lamp": lamp,
           "lamp_label": "亮" if lamp == 1 else "灭",
           "next_point": view["next_point"], "status": view["status"],
           "identified_card": view["identified_card"], "order": view}
    db.execute("UPDATE cal_report SET response_json=? WHERE seq=?", (encode(ack), report_seq))
    return ack
