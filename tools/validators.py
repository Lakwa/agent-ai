"""
Modele Pydantic do walidacji danych wejściowych narzędzi agenta.

Każdy błąd walidacji trafia do agenta jako Observation — model musi
poprawić dane, nie może pominąć błędu ani zgadywać.

Wspólny stan _PENDING przechowuje ostatnio zaproponowane działanie
(propose_*) czekające na potwierdzenie użytkownikiem (confirm_pending_action).
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from pydantic import BaseModel, field_validator, model_validator

# Wspólny stan propose/confirm – współdzielony przez confluence_tools i mail_tools
_PENDING: dict[str, Any] = {}

_UUID_RE = re.compile(
    r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$',
    re.IGNORECASE,
)
_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_TIME_RE = re.compile(r'^\d{1,2}:\d{2}$')


def _check_uuid(v: str, field: str) -> str:
    v = v.strip()
    if not v:
        raise ValueError(f"{field} nie może być puste — wywołaj list_calendars aby pobrać dostępne ID")
    if not _UUID_RE.match(v):
        raise ValueError(
            f"Nieprawidłowy {field}: {v!r}. "
            "Oczekiwano UUID (np. 4bf15c07-1f48-44f0-bf95-0fa1fdb58978). "
            "Wywołaj list_calendars."
        )
    return v


def _check_date(v: str, field: str) -> str:
    # Przytnij część czasową jeśli LLM przekazał ISO datetime (np. "2026-05-09T18:00:00.000Z")
    if "T" in v:
        v = v.split("T")[0]
    if not _DATE_RE.match(v):
        raise ValueError(f"Zły format {field}: {v!r}. Wymagany: YYYY-MM-DD (np. 2026-04-10)")
    try:
        date.fromisoformat(v)
    except ValueError:
        raise ValueError(f"Nieprawidłowa data {field}: {v!r}")
    return v


def _check_time(v: str | None) -> str | None:
    if v is None or v == "":
        return None
    v = v.strip()
    # Przytnij strefę czasową i sekundy jeśli LLM przekazał ISO time (np. "9:00:00.000Z", "14:00:00Z")
    v = re.sub(r"(\d{1,2}:\d{2}):\d{2}.*", r"\1", v)
    if not _TIME_RE.match(v):
        raise ValueError(f"Zły format godziny: {v!r}. Wymagany: HH:MM (np. 14:00)")
    return v


# ---------------------------------------------------------------------------
# Confluence – odczyt
# ---------------------------------------------------------------------------


class GetEventsInput(BaseModel):
    calendar_id: str
    start_date: str
    end_date: str

    @field_validator("calendar_id")
    @classmethod
    def val_calendar_id(cls, v: str) -> str:
        return _check_uuid(v, "calendar_id")

    @field_validator("start_date")
    @classmethod
    def val_start(cls, v: str) -> str:
        return _check_date(v, "start_date")

    @field_validator("end_date")
    @classmethod
    def val_end(cls, v: str) -> str:
        return _check_date(v, "end_date")

    @model_validator(mode="after")
    def dates_order(self) -> "GetEventsInput":
        if self.start_date and self.end_date:
            if date.fromisoformat(self.start_date) > date.fromisoformat(self.end_date):
                raise ValueError(
                    f"start_date ({self.start_date}) jest późniejszy niż end_date ({self.end_date})"
                )
        return self


# ---------------------------------------------------------------------------
# Confluence – tworzenie
# ---------------------------------------------------------------------------


class CreateEventInput(BaseModel):
    calendar_id: str
    title: str
    start_date: str
    end_date: str | None = None  # domyślnie = start_date
    start_time: str | None = None
    end_time: str | None = None
    description: str = ""

    @field_validator("calendar_id")
    @classmethod
    def val_calendar_id(cls, v: str) -> str:
        return _check_uuid(v, "calendar_id")

    @field_validator("title")
    @classmethod
    def val_title(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Tytuł wydarzenia nie może być pusty")
        if len(v) > 255:
            raise ValueError("Tytuł nie może przekraczać 255 znaków")
        return v

    @field_validator("start_date")
    @classmethod
    def val_start(cls, v: str) -> str:
        return _check_date(v, "start_date")

    @field_validator("end_date", mode="before")
    @classmethod
    def val_end(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        return _check_date(v, "end_date")

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def val_time(cls, v: str | None) -> str | None:
        return _check_time(v)

    @model_validator(mode="after")
    def fill_defaults_and_check_order(self) -> "CreateEventInput":
        # end_date domyślnie = start_date
        if not self.end_date:
            self.end_date = self.start_date
        # end_time domyślnie = start_time + 1h
        if self.start_time and not self.end_time:
            try:
                h, m = map(int, self.start_time.split(":"))
                h = (h + 1) % 24
                self.end_time = f"{h:02d}:{m:02d}"
            except Exception:
                self.end_time = self.start_time
        if date.fromisoformat(self.start_date) > date.fromisoformat(self.end_date):
            raise ValueError(
                f"start_date ({self.start_date}) jest późniejszy niż end_date ({self.end_date})"
            )
        return self


# ---------------------------------------------------------------------------
# Confluence – aktualizacja
# ---------------------------------------------------------------------------


class UpdateEventInput(BaseModel):
    calendar_id: str
    event_uid: str
    start_date: str
    end_date: str
    title: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    description: str | None = None

    @field_validator("calendar_id")
    @classmethod
    def val_calendar_id(cls, v: str) -> str:
        return _check_uuid(v, "calendar_id")

    @field_validator("event_uid")
    @classmethod
    def val_uid(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError(
                "event_uid nie może być pusty — wywołaj get_events aby uzyskać prawdziwy UID"
            )
        return v

    @field_validator("start_date")
    @classmethod
    def val_start(cls, v: str) -> str:
        return _check_date(v, "start_date")

    @field_validator("end_date")
    @classmethod
    def val_end(cls, v: str) -> str:
        return _check_date(v, "end_date")

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def val_time(cls, v: str | None) -> str | None:
        return _check_time(v)

    @field_validator("title", mode="before")
    @classmethod
    def val_title(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        v = v.strip()
        if len(v) > 255:
            raise ValueError("Tytuł nie może przekraczać 255 znaków")
        return v


# ---------------------------------------------------------------------------
# Confluence – usuwanie
# ---------------------------------------------------------------------------


class DeleteEventInput(BaseModel):
    event_uid: str
    sub_calendar_id: str

    @field_validator("event_uid", "sub_calendar_id")
    @classmethod
    def not_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError(
                "Pole nie może być puste — wywołaj get_events aby pobrać event_uid i sub_calendar_id"
            )
        return v
