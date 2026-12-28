"""How the hourly update reads and looks: the email and push wording.

It states facts only (user's rule: no opinions on what's a good price): the fare, how much it
changed, how it compares with a price the user typed, and the lowest since tracking began.

tracker.py decides what goes in. Every line is a dict ("item"):
  key, reason  "target" (dropped under the user's price) | "down" | "up" | "nonstop" (a nonstop where
               there wasn't one) | "backup" (a backup that now saves enough)
  fare         "nonstop" | "1 stop" | "skiplagged"
  price, was, target (the user's price), saves (a backup: dollars under the first choice)
  o, d, dep, opts, options (words), trip, going, role ("first" | "backup")
  detail       "JetBlue, leaving 6:00 AM or 7:30 AM"
  lowest_since "Dec 8" when it's the lowest fare since tracking began then
  notes        extra sentences
  book, link   web addresses (book may be None)
"""
import html
from datetime import date, datetime

SHORT = {"JFK": "JFK", "LGA": "LaGuardia"}
PUSH_BYTES = 3300  # ntfy takes 4 KB; the rest is counted instead of cut off mid-line


def day(at, tz):
    d = datetime.fromisoformat(at).astimezone(tz)
    return f"{d:%b} {d.day}"


def price_facts(trail, price, low, tz):
    """{low, high, since}: the lowest and highest fare since tracking began, and when that was.
    trail: [[time, cheapest nonstop or None], ...], oldest first; low: the lowest ever saved."""
    if not price:
        return None
    seen = [p for _, p in trail if p] + [price] + ([low] if low else [])
    return {"low": min(seen), "high": max(seen), "since": day(trail[0][0], tz) if trail else None}


# ---- words ----------------------------------------------------------------------

def join(words, last="and"):
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} {last} {words[-1]}"


def airport(code, names):
    return SHORT.get(code) or names.get(code) or code


def route(it, names):
    return f"{airport(it['o'], names)} to {airport(it['d'], names)}"


def long_date(iso):
    d = date.fromisoformat(iso)
    return f"{d:%A, %B} {d.day}"


def short_date(iso):
    d = date.fromisoformat(iso)
    return f"{d:%a, %b} {d.day}"


def change_words(it):
    if not it.get("was") or it["was"] == it["price"]:
        return ""
    n = it["price"] - it["was"]
    return f"{'up' if n > 0 else 'down'} ${abs(n)}"


def price_words(it):
    """How the fare compares with the price the user typed."""
    if not it.get("target"):
        return ""
    n = it["price"] - it["target"]
    return f"${abs(n):g} {'over' if n > 0 else 'under'} your ${it['target']:g}" if n else f"exactly your ${it['target']:g}"


def options_of(it):
    """"Carry-on included, 4 people"; without the bags when a note says their price is missing."""
    parts = [x for x in (it["options"] or "").split(", ") if x and not ("included" in x and any("not included" in n for n in it["notes"]))]
    text = ", ".join(parts)
    return text[:1].upper() + text[1:]


def fact_words(it):
    """Everything after the price and its change, as short sentences."""
    return [x for x in (
        "New nonstop." if it["reason"] == "nonstop" else "",
        f"${it['saves']} less than your first choice." if it.get("saves") else "",
        price_words(it) + "." if it.get("target") else "",
        f"Lowest since you started tracking on {it['lowest_since']}." if it.get("lowest_since") else "") if x]


def headline(items, names):
    """The news in one line: a fare that just dropped under the user's price, else a first choice, cheapest."""
    it = min(items, key=lambda x: (x["reason"] != "target", x["role"] != "first", x["reason"] == "up", x["price"]))
    fare = f" {it['fare']}" if it["fare"] != "nonstop" else ""
    what = price_words(it) if it["reason"] == "target" else change_words(it) or ("new nonstop" if it["reason"] == "nonstop" else "")
    return (f"{'' if it['role'] == 'first' else 'Backup, '}{route(it, names)}, {short_date(it['dep'])}: ${it['price']}{fare}" + (f", {what}" if what else "")
            + (f" (+{len(items) - 1} more change{'s' if len(items) > 2 else ''})" if len(items) > 1 else ""))


# ---- order --------------------------------------------------------------------------

def sections(items, trips):
    """[(trip name or "", [(direction or "", date, first choices, backups)])]. Trips in the page's order,
    going before returning, then by date; flights in no trip last. Cheapest first (user's choice)."""
    out = []
    for name in [t for t in dict.fromkeys(trips) if t and any(x["trip"] == t for x in items)] + [""]:
        mine = [x for x in items if x["trip"] == name]
        if not mine:
            continue
        parts = []
        for back, dep in sorted({(not x["going"], x["dep"]) for x in mine}):
            here = sorted((x for x in mine if x["dep"] == dep and x["going"] != back), key=lambda x: x["price"])
            parts.append(("" if not name else "Returning" if back else "Going", dep,
                          [x for x in here if x["role"] == "first"], [x for x in here if x["role"] != "first"]))
        out.append((name, parts))
    return out


def in_order(items, trips):
    return [x for _, parts in sections(items, trips) for _, _, a, b in parts for x in a + b]


# ---- plain text (push, and the email's text version) -----------------------------------

def lines(items, trips, names, short=False):
    """short: the push, which leaves out times and stops before ntfy's size limit."""
    out, left, size = [], 0, 0

    def add(text, flights=0):
        nonlocal left, size
        size += len(text.encode("utf-8")) + 1
        if short and (left or size > PUSH_BYTES):
            left += flights
        else:
            out.append(text)

    for name, parts in sections(items, trips):
        add(("\n" if out else "") + (name or ("Not in a trip" if any(trips) else "Flights")).upper())
        for label, dep, firsts, backups in parts:
            add(f"{label + ' · ' if label else ''}{short_date(dep) if short else long_date(dep)}")
            for it in firsts + backups:
                fare = f" {it['fare']}" if it["fare"] != "nonstop" else ""
                change = change_words(it)
                head = (f"{'  Backup, ' if it['role'] != 'first' else '  '}{route(it, names)}: ${it['price']}{fare}{', ' + change if change else ''}")
                more = fact_words(it) + ([] if short else ([options_of(it) + "."] if options_of(it) else [])
                                         + ([it["detail"] + "."] if it["detail"] else [])) + [n for n in it["notes"] if not short or "not included" in n]
                add(head + ". " + " ".join(more) if more else head, 1)
    if left:
        out.append(f"and {left} more change{'s' if left > 1 else ''}")
    return "\n".join(out)


# ---- email (inline styles and tables: Gmail drops most other styling) ---------------------

INK, MUTED, LINE, UP, DOWN, BLUE, SHADE = "#1c1c1e", "#6b6b70", "#e4e2dc", "#b42318", "#067647", "#2754c5", "#f6f5f2"
FONT = "font-family:-apple-system,'Segoe UI',Roboto,Arial,sans-serif"
e = html.escape


def _small(text, more=""):
    return f'<div style="font-size:13px;line-height:19px;color:{MUTED};{more}">{text}</div>'


def _change(it):
    """The small colored arrow (user's choice): green down, red up."""
    words = change_words(it)
    if not words:
        return ""
    up = it["price"] > it["was"]
    return (f'<div style="font-size:12px;line-height:17px;font-weight:400;color:{MUTED}"><span style="color:{UP if up else DOWN}">{"▲" if up else "▼"}</span> {words}</div>')


def _row(it, names):
    backup = it["role"] != "first"
    links = (f'<a href="{e(it["book"], True)}" style="color:{BLUE}">Book</a> · ' if it["book"] else "") + \
        f'<a href="{e(it["link"], True)}" style="color:{BLUE}">See route</a>'
    facts = fact_words(it)
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-top:1px solid {LINE}"><tr>'
            f'<td valign="top" style="padding:9px 0"><div style="font-size:15px;line-height:21px;font-weight:{400 if backup else 600};color:{INK}">{e(route(it, names))}</div>'
            + (_small(e(" ".join(facts)), f"color:{INK}") if facts else "")
            + _small(" · ".join(e(x) for x in (options_of(it), it["detail"]) if x))
            + "".join(_small(e(n)) for n in it["notes"]) + _small(links, "margin-top:3px")
            + f'</td><td valign="top" align="right" style="padding:9px 0 9px 12px;white-space:nowrap;font-size:{17 if backup else 20}px;line-height:24px;font-weight:600;color:{INK}">'
            f'${it["price"]}' + (f'<div style="font-size:12px;line-height:16px;font-weight:400;color:{MUTED}">{e(it["fare"])}</div>' if it["fare"] != "nonstop" else "")
            + _change(it) + "</td></tr></table>")


def html_update(items, trips, names, page, review, title):
    """title: the news in one line, first, so it shows in the inbox preview (the subject is only the day)."""
    cards = []
    for name, parts in sections(items, trips):
        body = [f'<div style="font-size:17px;font-weight:600;margin:0 0 2px">{e(name or ("Not in a trip" if any(trips) else "Flights"))}</div>']
        for label, dep, firsts, backups in parts:
            body.append(_small(e(f"{label + ' · ' if label else ''}{long_date(dep)}"), f"margin:14px 0 6px;font-weight:600;color:{INK}"))
            body += [_row(x, names) for x in firsts]
            if backups:
                body.append(f'<div style="background:{SHADE};border-radius:8px;padding:6px 10px 0;margin-top:4px">{_small("Backup", "padding-bottom:4px")}'
                            + "".join(_row(x, names) for x in backups) + "</div>")
        cards.append(f'<div style="border:1px solid {LINE};border-radius:12px;padding:14px 16px;margin:0 0 12px">{"".join(body)}</div>')
    foot = (f'Prices are per person. <a href="{e(review, True)}" style="color:{BLUE}">See this update on the page</a> · '
            f'<a href="{e(page, True)}" style="color:{BLUE}">All fares</a>')
    return (f'<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"></head><body style="margin:0;padding:0">'
            f'<div style="max-width:560px;margin:0 auto;padding:12px;{FONT};color:{INK}">'
            f'<div style="font-size:16px;line-height:22px;font-weight:600;margin:0 0 12px">{e(title)}</div>{"".join(cards)}'
            f'<div style="font-size:12px;line-height:18px;color:{MUTED};padding:8px 4px">{foot}</div></div></body></html>')
