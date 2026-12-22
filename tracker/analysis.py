"""Dane do strony „Analiza”: podział portfela, ranking pozycji, zakupy w miesiącach, zmiany dzienne,
gotówka czy środki Steam."""

from __future__ import annotations

import sqlite3

from . import catalog, db, portfolio

OTHER = "Inne"


def build(conn: sqlite3.Connection, items: list[portfolio.Position], series: list[dict]) -> dict:
    held = [p for p in items if p.qty > 0]
    total = sum(p.holding.value_at(p.price) for p in held) or 0
    entries = catalog.lookup_many(conn, [p.item.name for p in held])

    def value(p):
        return p.holding.value_at(p.price)

    def share(v):
        return v / total if total else 0.0

    # podział wg kategorii (z katalogu: Naklejka, Skrzynia, Nóż…)
    cats: dict[str, dict] = {}
    for p in held:
        e = entries.get(p.item.name)
        kind = (e.kind if e and e.kind else None) or OTHER
        c = cats.setdefault(kind, {"label": kind, "value": 0, "invested": 0, "count": 0})
        c["value"] += value(p)
        c["invested"] += p.cost
        c["count"] += 1
    categories = sorted(cats.values(), key=lambda c: -c["value"])
    for c in categories:
        c["share"] = share(c["value"])
        c["pl"] = c["value"] - c["invested"]

    # największe pozycje
    ranked = sorted(held, key=lambda p: -value(p))
    top = [{"label": p.item.name, "id": p.item.id, "value": value(p), "share": share(value(p)),
            "qty": p.qty, "pl": value(p) - p.cost} for p in ranked[:10]]
    rest = ranked[10:]
    if rest:
        v = sum(value(p) for p in rest)
        top.append({"label": f"Pozostałe ({len(rest)})", "id": None, "value": v, "share": share(v),
                    "qty": sum(p.qty for p in rest), "pl": v - sum(p.cost for p in rest)})

    # najlepsze i najgorsze (zysk/strata w zł)
    movers = [p for p in held if p.unrealized is not None and p.unrealized != 0]
    gainers = sorted([p for p in movers if p.unrealized > 0], key=lambda p: -p.unrealized)[:6]
    losers = sorted([p for p in movers if p.unrealized < 0], key=lambda p: p.unrealized)[:6]
    best_worst = [{"label": p.item.name, "id": p.item.id, "value": p.unrealized, "pct": p.unrealized_pct}
                  for p in gainers + list(reversed(losers))]

    # gotówka czy środki Steam: koszt posiadanych, wydane i otrzymane łącznie, zysk ze sprzedaży
    _, info = portfolio.lots(conn)
    funds = {}
    for key in db.FUNDS:
        funds[key] = {"key": key, "label": "Gotówka" if key == "cash" else "Środki Steam",
                      "invested": 0, "spent": 0, "received": 0, "realized": 0, "buys": 0, "sells": 0}
    for p in items:
        h = p.holding
        funds["cash"]["invested"] += h.cost_cash if p.qty > 0 else 0
        funds["steam"]["invested"] += h.cost_steam if p.qty > 0 else 0
        funds["cash"]["spent"] += h.spent_cash
        funds["steam"]["spent"] += h.spent_steam
        funds["cash"]["received"] += h.received_cash
        funds["steam"]["received"] += h.received_steam
        funds["cash"]["realized"] += h.realized_cash
        funds["steam"]["realized"] += h.realized_steam
    invested_total = sum(f["invested"] for f in funds.values())
    for f in funds.values():
        f["share"] = f["invested"] / invested_total if invested_total else 0.0
        f["net"] = f["spent"] - f["received"]

    # zakupy i sprzedaże w miesiącach (z podziałem na środki)
    default_funds = db.default_funds(conn)
    months: dict[str, dict] = {}

    def month(key: str) -> dict:
        return {"month": key, "spent": 0, "received": 0, "buys": 0, "sells": 0,
                "spent_cash": 0, "spent_steam": 0, "received_cash": 0, "received_steam": 0}

    for t in db.list_transactions(conn):
        m = months.setdefault(t.date[:7], month(t.date[:7]))
        amount = t.quantity * t.unit_price
        src = "cash" if (t.funds or default_funds) == "cash" else "steam"
        if t.kind == "buy":
            m["spent"] += amount
            m["spent_" + src] += amount
            m["buys"] += 1
            funds[src]["buys"] += 1
        else:
            m["received"] += amount
            m["received_" + src] += amount
            m["sells"] += 1
            funds[src]["sells"] += 1
    monthly = [months[k] for k in sorted(months)]
    if monthly:  # miesiące bez zakupów też na osi
        out, (y, mo) = [], map(int, monthly[0]["month"].split("-"))
        last = monthly[-1]["month"]
        while True:
            key = f"{y:04d}-{mo:02d}"
            out.append(months.get(key, month(key)))
            if key >= last:
                break
            mo += 1
            if mo > 12:
                y, mo = y + 1, 1
        monthly = out[-36:]

    # zmiana zysku/straty dzień do dnia (ostatnie 90 dni)
    daily = []
    for a, b in zip(series, series[1:]):
        daily.append({"d": b["d"], "v": (b["v"] - b["i"]) - (a["v"] - a["i"]), "value": b["v"]})
    daily = daily[-90:]

    pl_series = [{"d": p["d"], "pl": p["v"] - p["i"], "pls": (p["s"] - p["i"]) if p.get("s") is not None else None,
                  "r": p["r"]} for p in series]

    # zainwestowane w czasie wg środków (koszt posiadanych sztuk na koniec dnia)
    funds_series = [{"d": p["d"], "c": p.get("ic", 0), "w": p.get("iw", 0)} for p in series]

    return {
        "total": total,
        "categories": categories,
        "top": top,
        "best_worst": best_worst,
        "funds": [funds["cash"], funds["steam"]],
        "funds_series": funds_series,
        "monthly": monthly,
        "daily": daily,
        "pl": pl_series,
        "median_ratio": info.median,  # zakupy za gotówkę: typowo tyle ceny Steama
        "steam_median_ratio": info.steam_median,
    }
