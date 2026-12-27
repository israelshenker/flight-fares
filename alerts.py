"""How price alerts read and look: price context ("the lowest since Dec 15; usually $140-$190"),
merging the same drop at several airports into one line, and the email / push wording.

tracker.py decides what goes in. Every alert line is a dict ("item"):
  key, reason  "target" (under the route's alert price) | "low" (new all-time low) | "nonstop"
               (a nonstop where there wasn't one) | "drop" | "up"
  fare         "nonstop" | "1 stop" | "skiplagged"
  price, was, was_at, target
  o, d, dep, opts, options (words), trip, going
  detail       "JetBlue, leaving 6:00 AM or 7:30 AM"
  story        price_story() of the route's nonstop fare (None for other fares)
  notes        extra sentences
  book, link   web addresses (book may be None)
"""
import html
from datetime import date, datetime, timedelta

SHORT = {"JFK": "JFK", "LGA": "LaGuardia"}
LONG = {"JFK": "New York (JFK)", "LGA": "New York (LaGuardia)"}
STORY_MIN = timedelta(days=3)      # less history than this: no "usually"
SINCE_MIN = timedelta(days=2)      # "lowest since yesterday" isn't worth saying
UPS_SHOWN = 12                     # price increases listed in the summary; the rest are counted
REASON_ORDER = {"target": 0, "low": 1, "nonstop": 2, "drop": 3, "up": 4}


# ---- price context ----------------------------------------------------------

def _day(at, tz):
    d = datetime.fromisoformat(at).astimezone(tz)
    return f"{d:%b} {d.day}"


def price_story(trail, price, low, now, tz):
    """What the route's history says about `price`. trail: [[time, cheapest nonstop or None], ...],
    oldest first; low: the lowest fare ever saved for the route. Returns
    {text, good, low, high, usual: [from, to] or None}, or None without a price."""
    if not price:
        return None
    spells = []  # (start, end, price)
    for i, (at, p) in enumerate(trail):
        end = datetime.fromisoformat(trail[i + 1][0]) if i + 1 < len(trail) else now
        spells.append((datetime.fromisoformat(at), end, p))
    while spells and spells[-1][2] == price:  # the current price's own stretch isn't "before"
        spells.pop()
    past = [s for s in spells if s[2]]
    seen = [s[2] for s in past] + [price] + ([low] if low else [])
    lowest, highest = min(seen), max(seen)

    usual = None
    timed = [(p, (e - s).total_seconds()) for s, e, p in past]
    here = trail and trail[-1][1] == price
    if here:
        timed.append((price, (now - datetime.fromisoformat(trail[-1][0])).total_seconds()))
    total = sum(t for _, t in timed)
    if total >= STORY_MIN.total_seconds():  # the middle half of the time, by price
        timed.sort()

        def at_share(share):
            run = 0
            for p, t in timed:
                run += t
                if run >= share * total:
                    return p
            return timed[-1][0]
        usual = [at_share(.25), at_share(.75)]

    high = bool(usual and price > usual[1])
    parts = []
    before_low = min([s[2] for s in past] + ([low] if low and low < price else []), default=None)
    if before_low is not None:
        if price < before_low:
            parts.append("the lowest yet")
        elif price == before_low:
            parts.append("matches the lowest yet")
        else:
            last = next((s for s in reversed(past) if s[2] <= price), None)
            if last and not high and now - last[1] >= SINCE_MIN and any(s[2] > price for s in past):
                parts.append(f"the lowest since {_day(last[1].isoformat(), tz)}")
    if usual:
        around = f"${usual[0]}" + (f"–${usual[1]}" if usual[1] != usual[0] else "")
        parts.append(f"higher than the usual {around}" if high else f"usually {around}")
    good = bool((usual and price < usual[0]) or (before_low is not None and price <= before_low))
    text = "; ".join(parts)
    return {"text": text[:1].upper() + text[1:], "good": good, "low": lowest, "high": highest, "usual": usual}


# ---- the same news at several airports ----------------------------------------

def cluster(items):
    """Lists of items that are the same news on one date: same options and trip, one airport in
    common, and (for price moves) about the same change. Cheapest first in each list."""
    out = []
    for it in sorted(items, key=lambda x: x["price"]):
        for group in out:
            a = group[0]
            if (all(a[f] == it[f] for f in ("dep", "opts", "trip", "going", "reason", "fare"))
                    and (a["o"] == it["o"] or a["d"] == it["d"]) and _same_move(a, it)):
                # Everything in a list shares the same airport, so it can be named once.
                if all(x["d"] == it["d"] for x in group) or all(x["o"] == it["o"] for x in group):
                    group.append(it)
                    break
        else:
            out.append([it])
    return out


def _same_move(a, b):
    if not a.get("was") or not b.get("was"):  # new nonstops: about the same price
        return not a.get("was") and not b.get("was") and abs(a["price"] - b["price"]) <= .25 * a["price"]
    x, y = a["was"] - a["price"], b["was"] - b["price"]
    return x * y > 0 and abs(x - y) <= max(10, .25 * max(abs(x), abs(y)))


# ---- words ----------------------------------------------------------------------

def _join(words, last="and"):
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} {last} {words[-1]}"


def airport(code, names, short=False):
    return (SHORT if short else LONG).get(code) or names.get(code) or code


def route(group, names, short=False):
    """"Newark to Fort Lauderdale"; several airports: "Newark, JFK or LaGuardia to Fort Lauderdale"."""
    side = lambda f: list(dict.fromkeys(airport(x[f], names, short or len(group) > 1) for x in group))
    return f"{_join(side('o'), 'or')} to {_join(side('d'), 'or')}"


def long_date(iso):
    d = date.fromisoformat(iso)
    return f"{d:%A, %B} {d.day}"


def short_date(iso):
    d = date.fromisoformat(iso)
    return f"{d:%a, %b} {d.day}"


def ago(at, now):
    m = (now - datetime.fromisoformat(at)).total_seconds() / 60
    if m < 90:
        return "an hour ago" if m >= 45 else f"{max(1, round(m))} minutes ago"
    if m < 24 * 60:
        return f"{round(m / 60)} hours ago"
    return "yesterday" if m < 48 * 60 else f"{round(m / 1440)} days ago"


def headline(it):
    """The colored label on an instant alert."""
    if it["reason"] == "target":
        return f"Under your ${it['target']:g} target" + (" · lowest yet" if it.get("also_low") else "")
    return "Lowest yet" if it["reason"] == "low" else "New nonstop"


def story_words(it):
    """The price context, without repeating "lowest yet" under a label that already says it."""
    text = (it.get("story") or {}).get("text") or ""
    if it["reason"] == "low" or it.get("also_low"):
        text = text.removeprefix("The lowest yet").removeprefix("; ")
    return text[:1].upper() + text[1:]


def fare_word(it):
    return {"1 stop": "1 stop, ", "skiplagged": "skiplagged, "}.get(it["fare"], "")


def subject(groups, names):
    """The news itself: the best item, and how many more there are."""
    it = groups[0][0]
    what = f"{route([it], names, True)} is ${it['price']}"
    kind = " with 1 stop" if it["fare"] == "1 stop" else ""
    why = {"target": f"{kind}, under your ${it.get('target') or 0:g} target", "low": f"{kind}, its lowest yet",
           "nonstop": ": a new nonstop"}[it["reason"]]
    more = sum(len(g) for g in groups) - 1
    return what + why + (f" (+{more} more)" if more else "")


def change_words(it, now=None, since=""):
    if not it.get("was"):
        return ""
    if now:
        return f"It was ${it['was']}" + (f" {ago(it['was_at'], now)}" if it.get("was_at") else "") + "."
    n = it["price"] - it["was"]
    return f"${abs(n)} {'more' if n > 0 else 'less'} than {since}"


def others(group, names):
    """The other airports in a merged line: "Also LaGuardia $92, JFK $97."."""
    if len(group) < 2:
        return ""
    side = "o" if len({x["o"] for x in group}) > 1 else "d"
    return "Also " + ", ".join(f"{airport(x[side], names, True)} ${x['price']}" for x in group[1:]) + "."


# ---- order --------------------------------------------------------------------------

def instant_order(groups):
    """Cheapest first (user's choice)."""
    return sorted(groups, key=lambda g: (g[0]["price"], REASON_ORDER[g[0]["reason"]]))


def sections(items, trips):
    """Summary layout: [(trip name or "", [(direction or "", date, [groups])])]. Trips in the page's
    order, going before returning, then by date, cheapest first (user's choice); flights in no trip last, by date."""
    out = []
    for name in [t for t in trips if any(x["trip"] == t for x in items)] + [""]:
        mine = [x for x in items if x["trip"] == name]
        if not mine:
            continue
        two_ways = name and len({x["going"] for x in mine}) > 1
        parts = []
        for way, dep in sorted({(not x["going"] if name else False, x["dep"]) for x in mine}):
            here = [x for x in mine if x["dep"] == dep and (not name or x["going"] != way)]
            label = "" if not two_ways else "Returning" if way else "Going"
            parts.append((label, dep, cluster(here)))
        out.append((name, parts))
    return out


# ---- plain text (push, and the email's text version) -----------------------------------

def lines_now(groups, names, now, links=True):
    out = []
    for g in groups:
        it = g[0]
        story = story_words(it)
        bits = [f"{route([it], names)}: {fare_word(it)}${it['price']}{' each' if it['each'] else ''}",
                f"{headline(it)}. {long_date(it['dep'])}{', ' + it['options'] if it['options'] else ''}.",
                " ".join(x for x in (it["detail"] + ".", change_words(it, now), others(g, names)) if x),
                story + "." if story else "", *it["notes"]]
        if links:
            bits += [f"Book: {it['book']}" if it["book"] else "", f"See route: {it['link']}"]
        out.append("\n".join(b for b in bits if b))
    return "\n\n".join(out)


def up_line(g, names):
    it = g[0]
    return (f"{route([it], names, True)}, {short_date(it['dep'])}{' (' + it['options'] + ')' if it['options'] else ''}: "
            f"${it['price']}, up ${it['price'] - it['was']}" + (f". {others(g, names)}" if len(g) > 1 else ""))


def up_groups(ups):
    """(the biggest increases, cheapest first; how many smaller ones are left out)"""
    gs = sorted(cluster(ups), key=lambda g: g[0]["was"] - g[0]["price"])
    return sorted(gs[:UPS_SHOWN], key=lambda g: g[0]["price"]), max(0, len(gs) - UPS_SHOWN)


def lines_summary(drops, ups, trips, names, since, repeats):
    out = []
    for name, parts in sections(drops, trips):
        out.append((name or ("Not in a trip" if len(trips) else "Price drops")).upper())
        for label, dep, groups in parts:
            out.append(f"{label + ' · ' if label else ''}{long_date(dep)}")
            for g in groups:
                it = g[0]
                story = story_words(it)
                out.append("  " + " ".join(x for x in (
                    f"{route([it], names)}{' (' + it['options'] + ')' if it['options'] else ''}: {fare_word(it)}${it['price']}"
                    f"{', ' + change_words(it, since=since) if it.get('was') else ''}.",
                    story + "." if story else "", others(g, names), *it["notes"]) if x))
        out.append("")
    if ups:
        gs, left = up_groups(ups)
        out.append("PRICES THAT WENT UP")
        out += ["  " + up_line(g, names) for g in gs]
        if left:
            out.append(f"  and {left} smaller increases")
        out.append("")
    if repeats:
        out.append(repeat_note(repeats))
    return "\n".join(out).strip()


def repeat_note(n):
    return f"{n} fare{'s' if n > 1 else ''} you were already alerted about {'are' if n > 1 else 'is'} left out."


# ---- email (inline styles and tables: Gmail drops most other styling) ---------------------

INK, MUTED, LINE, GREEN, GREEN_BG, BLUE = "#1c1c1e", "#6b6b70", "#e4e2dc", "#067647", "#e3f4ec", "#2754c5"
FONT = "font-family:-apple-system,'Segoe UI',Roboto,Arial,sans-serif"
e = html.escape


def _small(text, more=""):
    return f'<div style="font-size:13px;line-height:19px;color:{MUTED};{more}">{text}</div>'


def _bar(story, price):
    """Where the price sits between the lowest and highest seen; green when it's a good price."""
    if not story or story["high"] <= story["low"]:
        return ""
    at = round(1 + 98 * (price - story["low"]) / (story["high"] - story["low"]))
    color = GREEN if story["good"] else MUTED
    track = lambda w: (f'<td width="{w}%" style="padding:0"><div style="height:6px;background:{LINE};font-size:0;line-height:0">&nbsp;</div></td>')
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:10px 0 2px"><tr>{track(at)}'
            f'<td width="14" style="padding:0"><div style="width:14px;height:14px;border-radius:7px;background:{color};font-size:0;line-height:0">&nbsp;</div></td>'
            f'{track(100 - at)}</tr></table>'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
            f'<td style="font-size:12px;color:{MUTED}">Low ${story["low"]}</td>'
            f'<td align="right" style="font-size:12px;color:{MUTED}">High ${story["high"]}</td></tr></table>')


def _button(label, url, main=False):
    look = f"background:{BLUE};color:#ffffff;border:1px solid {BLUE}" if main else f"color:{BLUE};border:1px solid {LINE}"
    return (f'<a href="{e(url, True)}" style="display:inline-block;{look};border-radius:8px;padding:7px 14px;'
            f'margin:0 8px 0 0;font-size:14px;text-decoration:none">{e(label)}</a>')


def _head(it, names, size, sub):
    color = GREEN if (it.get("story") or {}).get("good") or it["reason"] in ("target", "low") else INK
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
            f'<td valign="top" style="padding:0"><div style="font-size:{16 if size > 20 else 15}px;line-height:21px;font-weight:600;color:{INK}">{e(route([it], names))}</div>'
            f'{_small(e(sub)) if sub else ""}</td>'
            f'<td valign="top" align="right" style="padding:0 0 0 12px;white-space:nowrap;font-size:{size}px;line-height:{size + 4}px;font-weight:600;color:{color}">'
            f'${it["price"]}{f"""<div style="font-size:12px;line-height:16px;font-weight:400;color:{MUTED}">each</div>""" if it["each"] else ""}</td></tr></table>')


def _page(body, foot, title=""):
    """title: the news in one line, first, so it shows in the inbox preview (the subject is only the day)."""
    top = f'<div style="font-size:16px;line-height:22px;font-weight:600;margin:0 0 12px">{e(title)}</div>' if title else ""
    return (f'<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"></head><body style="margin:0;padding:0"><div style="max-width:560px;margin:0 auto;padding:12px;{FONT};color:{INK}">'
            f'{top}{body}<div style="font-size:12px;line-height:18px;color:{MUTED};padding:8px 4px">{foot}</div></div></body></html>')


def _card(inner):
    return f'<div style="border:1px solid {LINE};border-radius:12px;padding:14px 16px;margin:0 0 12px">{inner}</div>'


def html_now(groups, names, now, page, review, title=""):
    cards = []
    for g in groups:
        it = g[0]
        sub = long_date(it["dep"]) + (f" · {it['options']}" if it["options"] else "") + (f" · {it['fare']}" if it["fare"] != "nonstop" else "")
        story = story_words(it)
        words = " ".join(x for x in (it["detail"] + ".", change_words(it, now)) if x)
        cards.append(_card(
            f'<div style="margin:0 0 8px"><span style="display:inline-block;background:{GREEN_BG};color:{GREEN};font-size:12px;'
            f'border-radius:8px;padding:3px 9px">{e(headline(it))}</span></div>'
            + _head(it, names, 26, sub) + _bar(it.get("story"), it["price"])
            + (_small(e(story) + ".", f"margin-top:8px;color:{INK}") if story else "")
            + _small(e(words), "margin-top:4px") + "".join(_small(e(n)) for n in it["notes"])
            + (_small(e(others(g, names)), "margin-top:4px") if len(g) > 1 else "")
            + '<div style="margin-top:12px">' + (_button("Book", it["book"], True) if it["book"] else "")
            + _button("See route", it["link"]) + "</div>"))
    return _page("".join(cards), f'Prices are per person. <a href="{e(review, True)}" style="color:{BLUE}">Review alerts</a> · '
                                 f'<a href="{e(page, True)}" style="color:{BLUE}">All fares</a>', title)


def html_summary(drops, ups, trips, names, since, repeats, page, review, title=""):
    body = []
    for name, parts in sections(drops, trips):
        rows = [f'<div style="font-size:17px;font-weight:600;margin:0 0 4px">{e(name or ("Not in a trip" if trips else "Price drops"))}</div>']
        for label, dep, groups in parts:
            rows.append(_small(e(f"{label + ' · ' if label else ''}{long_date(dep)}"), f"margin-top:12px;font-weight:600"))
            for g in groups:
                it = g[0]
                story = story_words(it)
                sub = " · ".join(x for x in (it["fare"] if it["fare"] != "nonstop" else "", it["options"],
                                             change_words(it, since=since)) if x)
                links = (f'<a href="{e(it["book"], True)}" style="color:{BLUE}">Book</a> · ' if it["book"] else "") + \
                    f'<a href="{e(it["link"], True)}" style="color:{BLUE}">See route</a>'
                rows.append(f'<div style="border-top:1px solid {LINE};padding:10px 0;margin-top:6px">' + _head(it, names, 19, sub)
                            + _bar(it.get("story"), it["price"])
                            + (_small(e(story) + ".", f"margin-top:4px;color:{INK}") if story else "")
                            + "".join(_small(e(x)) for x in (others(g, names), *it["notes"]) if x)
                            + _small(links, "margin-top:4px") + "</div>")
        body.append(_card("".join(rows)))
    if ups:
        gs, left = up_groups(ups)
        rows = "".join(_small(e(up_line(g, names)), "margin-top:5px") for g in gs)
        if left:
            rows += _small(f"and {left} smaller increases", "margin-top:5px")
        body.append(_card(f'<div style="font-size:15px;font-weight:600">Prices that went up</div>{rows}'))
    foot = (e(repeat_note(repeats)) + "<br>" if repeats else "") + \
        f'Prices are per person. <a href="{e(review, True)}" style="color:{BLUE}">Review alerts</a> · <a href="{e(page, True)}" style="color:{BLUE}">All fares</a>'
    return _page("".join(body), foot, title)


def summary_subject(drops, ups, names):
    if not drops:
        n = len(ups)
        return f"Fare summary: no drops, {n} increase{'s' if n > 1 else ''}"
    best = min(drops, key=lambda x: x["price"])
    more = len(drops) - 1
    fell = f", down ${best['was'] - best['price']}" if best.get("was") else ""
    return (f"Fare summary: {route([best], names, True)} is ${best['price']}{' with 1 stop' if best['fare'] == '1 stop' else ''}{fell}"
            + (f" (+{more} more drop{'s' if more > 1 else ''})" if more else ""))
