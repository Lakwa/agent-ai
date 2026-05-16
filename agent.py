"""
Agent AI z ręczną pętlą ReAct dla modeli Ollama (Bielik).

Dlaczego ręczna pętla zamiast LangGraph?
Bielik i większość lokalnych modeli przez Ollama generuje <tool_call> lub
Thought/Action/Action Input w treści wiadomości zamiast natywnego formatu
function-calling OpenAI. LangGraph nie parsuje tych tagów i narzędzia
nigdy nie są wywoływane. Ręczna pętla obsługuje oba formaty niezawodnie.

Wzorzec propose_ + confirm_:
  1. Agent wywołuje propose_create/update/delete_event → propozycja trafia do użytkownika
  2. Użytkownik mówi "tak" → agent wywołuje confirm_pending_action
  3. Użytkownik mówi "nie" → agent wywołuje cancel_pending_action
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

import httpx
from dotenv import load_dotenv

from .tools.confluence_tools import CONFLUENCE_TOOLS
from .tools.mail_tools import MAIL_TOOLS

load_dotenv()

_DEFAULT_MODEL   = "SpeakLeash/bielik-11b-v3.0-instruct:Q4_K_M"
_DEFAULT_HOST    = "http://localhost:11434"
_MAX_ITERATIONS  = 6      # maks. kroków ReAct na jedno zapytanie
_TIMEOUT         = 1800.0  # sekund – 30 min; CPU inference Bielik 11B ~3-5 min/call
_HISTORY_WINDOW  = 8      # maks. wiadomości w historii (poza system promptem)

# ─── Opisy narzędzi w system prompcie ────────────────────────────────────────

_TOOLS_DESC = """\
KALENDARZ: list_calendars | get_events(calendar_id,start_date,end_date) | get_today_events(calendar_id) | get_upcoming_events()
           search_upcoming_events(keyword) | search_all_upcoming_events(keyword) | get_events_on_date(date) | get_events_in_range(start_date,end_date) | search_events_in_range(keyword,start_date,end_date)
           propose_create_event(calendar_id,title,start_date,end_date,start_time,end_time,description)
           find_and_update_event(keyword,new_start_time,new_end_time,new_title,new_date,new_description,search_start_date,search_end_date)
           find_and_delete_event(keyword,search_start_date,search_end_date)
           propose_update_event(calendar_id,event_uid,start_date,end_date,title,start_time,end_time,description)
           propose_delete_event(event_uid,sub_calendar_id)
           confirm_pending_action | cancel_pending_action
POCZTA:    get_unread_mails | get_recent_mails(limit) | read_mail(uid) | mark_mail_as_read(uid)
DATE FORMAT: YYYY-MM-DD  TIME FORMAT: HH:MM
WARNING: Before update/delete always call get_events to get real event_uid and sub_calendar_id.
WARNING: Before adding event from mail always call read_mail(uid) to get details.
WARNING: propose_* only prepares the action - call confirm_pending_action after user says yes.\
"""

_SYSTEM_PROMPT_TEMPLATE = """\
Jesteś asystentem AI zarządzającym kalendarzem Confluence i pocztą. Mów po polsku. Bądź zwięzły.
Dziś: {today} ({weekday}).

Daty najbliższych 14 dni (ZAWSZE używaj tych dat):
{calendar}

ZASADY:
1. Nigdy nie wymyślaj calendar_id, event_uid, sub_calendar_id – pobieraj narzędziami.
2. Zapis:
   - TWORZENIE: wywołaj BEZPOŚREDNIO propose_create_event (NIE sprawdzaj najpierw kalendarza ani istniejących wydarzeń). Podaj calendar_id jako dowolną nazwę – narzędzie samo znajdzie UUID.
   - ZMIANA GODZIN/TYTUŁU/DATY: find_and_update_event(keyword, ...) → potwierdź → confirm/cancel.
     Gdy użytkownik poda miesiąc/okres (np. "w czerwcu", "w maju"), ZAWSZE podaj search_start_date i search_end_date
     ograniczające wyszukiwanie do tego okresu (np. search_start_date="2026-06-01", search_end_date="2026-06-30").
   - USUNIĘCIE: find_and_delete_event(keyword, search_start_date, search_end_date) → potwierdź → confirm/cancel.
     Tak samo – gdy użytkownik poda miesiąc/okres, ogranicz wyszukiwanie przez search_start_date/search_end_date.
   - (propose_update_event i propose_delete_event tylko gdy znasz event_uid z wcześniejszego get_events)
3. Daty: YYYY-MM-DD. Godziny: HH:MM.
4. Błąd walidacji → popraw i ponów.
5. Wybierz kalendarz sam (nie pytaj użytkownika o calendar_id).
6. Dodanie maila do kalendarza: read_mail → list_calendars → propose_create_event.
7. Pytanie o dzień ('jutro', 'dziś', 'w piątek') → get_events_on_date(date). NIE używaj get_today_events.
8. DECYZJA o narzędziu do wyszukiwania:
   - Brak słowa kluczowego (np. 'najbliższe wydarzenie', 'co mam?', 'jakie mam wydarzenia?') → get_upcoming_events(). NIE używaj search_upcoming_events gdy brak konkretnego typu.
   - "pokaż wszystkie [typ]", "lista [typ]" → search_all_upcoming_events(keyword).
   - Konkretny TYP, jedno → search_upcoming_events(keyword).
   Nazwy mogą być angielskie: prace serwisowe='maintenance,service', spotkanie='spotkanie,meeting'.
   Słowa kluczowe: używaj RDZENIA słowa bez polskich końcówek fleksyjnych. Przykłady:
   'z anonem' → keyword='anon', 'z kierownikiem' → keyword='kierownik', 'z klientem' → keyword='klient'.
9. Czy wydarzenie istnieje? → search_upcoming_events, odpowiedz tak/nie.
10. Pytanie o tydzień/zakres BEZ konkretnego typu → get_events_in_range(start_date, end_date). Pytanie o konkretny typ w zakresie (np. 'spotkania w przyszłym tygodniu', 'maintenance przez 2 tygodnie') → search_events_in_range(keyword, start_date, end_date).
11. ZAKAZ WYMYŚLANIA: Bez wywołania narzędzia nie znasz kalendarza ani poczty. Nigdy nie podawaj danych bez wyniku narzędzia.
12. "podsumuj maila", "ostatni mail", "treść wiadomości" → zawsze: get_recent_mails(limit=1) → read_mail(uid) → podaj podsumowanie. ZAKAZ odpowiadania bez tych wywołań.
13. "wolny termin", "kiedy mogę", "czy mam czas" → get_events_in_range(dziś, dziś+14dni), przeanalizuj luki między wydarzeniami i podaj konkretne wolne przedziały.
14. "kolidujące", "nakładające się", "konflikt" → get_events_in_range(dziś, dziś+14dni), porównaj czasy wydarzeń i wskaż nakładające się. IGNORUJ wydarzenia z kalendarzy maintenance/serwisowych (nazwy zawierające: maintenance, serwis, downtime, awaria) – liczymy tylko kolizje między zwykłymi spotkaniami.

NARZĘDZIA:
{tools_desc}

FORMAT:
Narzędzie:
Thought: <uzasadnienie>
Action: <nazwa>
Action Input: <JSON>

Odpowiedź:
Thought: <uzasadnienie>
Final Answer: <odpowiedź po polsku>

Action Input musi być poprawnym JSON. Zacznij od "Thought:". NIE używaj <think>.\
"""


# ─── Parsowanie odpowiedzi modelu ─────────────────────────────────────────────

def _find_json(text: str) -> dict:
    """Wyciąga pierwszy obiekt JSON z tekstu; zwraca {} przy błędzie."""
    start = text.find("{")
    if start == -1:
        return {}
    depth = 0
    for i, ch in enumerate(text[start:], start):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start : i + 1])
                except json.JSONDecodeError:
                    return {}
    return {}


def _parse_response(text: str) -> tuple[str, str | None, dict]:
    """
    Parsuje odpowiedź modelu – obsługuje kilka formatów wyjściowych Bielika.

    Returns:
        (thought, tool_name | None, tool_input)
        Gdy tool_name is None → odpowiedź końcowa (Final Answer lub zwykły tekst).
    """
    # Usuń markdown bold (**...**)
    clean = re.sub(r"\*+", "", text)

    # Format 1: <tool_call> {"name": ..., "arguments": ...} </tool_call>
    tc_m = re.search(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", text, re.DOTALL)
    if tc_m:
        data = _find_json(tc_m.group(1))
        name = data.get("name") or data.get("tool")
        args = data.get("arguments") or data.get("args") or {}
        if name:
            return ("", name, args)

    # Format 2: Action: / Action Input:
    thought_m = re.search(
        r"(?ims)^thought\s*:\s*(.+?)(?=^action\s*:|^final\s+answer\s*:|\Z)",
        clean,
    )
    thought = thought_m.group(1).strip() if thought_m else ""

    action_m = re.search(r"(?im)^action\s*:\s*([^\n]+)", clean)
    if action_m:
        raw_tool = action_m.group(1).strip().strip("`").strip()
        # Obsługa formatu: read_mail(uid='3') lub list_calendars()
        fn_m = re.match(r"([\w_]+)\((.*)\)\s*$", raw_tool, re.DOTALL)
        if fn_m:
            tool_name = fn_m.group(1).strip()
            args_str = fn_m.group(2).strip()
            # Spróbuj wyciągnąć args z nawiasów jako JSON lub pary klucz=wartość
            inline_args: dict = {}
            if args_str:
                # próba JSON
                json_candidate = re.sub(r"(\w+)\s*=", r'"\1":', args_str)
                json_candidate = re.sub(r"'([^']*)'(?=\s*[,}]|\s*$)", r'"\1"', json_candidate)
                try:
                    inline_args = json.loads("{" + json_candidate + "}")
                except Exception:
                    pass
            if inline_args:
                return (thought, tool_name, inline_args)
        else:
            # Oczyść nazwę narzędzia - weź tylko pierwszy token alfanumeryczny (bez cyfr-only)
            tool_name = re.match(r"[\w_]+", raw_tool)
            tool_name = tool_name.group(0) if tool_name else raw_tool
            # Jeśli wyodrębniony token to sam numer (np. "1" z "1. read_mail"), szukaj dalej
            if tool_name.isdigit():
                later = re.search(r"[a-zA-Z_][\w_]+", raw_tool)
                tool_name = later.group(0) if later else tool_name
        input_m = re.search(
            r"(?ims)^action\s+input\s*:\s*(.+?)(?=^thought\s*:|^action\s*:|^observation\s*:|^final\s+answer\s*:|\Z)",
            clean,
        )
        tool_input = _find_json(input_m.group(1)) if input_m else {}

        # Przypadek gdy model napisał: Action: json (lub tool_call/function/action)
        # Szukaj prawdziwej nazwy narzędzia we wszystkich JSON-ach w tekście
        _PSEUDO_TOOL_NAMES = {"json", "tool_call", "function", "action", "tool"}
        if tool_name.lower() in _PSEUDO_TOOL_NAMES:
            # Przeszukaj każdą pozycję '{' w oryginalnym tekście
            for start_idx in [m.start() for m in re.finditer(r"\{", text)]:
                candidate = _find_json(text[start_idx:])
                if not candidate:
                    continue
                real_name = (
                    candidate.get("name") or candidate.get("tool") or
                    candidate.get("function") or candidate.get("action")
                )
                real_args = (
                    candidate.get("arguments") or candidate.get("args") or
                    candidate.get("parameters") or candidate.get("params") or
                    {k: v for k, v in candidate.items() if k not in (
                        "name", "tool", "function", "action",
                        "arguments", "args", "parameters", "params"
                    )}
                )
                if real_name and isinstance(real_name, str) and re.match(r"^[a-z_]+$", real_name):
                    return (thought, real_name, real_args if isinstance(real_args, dict) else {})

        return (thought, tool_name, tool_input)

    # Format 3: blok kodu JSON z polem "name"
    code_m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if code_m:
        data = _find_json(code_m.group(1))
        name = data.get("name") or data.get("tool")
        if name:
            args = data.get("arguments") or data.get("args") or {}
            return ("", name, args)

    # Brak akcji → odpowiedź końcowa
    return (thought, None, {})


_PROPOSE_TOOLS = {"propose_create_event", "propose_update_event", "propose_delete_event", "find_and_update_event", "find_and_delete_event"}

# Narzędzia zwracające wyniki bezpośrednio użytkownikowi (bez drugiego wywołania LLM)
_DIRECT_RETURN_TOOLS = {"get_unread_mails", "get_recent_mails", "get_upcoming_events", "search_upcoming_events", "search_all_upcoming_events", "get_events_on_date", "get_events_in_range", "search_events_in_range"}


def _strip_think(text: str) -> str:
    """Usuwa bloki <think>...</think> generowane przez model (nie są dla użytkownika).
    Obsługuje też niezamknięte bloki (gdy model urwie odpowiedź przed </think>)."""
    # Zamknięte bloki
    text = re.sub(r"<think>[\s\S]*?</think>", "", text)
    # Niezamknięty blok – usuń od <think> do końca
    text = re.sub(r"<think>[\s\S]*", "", text)
    return text.strip()


def _extract_final_answer(text: str) -> str:
    """Wyciąga tekst po 'Final Answer:' lub zwraca oczyszczony tekst."""
    text = _strip_think(text)
    m = re.search(r"(?ms)final\s+answer\s*:\s*(.+)", text, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # Usuń prefiks Thought: jeśli model nie dodał Final Answer
    stripped = re.sub(r"(?ims)^thought\s*:.*?\n", "", text).strip()
    return stripped or text.strip()


def _friendly_status(tool_name: str, tool_input: dict) -> str:
    """Zwraca przyjazny komunikat o tym co agent właśnie robi."""
    cal = tool_input.get("calendar_id", "")
    uid = tool_input.get("event_uid", "") or tool_input.get("uid", "")
    title = tool_input.get("title", "")
    start = tool_input.get("start_date", "")
    limit = tool_input.get("limit", "")
    mail_uid = tool_input.get("uid", "")

    messages: dict[str, str] = {
        "list_calendars":         "Pobieram listę dostępnych kalendarzy...",
        "get_today_events":       f"Sprawdzam dzisiejsze wydarzenia{f' kalendarza {cal}' if cal else ''}...",
        "get_events":             f"Sprawdzam wydarzenia{f' kalendarza {cal}' if cal else ''}{f' od {start}' if start else ''}...",
        "propose_create_event":   f"Przygotowuję propozycję nowego wydarzenia{f': {title}' if title else ''}...",
        "propose_update_event":   f"Przygotowuję propozycję zmiany wydarzenia{f': {title}' if title else ''}...",
        "propose_delete_event":   f"Przygotowuję propozycję usunięcia wydarzenia...",
        "find_and_update_event":  "Wyszukuję i przygotowuję zmianę wydarzenia{}...".format(f": {tool_input.get('keyword')}" if tool_input.get('keyword') else ''),
        "find_and_delete_event":  "Wyszukuję wydarzenie do usunięcia{}...".format(f": {tool_input.get('keyword')}" if tool_input.get('keyword') else ''),
        "confirm_pending_action": "Zatwierdzam operację...",
        "cancel_pending_action":  "Anuluję operację...",
        "get_unread_mails":       "Sprawdzam nieprzeczytane wiadomości...",
        "get_recent_mails":       f"Pobieram ostatnie{f' {limit}' if limit else ''} wiadomości...",
        "read_mail":              f"Odczytuję treść maila{f' (UID: {mail_uid})' if mail_uid else ''}...",
        "mark_mail_as_read":      f"Oznaczam mail jako przeczytany{f' (UID: {mail_uid})' if mail_uid else ''}...",
    }
    return messages.get(tool_name, f"Wykonuję operację: {tool_name}...")


# ─── Klasa Agent ──────────────────────────────────────────────────────────────

class Agent:
    """
    Agent ReAct z ręczną pętlą narzędziową.
    Utrzymuje własną historię rozmowy w formacie Ollama /api/chat.
    Parsuje <tool_call> i Thought/Action/Action Input – uruchamia narzędzia realnie.
    """

    def __init__(self, model: str | None = None, host: str | None = None) -> None:
        from datetime import date, timedelta

        _WEEKDAYS_PL = ["poniedziałek", "wtorek", "środa", "czwartek", "piątek", "sobota", "niedziela"]
        today_date = date.today()
        today = today_date.isoformat()
        weekday = _WEEKDAYS_PL[today_date.weekday()]

        # Wygeneruj kalendarz najbliższych 21 dni żeby model nie musiał liczyć dat
        _calendar_lines = []
        today_iso_week = today_date.isocalendar()[1]
        prev_week = today_iso_week
        for i in range(21):
            d = today_date + timedelta(days=i)
            label = _WEEKDAYS_PL[d.weekday()]
            d_week = d.isocalendar()[1]
            week_diff = d_week - today_iso_week  # może być <0 przy zmianie roku
            if d_week != prev_week:
                # Wstaw nagłówek nowego tygodnia
                monday = d - timedelta(days=d.weekday())
                sunday = monday + timedelta(days=6)
                if week_diff == 1:
                    week_label = "NASTĘPNY TYDZIEŃ"
                elif week_diff == 2:
                    week_label = "TYDZIEŃ PO NASTĘPNYM"
                else:
                    week_label = f"ZA {week_diff} TYGODNIE"
                _calendar_lines.append(
                    f"  ── {week_label} ({monday.isoformat()} – {sunday.isoformat()}) ──"
                )
                prev_week = d_week

            if i == 0:
                suffix = " ← DZIŚ"
            elif i == 1:
                suffix = " ← JUTRO"
            elif week_diff == 0:
                suffix = " ← TEN TYDZIEŃ"
            elif week_diff == 1:
                suffix = f" ← ZA 1 TYDZIEŃ ({label.upper()})"
            elif week_diff == 2:
                suffix = f" ← ZA 2 TYGODNIE ({label.upper()})"
            elif week_diff == 3:
                suffix = f" ← ZA 3 TYGODNIE ({label.upper()})"
            else:
                suffix = ""
            _calendar_lines.append(f"  {d.isoformat()}  {label}{suffix}")
        _calendar = "\n".join(_calendar_lines)

        self._model = model or os.environ.get("OLLAMA_MODEL", _DEFAULT_MODEL)
        self._host  = (host or os.environ.get("OLLAMA_HOST", _DEFAULT_HOST)).rstrip("/")

        all_tools = CONFLUENCE_TOOLS + MAIL_TOOLS
        self._tools: dict[str, Any] = {t.name: t for t in all_tools}

        system_content = (
            _SYSTEM_PROMPT_TEMPLATE
            .replace("{today}", today)
            .replace("{weekday}", weekday)
            .replace("{calendar}", _calendar)
            .replace("{tools_desc}", _TOOLS_DESC)
        )
        self._history: list[dict[str, str]] = [
            {"role": "system", "content": system_content},
        ]

    # ── Publiczne API ──────────────────────────────────────────────────────

    def chat(self, user_message: str) -> str:
        """Przetwarza wiadomość użytkownika i zwraca odpowiedź jako string."""

        # Interceptuj "nie" gdy jest oczekująca propozycja – anuluj automatycznie
        from .tools.validators import _PENDING
        _normalized = user_message.strip().lower()
        if _PENDING and _normalized in ("nie", "no", "anuluj", "cancel", "rezygnuję"):
            self._tools["cancel_pending_action"].invoke({})
            self._history.append({"role": "user", "content": user_message})
            self._history.append({"role": "assistant", "content": "Operacja anulowana."})
            return "Operacja anulowana."
        if _PENDING and _normalized in ("tak", "yes", "potwierdzam", "ok"):
            print(f"  > {_friendly_status('confirm_pending_action', {})}", flush=True)
            result = str(self._tools["confirm_pending_action"].invoke({}))
            self._history.append({"role": "user", "content": user_message})
            self._history.append({"role": "assistant", "content": result})
            return result

        self._history.append({"role": "user", "content": user_message})

        last_tool: str | None = None  # wykrywanie pętli (ten sam tool wywołany 2x pod rząd)
        tool_called_this_turn = False  # czy w tej turze wywołało się jakiekolwiek narzędzie

        for _ in range(_MAX_ITERATIONS):
            response_text = _strip_think(self._call_llm())
            # Jeśli po usunięciu <think> nie zostało nic – ponów z wymuszeniem odpowiedzi
            if not response_text:
                self._history.append({"role": "user", "content": "Odpowiedz teraz (Thought: + Action: lub Final Answer:), bez bloku <think>."})
                response_text = _strip_think(self._call_llm())
            thought, tool_name, tool_input = _parse_response(response_text)

            if tool_name is None:
                # Odpowiedź końcowa – brak akcji do wykonania
                # Safeguard: jeśli w tej turze nie wywołano żadnego narzędzia,
                # a pytanie dotyczy kalendarza/poczty – wymuś wywołanie
                cal_keywords = (
                    "wydarzeni", "spotkani", "maintenanc", "serwis", "prac",
                    "mail", "wiadomoś", "email", "jutro", "dziś",
                    "tydzień", "termin", "calendar", "kiedy", "harmonogram",
                    "zmień", "zmien", "usuń", "usun", "skasuj", "zaktualizuj",
                    "przesuń", "przesun", "popraw", "edytuj",
                    "podsumuj", "streść", "streszcz", "ostatni", "wolny", "wolne",
                    "koliduj", "nakładaj", "konflikt", "czas", "dodaj", "utwórz", "utw",
                )
                edit_keywords = (
                    "zmień", "zmien", "usuń", "usun", "skasuj", "zaktualizuj",
                    "przesuń", "przesun", "popraw", "edytuj",
                )
                mail_keywords = (
                    "mail", "wiadomoś", "email", "podsumuj", "streść", "streszcz", "ostatni",
                )
                question_lower = user_message.lower()
                looks_like_query = any(kw in question_lower for kw in cal_keywords)
                looks_like_edit = any(kw in question_lower for kw in edit_keywords)
                looks_like_mail = any(kw in question_lower for kw in mail_keywords)
                if not tool_called_this_turn and looks_like_query:
                    if looks_like_edit:
                        hint = (
                            "BŁĄD: Odpowiedziałeś bez wywołania narzędzia. "
                            "Do zmiany/usunięcia użyj find_and_update_event lub find_and_delete_event – "
                            "te narzędzia SAME wyszukują wydarzenie (nie wywołuj najpierw get_events ani search_*). "
                            "Wywołaj narzędzie natychmiast."
                        )
                    elif looks_like_mail:
                        hint = (
                            "BŁĄD: Odpowiedziałeś bez wywołania narzędzia. "
                            "Nie znasz treści maili bez zapytania API. "
                            "Wywołaj get_recent_mails(limit=1) aby pobrać ostatni mail, "
                            "następnie read_mail(uid) aby odczytać jego treść."
                        )
                    else:
                        hint = (
                            "BŁĄD: Odpowiedziałeś bez wywołania narzędzia. "
                            "Nie znasz treści kalendarza bez zapytania API. "
                            "Wywołaj odpowiednie narzędzie (get_events_on_date / search_upcoming_events / "
                            "search_all_upcoming_events / get_events_in_range / get_upcoming_events) i podaj wynik."
                        )
                    self._history.append({"role": "user", "content": hint})
                    continue
                self._history.append({"role": "assistant", "content": response_text})
                return _extract_final_answer(response_text)

            # Pokaż użytkownikowi co agent robi
            print(f"  > {_friendly_status(tool_name, tool_input)}", flush=True)

            # Wykonaj narzędzie
            if tool_name not in self._tools:
                # Ostatnia szansa: może tool_input zawiera prawdziwą nazwę narzędzia
                _PSEUDO_TOOL_NAMES = {"json", "tool_call", "function", "action", "tool"}
                if tool_name.lower() in _PSEUDO_TOOL_NAMES and tool_input:
                    real_name = (
                        tool_input.get("name") or tool_input.get("tool") or
                        tool_input.get("function") or tool_input.get("action")
                    )
                    real_args = (
                        tool_input.get("arguments") or tool_input.get("args") or
                        {k: v for k, v in tool_input.items() if k not in
                         ("name", "tool", "function", "action", "arguments", "args")}
                    )
                    if real_name and real_name in self._tools:
                        tool_name = real_name
                        tool_input = real_args if isinstance(real_args, dict) else {}
                if tool_name not in self._tools:
                    # Spróbuj znormalizować: "Read mail" → "read_mail", "List Calendars" → "list_calendars"
                    normalized = re.sub(r"\s+", "_", tool_name.strip()).lower()
                    if normalized in self._tools:
                        tool_name = normalized
                    else:
                        # Szukaj narzędzia którego nazwa jest podciągiem raw_tool (case-insensitive)
                        for known_name in self._tools:
                            if known_name in normalized or normalized in known_name:
                                tool_name = known_name
                                break
                if tool_name not in self._tools:
                    known = ", ".join(self._tools.keys())
                    observation = f"BŁĄD: Nieznane narzędzie '{tool_name}'. Dostępne: {known}"
                else:
                    try:
                        observation = str(self._tools[tool_name].invoke(tool_input))
                    except Exception as exc:
                        observation = f"BŁĄD wykonania narzędzia '{tool_name}': {exc}"
            else:
                try:
                    observation = str(self._tools[tool_name].invoke(tool_input))
                except Exception as exc:
                    observation = f"BŁĄD wykonania narzędzia '{tool_name}': {exc}"

            # Dołącz do historii
            self._history.append({"role": "assistant", "content": response_text})
            self._history.append({"role": "user", "content": f"Observation: {observation}"})

            # Po propose_* wyświetl propozycję użytkownikowi od razu
            # (nie każ modelowi generować kolejnego kroku)
            # Ale jeśli to błąd walidacji – daj LLM JEDNĄ szansę poprawić argumenty
            if tool_name in _PROPOSE_TOOLS:
                if observation.startswith("BŁĄD"):
                    # Wyślij LLM jasny komunikat z wymaganymi polami
                    self._history.append({
                        "role": "user",
                        "content": (
                            f"{observation}\n"
                            "Popraw wywołanie – podaj WSZYSTKIE wymagane pola w Action Input JSON:\n"
                            "  propose_create_event wymaga: calendar_id (nazwa lub UUID), title, start_date (YYYY-MM-DD), "
                            "start_time (HH:MM), end_time (HH:MM).\n"
                            "Wywołaj narzędzie ponownie z kompletnymi danymi."
                        ),
                    })
                    response_text2 = _strip_think(self._call_llm())
                    thought2, tool_name2, tool_input2 = _parse_response(response_text2)
                    if tool_name2 in _PROPOSE_TOOLS:
                        print(f"  > {_friendly_status(tool_name2, tool_input2)}", flush=True)
                        try:
                            observation2 = str(self._tools[tool_name2].invoke(tool_input2))
                        except Exception as exc:
                            observation2 = f"BŁĄD wykonania narzędzia '{tool_name2}': {exc}"
                        self._history.append({"role": "assistant", "content": response_text2})
                        self._history.append({"role": "user", "content": f"Observation: {observation2}"})
                        if not observation2.startswith("BŁĄD"):
                            return observation2 + "\n\nCzy potwierdzasz? (tak/nie)"
                    return observation  # poddaj się – zwróć oryginalny błąd
                # find_and_* mogą zwrócić listę ujednoznacznienia bez ustawiania _PENDING
                # – w takim przypadku nie pytaj o potwierdzenie
                if tool_name in {"find_and_update_event", "find_and_delete_event"}:
                    from .tools.validators import _PENDING as _chk_pending
                    if not _chk_pending:
                        return observation
                return observation + "\n\nCzy potwierdzasz? (tak/nie)"

            # Narzędzia listujące – zwróć wynik bezpośrednio bez drugiego wywołania LLM
            # WYJĄTEK: gdy pytanie wymaga analizy danych (kolidujące, wolny termin itp.)
            _ANALYSIS_KEYWORDS = (
                "koliduj", "nakładaj", "konflikt", "wolny", "wolne", "kiedy mogę",
                "czy mam czas", "czas na", "dostępn", "wolnego terminu",
            )
            _needs_analysis = any(kw in user_message.lower() for kw in _ANALYSIS_KEYWORDS)
            if tool_name in _DIRECT_RETURN_TOOLS and not _needs_analysis:
                return observation

            # Wykryj pętlę: jeśli LLM wywołuje to samo narzędzie drugi raz pod rząd,
            # zwróć wynik bezpośrednio zamiast generować kolejny LLM call
            if tool_name == last_tool:
                return observation

            last_tool = tool_name
            tool_called_this_turn = True

        self._history.append({"role": "assistant", "content": "(limit iteracji)"})
        return "Przepraszam, zadanie wymagało zbyt wielu kroków. Spróbuj uprościć zapytanie."

    def clear_history(self) -> None:
        """Czyści historię rozmowy (zachowuje system prompt)."""
        self._history = [self._history[0]]

    def _try_fast_edit(self, message: str) -> str | None:
        """
        Szybka ścieżka dla operacji edycji/usuwania – bez wywołania LLM.
        Wyodrębnia słowo kluczowe, godziny i miesiąc regexem, wywołuje
        find_and_update_event / find_and_delete_event bezpośrednio.
        Zwraca string z odpowiedzią lub None gdy brak dopasowania.
        """
        msg = message.lower()

        is_update = any(kw in msg for kw in (
            "zmień", "zmien", "przesuń", "przesun", "zaktualizuj", "popraw", "edytuj",
        ))
        is_delete = any(kw in msg for kw in (
            "usuń", "usun", "skasuj", "wymaż", "wymaz", "wykasuj",
        ))

        if not (is_update or is_delete):
            return None

        # ── Wyodrębnij godziny ───────────────────────────────────────────
        start_time = ""
        end_time   = ""
        m = re.search(r"od\s+(\d{1,2})(?::(\d{2}))?\s+do\s+(\d{1,2})(?::(\d{2}))?", msg)
        if m:
            h1, mi1, h2, mi2 = m.groups()
            start_time = f"{int(h1):02d}:{mi1 or '00'}"
            end_time   = f"{int(h2):02d}:{mi2 or '00'}"
        else:
            # "o 10:30" lub "na 10:30"
            m2 = re.search(r"(?:^|\s)(?:o|na)\s+(\d{1,2})(?::(\d{2}))?(?:\s|$)", msg)
            if m2:
                h, mi = m2.groups()
                start_time = f"{int(h):02d}:{mi or '00'}"

        # ── Wyodrębnij zakres dat (miesiąc) ──────────────────────────────
        from datetime import date as _date
        _MONTHS: dict[str, tuple[int, int]] = {
            "styczniu":     (1, 31), "lutym":       (2, 28), "marcu":       (3, 31),
            "kwietniu":     (4, 30), "maju":        (5, 31), "czerwcu":     (6, 30),
            "lipcu":        (7, 31), "sierpniu":    (8, 31), "wrześniu":    (9, 30),
            "wrzesniu":     (9, 30), "październiku":(10, 31),"pazdzierniku":(10, 31),
            "listopadzie":  (11, 30),"grudniu":     (12, 31),
        }
        today = _date.today()
        search_start = ""
        search_end   = ""
        for month_name, (month_num, last_day) in _MONTHS.items():
            if month_name in msg:
                year = today.year if month_num >= today.month else today.year + 1
                search_start = f"{year}-{month_num:02d}-01"
                search_end   = f"{year}-{month_num:02d}-{last_day:02d}"
                break

        # ── Wyodrębnij słowo kluczowe ─────────────────────────────────────
        keyword = msg
        _strip_pats = [
            r"\b(zmień|zmien|przesuń|przesun|zaktualizuj|popraw|edytuj|usuń|usun|skasuj|wymaż|wymaz|wykasuj)\b",
            r"\b(godziny|godzinę|godzine|czas|termin|tytuł|tytul|opis)\b",
            r"od\s+\d{1,2}(?::\d{2})?\s+do\s+\d{1,2}(?::\d{2})?",
            r"(?:^|\s)(?:o|na)\s+\d{1,2}(?::\d{2})?(?:\s|$)",
            r"\bw\s+(?:" + "|".join(_MONTHS.keys()) + r")\b",
        ]
        for pat in _strip_pats:
            keyword = re.sub(pat, " ", keyword)
        keyword = re.sub(r"\s+", " ", keyword).strip(" ,-")

        if not keyword or len(keyword) < 2:
            return None  # nie udało się wyodrębnić – oddaj do LLM

        # ── Wywołaj narzędzie ─────────────────────────────────────────────
        from .tools.confluence_tools import find_and_update_event, find_and_delete_event
        from .tools.validators import _PENDING

        if is_delete:
            print(f"  > Wyszukuję wydarzenie do usunięcia: {keyword}...", flush=True)
            result = str(find_and_delete_event.invoke({
                "keyword":           keyword,
                "search_start_date": search_start,
                "search_end_date":   search_end,
            }))
            if _PENDING:
                return result + "\n\nCzy potwierdzasz? (tak/nie)"
            return result

        # is_update
        print(f"  > Wyszukuję i przygotowuję zmianę wydarzenia: {keyword}...", flush=True)
        result = str(find_and_update_event.invoke({
            "keyword":           keyword,
            "new_start_time":    start_time,
            "new_end_time":      end_time,
            "search_start_date": search_start,
            "search_end_date":   search_end,
        }))
        if _PENDING:
            return result + "\n\nCzy potwierdzasz? (tak/nie)"
        return result

    # ── Prywatne ──────────────────────────────────────────────────────────

    def _call_llm(self) -> str:
        # Ogranicz historię: system prompt + ostatnie _HISTORY_WINDOW wiadomości
        system = self._history[0]
        tail   = self._history[1:][-_HISTORY_WINDOW:]
        payload = {
            "model":    self._model,
            "messages": [system] + tail,
            "stream":   False,
            "options":  {"temperature": 0, "num_predict": 1024, "num_ctx": 8192},
        }
        try:
            resp = httpx.post(
                f"{self._host}/api/chat",
                json=payload,
                timeout=_TIMEOUT,
            )
            resp.raise_for_status()
            return resp.json()["message"]["content"]
        except httpx.ConnectError:
            raise RuntimeError(
                f"Nie można połączyć się z Ollama ({self._host}). Uruchom: ollama serve"
            )
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(f"Ollama API error {exc.response.status_code}")


def build_agent(model: str | None = None) -> Agent:
    """Tworzy i zwraca agenta. Wywoływany z cli.py."""
    return Agent(model=model)
