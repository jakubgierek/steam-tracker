# Steam Tracker

Prywatny tracker inwestycji w przedmioty CS2 (i inne ze **Steam Community Market**). Zapisujesz swoje zakupy (ilość, cena, data), a program sam pobiera ceny, liczy wartość kolekcji za prawdziwe pieniądze, zysk i stratę oraz rysuje wykres wartości w czasie — także wstecz, od dnia zakupu.

![Panel Steam Trackera (dane przykładowe)](docs/panel.png)

## Co potrafi

- **Panel www** z wykresem wartości kolekcji na tle zainwestowanej kwoty i wartości wg Steama, zyskiem/stratą w zł i %, zmianą od wczoraj, zyskiem ze sprzedaży i tabelą wszystkich pozycji (sortowanie, wyszukiwarka). Działa też na telefonie.
- **Wycena względem ceny Steama z dnia zakupu.** Każdy zakup jest porównany z ceną Steama z tamtego dnia: wartość = bieżąca cena Steama × (Twoja cena / cena Steama wtedy). Kupiłeś 25% taniej niż na Steamie — przedmiot jest wyceniany 25% poniżej bieżącej ceny Steama. Gdy działa Skinport, pierwszeństwo ma jego mediana sprzedaży. Wartość po samych cenach Steama widać obok.
- **Gotówka i środki Steam.** Przy każdej transakcji zaznaczasz środki: przy kupnie — czy zapłaciłeś gotówką (np. na CSFloacie), czy środkami z portfela Steam; przy sprzedaży — gdzie trafiły pieniądze. Podsumowanie i strona „Analiza” pokazują, ile zainwestowałeś gotówki, a ile środków ze Steama (1 zł z portfela = 1 zł gotówki).
- **Wykres od dnia zakupu.** Worker pobiera raz dla każdego przedmiotu historię sprzedaży ze Steama (dziennie, od pojawienia się przedmiotu na rynku), więc zakupy sprzed lat od razu mają wykres.
- **Worker**, który pobiera ceny bez przerwy, równym tempem przez całą dobę. Każdy przedmiot dostaje nową cenę najczęściej co 12 h. Gdy pobranie się nie uda, ponawia je po kilkudziesięciu sekundach, a gdy Steam zablokuje zapytania, robi przerwę.
- **Każdy zakup zapisuje się osobno**, więc dokupienie tego samego przedmiotu po innej cenie liczy się poprawnie (średnia cena zakupu). Sprzedaż daje zysk zrealizowany.
- **Podpowiadanie nazw** z katalogu wszystkich przedmiotów CS2 (ponad 46 tys., z obrazkami): wpisujesz „redline ft” albo „karambit doppler fn” i wybierasz z listy. Nazwy wpisane z inną wielkością liter poprawiają się same, a literówki są wyłapywane z podpowiedzią poprawnej nazwy.
- **Strona „Analiza”** z wykresami: zysk/strata w czasie, zmiana dzienna, zakupy w miesiącach, gotówka i środki Steam w czasie, podział portfela wg kategorii, największe pozycje, najlepsze i najgorsze pozycje, gotówka czy środki Steam (koszt posiadanych, wydane, ze sprzedaży, zysk).
- **Legenda wykresów to przełączniki:** kliknięciem ukrywasz albo pokazujesz serie (np. tylko wartość wg Steama i wartość portfela, albo nic). Wybór jest pamiętany w przeglądarce.
- **Strona przedmiotu** z wykresem ceny, listą transakcji (edycja, usuwanie), zmianą nazwy i przyciskiem „Pobierz cenę teraz”.
- **Import i eksport CSV** w tym samym formacie: setki zakupów naraz z Excela, a eksport wczytasz z powrotem (np. do nowej bazy).
- **Komendy terminala** do wszystkiego, co jest w panelu.

## Wymagania

- **Python 3.10 lub nowszy** ([python.org](https://www.python.org/downloads/); na Windowsie zaznacz w instalatorze „Add python.exe to PATH”),
- **git** (albo pobranie projektu jako ZIP z GitHuba),
- do pracy 24/7: **serwer z Ubuntu** (20.04 lub nowszym) z dostępem przez SSH i uprawnieniami `sudo` (np. darmowa maszyna w Oracle Cloud). Jeśli systemowy Python jest starszy niż 3.10 (np. Ubuntu 20.04 ma 3.8), skrypt instalacyjny sam pobierze Pythona 3.12 przez [uv](https://docs.astral.sh/uv/), nie ruszając systemowego.

---

## Część 1. Uruchomienie na własnym komputerze

Dobre na start i do sprawdzenia, jak to działa. Ceny pobierają się tylko wtedy, gdy komputer jest włączony.

### 1. Pobierz projekt

```bash
git clone https://github.com/jakubgierek/steam-tracker.git
cd steam-tracker
```

Bez gita: na GitHubie **Code → Download ZIP**, rozpakuj i otwórz terminal w tym folderze.

### 2. Zainstaluj biblioteki

**Windows (PowerShell):**

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Jeśli PowerShell nie pozwala uruchomić `Activate.ps1`, wpisz raz `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` i spróbuj ponownie.

**Linux / macOS:**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Przy każdym kolejnym otwarciu terminala aktywuj środowisko jeszcze raz (druga linijka).

### 3. Uruchom panel

```bash
python -m tracker web
```

Otwórz w przeglądarce **http://127.0.0.1:8080**. Panel działa, dopóki ten terminal jest otwarty (Ctrl+C kończy).

Waluta to domyślnie złotówki. Żeby śledzić ceny w innej walucie, przy **pierwszym** uruchomieniu dodaj np. `--currency EUR`: `python -m tracker --currency EUR web`. Później waluty bazy nie da się zmienić.

### 4. Dodaj przedmioty

W panelu kliknij **Dodaj** i wpisz:

- **przedmiot**: zacznij pisać po angielsku (np. `redline ft`, `clutch`, `karambit doppler fn`) i wybierz z listy podpowiedzi. Działają skróty stanów `fn`, `mw`, `ft`, `ww`, `bs` i `st` dla StatTrak™. Możesz też wkleić link do przedmiotu z [rynku Steam](https://steamcommunity.com/market/);
- **ilość**, **cenę za sztukę** i **datę zakupu**.

Podpowiedzi działają, gdy worker pobierze katalog przedmiotów — robi to sam przy pierwszym uruchomieniu (ok. minuty) i potem raz w tygodniu. Ręcznie: `python -m tracker catalog`.

Ten sam przedmiot kupiony kilka razy dodajesz po prostu ponownie. Zaznacz „Tylko obserwuj cenę”, żeby śledzić przedmiot, którego nie masz. Dużo zakupów naraz dodasz przez **Import** (format opisany niżej, w sekcji [Import CSV](#import-csv)).

### 5. Pobierz ceny

Otwórz **drugi terminal** w folderze projektu, aktywuj środowisko (krok 2) i uruchom:

```bash
python -m tracker worker
```

Worker pobiera ceny co 60 s i działa, dopóki go nie zamkniesz (Ctrl+C). Zamiast niego możesz też raz na jakiś czas pobrać wszystko, co czeka, i zakończyć:

```bash
python -m tracker update
```

Po pobraniu cen odśwież panel: pojawią się wartości, zysk/strata i wykres (punkt na wykresie przybywa raz dziennie).

---

## Część 2. Serwer z Ubuntu, żeby działało 24/7

Tu worker i panel działają jako usługi systemowe: same startują po restarcie serwera i wstają po awarii. Panel nasłuchuje tylko na samym serwerze (`127.0.0.1`), więc **nie otwieraj żadnych portów** w zaporze ani w panelu dostawcy chmury.

W przykładach `UŻYTKOWNIK` to Twój login na serwerze (na Oracle Cloud i wielu innych to `ubuntu`), a `ADRES_SERWERA` to jego publiczny adres IP.

### 1. Połącz się z serwerem

Z Windowsa (PowerShell) albo Linuksa/macOS:

```bash
ssh -i ścieżka/do/klucza UŻYTKOWNIK@ADRES_SERWERA
```

### 2. Pobierz projekt

```bash
sudo apt-get update && sudo apt-get install -y git
git clone https://github.com/jakubgierek/steam-tracker.git
cd steam-tracker
```

### 3. (Opcjonalnie) Przenieś bazę z komputera

Jeśli wcześniej używałeś trackera na komputerze, skopiuj plik `data/tracker.db` na serwer **przed** instalacją. Najpierw na serwerze utwórz folder:

```bash
mkdir -p ~/steam-tracker/data
```

Potem w **nowym** terminalu na swoim komputerze, w folderze projektu:

```bash
scp -i ścieżka/do/klucza data/tracker.db UŻYTKOWNIK@ADRES_SERWERA:~/steam-tracker/data/
```

Można też użyć FileZilli albo WinSCP.

### 4. Zainstaluj

Na serwerze, w folderze `steam-tracker`:

```bash
bash deploy/install.sh
```

Skrypt:

1. instaluje potrzebne pakiety (Python, venv, sqlite3, curl), a gdy systemowy Python jest starszy niż 3.10 — Pythona 3.12 przez uv,
2. tworzy środowisko `.venv` i instaluje biblioteki,
3. tworzy plik ustawień `/etc/steam-tracker.env`,
4. instaluje i uruchamia usługi:

| Usługa | Co robi |
|---|---|
| `steam-tracker-worker` | pobiera ceny bez przerwy |
| `steam-tracker-web` | panel na `127.0.0.1:8080` |
| `steam-tracker-backup.timer` | codziennie o 4:17 kopia bazy do `data/backups/` (zostaje 14 ostatnich) |

Na końcu powinien wypisać „Gotowe. Panel działa…”.

### 5. Sprawdź, czy działa

```bash
.venv/bin/python -m tracker status          # stan pobierania
journalctl -u steam-tracker-worker -f       # logi workera na żywo (Ctrl+C wychodzi z podglądu)
```

### 6. Otwórz panel

Najprostszy i bezpieczny sposób to **tunel SSH**. Na swoim komputerze, w nowym terminalu:

```bash
ssh -i ścieżka/do/klucza -L 8080:127.0.0.1:8080 UŻYTKOWNIK@ADRES_SERWERA
```

Dopóki to okno jest otwarte, panel jest pod **http://localhost:8080** w przeglądarce na Twoim komputerze.

**Dostęp z telefonu / spoza domu.** Panel **nie ma własnego logowania**, więc nie wystawiaj portu 8080 do internetu. Użyj rozwiązania, które dodaje logowanie przed panelem, np. **Cloudflare Tunnel + Cloudflare Access** (własna domena, logowanie mailem) albo prywatnej sieci typu **Tailscale**.

### 7. Dodaj przedmioty

Tak samo jak w części 1 (krok 4), tylko w panelu otwartym przez tunel. Worker na serwerze zajmie się resztą.

---

## Obsługa serwera

**Zmiana ustawień** (tempo pobierania, port…):

```bash
sudo nano /etc/steam-tracker.env
sudo systemctl restart steam-tracker-worker steam-tracker-web
```

**Aktualizacja do nowej wersji:**

```bash
cd ~/steam-tracker
git pull
bash deploy/install.sh
```

Baza jest automatycznie dostosowywana do nowej wersji. Przed przebudową starszej bazy powstaje jej kopia (`data/tracker.db.v1-backup`).

**Przywrócenie kopii zapasowej:**

```bash
sudo systemctl stop steam-tracker-worker steam-tracker-web
cp data/backups/tracker-RRRR-MM-DD.db data/tracker.db
rm -f data/tracker.db-wal data/tracker.db-shm
sudo systemctl start steam-tracker-worker steam-tracker-web
```

Kopie leżą na tym samym dysku co baza. Warto co jakiś czas ściągnąć jedną na komputer (`scp` albo FileZilla).

**Odinstalowanie:**

```bash
sudo systemctl disable --now steam-tracker-worker steam-tracker-web steam-tracker-backup.timer
sudo rm /etc/systemd/system/steam-tracker-* /etc/steam-tracker.env
sudo systemctl daemon-reload
rm -rf ~/steam-tracker        # usuwa też bazę — najpierw zrób kopię, jeśli jej potrzebujesz
```

---

## Jak liczy

| | |
|---|---|
| **Wycena** | mediana sprzedaży na Skinporcie z 7 dni (przy małym ruchu: z 30 albo 90 dni) |
| **Bez ceny ze Skinporta** | cena Steama × (Twoja cena / cena Steama z dnia zakupu), oznaczone „≈” |
| **Cena Steama** | mediana ostatnich transakcji na Steamie; gdy jej nie ma — najniższa oferta |
| **Przeszłość na wykresie** | dzienne mediany z historii Steama (przeliczone kursem NBP, jeśli Steam podał je w innej walucie), przeskalowane do cen Skinporta stosunkiem z pierwszego dnia, w którym przedmiot miał obie ceny |
| **Zainwestowano** | koszt sztuk, które nadal masz (średnia cena zakupu × ilość), z podziałem na gotówkę i środki Steam — sprzedaż zdejmuje koszt z obu części proporcjonalnie |
| **Zysk / strata** | wartość − zainwestowano |
| **Zrealizowany** | przy sprzedaży: (cena sprzedaży − średnia cena zakupu) × sprzedane sztuki |
| **Brak ceny** | przedmiot przed pierwszym pobraniem liczony jest po cenie zakupu (zysk 0), żeby wykres nie skakał |

Prowizja przy sprzedaży nie jest odejmowana od wartości — to cena, po której przedmiot się sprzedaje. Przy sprzedaży wpisuj kwotę, którą faktycznie dostałeś za sztukę (po prowizji rynku). Kwoty są przechowywane w groszach (liczby całkowite), więc nie ma błędów zaokrągleń.

## Katalog przedmiotów

Podpowiedzi i sprawdzanie nazw korzystają z katalogu wszystkich przedmiotów CS2, które da się sprzedać na rynku (skiny we wszystkich stanach, StatTrak™ i Souvenir, naklejki, skrzynie, kapsuły, klucze, agenci, naszywki, breloczki, zestawy muzyczne, graffiti…). Źródłem są otwarte dane [ByMykel/CSGO-API](https://github.com/ByMykel/CSGO-API), generowane z plików gry. Pobieranie katalogu nie jest zapytaniem do Steama, więc nie zużywa limitu.

- Worker pobiera katalog przy pierwszym starcie i odświeża go raz w tygodniu; na stronie **Status** jest przycisk „Pobierz katalog teraz”.
- Po pobraniu nazwy różniące się tylko wielkością liter (np. `clutch case`) same zmieniają się na poprawne (`Clutch Case`). Jeśli ten sam przedmiot był dodany dwa razy pod różnymi nazwami, łączy się w jeden.
- Przedmiot o nazwie spoza katalogu dostaje w tabeli znaczek „? popraw nazwę”, a na jego stronie są podpowiedzi i pole **Zmień nazwę**.
- Nowość, której jeszcze nie ma w katalogu, dodasz zaznaczając „Dodaj mimo to” (w terminalu: `--force`).
- Katalog obejmuje tylko CS2. Przedmioty z innych gier dodajesz linkiem z rynku, bez sprawdzania nazwy.

## Pobieranie cen i limity Steama

Steam nie ma oficjalnego API do cen z rynku. Tracker korzysta z endpointu `market/priceoverview`, którego używa sama strona rynku. Steam nie publikuje limitów, ale blokuje adresy IP, które pytają za często (odpowiedź **429**). Dlatego worker:

- wysyła **jedno zapytanie co 60 s** (1440 na dobę), równo przez całą dobę;
- odpytuje dany przedmiot **najwyżej co 12 h** (maksymalnie 2× dziennie);
- ustala kolejkę tak: „Pobierz cenę teraz” → ponowienia po błędzie → nowe przedmioty bez ceny → najdłużej nieaktualne. Droższe pozycje mają pierwszeństwo (waga rośnie logarytmicznie z wartością), ale tanie też dostają swoją kolej;
- po **błędzie** sieci albo Steama ponawia ten przedmiot po 30 s, 1 min, 2 min, 5 min… (najrzadziej co 1 h). Kilka błędów z rzędu = krótka pauza całego workera;
- po **429** robi pauzę 15 min, potem 30 min, 1 h… (maks. 6 h) i zwalnia tempo ×1,5. Pytanie w trakcie blokady tylko ją przedłuża. Normalne tempo wraca po dobie bez blokady;
- trzyma stan (pauzy, tempo, ostatnie zapytanie) w bazie, więc restart nie zaczyna od nowa i nie pyta Steama w trakcie blokady.

Jak często odświeżane są ceny przy domyślnym tempie:

| Liczba śledzonych przedmiotów | Pełny obieg |
|---|---|
| do 720 | co 12 h (2× dziennie) |
| 1 440 | co ~24 h |
| 3 000 | średnio co ~50 h (droższe częściej) |

Aktualny stan widać w panelu na stronie **Status**: tempo, wiek cen, błędy i ostatnie zapytania. Przedmioty sprzedane w całości nie są już odpytywane.

## Wycena i środki

### Każdy zakup porównany z ceną Steama z dnia zakupu

Mnożnik zakupu = Twoja cena / cena Steama z dnia zakupu (najwyżej 1 — wycena nie jest wyższa niż cena Steama). Przykład: kupione po 1,77 zł, gdy na Steamie było 2,52 zł → mnożnik 0,70; przy dzisiejszej cenie Steama 2,27 zł wartość to ≈ 1,59 zł. Kupione na Steamie po cenie rynkowej → mnożnik ok. 1, czyli po prostu cena Steama.

Mnożnik przedmiotu to średnia mnożników jego zakupów ważona liczbą sztuk (na wykresie: tylko zakupów do danego dnia).

- Cena Steama „z dnia zakupu” to średnia z tego dnia; bez niej — z najbliższego dnia do tygodnia wcześniej, a potem do 3 dni później. Przy zakupie widać, z jakiej ceny wyszedł mnożnik („Steam wtedy: 2,85 zł”), a jeśli pamiętasz ją inaczej, wpisz ją w polu „Cena Steama w dniu zakupu” (dodawanie i edycja zakupu, kolumna `cena_steam` w CSV) — wtedy ma pierwszeństwo przed historią.
- Zakup bez ceny Steama z tamtego dnia (historia się jeszcze pobiera): za środki Steam liczony ×1, a za gotówkę dostaje **mnożnik zastępczy** — medianę Twoich pozostałych zakupów za gotówkę (gdy jest ich co najmniej 5) albo wartość ustawioną ręcznie (`python -m tracker ratio 0,75`, `ratio auto`). Bez tego liczony jest po cenie Steama, dopóki historia nie dojdzie.

### Środki: gotówka albo portfel Steam

Każda transakcja ma pole **Środki** (dodawanie i edycja, kolumna `środki` w CSV):

- **kupno** — czym zapłaciłeś: gotówką (np. CSFloat) albo środkami z portfela Steam,
- **sprzedaż** — gdzie trafiły pieniądze: do ręki (gotówka) albo na portfel Steam.

Środki nie zmieniają wyceny — służą do pokazania, ile zainwestowałeś gotówki, a ile środków ze Steama: w kafelkach „Zainwestowano” i „Zrealizowany” na stronie głównej oraz na stronie **Analiza** (wykres w czasie i tabela: koszt posiadanych, wydane na zakupy, ze sprzedaży, zysk ze sprzedaży). 1 zł z portfela liczy się jak 1 zł gotówki.

- **Domyślne środki** (strona Status albo `python -m tracker funds cash|steam`) są zaznaczone w nowych transakcjach i dotyczą transakcji bez wpisanych środków, np. z importu bez tej kolumny.
- Na stronie przedmiotu, pod transakcjami, są przyciski **„Wszystkie zakupy tego przedmiotu zapłacone: gotówką / środkami Steam”**.
- Po aktualizacji z wersji 0.7 zakupy oznaczone jako CSFloat dostają środki „gotówka”, a zakupy ze Steama — „środki Steam”; domyślny rynek staje się domyślnymi środkami. Sprzedaże nie miały rynku, więc mają domyślne środki — popraw te, które poszły na portfel Steam.

### Ceny ze Skinporta

Skinport ma publiczne API bez klucza, z cenami od razu w PLN: jedno zapytanie zwraca medianę sprzedaży wszystkich przedmiotów CS2 z ostatnich 24 h, 7, 30 i 90 dni. Worker odświeża je co 3 h (`STEAM_TRACKER_SKINPORT_HOURS`). To inny serwer niż Steam, więc nie zużywa limitu Steama. Na stronie **Status** jest przycisk „Pobierz teraz”, a w terminalu `python -m tracker skinport`.

- Skinport wymaga kompresji Brotli — pakiet `brotli` instaluje się z `requirements.txt`.
- Dla Dopplerów i innych przedmiotów z fazami Skinport podaje ceny każdej fazy osobno; bez wpisu ogólnego tracker bierze medianę faz ważoną liczbą sprzedaży (nie wie, jaką fazę masz).
- Ceny Skinporta są zwykle blisko CSFloata (czasem o kilka procent wyżej).
- Skinport stoi za Cloudflare, który **blokuje część adresów serwerów w chmurze** (np. Oracle Cloud): odpowiedź 403 ze stroną HTML zamiast danych. Tracker pokazuje to na stronie Status, próbuje wtedy raz na dobę, a wycenia mnożnikiem z zakupów.
- Wyłączenie: `STEAM_TRACKER_SKINPORT=0` — wtedy wycena jest po cenie Steama × mnożnik.

## Historia cen sprzed uruchomienia

Nowy rynek Steama (od listopada 2026) ma metodę `market/actions?q=QueryPriceHistory`, która bez logowania zwraca całą historię sprzedaży przedmiotu: dziennie, a z ostatnich ~30 dni co godzinę. Worker pobiera ją **raz dla każdego przedmiotu**, w tym samym tempie co zwykłe zapytania: po nowych przedmiotach i ponowieniach, ale przed zwykłym odświeżeniem cen młodszych niż 36 h. Przy 500 przedmiotach cała historia schodzi w ok. 8–9 h, a ceny w tym czasie starzeją się najwyżej o kilka godzin więcej niż zwykle. Zapisuje dzienne mediany od tygodnia przed pierwszym zakupem (minimum rok wstecz), tylko w dni, w których worker sam nie pobrał ceny.

- Steam podaje historię w walucie zależnej od kraju serwera (np. USD) i nie da się jej wybrać. Tracker przelicza ją kursem średnim NBP z danego dnia ([api.nbp.pl](https://api.nbp.pl), bez klucza); w weekendy i święta obowiązuje ostatni wcześniejszy kurs. Pobrane kursy zostają w bazie.
- Dodanie zakupu starszego niż pobrana historia sprawia, że worker pobierze ją jeszcze raz.
- Postęp i błędy widać na stronie **Status** („Historia cen ze Steama”). Ręcznie: `python -m tracker backfill "Clutch Case"` (od razu, z wynikiem), `--all` (wszystko od nowa), `--raw` (surowa odpowiedź Steama, do diagnostyki).
- Wyłączenie: `STEAM_TRACKER_HISTORY=0`.

## Import CSV

Panel → **Import** (wgraj plik albo wklej wiersze) albo `python -m tracker import zakupy.csv`. Jeden wiersz = jeden zakup lub sprzedaż, kolumny rozdzielone średnikiem (tak zapisuje polski Excel: „CSV UTF-8” albo „CSV rozdzielany średnikami”):

```
nazwa;ilość;cena;data;typ;środki;cena_steam
AK-47 | Redline (Field-Tested);2;52,10;2026-11-03;;steam
https://steamcommunity.com/market/listings/730/Revolution%20Case;50;4,20;03.11.2026;;gotówka;5,90
Dreams & Nightmares Case;10;7,50;2026-12-01;sprzedaż
Kilowatt Case;;;;;obserwowany
```

- **nazwa**: jak na rynku Steam (po angielsku, ze stanem w nawiasie; wielkość liter nie ma znaczenia) albo link do przedmiotu na rynku. Nazwy spoza katalogu są zgłaszane z podpowiedzią poprawnej;
- **ilość** i **cena** za sztukę: razem albo wcale (sama nazwa = tylko obserwowanie ceny);
- **data**: `RRRR-MM-DD` albo `DD.MM.RRRR`; pusta = dzisiaj;
- **typ**: pusty / `kupno` albo `sprzedaż`;
- **środki**: `gotówka` albo `steam` (kupno: czym zapłaciłeś, sprzedaż: gdzie trafiły pieniądze; pusty = domyślne środki ustawione w panelu); `obserwowany` = tylko obserwowanie ceny, bez ilości i ceny (to samo co sama nazwa). Stare pliki z kolumną „rynek” też działają: `csfloat` = gotówka, `steam` = środki Steam;
- **cena_steam** (opcjonalnie): cena Steama w dniu zakupu, z którą porównany jest zakup; pusta = z historii Steama. Nagłówek jest opcjonalny.

Najpierw widzisz podgląd. Przy jakimkolwiek błędzie nic nie jest zapisywane, a panel pokazuje numery wierszy do poprawienia.

**Eksport:** na stronie Import przycisk „Pobierz eksport CSV” (albo `python -m tracker export plik.csv`) zapisuje wszystkie transakcje i obserwowane przedmioty w tym samym formacie — ze środkami wpisanymi przy każdej transakcji i „obserwowany” przy obserwowanych. Taki plik można edytować i wczytać z powrotem, np. do nowej, pustej bazy. Wczytanie go ponownie do tej samej bazy doda transakcje drugi raz.

## Komendy terminala

Na serwerze zamiast `python` używaj `.venv/bin/python` (albo najpierw `source .venv/bin/activate`).

```bash
python -m tracker buy "AK-47 | Redline (Field-Tested)" 2 52,10 --date 2026-11-03 --funds cash   # zakup (alias: add)
python -m tracker sell redline 1 60,00 --funds steam  # sprzedaż na portfel Steam (wystarczy fragment nazwy)
python -m tracker watch "Kilowatt Case"             # tylko obserwuj cenę
python -m tracker show                              # pozycje z zyskiem/stratą (--all: też sprzedane)
python -m tracker tx [redline]                      # lista transakcji
python -m tracker history redline                   # historia cen
python -m tracker import zakupy.csv                 # import CSV
python -m tracker export zakupy.csv                 # eksport CSV (format importu)
python -m tracker update [--force]                  # jednorazowe pobranie cen
python -m tracker worker                            # pobieranie bez przerwy
python -m tracker web [--port 8080]                 # panel www
python -m tracker status                            # stan workera
python -m tracker backup [--keep 14]                # kopia bazy
python -m tracker rename "genesis terminal" "Sealed Genesis Terminal"   # zmień nazwę (łączy z istniejącym)
python -m tracker catalog                           # pobierz katalog przedmiotów teraz
python -m tracker skinport                          # pobierz ceny Skinporta teraz
python -m tracker funds [cash|steam]                # domyślne środki transakcji (i podsumowanie wyceny)
python -m tracker ratio [0,75|auto]                 # mnożnik zastępczy dla zakupów za gotówkę bez historii
python -m tracker backfill "Clutch Case" [--raw]    # historia cen jednego przedmiotu teraz (--all: wszystkie od nowa)
python -m tracker remove redline --yes              # usuń przedmiot razem z historią
```

Przedmioty z innych gier: `--appid` (np. 440 = Team Fortress 2, 570 = Dota 2) albo po prostu link z rynku.

## Ustawienia

Zmienne środowiskowe (na serwerze w `/etc/steam-tracker.env`) albo opcje w komendzie:

| Zmienna | Opcja | Domyślnie | Znaczenie |
|---|---|---|---|
| `STEAM_TRACKER_INTERVAL` | `--interval` | `60` | sekundy między zapytaniami do Steama |
| `STEAM_TRACKER_MIN_AGE_HOURS` | `--min-age` | `12` | jeden przedmiot najczęściej co tyle godzin |
| `STEAM_TRACKER_TZ` | `--tz` | `Europe/Warsaw` | strefa czasowa dni na wykresie |
| `STEAM_TRACKER_DB` | `--db` | `data/tracker.db` | plik bazy |
| `STEAM_TRACKER_CURRENCY` | `--currency` | `PLN` | waluta nowej bazy (potem stała) |
| `STEAM_TRACKER_HOST` / `STEAM_TRACKER_PORT` | `web --host` / `web --port` | `127.0.0.1` / `8080` | adres panelu |
| `STEAM_TRACKER_CATALOG_URL` | `catalog --url` | ByMykel/CSGO-API (GitHub) | skąd pobierać katalog przedmiotów |
| `STEAM_TRACKER_SKINPORT` | — | `1` | wycena gotówkowa ze Skinporta (`0` = wyłączona) |
| `STEAM_TRACKER_SKINPORT_HOURS` | — | `3` | co ile godzin odświeżać ceny Skinporta |
| `STEAM_TRACKER_HISTORY` | — | `1` | pobieranie historii cen ze Steama (`0` = wyłączone) |

Opcje `--db`, `--currency`, `--tz`, `--interval` i `--min-age` wpisuje się przed nazwą komendy, np. `python -m tracker --interval 90 worker`.

## Rozwiązywanie problemów

| Problem | Co zrobić |
|---|---|
| Przy przedmiocie „? popraw nazwę” albo „! nie ma na Steamie” | Nazwa nie zgadza się z rynkiem. Otwórz przedmiot i popraw nazwę w polu „Zmień nazwę” (z podpowiedziami). |
| Brak podpowiedzi przy wpisywaniu nazwy | Katalog jeszcze się nie pobrał albo pobieranie się nie udało — zobacz stronę Status i kliknij „Pobierz katalog teraz”. |
| W panelu „Worker nie działa” | Na serwerze: `sudo systemctl status steam-tracker-worker` i `journalctl -u steam-tracker-worker -n 50`. Lokalnie: uruchom `python -m tracker worker`. |
| Pauza po „429” | Steam chwilowo blokuje Twój adres IP. Worker poczeka sam; nie restartuj go w kółko. Jeśli blokady wracają, zwiększ `STEAM_TRACKER_INTERVAL` (np. do 90). |
| „Address already in use” przy `web` | Port 8080 jest zajęty — uruchom z `--port 8081` (na serwerze zmień `STEAM_TRACKER_PORT`). |
| Przy zakupie „≈ szacunkowa” | Zakup przeniesiony ze starszej wersji bazy, która nie znała cen zakupu. Popraw cenę: strona przedmiotu → „edytuj”. |
| Status: „Skinport blokuje zapytania z tego serwera (403 od Cloudflare)” | Skinport nie wpuszcza adresu Twojego serwera. Nic nie trzeba robić: zakupy są wyceniane mnożnikiem z dnia zakupu. Żeby nie pytać wcale: `STEAM_TRACKER_SKINPORT=0`. |
| Status: „Skinport … brak pakietu brotli” | Na serwerze: `cd ~/steam-tracker && bash deploy/install.sh` (doinstaluje pakiety). |
| Status: błędy historii cen | Najpierw `python -m tracker backfill "<nazwa>" --raw` — pokaże, co odpowiada Steam. Steam nie dokumentuje tej metody, więc może ją zmienić; wtedy zgłoś to z wynikiem tej komendy. |
| „baza jest w walucie PLN, a podano …” | Waluta bazy jest stała. Dla innej waluty użyj osobnej bazy: `--db data/eur.db --currency EUR`. |

## Struktura projektu

```
tracker/
  steam.py      ceny i historia cen jednego przedmiotu ze Steama
  skinport.py   ceny gotówkowe ze Skinporta
  history.py    uzupełnianie wykresu historią Steama
  fx.py         kursy walut NBP
  db.py         baza SQLite (przedmioty, transakcje, ceny, log) + migracje
  portfolio.py  pozycje, średni koszt, zysk/strata, dzienna wartość portfela
  worker.py     harmonogram pobierania: tempo, priorytety, ponowienia, pauzy po 429
  catalog.py    katalog przedmiotów CS2: pobieranie, podpowiedzi, sprawdzanie nazw
  importer.py   import CSV
  cli.py        komendy terminala
  web/          panel (FastAPI + Jinja2, wykresy w czystym SVG/JS bez bibliotek)
deploy/         usługi systemd i skrypt instalacji na Ubuntu
tests/          testy (unittest)
```

## Testy

```bash
pip install -r requirements-dev.txt
python -m unittest discover -s tests -t .
```
