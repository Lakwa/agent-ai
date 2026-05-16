"""
Integracja z pocztą e-mail przez IMAP.

Obsługuje konto na Onet Poczta (imap.poczta.onet.pl) lub dowolnym
serwerze IMAP4rev1 z SSL.

Domyślnie czyta z folderu 'Events', do którego reguły pocztowe
przekierowują interesujące wiadomości agenta.

Przykład użycia:
    client = EmailClient()
    msgs = client.get_unread_events()
    for msg in msgs:
        print(msg.subject, msg.sender, msg.body_text)
        client.mark_as_read(msg.uid)
"""

import asyncio
import imaplib
import os
import re

import aioimaplib
from datetime import datetime
from email import message_from_bytes as _message_from_bytes
from email.header import decode_header as _decode_header
from email.message import Message as _EmailMessage
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any

from dotenv import load_dotenv

load_dotenv()

_DEFAULT_HOST = "imap.poczta.onet.pl"
_DEFAULT_PORT = 993
_DEFAULT_FOLDER = "Events"


# ---------------------------------------------------------------------------
# Wyjątki
# ---------------------------------------------------------------------------


class EmailConfigError(Exception):
    def __init__(self, missing_vars: list[str]) -> None:
        self.missing_vars = missing_vars
        super().__init__(
            f"Brakujące zmienne środowiskowe: {', '.join(missing_vars)}. "
            "Uzupełnij plik .env."
        )


class EmailConnectionError(Exception):
    pass


# ---------------------------------------------------------------------------
# Pomocnicze funkcje
# ---------------------------------------------------------------------------


def _decode_str(value: str | None) -> str:
    """Dekoduje zakodowany nagłówek emaila (np. =?UTF-8?Q?...?=) do str."""
    if not value:
        return ""
    parts = _decode_header(value)
    result: list[str] = []
    for part, charset in parts:
        if isinstance(part, bytes):
            try:
                result.append(part.decode(charset or "utf-8", errors="replace"))
            except LookupError:
                result.append(part.decode("latin-1", errors="replace"))
        else:
            result.append(part)
    return "".join(result)


def _extract_body(msg: _EmailMessage) -> tuple[str, str]:
    """
    Ekstrahuje treść wiadomości z obiektu email.Message.
    Zwraca krotkę (text_plain, text_html).
    """
    text_body = ""
    html_body = ""

    if msg.is_multipart():
        for part in msg.walk():
            ct = part.get_content_type()
            cd = str(part.get("Content-Disposition", ""))
            if "attachment" in cd:
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                decoded = payload.decode(charset, errors="replace")
            except LookupError:
                decoded = payload.decode("latin-1", errors="replace")
            if ct == "text/plain" and not text_body:
                text_body = decoded
            elif ct == "text/html" and not html_body:
                html_body = decoded
    else:
        ct = msg.get_content_type()
        payload = msg.get_payload(decode=True)
        charset = msg.get_content_charset() or "utf-8"
        if payload:
            try:
                decoded = payload.decode(charset, errors="replace")
            except LookupError:
                decoded = payload.decode("latin-1", errors="replace")
        else:
            decoded = str(msg.get_payload() or "")
        if ct == "text/html":
            html_body = decoded
        else:
            text_body = decoded

    return text_body, html_body


# ---------------------------------------------------------------------------
# Model danych
# ---------------------------------------------------------------------------


class EmailMessage:
    """
    Reprezentacja wiadomości e-mail pobranej przez IMAP.

    Atrybuty:
        uid          : IMAP UID wiadomości (unikalny w obrębie folderu)
        message_id   : nagłówek Message-ID
        subject      : temat
        sender       : pełny nadawca "Imię <email@x.pl>"
        sender_email : sam adres e-mail nadawcy
        recipients   : lista adresów z pól To i Cc
        date         : datetime wysłania (lub None)
        body_text    : treść plain-text
        body_html    : treść HTML
        body         : treść preferowana (plain-text, fallback html)
    """

    def __init__(self, uid: str, raw: _EmailMessage) -> None:
        self._uid = uid
        self._raw = raw
        self._text, self._html = _extract_body(raw)

    @property
    def uid(self) -> str:
        return self._uid

    @property
    def message_id(self) -> str:
        return self._raw.get("Message-ID", "").strip()

    @property
    def subject(self) -> str:
        return _decode_str(self._raw.get("Subject"))

    @property
    def sender(self) -> str:
        return _decode_str(self._raw.get("From", ""))

    @property
    def sender_email(self) -> str:
        _, addr = parseaddr(self._raw.get("From", ""))
        return addr

    @property
    def recipients(self) -> list[str]:
        addrs: list[str] = []
        for header in ("To", "Cc"):
            val = self._raw.get(header, "")
            if val:
                addrs.extend(a.strip() for a in val.split(",") if a.strip())
        return addrs

    @property
    def date(self) -> datetime | None:
        val = self._raw.get("Date")
        if not val:
            return None
        try:
            return parsedate_to_datetime(val)
        except Exception:
            return None

    @property
    def body_text(self) -> str:
        return self._text

    @property
    def body_html(self) -> str:
        return self._html

    @property
    def body(self) -> str:
        """Preferuje plain text; fallback na HTML."""
        return self._text or self._html

    def to_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "message_id": self.message_id,
            "subject": self.subject,
            "sender": self.sender,
            "sender_email": self.sender_email,
            "recipients": self.recipients,
            "date": self.date.isoformat() if self.date else None,
            "body_text": self.body_text[:1000],
        }

    def __repr__(self) -> str:
        date_str = self.date.strftime("%Y-%m-%d %H:%M") if self.date else "???"
        return (
            f"EmailMessage(uid={self.uid!r}, date={date_str!r}, "
            f"subject={self.subject!r}, from={self.sender_email!r})"
        )


# ---------------------------------------------------------------------------
# Klient synchroniczny
# ---------------------------------------------------------------------------


class EmailClient:
    """
    Synchroniczny klient IMAP do obsługi poczty.

    Domyślnie łączy się z Onet (imap.poczta.onet.pl:993/SSL).
    Każda metoda publiczna otwiera i zamyka własne połączenie,
    co upraszcza zarządzanie stanem.

    Przykład::

        client = EmailClient()
        unread = client.get_unread_events()
        for msg in unread:
            print(msg.subject)
            client.mark_as_read(msg.uid)

        # Lista folderów (diagnostyka):
        print(client.list_folders())
    """

    def __init__(
        self,
        host: str | None = None,
        port: int | None = None,
        address: str | None = None,
        password: str | None = None,
        events_folder: str | None = None,
    ) -> None:
        self._host = host or os.environ.get("EMAIL_HOST", _DEFAULT_HOST)
        self._port = int(port or os.environ.get("EMAIL_PORT", str(_DEFAULT_PORT)))
        self._address = address or os.environ.get("EMAIL_ADDRESS", "")
        self._password = password or os.environ.get("EMAIL_PASSWORD", "")
        self._folder = events_folder or os.environ.get("EMAIL_EVENTS_FOLDER", _DEFAULT_FOLDER)

        missing = [
            name
            for name, val in [
                ("EMAIL_ADDRESS", self._address),
                ("EMAIL_PASSWORD", self._password),
            ]
            if not val
        ]
        if missing:
            raise EmailConfigError(missing)

    # ------------------------------------------------------------------
    # Wewnętrzne
    # ------------------------------------------------------------------

    def _connect(self) -> imaplib.IMAP4_SSL:
        try:
            conn = imaplib.IMAP4_SSL(self._host, self._port)
            conn.login(self._address, self._password)
            return conn
        except imaplib.IMAP4.error as exc:
            raise EmailConnectionError(
                f"Błąd logowania do IMAP {self._host}:{self._port}: {exc}"
            ) from exc
        except OSError as exc:
            raise EmailConnectionError(
                f"Nie można połączyć się z {self._host}:{self._port}: {exc}"
            ) from exc

    def _select_folder(self, conn: imaplib.IMAP4_SSL) -> None:
        status, data = conn.select(self._folder)
        if status != "OK":
            raise EmailConnectionError(
                f"Nie można otworzyć folderu '{self._folder}'. "
                f"Sprawdź nazwę – dostępne foldery: {self.list_folders()}"
            )

    def _fetch_by_uids(
        self, conn: imaplib.IMAP4_SSL, uids: list[bytes]
    ) -> list[EmailMessage]:
        messages: list[EmailMessage] = []
        for uid_bytes in uids:
            uid_str = uid_bytes.decode()
            typ, data = conn.uid("FETCH", uid_str, "(RFC822)")
            if typ != "OK" or not data or data[0] is None:
                continue
            raw_bytes: bytes = data[0][1]  # type: ignore[index]
            msg = _message_from_bytes(raw_bytes)
            messages.append(EmailMessage(uid=uid_str, raw=msg))
        return messages

    # ------------------------------------------------------------------
    # API publiczne
    # ------------------------------------------------------------------

    def get_unread_events(self) -> list[EmailMessage]:
        """
        Pobiera nieprzeczytane wiadomości z folderu Events.
        Zwraca listę posortowaną od najstarszych (IMAP natural order).
        """
        conn = self._connect()
        try:
            self._select_folder(conn)
            typ, data = conn.uid("SEARCH", "UNSEEN")
            if typ != "OK":
                return []
            uids = [u for u in data[0].split() if u]
            return self._fetch_by_uids(conn, uids)
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    def get_events(self, limit: int = 20) -> list[EmailMessage]:
        """
        Pobiera ostatnie ``limit`` wiadomości z folderu Events
        (od najnowszych do najstarszych).
        """
        conn = self._connect()
        try:
            self._select_folder(conn)
            typ, data = conn.uid("SEARCH", "ALL")
            if typ != "OK":
                return []
            all_uids = [u for u in data[0].split() if u]
            # IMAP zwraca UID w kolejności chronologicznej – bierzemy ostatnie
            uids_to_fetch = all_uids[-limit:] if len(all_uids) > limit else all_uids
            messages = self._fetch_by_uids(conn, uids_to_fetch)
            messages.reverse()  # najnowsze pierwsze
            return messages
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    def get_email(self, uid: str) -> EmailMessage | None:
        """Pobiera konkretną wiadomość po jej UID."""
        conn = self._connect()
        try:
            self._select_folder(conn)
            results = self._fetch_by_uids(conn, [uid.encode()])
            return results[0] if results else None
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    def mark_as_read(self, uid: str) -> None:
        """Oznacza wiadomość jako przeczytaną (dodaje flagę \\Seen)."""
        conn = self._connect()
        try:
            self._select_folder(conn)
            conn.uid("STORE", uid, "+FLAGS", "\\Seen")
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    def mark_as_unread(self, uid: str) -> None:
        """Oznacza wiadomość jako nieprzeczytaną (usuwa flagę \\Seen)."""
        conn = self._connect()
        try:
            self._select_folder(conn)
            conn.uid("STORE", uid, "-FLAGS", "\\Seen")
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    def list_folders(self) -> list[str]:
        """
        Zwraca listę folderów na skrzynce.
        Przydatne do diagnostyki – pozwala sprawdzić dokładną nazwę folderu Events.
        """
        conn = self._connect()
        try:
            typ, data = conn.list()
            folders: list[str] = []
            for item in data:
                if not isinstance(item, bytes):
                    continue
                # Format odpowiedzi IMAP: (\Flags) "/" "Folder Name"
                # lub: (\Flags) "/" FolderName
                decoded = item.decode("utf-8", errors="replace")
                # Nazwa folderu jest po ostatnim separatorze
                parts = decoded.rsplit(" ", 1)
                if parts:
                    name = parts[-1].strip().strip('"')
                    folders.append(name)
            return folders
        finally:
            try:
                conn.logout()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Klient asynchroniczny
# ---------------------------------------------------------------------------


class AsyncEmailClient:
    """
    Natywny asynchroniczny klient IMAP oparty na aioimaplib (bez asyncio.to_thread).
    Każda metoda publiczna nawiązuje własne połączenie SSL i zamyka je po zakończeniu.

    Przykład::

        client = AsyncEmailClient()
        unread = await client.get_unread_events()
        for msg in unread:
            print(msg.subject)
            await client.mark_as_read(msg.uid)
    """

    def __init__(
        self,
        host: str | None = None,
        port: int | None = None,
        address: str | None = None,
        password: str | None = None,
        events_folder: str | None = None,
    ) -> None:
        self._host = host or os.environ.get("EMAIL_HOST", _DEFAULT_HOST)
        self._port = int(port or os.environ.get("EMAIL_PORT", str(_DEFAULT_PORT)))
        self._address = address or os.environ.get("EMAIL_ADDRESS", "")
        self._password = password or os.environ.get("EMAIL_PASSWORD", "")
        self._folder = events_folder or os.environ.get("EMAIL_EVENTS_FOLDER", _DEFAULT_FOLDER)
        missing = [
            name
            for name, val in [
                ("EMAIL_ADDRESS", self._address),
                ("EMAIL_PASSWORD", self._password),
            ]
            if not val
        ]
        if missing:
            raise EmailConfigError(missing)

    async def _connect(self) -> aioimaplib.IMAP4_SSL:
        try:
            conn = aioimaplib.IMAP4_SSL(self._host, self._port)
            await conn.wait_hello_from_server()
            status, _ = await conn.login(self._address, self._password)
            if status != "OK":
                raise EmailConnectionError(
                    f"Błąd logowania do IMAP {self._host}:{self._port}"
                )
            return conn
        except EmailConnectionError:
            raise
        except Exception as exc:
            raise EmailConnectionError(
                f"Nie można połączyć się z {self._host}:{self._port}: {exc}"
            ) from exc

    async def _select_folder(self, conn: aioimaplib.IMAP4_SSL) -> None:
        status, _ = await conn.select(self._folder)
        if status != "OK":
            raise EmailConnectionError(
                f"Nie można otworzyć folderu '{self._folder}'. "
                "Sprawdź nazwę – użyj list_folders() aby zobaczyć dostępne."
            )

    async def _fetch_by_seqs(
        self, conn: aioimaplib.IMAP4_SSL, seqs: list[bytes]
    ) -> list[EmailMessage]:
        """
        Pobiera wiadomości po numerach sekwencji IMAP.
        Używa BODY.PEEK[] zamiast RFC822 — nie ustawia automatycznie flagi \\Seen.
        Odpowiedź aioimaplib ma format:
          data[i]   = bytes  b'N FETCH (UID X BODY[] {size}'
          data[i+1] = bytearray  <surowe bajty wiadomości>
          data[i+2] = bytes  b')'
        """
        if not seqs:
            return []
        seq_set = b",".join(seqs).decode()
        typ, data = await conn.fetch(seq_set, "(UID BODY.PEEK[])")
        if typ != "OK":
            return []
        messages: list[EmailMessage] = []
        i = 0
        while i < len(data):
            item = data[i]
            if isinstance(item, bytes):
                # Serwer może wstawić FLAGS między UID a BODY, szukamy UID i BODY oddzielnie
                uid_m = re.search(rb"\bUID (\d+)\b", item)
                has_body = b"BODY" in item or b"RFC822" in item
                if uid_m and has_body and i + 1 < len(data):
                    uid_str = uid_m.group(1).decode()
                    raw_bytes = bytes(data[i + 1])  # bytearray -> bytes
                    msg = _message_from_bytes(raw_bytes)
                    messages.append(EmailMessage(uid=uid_str, raw=msg))
                    i += 3  # pomiń: nagłówek, treść, zamknięcie ')'
                    continue
            i += 1
        return messages

    async def get_unread_events(self) -> list[EmailMessage]:
        """Pobiera nieprzeczytane wiadomości z folderu Events."""
        conn = await self._connect()
        try:
            await self._select_folder(conn)
            typ, data = await conn.search(None, "UNSEEN")
            if typ != "OK":
                return []
            seqs = [u for item in data for u in item.split() if re.match(rb"^\d+$", u)]
            return await self._fetch_by_seqs(conn, seqs)
        finally:
            try:
                await conn.logout()
            except Exception:
                pass

    async def get_events(self, limit: int = 20) -> list[EmailMessage]:
        """Pobiera ostatnie ``limit`` wiadomości z folderu Events (od najnowszych)."""
        conn = await self._connect()
        try:
            await self._select_folder(conn)
            typ, data = await conn.search(None, "ALL")
            if typ != "OK":
                return []
            all_seqs = [u for item in data for u in item.split() if re.match(rb"^\d+$", u)]
            seqs_to_fetch = all_seqs[-limit:] if len(all_seqs) > limit else all_seqs
            messages = await self._fetch_by_seqs(conn, seqs_to_fetch)
            messages.reverse()
            return messages
        finally:
            try:
                await conn.logout()
            except Exception:
                pass

    async def get_email(self, uid: str) -> EmailMessage | None:
        """Pobiera konkretną wiadomość po jej UID."""
        conn = await self._connect()
        try:
            await self._select_folder(conn)
            # UID FETCH z BODY.PEEK[] nie ustawia flagi \Seen
            typ, data = await conn.uid("fetch", uid, "(BODY.PEEK[])")
            if typ != "OK" or len(data) < 2:
                return None
            raw_bytes = bytes(data[1])
            msg = _message_from_bytes(raw_bytes)
            return EmailMessage(uid=uid, raw=msg)
        finally:
            try:
                await conn.logout()
            except Exception:
                pass

    async def mark_as_read(self, uid: str) -> None:
        """Oznacza wiadomość jako przeczytaną (dodaje flagę \\Seen)."""
        conn = await self._connect()
        try:
            await self._select_folder(conn)
            await conn.uid("store", uid, "+FLAGS", "(\\Seen)")
        finally:
            try:
                await conn.logout()
            except Exception:
                pass

    async def mark_as_unread(self, uid: str) -> None:
        """Oznacza wiadomość jako nieprzeczytaną (usuwa flagę \\Seen)."""
        conn = await self._connect()
        try:
            await self._select_folder(conn)
            await conn.uid("store", uid, "-FLAGS", "(\\Seen)")
        finally:
            try:
                await conn.logout()
            except Exception:
                pass

    async def list_folders(self) -> list[str]:
        """Zwraca listę folderów na skrzynce."""
        conn = await self._connect()
        try:
            typ, data = await conn.list('""', '"*"')
            folders: list[str] = []
            for item in data:
                if not isinstance(item, bytes):
                    continue
                # Pomijaj linie statusu (nie zaczynają się od '(')
                if not item.startswith(b"("):
                    continue
                decoded = item.decode("utf-8", errors="replace")
                # Format IMAP: (\Flags) "/" FolderName
                parts = decoded.rsplit(" ", 1)
                if parts:
                    name = parts[-1].strip().strip('"')
                    folders.append(name)
            return folders
        finally:
            try:
                await conn.logout()
            except Exception:
                pass
