"""
Integracja z Atlassian Confluence Calendar API.

Obsługuje:
- listowanie kalendarzy dostępnych dla użytkownika
- pobieranie wydarzeń z zakresu dat
- tworzenie nowego wydarzenia
- aktualizację istniejącego wydarzenia
- usuwanie wydarzenia

Uwagi dot. architektury Confluence Calendar:
- Użytkownik widzi „parent" kalendarze (typeKey: calendar3.subcalendar.type.parent).
- Każde nowe wydarzenie jest przechowywane w „child" subkalendarzu (tworzonym
  automatycznie przez API przy pierwszym wydarzeniu danego typu).
- GET events wymaga child subCalendarId; create/update używają parent subCalendarId.
- Klient utrzymuje wewnętrzny cache parent→children (uzupełniany po każdym
  create_event), dzięki czemu get_events może działać na parent ID.
"""

import asyncio
import base64
import os
from datetime import date, datetime
from typing import Any

import httpx
from dotenv import load_dotenv

load_dotenv()

# Znak „narrow no-break space" (U+202F) wymagany przez Confluence
# między cyframi a AM/PM w polach czasu.
_NNBS = "\u202f"

_CALENDAR_API = "/rest/calendar-services/1.0/calendar"


# ---------------------------------------------------------------------------
# Wyjątki
# ---------------------------------------------------------------------------


class ConfluenceAPIError(Exception):
    def __init__(self, status_code: int, detail: Any) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"Confluence API error {status_code}: {detail}")


class ConfluenceConfigError(Exception):
    def __init__(self, missing_vars: list[str]) -> None:
        self.missing_vars = missing_vars
        vars_str = ", ".join(missing_vars)
        super().__init__(
            f"Brakujące zmienne środowiskowe: {vars_str}. "
            "Skopiuj .env.example jako .env i uzupełnij dane."
        )


# ---------------------------------------------------------------------------
# Pomocnicze funkcje formatowania dat
# ---------------------------------------------------------------------------


def _fmt_date_api(d: date | datetime | str) -> str:
    """
    Formatuje datę do formatu wymaganego przez Confluence Calendar API
    przy odczycie wydarzeń: ISO 8601 z sufiksem 'Z'.
    Przykład: "2026-04-01T00:00:00Z"
    """
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(d, date):
        return f"{d.isoformat()}T00:00:00Z"
    if len(str(d)) == 10:
        return f"{d}T00:00:00Z"
    return str(d)


def _fmt_date_form(d: date | datetime | str) -> str:
    """
    Formatuje datę do formatu 'MMM D, YYYY' wymaganego przez pola formularza
    tworzenia/edycji wydarzeń (np. 'Apr 1, 2026').
    """
    if isinstance(d, str) and len(d) == 10:
        d = datetime.strptime(d, "%Y-%m-%d")
    if isinstance(d, (date, datetime)):
        month = d.strftime("%b")
        day = str(d.day)
        year = d.strftime("%Y")
        return f"{month} {day}, {year}"
    return str(d)


def _fmt_time_form(t: str | None) -> str | None:
    """
    Formatuje ciąg godziny do formatu '10:00\u202fAM' (z narrow no-break space).
    Akceptuje: 'HH:MM' (24h), 'H:MM AM/PM' lub None (= cały dzień).
    """
    if t is None:
        return None
    t = t.strip()
    for suffix in ("AM", "PM", "am", "pm"):
        if t.upper().endswith(suffix):
            base = t[: -len(suffix)].strip()
            return f"{base}{_NNBS}{suffix.upper()}"
    # Format 24h: HH:MM
    try:
        h, m = (int(x) for x in t.split(":")[:2])
        suffix = "AM" if h < 12 else "PM"
        h12 = h % 12 or 12
        return f"{h12}:{m:02d}{_NNBS}{suffix}"
    except ValueError:
        return t


# ---------------------------------------------------------------------------
# Model danych
# ---------------------------------------------------------------------------


class CalendarEvent:
    """
    Reprezentacja wydarzenia kalendarza Confluence.

    Pola odczytywane z surowej odpowiedzi API (GET events lub odpowiedź create):
      - event_uid        : unikalny iCal ID  (np. "20260401T100000Z--1@example.net")
      - sub_calendar_id  : child subCalendarId – potrzebne do usunięcia
      - title            : tytuł (pole 'what' formularza)
      - start / end      : ISO 8601 (np. "2026-04-01T10:00:00.000Z")
      - description      : opis
      - location         : lokalizacja (brak w tym API – zachowany dla zgodności)
      - all_day          : czy całodzienne
      - attendees        : lista uczestników (pole 'invitees', nieobsługiwane w tym API)
    """

    def __init__(self, raw: dict[str, Any], sub_calendar_id: str = "") -> None:
        self._raw = raw
        self._sub_calendar_id = sub_calendar_id or raw.get("subCalendarId", "")

    @property
    def event_uid(self) -> str:
        """iCal UID – używany do update/delete."""
        return self._raw.get("id", "")

    @property
    def sub_calendar_id(self) -> str:
        """Child subCalendarId – wymagany przy DELETE."""
        return self._sub_calendar_id

    @property
    def title(self) -> str:
        return self._raw.get("title", "")

    @property
    def start(self) -> str:
        """ISO 8601 czas startu (pole 'start' lub 'originalStartDateTime')."""
        return self._raw.get("start", self._raw.get("originalStartDateTime", ""))

    @property
    def end(self) -> str:
        """ISO 8601 czas końca (pole 'end' lub 'originalEndDateTime')."""
        return self._raw.get("end", self._raw.get("originalEndDateTime", ""))

    @property
    def description(self) -> str:
        return self._raw.get("description", "")

    @property
    def location(self) -> str:
        return self._raw.get("location", "")

    @property
    def all_day(self) -> bool:
        return self._raw.get("allDay", False)

    @property
    def attendees(self) -> list[str]:
        return [p.get("name", "") for p in self._raw.get("invitees", [])]

    def to_dict(self) -> dict[str, Any]:
        return self._raw

    def __repr__(self) -> str:
        return (
            f"CalendarEvent(uid={self.event_uid!r}, title={self.title!r}, "
            f"start={self.start!r}, end={self.end!r})"
        )


# ---------------------------------------------------------------------------
# Pomocnik HTTP
# ---------------------------------------------------------------------------


def _raise_for_status(response: httpx.Response) -> None:
    if response.is_error:
        try:
            detail = response.json()
        except Exception:
            detail = response.text
        raise ConfluenceAPIError(status_code=response.status_code, detail=detail)


def _check_success(resp_json: Any) -> None:
    """Sprawdza pole 'success' w odpowiedzi API; rzuca wyjątek przy błędzie."""
    if isinstance(resp_json, dict) and not resp_json.get("success", True):
        errors = resp_json.get("fieldErrors", resp_json)
        raise ConfluenceAPIError(status_code=200, detail=errors)


# ---------------------------------------------------------------------------
# Klient synchroniczny
# ---------------------------------------------------------------------------


class ConfluenceCalendarClient:
    """
    Synchroniczny klient REST dla Confluence Calendar (Team Calendars plugin).

    Przykład użycia::

        client = ConfluenceCalendarClient()

        # Pobierz kalendarze
        calendars = client.get_calendars()
        parent_id = calendars[0]["id"]

        # Utwórz wydarzenie
        event = client.create_event(
            calendar_id=parent_id,
            title="Spotkanie zespołu",
            start_date="2026-04-10",
            end_date="2026-04-10",
            start_time="14:00",
            end_time="15:00",
        )

        # Pobierz wydarzenia
        events = client.get_events(parent_id, "2026-04-01", "2026-04-30")

        # Usuń wydarzenie
        client.delete_event(event)
    """

    def __init__(
        self,
        base_url: str | None = None,
        email: str | None = None,
        api_token: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        resolved_url = base_url or os.environ.get("CONFLUENCE_BASE_URL", "")
        resolved_email = email or os.environ.get("CONFLUENCE_EMAIL", "")
        resolved_token = api_token or os.environ.get("CONFLUENCE_API_TOKEN", "")
        missing = [
            name
            for name, val in [
                ("CONFLUENCE_BASE_URL", resolved_url),
                ("CONFLUENCE_EMAIL", resolved_email),
                ("CONFLUENCE_API_TOKEN", resolved_token),
            ]
            if not val
        ]
        if missing:
            raise ConfluenceConfigError(missing)

        self._base_url = resolved_url.rstrip("/")
        self._api = f"{self._base_url}{_CALENDAR_API}"
        self._email = resolved_email
        self._api_token = resolved_token
        self._timeout = timeout
        # Cache: parent_calendar_id -> set of known child_subCalendar_ids
        self._children: dict[str, set[str]] = {}

    # ------------------------------------------------------------------
    # Nagłówki
    # ------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        credentials = f"{self._email}:{self._api_token}"
        encoded = base64.b64encode(credentials.encode()).decode()
        return {"Authorization": f"Basic {encoded}", "Accept": "application/json"}

    # ------------------------------------------------------------------
    # Kalendarze
    # ------------------------------------------------------------------

    def get_calendars(self) -> list[dict[str, Any]]:
        """
        Zwraca listę parent-kalendarzy obserwowanych przez zalogowanego użytkownika.
        Każdy element to wewnętrzny obiekt subCalendar z polami: id, name, color,
        timeZoneId, typeKey, spaceKey i in.
        """
        url = f"{self._api}/subcalendars.json"
        with httpx.Client(timeout=self._timeout) as client:
            response = client.get(url, headers=self._headers())
        _raise_for_status(response)
        payload = response.json().get("payload", [])

        parents = []
        for item in payload:
            parent = item.get("subCalendar")
            if not parent:
                continue
            parents.append(parent)
            parent_id = parent.get("id", "")
            # Uzupełnij cache parent→children z pola childSubCalendars
            for child_item in item.get("childSubCalendars", []):
                child = child_item.get("subCalendar", {})
                child_id = child.get("id", "")
                if parent_id and child_id:
                    self._children.setdefault(parent_id, set()).add(child_id)

        return parents

    # ------------------------------------------------------------------
    # Odczyt wydarzeń
    # ------------------------------------------------------------------

    def get_events(
        self,
        calendar_id: str,
        start: date | datetime | str,
        end: date | datetime | str,
    ) -> list[CalendarEvent]:
        """
        Pobiera wydarzenia z kalendarza w podanym przedziale dat.

        Może przyjąć zarówno parent calendar_id (wtedy zapytanie obejmie
        wszystkie znane child sub-kalendarze), jak i bezpośredni child
        sub-calendar ID.

        Args:
            calendar_id: Parent lub child subCalendarId.
            start: Data początkowa (włącznie). Formaty: YYYY-MM-DD, date, datetime.
            end:   Data końcowa (włącznie). Formaty: YYYY-MM-DD, date, datetime.

        Returns:
            Lista obiektów CalendarEvent.
        """
        start_str = _fmt_date_api(start)
        end_str = _fmt_date_api(end)

        # Jeśli cache pusty – spróbuj załadować children z API
        if calendar_id not in self._children:
            try:
                self.get_calendars()
            except Exception:
                pass

        # Zbierz ID subkalendarzy do odpytania
        if calendar_id in self._children and self._children[calendar_id]:
            ids_to_query = list(self._children[calendar_id])
        else:
            ids_to_query = [calendar_id]

        all_events: list[CalendarEvent] = []
        url = f"{self._api}/events.json"
        with httpx.Client(timeout=self._timeout) as client:
            for cid in ids_to_query:
                resp = client.get(
                    url,
                    headers=self._headers(),
                    params={"subCalendarId": cid, "start": start_str, "end": end_str},
                )
                _raise_for_status(resp)
                raw_events = resp.json().get("events", [])
                all_events.extend(CalendarEvent(e) for e in raw_events)

        return all_events

    def get_today_events(self, calendar_id: str) -> list[CalendarEvent]:
        """Zwraca wydarzenia z dnia dzisiejszego."""
        today = date.today()
        return self.get_events(calendar_id, start=today, end=today)

    def get_upcoming_event(self, calendar_id: str) -> CalendarEvent | None:
        """Zwraca najbliższe nadchodzące wydarzenie (w ciągu 30 dni) lub None."""
        from datetime import timedelta
        today = date.today()
        events = self.get_events(calendar_id, start=today, end=today + timedelta(days=30))
        if not events:
            return None
        return sorted(events, key=lambda e: e.start)[0]

    # ------------------------------------------------------------------
    # Tworzenie wydarzeń
    # ------------------------------------------------------------------

    def create_event(
        self,
        calendar_id: str,
        title: str,
        start_date: date | datetime | str,
        end_date: date | datetime | str,
        *,
        start_time: str | None = None,
        end_time: str | None = None,
        description: str = "",
        event_type: str = "custom",
    ) -> CalendarEvent:
        """
        Tworzy nowe wydarzenie w kalendarzu Confluence.

        Args:
            calendar_id:  Parent subCalendarId (widoczny w get_calendars()).
            title:        Tytuł wydarzenia.
            start_date:   Data startu – YYYY-MM-DD, date lub datetime.
            end_date:     Data końca  – YYYY-MM-DD, date lub datetime.
            start_time:   Godzina startu – '14:00' lub '2:00 PM' (None = cały dzień).
            end_time:     Godzina końca  – '15:30' lub '3:30 PM' (None = cały dzień).
            description:  Opcjonalny opis tekstowy.
            event_type:   Typ w systemie Confluence Calendar. Domyślnie 'custom'.
                          Inne: 'other'. Typy 'meeting', 'leave', 'holiday'
                          wymagają wskazania osoby (pole 'who').

        Returns:
            Obiekt CalendarEvent z wypełnionym event_uid i sub_calendar_id.
        """
        url = f"{self._api}/events.json"
        payload: dict[str, str] = {
            "subCalendarId": calendar_id,
            "eventType": event_type,
            "what": title,
            "description": description,
            "startDate": _fmt_date_form(start_date),
            "endDate": _fmt_date_form(end_date),
        }
        fmt_start = _fmt_time_form(start_time)
        fmt_end = _fmt_time_form(end_time)
        if fmt_start is not None:
            payload["startTime"] = fmt_start
        if fmt_end is not None:
            payload["endTime"] = fmt_end

        with httpx.Client(timeout=self._timeout) as client:
            response = client.put(url, headers=self._headers(), data=payload)
        _raise_for_status(response)
        resp_json = response.json()
        _check_success(resp_json)

        # Wyciągnij dane eventu i child subCalendarId
        event_raw = resp_json.get("event", {})
        child_data = resp_json.get("subCalendar", {}).get("subCalendar", {})
        child_id = child_data.get("id", "")

        # Zaktualizuj cache parent->children
        if child_id:
            self._children.setdefault(calendar_id, set()).add(child_id)

        return CalendarEvent(event_raw, sub_calendar_id=child_id)

    # ------------------------------------------------------------------
    # Aktualizacja wydarzeń
    # ------------------------------------------------------------------

    def update_event(
        self,
        calendar_id: str,
        event_uid: str,
        start_date: date | datetime | str,
        end_date: date | datetime | str,
        *,
        title: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        description: str | None = None,
        event_type: str = "custom",
    ) -> CalendarEvent:
        """
        Aktualizuje istniejące wydarzenie.

        Args:
            calendar_id:  Parent subCalendarId (widoczny w get_calendars()).
            event_uid:    iCal UID wydarzenia (CalendarEvent.event_uid).
            start_date:   Data startu – wymagana (Confluence nie obsługuje partial update).
            end_date:     Data końca  – wymagana.
            title:        Nowy tytuł (None = bez zmiany).
            start_time:   Nowa godzina startu ('14:00' lub '2:00 PM'; None = cały dzień).
            end_time:     Nowa godzina końca.
            description:  Nowy opis.
            event_type:   Typ eventu (domyślnie 'custom').

        Returns:
            Zaktualizowany obiekt CalendarEvent.
        """
        url = f"{self._api}/events.json"
        payload: dict[str, str] = {
            "subCalendarId": calendar_id,
            "uid": event_uid,
            "eventType": event_type,
            "startDate": _fmt_date_form(start_date),
            "endDate": _fmt_date_form(end_date),
        }
        if title is not None:
            payload["what"] = title
        if description is not None:
            payload["description"] = description

        fmt_start = _fmt_time_form(start_time)
        fmt_end = _fmt_time_form(end_time)
        if fmt_start is not None:
            payload["startTime"] = fmt_start
        if fmt_end is not None:
            payload["endTime"] = fmt_end

        with httpx.Client(timeout=self._timeout) as client:
            response = client.put(url, headers=self._headers(), data=payload)
        _raise_for_status(response)
        resp_json = response.json()
        _check_success(resp_json)

        event_raw = resp_json.get("event", {})
        return CalendarEvent(event_raw)

    # ------------------------------------------------------------------
    # Usuwanie wydarzeń
    # ------------------------------------------------------------------

    def delete_event(self, event: CalendarEvent) -> None:
        """
        Usuwa wydarzenie z kalendarza.

        Args:
            event: Obiekt CalendarEvent zwrócony przez get_events() lub create_event().
                   Musi mieć wypełnione pola event_uid i sub_calendar_id.
        """
        url = f"{self._api}/events.json"
        payload = {
            "subCalendarId": event.sub_calendar_id,
            "uid": event.event_uid,
        }
        with httpx.Client(timeout=self._timeout) as client:
            response = client.request("DELETE", url, headers=self._headers(), data=payload)
        _raise_for_status(response)
        _check_success(response.json())


# ---------------------------------------------------------------------------
# Klient asynchroniczny
# ---------------------------------------------------------------------------


class AsyncConfluenceCalendarClient:
    """
    Asynchroniczny klient REST dla Confluence Calendar API (asyncio + httpx).

    Przykład użycia::

        async with AsyncConfluenceCalendarClient() as client:
            calendars = await client.get_calendars()
            parent_id = calendars[0]["id"]
            event = await client.create_event(
                calendar_id=parent_id,
                title="Stand-up",
                start_date="2026-04-10",
                end_date="2026-04-10",
                start_time="09:00",
                end_time="09:15",
            )
            await client.delete_event(event)
    """

    def __init__(
        self,
        base_url: str | None = None,
        email: str | None = None,
        api_token: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        resolved_url = base_url or os.environ.get("CONFLUENCE_BASE_URL", "")
        resolved_email = email or os.environ.get("CONFLUENCE_EMAIL", "")
        resolved_token = api_token or os.environ.get("CONFLUENCE_API_TOKEN", "")
        missing = [
            name
            for name, val in [
                ("CONFLUENCE_BASE_URL", resolved_url),
                ("CONFLUENCE_EMAIL", resolved_email),
                ("CONFLUENCE_API_TOKEN", resolved_token),
            ]
            if not val
        ]
        if missing:
            raise ConfluenceConfigError(missing)

        self._base_url = resolved_url.rstrip("/")
        self._api = f"{self._base_url}{_CALENDAR_API}"
        self._email = resolved_email
        self._api_token = resolved_token
        self._timeout = timeout
        self._children: dict[str, set[str]] = {}
        self._client: httpx.AsyncClient | None = None

    def _headers(self) -> dict[str, str]:
        credentials = f"{self._email}:{self._api_token}"
        encoded = base64.b64encode(credentials.encode()).decode()
        return {"Authorization": f"Basic {encoded}", "Accept": "application/json"}

    async def __aenter__(self) -> "AsyncConfluenceCalendarClient":
        self._client = httpx.AsyncClient(timeout=self._timeout)
        return self

    async def __aexit__(self, *_: Any) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError(
                "AsyncConfluenceCalendarClient musi być używany jako context manager: "
                "'async with AsyncConfluenceCalendarClient() as client: ...'"
            )
        return self._client

    # ------------------------------------------------------------------
    # Kalendarze
    # ------------------------------------------------------------------

    async def get_calendars(self) -> list[dict[str, Any]]:
        """Zwraca listę parent-kalendarzy obserwowanych przez użytkownika."""
        url = f"{self._api}/subcalendars.json"
        response = await self._http().get(url, headers=self._headers())
        _raise_for_status(response)
        payload = response.json().get("payload", [])
        return [item["subCalendar"] for item in payload if "subCalendar" in item]

    # ------------------------------------------------------------------
    # Odczyt wydarzeń
    # ------------------------------------------------------------------

    async def get_events(
        self,
        calendar_id: str,
        start: date | datetime | str,
        end: date | datetime | str,
    ) -> list[CalendarEvent]:
        """Pobiera wydarzenia z kalendarza w podanym przedziale dat."""
        start_str = _fmt_date_api(start)
        end_str = _fmt_date_api(end)
        ids_to_query = (
            list(self._children[calendar_id])
            if calendar_id in self._children and self._children[calendar_id]
            else [calendar_id]
        )
        url = f"{self._api}/events.json"

        async def _fetch(cid: str) -> list[CalendarEvent]:
            resp = await self._http().get(
                url,
                headers=self._headers(),
                params={"subCalendarId": cid, "start": start_str, "end": end_str},
            )
            _raise_for_status(resp)
            return [CalendarEvent(e) for e in resp.json().get("events", [])]

        batches = await asyncio.gather(*[_fetch(cid) for cid in ids_to_query])
        return [event for batch in batches for event in batch]

    async def get_today_events(self, calendar_id: str) -> list[CalendarEvent]:
        """Zwraca wydarzenia z dnia dzisiejszego."""
        today = date.today()
        return await self.get_events(calendar_id, start=today, end=today)

    async def get_upcoming_event(self, calendar_id: str) -> CalendarEvent | None:
        """Zwraca najbliższe nadchodzące wydarzenie (w ciągu 30 dni) lub None."""
        from datetime import timedelta
        today = date.today()
        events = await self.get_events(calendar_id, start=today, end=today + timedelta(days=30))
        if not events:
            return None
        return sorted(events, key=lambda e: e.start)[0]

    # ------------------------------------------------------------------
    # Tworzenie wydarzeń
    # ------------------------------------------------------------------

    async def create_event(
        self,
        calendar_id: str,
        title: str,
        start_date: date | datetime | str,
        end_date: date | datetime | str,
        *,
        start_time: str | None = None,
        end_time: str | None = None,
        description: str = "",
        event_type: str = "custom",
    ) -> CalendarEvent:
        """Tworzy nowe wydarzenie w kalendarzu Confluence."""
        url = f"{self._api}/events.json"
        payload: dict[str, str] = {
            "subCalendarId": calendar_id,
            "eventType": event_type,
            "what": title,
            "description": description,
            "startDate": _fmt_date_form(start_date),
            "endDate": _fmt_date_form(end_date),
        }
        for key, val in [("startTime", _fmt_time_form(start_time)), ("endTime", _fmt_time_form(end_time))]:
            if val is not None:
                payload[key] = val

        response = await self._http().put(url, headers=self._headers(), data=payload)
        _raise_for_status(response)
        resp_json = response.json()
        _check_success(resp_json)

        event_raw = resp_json.get("event", {})
        child_id = resp_json.get("subCalendar", {}).get("subCalendar", {}).get("id", "")
        if child_id:
            self._children.setdefault(calendar_id, set()).add(child_id)
        return CalendarEvent(event_raw, sub_calendar_id=child_id)

    # ------------------------------------------------------------------
    # Aktualizacja wydarzeń
    # ------------------------------------------------------------------

    async def update_event(
        self,
        calendar_id: str,
        event_uid: str,
        start_date: date | datetime | str,
        end_date: date | datetime | str,
        *,
        title: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        description: str | None = None,
        event_type: str = "custom",
    ) -> CalendarEvent:
        """Aktualizuje istniejące wydarzenie. start_date i end_date są wymagane."""
        url = f"{self._api}/events.json"
        payload: dict[str, str] = {
            "subCalendarId": calendar_id,
            "uid": event_uid,
            "eventType": event_type,
            "startDate": _fmt_date_form(start_date),
            "endDate": _fmt_date_form(end_date),
        }
        if title is not None:
            payload["what"] = title
        if description is not None:
            payload["description"] = description
        for key, val in [("startTime", _fmt_time_form(start_time)), ("endTime", _fmt_time_form(end_time))]:
            if val is not None:
                payload[key] = val

        response = await self._http().put(url, headers=self._headers(), data=payload)
        _raise_for_status(response)
        resp_json = response.json()
        _check_success(resp_json)
        return CalendarEvent(resp_json.get("event", {}))

    # ------------------------------------------------------------------
    # Usuwanie wydarzeń
    # ------------------------------------------------------------------

    async def delete_event(self, event: CalendarEvent) -> None:
        """Usuwa wydarzenie z kalendarza."""
        url = f"{self._api}/events.json"
        payload = {"subCalendarId": event.sub_calendar_id, "uid": event.event_uid}
        response = await self._http().request("DELETE", url, headers=self._headers(), data=payload)
        _raise_for_status(response)
        _check_success(response.json())
