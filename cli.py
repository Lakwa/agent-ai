#!/usr/bin/env python3
"""
Interaktywny chat w terminalu z agentem AI (Bielik + narzędzia Confluence/Mail).

Uruchomienie:
    python cli.py

Komendy:
    /clear   – wyczyść historię rozmowy
    /quit    – zakończ program (działa też: exit, bye, /exit)
    /help    – pokaż dostępne komendy
    /tools   – wyświetl listę narzędzi agenta
"""

import select
import sys
from pathlib import Path

# Dodaj katalog repo do PYTHONPATH aby importy działały niezależnie od CWD
sys.path.insert(0, str(Path(__file__).parent.parent))

from projekt.agent import build_agent
from projekt.integrations.mail_watcher import MailWatcher

# -----------------------------------------------------------------------
# Stałe
# -----------------------------------------------------------------------

SEPARATOR = "─" * 60

HELP_TEXT = """
Dostępne komendy:
  /clear   – wyczyść historię rozmowy
  /tools   – lista dostępnych narzędzi agenta
  /quit    – zakończ program
  /help    – pokaż tę pomoc

Przykładowe zapytania:
  „Jakie kalendarze mam dostępne?"
  „Pokaż wydarzenia z kalendarza spotkań w tym tygodniu"
  „Stwórz wydarzenie Stand-up na jutro o 9:00–9:15"
  „Sprawdź nieprzeczytane maile w folderze Event"
"""


def _print_sep() -> None:
    print(SEPARATOR)


def _run_agent(agent, history: list, user_input: str) -> str:
    """Wywołuje agenta; historia rozmowy zarządzana wewnętrznie przez Agent."""
    return agent.chat(user_input)


def _input_watching(prompt: str, watcher: MailWatcher, agent, history: list) -> str:
    """
    Odpowiednik input() który co 2 sekundy sprawdza kolejkę watchera.
    Gdy pojawi się nowy mail – przerywa oczekiwanie, przetwarza go i wznawia prompt.
    """
    sys.stdout.write(prompt)
    sys.stdout.flush()
    buf = ""
    while True:
        ready, _, _ = select.select([sys.stdin], [], [], 2.0)
        if ready:
            line = sys.stdin.readline()
            if line == "":
                raise EOFError
            return line.rstrip("\n")
        # Brak inputu – sprawdź nowe maile
        notes = watcher.flush_notifications()
        if notes:
            sys.stdout.write("\n")
            sys.stdout.flush()
            for note in notes:
                print(f"\n[!] NOWY MAIL | {note.subject!r}  od: {note.sender}")
                prompt_mail = (
                    f"Nowy mail w folderze Event (uid={note.uid!r}):\n"
                    f"  Temat:   {note.subject}\n"
                    f"  Nadawca: {note.sender}\n\n"
                    "Wykonaj DOKŁADNIE te kroki w kolejności:\n"
                    "1. Wywołaj read_mail aby pobrać treść maila.\n"
                    "2. Z TREŚCI maila (nie z daty wysłania) wyciągnij datę i godzinę planowanego wydarzenia.\n"
                    "3. Zaproponuj dodanie wydarzenia do kalendarza Confluence (propose_create_event).\n"
                    "Nie pytaj o szczegóły jeśli są w treści maila."
                )
                print("\nAsystent (automatycznie przetwarza mail): ", end="", flush=True)
                try:
                    reply = agent.chat(prompt_mail)
                    print(reply)
                except Exception as exc:
                    print(f"\n[BŁĄD automatycznego przetwarzania] {exc}")
                print()
            # Wznów prompt
            sys.stdout.write(prompt)
            sys.stdout.flush()


def main() -> None:
    _print_sep()
    print("  Agent AI – Bielik + Confluence + Poczta")
    _print_sep()

    # Inicjalizacja agenta
    print("Ładowanie agenta...", end=" ", flush=True)
    try:
        agent = build_agent()
    except Exception as exc:
        print(f"\n[BŁĄD] Nie można zainicjować agenta: {exc}")
        sys.exit(1)
    print("OK")

    # Uruchomienie watchera poczty w tle
    watcher = MailWatcher()
    try:
        watcher.start()
    except Exception as exc:
        print(f"[OSTRZEŻENIE] Watcher poczty nie uruchomił się: {exc}")

    _print_sep()
    print("Możesz zacząć rozmowę. Wpisz /quit aby wyjść.\n")

    history: list = []

    while True:
        try:
            user_input = _input_watching("Ty: ", watcher, agent, history).strip()
        except (EOFError, KeyboardInterrupt):
            print("\nDo widzenia!")
            break

        if not user_input:
            continue

        # Komendy specjalne
        cmd = user_input.lower()

        if cmd in ("/quit", "/exit", "exit", "bye", "quit"):
            print("Do widzenia!")
            break

        if cmd == "/clear":
            history.clear()
            agent.clear_history()
            print("[Historia rozmowy wyczyszczona]\n")
            continue

        if cmd == "/help":
            print(HELP_TEXT)
            continue

        if cmd == "/tools":
            from projekt.tools.confluence_tools import CONFLUENCE_TOOLS
            from projekt.tools.mail_tools import MAIL_TOOLS
            print("\nDostępne narzędzia:")
            for t in CONFLUENCE_TOOLS + MAIL_TOOLS:
                print(f"  • {t.name}")
            print()
            continue

        # Wywołanie agenta
        print("\nAsystent: ", end="", flush=True)
        try:
            reply = _run_agent(agent, history, user_input)
            print(reply)
        except Exception as exc:
            print(f"\n[BŁĄD agenta] {exc}")

        print()


if __name__ == "__main__":
    main()
