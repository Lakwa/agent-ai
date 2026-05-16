"""
Klient do lokalnego modelu LLM przez Ollama API.

Komunikuje się z serwerem Ollama (domyślnie http://localhost:11434)
przez REST API /api/chat (obsługa historii rozmowy) i /api/generate.

Przykład użycia:
    client = OllamaClient()
    response = client.chat("Cześć, co możesz dla mnie zrobić?")
    print(response)
"""

import os
from typing import Generator

import httpx
from dotenv import load_dotenv

load_dotenv()

_DEFAULT_HOST = "http://localhost:11434"
_DEFAULT_MODEL = "SpeakLeash/bielik-11b-v3.0-instruct:Q4_K_M"


class OllamaConnectionError(Exception):
    pass


class OllamaClient:
    """
    Synchroniczny klient Ollama z obsługą historii rozmowy (multi-turn chat).

    Historia jest przechowywana w pamięci instancji – każde wywołanie
    chat() dołącza wiadomość użytkownika i odpowiedź modelu do historii,
    dzięki czemu model ma kontekst całej rozmowy.

    Args:
        model:   Nazwa modelu w Ollama (domyślnie Bielik 11B v3.0).
        host:    URL serwera Ollama (domyślnie http://localhost:11434).
        system:  Opcjonalny system prompt ustawiany raz na początku.
        timeout: Timeout HTTP w sekundach (duży – CPU inference jest wolne).
    """

    def __init__(
        self,
        model: str | None = None,
        host: str | None = None,
        system: str | None = None,
        timeout: float = 600.0,
    ) -> None:
        self._model = model or os.environ.get("OLLAMA_MODEL", _DEFAULT_MODEL)
        self._host = (host or os.environ.get("OLLAMA_HOST", _DEFAULT_HOST)).rstrip("/")
        self._timeout = timeout
        self._history: list[dict[str, str]] = []
        if system:
            self._history.append({"role": "system", "content": system})

    # ------------------------------------------------------------------
    # Publiczne API
    # ------------------------------------------------------------------

    @property
    def model(self) -> str:
        return self._model

    @property
    def history(self) -> list[dict[str, str]]:
        return list(self._history)

    def clear_history(self) -> None:
        """Czyści historię rozmowy (zachowuje system prompt jeśli był)."""
        self._history = [m for m in self._history if m["role"] == "system"]

    def chat(self, message: str) -> str:
        """
        Wysyła wiadomość użytkownika i zwraca odpowiedź modelu.
        Historia rozmowy jest automatycznie zachowywana.

        Args:
            message: Treść wiadomości użytkownika.

        Returns:
            Odpowiedź modelu jako string.

        Raises:
            OllamaConnectionError: Gdy serwer Ollama nie jest dostępny.
        """
        self._history.append({"role": "user", "content": message})
        response_text = self._call_chat(stream=False)
        self._history.append({"role": "assistant", "content": response_text})
        return response_text

    def chat_stream(self, message: str) -> Generator[str, None, None]:
        """
        Wysyła wiadomość i zwraca odpowiedź jako generator tokenów (streaming).
        Pozwala wyświetlać tekst na bieżąco, zamiast czekać na całą odpowiedź.

        Args:
            message: Treść wiadomości użytkownika.

        Yields:
            Kolejne fragmenty (tokeny) odpowiedzi modelu.
        """
        self._history.append({"role": "user", "content": message})
        full_response = ""
        for chunk in self._call_chat_stream():
            full_response += chunk
            yield chunk
        self._history.append({"role": "assistant", "content": full_response})

    def is_available(self) -> bool:
        """Sprawdza czy serwer Ollama jest uruchomiony."""
        try:
            with httpx.Client(timeout=5.0) as client:
                resp = client.get(f"{self._host}/api/tags")
                return resp.status_code == 200
        except Exception:
            return False

    def list_models(self) -> list[str]:
        """Zwraca listę modeli dostępnych na serwerze Ollama."""
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.get(f"{self._host}/api/tags")
                resp.raise_for_status()
                return [m["name"] for m in resp.json().get("models", [])]
        except Exception as exc:
            raise OllamaConnectionError(f"Nie można połączyć się z Ollama: {exc}") from exc

    # ------------------------------------------------------------------
    # Wewnętrzne
    # ------------------------------------------------------------------

    def _call_chat(self, stream: bool = False) -> str:
        payload = {
            "model": self._model,
            "messages": self._history,
            "stream": stream,
        }
        try:
            with httpx.Client(timeout=self._timeout) as client:
                resp = client.post(f"{self._host}/api/chat", json=payload)
                resp.raise_for_status()
                return resp.json()["message"]["content"]
        except httpx.ConnectError as exc:
            raise OllamaConnectionError(
                f"Nie można połączyć się z Ollama pod {self._host}. "
                "Uruchom serwer: ollama serve"
            ) from exc

    def _call_chat_stream(self) -> Generator[str, None, None]:
        payload = {
            "model": self._model,
            "messages": self._history,
            "stream": True,
        }
        try:
            with httpx.Client(timeout=self._timeout) as client:
                with client.stream("POST", f"{self._host}/api/chat", json=payload) as resp:
                    resp.raise_for_status()
                    for line in resp.iter_lines():
                        if not line:
                            continue
                        import json
                        data = json.loads(line)
                        chunk = data.get("message", {}).get("content", "")
                        if chunk:
                            yield chunk
                        if data.get("done"):
                            break
        except httpx.ConnectError as exc:
            raise OllamaConnectionError(
                f"Nie można połączyć się z Ollama pod {self._host}. "
                "Uruchom serwer: ollama serve"
            ) from exc
