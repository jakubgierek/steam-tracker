"""Dane do strony „Analiza”: podział portfela, ranking pozycji, zakupy w miesiącach, zmiany dzienne."""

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

    # rynek zakupu (wartość posiadanych sztuk wg rynku zakupów)
    lots, info = portfolio.lots(conn)
    qty_by: dict[int, dict[str, int]] = {}
    for lot in lots:
        qty_by.setdefault(lot.item_id, {}).setdefault(lot.market, 0)
        qty_by[lot.item_id][lot.market] += lot.quantity
    markets = {"csfloat": 0, "steam": 0}
    for p in held:
        q = qty_by.get(p.item.id, {})
        bought = sum(q.values())
        if not bought:
            continue
        for market, n in q.items():
            markets[market] = markets.get(market, 0) + round(value(p) * n / bought)
    market_rows = [{"label": "CSFloat" if k == "csfloat" else "Steam", "value": v, "share": share(v)}
                   for k, v in sorted(markets.items(), key=lambda kv: -kv[1]) if v]

    # zakupy i sprzedaże w miesiącach
    months: dict[str, dict] = {}
    for t in db.list_transactions(conn):
        m = months.setdefault(t.date[:7], {"month": t.date[:7], "spent": 0, "received": 0, "buys": 0, "sells": 0})
        if t.kind == "buy":
            m["spent"] += t.quantity * t.unit_price
            m["buys"] += 1
        else:
            m["received"] += t.quantity * t.unit_price
            m["sells"] += 1
    monthly = [months[k] for k in sorted(months)]
    if monthly:  # miesiące bez zakupów też na osi
        out, (y, mo) = [], map(int, monthly[0]["month"].split("-"))
        last = monthly[-1]["month"]
        while True:
            key = f"{y:04d}-{mo:02d}"
            out.append(months.get(key, {"month": key, "spent": 0, "received": 0, "buys": 0, "sells": 0}))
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

    return {
        "total": total,
        "categories": categories,
        "top": top,
        "best_worst": best_worst,
        "markets": market_rows,
        "monthly": monthly,
        "daily": daily,
        "pl": pl_series,
        "median_ratio": info.median,
    }
