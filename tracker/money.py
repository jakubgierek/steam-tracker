"""Zamiana cen z tekstu Steama na liczby i z powrotem.

Kwoty trzymamy jako liczby całkowite w groszach (centach), żeby uniknąć błędów zaokrągleń floatów.
"""

from __future__ import annotations

import re

_SYMBOLS = {"PLN": "zł", "EUR": "€", "USD": "$", "GBP": "£", "CHF": "CHF"}


def parse_price(text: str | None) -> int | None:
    """Tekst ceny ze Steama -> grosze.

    '12,34zł' -> 1234, '1 234,56 zł' -> 123456, '$1,234.56' -> 123456,
    '215,--€' -> 21500, '$1,234' -> 123400. Brak ceny -> None.
    """
    if not text:
        return None
    s = str(text).replace(" ", " ").strip()
    s = re.sub(r"[,.]--", ",00", s)  # pełne kwoty zapisywane jako '215,--€'
    s = re.sub(r"[^\d,.]", "", s)
    if not any(ch.isdigit() for ch in s):
        return None

    last_sep = max(s.rfind(","), s.rfind("."))
    digits_after = len(s) - last_sep - 1 if last_sep != -1 else 0
    if last_sep != -1 and digits_after in (1, 2):
        # ostatni przecinek/kropka to separator dziesiętny
        whole = re.sub(r"\D", "", s[:last_sep]) or "0"
        fraction = s[last_sep + 1 :].ljust(2, "0")
    else:
        # brak części ułamkowej — ewentualne separatory oddzielają tysiące
        whole = re.sub(r"\D", "", s) or "0"
        fraction = "00"
    return int(whole) * 100 + int(fraction)


def parse_int(text: str | int | None) -> int | None:
    """'1,097' -> 1097, None -> None."""
    if text is None:
        return None
    digits = re.sub(r"\D", "", str(text))
    return int(digits) if digits else None


def format_money(cents: int | None, currency: str = "PLN") -> str:
    """1234 -> '12,34 zł', 123456 -> '1 234,56 zł'. Brak kwoty -> '—'."""
    if cents is None:
        return "—"
    sign = "-" if cents < 0 else ""
    whole, fraction = divmod(abs(cents), 100)
    whole_txt = f"{whole:,}".replace(",", " ")
    symbol = _SYMBOLS.get(currency, currency)
    return f"{sign}{whole_txt},{fraction:02d} {symbol}"
