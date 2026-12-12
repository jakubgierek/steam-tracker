"""Katalog wszystkich przedmiotów CS2 z rynku Steam: podpowiedzi nazw i ich sprawdzanie.

Źródło: otwarte dane ByMykel/CSGO-API (generowane z plików gry, aktualizowane na GitHubie).
Z każdego pliku bierzemy tylko nazwę z rynku (market_hash_name), rodzaj i obrazek.
Katalog odświeża worker raz w tygodniu (to nie są zapytania do Steama).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path

import requests

from . import db

log = logging.getLogger("tracker.catalog")

DEFAULT_URL = "https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/"
CATALOG_APPID = 730  # katalog dotyczy tylko CS2

FILES = [
    "skins_not_grouped.json", "stickers.json", "sticker_slabs.json", "crates.json", "keys.json",
    "collectibles.json", "graffiti.json", "music_kits.json", "patches.json", "agents.json",
    "keychains.json", "tools.json",
]

KIND_BY_FILE = {
    "stickers.json": "Naklejka", "sticker_slabs.json": "Sticker Slab", "keys.json": "Klucz",
    "graffiti.json": "Graffiti", "music_kits.json": "Zestaw muzyczny", "patches.json": "Naszywka",
    "agents.json": "Agent", "keychains.json": "Breloczek", "tools.json": "Narzędzie",
}
CRATE_KINDS = {
    "Case": "Skrzynia", "Souvenir": "Pamiątka", "Souvenir Highlight": "Pamiątka", "Sticker Capsule": "Kapsuła",
    "Autograph Capsule": "Kapsuła", "Patch Capsule": "Kapsuła", "Music Kit Box": "Pudełko",
    "Pins": "Przypinki", "Graffiti": "Graffiti",
}
COLLECTIBLE_KINDS = {"Pin": "Przypinka", "Operation Pass": "Przepustka", "Tournament Pass": "Przepustka"}
SKIN_KINDS = {"Knives": "Nóż", "Gloves": "Rękawice"}
TOOLS_SKIPPED = {"Storage Unit"}  # nie da się go sprzedać na rynku

WEAR_ALIASES = {
    "(factory new)": "fn", "(minimal wear)": "mw", "(field-tested)": "ft",
    "(well-worn)": "ww", "(battle-scarred)": "bs",
}


class CatalogError(Exception):
    pass


@dataclass
class Entry:
    name: str
    kind: str | None
    image: str | None


# ---------- wczytywanie plików ----------


def _iter_json_array(text: str):
    """Kolejne elementy tablicy JSON bez budowania całej listy (mniej pamięci przy dużych plikach)."""
    decoder = json.JSONDecoder()
    i = text.index("[") + 1
    n = len(text)
    while True:
        while i < n and text[i] in " \t\r\n,":
            i += 1
        if i >= n or text[i] == "]":
            return
        obj, i = decoder.raw_decode(text, i)
        yield obj


def _kind(file: str, obj: dict) -> str | None:
    if file == "skins_not_grouped.json":
        category = (obj.get("category") or {}).get("name")
        return SKIN_KINDS.get(category, "Broń")
    if file == "crates.json":
        return CRATE_KINDS.get(obj.get("type"), "Pojemnik")
    if file == "collectibles.json":
        return COLLECTIBLE_KINDS.get(obj.get("type"), "Kolekcjonerskie")
    return KIND_BY_FILE.get(file)


def parse_file(file: str, text: str) -> list[Entry]:
    out = []
    for obj in _iter_json_array(text):
        if not isinstance(obj, dict):
            continue
        name = obj.get("market_hash_name")
        if not name and file == "tools.json" and obj.get("name") not in TOOLS_SKIPPED:
            name = obj.get("name")
        if not name or obj.get("marketable") is False:
            continue
        out.append(Entry(name.strip(), _kind(file, obj), obj.get("image")))
    return out


def search_text(name: str) -> str:
    """Tekst, po którym szukamy: małe litery, wersja bez znaków specjalnych i skróty (fn, ft, st…)."""
    low = name.lower()
    plain = re.sub(r"[^0-9a-ząćęłńóśźż]+", " ", low.replace("-", "")).strip()
    extra = [alias for full, alias in WEAR_ALIASES.items() if full in low]
    if "stattrak" in low:
        extra.append("st")
    return " ".join([low, plain, *extra])


def _normalize_query(query: str) -> list[str]:
    q = query.lower().replace("™", "").replace("★", "")
    return [t for t in re.split(r"[\s|()]+", q) if t]


# ---------- zapis do bazy ----------


def store(conn: sqlite3.Connection, entries: list[Entry], source: str) -> int:
    unique: dict[str, Entry] = {}
    for e in entries:
        unique.setdefault(e.name, e)
    rows = [(e.name, e.name.lower(), search_text(e.name), e.kind, e.image) for e in unique.values()]
    with conn:
        conn.execute("DELETE FROM catalog")
        conn.executemany("INSERT INTO catalog (name, name_lower, search, kind, image) VALUES (?, ?, ?, ?, ?)", rows)
    db.set_meta(conn, {"catalog_updated_at": db.iso(db.now_utc()), "catalog_count": len(rows),
                       "catalog_source": source})
    return len(rows)


def load_from_dir(conn: sqlite3.Connection, directory: str | Path) -> int:
    directory = Path(directory)
    entries: list[Entry] = []
    for file in FILES:
        path = directory / file
        if path.exists():
            entries += parse_file(file, path.read_text(encoding="utf-8"))
    if not entries:
        raise CatalogError(f"w {directory} nie ma plików katalogu")
    return store(conn, entries, str(directory))


def download(conn: sqlite3.Connection, base_url: str = DEFAULT_URL, session: requests.Session | None = None,
             timeout: float = 120) -> int:
    """Pobiera wszystkie pliki; jeśli którykolwiek się nie uda, stary katalog zostaje bez zmian."""
    session = session or requests.Session()
    base_url = base_url if base_url.endswith("/") else base_url + "/"
    entries: list[Entry] = []
    with tempfile.TemporaryDirectory() as tmp:
        for file in FILES:
            target = Path(tmp) / file
            try:
                with session.get(base_url + file, timeout=timeout, stream=True) as r:
                    r.raise_for_status()
                    with open(target, "wb") as fh:
                        for chunk in r.iter_content(1 << 20):
                            fh.write(chunk)
            except requests.RequestException as err:
                raise CatalogError(f"nie udało się pobrać {file}: {err}") from err
            try:
                entries += parse_file(file, target.read_text(encoding="utf-8"))
            except (ValueError, UnicodeDecodeError) as err:
                raise CatalogError(f"plik {file} ma nieoczekiwany format: {err}") from err
            target.unlink()
    if len(entries) < 1000:
        raise CatalogError(f"podejrzanie mało przedmiotów ({len(entries)}) — katalogu nie podmieniam")
    return store(conn, entries, base_url)


# ---------- odczyt ----------


def count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM catalog").fetchone()[0]


def info(conn: sqlite3.Connection) -> dict:
    return {
        "count": count(conn),
        "updated_at": db.get_meta(conn, "catalog_updated_at"),
        "error": db.get_meta(conn, "catalog_error"),
    }


def search(conn: sqlite3.Connection, query: str, limit: int = 12) -> list[Entry]:
    tokens = _normalize_query(query)
    if not tokens:
        return []
    where = " AND ".join("instr(search, ?) > 0" for _ in tokens)
    whole = query.strip().lower()
    rows = conn.execute(
        f"SELECT name, kind, image FROM catalog WHERE {where} "
        "ORDER BY CASE WHEN name_lower = ? THEN 0 WHEN substr(name_lower, 1, length(?)) = ? THEN 1 "
        "WHEN instr(name_lower, ?) > 0 THEN 2 ELSE 3 END, length(name), name LIMIT ?",
        (*tokens, whole, whole, whole, whole, limit),
    ).fetchall()
    return [Entry(r["name"], r["kind"], r["image"]) for r in rows]


def lookup(conn: sqlite3.Connection, name: str) -> Entry | None:
    row = conn.execute("SELECT name, kind, image FROM catalog WHERE name = ?", (name,)).fetchone()
    if row is None:
        row = conn.execute("SELECT name, kind, image FROM catalog WHERE name_lower = ? LIMIT 1",
                           (name.strip().lower(),)).fetchone()
    return Entry(row["name"], row["kind"], row["image"]) if row else None


def lookup_many(conn: sqlite3.Connection, names: list[str]) -> dict[str, Entry]:
    """Wpisy katalogu dla dokładnych nazw (do miniatur i oznaczania nazw spoza katalogu)."""
    out: dict[str, Entry] = {}
    names = list(dict.fromkeys(names))
    for i in range(0, len(names), 500):
        chunk = names[i:i + 500]
        marks = ",".join("?" * len(chunk))
        for r in conn.execute(f"SELECT name, kind, image FROM catalog WHERE name IN ({marks})", chunk):
            out[r["name"]] = Entry(r["name"], r["kind"], r["image"])
    return out


def did_you_mean(conn: sqlite3.Connection, name: str, limit: int = 3) -> list[str]:
    """Podpowiedzi dla nazwy spoza katalogu: najpierw wszystkie słowa, potem coraz mniej."""
    tokens = _normalize_query(name)
    for size in range(len(tokens), 0, -1):
        found = search(conn, " ".join(tokens[:size]), limit)
        if found:
            return [e.name for e in found]
    return []


@dataclass
class Resolved:
    name: str | None  # nazwa z katalogu (albo podana, gdy katalog jej nie dotyczy)
    known: bool  # czy nazwa jest w katalogu
    suggestions: list[str]


def resolve(conn: sqlite3.Connection, name: str, appid: int = CATALOG_APPID) -> Resolved:
    """Poprawia wielkość liter według katalogu; dla nieznanych nazw daje podpowiedzi.

    Bez katalogu (jeszcze się nie pobrał) albo dla innych gier nic nie sprawdza.
    """
    name = name.strip()
    if appid != CATALOG_APPID or count(conn) == 0:
        return Resolved(name, False, [])
    entry = lookup(conn, name)
    if entry:
        return Resolved(entry.name, True, [])
    return Resolved(None, False, did_you_mean(conn, name))


def normalize_items(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Poprawia nazwy przedmiotów różniące się od katalogu tylko wielkością liter (np. 'clutch case')."""
    changed = []
    if count(conn) == 0:
        return changed
    for item in db.list_items(conn):
        if item.appid != CATALOG_APPID:
            continue
        entry = lookup(conn, item.name)
        if entry and entry.name != item.name:
            db.rename_item(conn, item.id, entry.name)
            changed.append((item.name, entry.name))
    return changed


def needs_refresh(conn: sqlite3.Connection, max_age_days: float) -> bool:
    if db.get_meta(conn, "catalog_refresh_requested") == "1" or count(conn) == 0:
        return True
    updated = db.from_iso(db.get_meta(conn, "catalog_updated_at"))
    return updated is None or (db.now_utc() - updated).total_seconds() > max_age_days * 86400


def refresh(conn: sqlite3.Connection, base_url: str = DEFAULT_URL, session: requests.Session | None = None) -> int:
    """Pobiera katalog, zapisuje go i poprawia nazwy istniejących przedmiotów."""
    try:
        n = download(conn, base_url, session)
    except CatalogError as err:
        db.set_meta(conn, {"catalog_error": str(err), "catalog_refresh_requested": 0,
                           "catalog_last_attempt": db.iso(db.now_utc())})
        raise
    db.set_meta(conn, {"catalog_error": "", "catalog_refresh_requested": 0,
                       "catalog_last_attempt": db.iso(db.now_utc())})
    for old, new in normalize_items(conn):
        log.info("Poprawiono nazwę: %s -> %s", old, new)
    return n
