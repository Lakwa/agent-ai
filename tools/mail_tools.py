"""
Narzędzia LangChain do obsługi poczty IMAP (folder Event).

Operacje wyłącznie odczytujące – brak modyfikacji kalendarzy przez mail tools.
Walidacja wejść przez Pydantic; każdy błąd zwracany jako Observation.
"""

from __future__ import annotations

from langchain_core.tools import tool

from ..integrations.mail import EmailClient

# Leniwa inicjalizacja klienta – raz na proces
_client: EmailClient | None = None


def _get_client() -> EmailClient:
    global _client
    if _client is None:
        _client = EmailClient()
    return _client


# ─── Narzędzia ───────────────────────────────────────────────────────────────


@tool
def get_unread_mails() -> str:
    """
    Pobiera i wyświetla nieprzeczytane wiadomości z folderu Event na skrzynce.

    Zwraca listę z polem uid, nadawcą, tematem i początkiem treści.
    UID jest wymagany do wywołania read_mail lub mark_mail_as_read.
    """
    try:
        msgs = _get_client().get_unread_events()
    except Exception as exc:
        return f"Błąd pobierania poczty: {exc}"

    if not msgs:
        return "Brak nieprzeczytanych wiadomości w folderze Event."

    lines = [f"Nieprzeczytane wiadomości ({len(msgs)}):"]
    for m in msgs:
        date_str = m.date.strftime("%Y-%m-%d %H:%M") if m.date else "???"
        preview = m.body[:120].replace("\n", " ").strip()
        lines.append(
            f"  • uid={m.uid!r}\n"
            f"    od:      {m.sender}\n"
            f"    temat:   {m.subject}\n"
            f"    data:    {date_str}\n"
            f"    treść:   {preview}…"
        )
    return "\n".join(lines)


@tool
def get_recent_mails(limit: int = 10) -> str:
    """
    Pobiera ostatnie wiadomości z folderu Event (przeczytane i nie).

    Args:
        limit: Liczba wiadomości do pobrania (domyślnie 10, max 50).

    Zwraca listę z uid, nadawcą, tematem i datą.
    """
    limit = max(1, min(limit, 50))
    try:
        msgs = _get_client().get_events(limit=limit)
    except Exception as exc:
        return f"Błąd pobierania poczty: {exc}"

    if not msgs:
        return "Folder Event jest pusty."

    lines = [f"Ostatnie wiadomości ({len(msgs)}):"]
    for m in msgs:
        date_str = m.date.strftime("%Y-%m-%d %H:%M") if m.date else "???"
        lines.append(
            f"  • uid={m.uid!r}  [{date_str}]  "
            f"od: {m.sender_email}  temat: {m.subject!r}"
        )
    return "\n".join(lines)


@tool
def read_mail(uid: str) -> str:
    """
    Pobiera pełną treść konkretnej wiadomości po jej UID.

    Args:
        uid: UID wiadomości z get_unread_mails lub get_recent_mails.
             Nigdy nie zgaduj UID – zawsze pobierz go z listy.

    Automatycznie oznacza wiadomość jako przeczytaną.
    """
    uid = uid.strip()
    if not uid:
        return "BŁĄD: uid nie może być pusty. Pobierz UID przez get_unread_mails lub get_recent_mails."

    try:
        msg = _get_client().get_email(uid)
    except Exception as exc:
        return f"Błąd pobierania wiadomości uid={uid!r}: {exc}"

    if msg is None:
        return f"Wiadomość uid={uid!r} nie istnieje lub nie jest dostępna."

    date_str = msg.date.strftime("%Y-%m-%d %H:%M") if msg.date else "???"
    body = msg.body[:2000]
    if len(msg.body) > 2000:
        body += "\n[... treść skrócona do 2000 znaków ...]"

    # Oznacz jako przeczytaną
    try:
        _get_client().mark_as_read(uid)
    except Exception:
        pass  # nie przerywaj odczytu z powodu błędu flagowania

    return (
        f"Wiadomość uid={uid!r}:\n"
        f"  Od:     {msg.sender}\n"
        f"  Temat:  {msg.subject}\n"
        f"  Data:   {date_str}\n"
        f"  Do:     {', '.join(msg.recipients)}\n"
        f"\n{body}"
    )


@tool
def mark_mail_as_read(uid: str) -> str:
    """
    Oznacza wiadomość jako przeczytaną (dodaje flagę \\Seen).

    Args:
        uid: UID wiadomości. Pobierz go z get_unread_mails.
    """
    uid = uid.strip()
    if not uid:
        return "BŁĄD: uid nie może być pusty."

    try:
        _get_client().mark_as_read(uid)
        return f"Wiadomość uid={uid!r} oznaczona jako przeczytana."
    except Exception as exc:
        return f"Błąd oznaczania wiadomości: {exc}"


# Eksportowana lista narzędzi do build_agent()
MAIL_TOOLS = [
    get_unread_mails,
    get_recent_mails,
    read_mail,
    mark_mail_as_read,
]
