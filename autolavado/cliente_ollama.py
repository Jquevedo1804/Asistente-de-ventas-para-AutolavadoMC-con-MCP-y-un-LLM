"""Cliente mínimo del LLM local: POST directo a /api/chat de Ollama con httpx.

Formato de herramientas de Ollama (https://docs.ollama.com/capabilities/tool-calling):
  petición :  "tools": [{"type": "function", "function": {"name", "description", "parameters"}}]
  respuesta:  "message": {"role": "assistant", "content": "", "tool_calls": [{"function": {"name", "arguments": {...}}}]}
  resultado:  {"role": "tool", "tool_name": "<nombre>", "content": "<texto>"}
"""
from __future__ import annotations

import json
from typing import Any

import httpx


class ErrorLLM(Exception):
    """Fallo al hablar con el LLM local, con un mensaje listo para mostrar al usuario."""


class ClienteOllama:
    def __init__(self, base_url: str, chat_path: str, modelo: str, temperatura: float = 0.1, num_ctx: int = 8192,
                 segundos_de_espera: float = 600.0):
        self.base_url = base_url.rstrip("/")
        self.url_chat = self.base_url + "/" + chat_path.lstrip("/")
        self.modelo = modelo
        self.temperatura = temperatura
        self.num_ctx = num_ctx
        # La primera respuesta puede tardar: Ollama tiene que cargar el modelo en memoria.
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(segundos_de_espera, connect=10.0))
        self.ultimo_cuerpo_enviado: dict | None = None

    async def cerrar(self) -> None:
        await self._http.aclose()

    def _mensaje_sin_conexion(self) -> str:
        return (f"No se pudo conectar con el LLM local en {self.base_url}. ¿Está corriendo Ollama? "
                "Abre la aplicación de Ollama o ejecuta `ollama serve`, y revisa la clave llm.baseUrl de la configuración.")

    async def comprobar(self) -> None:
        """Revisa antes de empezar que Ollama responde, que el modelo está descargado y que acepta herramientas."""
        try:
            respuesta = await self._http.get(self.base_url + "/api/tags", timeout=10.0)
            respuesta.raise_for_status()
            modelos = [m.get("name", "") for m in respuesta.json().get("models", [])]
        except (httpx.HTTPError, ValueError):
            raise ErrorLLM(self._mensaje_sin_conexion()) from None
        variantes = {self.modelo, self.modelo + ":latest"}
        if not any(m in variantes for m in modelos):
            disponibles = ", ".join(modelos) or "(ninguno)"
            raise ErrorLLM(f"El modelo '{self.modelo}' no está descargado en Ollama. Descárgalo con `ollama pull {self.modelo}` "
                           f"o cambia llm.model en la configuración. Modelos disponibles: {disponibles}.")
        try:
            detalle = await self._http.post(self.base_url + "/api/show", json={"model": self.modelo}, timeout=10.0)
            capacidades = detalle.json().get("capabilities") if detalle.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            capacidades = None
        if capacidades is not None and "tools" not in capacidades:
            raise ErrorLLM(f"El modelo '{self.modelo}' no soporta llamadas a herramientas (tools). "
                           "Elige en llm.model un modelo que sí las soporte, por ejemplo qwen2.5:7b.")

    def construir_cuerpo(self, mensajes: list[dict], herramientas: list[dict]) -> dict:
        return {
            "model": self.modelo,
            "messages": mensajes,
            "tools": herramientas,
            "stream": False,
            "options": {"temperature": self.temperatura, "num_ctx": self.num_ctx},
        }

    async def chat(self, mensajes: list[dict], herramientas: list[dict]) -> dict:
        """Envía la conversación y las herramientas; devuelve el JSON completo de la respuesta."""
        cuerpo = self.construir_cuerpo(mensajes, herramientas)
        self.ultimo_cuerpo_enviado = cuerpo
        try:
            respuesta = await self._http.post(self.url_chat, json=cuerpo)
        except httpx.ConnectError:
            raise ErrorLLM(self._mensaje_sin_conexion()) from None
        except httpx.TimeoutException:
            raise ErrorLLM(f"El LLM local tardó demasiado en responder ({self.url_chat}). Puede que el equipo no tenga "
                           "memoria suficiente para este modelo; prueba con uno más pequeño o reduce llm.numCtx.") from None
        except httpx.HTTPError as e:
            raise ErrorLLM(f"Falló la comunicación con el LLM local en {self.url_chat}: {e}") from None

        if respuesta.status_code != 200:
            raise ErrorLLM(self._explicar_error_http(respuesta))
        try:
            datos: Any = respuesta.json()
        except ValueError:
            raise ErrorLLM(f"El LLM local devolvió una respuesta que no es JSON ({self.url_chat}).") from None
        if not isinstance(datos, dict) or not isinstance(datos.get("message"), dict):
            raise ErrorLLM(f"El LLM local devolvió una respuesta sin el campo 'message': {json.dumps(datos, ensure_ascii=False)[:300]}")
        return datos

    def _explicar_error_http(self, respuesta: httpx.Response) -> str:
        try:
            detalle = str(respuesta.json().get("error", ""))
        except ValueError:
            detalle = respuesta.text[:300]
        minusculas = detalle.lower()
        if "not found" in minusculas and "model" in minusculas:
            return (f"El modelo '{self.modelo}' no está descargado en Ollama. Descárgalo con `ollama pull {self.modelo}` "
                    "o cambia llm.model en la configuración.")
        if "does not support tools" in minusculas:
            return (f"El modelo '{self.modelo}' no soporta llamadas a herramientas (tools). "
                    "Elige en llm.model un modelo que sí las soporte, por ejemplo qwen2.5:7b.")
        if respuesta.status_code == 404:
            return (f"El LLM local respondió 404 en {self.url_chat}. Revisa llm.baseUrl y llm.chatPath en la configuración "
                    "(para Ollama la ruta es /api/chat).")
        return f"El LLM local respondió con un error {respuesta.status_code}: {detalle or 'sin detalle'}"
