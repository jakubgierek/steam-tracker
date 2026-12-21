"""Worker: działa bez przerwy i pobiera ceny po kolei, równym tempem przez całą dobę.

Zasady:
  * jedno zapytanie co `interval` sekund (domyślnie 60 s = 1440 zapytań na dobę),
  * przedmiot nie jest odpytywany częściej niż co `min_age_hours` (domyślnie 12 h = max 2× dziennie),
  * kolejność: ręcznie odświeżane → ponowienia po błędzie → nowe przedmioty bez ceny →
    najdłużej nieaktualne, przy czym droższe pozycje mają pierwszeństwo,
  * błąd sieci lub Steama: ponowienie tego przedmiotu po 30 s, 1 min, 2 min, 5 min… (max co 1 h);
    kilka błędów z rzędu = krótka pauza całego workera,
  * 429 (za dużo zapytań): pauza 15 min, potem 30 min, 1 h… (max 6 h) i wolniejsze tempo,
    które po dobie bez blokady wraca do normy,
  * raz na przedmiot pobiera historię cen ze Steama (z niej jest wykres sprzed uruchomienia
    workera), w tym samym tempie: przed zwykłym odświeżeniem cen, które mają mniej niż
    `history_before_hours` (domyślnie 36 h), ale po nowych przedmiotach, ponowieniach
    i „Pobierz cenę teraz”.

Stan (pauzy, tempo, ostatnie zapytanie) jest w bazie, więc restart nie zaczyna od nowa
i nie pyta Steama w trakcie blokady.
"""

from __future__ import annotations

import logging
import signal
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from . import catalog, db, fx, history, portfolio, skinport
from .money import format_money
from .steam import RateLimited, SteamError, SteamMarket

log = logging.getLogger("tracker.worker")

RETRY_STEPS = [30, 60, 120, 300, 900, 1800, 3600]  # sekundy do ponowienia po kolejnych błędach


@dataclass
class WorkerConfig:
    interval: float = 60.0  # sekundy między zapytaniami
    min_age_hours: float = 12.0  # najczęściej co tyle godzin dla jednego przedmiotu
    ratelimit_pause: float = 15 * 60
    ratelimit_pause_max: float = 6 * 3600
    error_streak_limit: int = 3  # tyle błędów z rzędu = pauza całego workera
    error_pause_max: float = 30 * 60
    not_found_retry_hours: float = 24.0
    no_data_retry_hours: float = 6.0
    max_slowdown: float = 4.0
    tz: str = db.DEFAULT_TZ
    catalog_url: str = catalog.DEFAULT_URL  # katalog nazw przedmiotów (nie Steam)
    catalog_max_age_days: float = 7.0
    catalog_retry_hours: float = 6.0
    history: bool = True  # pobieraj historię cen w wolnych chwilach
    skinport: bool = True  # wycena gotówkowa ze Skinporta
    skinport_hours: float = 3.0  # co ile godzin odświeżać ceny Skinporta
    skinport_retry_minutes: float = 30.0
    history_error_pause: float = 3600.0  # tyle błędów historii z rzędu = przerwa w historii
    history_before_hours: float = 36.0  # historia wyprzedza odświeżenie cen młodszych niż tyle godzin


def _ts(clock_value: float) -> datetime:
    return datetime.fromtimestamp(int(clock_value), tz=timezone.utc)


class Worker:
    def __init__(
        self,
        conn: sqlite3.Connection,
        market: SteamMarket,
        config: WorkerConfig | None = None,
        clock=time.time,
    ):
        self.conn = conn
        self.market = market
        self.config = config or WorkerConfig()
        self.clock = clock
        self.currency = market.currency
        self._stop = threading.Event()
        self._last_prune = 0.0
        self._last_heartbeat = 0.0
        self._last_catalog_check = 0.0
        self._last_skinport_check = 0.0
        self.last_pick: tuple | None = None  # klucz priorytetu ostatnio wybranego przedmiotu

    # ----- stan w bazie -----

    def _state_float(self, key: str, default: float = 0.0) -> float:
        value = db.get_meta(self.conn, key)
        try:
            return float(value) if value is not None else default
        except ValueError:
            return default

    def _set_state(self, **values) -> None:
        db.set_meta(self.conn, {f"worker_{k}": v for k, v in values.items()})

    def state(self) -> dict[str, float]:
        keys = ["paused_until", "last_request_at", "ratelimit_streak", "error_streak", "slowdown",
                "slowdown_changed_at", "last_ratelimit_at"]
        out = {k: self._state_float(f"worker_{k}") for k in keys}
        out["slowdown"] = out["slowdown"] or 1.0
        return out

    @property
    def effective_interval(self) -> float:
        return self.config.interval * self.state()["slowdown"]

    # ----- wybór przedmiotu -----

    def pick(self, now: float) -> tuple[portfolio.Position | None, float]:
        """Następny przedmiot do pobrania albo (None, ile sekund czekać na najbliższy)."""
        now_dt = _ts(now)
        min_age = timedelta(hours=self.config.min_age_hours)
        best_key = None
        best: portfolio.Position | None = None
        next_due: datetime | None = None

        for pos in portfolio.positions(self.conn):
            item = pos.item
            if not pos.tracked:
                continue
            next_try = db.from_iso(item.next_try_at)
            if next_try and next_try > now_dt:
                next_due = next_try if next_due is None else min(next_due, next_try)
                continue

            last_ok = db.from_iso(item.last_ok_at)
            if item.force_refresh:
                key = (0, 0.0, item.id)
            elif item.fail_count > 0:
                key = (1, next_try.timestamp() if next_try else 0.0, item.id)
            elif item.status in ("not_found", "no_data"):
                key = (3, 0.0, item.id)
            elif last_ok is None:
                key = (2, db.from_iso(item.added_at).timestamp(), item.id)
            else:
                due_at = last_ok + min_age
                if due_at > now_dt:
                    next_due = due_at if next_due is None else min(next_due, due_at)
                    continue
                age = (now_dt - last_ok).total_seconds()
                key = (4, -age * pos.weight, item.id)

            if best_key is None or key < best_key:
                best_key, best = key, pos

        self.last_pick = best_key
        if best is not None:
            return best, 0.0
        if next_due is None:
            return None, 600.0
        return None, max(1.0, min((next_due - now_dt).total_seconds(), 600.0))

    # ----- jeden krok -----

    def step(self) -> float:
        """Robi co najwyżej jedno zapytanie. Zwraca, ile sekund poczekać przed kolejnym krokiem."""
        now = self.clock()
        st = self.state()

        if st["paused_until"] > now:
            return st["paused_until"] - now

        if st["last_request_at"]:
            wait = st["last_request_at"] + self.config.interval * st["slowdown"] - now
            if wait > 0:
                return wait

        pos, wait = self.pick(now)
        if pos is None or self._routine(pos, now):
            item = self.pick_history(now)
            if item is not None:
                self.fetch_history(item, now, st)
                return 0.0
            if pos is None:
                return wait

        self.fetch(pos, now, st)
        return 0.0

    def _routine(self, pos: portfolio.Position, now: float) -> bool:
        """Zwykłe odświeżenie ceny, która jeszcze nie jest bardzo stara — może poczekać na historię."""
        key = self.last_pick
        if key is None or key[0] != 4 or not pos.item.last_ok_at:
            return False
        age = now - db.from_iso(pos.item.last_ok_at).timestamp()
        return age < self.config.history_before_hours * 3600

    def pick_history(self, now: float) -> history.Pending | None:
        if not self.config.history or self._state_float("worker_history_paused_until") > now:
            return None
        items = history.pending(self.conn, _ts(now), db.local_day(_ts(now), self.config.tz))
        return items[0] if items else None

    def _rate_limited(self, item_id: int, now: float, st: dict[str, float], err: Exception,
                      what: str = "cena") -> str:
        now_dt = _ts(now)
        streak = int(st["ratelimit_streak"]) + 1
        pause = min(self.config.ratelimit_pause * 2 ** (streak - 1), self.config.ratelimit_pause_max)
        # Zwalniamy tylko, gdy blokada przyszła w trakcie ciągłego pobierania. Po długiej ciszy
        # (np. pierwsze zapytanie od 12 h) to nie nasze tempo ją wywołało — wtedy sama pauza.
        gap = now - st["last_request_at"] if st["last_request_at"] else None
        busy = gap is not None and gap <= 3 * self.config.interval * st["slowdown"]
        values = {"paused_until": now + pause, "ratelimit_streak": streak, "last_ratelimit_at": now}
        if busy:
            values["slowdown"] = min(st["slowdown"] * 1.5, self.config.max_slowdown)
            values["slowdown_changed_at"] = now
        with self.conn:
            db.log_fetch(self.conn, now_dt, item_id, "ratelimited", f"{what}: pauza {int(pause // 60)} min")
            self.conn.execute("UPDATE items SET last_try_at = ? WHERE id = ?", (db.iso(now_dt), item_id))
        self._set_state(**values)
        log.warning("Steam: za dużo zapytań (429, %s) — pauza %d min, tempo co %d s%s. %s", what,
                    pause // 60, self.config.interval * values.get("slowdown", st["slowdown"]),
                    " (zwolnione)" if busy else "", err)
        return "ratelimited"

    def fetch_history(self, item: history.Pending, now: float, st: dict[str, float]) -> str:
        """Jedno zapytanie o historię cen przedmiotu i zapis dziennych median."""
        now_dt = _ts(now)
        conn = self.conn
        today = db.local_day(now_dt, self.config.tz)
        self._set_state(last_request_at=now)
        try:
            result = self.market.price_history(item.name, item.appid)
        except RateLimited as err:
            return self._rate_limited(item.id, now, st, err, "historia")
        except SteamError as err:
            return self._history_failed(item, now_dt, str(err))

        if not result.points:
            history.mark(conn, item.id, "none", now_dt, error="Steam nie ma historii sprzedaży")
            with conn:
                db.log_fetch(conn, now_dt, item.id, "history", "brak historii na Steamie")
            self._set_state(history_error_streak=0, ratelimit_streak=0)
            log.info("Historia: %s — Steam nie ma historii sprzedaży", item.name)
            return "history_none"
        try:
            saved = history.save(conn, item.id, result, self.currency, item.from_day, today)
        except fx.FxError as err:
            return self._history_failed(item, now_dt, f"kurs NBP: {err}")

        history.mark(conn, item.id, "ok", now_dt, from_day=item.from_day)
        if result.currency:
            db.set_meta(conn, {"history_currency": result.currency})
        conv = f" ({result.currency}→{self.currency})" if result.currency and result.currency != self.currency else ""
        first = result.points[0].time.date().isoformat()
        with conn:
            db.log_fetch(conn, now_dt, item.id, "history", f"{saved} dni{conv}, na Steamie od {first}")
        self._set_state(history_error_streak=0, ratelimit_streak=0, error_streak=0)
        log.info("Historia: %s — zapisano %d dni%s", item.name, saved, conv)
        return "history"

    def _history_failed(self, item: history.Pending, now_dt: datetime, error: str) -> str:
        fails = history.fails(self.conn, item.id) + 1
        history.mark(self.conn, item.id, "error", now_dt, error=error, fails=fails)
        with self.conn:
            db.log_fetch(self.conn, now_dt, item.id, "history_error", error)
        streak = int(self._state_float("worker_history_error_streak")) + 1
        values: dict[str, float] = {"history_error_streak": streak}
        if streak >= self.config.error_streak_limit:
            # metoda historii mogła się zmienić — nie męczymy Steama co minutę
            values["history_paused_until"] = now_dt.timestamp() + self.config.history_error_pause
            values["history_error_streak"] = 0
            log.warning("Historia: %d błędów z rzędu — przerwa w historii na %d min (%s)",
                        streak, self.config.history_error_pause // 60, error)
        self._set_state(**values)
        log.info("Historia: %s — błąd: %s", item.name, error)
        return "history_error"

    def fetch(self, pos: portfolio.Position, now: float, st: dict[str, float]) -> str:
        item = pos.item
        now_dt = _ts(now)
        conn = self.conn
        self._set_state(last_request_at=now)

        try:
            result = self.market.price(item.name, item.appid)
        except RateLimited as err:
            return self._rate_limited(item.id, now, st, err)
        except SteamError as err:
            fails = item.fail_count + 1
            retry = RETRY_STEPS[min(fails, len(RETRY_STEPS)) - 1]
            streak = int(st["error_streak"]) + 1
            with conn:
                db.log_fetch(conn, now_dt, item.id, "error", str(err))
                conn.execute(
                    "UPDATE items SET fail_count = ?, next_try_at = ?, last_try_at = ?, last_error = ? WHERE id = ?",
                    (fails, db.iso(now_dt + timedelta(seconds=retry)), db.iso(now_dt), str(err), item.id),
                )
            values = {"error_streak": streak}
            if streak >= self.config.error_streak_limit:
                pause = min(60 * 2 ** (streak - self.config.error_streak_limit), self.config.error_pause_max)
                values["paused_until"] = now + pause
                log.warning("%d błędów z rzędu — pauza %d s (%s)", streak, pause, err)
            self._set_state(**values)
            log.info("Błąd: %s — ponowię za %d s (%s)", item.name, retry, err)
            return "error"

        if not result.found:
            retry_at = now_dt + timedelta(hours=self.config.not_found_retry_hours)
            with conn:
                db.log_fetch(conn, now_dt, item.id, "not_found")
                conn.execute(
                    "UPDATE items SET status = 'not_found', fail_count = 0, force_refresh = 0, next_try_at = ?, "
                    "last_try_at = ?, last_error = ? WHERE id = ?",
                    (db.iso(retry_at), db.iso(now_dt), "Steam nie zna przedmiotu o takiej nazwie", item.id),
                )
            self._set_state(error_streak=0)
            log.info("Nie znaleziono na Steamie: %s", item.name)
            return "not_found"

        if result.lowest is None and result.median is None:
            # Steam odpowiada "success" bez żadnej ceny: zła nazwa (np. inna wielkość liter)
            # albo przedmiot bez ofert i bez sprzedaży. Nie zapisujemy pustej ceny i próbujemy później.
            retry_at = now_dt + timedelta(hours=self.config.no_data_retry_hours)
            with conn:
                db.log_fetch(conn, now_dt, item.id, "empty")
                conn.execute(
                    "UPDATE items SET status = 'no_data', fail_count = 0, force_refresh = 0, next_try_at = ?, "
                    "last_try_at = ?, last_error = ? WHERE id = ?",
                    (db.iso(retry_at), db.iso(now_dt),
                     "Steam nie podał ceny — sprawdź nazwę albo przedmiot nie ma ofert ani sprzedaży", item.id),
                )
            self._set_state(error_streak=0)
            log.info("%s: Steam nie podał ceny (zła nazwa albo brak ofert i sprzedaży)", item.name)
            return "empty"

        with conn:
            db.save_price(conn, item.id, self.currency, result.lowest, result.median, result.volume,
                          when=now_dt, tz=self.config.tz)
            db.log_fetch(conn, now_dt, item.id, "ok")
            first_price = portfolio.valuation(result.median, result.lowest)
            if first_price is not None:
                # zakupy z etapu 1 bez żadnej ceny dostają szacunek z pierwszej pobranej ceny
                cur = conn.execute(
                    "UPDATE transactions SET unit_price = ? WHERE item_id = ? AND estimated = 1 AND unit_price = 0",
                    (first_price, item.id),
                )
                if cur.rowcount:
                    db.bump_revision(conn)
            conn.execute(
                "UPDATE items SET status = 'ok', last_ok_at = ?, last_try_at = ?, next_try_at = NULL, "
                "fail_count = 0, last_error = NULL, force_refresh = 0 WHERE id = ?",
                (db.iso(now_dt), db.iso(now_dt), item.id),
            )
        values: dict[str, float] = {"error_streak": 0, "ratelimit_streak": 0}
        if st["slowdown"] > 1.0 and now - st["slowdown_changed_at"] > 24 * 3600:
            values["slowdown"] = max(1.0, st["slowdown"] / 1.5)
            values["slowdown_changed_at"] = now
        self._set_state(**values)
        log.info("%s: mediana %s, najniższa %s, sprzedaż %s", item.name,
                 format_money(result.median, self.currency), format_money(result.lowest, self.currency),
                 result.volume if result.volume is not None else "—")
        return "ok"

    # ----- pętla -----

    def stop(self, *_args) -> None:
        self._stop.set()

    def run(self) -> None:
        """Pętla na zawsze (do SIGTERM od systemd albo Ctrl+C)."""
        try:
            signal.signal(signal.SIGTERM, self.stop)
        except ValueError:  # nie w głównym wątku (np. testy)
            pass
        log.info("Worker start: zapytanie co %d s, przedmiot max co %g h, waluta %s",
                 self.config.interval, self.config.min_age_hours, self.currency)
        self._set_state(interval=self.config.interval, min_age_hours=self.config.min_age_hours)
        removed = db.remove_empty_prices(self.conn)
        if removed:
            log.info("Usunięto %d pustych odpowiedzi Steama zapisanych jako ceny", removed)
        try:
            while not self._stop.is_set():
                self._heartbeat()
                self.maybe_refresh_catalog()
                self.maybe_refresh_skinport()
                try:
                    wait = self.step()
                except sqlite3.OperationalError as err:  # np. chwilowo zablokowana baza
                    log.warning("Baza: %s — ponowię za 10 s", err)
                    wait = 10.0
                if wait > 0:
                    self._stop.wait(min(wait, 5.0))  # krótkie odcinki: szybka reakcja na nowe przedmioty i Ctrl+C
        except KeyboardInterrupt:
            pass
        log.info("Worker zatrzymany")

    def maybe_refresh_catalog(self, session=None) -> bool:
        """Raz na jakiś czas sprawdza, czy pobrać katalog nazw (pusty, starszy niż tydzień albo zamówiony w panelu)."""
        now = self.clock()
        if now - self._last_catalog_check < 60:
            return False
        self._last_catalog_check = now
        if not catalog.needs_refresh(self.conn, self.config.catalog_max_age_days):
            return False
        requested = db.get_meta(self.conn, "catalog_refresh_requested") == "1"
        last_attempt = db.from_iso(db.get_meta(self.conn, "catalog_last_attempt"))
        if (not requested and last_attempt is not None
                and (db.now_utc() - last_attempt).total_seconds() < self.config.catalog_retry_hours * 3600
                and catalog.count(self.conn) > 0):
            return False
        if (not requested and last_attempt is not None and catalog.count(self.conn) == 0
                and (db.now_utc() - last_attempt).total_seconds() < 600):
            return False  # pusty katalog i świeża porażka: kolejna próba za 10 min
        log.info("Pobieram katalog przedmiotów…")
        try:
            n = catalog.refresh(self.conn, self.config.catalog_url, session)
        except catalog.CatalogError as err:
            log.warning("Katalog: %s", err)
            return False
        log.info("Katalog przedmiotów: %d nazw", n)
        return True

    def maybe_refresh_skinport(self, session=None) -> bool:
        """Co kilka godzin (albo na życzenie z panelu) pobiera ceny ze Skinporta — inny serwer niż Steam."""
        now = self.clock()
        if not self.config.skinport or now - self._last_skinport_check < 60:
            return False
        self._last_skinport_check = now
        if not skinport.needs_refresh(self.conn, self.config.skinport_hours, self.config.skinport_retry_minutes):
            return False
        try:
            priced, missing = skinport.refresh(self.conn, self.currency, session, self.config.tz)
        except skinport.SkinportError as err:
            log.warning("Skinport: %s", err)
            return False
        log.info("Skinport: ceny dla %d przedmiotów%s", priced,
                 f", {missing} bez sprzedaży na Skinporcie (szacunek ze Steama)" if missing else "")
        return True

    def _heartbeat(self) -> None:
        now = self.clock()
        if now - self._last_heartbeat < 20:
            return
        self._last_heartbeat = now
        self._set_state(heartbeat=now)
        if now - self._last_prune > 3600:
            db.prune_log(self.conn, _ts(now) - timedelta(days=14))
            self._last_prune = now

    def run_until_idle(self, on_result=None) -> int:
        """Tryb jednorazowy (`python -m tracker update`): pobiera wszystko, co czeka, i kończy.

        Zwraca 0, a 2 przy blokadzie 429.
        """
        while True:
            now = self.clock()
            st = self.state()
            if st["paused_until"] > now:
                return 2
            pos, _ = self.pick(now)
            if pos is None:
                return 0
            if st["last_request_at"]:
                wait = st["last_request_at"] + self.config.interval - now
                if wait > 0:
                    time.sleep(wait)
                    now = self.clock()
            outcome = self.fetch(pos, now, st)
            if on_result:
                on_result(pos, outcome)
            if outcome == "ratelimited":
                return 2
            if outcome == "error" and self.state()["paused_until"] > self.clock():
                return 1


def status(conn: sqlite3.Connection, config: WorkerConfig, now: datetime | None = None) -> dict:
    """Podsumowanie stanu workera do panelu i `python -m tracker status`."""
    now = now or db.now_utc()
    ts = now.timestamp()

    def f(key: str) -> float:
        try:
            return float(db.get_meta(conn, f"worker_{key}") or 0)
        except ValueError:
            return 0.0

    heartbeat = f("heartbeat")
    paused_until = f("paused_until")
    slowdown = f("slowdown") or 1.0
    base_interval = f("interval") or config.interval  # ustawienia działającego workera
    min_age_hours = f("min_age_hours") or config.min_age_hours
    interval = base_interval * slowdown

    tracked = [p for p in portfolio.positions(conn) if p.tracked]
    never = sum(1 for p in tracked if p.item.last_ok_at is None and p.item.status == "ok")
    errors = [p for p in tracked if p.item.fail_count > 0 or p.item.status in ("not_found", "no_data")]
    ages = [(now - db.from_iso(p.item.last_ok_at)).total_seconds() / 3600 for p in tracked if p.item.last_ok_at]
    stale = sum(1 for a in ages if a > 24)

    counts = db.log_counts_since(conn, now - timedelta(hours=24))
    cycle_hours = max(min_age_hours, len(tracked) * interval / 3600) if tracked else 0

    return {
        "alive": heartbeat > 0 and ts - heartbeat < 180,
        "heartbeat": _ts(heartbeat) if heartbeat else None,
        "paused": paused_until > ts,
        "paused_until": _ts(paused_until) if paused_until > ts else None,
        "last_request": _ts(f("last_request_at")) if f("last_request_at") else None,
        "interval": interval,
        "base_interval": base_interval,
        "min_age_hours": min_age_hours,
        "slowdown": slowdown,
        "per_day": int(86400 / interval),
        "tracked": len(tracked),
        "never": never,
        "stale": stale,
        "errors": errors,
        "avg_age_hours": sum(ages) / len(ages) if ages else None,
        "max_age_hours": max(ages) if ages else None,
        "cycle_hours": cycle_hours,
        "requests_24h": sum(counts.values()),
        "counts_24h": counts,
        "last_ratelimit": _ts(f("last_ratelimit_at")) if f("last_ratelimit_at") else None,
    }
