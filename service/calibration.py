"""Convenience import path for the calibration-spectrum retest feature.

The implementation lives in :mod:`service.domain.calibration_core` (pure rules)
and :mod:`service.domain.calibration` (durable actions).  This module re-exports
the public surface so callers can simply ``from service.calibration import ...``.
"""
from .domain.calibration import (
    configure,
    create_order,
    current_diagnosis,
    get_frame,
    get_order,
    list_cards,
    list_frames,
    list_orders,
    match_action,
    diagnose_action,
    preview_action,
    receive_frame,
    register_cards,
    report_lamp,
)
from .domain.calibration_core import (
    LINE_COUNT,
    MAX_CARDS,
    MAX_POINTS,
    CalibrationInput,
    build_nodes,
    build_routes,
    diagnose_frame,
    direct_plan_envelope,
    evaluate_opening,
    frame_from_request,
    match_cards,
    meter_reading,
    normalize_cards,
    normalize_lamp,
    normalize_scale,
    render_instructions,
    round_half_up_div,
    select_plan,
    swap_recommendation,
    synthesize_frontier,
    tree_depths,
)

__all__ = [
    "LINE_COUNT", "MAX_CARDS", "MAX_POINTS", "CalibrationInput",
    "configure", "create_order", "current_diagnosis", "get_frame", "get_order",
    "list_cards", "list_frames", "list_orders", "match_action", "diagnose_action",
    "preview_action", "receive_frame", "register_cards", "report_lamp",
    "build_nodes", "build_routes", "diagnose_frame", "direct_plan_envelope",
    "evaluate_opening", "frame_from_request", "match_cards", "meter_reading",
    "normalize_cards", "normalize_lamp", "normalize_scale",
    "render_instructions", "round_half_up_div", "select_plan",
    "swap_recommendation", "synthesize_frontier", "tree_depths",
]
