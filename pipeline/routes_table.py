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

# Road km between the state capitals (Kano, Kaduna, Jos, Lokoja, Yola,
# Maiduguri, Ibadan, Lagos, Onitsha, Owerri, Port Harcourt, Asaba): every one
# of the 66 pairs, from rome2rio's driving distance (www.rome2rio.com/s/A/B,
# read 21 Dec 2026), cross-checked against other distance sites where found.
# The July 2026 table listed 35 pairs and sent the rest through Kano, so
# Kaduna-Oyo came out at 1,055 km against a real 647, and 10 listed pairs
# were more than 15% off (Onitsha-Asaba 220 km: they face each other across
# the Niger Bridge, 13 km). Choices made on purpose:
#   Kogi-Anambra/Imo/Rivers: the main truck road via Okene-Auchi-Asaba and the
#     Niger Bridge (285/372/467), not rome2rio's shorter minor road (248/335/430).
#   Adamawa-Borno: the direct road (353 km). Trucks avoiding the insurgency
#     area go via Gombe-Potiskum-Damaturu, about 676 km.
# Car routing: a truck trip can run 5-10% longer.
DISTANCES = {
    ("Kano", "Kaduna"): 227,
    ("Kano", "Plateau"): 294,
    ("Kano", "Kogi"): 573,
    ("Kano", "Adamawa"): 634,
    ("Kano", "Borno"): 537,
    ("Kano", "Oyo"): 843,
    ("Kano", "Lagos"): 973,
    ("Kano", "Anambra"): 821,
    ("Kano", "Imo"): 932,
    ("Kano", "Rivers"): 1027,
    ("Kano", "Delta"): 835,
    ("Kaduna", "Plateau"): 272,
    ("Kaduna", "Kogi"): 348,
    ("Kaduna", "Adamawa"): 759,
    ("Kaduna", "Borno"): 746,
    ("Kaduna", "Oyo"): 647,
    ("Kaduna", "Lagos"): 778,
    ("Kaduna", "Anambra"): 596,
    ("Kaduna", "Imo"): 707,
    ("Kaduna", "Rivers"): 802,
    ("Kaduna", "Delta"): 610,
    ("Plateau", "Kogi"): 418,
    ("Plateau", "Adamawa"): 515,
    ("Plateau", "Borno"): 571,
    ("Plateau", "Oyo"): 778,
    ("Plateau", "Lagos"): 909,
    ("Plateau", "Anambra"): 630,
    ("Plateau", "Imo"): 685,
    ("Plateau", "Rivers"): 747,
    ("Plateau", "Delta"): 642,
    ("Kogi", "Adamawa"): 871,
    ("Kogi", "Borno"): 989,
    ("Kogi", "Oyo"): 370,
    ("Kogi", "Lagos"): 502,
    ("Kogi", "Anambra"): 285,
    ("Kogi", "Imo"): 372,
    ("Kogi", "Rivers"): 467,
    ("Kogi", "Delta"): 272,
    ("Adamawa", "Borno"): 353,
    ("Adamawa", "Oyo"): 1182,
    ("Adamawa", "Lagos"): 1313,
    ("Adamawa", "Anambra"): 867,
    ("Adamawa", "Imo"): 863,
    ("Adamawa", "Rivers"): 917,
    ("Adamawa", "Delta"): 879,
    ("Borno", "Oyo"): 1373,
    ("Borno", "Lagos"): 1504,
    ("Borno", "Anambra"): 1141,
    ("Borno", "Imo"): 1136,
    ("Borno", "Rivers"): 1190,
    ("Borno", "Delta"): 1153,
    ("Oyo", "Lagos"): 133,
    ("Oyo", "Anambra"): 420,
    ("Oyo", "Imo"): 501,
    ("Oyo", "Rivers"): 563,
    ("Oyo", "Delta"): 406,
    ("Lagos", "Anambra"): 449,
    ("Lagos", "Imo"): 530,
    ("Lagos", "Rivers"): 592,
    ("Lagos", "Delta"): 435,
    ("Anambra", "Imo"): 87,
    ("Anambra", "Rivers"): 182,
    ("Anambra", "Delta"): 13,
    ("Imo", "Rivers"): 99,
    ("Imo", "Delta"): 98,
    ("Rivers", "Delta"): 193,
}


def road_distance(a, b):
    """
    (km, "direct") between two of the states above, from the table (every
    pair is listed since 21 Dec 2026; nothing is estimated through Kano).
    (None, None) for a state not in the table, or a == b.
    """
    if a == b or a not in STATES or b not in STATES:
        return None, None
    d = DISTANCES.get((a, b)) or DISTANCES.get((b, a))
    return (d, "direct") if d else (None, None)
