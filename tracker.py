"""Flight price check.

Reads the tracked route/dates from config.json, looks up every airline's lowest
nonstop fare on each, sends alerts on changes, and saves the results.

Run on GitHub in two steps so overlapping checks can't overwrite each other:
  python tracker.py search [--new]   search Google, send alerts, write run_results.json
  python tracker.py merge            add run_results.json to the newest data files
Locally, `python tracker.py` does both.
"""
import base64
import csv
import io
import json
import random
import re
import subprocess
import sys
import os
import time
import urllib.parse
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import google_flights
import alerts
import notify
import vault

HERE = Path(__file__).parent
CONFIG = HERE / "config.json"
DATA = HERE / "data"
LATEST = DATA / "latest.json"    # current fares: key -> {checked_at, price, airline, airlines, times}
HISTORY = DATA / "history.csv"   # change log: a row whenever an airline's fare on a route changes
STATE = DATA / "state.json"
ARCHIVE = DATA / "archive.json"  # past travel dates: their routes, last fares and change log (page's "Archived")
ALERTS = DATA / "alerts.json"    # the last ALERTS_KEPT push alerts, shown by the page's Alert panel
ALERTS_KEPT = 50
RESULTS = HERE / "run_results.json"
BLOCKED = HERE / "blocked.flag"  # written when Google blanked most of a check: the workflow retries in 15 minutes
SKIPPED = HERE / "skipped.flag"  # written when a --backup start finds a recent check (stays on the runner)
def _page_url():
    """The fare page's address, from where this folder saves to (github.com/<owner>/<repo>):
    https://<owner>.github.io/<repo>/. The old repo's address if that can't be worked out."""
    try:
        url = subprocess.run(["git", "remote", "get-url", "origin"], cwd=HERE, capture_output=True,
                             text=True, timeout=10).stdout.strip()
        m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$", url)
        if m:
            return f"https://{m.group(1).lower()}.github.io/{m.group(2)}/"
    except Exception:
        pass
    return "https://israelshenker.github.io/flight-tracker/"


PAGE_URL = _page_url()

FAILURE_ALERT_EVERY = timedelta(hours=12)
HEALTH_STALE = timedelta(hours=3)          # no full check this long = checks were missed
HEALTH_ALERT_EVERY = timedelta(hours=6)
DEAD_ROUTE_EVERY = timedelta(hours=23)  # routes with no nonstops are checked daily
EMPTY_CHECKS_TO_ACCEPT = 3  # empty results this many checks in a row = the flights really are gone
TIME_BUDGET_SECONDS = 28 * 60  # the GitHub job is killed at 40 min and would save nothing
LOCAL_TZ = ZoneInfo("America/New_York")  # GitHub runs in UTC; dates are Eastern
# Google's search box stops at 7 airports per side, but its search accepts all 8 of ours
# (checked against one-route-at-a-time searches: identical fares).
MAX_AIRPORTS = 8
CODE_ALIASES = {"PBI": "DJT"}  # Palm Beach was renamed PBI -> DJT in Aug 2026
# Skiplagged (hidden-city) fares: a ticket past your destination whose first flight is your
# nonstop, when it's cheaper to book it and get off at the connection. Found through
# Google's full results feed (~10 final cities per search, up to 300 tickets, cheapest
# first), in two passes:
#   one-stop tickets: connections limited to your destinations, so the 300 cheapest
#     reach well past typical nonstop fares.
#   two-stop tickets: also allow common second stops (like Newark then Cleveland); more
#     tickets compete for the 300, so it's a wider net.
SKIP_EVERY = timedelta(hours=5, minutes=50)  # both passes, about every 6 hours
SKIP_MAX_SEARCHES = 200  # per run; anything left goes first next run
# One-stop fares to the tracked destination (shown next to the nonstop, never instead of it).
ONESTOP_EVERY = timedelta(hours=5, minutes=50)  # about every 6 hours (a try counts, even a refused one)
ONESTOP_KEEP = timedelta(hours=24)      # an older 1-stop fare is dropped, not shown as current
ONESTOP_MAX_SEARCHES = 60               # per run
MAX_LAYOVER_MINUTES = 6 * 60             # longer waits are hidden (user's choice)
MIN_LAYOVER_MINUTES = 45                # tighter connections aren't realistic options
SKIP_SPLIT_UP_TO = 200  # dollars; see hidden_search
NORTH = {"JFK", "LGA", "EWR", "HPN", "ACY", "PHL", "TTN", "SWF", "ISP", "BOS"}
BEYOND_NORTH = ["BOS", "BUF", "ROC", "SYR", "ALB", "BTV", "PWM", "BDL", "PVD", "MHT",
                "PIT", "CLE", "DTW", "ORD", "MDW", "CMH", "CVG", "IND", "GRR", "MKE",
                "MSP", "STL", "MCI", "DEN", "RDU", "CLT", "GSO", "RIC", "ORF", "DCA",
                "IAD", "BWI", "BNA", "SDF", "AUS", "DFW", "IAH", "PHX", "LAS", "LAX",
                "SFO", "SEA", "SAN", "SLC", "MSY",
                "CHS", "SAV", "MYR", "GSP", "CAE", "JAX", "DAY", "OMA", "MEM", "BHM",
                "TYS", "SAT", "PDX", "SJC", "SNA", "SMF", "BGR", "ITH", "MDT", "ABE",
                "HNL", "OGG", "OAK", "BUR", "LGB", "ONT", "ABQ", "TUS", "ELP", "BOI",
                "DAL", "AVL", "ILM", "CHA", "CHO", "ROA", "DSM", "MSN", "OKC", "TUL",
                "LIT", "XNA", "ICT", "SJU", "BQN", "PSE", "ACK", "MVY"]
BEYOND_SOUTH = ["TPA", "JAX", "RSW", "SRQ", "EYW", "MCO", "PNS", "TLH", "SAV", "CHS",
                "MSY", "IAH", "HOU", "DFW", "AUS", "ATL", "BNA", "SJU", "STT", "STX", "CLT",
                "BQN", "PSE", "PIE", "PGD", "VPS", "ECP", "GNV", "DAB", "DAL", "BWI",
                "MDW", "STL", "MCI", "MEM", "RDU", "RIC", "ORF", "IND", "CMH"]
INTL_NORTH = ["YYZ", "YUL", "YOW", "YHZ", "YQB", "LHR", "DUB"]
INTL_SOUTH = ["NAS", "CUN", "MBJ", "SDQ", "PUJ", "GCM", "AUA", "CUR", "SXM", "BGI",
              "PTY", "SJO", "BOG", "MDE", "GUA", "SAL", "LIM", "HAV", "PLS", "UVF", "GRU",
              "KIN", "POS", "GND", "ANU", "BZE", "RTB", "SAP", "MGA", "CZM", "SJD",
              "SCL", "EZE", "UIO", "GYE"]
INTERNATIONAL = set(INTL_NORTH + INTL_SOUTH)
# US territories fly as domestic (no passport), so they are never "international" here.
US_TERRITORIES = {"SJU", "BQN", "PSE", "STT", "STX", "GUM", "SPN"}


def is_international(code):
    """Airports needing a passport from the US: the lists above, plus Canadian codes (Y..)."""
    return code not in US_TERRITORIES and (code in INTERNATIONAL or (len(code) == 3 and code.startswith("Y")))
# Second connections allowed on two-stop tickets (plus the tracked destinations).
SECOND_STOPS = ["CLE", "ORD", "IAD", "DTW", "CLT", "BOS", "PIT", "BUF", "PHL", "ATL",
                "DCA", "BWI", "MIA", "MCO", "TPA", "IAH", "DFW", "DEN"]
# Same list as FLORIDA_AIRPORTS in docs/index.html: a trip's direction ("Going" / "Returning")
# is decided by which side of this line each leg starts on.
FLORIDA = {"FLL", "DJT", "PBI", "MIA", "MCO", "SFB", "MLB", "RSW", "APF", "TPA", "JAX", "SRQ", "PIE", "PGD",
           "EYW", "MTH", "PNS", "VPS", "ECP", "TLH", "GNV", "DAB", "LAL", "OCF", "BOW"}
# Airport names for the friends-and-family pages (they see codes they may not know).
AIRPORT_NAMES = {"ABE": "Allentown", "ABQ": "Albuquerque", "ACK": "Nantucket", "ACY": "Atlantic City", "ALB": "Albany", "ANU": "Antigua", "APF": "Naples", "ATL": "Atlanta", "AUA": "Aruba", "AUS": "Austin", "AVL": "Asheville", "BDL": "Hartford", "BGI": "Barbados", "BGR": "Bangor", "BHM": "Birmingham", "BNA": "Nashville", "BOG": "Bogota", "BOI": "Boise", "BOS": "Boston", "BOW": "Bartow", "BQN": "Aguadilla", "BTV": "Burlington", "BUF": "Buffalo", "BUR": "Burbank", "BWI": "Baltimore", "BZE": "Belize City", "CAE": "Columbia, SC", "CHA": "Chattanooga", "CHO": "Charlottesville", "CHS": "Charleston", "CLE": "Cleveland", "CLT": "Charlotte", "CMH": "Columbus", "CUN": "Cancun", "CUR": "Curacao", "CVG": "Cincinnati", "CZM": "Cozumel", "DAB": "Daytona Beach", "DAL": "Dallas Love Field", "DAY": "Dayton", "DCA": "Washington", "DEN": "Denver", "DFW": "Dallas", "DJT": "Palm Beach", "DSM": "Des Moines", "DTW": "Detroit", "DUB": "Dublin", "ECP": "Panama City Beach", "ELP": "El Paso", "EWR": "Newark", "EYW": "Key West", "EZE": "Buenos Aires", "FLL": "Fort Lauderdale", "GCM": "Grand Cayman", "GND": "Grenada", "GNV": "Gainesville", "GRR": "Grand Rapids", "GRU": "S\u00e3o Paulo", "GSO": "Greensboro", "GSP": "Greenville\u2013Spartanburg", "GUA": "Guatemala City", "GUM": "Guam", "GYE": "Guayaquil", "HAV": "Havana", "HNL": "Honolulu", "HOU": "Houston Hobby", "HPN": "White Plains", "IAD": "Washington Dulles", "IAH": "Houston", "ICT": "Wichita", "ILM": "Wilmington, NC", "IND": "Indianapolis", "ISP": "Islip", "ITH": "Ithaca", "JAX": "Jacksonville", "JFK": "New York JFK", "KIN": "Kingston", "LAL": "Lakeland", "LAS": "Las Vegas", "LAX": "Los Angeles", "LGA": "New York LaGuardia", "LGB": "Long Beach", "LHR": "London Heathrow", "LIM": "Lima", "LIT": "Little Rock", "MBJ": "Montego Bay", "MCI": "Kansas City", "MCO": "Orlando", "MDE": "Medellin", "MDT": "Harrisburg", "MDW": "Chicago Midway", "MEM": "Memphis", "MGA": "Managua", "MHT": "Manchester", "MIA": "Miami", "MKE": "Milwaukee", "MLB": "Melbourne", "MSN": "Madison", "MSP": "Minneapolis", "MSY": "New Orleans", "MTH": "Marathon", "MVY": "Martha's Vineyard", "MYR": "Myrtle Beach", "NAS": "Nassau", "OAK": "Oakland", "OCF": "Ocala", "OGG": "Maui", "OKC": "Oklahoma City", "OMA": "Omaha", "ONT": "Ontario, CA", "ORD": "Chicago", "ORF": "Norfolk", "PBI": "Palm Beach", "PDX": "Portland, OR", "PGD": "Punta Gorda", "PHL": "Philadelphia", "PHX": "Phoenix", "PIE": "St. Pete\u2013Clearwater", "PIT": "Pittsburgh", "PLS": "Providenciales", "PNS": "Pensacola", "POS": "Port of Spain", "PSE": "Ponce", "PTY": "Panama City", "PUJ": "Punta Cana", "PVD": "Providence", "PWM": "Portland, ME", "RDU": "Raleigh", "RIC": "Richmond", "ROA": "Roanoke", "ROC": "Rochester", "RSW": "Fort Myers", "RTB": "Roat\u00e1n", "SAL": "San Salvador", "SAN": "San Diego", "SAP": "San Pedro Sula", "SAT": "San Antonio", "SAV": "Savannah", "SCL": "Santiago", "SDF": "Louisville", "SDQ": "Santo Domingo", "SEA": "Seattle", "SFB": "Orlando Sanford", "SFO": "San Francisco", "SJC": "San Jose, CA", "SJD": "Los Cabos", "SJO": "San Jose, Costa Rica", "SJU": "San Juan", "SLC": "Salt Lake City", "SMF": "Sacramento", "SNA": "Orange County", "SPN": "Saipan", "SRQ": "Sarasota", "STL": "St. Louis", "STT": "St. Thomas", "STX": "St. Croix", "SWF": "Newburgh", "SXM": "St. Maarten", "SYR": "Syracuse", "TLH": "Tallahassee", "TPA": "Tampa", "TTN": "Trenton", "TUL": "Tulsa", "TUS": "Tucson", "TYS": "Knoxville", "UIO": "Quito", "UVF": "St. Lucia", "VPS": "Destin\u2013Fort Walton Beach", "XNA": "Northwest Arkansas", "YHZ": "Halifax", "YOW": "Ottawa", "YQB": "Quebec City", "YUL": "Montreal", "YYZ": "Toronto"}
TRIP_PAGES = HERE / "docs" / "t"  # one locked file per shared trip, read by docs/trip.html
HISTORY_HEADER = ["checked_at", "origin", "destination", "depart", "return", "price", "airline", "options"]


def local_today():
    return datetime.now(LOCAL_TZ).date()


def read_json(path, default):
    text = vault.read_text(path)
    return json.loads(text) if text is not None else default


def write_json(path, value):
    vault.write_text(path, json.dumps(value, indent=2, sort_keys=True))


def log(detail, generic=None):
    """Print a progress line. GitHub run logs are public, so when the data is encrypted
    lines naming airports or dates are replaced by the generic version (or skipped)."""
    if not vault.enabled():
        print(detail)
    elif generic:
        print(generic)


# ---- search options -------------------------------------------------------
# A watch's options are packed into a short code that is part of its key, so the
# same route can be tracked several ways: "c1" carry-on, "b2" two checked bags,
# "t6-12" leaving 6 AM to noon, "p2" two passengers (routes without it use the Settings
# number), "fUA1832" one specific flight (always last; upper case). Fares are per person.
# No options = "" (plain fare, any time).
# docs/index.html builds the same code; keep them in sync.

def options_code(w):
    code = ""
    if w.get("carry_on"):
        code += f"c{int(w['carry_on'])}"
    if w.get("checked"):
        code += f"b{int(w['checked'])}"
    t_from, t_to = int(w.get("time_from") or 0), int(w.get("time_to") or 24)
    if t_from > 0 or t_to < 24:
        code += f"t{t_from}-{t_to}"
    if w.get("adults"):
        code += f"p{int(w['adults'])}"
    if w.get("flight"):
        code += "f" + re.sub(r"[^A-Z0-9]", "", str(w["flight"]).upper())
    return code


def parse_options(code):
    code, _, flight = code.partition("f")
    c = re.search(r"c(\d)", code)
    b = re.search(r"b(\d)", code)
    t = re.search(r"t(\d+)-(\d+)", code)
    a = re.search(r"p(\d)", code)
    return {"carry_on": int(c.group(1)) if c else 0, "checked": int(b.group(1)) if b else 0,
            "time_from": int(t.group(1)) if t else 0, "time_to": int(t.group(2)) if t else 24,
            "adults": int(a.group(1)) if a else 0, "flight": flight}


def options_label(code):
    o = parse_options(code)
    parts = []
    if o["carry_on"]:
        parts.append("carry-on")
    if o["checked"]:
        parts.append(f"{o['checked']} checked bag{'s' if o['checked'] > 1 else ''}")
    if o["time_from"] and o["time_to"] < 24:
        parts.append(f"leaving {hour_label(o['time_from'])}-{hour_label(o['time_to'])}")
    elif o["time_to"] < 24:
        parts.append(f"leaving before {hour_label(o['time_to'])}")
    elif o["time_from"]:
        parts.append(f"leaving {hour_label(o['time_from'])} or later")
    if o["adults"]:
        parts.append(f"{o['adults']} passenger{'s' if o['adults'] > 1 else ''}")
    if o["flight"]:
        parts.append(f"flight {o['flight'][:2]} {o['flight'][2:]}")
    return ", ".join(parts)


def hour_label(h):
    if h % 24 == 0:
        return "midnight"
    h %= 24
    if h == 12:
        return "noon"
    return f"{h % 12} {'AM' if h < 12 else 'PM'}"


def time_label(hhmm):
    h, m = map(int, hhmm.split(":"))
    return f"{h % 12 or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


# ---- routes ---------------------------------------------------------------

def key_of(origin, dest, depart, ret, opts=""):
    return f"{origin}-{dest}|{depart}|{ret}" + (f"|{opts}" if opts else "")


def watch_key(w):
    """A tracked route's key, from its settings."""
    return key_of(w["origin"], w["dest"], w["depart"], w.get("return", ""), options_code(w))


def back_opts(opts):
    """Options for a round trip's return leg priced as a one-way: bags and passengers carry over."""
    o = parse_options(opts)
    return options_code({"carry_on": o["carry_on"], "checked": o["checked"], "adults": o["adults"]})


def split_key(key):
    parts = key.split("|")
    origin, dest = parts[0].split("-")
    return origin, dest, parts[1], parts[2], parts[3] if len(parts) > 3 else ""


def build_searches(cfg):
    """Tracked (origin, dest, depart, return, options) tuples, past dates dropped."""
    today = local_today().isoformat()
    seen = set()
    for w in cfg.get("watches", []):
        s = (w["origin"], w["dest"], w["depart"], w.get("return", ""), options_code(w))
        if s[2] >= today:
            seen.add(s)
    return sorted(seen, key=lambda s: (s[2], s[3], s[0], s[1], s[4]))


def chunks(items, size):
    items = sorted(items)
    return [items[i:i + size] for i in range(0, len(items), size)]


def plan(routes):
    """Group routes into as few Google searches as possible. Departure-time windows
    are applied to the results, so only bags need separate searches.
    Returns [(depart, return, carry_on, checked, origins, dests, [routes covered])]."""
    # Per day and bag choice, departure airports that fly to the same set of destinations
    # share one search (e.g. every Florida airport -> every New York airport).
    groups = defaultdict(lambda: defaultdict(set))  # (dep, ret, carry, checked) -> origin -> dests
    wanted = defaultdict(list)                       # (dep, ret, carry, checked, o, d) -> routes
    for r in routes:
        o, d, dep, ret, opts = r
        opt = parse_options(opts)
        g = (dep, ret, opt["carry_on"], opt["checked"], opt["adults"])
        groups[g][o].add(d)
        wanted[g + (o, d)].append(r)
    out = []
    for g, by_origin in sorted(groups.items()):
        by_dests = defaultdict(set)
        for o, ds in by_origin.items():
            by_dests[frozenset(ds)].add(o)
        # Then fold small searches together when no airport would be both a departure
        # and an arrival (so FLL->JFK and MIA->PHL become one search); extra airport
        # pairs that come back are ignored.
        merged = []
        for dests, origins in sorted(by_dests.items(), key=lambda x: (-len(x[1]), sorted(x[1]))):
            for m in merged:
                os_, ds_ = m[0] | origins, m[1] | dests
                if len(os_) <= MAX_AIRPORTS and len(ds_) <= MAX_AIRPORTS and not os_ & ds_:
                    m[0], m[1] = os_, ds_
                    break
            else:
                merged.append([set(origins), set(dests)])
        for origins, dests in merged:
            for os_ in chunks(origins, MAX_AIRPORTS):
                for ds_ in chunks(dests, MAX_AIRPORTS):
                    covered = [r for o in os_ for d in ds_ for r in wanted[g + (o, d)]]
                    if covered:
                        out.append((*g, os_, ds_, covered))
    return out


def is_flagged(old, new, cfg):
    change = new - old
    dollars, percent = cfg.get("alert_dollars", 0), cfg.get("alert_percent", 0)
    if dollars and abs(change) >= dollars:
        return True
    if percent and old and abs(change) / old * 100 >= percent:
        return True
    return False


def nice_date(iso):
    d = date.fromisoformat(iso)
    return f"{d:%a %b} {d.day}"


class EmptyResults(Exception):
    """Google returned no flights where there clearly should be some."""


def per_person(itineraries, n):
    """Google prices a search for n passengers as the total; the tracker keeps fares per person."""
    return itineraries if n <= 1 else [{**it, "price": round(it["price"] / n)} for it in itineraries]


def run_search(dep, ret, origins, dests, adults, carry_on, checked, expect_flights):
    for attempt in range(3):
        try:
            found = google_flights.search(dep, origins, dests, ret, adults, carry_on, checked)
            # Google occasionally sends an empty page; don't record that as "no nonstops".
            if not found and expect_flights:
                raise EmptyResults("no flights returned")
            return found
        except Exception as e:
            if attempt == 2:
                raise
            log(f"  retrying after {type(e).__name__}: {e}", f"  retrying after {type(e).__name__}")
            time.sleep(8 + random.random() * 8)


def in_window(opt, departs, flight):
    """Does a flight fit a route's options: its specific flight if it has one, else its time window."""
    if opt["flight"]:
        return flight == opt["flight"]
    h, m = map(int, departs.split(":"))
    return opt["time_from"] * 60 <= h * 60 + m < opt["time_to"] * 60


def fares_for(route, itineraries):
    """Each airline's lowest fare on this route within its departure window (or its one
    flight), the departure times at that fare, and every matching flight for the page."""
    o, d, _, _, opts = route
    opt = parse_options(opts)
    airlines, times, flights, missing = {}, {}, {}, {}
    for it in itineraries:
        if (CODE_ALIASES.get(it["origin"], it["origin"]), CODE_ALIASES.get(it["dest"], it["dest"])) != (o, d):
            continue
        if not in_window(opt, it["departs"], it.get("flight", "")):
            continue
        fid = it.get("flight") or f'{it["airline"]} {it["departs"]}'
        if it["price"] < flights.get(fid, {}).get("price", 10**9):
            flights[fid] = {"flight": it.get("flight", ""), "airline": it["airline"], "departs": it["departs"], "price": it["price"]}
        # Google couldn't add this airline's bag fee, so the fare is missing it (see parse()).
        if (opt["carry_on"] and it.get("no_carry_fee")) or (opt["checked"] and it.get("no_checked_fee")):
            missing[it["airline"]] = "carry-on" if opt["carry_on"] and it.get("no_carry_fee") else "checked bag"
        elif it.get("bags_unknown") and it["airline"] not in missing:
            # No bags on this route, but Google can't price this airline's bags at all (e.g.
            # Allegiant): flag it anyway so nobody assumes a bag would cost the same (user's request).
            missing[it["airline"]] = "bag"
        a, p = it["airline"], it["price"]
        if p < airlines.get(a, 10**9):
            airlines[a], times[a] = p, []
        if p == airlines[a] and it["departs"] not in times[a]:
            times[a].append(it["departs"])
    out = {"airlines": airlines, "times": {a: sorted(t) for a, t in times.items()},
           "flights": sorted(flights.values(), key=lambda f: f["departs"])}
    if missing:
        out["bagless"] = {a: w for a, w in missing.items() if a in airlines}
    return out


def last_try(entry_, name):
    """When a route's optional lookup last ran, whether Google answered or refused."""
    e = entry_ or {}
    return max(e.get(f"{name}_checked_at") or "", e.get(f"{name}_tried_at") or "")


def hidden_search(cfg, latest, fares, errors, started, adults, stamp):
    """Add skiplagged fares to fares[key]["hidden1"] (one-stop tickets) and
    fares[key]["hidden2"] (two-stop tickets) for routes due a check.
    Only one-way routes without checked bags qualify: a checked bag would fly to the
    ticket's final city, and skipping a flight cancels the rest of a round trip."""
    now = datetime.fromisoformat(stamp)
    no_skip = skiplagged_off_keys(cfg)
    groups = defaultdict(list)  # (dep, carry, northbound, pass) -> routes due
    for key in fares:
        o, d, dep, ret, opts = split_key(key)
        opt = parse_options(opts)
        if ret or opt["checked"] or key in no_skip:
            continue
        for stops in (1, 2):
            last = last_try(latest.get(key), f"hidden{stops}")
            if not last or now - datetime.fromisoformat(last) >= SKIP_EVERY:
                # International endings: always for international trips (a passport is needed
                # anyway); for domestic trips only if the user turned that on (off by default).
                # US territories count as domestic.
                intl_ok = is_international(d) or bool(cfg.get("skiplagged_intl_domestic"))
                groups[(dep, opt["carry_on"], opt["adults"] or adults, d in NORTH, intl_ok, stops)].append((o, d, dep, ret, opts))
    budget = {"left": SKIP_MAX_SEARCHES}
    skip_started = time.monotonic()

    def age(g):
        return min((latest.get(key_of(*r)) or {}).get(f"hidden{g[0][5]}_checked_at", "") for r in g[1])

    for (dep, carry, pax, north, intl, stops), routes in sorted(groups.items(), key=lambda g: (g[0][5], age(g))):
        origins = sorted({r[0] for r in routes})
        dests = sorted({r[1] for r in routes})
        finals = (BEYOND_NORTH + (INTL_NORTH if intl else [])) if north else (BEYOND_SOUTH + (INTL_SOUTH if intl else []))
        finals = [f for f in finals if f not in dests and f not in origins]
        via = dests if stops == 1 else sorted(set(dests) | {c for c in SECOND_STOPS if c not in origins})
        nonstops = [min(fares[key_of(*r)]["airlines"].values()) for r in routes if fares[key_of(*r)]["airlines"]]
        # Tickets at or above every nonstop fare don't matter. Chasing very expensive routes
        # costs many extra searches for little, so stop splitting above SKIP_SPLIT_UP_TO.
        need = min(max(nonstops), SKIP_SPLIT_UP_TO) if nonstops and stops == 1 else 0
        planned = len(chunks(finals, google_flights.FEED_MAX_CITIES)) * len(chunks(origins, MAX_AIRPORTS))
        if budget["left"] < planned:
            log(f"  skiplagged {stops}-stop {dep}: waits for the next run (search limit)", "  some skiplagged searches wait for the next run (search limit)")
            continue
        found, complete = [], True
        try:
            for os_ in chunks(origins, MAX_AIRPORTS):
                for fs in chunks(finals, google_flights.FEED_MAX_CITIES):
                    if time.monotonic() - started > TIME_BUDGET_SECONDS:
                        print("  Time budget reached; skipping remaining skiplagged searches.")
                        return
                    tickets, whole = feed_tickets(dep, os_, fs, via, pax, carry, stops, need, budget)
                    found += tickets
                    complete &= whole
        except SearchLimit:
            log(f"  skiplagged {stops}-stop {dep}: waits for the next run (search limit)", "  some skiplagged searches wait for the next run (search limit)")
            continue
        except Exception as e:
            errors.append(f"skiplagged {stops}-stop {dep}: {type(e).__name__}")
            for r in routes:
                fares[key_of(*r)][f"hidden{stops}_tried_at"] = stamp  # wait for the next turn, not the next hour
            log(f"  ERROR skiplagged {stops}-stop {dep}: {e}", f"  ERROR in a skiplagged search: {type(e).__name__}")
            continue  # keep each route's previous skiplagged fare rather than claim there is none
        cheaper = 0
        for r in routes:
            o, d, _, _, opts = r
            opt = parse_options(opts)
            best = None
            for it in found:
                first = it["legs"][0]
                if len(it["legs"]) != stops + 1 or (CODE_ALIASES.get(first[0], first[0]), CODE_ALIASES.get(first[1], first[1])) != (o, d):
                    continue
                if is_international(it["legs"][-1][1]) and not intl:
                    continue
                if in_window(opt, first[2], first[3] if len(first) > 3 else "") and (best is None or it["price"] < best["price"]):
                    final = it["legs"][-1][1]
                    best = {"price": it["price"], "airline": it["airline"], "departs": first[2], "final": final,
                            "stops": stops, "via": [leg[1] for leg in it["legs"][1:-1]],
                            "flights": [leg[3] for leg in it["legs"] if len(leg) > 3],
                            "international": is_international(final)}
            f = fares[key_of(*r)]
            f[f"hidden{stops}"] = best
            nonstop = min(f["airlines"].values()) if f["airlines"] else None
            cheaper += bool(best and (not nonstop or best["price"] < nonstop))
        note = "" if complete else " (search limit reached; some pricier tickets may be missing)"
        log(f"  skiplagged {stops}-stop {dep}: {len(finals)} cities, {len(found)} tickets, "
              f"cheaper than the nonstop on {cheaper} of {len(routes)} routes{note}",
            f"  skiplagged {stops}-stop search: {len(found)} tickets, cheaper on {cheaper} of {len(routes)} routes{note}")
    print(f"  skiplagged: {SKIP_MAX_SEARCHES - budget['left']} of {SKIP_MAX_SEARCHES} searches used, "
          f"{time.monotonic() - skip_started:.0f}s")


class SearchLimit(Exception):
    """This run's skiplagged searches are used up."""


def feed_tickets(dep, origins, finals, via, adults, carry, stops, need, budget):
    """Tickets from origins to finals, and whether nothing relevant was cut off.
    Google returns at most 300, cheapest first; if the cutoff falls below the highest
    nonstop fare in play (`need`), cheaper-than-nonstop tickets might be missing, so the
    search is split in half and repeated while the search limit allows."""
    for attempt in range(3):
        if budget["left"] <= 0:
            raise SearchLimit()
        budget["left"] -= 1
        time.sleep(1.5 + random.random() * 1.5)  # be gentle with Google, but fit every date in the hour
        try:
            tickets = google_flights.feed_search(dep, origins, finals, adults, carry, 0, stops, via)
            break
        except google_flights.Blocked as e:
            if attempt == 2:
                raise
            log(f"  retrying skiplagged search after: {e}", "  retrying a skiplagged search")
            time.sleep(10 + random.random() * 10)
    tickets = per_person(tickets, adults)  # `need` is a per-person nonstop fare
    if len(tickets) < google_flights.FEED_CAP:
        return tickets, True
    cutoff = sorted(t["price"] for t in tickets)[-2]
    if cutoff >= need or budget["left"] < 2 or (len(finals) == 1 and len(origins) == 1):
        return tickets, cutoff >= need
    if len(finals) > 1:
        halves = [(origins, finals[:len(finals) // 2]), (origins, finals[len(finals) // 2:])]
    else:
        halves = [(origins[:len(origins) // 2], finals), (origins[len(origins) // 2:], finals)]
    out, whole = [], True
    for os_, fs in halves:
        t, w = feed_tickets(dep, os_, fs, via, adults, carry, stops, need, budget)
        out += t
        whole &= w
    return out, whole


def skiplagged_off_keys(cfg):
    """Routes whose skiplagged fares are turned off: one route at a time, or a whole date."""
    off_dates = set(cfg.get("skiplagged_off_dates", []))
    return {watch_key(w)
            for w in cfg.get("watches", []) if w.get("no_skiplagged") or w["depart"] in off_dates}


def onestop_off_keys(cfg):
    """Routes with one-stop fares turned off: one route at a time, or a whole date."""
    off_dates = set(cfg.get("onestop_off_dates", []))
    return {watch_key(w)
            for w in cfg.get("watches", []) if w.get("no_onestop") or w["depart"] in off_dates}


def skip_shown(h, key, price, cfg, no_skip):
    """A saved skiplagged ticket counts (alerts, friend pages): not switched off for the route or
    date, not an international ending on a domestic trip unless that's on, and under the nonstop."""
    return bool(h and key not in no_skip and (not price or h["price"] < price)
                and not (h.get("international") and not is_international(split_key(key)[1])
                         and not cfg.get("skiplagged_intl_domestic")))


def onestop_shown(one, key, price, cfg, off):
    """A 1-stop fare counts: under the nonstop, and the 1-stop search is on for it."""
    return bool(one and price and one["price"] < price and key not in off and cfg.get("onestop") is not False)


def layover_text(minutes):
    return f"{minutes // 60}h {minutes % 60}m"


def layover_minutes(ticket):
    """Minutes on the ground between the two flights, or None if the times don't add up."""
    try:
        (_, land, _, day1), (off, _, day2, _) = ticket["times"][0], ticket["times"][1]
        mins = lambda t: int(t[:2]) * 60 + int(t[3:])
        gap = mins(off) - mins(land)
        if day1 and day2 and day1 != day2:
            gap += 24 * 60 * (date(*day2) - date(*day1)).days
        return gap if gap >= 0 else gap + 24 * 60
    except (IndexError, TypeError, ValueError):
        return None


def onestop_search(cfg, latest, fares, errors, started, adults, stamp):
    """Add the cheapest realistic one-stop fare to fares[key]["onestop"] for one-way routes.
    Reads Google's normal results page, which lists the few cheapest connections (the full
    results feed used before stopped answering in Dec 2026)."""
    if cfg.get("onestop") is False:
        return
    now = datetime.fromisoformat(stamp)
    off = onestop_off_keys(cfg)
    groups = defaultdict(list)  # (depart, carry-on, checked bags, passengers) -> routes due
    for key in fares:
        o, d, dep, ret, opts = split_key(key)
        opt = parse_options(opts)
        if ret or key in off:
            continue
        last = last_try(latest.get(key), "onestop")
        if not last or now - datetime.fromisoformat(last) >= ONESTOP_EVERY:
            groups[(dep, opt["carry_on"], opt["checked"], opt["adults"] or adults)].append((o, d, dep, ret, opts))
    if not groups:
        return
    left, found_total = ONESTOP_MAX_SEARCHES, 0
    started_pass = time.monotonic()

    def age(g):
        return min((latest.get(key_of(*r)) or {}).get("onestop_checked_at", "") for r in g[1])

    for (dep, carry, checked, pax), routes in sorted(groups.items(), key=age):
        origins, dests = sorted({r[0] for r in routes}), sorted({r[1] for r in routes})
        planned = len(chunks(origins, MAX_AIRPORTS)) * len(chunks(dests, MAX_AIRPORTS))
        if planned > left:
            log(f"  1-stop {dep}: waits for the next run (search limit)", "  some 1-stop searches wait for the next run (search limit)")
            continue
        tickets = []
        try:
            for os_ in chunks(origins, MAX_AIRPORTS):
                for ds in chunks(dests, MAX_AIRPORTS):
                    if time.monotonic() - started > TIME_BUDGET_SECONDS:
                        print("  1-stop: out of time; the rest go first next run")
                        return
                    left -= 1
                    try:
                        found_now = google_flights.search_connections(dep, os_, ds, pax, carry, checked)
                    except google_flights.Blocked:
                        print("  retrying a 1-stop search")
                        time.sleep(10 + random.random() * 10)
                        found_now = google_flights.search_connections(dep, os_, ds, pax, carry, checked)
                    tickets += per_person(found_now, pax)
                    time.sleep(2 + random.random() * 3)
        except Exception as e:
            errors.append(f"1-stop {dep}: {type(e).__name__}")
            for r in routes:
                fares[key_of(*r)]["onestop_tried_at"] = stamp
            log(f"  ERROR 1-stop {dep}: {e}", f"  ERROR in a 1-stop search: {type(e).__name__}")
            continue
        found = 0
        for r in routes:
            o, d, _, _, opts = r
            opt = parse_options(opts)
            best = None
            for t in tickets:
                legs = t["legs"]
                if len(legs) != 2 or legs[0][0] != o or legs[-1][1] != d:
                    continue
                if not in_window(opt, legs[0][2], legs[0][3]):
                    continue
                wait = layover_minutes(t)
                if wait is None or not MIN_LAYOVER_MINUTES <= wait <= MAX_LAYOVER_MINUTES:
                    continue
                if best is None or t["price"] < best["price"]:
                    best = {"price": t["price"], "airline": t["airline"], "departs": legs[0][2],
                            "via": legs[0][1], "layover": wait, "arrives": t["times"][1][1],
                            "flights": [legs[0][3], legs[1][3]]}
            key = key_of(*r)
            if best:
                fares[key]["onestop"] = best
                found += 1
            fares[key]["onestop_checked_at"] = stamp
        found_total += found
        log(f"  1-stop {dep}: {len(tickets)} tickets, a cheaper connection on {found} of {len(routes)} routes",
            f"  1-stop search: {len(tickets)} tickets, connections on {found} of {len(routes)} routes")
    print(f"  1-stop: {ONESTOP_MAX_SEARCHES - left} of {ONESTOP_MAX_SEARCHES} searches used, {time.monotonic() - started_pass:.0f}s")


def combined_hidden(f, prev):
    """The cheaper of a route's one-stop and two-stop skiplagged fares, using this run's
    result for a pass that ran and the saved one for a pass that didn't."""
    options = []
    for stops in (1, 2):
        k = f"hidden{stops}"
        h = f[k] if k in f else (prev or {}).get(k)
        if h:
            options.append(h)
    return min(options, key=lambda h: h["price"]) if options else None


def new_alert(kind, title, items=None, text="", details=""):
    """A saved copy of a push alert. The push's "Open alert" button opens it on the page (#a=<id>).
    items: one per line, {key, what, tone, price, sub}. text: a plain explanation instead."""
    stamp = datetime.now(timezone.utc)
    alert = {"id": stamp.strftime("%Y%m%dT%H%M%S") + f"-{kind}", "at": stamp.isoformat(timespec="seconds"),
             "kind": kind, "title": title, "items": items or [], "text": text}
    if details:
        alert["details"] = details
    return alert


def alert_link(alert):
    return f"{PAGE_URL}#a={alert['id']}"


def save_alerts(new):
    """Add alerts to data/alerts.json, newest first, keeping the last ALERTS_KEPT."""
    if not new:
        return
    old = read_json(ALERTS, [])
    ids = {a["id"] for a in new}
    write_json(ALERTS, (sorted(new, key=lambda a: a["at"], reverse=True) + [a for a in old if a["id"] not in ids])[:ALERTS_KEPT])


def book_link(key, flight, adults):
    """Google Flights' booking page for one exact flight ("B6306"), with the route's passengers and
    bags: the airline's fares with a Continue button into the airline's own checkout. Same as the
    page's bookLink(). One-way routes only; None if the flight number is missing."""
    m = re.fullmatch(r"([A-Z0-9]{2})(\d+)", flight or "")
    o, d, dep, ret, opts = split_key(key)
    if not m or ret:
        return None
    opt = parse_options(opts)
    tfs = google_flights.build_tfs(dep, [o], [d], adults=opt["adults"] or adults, carry_on=opt["carry_on"],
                                   checked=opt["checked"], flight=(m.group(1), m.group(2)))
    return "https://www.google.com/travel/flights/booking?" + urllib.parse.urlencode({"tfs": tfs, "hl": "en", "curr": "USD"})


def route_link(key):
    """Page link that opens this route's date and card."""
    return f"{PAGE_URL}#r={urllib.parse.quote(key, safe='')}"


# The PC looks every 15 minutes; 55 (not 45) makes that hourly, since a check's time is when it started.
BACKUP_IF_OLDER_THAN = timedelta(minutes=55)
SECOND_TRY_PAUSE = (60, 90)  # seconds before searches Google refused get one more try at the end
# Google sometimes answers every search from a GitHub machine with an empty page (Nov 2026: 17 of 19,
# 20 of 21 searches in one check), which three checks in a row turned into GONE for most routes.
# A check where more than half the searches come back empty is "blocked": empty results count
# only for routes departing that day (flights really do disappear then).
BLOCKED_SHARE = 0.5
QUIET_RETURN = timedelta(days=3)  # a route back within this long after going GONE: no NEW NONSTOP alert


def requested_keys():
    """The routes picked with "Check these now" on the page (check-now.json; locked like the
    other data, since the repo is public)."""
    box = read_json(HERE / "check-now.json", {}).get("routes")
    if isinstance(box, dict):
        box = json.loads(vault._open(box))
    return set(box or [])


SUMMARY_HOUR = 8  # Eastern: the first full check at or after this hour sends the day's summary


def saved_item(it):
    """The part of an alert line kept in data/alerts.json for the page's review list."""
    return {k: it[k] for k in ("key", "reason", "fare", "price", "was", "target") if it.get(k) is not None}


def options_words(opts):
    o = parse_options(opts)
    parts = [x for x in options_label(opts).split(", ") if not re.fullmatch(r"carry-on|\d checked bags?|\d passengers?", x)] if opts else []
    bags = (["carry-on"] if o["carry_on"] else []) + ([f"{o['checked']} checked bag{'s' if o['checked'] > 1 else ''}"] if o["checked"] else [])
    return ", ".join(([" and ".join(bags) + " included"] if bags else []) + ([f"{o['adults']} {'people' if o['adults'] > 1 else 'person'}"] if o["adults"] else []) + parts)


def alert_rule(w, cfg, going):
    """(the price a flight alerts under, 0 = none; airlines that alert leaves out). Its own, else its
    date's (cfg["date_alerts"]: "2027-02-10|<trip id>" for that trip's flights that day, "|none" for
    flights in no trip, or just the date for all), else its trip's for that direction (trip["alert"]:
    {"going", "back"}). In several trips, the highest. Same rule as the page's targetSource()."""
    if w.get("alert_below"):
        return float(w["alert_below"]), set(w.get("alert_skip") or [])
    days, off, ids, key = cfg.get("date_alerts") or {}, cfg.get("date_alert_skip") or {}, w.get("trips") or [], watch_key(w)
    d = max((f"{w['depart']}|{i}" for i in ids or ["none"]), key=lambda k: float(days.get(k) or 0))
    d = d if days.get(d) else w["depart"]
    if days.get(d):
        return float(days[d]), set(off.get(d) or [])
    best = (0.0, set())
    for t in cfg.get("trips", []):
        if t["id"] in ids:
            way = "going" if going[t["id"]].get(key, True) else "back"
            price = float((t.get("alert") or {}).get(way) or 0)
            if price > best[0]:
                best = price, set((t.get("alert_skip") or {}).get(way) or [])
    return best


def price_alerts(cfg, latest, state, fares, trails, now, adults, full):
    """(items to send now, items for the summary, the summary's {since, repeats}, one-click-booking keys).
    Now (user's choice): a fare under the route's target, a new all-time low, a nonstop where there
    wasn't one. Everything else waits for the summary, which compares each route with the last
    summary, so a fare that moved and came back isn't in it. Muted routes are in neither."""
    watches = {watch_key(w): w for w in cfg.get("watches", [])}
    trip_names = {t["id"]: t.get("name", "") for t in cfg.get("trips", [])}
    going = {}
    for t in cfg.get("trips", []):
        going[t["id"]] = trip_going([w for w in watches.values() if t["id"] in (w.get("trips") or [])], t)
    no_skip, onestop_off = skiplagged_off_keys(cfg), onestop_off_keys(cfg)
    stamp = now.isoformat(timespec="seconds")
    rules = {k: alert_rule(w, cfg, going) for k, w in watches.items()}
    buys = {k for k, w in watches.items() if w.get("book") and rules[k][0]}
    # Fares over time without the airlines an alert leaves out, for the alerts that do.
    skips = {k: off for k, (_, off) in rules.items() if off}
    kept = log_trails(read_log(), skips) if skips else {}

    def nonstop(key):
        """The route's cheapest nonstop after this check, with its airlines, times and flights."""
        f = fares.get(key)
        return (min(f["airlines"].values()) if f["airlines"] else None, f) if f else ((latest.get(key) or {}).get("price"), latest.get(key) or {})

    def without(key, f, off):
        """The same check's fares without those airlines."""
        if not off:
            return f
        return {**f, "airlines": {a: p for a, p in (f.get("airlines") or {}).items() if a not in off},
                "flights": [x for x in f.get("flights") or [] if x.get("airline") not in off]}

    def story(key, price):
        trail = list((kept if key in skips and price != nonstop(key)[0] else trails).get(key, []))
        if not trail or trail[-1][1] != price:
            trail.append([stamp, price])
        low = (latest.get(key) or {}).get("low") if price == nonstop(key)[0] else None
        return alerts.price_story(trail, price, low, now, LOCAL_TZ)

    def item(key, reason, fare, price, was=None, detail="", notes=(), book=None, **more):
        o, d, dep, ret, opts = split_key(key)
        w = watches[key]
        trip = next((i for i in trip_names if i in (w.get("trips") or [])), None)
        return {"key": key, "reason": reason, "fare": fare, "price": price, "was": was, "o": o, "d": d, "dep": dep, "opts": opts,
                "options": options_words(opts), "each": (parse_options(opts)["adults"] or adults) > 1,
                "trip": trip_names.get(trip, ""), "going": going[trip].get(key, True) if trip else True,
                "detail": detail, "notes": [n for n in notes if n], "book": book, "link": route_link(key),
                "story": story(key, price) if fare == "nonstop" else None, **more}

    def nonstop_facts(key, price, f):
        """(“JetBlue, leaving 6:00 AM or 7:30 AM”, booking link of the cheapest flight)"""
        airline = min(f["airlines"], key=f["airlines"].get) if f.get("airlines") else ""
        times = [time_label(t) for t in (f.get("times") or {}).get(airline, [])]
        shown = times[:3] + ([f"{len(times) - 3} other time{'s' if len(times) > 4 else ''}"] if len(times) > 3 else [])
        best = min((x for x in f.get("flights") or [] if x.get("flight") and x["price"] == price), key=lambda x: x["departs"], default=None)
        return (airline + (f", leaving {alerts._join(shown, 'or')}" if shown else ""),
                book_link(key, best["flight"], adults) if best else None)

    def onestop_facts(one, price):
        return (f"{one['airline']}, leaving {time_label(one['departs'])}, with a {layover_text(one['layover'])} stop in "
                f"{alerts.airport(one['via'], AIRPORT_NAMES)}", f"The nonstop is ${price}." if price else "")

    send_now = []
    for key, f in fares.items():
        w, before = watches.get(key), latest.get(key)
        if not w or w.get("muted"):
            continue
        price, _ = nonstop(key)
        (target, off), prev = rules[key], (before or {}).get("price")
        seen = (before or {}).get("last_seen_at")
        quiet = bool(price and prev is None and (before or {}).get("last_price") and seen
                     and now - datetime.fromisoformat(seen) < QUIET_RETURN)
        if quiet:  # back from a short GONE: compare with its last real fare, not as a new nonstop
            prev = before["last_price"]
        if off:  # only the other airlines count, for every right-away alert on this flight
            every, f = price, without(key, f, off)
            price = min(f["airlines"].values(), default=None)
            old = kept.get(key) or [[None, None]]
            gap = old[-1][1] is None and len(old) > 1 and now - datetime.fromisoformat(old[-1][0]) < QUIET_RETURN
            own = old[-2][1] if gap else old[-1][1]
        else:
            every, own = price, prev
        if price:
            low = (before or {}).get("low") or prev
            new_low = bool(cfg.get("alert_new_low", True) and low and price < low)
            under = bool(target and price < target and not (own and own < target))
            fresh = bool(before is not None and prev is None and before.get("checked_at"))
            if under or new_low or fresh:
                prev = own
                detail, book = nonstop_facts(key, price, f)
                send_now.append(item(key, "target" if under else "low" if new_low else "nonstop", "nonstop", price,
                                     prev if prev != price else None, detail, book=book, target=target or None, also_low=new_low,
                                     was_at=(seen if quiet else before.get("checked_at")) if before else None))
        one, was = f.get("onestop"), ((before or {}).get("onestop") or {}).get("price")
        if (target and onestop_shown(one, key, every, cfg, onestop_off) and not off & set(re.split(r"\s*(?:,|\+|/|&| and )\s*", one["airline"]))
                and one["price"] < target and (price or every) >= target
                and not (was and was < target)):
            detail, note = onestop_facts(one, price)
            send_now.append(item(key, "target", "1 stop", one["price"], was if was != one["price"] else None, detail, [note], target=target,
                                 was_at=(before or {}).get("onestop_checked_at")))

    # ---- the summary ----
    last = state.get("summary") or {}
    local = now.astimezone(LOCAL_TZ)
    last_at = datetime.fromisoformat(last["at"]) if last.get("at") else now - timedelta(hours=24)
    if not full or local.hour < SUMMARY_HOUR or (last.get("at") and last_at.astimezone(LOCAL_TZ).date() >= local.date()):
        return send_now, [], None, buys
    days = (local.date() - last_at.astimezone(LOCAL_TZ).date()).days
    since = "yesterday" if days <= 1 else nice_date(last_at.astimezone(LOCAL_TZ).date().isoformat())
    told = {}  # what's already been sent since then: the summary is for the rest
    for a in read_json(ALERTS, []):
        if a.get("kind") == "now" and datetime.fromisoformat(a["at"]) > last_at:
            for x in a.get("items", []):
                told.setdefault((x["key"], x["fare"]), x["price"])  # newest first
    told.update({(x["key"], x["fare"]): x["price"] for x in send_now})
    out, prices, repeats = [], {}, 0
    for key, w in watches.items():
        entry_, f = latest.get(key), fares.get(key) or {}
        price, facts = nonstop(key)
        one = f["onestop"] if "onestop" in f else (entry_ or {}).get("onestop")
        one = one if onestop_shown(one, key, price, cfg, onestop_off) else None
        skip = combined_hidden(f, entry_)
        skip = skip if cfg.get("skiplagged", True) and skip_shown(skip, key, price, cfg, no_skip) else None
        known = price or (entry_ or {}).get("last_price")  # a route that's gone for now keeps its last fare
        prices[key] = [known, one and one["price"], skip and skip["price"]]
        if w.get("muted") or not entry_ and key not in fares:
            continue
        trail = trails.get(key, [])
        if last.get("prices") is None:  # the first summary: compare with a day ago in the change log
            old = [next((p for at, p in reversed(trail) if datetime.fromisoformat(at) <= last_at), None), None, None]
        elif key in last["prices"]:
            old = last["prices"][key]
        else:
            continue  # added since the last summary: nothing to compare with
        moved = lambda a, b: bool(a and b and a != b and is_flagged(a, b, cfg))
        already = told.get((key, "nonstop")) == price
        lines = []
        if moved(old[0], price) and not already:
            detail, book = nonstop_facts(key, price, facts)
            dip = min((p for at, p in trail if p and datetime.fromisoformat(at) > last_at), default=None)
            at = next((at for at, p in trail if p == dip and datetime.fromisoformat(at) > last_at), None)
            when = at and datetime.fromisoformat(at).astimezone(LOCAL_TZ)
            note = f"It was briefly ${dip} around {when.hour % 12 or 12} {'AM' if when.hour < 12 else 'PM'} on {when:%b} {when.day}." if dip and dip <= .9 * price else ""
            lines.append(item(key, "drop" if price < old[0] else "up", "nonstop", price, old[0], detail, [note], book))
        elif moved(old[0], price):
            repeats += 1
        if one and moved(old[1], one["price"]) and one["price"] < old[1]:
            if told.get((key, "1 stop")) == one["price"]:
                repeats += 1
            else:
                detail, note = onestop_facts(one, price)
                lines.append(item(key, "drop", "1 stop", one["price"], old[1], detail, [detail + ".", note]))
        if skip and last.get("prices") is not None and (old[2] is None or (skip["price"] < old[2] and moved(old[2], skip["price"]))):
            passport = " International ticket: passport needed." if skip.get("international") else ""
            lines.append(item(key, "drop", "skiplagged", skip["price"], old[2], "", [
                f"{skip['airline']}, leaving {time_label(skip['departs'])}, on a ticket to {alerts.airport(skip['final'], AIRPORT_NAMES)}; get off at {split_key(key)[1]}.{passport}",
                f"The nonstop is ${price}." if price else ""]))
        if not lines:
            continue
        # One line per route: its nonstop if that dropped, else the best other drop; the rest as notes.
        lines.sort(key=lambda x: (x["reason"] == "up", x["fare"] != "nonstop", (x["price"] - x["was"]) if x["was"] else 0))
        main = lines[0]
        for x in lines[1:]:
            main["notes"].append(f"{'With 1 stop' if x['fare'] == '1 stop' else 'Skiplagged' if x['fare'] == 'skiplagged' else 'The nonstop'}: ${x['price']}"
                                 + (f", {alerts.change_words(x, since=since)}." if x["was"] else "."))
        out.append(main)
    return send_now, out, {"at": stamp, "prices": prices, "since": since, "repeats": repeats}, buys


def search(only_new=False, travel_day=False, backup=False, everything=False, picked=False):
    """Search fares, send alerts, and write this run's results to RESULTS.
    travel_day: the 15-minute check of routes departing today (Eastern), user's request:
    seats can open up during the day. Everything else stays on the hourly check."""
    if not CONFIG.exists():
        print("No config.json yet. Add flights on the web page first.")
        return 0
    if backup:  # scheduled and chained starts: only if no full check started in the last 55 minutes
        last_run = read_json(STATE, {}).get("last_run") or {}
        last = last_run.get("at")
        if last and not last_run.get("blocked") and datetime.now(timezone.utc) - datetime.fromisoformat(last) < BACKUP_IF_OLDER_THAN:
            print("The hourly check ran; nothing to do.")
            SKIPPED.write_text("1")  # tells the workflow not to start the next check (one chain only)
            return 0
    cfg = read_json(CONFIG, {})
    split_round_trips(cfg)  # saved with this check's results (merge repeats it on GitHub's newest copy)
    if travel_day:
        today = local_today().isoformat()
        recent = datetime.now(timezone.utc) - TRAVEL_DAY_SKIP_IF_CHECKED
        cfg = {**cfg, "watches": [w for w in cfg.get("watches", []) if w["depart"] == today]}
        if not cfg["watches"]:
            print("No routes departing today.")
            return 0
    latest = read_json(LATEST, {})
    state = read_json(STATE, {})
    adults = cfg.get("adults", 1)
    now = datetime.now(timezone.utc)
    stamp = now.isoformat(timespec="seconds")

    # If the last full check is old, checks were missed (GitHub or the tracker had trouble).
    # The message goes out once this check has finished, so it can say how this check went.
    health_alert = False
    gap_since = None
    alerts_out = []
    last_full = (state.get("last_run") or {}).get("at")
    if not only_new and not picked and not travel_day and last_full and now - datetime.fromisoformat(last_full) > HEALTH_STALE:
        last_alert = state.get("last_health_alert")
        if not last_alert or now - datetime.fromisoformat(last_alert) >= HEALTH_ALERT_EVERY:
            gap_since = datetime.fromisoformat(last_full)

    routes = build_searches(cfg)
    if picked:  # "Check these now": just those routes; like only_new, it isn't a full check
        only_new, keys = True, requested_keys()
        todo = [r for r in routes if key_of(*r) in keys]
        if not todo:
            print("None of the requested routes are tracked.")
            return 0
    elif only_new:
        todo = [r for r in routes if key_of(*r) not in latest]
    elif travel_day:
        # Every route departing today, including ones with no nonstops; skip any the hourly
        # check just looked at.
        todo = [r for r in routes if not (latest.get(key_of(*r)) or {}).get("checked_at")
                or datetime.fromisoformat(latest[key_of(*r)]["checked_at"]) < recent]
        if not todo:
            print("Today's routes were just checked.")
            return 0
    else:
        # Routes with no nonstop flights only need a daily look.
        # "Check now" (everything): also the routes with no nonstops that normally wait for their daily look.
        todo = [r for r in routes if everything or not dead_recently(latest.get(key_of(*r)), now)]
    # Round trips are also priced as two one-way tickets; those searches ride along.
    extras = set()
    for o, d, dep, ret, opts in todo:
        if ret:
            extras.add((o, d, dep, "", opts))
            extras.add((d, o, ret, "", back_opts(opts)))
    extras -= set(routes)
    searches = plan(sorted(set(todo) | extras))
    # Longest-unchecked first, so anything cut off by the time budget goes first next run.
    searches.sort(key=lambda s: min((latest.get(key_of(*r)) or {}).get("checked_at", "") for r in s[7]))
    print(f"{len(todo)} of {len(routes)} route/dates in {len(searches)} searches"
          f"{f' (plus {len(extras)} one-way legs for round trips)' if extras else ''}"
          f"{f'; {len(routes) - len(todo)} with no nonstops wait for their daily check' if not only_new and not travel_day and len(todo) < len(routes) else ''}"
          f"{f'; {len(routes) - len(todo)} just checked by the hourly run' if travel_day and len(todo) < len(routes) else ''}")

    started = time.monotonic()
    fares, errors, done, empty_streaks = {}, [], 0, {}
    empties = []  # (covered routes, label, i, expected flights) for searches that came back empty
    extra_errors = []  # 1-stop and skiplagged lookups Google refused; nonstop fares don't depend on them
    # Searches Google refused (Blocked, after run_search's quick retries) go to the end of the
    # list for one more try after a pause, since the refusals tend to come in short spells.
    queue = [(i, s, False) for i, s in enumerate(searches)]
    pos, paused = 0, False
    while pos < len(queue):
        i, s, second_try = queue[pos]
        pos += 1
        dep, ret, carry, checked, pax, origins, dests, covered = s
        if time.monotonic() - started > TIME_BUDGET_SECONDS:
            print(f"  Time budget reached; {len(queue) - pos + 1} searches left for next run.")
            break
        if second_try and not paused:
            paused = True
            print(f"  Trying {len(queue) - pos + 1} refused searches once more after a pause")
            time.sleep(random.uniform(*SECOND_TRY_PAUSE))
        elif pos > 1:
            time.sleep(3 + random.random() * 4)  # be gentle with Google
        bags = f" carry-on {carry} checked {checked}" if carry or checked else ""
        label = f"{','.join(origins)} -> {','.join(dests)} {dep}{' / ' + ret if ret else ''}{bags}"
        try:
            had_fares = any((latest.get(key_of(*r)) or {}).get("price") for r in covered)
            n = pax or adults  # route's own passenger count, or the Settings number
            itineraries = per_person(run_search(dep, ret, origins, dests, n, carry, checked,
                                     had_fares or len(covered) >= 10), n)
        except EmptyResults:
            done += 1
            empties.append((covered, label, i, True))
            continue
        except google_flights.Blocked as e:
            if not second_try:
                queue.append((i, s, True))
                log(f"  {label}: Google refused it; trying again at the end of the check",
                    f"  search {i + 1}: Google refused it; trying again at the end of the check")
                continue
            errors.append(f"{label}: {type(e).__name__}")
            log(f"  ERROR {label}: {e}", f"  ERROR in a search: {type(e).__name__}")
            continue
        except Exception as e:
            errors.append(f"{label}: {type(e).__name__}")
            log(f"  ERROR {label}: {e}", f"  ERROR in a search: {type(e).__name__}")
            continue
        done += 1
        if not itineraries:  # recorded after the loop, once we know whether Google blocked this check
            empties.append((covered, label, i, False))
            continue
        priced = 0
        for r in covered:
            fares[key_of(*r)] = f = fares_for(r, itineraries)
            priced += bool(f["airlines"]) and r not in extras
        log(f"  {label}: {len(itineraries)} flights, {priced} of {len([r for r in covered if r not in extras])} tracked routes have nonstops",
            f"  search {i + 1}: {len(itineraries)} flights, {priced} tracked routes with nonstops")

    blocked = done >= 3 and len(empties) > done * BLOCKED_SHARE
    if blocked:
        print(f"  Google blanked {len(empties)} of {done} searches: treating this check as blocked")
    today = local_today().isoformat()
    for covered, label, i, expected in empties:
        for r in covered:
            k = key_of(*r)
            if blocked and r[2] != today:
                continue  # keep the last real fares; no strike
            if not expected:
                fares[k] = fares_for(r, [])  # nothing expected (never had fares): no nonstops
                continue
            # Google sometimes sends an empty page by mistake, so routes that had fares aren't
            # marked "no nonstops" on the first empty result. After EMPTY_CHECKS_TO_ACCEPT empty
            # checks in a row they are (their flights are gone: sold out, canceled, departed).
            streak = (latest.get(k) or {}).get("empty_streak", 0) + 1
            if streak >= EMPTY_CHECKS_TO_ACCEPT:
                fares[k] = fares_for(r, [])
            else:
                empty_streaks[k] = streak
        log(f"  {label}: no flights returned", f"  search {i + 1}: no flights returned")
    if blocked:
        BLOCKED.write_text("1")

    legs = {k: fares.pop(k) for k in [key_of(*r) for r in extras] if k in fares}
    for key, f in fares.items():
        o, d, dep, ret, opts = split_key(key)
        if not ret:
            continue
        leg_of = lambda k: legs.get(k) or fares.get(k)  # a leg may also be a route you track
        out = leg_of(key_of(o, d, dep, "", opts))
        back = leg_of(key_of(d, o, ret, "", back_opts(opts)))
        if out and back and out["airlines"] and back["airlines"]:
            pick = lambda leg: min(leg["flights"], key=lambda x: x["price"]) if leg["flights"] else None
            po, pb = pick(out), pick(back)
            if po and pb:
                f["one_ways"] = {"out": po, "back": pb, "total": po["price"] + pb["price"]}

    if cfg.get("skiplagged", True):
        hidden_search(cfg, latest, fares, extra_errors, started, adults, stamp)
    onestop_search(cfg, latest, fares, extra_errors, started, adults, stamp)  # has its own on/off switch

    # Google's "bags unknown" mark on routes with no bags also covers airlines whose bags it can
    # price (United, Breeze). Keep it only for airlines it actually failed to price on a route
    # tracked with that bag, this run or before (remembered in state.json), e.g. Allegiant.
    unpriced = set(state.get("unpriced_bag_airlines", [])) | {
        a for f in fares.values() for a, what in (f.get("bagless") or {}).items() if what != "bag"}
    for f in fares.values():
        if f.get("bagless"):
            f["bagless"] = {a: w for a, w in f["bagless"].items() if w != "bag" or a in unpriced}
            if not f["bagless"]:
                del f["bagless"]

    # ---- alerts: what needs a look now, and the once-a-day summary of the rest (alerts.py) ----
    full = not only_new and not travel_day
    trails = log_trails(read_log()) if fares else {}
    now_items, summary_items, summary, buys = price_alerts(cfg, latest, state, fares, trails, now, adults, full and not blocked)
    names, page = AIRPORT_NAMES, PAGE_URL
    # Buy alerts: one push per route that crossed its price, with a button straight to that flight's
    # booking page (Google Flights -> the airline's own checkout).
    for it in [x for x in now_items if x["key"] in buys and x["reason"] == "target" and x["fare"] == "nonstop"]:
        text = (f"${it['price']} per person, under your ${it['target']:g} target. {alerts.long_date(it['dep'])}. {it['detail']}."
                "\nTap Book, pick the cheapest fare, Continue to the airline. Cancel free within 24 hours.")
        try:
            notify.send_push(f"Buy: {alerts.route([it], names, True)} is ${it['price']}", text,
                             buttons=([("Book", it["book"])] if it["book"] else []) + [("See route", it["link"])])
        except Exception as e:
            print(f"  buy push failed: {e}")

    # Price emails for one day (Eastern) share a Gmail conversation (user's request): same subject,
    # each one after the first a reply. The news itself is the first line of the email.
    day, price_email_day = local_today().isoformat(), None

    def day_thread():
        nonlocal price_email_day
        first = day not in (state.get("price_email_day"), price_email_day)
        price_email_day = day
        return (f"prices-{day}", f"Flight prices {nice_date(day)}", first)

    if now_items:
        groups = alerts.instant_order(alerts.cluster(now_items))
        title = alerts.subject(groups, names)
        alert = new_alert("now", title, items=[saved_item(x) for g in groups for x in g])
        alerts_out.append(alert)
        # Routes with one-click booking get their own BUY push above instead of a place in this one.
        rest = [g for g in ([x for x in g if x["key"] not in buys] for g in groups) if g]
        top = rest[0][0] if rest else None
        buttons = ([("Book", top["book"])] if top and top["book"] and len(rest) == 1 else []) + [("See alert", alert_link(alert))]
        notify.send(title, alerts.lines_now(groups, names, now) + f"\n\nAll fares: {page}",
                    html=alerts.html_now(groups, names, now, page, f"{page}#a=list", title), buttons=buttons, thread=day_thread(),
                    push=(alerts.subject(rest, names), alerts.lines_now(rest, names, now, links=False)) if rest else None)
    if summary_items:
        drops, ups = [x for x in summary_items if x["reason"] != "up"], [x for x in summary_items if x["reason"] == "up"]
        trips = [t.get("name", "") for t in cfg.get("trips", [])]
        title = alerts.summary_subject(drops, ups, names)
        alert = new_alert("summary", title, items=[saved_item(x) for x in summary_items])
        alerts_out.append(alert)
        text = alerts.lines_summary(drops, ups, trips, names, summary["since"], summary["repeats"])
        notify.send(title, f"{text}\n\nAll fares: {page}", buttons=[("See summary", alert_link(alert))], thread=day_thread(),
                    html=alerts.html_summary(drops, ups, trips, names, summary["since"], summary["repeats"], page, f"{page}#a=list", title),
                    push=(title, f"{len(drops)} fare{'s' if len(drops) != 1 else ''} went down and {len(ups)} went up since {summary['since']}."))

    # If most searches failed, Google is probably blocking us. Say so, but not every hour.
    attempted = done + len(errors)
    failure_alert = False
    if attempted and len(errors) >= max(1, attempted / 2):
        last = state.get("last_failure_alert")
        if not last or now - datetime.fromisoformat(last) >= FAILURE_ALERT_EVERY:
            text = f"{len(errors)} of {attempted} Google searches failed. Google may be blocking the free reader."
            alert = new_alert("searches", "Searches failing", text=text)
            alerts_out.append(alert)
            notify.send("Flight tracker: searches failing", text + "\n\n" + "\n".join(errors[:20]), click=alert_link(alert))
            failure_alert = True

    if gap_since:
        def when(t):
            t = t.astimezone(LOCAL_TZ)
            return f"{t:%a %b} {t.day} at {t.hour % 12 or 12}:{t:%M} {'AM' if t.hour < 12 else 'PM'}"
        hours = (now - gap_since).total_seconds() / 3600
        if blocked:
            outcome = ("This check finished, but Google blocked most of its searches, so many fares on the "
                       "page are still from before the gap. The next try is in about 15 minutes.")
        elif errors and len(errors) >= max(1, attempted / 2):
            outcome = f"This check finished, but {len(errors)} of {attempted} searches failed, so many fares are still old."
        else:
            outcome = (f"This check worked: {len(fares)} of {len(routes)} routes checked"
                       + (f", {len(errors)} searches failed." if errors else "."))
        text = (f"No price check finished between {when(gap_since)} and {when(now)} Eastern ({hours:.0f} hours), "
                f"so price changes during that time weren't alerted as they happened.\n\n"
                f"{outcome} Prices were compared with the last check before the gap, so "
                + ("anything under your target, at a new low or newly nonstop is in the alert sent with this check"
                   if now_items else "nothing new is under your target, at a new low or newly nonstop")
                + ". Other changes are in the daily summary."
                + "\n\nThe tracker can't see why checks stopped. Usually the PC that runs them was off, "
                "asleep or offline; otherwise they failed (the PC keeps a log in pc-check.log)."
                + f" You'll get this message at most every {HEALTH_ALERT_EVERY.seconds // 3600} hours.")
        title = f"Checks were missed for {hours:.0f} hours"
        alert = new_alert("missed", title, text=text)
        alerts_out.append(alert)
        notify.send(f"Flight tracker: {title.lower()}", f"{text}\n\nAll fares: {PAGE_URL}", click=alert_link(alert))
        health_alert = True

    RESULTS.write_text(json.dumps({
        "stamp": stamp, "fares": fares, "price_email_day": price_email_day, "summary": summary and {"at": summary["at"], "prices": summary["prices"]}, "unpriced_bag_airlines": sorted(unpriced), "failure_alert": failure_alert, "health_alert": health_alert,
        "empty_streaks": empty_streaks,
        "alerts": alerts_out,
        "last_run": {"at": stamp, "searched": len(fares), "total": len(routes), "searches": attempted,
                     # Routes with no nonstop flights are only looked at once a day; the page says so
                     # instead of making it look like they were skipped for lack of time.
                     "daily": len(routes) - len(todo), "errors": errors[:20], "extra_errors": len(extra_errors), "blocked": blocked,
                     "only_new": only_new or travel_day},  # travel-day checks don't replace the hourly summary
    }, sort_keys=True), encoding="utf-8")
    print(f"{len(now_items)} fares alerted now, {f'summary of {len(summary_items)}' if summary else 'no summary due'}, {len(errors)} errors"
          f"{f', {len(extra_errors)} 1-stop/skiplagged lookups refused' if extra_errors else ''}")
    return 0


TRAVEL_DAY_SKIP_IF_CHECKED = timedelta(minutes=10)


def dead_recently(entry_, now):
    """A route with no nonstop flights that was looked at within the last day. Routes that
    had fares before (no longer available) stay hourly, since flights can come back."""
    if not entry_ or entry_.get("price") is not None or not entry_.get("checked_at"):
        return False
    if entry_.get("low") or entry_.get("last_price"):
        return False
    return now - datetime.fromisoformat(entry_["checked_at"]) < DEAD_ROUTE_EVERY


def failed():
    """Run by pc_check.py when a check crashes: tell the user, at most every HEALTH_ALERT_EVERY."""
    state = read_json(STATE, {})
    now = datetime.now(timezone.utc)
    last = state.get("last_health_alert")
    if last and now - datetime.fromisoformat(last) < HEALTH_ALERT_EVERY:
        print("Failure already reported recently.")
        return 0
    run = "pc-check.log in the tracker's folder on the PC"
    text = (f"The hourly price check crashed, so fares weren't updated this time. It will try again "
            f"within the hour; you'll hear again only if it's still failing in {HEALTH_ALERT_EVERY.seconds // 3600} hours.")
    alert = new_alert("failed", "A check failed", text=text, details=run)
    save_alerts([alert])
    notify.send("Flight tracker: a check failed", f"{text}\n\nDetails: {run}", click=alert_link(alert))
    state["last_health_alert"] = now.isoformat(timespec="seconds")
    write_json(STATE, state)
    return 0


def day_moves(stamp, price, prev):
    """The nonstop fare's changes over the last 24 hours, as [time, price] points, plus the
    point in effect 24 hours ago. The page colors fares by it and marks fares that moved."""
    trail = list((prev or {}).get("moves") or
                 ([[prev["checked_at"], prev.get("price")]] if (prev or {}).get("checked_at") else []))
    if not trail or trail[-1][1] != price:
        trail.append([stamp, price])
    return last_day(trail, stamp)


def last_day(trail, stamp):
    cutoff = (datetime.fromisoformat(stamp) - timedelta(hours=24)).isoformat(timespec="seconds")
    before = [i for i, (at, _) in enumerate(trail) if at <= cutoff]
    return trail[before[-1]:] if before else trail


def utc(at):
    """Change-log times and the page's history_from times in one comparable form."""
    return datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat(timespec="seconds")


def replay(rows):
    """Walk the change log in order, yielding (row, key, that route's airline fares after the row).
    A row with an airline and no price = that airline dropped out; no airline and no price = no
    nonstops at all."""
    fares = defaultdict(dict)
    for row in rows:
        k = key_of(row["origin"], row["destination"], row["depart"], row["return"], row["options"])
        if not row["price"]:
            if row["airline"]:
                fares[k].pop(row["airline"], None)
            else:
                fares[k].clear()
        else:
            fares[k][row["airline"]] = int(float(row["price"]))
        yield row, k, fares[k]


def log_trails(rows, skips=None):
    """Each route key's cheapest nonstop over time, as [time, price] points where it changed.
    skips: {key: airlines to leave out}, and then only those routes."""
    trails = defaultdict(list)
    for row, k, fares in replay(rows):
        if skips is not None:
            if k not in skips:
                continue
            fares = {a: p for a, p in fares.items() if a not in skips[k]}
        cheapest = min(fares.values()) if fares else None
        at, t = utc(row["checked_at"]), trails[k]
        if t and t[-1][0] == at:
            t[-1][1] = cheapest  # several airlines logged in the same check
            if len(t) > 1 and t[-2][1] == cheapest:
                t.pop()
        elif not t or t[-1][1] != cheapest:
            t.append([at, cheapest])
    return trails


def last_fares(rows):
    """Each route key's airline fares as they last stood while it still had nonstops, for the
    "No Longer Available" detail on friend pages (the entry itself has no airlines by then)."""
    last = {}
    for row, k, fares in replay(rows):
        if fares:
            last[k] = dict(fares)
    return last


def read_log():
    return list(csv.DictReader(io.StringIO(vault.read_text(HISTORY) or "")))


def entry(stamp, f, prev=None):
    airlines = f["airlines"]
    cheapest = min(airlines, key=airlines.get) if airlines else ""
    e = {"checked_at": stamp, "airlines": airlines, "times": f.get("times", {}),
         "flights": f.get("flights", []), "price": airlines.get(cheapest), "airline": cheapest,
         "prev_price": (prev or {}).get("price")}  # the page colors the fare by this change
    # When fares disappear, remember the last fare and when it was seen ("No Longer Available").
    if e["price"] is not None:
        e["last_price"], e["last_seen_at"] = e["price"], stamp
    else:
        for k in ("last_price", "last_seen_at"):
            if (prev or {}).get(k) is not None:
                e[k] = prev[k]
        if (prev or {}).get("price") is not None and "last_price" not in e:
            e["last_price"], e["last_seen_at"] = prev["price"], prev.get("checked_at")
    e["moves"] = day_moves(stamp, e["price"], prev)
    lows = [p for p in ((prev or {}).get("low"), (prev or {}).get("price"), e["price"]) if p]
    if lows:
        e["low"] = min(lows)  # lowest fare seen since tracking started
    if f.get("bagless"):
        e["bagless"] = f["bagless"]  # airlines whose bag fee Google couldn't add to the fare
    if f.get("one_ways"):
        e["one_ways"] = f["one_ways"]
    # A skiplagged pass that didn't run this time keeps its last result.
    for stops in (1, 2):
        k = f"hidden{stops}"
        if k in f:
            checked_at, h = stamp, f[k]
        else:
            checked_at, h = (prev or {}).get(f"{k}_checked_at"), (prev or {}).get(k)
        if checked_at:
            e[f"{k}_checked_at"] = checked_at
        if h:
            e[k] = h
    for k in ("onestop", "onestop_checked_at"):
        if k in f:
            e[k] = f[k]
        elif "onestop_checked_at" not in f and (prev or {}).get(k) is not None:
            e[k] = prev[k]  # this run didn't look; keep what we had
    for k in ("onestop_tried_at", "hidden1_tried_at", "hidden2_tried_at"):
        if f.get(k) or (prev or {}).get(k):
            e[k] = f.get(k) or prev[k]
    if e.get("onestop") and datetime.fromisoformat(stamp) - datetime.fromisoformat(e.get("onestop_checked_at") or "2000-01-01T00:00:00+00:00") > ONESTOP_KEEP:
        del e["onestop"]
    if (e.get("onestop") or {}).get("layover", 0) > MAX_LAYOVER_MINUTES:
        del e["onestop"]  # saved before the limit
    hidden = combined_hidden(f, prev)
    if hidden:
        e["hidden"] = hidden
    return e


def trip_going(legs, trip=None):
    """{watch key: True if "Going"}. The trip says which way Going is (trip["going"]:
    "from_fl" leaving Florida, "to_fl" heading to Florida); otherwise legs that start on the
    same side (Florida or not) as the trip's earliest leg are Going. Round trips count as Going."""
    if not legs:
        return {}
    way = (trip or {}).get("going")
    if way in ("from_fl", "to_fl"):
        side = way == "from_fl"
    else:
        side = min(legs, key=lambda w: (w["depart"], w["origin"]))["origin"] in FLORIDA
    return {watch_key(w): bool(w.get("return")) or (w["origin"] in FLORIDA) == side for w in legs}


def google_link(w, adults, max_stops=0):
    o = parse_options(options_code(w))
    tfs = google_flights.build_tfs(w["depart"], [w["origin"]], [w["dest"]], w.get("return", ""),
                                   o["adults"] or adults, o["carry_on"], o["checked"], max_stops)
    return f"{google_flights.URL}/search?" + urllib.parse.urlencode({"tfs": tfs, "hl": "en", "curr": "USD"})


def trip_key(t):
    k = t["share"]["key"]
    return base64.urlsafe_b64decode(k + "=" * (-len(k) % 4))


def trip_legs(cfg, latest, t, trails):
    """The trip's route/dates (today on) as the friend page and friend emails show them."""
    today = local_today().isoformat()
    adults = cfg.get("adults", 1)
    no_skip = skiplagged_off_keys(cfg)
    onestop_off = onestop_off_keys(cfg)
    legs = [w for w in cfg.get("watches", []) if t["id"] in (w.get("trips") or []) and w["depart"] >= today]
    going = trip_going(legs, t)
    out = []
    for w in legs:
        k = watch_key(w)
        e = latest.get(k) or {}
        leg = {"key": k, "o": w["origin"], "d": w["dest"], "dep": w["depart"], "ret": w.get("return", ""),
               "opts": options_label(options_code(w)), "going": going.get(k, True),
               "checked_at": e.get("checked_at"), "price": e.get("price"), "airline": e.get("airline"),
               "times": (e.get("times") or {}).get(e.get("airline"), []),
               "airlines": e.get("airlines") or {}, "airline_times": e.get("times") or {},
               "flights": e.get("flights") or [], "moves": e.get("moves") or [],
               "history": [p for p in trails.get(k, []) if p[0] <= (e.get("checked_at") or "9999")],
               "low": e.get("low"), "last_price": e.get("last_price"), "link": google_link(w, adults), "link1": google_link(w, adults, 1),
               "pax": parse_options(options_code(w))["adults"] or adults,
               "bagless": e.get("bagless") or {},
               "onestop": e.get("onestop") if onestop_shown(e.get("onestop"), k, e.get("price"), cfg, onestop_off) else None}
        h = e.get("hidden")
        if t.get("skiplagged") and cfg.get("skiplagged", True) and skip_shown(h, k, e.get("price"), cfg, no_skip):
            leg["skip"] = {x: h.get(x) for x in ("price", "airline", "departs", "final", "via", "stops", "international")}
        out.append(leg)
    return out


def shared_trips(cfg):
    return [t for t in cfg.get("trips", []) if (t.get("share") or {}).get("id") and t["share"].get("key")]


def write_trip_pages(cfg, latest, log_rows):
    """For every shared trip, docs/t/<share id>.json: that trip's fares only, AES-256-GCM with
    the trip's own key. The key is only in config.json (encrypted) and in the link the user
    shares (after the #, which browsers never send to a server). Files of trips no longer
    shared are deleted, so old links stop working."""
    trips = shared_trips(cfg)
    TRIP_PAGES.mkdir(parents=True, exist_ok=True)
    keep = set()
    if trips:
        trails, lastf = log_trails(log_rows), last_fares(log_rows)
        for t in trips:
            snap = {"v": 1, "name": t.get("name", ""), "person": t.get("person", ""),
                    "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "skiplagged": bool(t.get("skiplagged")), "legs": trip_legs(cfg, latest, t, trails),
                    "names": {},
                    "car": t.get("car"),  # rental car cost, for the round-trip total
                    "signup": cfg.get("signup_topic")}  # where the page's "Email me updates" form posts (see friends.py)
            snap["names"] = {c: AIRPORT_NAMES[c] for leg in snap["legs"] for c in (leg["o"], leg["d"]) if c in AIRPORT_NAMES}
            for leg in snap["legs"]:  # gone fares: each airline's last fare before they went
                if leg["price"] is None and lastf.get(leg["key"]):
                    leg["last_airlines"] = lastf[leg["key"]]
            iv = os.urandom(12)
            box = {"v": 1, "iv": base64.b64encode(iv).decode(),
                   "data": base64.b64encode(AESGCM(trip_key(t)).encrypt(iv, json.dumps(snap).encode(), None)).decode()}
            name = re.sub(r"[^a-z0-9]", "", t["share"]["id"].lower())
            (TRIP_PAGES / f"{name}.json").write_text(json.dumps(box), encoding="utf-8")
            keep.add(f"{name}.json")
    for f in TRIP_PAGES.glob("*.json"):
        if f.name not in keep:
            f.unlink()
    print(f"  trip pages: {len(keep)} shared")


ARCHIVE_FIELDS = {"checked_at", "price", "airline", "airlines", "times", "last_price", "last_seen_at", "low"}


def archive_past_dates(cfg, latest, rows):
    """Before a passed travel date is dropped, keep its routes in ARCHIVE (user: "a way to find
    the archived tracking info"): each route's settings, its last saved state and the change-log
    rows for that date. Kept until deleted by hand."""
    today = local_today().isoformat()
    past = defaultdict(lambda: {"watches": {}, "latest": {}, "history": []})
    for w in cfg.get("watches", []):
        if w["depart"] < today:
            past[w["depart"]]["watches"][watch_key(w)] = w
    for k, e in latest.items():
        if split_key(k)[2] < today:
            past[split_key(k)[2]]["latest"][k] = e
    for r in rows:
        if len(r) > 3 and r[3] < today:
            past[r[3]]["history"].append(r)
    if not past:
        return
    archive = read_json(ARCHIVE, {})
    names = {t["id"]: t.get("name", "") for t in cfg.get("trips", [])}
    for day, p in past.items():
        # Routes no longer in config (stopped, or dropped by the page) still get a card.
        for k in p["latest"]:
            if k not in p["watches"]:
                o, d, dep, ret, opts = split_key(k)
                opt = parse_options(opts)
                p["watches"][k] = {"origin": o, "dest": d, "depart": dep, "return": ret,
                                   **{f: v for f, v in opt.items() if v and not (f == "time_to" and v == 24)}}
        a = archive.setdefault(day, {"watches": [], "latest": {}, "history": [], "trips": {}})
        have = {watch_key(w) for w in a["watches"]}
        a["watches"] += [w for k, w in p["watches"].items() if k not in have]
        a["latest"].update(p["latest"])
        a["history"] += [r for r in p["history"] if r not in a["history"]]
        a["trips"].update({i: names[i] for w in a["watches"] for i in w.get("trips", []) if i in names})
        a["archived_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        print(f"  archived {day}: {len(a['watches'])} routes, {len(a['history'])} log rows")
    # Only what the page's Archived view shows (per-flight lists and 24-hour trails made the
    # file grow by ~170 KB a day, and the page downloads all of it). Older dates too.
    for a in archive.values():
        a["latest"] = {k: {f: v for f, v in e.items() if f in ARCHIVE_FIELDS} for k, e in a["latest"].items()}
    write_json(ARCHIVE, archive)


def split_round_trips(cfg):
    """Round trips are tracked as their two one-way legs (user: "they should be found one way"),
    so the legs can be matched up any way. Replaces each round trip in config.json with an
    outbound leg (same bags, passengers and time window) and a return leg (same bags and
    passengers), both in the round trip's trips. A round trip's price alert is for the whole trip,
    so it isn't copied. Returns True if config.json changed."""
    rts = [w for w in cfg.get("watches", []) if w.get("return")]
    if not rts:
        return False
    keep = [w for w in cfg["watches"] if not w.get("return")]
    by_key = {watch_key(w): w for w in keep}
    for w in rts:
        bags = {f: w[f] for f in ("carry_on", "checked", "adults") if w.get(f)}
        out = {"origin": w["origin"], "dest": w["dest"], "depart": w["depart"], "return": "", **bags}
        if w.get("time_from") is not None:
            out["time_from"], out["time_to"] = w["time_from"], w.get("time_to", 24)
        back = {"origin": w["dest"], "dest": w["origin"], "depart": w["return"], "return": "", **bags}
        for leg in (out, back):
            have = by_key.get(watch_key(leg))
            if have is None:
                have = by_key[watch_key(leg)] = leg
                keep.append(leg)
            if w.get("trips"):
                have["trips"] = sorted(set(have.get("trips") or []) | set(w["trips"]))
    print(f"  split {len(rts)} round trips into one-way legs ({len(keep) - (len(cfg['watches']) - len(rts))} new)")
    cfg["watches"] = keep
    vault.write_text(CONFIG, json.dumps(cfg, indent=2) + "\n")
    return True


def drop_past_dates(cfg):
    """Remove flights whose departure date has passed (Eastern time) from config.json, along with
    past per-date switches, so it doesn't keep growing. (Their change-log rows are dropped in
    merge.) Git history still has them."""
    today = local_today().isoformat()
    watches = [w for w in cfg.get("watches", []) if w["depart"] >= today]
    changed = len(watches) != len(cfg.get("watches", []))
    for f in ("skiplagged_off_dates", "onestop_off_dates"):
        if f in cfg:
            off = [d for d in cfg[f] if d >= today]
            changed |= off != cfg[f]
            cfg[f] = off
    if cfg.get("date_alerts"):
        days = {k: v for k, v in cfg["date_alerts"].items() if k[:10] >= today}
        changed |= days != cfg["date_alerts"]
        cfg["date_alerts"] = days
        if cfg.get("date_alert_skip"):
            cfg["date_alert_skip"] = {k: v for k, v in cfg["date_alert_skip"].items() if k in days}
    if changed:
        print(f"  dropping {len(cfg.get('watches', [])) - len(watches)} past route/dates")
        cfg["watches"] = watches
        vault.write_text(CONFIG, json.dumps(cfg, indent=2) + "\n")


def merge():
    """Apply RESULTS to the newest data files. Safe to repeat after re-syncing with GitHub."""
    if not RESULTS.exists():
        return 0
    res = json.loads(RESULTS.read_text(encoding="utf-8"))
    DATA.mkdir(exist_ok=True)
    cfg = read_json(CONFIG, {})
    split_round_trips(cfg)  # a round trip saved from an older copy of the page meanwhile
    latest = read_json(LATEST, {})
    state = read_json(STATE, {})
    stamp = res["stamp"]

    rows = []
    for key, f in res["fares"].items():
        prev = latest.get(key)
        if prev and prev.get("checked_at", "") > stamp:
            continue  # a newer check already saved this route
        origin, dest, depart, ret, opts = split_key(key)
        before = (prev or {}).get("airlines", {})
        # Log only what changed: new or re-priced airlines, or "no nonstops" when that starts.
        for airline, price in sorted(f["airlines"].items()):
            if before.get(airline) != price:
                rows.append([stamp, origin, dest, depart, ret, price, airline, opts])
        if f["airlines"]:  # an airline that dropped out while others still fly: logged with no price
            for airline in sorted(set(before) - set(f["airlines"])):
                rows.append([stamp, origin, dest, depart, ret, "", airline, opts])
        if not f["airlines"] and (prev is None or before):
            rows.append([stamp, origin, dest, depart, ret, "", "", opts])
        latest[key] = entry(stamp, f, prev)
    for key, streak in res.get("empty_streaks", {}).items():
        if key in latest and latest[key].get("checked_at", "") <= stamp:
            latest[key]["empty_streak"] = streak  # entry() above starts every new result at 0

    # The change log, read once: archive past dates from it, add this run's rows, drop past dates.
    text = vault.read_text(HISTORY)
    log_rows = list(csv.reader(io.StringIO(text))) if text else [HISTORY_HEADER]
    archive_past_dates(cfg, latest, log_rows[1:])  # before past dates leave latest, config and the change log
    # Forget routes/dates no longer tracked (stopped on the web page, or in the past).
    wanted = {key_of(*r) for r in build_searches(cfg)}
    latest = {k: v for k, v in latest.items() if k in wanted}

    today = local_today().isoformat()
    log_rows = log_rows[:1] + [r for r in log_rows[1:] + [[str(x) for x in r] for r in rows] if len(r) > 3 and r[3] >= today]
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerows(log_rows)
    vault.write_text(HISTORY, out.getvalue())
    save_alerts(res.get("alerts", []))
    drop_past_dates(cfg)
    # The sign-up relay for shared trip pages' "Email me updates" (friends.py). The page creates it
    # when a trip is first shared; this covers trips shared from an older copy of the page.
    if any((t.get("share") or {}).get("id") for t in cfg.get("trips", [])) and not cfg.get("signup_topic"):
        cfg["signup_topic"] = "trip-signup-" + os.urandom(12).hex()
        vault.write_text(CONFIG, json.dumps(cfg, indent=2) + "\n")
    log_dicts = [dict(zip(log_rows[0], r)) for r in log_rows[1:]]
    write_trip_pages(cfg, latest, log_dicts)
    # What each fare means against the route's history, for the page's review list.
    trails, at = log_trails(log_dicts), datetime.now(timezone.utc)
    for k, e in latest.items():
        e["story"] = alerts.price_story(trails.get(k, []), e.get("price"), e.get("low"), at, LOCAL_TZ)
    write_json(LATEST, latest)

    if res.get("unpriced_bag_airlines"):
        state["unpriced_bag_airlines"] = res["unpriced_bag_airlines"]
    if res.get("summary"):
        state["summary"] = res["summary"]  # what the next summary compares with
    if res.get("price_email_day"):
        state["price_email_day"] = res["price_email_day"]  # later price emails that day join its thread
    if res["failure_alert"]:
        state["last_failure_alert"] = stamp
    if res.get("health_alert"):
        state["last_health_alert"] = stamp
    # A quick "new flights only" run shouldn't replace the last full check's summary.
    if not res["last_run"]["only_new"] or not state.get("last_run"):
        state["last_run"] = res["last_run"]
    write_json(STATE, state)
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    only_new = "--new" in sys.argv
    if cmd == "search":
        sys.exit(search(only_new, travel_day="--today" in sys.argv, backup="--backup" in sys.argv, everything="--all" in sys.argv, picked="--picked" in sys.argv))
    if cmd == "merge":
        sys.exit(merge())
    if cmd == "failed":
        sys.exit(failed())
    search(only_new)
    sys.exit(merge())
