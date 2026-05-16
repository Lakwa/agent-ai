"""
Testy automatyczne kluczowej logiki agenta.

Pokryte obszary:
  1. _find_json         – wyciąganie JSON z surowego tekstu modelu
  2. _parse_response    – parsowanie odpowiedzi w formacie ReAct / tool_call
  3. _strip_think / _extract_final_answer – czyszczenie bloków <think>
  4. _check_date / _check_time – walidatory formatu dat i godzin
  5. CreateEventInput   – model Pydantic dla tworzenia wydarzeń
  6. GetEventsInput     – model Pydantic dla pobierania wydarzeń (kolejność dat)

Żaden test nie dotyka API LLM (Ollama) ani zewnętrznych serwisów.
"""

import pytest
from pydantic import ValidationError

# Importujemy testowane funkcje wprost (bez uruchamiania agenta)
from projekt.agent import _find_json, _parse_response, _strip_think, _extract_final_answer
from projekt.tools.validators import (
    _check_date,
    _check_time,
    CreateEventInput,
    GetEventsInput,
)

VALID_UUID = "4bf15c07-1f48-44f0-bf95-0fa1fdb58978"


# ─────────────────────────────────────────────────────────────────────────────
# 1. _find_json
# ─────────────────────────────────────────────────────────────────────────────

class TestFindJson:
    def test_simple_object(self):
        assert _find_json('{"key": "value"}') == {"key": "value"}

    def test_nested_object(self):
        result = _find_json('prefix {"a": {"b": 1}} suffix')
        assert result == {"a": {"b": 1}}

    def test_no_json_returns_empty(self):
        assert _find_json("brak jakiegokolwiek JSON tutaj") == {}

    def test_broken_json_returns_empty(self):
        assert _find_json('{"key": missing_quote}') == {}

    def test_first_json_wins(self):
        result = _find_json('{"first": 1} {"second": 2}')
        assert result == {"first": 1}

    def test_json_inside_tool_call_tags(self):
        text = '<tool_call> {"name": "list_calendars", "arguments": {}} </tool_call>'
        result = _find_json('{"name": "list_calendars", "arguments": {}}')
        assert result["name"] == "list_calendars"


# ─────────────────────────────────────────────────────────────────────────────
# 2. _parse_response
# ─────────────────────────────────────────────────────────────────────────────

class TestParseResponse:
    def test_tool_call_format(self):
        text = '<tool_call> {"name": "list_calendars", "arguments": {}} </tool_call>'
        thought, tool, args = _parse_response(text)
        assert tool == "list_calendars"
        assert args == {}

    def test_action_action_input_format(self):
        text = (
            "Thought: muszę pobrać kalendarze\n"
            "Action: list_calendars\n"
            'Action Input: {}\n'
        )
        thought, tool, args = _parse_response(text)
        assert tool == "list_calendars"
        assert "muszę pobrać kalendarze" in thought

    def test_action_with_json_args(self):
        text = (
            "Thought: szukam wydarzeń\n"
            "Action: get_events_on_date\n"
            'Action Input: {"date": "2026-05-20"}\n'
        )
        _, tool, args = _parse_response(text)
        assert tool == "get_events_on_date"
        assert args.get("date") == "2026-05-20"

    def test_final_answer_returns_none_tool(self):
        text = "Thought: mam odpowiedź\nFinal Answer: Masz wolne jutro."
        _, tool, _ = _parse_response(text)
        assert tool is None

    def test_no_action_returns_none_tool(self):
        _, tool, _ = _parse_response("Zwykły tekst bez żadnej akcji.")
        assert tool is None

    def test_json_code_block_format(self):
        text = '```json\n{"name": "get_unread_mails", "arguments": {}}\n```'
        _, tool, _ = _parse_response(text)
        assert tool == "get_unread_mails"


# ─────────────────────────────────────────────────────────────────────────────
# 3. _strip_think / _extract_final_answer
# ─────────────────────────────────────────────────────────────────────────────

class TestStripThink:
    def test_removes_closed_think_block(self):
        text = "<think>wewnętrzne rozważania</think>Odpowiedź końcowa"
        assert _strip_think(text) == "Odpowiedź końcowa"

    def test_removes_unclosed_think_block(self):
        text = "Trochę tekstu <think>niedokończone rozważania"
        assert _strip_think(text) == "Trochę tekstu"

    def test_no_think_block_unchanged(self):
        text = "Zwykły tekst bez tagów think."
        assert _strip_think(text) == text

    def test_extract_final_answer(self):
        text = "Thought: nieważne\nFinal Answer: Twoje wydarzenie zostało dodane."
        result = _extract_final_answer(text)
        assert result == "Twoje wydarzenie zostało dodane."

    def test_extract_final_answer_strips_think(self):
        text = "<think>ukryte</think>Final Answer: Gotowe."
        assert _extract_final_answer(text) == "Gotowe."


# ─────────────────────────────────────────────────────────────────────────────
# 4. Walidatory dat i godzin
# ─────────────────────────────────────────────────────────────────────────────

class TestCheckDate:
    def test_valid_date(self):
        assert _check_date("2026-05-20", "start_date") == "2026-05-20"

    def test_strips_iso_datetime(self):
        # LLM czasem przekazuje pełny datetime – powinna zostać tylko data
        assert _check_date("2026-05-20T18:00:00.000Z", "start_date") == "2026-05-20"

    def test_invalid_format_raises(self):
        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            _check_date("20-05-2026", "start_date")

    def test_nonexistent_date_raises(self):
        with pytest.raises(ValueError):
            _check_date("2026-02-30", "start_date")


class TestCheckTime:
    def test_valid_time(self):
        assert _check_time("14:30") == "14:30"

    def test_none_returns_none(self):
        assert _check_time(None) is None

    def test_empty_string_returns_none(self):
        assert _check_time("") is None

    def test_strips_seconds_and_timezone(self):
        assert _check_time("9:00:00.000Z") == "9:00"

    def test_invalid_format_raises(self):
        # "930" has no colon – fails the ^\d{1,2}:\d{2}$ pattern
        with pytest.raises(ValueError, match="HH:MM"):
            _check_time("930")


# ─────────────────────────────────────────────────────────────────────────────
# 5. CreateEventInput – model Pydantic
# ─────────────────────────────────────────────────────────────────────────────

class TestCreateEventInput:
    def test_valid_minimal(self):
        ev = CreateEventInput(
            calendar_id=VALID_UUID,
            title="Spotkanie z klientem",
            start_date="2026-06-01",
        )
        assert ev.end_date == "2026-06-01"   # domyślnie = start_date

    def test_end_time_defaults_to_plus_one_hour(self):
        ev = CreateEventInput(
            calendar_id=VALID_UUID,
            title="Test",
            start_date="2026-06-01",
            start_time="10:00",
        )
        assert ev.end_time == "11:00"

    def test_empty_title_raises(self):
        with pytest.raises(ValidationError, match="Tytuł"):
            CreateEventInput(calendar_id=VALID_UUID, title="  ", start_date="2026-06-01")

    def test_title_too_long_raises(self):
        with pytest.raises(ValidationError, match="255"):
            CreateEventInput(
                calendar_id=VALID_UUID,
                title="x" * 256,
                start_date="2026-06-01",
            )

    def test_start_after_end_raises(self):
        with pytest.raises(ValidationError, match="start_date"):
            CreateEventInput(
                calendar_id=VALID_UUID,
                title="Test",
                start_date="2026-06-10",
                end_date="2026-06-01",
            )

    def test_invalid_calendar_uuid_raises(self):
        with pytest.raises(ValidationError, match="UUID"):
            CreateEventInput(
                calendar_id="nie-uuid",
                title="Test",
                start_date="2026-06-01",
            )

    def test_iso_datetime_in_start_date_accepted(self):
        ev = CreateEventInput(
            calendar_id=VALID_UUID,
            title="Webinar",
            start_date="2026-06-01T10:00:00.000Z",
        )
        assert ev.start_date == "2026-06-01"


# ─────────────────────────────────────────────────────────────────────────────
# 6. GetEventsInput – kolejność dat
# ─────────────────────────────────────────────────────────────────────────────

class TestGetEventsInput:
    def test_valid(self):
        g = GetEventsInput(
            calendar_id=VALID_UUID,
            start_date="2026-06-01",
            end_date="2026-06-30",
        )
        assert g.start_date == "2026-06-01"

    def test_same_start_end_ok(self):
        g = GetEventsInput(
            calendar_id=VALID_UUID,
            start_date="2026-06-15",
            end_date="2026-06-15",
        )
        assert g.end_date == "2026-06-15"

    def test_start_after_end_raises(self):
        with pytest.raises(ValidationError, match="start_date"):
            GetEventsInput(
                calendar_id=VALID_UUID,
                start_date="2026-06-30",
                end_date="2026-06-01",
            )

    def test_invalid_calendar_id_raises(self):
        with pytest.raises(ValidationError, match="UUID"):
            GetEventsInput(
                calendar_id="short",
                start_date="2026-06-01",
                end_date="2026-06-30",
            )
