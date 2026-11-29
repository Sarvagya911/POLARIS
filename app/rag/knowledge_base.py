"""Polar expedition SOPs, cold-chain logistics rules, and emergency protocols for RAG."""

from __future__ import annotations

POLAR_KNOWLEDGE_DOCS: list[dict[str, str]] = [
    {
        "id": "SOP-001",
        "title": "Antarctic Aviation & Ice-Shelf Fuel Reserve Policy",
        "source": "COMNAP Polar Operations Manual §4.2",
        "content": (
            "All fixed-wing and helicopter sorties between coastal stations (Bharati, Maitri, Rothera) "
            "and inland depots (Depot 7) must carry a minimum 25% Jet-A1 reserve margin above calculated "
            "burn. No sortie may depart if destination station Jet-A1 stock is below 15,000 liters unless "
            "performing a declared Category-1 medical evacuation or emergency resupply."
        ),
    },
    {
        "id": "SOP-002",
        "title": "Cold-Chain & Medical Trauma Kit Storage Rules",
        "source": "Polar Medical Logistics Standard §2.8",
        "content": (
            "Cold-weather trauma and hypothermia kits (MED-TRAUMA-KIT) must be maintained at +2C to +8C "
            "during transit in insulated active containers. Any station with fewer than 8 kits is flagged "
            "LOW_STOCK and prioritized for resupply via the next available R/V Polar Star or airlift sortie."
        ),
    },
    {
        "id": "SOP-003",
        "title": "Blizzard & Whiteout Emergency Dispatch Protocol",
        "source": "Antarctic Search & Rescue (SAR) Directive §7.1",
        "content": (
            "When wind speeds exceed 45 knots or visibility drops below 200 meters (whiteout), surface "
            "tractor convoys must halt at the nearest GPS-marked depot. Emergency Coordinator must verify "
            "personnel headcount, activate Iridium/Starlink backup relays (SAT-COMMS-RIG), and stage "
            "medical/ration reserves for at least 72 hours of autonomous shelter."
        ),
    },
    {
        "id": "SOP-004",
        "title": "Antarctic Treaty Environmental & Waste Compliance",
        "source": "Madrid Protocol Annex III §5",
        "content": (
            "All hazardous fuel drums, batteries, and non-biodegradable cargo transferred to forward "
            "field camps must be logged in the shared expedition manifest and retrograded back to "
            "McMurdo or Bharati primary hubs before seasonal sea-ice breakup."
        ),
    },
    {
        "id": "SOP-005",
        "title": "Icebreaker Vessel & Helipad Coordination",
        "source": "Southern Ocean Maritime Operations §3.4",
        "content": (
            "R/V Polar Star (VSL-POLARSTAR) serves as mobile fuel and medical buffer for East Antarctica. "
            "Stations without certified helipads (e.g., STN-DEPOT7) require tracked overland PistenBully "
            "relay from the nearest helipad-equipped hub (STN-BHARATI)."
        ),
    },
]
