"""
Narzędzia LangChain dla kalendarza Confluence.

Warstwy ochrony przed halucynacjami:
  1. Walidacja Pydantic — błąd trafia do agenta jako Observation
  2. propose_* + confirm_pending_action — zapis wymaga jawnego "tak" od użytkownika
  3. Opisy narzędzi wymuszają read-before-write (list_calendars → get_events → propose_*)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from langchain_core.tools import tool
from pydantic import ValidationError

from ..integrations.confluence import CalendarEvent, ConfluenceCalendarClient
from .validators import (
    _PENDING,
    _UUID_RE,
    CreateEventInput,
    DeleteEventInput,
    GetEventsInput,
    UpdateEventInput,
)

# Leniwa inicjalizacja klienta – raz na proces
_client: ConfluenceCalendarClient | None = None


def _fmt_local(iso: str) -> str:
    """Konwertuje UTC ISO timestamp (np. '2026-05-09T14:00:00.000Z') na lokalny 'YYYY-MM-DD HH:MM'."""
    if not iso:
        return iso
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        local_dt = dt.astimezone()  # system local timezone
        return local_dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return iso


def _get_client() -> ConfluenceCalendarClient:
    global _client
    if _client is None:
        _client = ConfluenceCalendarClient()
    return _client


def _fmt_validation_error(exc: ValidationError) -> str:
    lines = ["BŁĄD WALIDACJI – popraw dane i wywołaj narzędzie ponownie:"]
    for e in exc.errors():
        field = " → ".join(str(p) for p in e["loc"])
        lines.append(f"  • {field}: {e['msg']}")
    return "\n".join(lines)


# ─── Odczyt ──────────────────────────────────────────────────────────────────


@tool
def list_calendars() -> str:
    """
    Zwraca listę dostępnych kalendarzy Confluence z ich ID i nazwami.

    ZASADA: Wywołaj to narzędzie jako PIERWSZE zawsze gdy potrzebujesz
    calendar_id. Nigdy nie zgaduj, nie wymyślaj ani nie zapamiętuj ID
    z poprzedniej sesji – ID może się zmienić.
    """
    try:
        cals = _get_client().get_calendars()
    except Exception as exc:
        return f"Błąd pobierania kalendarzy: {exc}"

    if not cals:
        return "Brak dostępnych kalendarzy."

    lines = [f"Dostępne kalendarze ({len(cals)}):"]
    for c in cals:
        lines.append(
            f"  • id={c['id']!r}  "
            f"name={c.get('name', '?')!r}  "
            f"space={c.get('spaceKey', '?')!r}"
        )
    return "\n".join(lines)


@tool
def get_events(calendar_id: str, start_date: str, end_date: str) -> str:
    """
    Pobiera wydarzenia z kalendarza w podanym zakresie dat.

    Args:
        calendar_id: UUID kalendarza z list_calendars. Nigdy nie zmyślaj.
        start_date:  Format YYYY-MM-DD.
        end_date:    Format YYYY-MM-DD.

    ZASADA: Wywołaj to narzędzie PRZED propose_update_event lub
    propose_delete_event – tylko wtedy uzyskasz prawdziwy event_uid
    i sub_calendar_id.
    """
    try:
        inp = GetEventsInput(
            calendar_id=calendar_id, start_date=start_date, end_date=end_date
        )
    except ValidationError as exc:
        return _fmt_validation_error(exc)

    try:
        events = _get_client().get_events(inp.calendar_id, inp.start_date, inp.end_date)
    except Exception as exc:
        return f"Błąd pobierania wydarzeń: {exc}"

    if not events:
        return (
            f"Brak wydarzeń w kalendarzu {inp.calendar_id!r} "
            f"od {inp.start_date} do {inp.end_date}."
        )

    lines = [f"Znalezione wydarzenia ({len(events)}):"]
    for e in events:
        time_info = "cały dzień" if e.all_day else f"{_fmt_local(e.start)} – {_fmt_local(e.end)}"
        lines.append(
            f"  • event_uid={e.event_uid!r}\n"
            f"    sub_calendar_id={e.sub_calendar_id!r}\n"
            f"    title={e.title!r}\n"
            f"    czas={time_info}\n"
            f"    opis={e.description[:80]!r}"
        )
    return "\n".join(lines)


@tool
def get_today_events(calendar_id: str) -> str:
    """
    Pobiera wydarzenia z dzisiaj z podanego kalendarza.

    Args:
        calendar_id: UUID kalendarza z list_calendars.
    """
    try:
        _check = GetEventsInput(
            calendar_id=calendar_id, start_date="2000-01-01", end_date="2000-01-01"
        )
    except ValidationError as exc:
        return _fmt_validation_error(exc)

    try:
        events = _get_client().get_today_events(calendar_id)
    except Exception as exc:
        return f"Błąd: {exc}"

    if not events:
        return "Brak wydarzeń na dziś."

    lines = [f"Dzisiejsze wydarzenia ({len(events)}):"]
    for e in events:
        time_info = "cały dzień" if e.all_day else f"{_fmt_local(e.start)} – {_fmt_local(e.end)}"
        lines.append(f"  • {e.title!r} [{time_info}]  uid={e.event_uid!r}")
    return "\n".join(lines)

@tool
def get_upcoming_events() -> str:
    """
    Pobiera nadchodzące wydarzenia (w ciągu 30 dni) ze WSZYSTKICH kalendarzy.

    Używaj tego narzędzia gdy użytkownik pyta o nadchodzące/przyszłe wydarzenia
    bez podawania konkretnego kalendarza.
    """
    try:
        cals = _get_client().get_calendars()
    except Exception as exc:
        return f"Błąd pobierania kalendarzy: {exc}"

    if not cals:
        return "Brak dostępnych kalendarzy."

    all_events = []
    for cal in cals:
        try:
            event = _get_client().get_upcoming_event(cal["id"])
            if event:
                all_events.append((cal.get("name", cal["id"]), event))
        except Exception:
            continue

    if not all_events:
        return "Brak nadchodzących wydarzeń w ciągu najbliższych 30 dni."

    all_events.sort(key=lambda x: x[1].start)
    lines = [f"Nadchodzące wydarzenia ({len(all_events)}):"]
    for cal_name, e in all_events:
        time_info = "cały dzień" if e.all_day else f"{_fmt_local(e.start)} – {_fmt_local(e.end)}"
        lines.append(f"  • [{cal_name}] {e.title!r} – {time_info}")
    return "\n".join(lines)


# Słownik synonimów: polskie pojęcia → lista angielskich słów kluczowych dodawanych automatycznie
_KEYWORD_SYNONYMS: dict[str, list[str]] = {
    "serwis": ["maintenance", "service"],
    "prace serwisowe": ["maintenance", "service"],
    "prace konserwacyjne": ["maintenance", "service"],
    "konserwacja": ["maintenance", "service"],
    "awaria": ["unavailability", "outage", "incident"],
    "niedostępność": ["unavailability", "outage"],
    "spotkanie": ["meeting", "spotkanie"],
    "zebranie": ["meeting", "zebranie"],
    "aktualizacja": ["update", "upgrade", "aktualizacja"],
    "wdrożenie": ["deployment", "release", "wdrożenie"],
    "backup": ["backup", "kopia"],
    "kopia zapasowa": ["backup"],
}


# Polskie końcówki fleksyjne do odcięcia (od najdłuższych, żeby nie obciąć za mało)
_PL_SUFFIXES = [
    "ością", "owymi", "owego", "owym", "owej", "owie",
    "kami", "iem", "iem", "ami", "owi", "iem",
    "em", "om", "ek", "ą", "ę", "i", "y", "a",
]


def _stem_pl(word: str) -> str:
    """Odcina typowe polskie końcówki żeby uzyskać przybliżony rdzeń."""
    if len(word) <= 3:
        return word
    for suffix in _PL_SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def _expand_keywords(keyword: str) -> list[str]:
    """Rozszerza słowo kluczowe o synonimy angielskie i rdzenie po odjęciu końcówek."""
    parts = [k.strip().lower() for k in keyword.split(",") if k.strip()]
    expanded: set[str] = set(parts)
    for part in parts:
        # Dodaj rdzeń (np. 'anonem' → 'anon')
        stem = _stem_pl(part)
        if stem != part:
            expanded.add(stem)
        # Dodaj synonimy angielskie
        for pl_phrase, synonyms in _KEYWORD_SYNONYMS.items():
            if pl_phrase in part or part in pl_phrase:
                expanded.update(synonyms)
    return list(expanded)


@tool
def search_upcoming_events(keyword: str) -> str:
    """
    Wyszukuje NAJBLIŻSZE wydarzenie (w ciągu 30 dni) pasujące do słowa kluczowego.
    Przeszukuje tytuł i nazwę kalendarza. Używaj gdy użytkownik pyta o następne/najbliższe wydarzenie.
    Można podać kilka słów kluczowych oddzielonych przecinkiem (np. 'maintenance,service').

    Args:
        keyword: Słowo kluczowe lub kilka słów oddzielonych przecinkiem (np. 'maintenance,service,serwis').
    """
    from datetime import date as _date, timedelta
    try:
        cals = _get_client().get_calendars()
    except Exception as exc:
        return f"Błąd pobierania kalendarzy: {exc}"

    if not cals:
        return "Brak dostępnych kalendarzy."

    keywords = _expand_keywords(keyword)
    today = _date.today()
    end = today + timedelta(days=30)
    matches = []
    for cal in cals:
        try:
            cal_name = cal.get("name", cal["id"])
            events = _get_client().get_events(cal["id"], start=today, end=end)
            for e in events:
                title_lower = e.title.lower()
                cal_lower = cal_name.lower()
                if any(kw in title_lower or kw in cal_lower for kw in keywords):
                    matches.append((cal_name, e))
        except Exception:
            continue

    if not matches:
        return f"Brak nadchodzących wydarzeń pasujących do '{keyword}'."

    matches.sort(key=lambda x: x[1].start)
    cal_name, e = matches[0]
    time_info = "cały dzień" if e.all_day else f"{_fmt_local(e.start)} – {_fmt_local(e.end)}"
    return f"Najbliższe wydarzenie pasujące do '{keyword}':\n  • [{cal_name}] {e.title!r} – {time_info}"


@tool
def search_all_upcoming_events(keyword: str) -> str:
    """
    Wyszukuje WSZYSTKIE nadchodzące wydarzenia (w ciągu 30 dni) pasujące do słowa kluczowego.
    Używaj gdy użytkownik pyta o wszystkie nadchodzące wydarzenia danego typu.

    Args:
        keyword: Słowo kluczowe do wyszukania (np. 'maintenance', 'spotkanie').
    """
    from datetime import date as _date, timedelta
    try:
        cals = _get_client().get_calendars()
    except Exception as exc:
        return f"Błąd pobierania kalendarzy: {exc}"

    if not cals:
        return "Brak dostępnych kalendarzy."

    keywords = _expand_keywords(keyword)
    today = _date.today()
    end = today + timedelta(days=30)
    matches = []
    for cal in cals:
        try:
            cal_name = cal.get("name", cal["id"])
            events = _get_client().get_events(cal["id"], start=today, end=end)
            for e in events:
                title_lower = e.title.lower()
                cal_lower = cal_name.lower()
                if any(kw in title_lower or kw in cal_lower for kw in keywords):
                    matches.append((cal_name, e))
        except Exception:
            continue

    if not matches:
        return f"Brak nadchodzących wydarzeń pasujących do '{keyword}'."

    matches.sort(key=lambda x: x[1].start)
    lines = [f"Wszystkie nadchodzące wydarzenia pasujące do '{keyword}' ({len(matches)}):"]
    for cal_name, e in matches:
        time_info = "cały dzień" if e.all_day else f"{_fmt_local(e.start)} – {_fmt_local(e.end)}"
        lines.append(f"  • [{cal_name}] {e.title!r} – {time_info}")
    return "\n".join(lines)


@tool
def get_events_in_range(start_date: str, end_date: str) -> str:
    """
    Pobiera wszystkie wydarzenia ze WSZYSTKICH kalendarzy w podanym przedziale dat.
    Używaj gdy użytkownik pyta o tydzień, kilka dni, zakres dat (np. 'w przyszłym tygodniu', 'od X do Y').

    Args:
        start_date: Data początkowa w formacie YYYY-MM-DD.
        end_date:   Data końcowa w formacie YYYY-MM-DD (włącznie).
    """
    from datetime import datetime as _dt, timedelta as _td
    try:
        cals = _get_client().get_calendars()
    except Exception as exc:
        return f"Błąd pobierania kalendarzy: {exc}"

    if not cals:
        return "Brak dostępnych kalendarzy."

    # extend end by 1 day so API includes end_date
    try:
        end_exclusive = (_dt.strptime(end_date, "%Y-%m-%d") + _td(days=1)).strftime("%Y-%m-%d")
    except ValueError:
        end_exclusive = end_date

    all_events = []
    for cal in cals:
        try:
            cal_name = cal.get("name", cal["id"])
            events = _get_client().get_events(cal["id"], start=start_date, end=end_exclusive)
            for e in events:
                try:
                    local_start = _dt.fromisoformat(e.start.replace("Z", "+00:00")).astimezone()
                    if not (start_date <= local_start.strftime("%Y-%m-%d") <= end_date):
                        continue
                except Exception:
                    pass
                all_events.append((cal_name, e))
        except Exception:
            continue

    if not all_events:
        return f"Brak wydarzeń od {start_date} do {end_date}."

    all_events.sort(key=lambda x: x[1].start)
    lines = [f"Wydarzenia od {start_date} do {end_date} ({len(all_events)}):"]
    for cal_name, e in all_events:
        time_info = "cały dzień" if e.all_day else f"{_fmt_local(e.start)} – {_fmt_local(e.end)}"
        lines.append(f"  • [{cal_name}] {e.title!r} – {time_info}")
    return "\n".join(lines)


@tool
def search_events_in_range(keyword: str, start_date: str, end_date: str) -> str:
    """
    Wyszukuje wydarzenia pasujące do słowa kluczowego w podanym przedziale dat.
    Używaj gdy użytkownik pyta o konkretny typ wydarzeń w danym zakresie czasu,
    np. 'spotkania w przyszłym tygodniu', 'maintenance przez 2 tygodnie'.

    Args:
        keyword:    Słowo kluczowe (np. 'spotkanie', 'maintenance,service', 'prace serwisowe').
        start_date: Data początkowa YYYY-MM-DD.
        end_date:   Data końcowa YYYY-MM-DD (włącznie).
    """
    from datetime import datetime as _dt, timedelta as _td
    try:
        cals = _get_client().get_calendars()
    except Exception as exc:
        return f"Błąd pobierania kalendarzy: {exc}"

    if not cals:
        return "Brak dostępnych kalendarzy."

    keywords = _expand_keywords(keyword)
    try:
        end_exclusive = (_dt.strptime(end_date, "%Y-%m-%d") + _td(days=1)).strftime("%Y-%m-%d")
    except ValueError:
        end_exclusive = end_date

    matches = []
    for cal in cals:
        try:
            cal_name = cal.get("name", cal["id"])
            events = _get_client().get_events(cal["id"], start=start_date, end=end_exclusive)
            for e in events:
                try:
                    local_start = _dt.fromisoformat(e.start.replace("Z", "+00:00")).astimezone()
                    if not (start_date <= local_start.strftime("%Y-%m-%d") <= end_date):
                        continue
                except Exception:
                    pass
                title_lower = e.title.lower()
                cal_lower = cal_name.lower()
                if any(kw in title_lower or kw in cal_lower for kw in keywords):
                    matches.append((cal_name, e))
        except Exception:
            continue

    if not matches:
        return f"Brak wydarzeń pasujących do '{keyword}' od {start_date} do {end_date}."

    matches.sort(key=lambda x: x[1].start)
    lines = [f"Wydarzenia pasujące do '{keyword}' od {start_date} do {end_date} ({len(matches)}):"]
    for cal_name, e in matches:
        time_info = "cały dzień" if e.all_day else f"{_fmt_local(e.start)} – {_fmt_local(e.end)}"
        lines.append(f"  • [{cal_name}] {e.title!r} – {time_info}")
    return "\n".join(lines)


@tool
def get_events_on_date(date: str) -> str:
    """
    Pobiera wszystkie wydarzenia z podanego dnia ze WSZYSTKICH kalendarzy.
    Używaj gdy użytkownik pyta o konkretny dzień: 'dziś', 'jutro', 'w piątek' itp.
    Podaj date w formacie YYYY-MM-DD.

    Args:
        date: Data w formacie YYYY-MM-DD (np. '2026-05-09').
    """
    try:
        cals = _get_client().get_calendars()
    except Exception as exc:
        return f"Błąd pobierania kalendarzy: {exc}"

    if not cals:
        return "Brak dostępnych kalendarzy."

    from datetime import timedelta as _td
    try:
        end_date = (datetime.strptime(date, "%Y-%m-%d") + _td(days=1)).strftime("%Y-%m-%d")
    except ValueError:
        end_date = date

    all_events = []
    for cal in cals:
        try:
            events = _get_client().get_events(cal["id"], start=date, end=end_date)
            cal_name = cal.get("name", cal["id"])
            for e in events:
                # Filter to only events whose local start date matches requested date
                try:
                    local_start = datetime.fromisoformat(e.start.replace("Z", "+00:00")).astimezone()
                    if local_start.strftime("%Y-%m-%d") != date:
                        continue
                except Exception:
                    pass
                all_events.append((cal_name, e))
        except Exception:
            continue

    if not all_events:
        return f"Brak wydarzeń w dniu {date}."

    all_events.sort(key=lambda x: x[1].start)
    lines = [f"Wydarzenia w dniu {date} ({len(all_events)}):"]
    for cal_name, e in all_events:
        time_info = "cały dzień" if e.all_day else f"{_fmt_local(e.start)} – {_fmt_local(e.end)}"
        lines.append(f"  • [{cal_name}] {e.title!r} – {time_info}")
    return "\n".join(lines)

# ─── Propozycje (propose_* + confirm) ────────────────────────────────────────

@tool
def propose_create_event(
    calendar_id: str,
    title: str,
    start_date: str,
    end_date: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    description: str = "",
) -> str:
    """
    Proponuje stworzenie nowego wydarzenia w kalendarzu.
    NIE tworzy go – tylko zapamiętuje propozycję do potwierdzenia.

    Args:
        calendar_id:  UUID z list_calendars. Nigdy nie zmyślaj.
        title:        Tytuł (niepusty).
        start_date:   YYYY-MM-DD.
        end_date:     YYYY-MM-DD.
        start_time:   HH:MM lub "" dla całodniowych.
        end_time:     HH:MM lub "" dla całodniowych.
        description:  Opcjonalny opis.

    Po wywołaniu: przedstaw propozycję użytkownikowi i zapytaj
    o potwierdzenie. Następnie wywołaj confirm_pending_action (tak)
    lub cancel_pending_action (nie).
    """
    # Jeśli calendar_id nie wygląda jak UUID – pobierz kalendarze i wybierz pierwszy
    cal_name: str = ""
    all_cals: list = []
    if not _UUID_RE.match(calendar_id.strip()):
        try:
            all_cals = _get_client().get_calendars()
        except Exception as exc:
            return f"Błąd pobierania kalendarzy: {exc}"
        if not all_cals:
            return "Brak dostępnych kalendarzy – nie można utworzyć wydarzenia."

        # Wybierz kalendarz na podstawie słów kluczowych w tytule/opisie
        _SPECIFIC_KW = {"maintenance", "downtime", "awaria", "przerwa", "serwis",
                        "workers", "pracownicy", "leaves", "urlopy", "holidays", "świeta"}
        _MAINTENANCE_KW = {"maintenance", "downtime", "awaria", "przerwa", "serwis"}
        combined = (title + " " + description).lower()

        event_is_maintenance = any(kw in combined for kw in _MAINTENANCE_KW)

        if event_is_maintenance:
            chosen = next(
                (c for c in all_cals if any(kw in c.get("name", "").lower() for kw in _MAINTENANCE_KW)),
                all_cals[0],
            )
        else:
            # Preferuj kalendarz bez specyficznych słów kluczowych w nazwie
            chosen = next(
                (c for c in all_cals if not any(kw in c.get("name", "").lower() for kw in _SPECIFIC_KW)),
                all_cals[0],
            )

        calendar_id = chosen["id"]
        cal_name = chosen.get("name", "")
    else:
        # Spróbuj pobrać nazwę i resztę kalendarzy dla podanego UUID
        try:
            all_cals = _get_client().get_calendars()
            cal_name = next((c.get("name", "") for c in all_cals if c["id"] == calendar_id), "")
        except Exception:
            cal_name = ""

    try:
        inp = CreateEventInput(
            calendar_id=calendar_id,
            title=title,
            start_date=start_date,
            end_date=end_date or None,
            start_time=start_time or None,
            end_time=end_time or None,
            description=description,
        )
    except ValidationError as exc:
        return _fmt_validation_error(exc)

    time_str = ""
    if inp.start_time:
        time_str = f" o {inp.start_time}"
        if inp.end_time:
            time_str += f"–{inp.end_time}"

    cal_display = f"{cal_name} ({inp.calendar_id})" if cal_name else inp.calendar_id

    # Lista pozostałych kalendarzy do wyboru
    other_cals = [c for c in all_cals if c["id"] != inp.calendar_id]
    other_str = ""
    if other_cals:
        other_lines = "\n".join(f"    • {c.get('name','?')} ({c['id']})" for c in other_cals)
        other_str = f"\n\nInne dostępne kalendarze:\n{other_lines}\n(Powiedz 'zmień kalendarz na <nazwa>' jeśli chcesz inny)"

    desc = (
        "PROPOZYCJA UTWORZENIA WYDARZENIA:\n"
        f"  Tytuł:     {inp.title}\n"
        f"  Data:      {inp.start_date}"
        + (f" → {inp.end_date}" if inp.end_date != inp.start_date else "")
        + time_str + "\n"
        f"  Kalendarz: {cal_display}\n"
        f"  Opis:      {inp.description or '(brak)'}"
        + other_str
    )

    _PENDING.clear()
    _PENDING.update({
        "action": "create_event",
        "description": desc,
        "kwargs": {
            "calendar_id": inp.calendar_id,
            "title": inp.title,
            "start_date": inp.start_date,
            "end_date": inp.end_date,
            "start_time": inp.start_time,
            "end_time": inp.end_time,
            "description": inp.description,
        },
    })
    return desc


@tool
def propose_update_event(
    calendar_id: str,
    event_uid: str,
    start_date: str,
    end_date: str,
    title: str = "",
    start_time: str = "",
    end_time: str = "",
    description: str = "",
) -> str:
    """
    Proponuje aktualizację istniejącego wydarzenia.
    NIE modyfikuje go – tylko zapamiętuje propozycję.

    Args:
        calendar_id: UUID z list_calendars.
        event_uid:   UID z get_events. Nigdy nie zmyślaj.
        start_date:  YYYY-MM-DD (wymagane nawet bez zmiany daty).
        end_date:    YYYY-MM-DD.
        title:       Nowy tytuł lub "" = bez zmiany.
        start_time:  HH:MM lub "" dla całodniowych.
        end_time:    HH:MM lub "" dla całodniowych.
        description: Nowy opis lub "" = bez zmiany.

    ZASADA: Najpierw wywołaj get_events aby uzyskać prawdziwy event_uid.
    """
    # Auto-rozwiąż calendar_id jeśli to nazwa zamiast UUID
    if not _UUID_RE.match(calendar_id.strip()):
        try:
            all_cals = _get_client().get_calendars()
            kw = calendar_id.strip().lower()
            chosen = next(
                (c for c in all_cals if kw in c.get("name", "").lower() or c["id"] == calendar_id),
                all_cals[0] if all_cals else None,
            )
            if chosen:
                calendar_id = chosen["id"]
        except Exception:
            pass

    try:
        inp = UpdateEventInput(
            calendar_id=calendar_id,
            event_uid=event_uid,
            start_date=start_date,
            end_date=end_date,
            title=title or None,
            start_time=start_time or None,
            end_time=end_time or None,
            description=description or None,
        )
    except ValidationError as exc:
        return _fmt_validation_error(exc)

    time_str = ""
    if inp.start_time:
        time_str = f" o {inp.start_time}"
        if inp.end_time:
            time_str += f"–{inp.end_time}"

    desc = (
        "PROPOZYCJA AKTUALIZACJI WYDARZENIA:\n"
        f"  UID:        {inp.event_uid}\n"
        f"  Nowy tytuł: {inp.title or '(bez zmiany)'}\n"
        f"  Nowa data:  {inp.start_date} → {inp.end_date}{time_str}\n"
        f"  Opis:       {inp.description or '(bez zmiany)'}"
    )

    _PENDING.clear()
    _PENDING.update({
        "action": "update_event",
        "description": desc,
        "kwargs": {
            "calendar_id": inp.calendar_id,
            "event_uid": inp.event_uid,
            "start_date": inp.start_date,
            "end_date": inp.end_date,
            "title": inp.title,
            "start_time": inp.start_time,
            "end_time": inp.end_time,
            "description": inp.description,
        },
    })
    return desc


@tool
def find_and_update_event(
    keyword: str,
    new_start_time: str = "",
    new_end_time: str = "",
    new_title: str = "",
    new_date: str = "",
    new_description: str = "",
    search_start_date: str = "",
    search_end_date: str = "",
) -> str:
    """
    Wyszukuje wydarzenie po słowie kluczowym i proponuje jego aktualizację.
    Używaj zamiast propose_update_event gdy nie znasz event_uid.
    Obsługuje zmianę godzin, tytułu, daty lub opisu.

    Args:
        keyword:           Słowo kluczowe do znalezienia wydarzenia (np. 'spotkanie z klientem').
        new_start_time:    Nowa godzina rozpoczęcia HH:MM (opcjonalna).
        new_end_time:      Nowa godzina zakończenia HH:MM (opcjonalna).
        new_title:         Nowy tytuł (opcjonalny, '' = bez zmiany).
        new_date:          Nowa data YYYY-MM-DD (opcjonalna, '' = bez zmiany daty).
        new_description:   Nowy opis (opcjonalny).
        search_start_date: Ogranicz szukanie od tej daty YYYY-MM-DD (np. pierwszy dzień miesiąca).
        search_end_date:   Ogranicz szukanie do tej daty YYYY-MM-DD (np. ostatni dzień miesiąca).
    """
    from datetime import date as _date, timedelta
    today = _date.today()
    if search_start_date:
        try:
            today = _date.fromisoformat(search_start_date)
        except ValueError:
            pass
    if search_end_date:
        try:
            end = _date.fromisoformat(search_end_date)
        except ValueError:
            end = today + timedelta(days=60)
    else:
        end = today + timedelta(days=60)

    try:
        cals = _get_client().get_calendars()
    except Exception as exc:
        return f"Błąd pobierania kalendarzy: {exc}"

    keywords = _expand_keywords(keyword)
    matches = []
    for cal in cals:
        try:
            cal_name = cal.get("name", cal["id"])
            events = _get_client().get_events(cal["id"], start=today, end=end)
            for e in events:
                if any(kw in e.title.lower() or kw in cal_name.lower() for kw in keywords):
                    matches.append((cal["id"], cal_name, e))
        except Exception:
            continue

    if not matches:
        return f"Nie znaleziono nadchodzących wydarzeń pasujących do '{keyword}'."
    if len(matches) > 1:
        lines = [f"Znaleziono {len(matches)} pasujących wydarzeń – sprecyzuj:"]
        for cal_id, cal_name, e in matches:
            t = _fmt_local(e.start) if not e.all_day else "cały dzień"
            lines.append(f"  • [{cal_name}] {e.title!r} – {t}")
        return "\n".join(lines)

    cal_id, cal_name, e = matches[0]

    # Użyj istniejących wartości jeśli brak nowych
    from datetime import datetime as _dt
    try:
        local_start = _dt.fromisoformat(e.start.replace("Z", "+00:00")).astimezone()
        local_end   = _dt.fromisoformat(e.end.replace("Z", "+00:00")).astimezone()
        existing_date       = local_start.strftime("%Y-%m-%d")
        existing_start_time = local_start.strftime("%H:%M")
        existing_end_time   = local_end.strftime("%H:%M")
    except Exception:
        existing_date       = e.start[:10]
        existing_start_time = ""
        existing_end_time   = ""

    use_date       = new_date       or existing_date
    use_start_time = new_start_time or existing_start_time
    use_end_time   = new_end_time   or existing_end_time

    time_str = f" o {use_start_time}–{use_end_time}" if use_start_time else ""
    desc = (
        "PROPOZYCJA AKTUALIZACJI WYDARZENIA:\n"
        f"  Tytuł:      {new_title or e.title}\n"
        f"  Data:       {use_date}{time_str}\n"
        f"  Kalendarz:  {cal_name}\n"
        f"  Opis:       {new_description or '(bez zmiany)'}"
    )

    _PENDING.clear()
    _PENDING.update({
        "action": "update_event",
        "description": desc,
        "kwargs": {
            "calendar_id": cal_id,
            "event_uid":   e.event_uid,
            "start_date":  use_date,
            "end_date":    use_date,
            "title":       new_title or None,
            "start_time":  use_start_time or None,
            "end_time":    use_end_time   or None,
            "description": new_description or None,
        },
    })
    return desc


@tool
def find_and_delete_event(keyword: str, search_start_date: str = "", search_end_date: str = "") -> str:
    """
    Wyszukuje wydarzenie po słowie kluczowym i proponuje jego usunięcie.
    Używaj zamiast propose_delete_event gdy nie znasz event_uid.

    Args:
        keyword:           Słowo kluczowe do znalezienia wydarzenia (np. 'maintenance 16 maja').
        search_start_date: Ogranicz szukanie od tej daty YYYY-MM-DD (opcjonalna).
        search_end_date:   Ogranicz szukanie do tej daty YYYY-MM-DD (opcjonalna).
    """
    from datetime import date as _date, timedelta
    today = _date.today()
    if search_start_date:
        try:
            today = _date.fromisoformat(search_start_date)
        except ValueError:
            pass
    if search_end_date:
        try:
            end = _date.fromisoformat(search_end_date)
        except ValueError:
            end = today + timedelta(days=60)
    else:
        end = today + timedelta(days=60)

    try:
        cals = _get_client().get_calendars()
    except Exception as exc:
        return f"Błąd pobierania kalendarzy: {exc}"

    keywords = _expand_keywords(keyword)
    matches = []
    for cal in cals:
        try:
            cal_name = cal.get("name", cal["id"])
            events = _get_client().get_events(cal["id"], start=today, end=end)
            for e in events:
                if any(kw in e.title.lower() or kw in cal_name.lower() for kw in keywords):
                    matches.append((cal["id"], cal_name, e))
        except Exception:
            continue

    if not matches:
        return f"Nie znaleziono nadchodzących wydarzeń pasujących do '{keyword}'."
    if len(matches) > 1:
        lines = [f"Znaleziono {len(matches)} pasujących wydarzeń – sprecyzuj:"]
        for cal_id, cal_name, e in matches:
            t = _fmt_local(e.start) if not e.all_day else "cały dzień"
            lines.append(f"  • [{cal_name}] {e.title!r} – {t}")
        return "\n".join(lines)

    cal_id, cal_name, e = matches[0]
    t = _fmt_local(e.start) if not e.all_day else "cały dzień"
    desc = (
        "PROPOZYCJA USUNIĘCIA WYDARZENIA:\n"
        f"  Tytuł:     {e.title!r}\n"
        f"  Termin:    {t}\n"
        f"  Kalendarz: {cal_name}"
    )

    _PENDING.clear()
    _PENDING.update({
        "action": "delete_event",
        "description": desc,
        "kwargs": {
            "event_uid":       e.event_uid,
            "sub_calendar_id": e.sub_calendar_id if hasattr(e, "sub_calendar_id") else cal_id,
        },
    })
    return desc


@tool
def propose_delete_event(event_uid: str, sub_calendar_id: str) -> str:
    """
    Proponuje usunięcie istniejącego wydarzenia.
    NIE usuwa go – tylko zapamiętuje propozycję.

    Args:
        event_uid:       UID z get_events. Nigdy nie zmyślaj.
        sub_calendar_id: sub_calendar_id z get_events. Nigdy nie zmyślaj.

    ZASADA: Najpierw wywołaj get_events aby uzyskać obie wartości.
    Usunięcia nie można cofnąć.
    """
    try:
        inp = DeleteEventInput(event_uid=event_uid, sub_calendar_id=sub_calendar_id)
    except ValidationError as exc:
        return _fmt_validation_error(exc)

    desc = (
        "PROPOZYCJA USUNIĘCIA WYDARZENIA (NIEODWRACALNE):\n"
        f"  UID:             {inp.event_uid}\n"
        f"  sub_calendar_id: {inp.sub_calendar_id}"
    )

    _PENDING.clear()
    _PENDING.update({
        "action": "delete_event",
        "description": desc,
        "kwargs": {
            "event_uid": inp.event_uid,
            "sub_calendar_id": inp.sub_calendar_id,
        },
    })
    return desc


@tool
def confirm_pending_action() -> str:
    """
    Wykonuje ostatnio zaproponowane działanie po POTWIERDZENIU przez użytkownika.

    Wywołaj TYLKO gdy użytkownik powiedział "tak", "potwierdź", "zgadzam się" itp.
    Jeśli użytkownik odmówił → wywołaj cancel_pending_action.
    """
    if not _PENDING:
        return "Brak oczekującego działania do potwierdzenia."

    action = _PENDING.get("action")
    kwargs: dict[str, Any] = _PENDING.get("kwargs", {})
    client = _get_client()

    try:
        if action == "create_event":
            event = client.create_event(**kwargs)
            _PENDING.clear()
            return (
                "Wydarzenie zostało UTWORZONE.\n"
                f"  UID:   {event.event_uid}\n"
                f"  Tytuł: {event.title}\n"
                f"  Start: {event.start}"
            )

        if action == "update_event":
            event = client.update_event(**kwargs)
            _PENDING.clear()
            return (
                "Wydarzenie zostało ZAKTUALIZOWANE.\n"
                f"  UID:   {event.event_uid}\n"
                f"  Tytuł: {event.title}"
            )

        if action == "delete_event":
            @dataclass
            class _Proxy:
                event_uid: str
                sub_calendar_id: str

            client.delete_event(_Proxy(**kwargs))
            _PENDING.clear()
            return f"Wydarzenie {kwargs['event_uid']!r} zostało USUNIĘTE."

        _PENDING.clear()
        return f"Nieznany typ działania: {action!r}"

    except Exception as exc:
        _PENDING.clear()
        return f"Błąd wykonania działania: {exc}"


@tool
def cancel_pending_action() -> str:
    """
    Anuluje zaproponowane działanie BEZ jego wykonywania.
    Wywołaj gdy użytkownik odmówił potwierdzenia (powiedział "nie", "anuluj" itp.).
    """
    if not _PENDING:
        return "Brak oczekującego działania."
    _PENDING.clear()
    return "Działanie zostało anulowane. Nic nie zostało zmienione."


# Eksportowana lista narzędzi do build_agent()
CONFLUENCE_TOOLS = [
    list_calendars,
    get_events,
    get_today_events,
    get_upcoming_events,
    search_upcoming_events,
    search_all_upcoming_events,
    get_events_on_date,
    get_events_in_range,
    search_events_in_range,
    propose_create_event,
    propose_update_event,
    find_and_update_event,
    find_and_delete_event,
    propose_delete_event,
    confirm_pending_action,
    cancel_pending_action,
]
