# Agent AI – asystent kalendarza Confluence i poczty e-mail

## 1. Opis problemu i użytkownika

Zarządzanie kalendarzem w środowiskach zespołowych opartych na Atlassian Confluence
jest czasochłonne i rozproszone. Użytkownicy muszą ręcznie tworzyć, modyfikować
i przeglądać wydarzenia, a informacje o spotkaniach często trafiają do nich przez
e-mail, co wymaga ich ręcznego przepisywania do kalendarza.

Agent AI eliminuje te powtarzalne czynności przez naturalne interfejsy językowe
i automatyczne przetwarzanie poczty przychodzącej.

**Użytkownik docelowy:**
- Pracownik biurowy lub programista korzystający na co dzień z Confluence jako centralnego narzędzia pracy zespołowej.
- Osoba obsługująca wiele zaproszeń/spotkań przychodzących e-mailem, która chce automatycznie synchronizować je z kalendarzem zespołu.

---

## 2. Wymagania i scenariusze użycia

### 2.1 Wymagania funkcjonalne

- Tworzenie wydarzeń w kalendarzu Confluence przez opis w języku naturalnym
- Odczytywanie i przeszukiwanie wydarzeń (konkretny dzień, przedział dat, słowo kluczowe)
- Modyfikacja i usuwanie istniejących wydarzeń z wyszukiwaniem po słowie kluczowym
- Automatyczne monitorowanie folderu IMAP i proponowanie dodania wydarzeń z poczty
- Wieloetapowe potwierdzanie operacji zapisu (`propose_*` → „tak"/"nie" → `confirm`/`cancel`)
- Interfejs CLI z komendami specjalnymi (`/clear`, `/tools`, `/help`, `/quit`)

### 2.2 Wymagania niefunkcjonalne

- Lokalny model LLM przez Ollama – żadne dane nie opuszczają sieci lokalnej
- Walidacja wszystkich danych wejściowych narzędzi przez Pydantic (błędy trafiają z powrotem do modelu jako Observation, nie przerywają programu)
- Wątek monitorowania poczty działa jako daemon i nie blokuje głównej pętli CLI
- Wirtualne środowisko venv i plik `requirements.txt`
- Modularna struktura: `tools/`, `integrations/`, `models/`

### 2.3 Scenariusze użycia

**Scenariusz 1 – Tworzenie spotkania z klientem**

```
Ty: utwórz spotkanie z klientem 5 czerwca od 11 do 13
```

Działanie:
1. Agent wywołuje `propose_create_event` z parametrami wyekstrahowanymi z tekstu: tytuł="Spotkanie z klientem", start_date="2026-06-05", start_time="11:00", end_time="13:00"
2. Samodzielnie dobiera kalendarz i wyświetla podgląd:
   ```
   PROPOZYCJA UTWORZENIA WYDARZENIA:
     Tytuł:    Spotkanie z klientem
     Data:     2026-06-05 o 11:00–13:00
     Kalendarz: semestr-2-ztp-meetings (48e9f13d-...)
   Czy potwierdzasz? (tak/nie)
   ```
3. Użytkownik potwierdza „tak" → agent wywołuje `confirm_pending_action` → API Confluence

Wynik:
```
Wydarzenie zostało UTWORZONE.
  UID:   20260509T201044Z-96652702@semestr-ztp.atlassian.net
  Tytuł: Spotkanie z klientem
  Start: 2026-06-05T11:00:00.000Z
```

---

**Scenariusz 2 – Odczyt wydarzeń w zadanym miesiącu**

```
Ty: jakie mam wydarzenia w czerwcu?
```

Działanie: Agent wywołuje `get_events_in_range(start_date="2026-06-01", end_date="2026-06-30")`.

Wynik:
```
Wydarzenia od 2026-06-01 do 2026-06-30 (2):
  • [semestr-2-ztp-meetings]    'Spotkanie z klientem' – 2026-06-05 13:00–15:00
  • [semestr-2-ztp-maintenance] 'Prace serwisowe'      – 2026-06-12 13:00–17:00
```

---

**Scenariusz 3 – Automatyczne przetwarzanie przychodzącego maila**

Watcher wykrywa nowy mail → CLI wyświetla powiadomienie → agent odczytuje treść przez `read_mail`, ekstrahuje dane i proponuje wydarzenie. Po potwierdzeniu tworzy event w API i oznacza mail jako przeczytany.

---

**Scenariusz 4 – Wykrywanie kolidujących wydarzeń**

```
Ty: czy mam jakieś spotkania kolidujące ze sobą?
```

Agent wywołuje `get_events_in_range`, porównuje przedziały czasowe wydarzeń i raportuje ewentualne nakładania (z pominięciem kalendarzy serwisowych).

---

**Scenariusz 5 – Wyszukiwanie wolnego terminu**

```
Ty: czy w przyszłym tygodniu mam wolny termin na 2-godzinne spotkanie?
```

Agent pobiera wydarzenia z przyszłego tygodnia, analizuje luki i podaje dostępne przedziały ≥ 2 h.

---

## 3. Architektura i technologie

### 3.1 Diagram architektury

```
┌─────────────────────────────────────────────────────────┐
│                      CLI (cli.py)                       │
│  pętla input → agent.chat() → print odpowiedzi          │
│  select.select() – nieblokujące oczekiwanie na input    │
└────────────────────────┬────────────────────────────────┘
                         │
┌────────────────────────▼────────────────────────────────┐
│                   Agent (agent.py)                      │
│  Ręczna pętla ReAct: Thought → Action → Observation     │
│  Parsowanie <tool_call> i Thought/Action/Action Input   │
│  Historia rozmowy w pamięci (lista dict role/content)   │
│  Komunikacja z Ollama przez httpx /api/chat             │
└──────────┬─────────────────────────┬────────────────────┘
           │                         │
┌──────────▼──────────┐   ┌──────────▼───────────────────┐
│  tools/             │   │  models/ollama.py            │
│  confluence_tools.py│   │  OllamaClient – sync HTTP    │
│  mail_tools.py      │   │  do /api/chat i /api/generate│
│  validators.py      │   └──────────────────────────────┘
│  @tool + Pydantic   │
└──────────┬──────────┘
           │
┌──────────▼──────────────────────────────────────────────┐
│  integrations/                                          │
│  confluence.py – ConfluenceCalendarClient (httpx REST)  │
│  mail.py       – EmailClient (imaplib/SSL)              │
│  mail_watcher.py – MailWatcher (threading + aioimaplib) │
└────────────────┬────────────────────────────────────────┘
                 │
┌────────────────▼────────────────────────────────────────┐
│  Usługi zewnętrzne                                      │
│  Ollama (localhost:11434) – lokalny serwer LLM          │
│  Confluence Cloud REST API – Team Calendars plugin      │
│  Onet IMAP (imap.poczta.onet.pl:993/SSL)                │
└─────────────────────────────────────────────────────────┘

Równolegle: threading.Thread (daemon) → asyncio event loop → aioimaplib IMAP4_SSL
```

### 3.2 Technologie

| Warstwa | Technologia |
|---|---|
| Język | Python 3.12 |
| LLM | Ollama + Bielik 11B (`SpeakLeash/bielik-11b-v3.0-instruct:Q4_K_M`) |
| Agent loop | Własna implementacja ReAct w `agent.py` (bez LangGraph) |
| Narzędzia | `langchain-core` `@tool` + `pydantic>=2.0` |
| Confluence API | `httpx==0.27.0` → `/rest/calendar-services/1.0/calendar/` |
| IMAP sync | `imaplib` (stdlib) |
| IMAP async | `aioimaplib>=1.0.1` |
| Env / config | `python-dotenv` |

---

## 4. Zaawansowane techniki programowania

### 4.1 Wzorce projektowe

**Facade** – `ConfluenceCalendarClient` i `EmailClient` ukrywają złożoność protokołów za prostym interfejsem (`client.create_event(...)`, `client.get_unread_events()`).

**Singleton z leniwą inicjalizacją** – klienty integracji tworzone co najwyżej raz na proces:
```python
_client: ConfluenceCalendarClient | None = None
def _get_client() -> ConfluenceCalendarClient:
    global _client
    if _client is None:
        _client = ConfluenceCalendarClient()
    return _client
```

**Command z potwierdzeniem** – operacje zapisu są dwuetapowe: `propose_*` zapisuje polecenie w `_PENDING`, `confirm_pending_action` je wykonuje, `cancel_pending_action` usuwa.

**Strategy** – `MailWatcher` automatycznie wybiera algorytm nasłuchu:
```python
use_idle = "IDLE" in conn.protocol.capabilities
if use_idle:
    await _idle_mode(conn, seen_seqs, notif_queue)   # push natychmiastowy
else:
    await _poll_mode(conn, seen_seqs, notif_queue)   # polling co 30 s
```

**Observer** – `MailWatcher` publikuje powiadomienia do `queue.Queue`, CLI subskrybuje przez `flush_notifications()` przed każdym promptem.

### 4.2 Programowanie funkcyjne

```python
# Wyrażenia generatorowe
all_events.extend(CalendarEvent(e) for e in raw_events)

# Funkcje jako wartości – zbiory nazw sterujące przepływem agenta
_PROPOSE_TOOLS = {"propose_create_event", "propose_update_event", ...}

# Lambda w sortowaniu
return sorted(events, key=lambda e: e.start)[0]

# List comprehensions do błędów walidacji
lines = [f"  • {field}: {e['msg']}" for e in exc.errors()]
```

### 4.3 Wielowątkowość i asynchroniczność

- **Daemon thread + asyncio**: `MailWatcher` uruchamia `asyncio.new_event_loop()` w osobnym wątku – asynchroniczny `aioimaplib` działa w tle nie blokując synchronicznego CLI.
- **`queue.Queue`**: thread-safe komunikacja między wątkiem watchera a wątkiem UI.
- **`select.select()`**: nieblokujące oczekiwanie na input w CLI z timeout 2 s.
- **IDLE / polling**: `asyncio.wait_for` do odnowienia połączenia IDLE co 25 min (< 29 min limit RFC 2177).

### 4.4 Integracja z zewnętrznymi systemami

- **Confluence Cloud REST API** przez `httpx` (sync `httpx.Client` + async `httpx.AsyncClient`) – celowo bez `atlassian-python-api`, która nie obsługuje endpointów `/rest/calendar-services/`.
- **IMAP4rev1 / SSL** – dwa klienty: `imaplib` (stdlib, na żądanie) + `aioimaplib` (wątek nasłuchu).
- **Ollama HTTP API** – komunikacja z lokalnym serwerem LLM przez `/api/chat`; dane nie opuszczają sieci lokalnej.

---

## 5. Instrukcja uruchomienia

### Wymagania wstępne

- Python 3.11+
- Ollama zainstalowany i uruchomiony lokalnie
- Pobrany model: `ollama pull SpeakLeash/bielik-11b-v3.0-instruct:Q4_K_M`
- Konto Atlassian Confluence Cloud z pluginem Team Calendars
- API token Atlassian: https://id.atlassian.com/manage-profile/security/api-tokens
- Konto pocztowe z dostępem IMAP (domyślnie Onet, port 993/SSL)

### Instalacja Linux

```bash
# 1. Sklonuj i rozpakuj repozytorium
git clone https://github.com/Lakwa/agent-ai projekt

# Uwaga! kod używa importów from projekt.agent import…, co oznacza że agent się uruchamia z katalogu nazwanego projekt.

# 2. Utwórz i aktywuj środowisko wirtualne
python -m venv projekt/.venv
source projekt/.venv/bin/activate        # Linux/macOS
# projekt\.venv\Scripts\activate.bat    # Windows

# 3. Zainstaluj zależności
pip install -r projekt/requirements.txt

# 4. Skopiuj i uzupełnij plik konfiguracyjny
cp projekt/.env.example projekt/.env
```

Edytuj `projekt/.env`:

```
CONFLUENCE_BASE_URL=https://twoja-domena.atlassian.net
CONFLUENCE_EMAIL=twoj@email.com
CONFLUENCE_API_TOKEN=<token z Atlassian Account>
EMAIL_ADDRESS=twoj@onet.pl
EMAIL_PASSWORD=<haslo do poczty>
EMAIL_HOST=imap.poczta.onet.pl          # opcjonalnie
EMAIL_PORT=993                           # opcjonalnie
EMAIL_EVENTS_FOLDER=Event               # opcjonalnie
OLLAMA_MODEL=SpeakLeash/bielik-11b-v3.0-instruct:Q4_K_M  # opcjonalnie
OLLAMA_HOST=http://localhost:11434       # opcjonalnie
```

### Uruchomienie agenta

```bash
ollama serve          # jeśli serwer Ollama jeszcze nie działa

cd agent-ai
source projekt/.venv/bin/activate
python -m projekt.cli
```

### Uruchomienie testów

```bash
cd agent-ai
source projekt/.venv/bin/activate
python -m pytest projekt/tests/test_logic.py -v
```

Testy sprawdzają (37 przypadków, bez dotyku API LLM):

| Klasa testów | Co sprawdza | Liczba testów |
|---|---|---|
| `TestFindJson` | `_find_json()` – wyciąganie JSON z tekstu modelu | 6 |
| `TestParseResponse` | `_parse_response()` – formaty `<tool_call>`, `Thought/Action`, ` ```json ``` ` | 6 |
| `TestStripThink` | `_strip_think()` / `_extract_final_answer()` – bloki `<think>` | 5 |
| `TestCheckDate` / `TestCheckTime` | walidacja formatów dat i godzin | 9 |
| `TestCreateEventInput` | model Pydantic: domyślny `end_date`, `end_time+1h`, UUID, kolejność dat | 7 |
| `TestGetEventsInput` | model Pydantic: zakres dat, błędny UUID | 4 |

---
