"""
mail_watcher.py – nasłuchuje na nowe wiadomości w folderze IMAP.

Tryb IDLE  : serwer wysyła push w tej samej chwili gdy nowy mail wpada.
Tryb polling: fallback co POLL_INTERVAL sekund gdy serwer nie obsługuje IDLE.

Użycie:
    watcher = MailWatcher()
    watcher.start()

    while True:
        for note in watcher.flush_notifications():
            print(f"\\n[!] NOWY MAIL | {note.subject!r} od {note.sender}")
        user_input = input("Ty: ").strip()
        ...
"""

from __future__ import annotations

import asyncio
import os
import queue
import re
import threading
from dataclasses import dataclass
from email import message_from_bytes as _parse_msg
from email.header import decode_header as _decode_header

import aioimaplib
from dotenv import load_dotenv

load_dotenv()

# ─── Stałe ───────────────────────────────────────────────────────────────────

_DEFAULT_HOST = "imap.poczta.onet.pl"
_DEFAULT_PORT = 993
_DEFAULT_FOLDER = "Event"
POLL_INTERVAL = 30          # sekundy; używane gdy brak IDLE
IDLE_TIMEOUT  = 1500        # sekundy; odnowienie IDLE co 25 min (< 29 min RFC)

# ─── Model ───────────────────────────────────────────────────────────────────

@dataclass
class MailNotification:
    uid: str
    subject: str
    sender: str


# ─── Pomocnicze ──────────────────────────────────────────────────────────────

def _decode_str(raw: str | None) -> str:
    if not raw:
        return ""
    parts = _decode_header(raw)
    decoded: list[str] = []
    for part, charset in parts:
        if isinstance(part, bytes):
            try:
                decoded.append(part.decode(charset or "utf-8", errors="replace"))
            except (LookupError, TypeError):
                decoded.append(part.decode("latin-1", errors="replace"))
        else:
            decoded.append(part)
    return "".join(decoded)


def _parse_notification(
    seq: str,
    fetch_data: list,
) -> MailNotification | None:
    """Buduje MailNotification z surowej odpowiedzi FETCH."""
    # data3[0] = linia nagłówkowa typu b'1 FETCH (UID 42 BODY[...] {n}'
    # data3[1] = bytearray z właściwymi nagłówkami
    if len(fetch_data) < 2:
        return None
    header_bytes = bytes(fetch_data[1])
    msg = _parse_msg(header_bytes)

    uid_match = re.search(rb"\bUID (\d+)\b", fetch_data[0])
    uid = uid_match.group(1).decode() if uid_match else seq

    subject = _decode_str(msg.get("Subject", ""))
    sender  = _decode_str(msg.get("From", ""))

    return MailNotification(uid=uid, subject=subject, sender=sender)


# ─── Rdzeń async ─────────────────────────────────────────────────────────────

async def _watch_loop(
    host: str,
    port: int,
    address: str,
    password: str,
    folder: str,
    notif_queue: "queue.Queue[MailNotification]",
) -> None:
    """
    Główna coroutine — działa wiecznie poprzez re-connect w razie błędu.
    Automatycznie wybiera IDLE lub polling w zależności od capabilities serwera.
    """
    while True:
        conn: aioimaplib.IMAP4_SSL | None = None
        try:
            # ── Połącz ────────────────────────────────────────────────────────
            conn = aioimaplib.IMAP4_SSL(host, port)
            await conn.wait_hello_from_server()

            status, _ = await conn.login(address, password)
            if status != "OK":
                await asyncio.sleep(30)
                continue

            status, _ = await conn.select(folder)
            if status != "OK":
                await asyncio.sleep(60)
                continue

            # ── Snapshot znanych sekwencji (żeby nie powiadamiać o starych) ──
            typ, data = await conn.search(None, "ALL")
            seen_seqs: set[str] = set()
            if typ == "OK":
                for chunk in data:
                    for seq in chunk.split():
                        if re.match(rb"^\d+$", seq):
                            seen_seqs.add(seq.decode())

            # ── Wybór trybu ───────────────────────────────────────────────────
            use_idle = "IDLE" in conn.protocol.capabilities

            if use_idle:
                await _idle_mode(conn, seen_seqs, notif_queue)
            else:
                await _poll_mode(conn, seen_seqs, notif_queue)

        except Exception:
            # Utrata połączenia lub inny błąd – czekaj i reconnect
            pass
        finally:
            if conn is not None:
                try:
                    await conn.logout()
                except Exception:
                    pass

        await asyncio.sleep(30)


async def _idle_mode(
    conn: aioimaplib.IMAP4_SSL,
    seen_seqs: set[str],
    notif_queue: "queue.Queue[MailNotification]",
) -> None:
    """Tryb IDLE: serwer pushuje * N EXISTS natychmiast."""
    while True:
        await conn.idle_start()
        try:
            push_lines = await asyncio.wait_for(
                conn.wait_server_push(),
                timeout=IDLE_TIMEOUT,
            )
        except asyncio.TimeoutError:
            # Odnów IDLE przed upływem 29-minutowego limitu RFC 2177
            conn.idle_done()
            continue

        conn.idle_done()

        # * N EXISTS = nowa wiadomość
        if not any(isinstance(ln, bytes) and b"EXISTS" in ln for ln in push_lines):
            continue

        await _fetch_new(conn, seen_seqs, notif_queue)


async def _poll_mode(
    conn: aioimaplib.IMAP4_SSL,
    seen_seqs: set[str],
    notif_queue: "queue.Queue[MailNotification]",
) -> None:
    """Tryb polling: NOOP + sprawdzenie nowych sekwencji co POLL_INTERVAL s."""
    while True:
        await asyncio.sleep(POLL_INTERVAL)
        # NOOP wymusza wysłanie pending unilateral updates przez serwer
        await conn.noop()
        await _fetch_new(conn, seen_seqs, notif_queue)


async def _fetch_new(
    conn: aioimaplib.IMAP4_SSL,
    seen_seqs: set[str],
    notif_queue: "queue.Queue[MailNotification]",
) -> None:
    """Pobiera nagłówki nieprzeczytanych wiadomości, których jeszcze nie zgłoszono."""
    typ, data = await conn.search(None, "UNSEEN")
    if typ != "OK":
        return

    current_seqs: set[str] = set()
    for chunk in data:
        for seq in chunk.split():
            if re.match(rb"^\d+$", seq):
                current_seqs.add(seq.decode())

    new_seqs = current_seqs - seen_seqs
    seen_seqs.update(current_seqs)

    for seq in sorted(new_seqs, key=int):
        typ2, data2 = await conn.fetch(
            seq,
            "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])",
        )
        if typ2 != "OK":
            continue
        note = _parse_notification(seq, data2)
        if note:
            notif_queue.put(note)


# ─── Publiczne API ────────────────────────────────────────────────────────────

class MailWatcher:
    """
    Nasłuchuje na nowe maile w folderze IMAP.

    Uruchamia _watch_loop w tle (daemon thread z własną pętlą asyncio).
    Powiadomienia zbiera przez flush_notifications() przed każdym promptem CLI.

    Serwer obsługuje IDLE? → push natychmiastowy.
    Nie obsługuje (np. Onet)?  → automatyczny fallback co 30 s.
    """

    def __init__(
        self,
        host: str | None = None,
        port: int | None = None,
        address: str | None = None,
        password: str | None = None,
        folder: str | None = None,
    ) -> None:
        self._host     = host     or os.environ.get("EMAIL_HOST",           _DEFAULT_HOST)
        self._port     = int(port or os.environ.get("EMAIL_PORT",     str(_DEFAULT_PORT)))
        self._address  = address  or os.environ.get("EMAIL_ADDRESS",  "")
        self._password = password or os.environ.get("EMAIL_PASSWORD", "")
        self._folder   = folder   or os.environ.get("EMAIL_EVENTS_FOLDER", _DEFAULT_FOLDER)
        self._queue: queue.Queue[MailNotification] = queue.Queue()
        self._thread: threading.Thread | None = None

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def start(self) -> None:
        """Uruchamia watcher w tle. Można wywołać tylko raz."""
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run_loop, name="MailWatcher", daemon=True)
        self._thread.start()

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        # Wycisz ostrzeżenia "Task was destroyed but it is pending!" z aioimaplib
        loop.set_exception_handler(lambda l, ctx: None)
        loop.run_until_complete(
            _watch_loop(
                host=self._host,
                port=self._port,
                address=self._address,
                password=self._password,
                folder=self._folder,
                notif_queue=self._queue,
            )
        )

    # ── Odczyt powiadomień ────────────────────────────────────────────────────

    def flush_notifications(self) -> list[MailNotification]:
        """Zwraca i usuwa wszystkie oczekujące powiadomienia."""
        notes: list[MailNotification] = []
        while not self._queue.empty():
            try:
                notes.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return notes

    @property
    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())
