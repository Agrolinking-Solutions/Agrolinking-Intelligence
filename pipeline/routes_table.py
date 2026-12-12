"""
Road distances between the 12 states the platform prices, shared by /routes
(api.py) and the arbitrage in 08_intelligence.py.

/arbitrage used to take the difference of two distances from Kano, so Kogi to
Borno came out at 100 km while /routes said 1,140 km (audit 12 Dec 2026, P2).
Both now read this table. No side effects on import.
"""

# State capitals and the zone each sits in.
STATES = {
    "Kano":    {"zone": "North West",    "lat": 12.00, "lng": 8.52,  "hub": True},
    "Kaduna":  {"zone": "North West",    "lat": 10.52, "lng": 7.44,  "hub": False},
    "Plateau": {"zone": "North Central", "lat": 9.93,  "lng": 8.89,  "hub": False},
    "Kogi":    {"zone": "North Central", "lat": 7.80,  "lng": 6.74,  "hub": False},
    "Adamawa": {"zone": "North East",    "lat": 9.33,  "lng": 12.39, "hub": False},
    "Borno":   {"zone": "North East",    "lat": 11.85, "lng": 13.16, "hub": False},
    "Oyo":     {"zone": "South West",    "lat": 7.85,  "lng": 3.93,  "hub": False},
    "Lagos":   {"zone": "South West",    "lat": 6.52,  "lng": 3.38,  "hub": True},
    "Anambra": {"zone": "South East",    "lat": 6.21,  "lng": 7.07,  "hub": False},
    "Imo":     {"zone": "South East",    "lat": 5.49,  "lng": 7.03,  "hub": False},
    "Rivers":  {"zone": "South South",   "lat": 4.82,  "lng": 7.03,  "hub": True},
    "Delta":   {"zone": "South South",   "lat": 5.70,  "lng": 5.95,  "hub": False},
}

# Road km between state pairs (as typed in July 2026, "FMWORKS Nigeria road
# atlas"). A pair not listed is estimated through Kano (see road_distance).
DISTANCES = {
    ("Kano",    "Kaduna"):  185,
    ("Kano",    "Plateau"): 420,
    ("Kano",    "Kogi"):    560,
    ("Kano",    "Adamawa"): 680,
    ("Kano",    "Borno"):   580,
    ("Kano",    "Oyo"):     870,
    ("Kano",    "Lagos"):   1050,
    ("Kano",    "Anambra"): 890,
    ("Kano",    "Imo"):     950,
    ("Kano",    "Rivers"):  1100,
    ("Kano",    "Delta"):   950,
    ("Kaduna",  "Plateau"): 235,
    ("Kaduna",  "Kogi"):    375,
    ("Kaduna",  "Lagos"):   865,
    ("Kaduna",  "Rivers"):  915,
    ("Plateau", "Kogi"):    340,
    ("Plateau", "Lagos"):   750,
    ("Plateau", "Rivers"):  780,
    ("Kogi",    "Lagos"):   490,
    ("Kogi",    "Anambra"): 310,
    ("Kogi",    "Rivers"):  590,
    ("Adamawa", "Borno"):   410,
    ("Adamawa", "Lagos"):   1150,
    ("Borno",   "Lagos"):   1380,
    ("Oyo",     "Lagos"):   130,
    ("Oyo",     "Rivers"):  590,
    ("Lagos",   "Anambra"): 530,
    ("Lagos",   "Imo"):     590,
    ("Lagos",   "Rivers"):  650,
    ("Lagos",   "Delta"):   500,
    ("Anambra", "Imo"):     90,
    ("Anambra", "Rivers"):  180,
    ("Anambra", "Delta"):   220,
    ("Imo",     "Rivers"):  130,
    ("Rivers",  "Delta"):   160,
}


def road_distance(a, b):
    """
    (km, method) between two of the states above: "direct" from the table,
    or "estimated_via_hub" (to Kano and on) when the pair isn't listed.
    (None, None) for a state not in the table, or a == b.
    """
    if a == b or a not in STATES or b not in STATES:
        return None, None
    d = DISTANCES.get((a, b)) or DISTANCES.get((b, a))
    if d:
        return d, "direct"
    d1 = DISTANCES.get(("Kano", a)) or DISTANCES.get((a, "Kano")) or 0
    d2 = DISTANCES.get(("Kano", b)) or DISTANCES.get((b, "Kano")) or 0
    return d1 + d2, "estimated_via_hub"
