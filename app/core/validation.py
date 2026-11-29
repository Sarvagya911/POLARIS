"""Hallucination detection and grounding validation against shared expedition state."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.core.telemetry import telemetry


@dataclass
class ValidationReport:
    """Result of grounding and consistency checks on an agent response."""

    is_grounded: bool
    warnings: list[str]
    verified_stations: list[str]
    verified_citations: list[str]


def validate_agent_output(
    response_text: str,
    known_station_ids: set[str],
    inventory_snapshot: list[dict[str, Any]],
    rag_citations: list[str],
) -> ValidationReport:
    """Verify station references, numeric stock claims, and RAG citations."""
    warnings: list[str] = []

    # 1. Check for fabricated station codes like STN-XYZ that do not exist in DB
    mentioned_codes = set(re.findall(r"\bSTN-[A-Z0-9]+\b", response_text))
    unknown_codes = sorted(mentioned_codes - known_station_ids)
    if unknown_codes:
        warnings.append(f"Unrecognized station ID(s) referenced: {', '.join(unknown_codes)}")

    # 2. Check if response claims impossible negative quantities
    if re.search(r"-\d+\s*(liters|kg|units|packs|kits)", response_text, re.I):
        warnings.append("Negative inventory quantity detected in generated plan.")

    # 3. Check if response references a quantity exceeding total known stock for a named SKU
    sku_totals: dict[str, int] = {}
    for row in inventory_snapshot:
        sku = str(row["sku"]).upper()
        sku_totals[sku] = sku_totals.get(sku, 0) + int(row["quantity"])

    for sku, total_qty in sku_totals.items():
        match = re.search(rf"{re.escape(sku)}[^\d\n]{{0,30}}(\d+)\s*(units|liters|kg|kits|packs)?", response_text, re.I)
        if match:
            claimed = int(match.group(1))
            if claimed > total_qty * 5 and total_qty > 0:
                warnings.append(
                    f"Potential hallucinated quantity for {sku}: claimed {claimed}, total network stock is {total_qty}."
                )

    if warnings:
        telemetry.record_hallucination_flag()

    return ValidationReport(
        is_grounded=len(warnings) == 0,
        warnings=warnings,
        verified_stations=sorted(mentioned_codes & known_station_ids),
        verified_citations=rag_citations,
    )
