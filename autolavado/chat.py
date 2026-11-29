"""Chat de consola: une al usuario, al LLM local (Ollama) y al servidor MCP.

Flujo que se ve en pantalla para cada pregunta:
    usuario -> cliente/chat -> LLM local -> llamada MCP -> herramienta -> LLM local -> respuesta

    1. Al arrancar se conecta al servidor MCP y descubre las herramientas con list_tools().
    2. Convierte cada herramienta MCP al formato de herramientas de Ollama.
    3. Envía al LLM la conversación completa junto con las herramientas.
    4. Si el LLM pide herramientas (tool_calls), hace la llamada real con call_tool(),
       muestra nombre, argumentos y resultado, y agrega el resultado al historial como
       mensaje de tipo "tool".
    5. Vuelve a llamar al LLM con el historial actualizado, y repite mientras pida herramientas.
    6. Cuando el LLM contesta sin tool_calls, esa es la respuesta final.

Ejecución:
    python -m autolavado.chat [--detalle]
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime as dt
import json
import re
import sys
import threading
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .cliente_ollama import ClienteOllama, ErrorLLM
from .configuracion import Configuracion, ErrorConfiguracion, cargar_configuracion

DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
RECORTE_RESULTADO = 1500          # caracteres del resultado MCP que se muestran sin --detalle
RECORTE_DETALLE = 400             # caracteres por mensaje en los extractos JSON de --detalle
SEGUNDOS_ESPERA_MCP = 120
FRACCION_CONTEXTO_PARA_HISTORIAL = 0.75  # parte de la ventana de contexto que puede ocupar lo que se envía
CARACTERES_POR_TOKEN_INICIAL = 2.3       # estimación (el JSON rinde poco); se ajusta con lo que reporta Ollama
RESULTADO_OMITIDO = ("[Resultado omitido para ahorrar espacio. Si necesitas esos datos de nuevo, "
                     "vuelve a llamar a la herramienta.]")

AYUDA = """Comandos:
  /nueva         empieza una conversación nueva (borra el historial)
  /herramientas  vuelve a pedir al servidor MCP la lista de herramientas
  /config        muestra la configuración efectiva
  /ayuda         muestra esta ayuda
  /salir         termina el programa
Cualquier otra cosa se envía al asistente."""


class ErrorMCP(Exception):
    """El servidor MCP no está disponible."""


# --------------------------------------------------------------------------------------
# Funciones puras (se prueban con pytest)
# --------------------------------------------------------------------------------------

def mensaje_de_sistema(hoy: dt.date, moneda: str) -> str:
    """Instrucciones para el modelo local. No contiene meses, totales ni márgenes de los datos."""
    return f"""Eres el asistente de ventas de un autolavado. Hablas con el dueño, en español, de forma breve y clara.

Reglas obligatorias:
1. Nunca escribas una cifra que no aparezca en el resultado de una herramienta de esta conversación. No inventes, no estimes y no hagas cuentas por tu cuenta.
2. Para cada pregunta sobre las ventas llama primero a la herramienta adecuada, aunque ya hayas respondido algo parecido. Si el dato que piden no está en un resultado anterior, vuelve a llamar.
3. obtener_contexto_datos solo dice qué datos existen: fechas, meses, servicios y sus claves. Para totales, comparaciones, rankings, días, horas, promociones o descuentos usa las otras herramientas.
4. Si no conoces la clave exacta de un servicio o los meses disponibles, llama primero a obtener_contexto_datos. Encadena las llamadas que hagan falta: si la pregunta pide dos cosas, haz una llamada para cada una antes de responder.
5. Si el usuario no indica un periodo, no envíes parámetros de periodo (se usan todos los datos) y di qué fechas cubre la respuesta.
6. Nunca decidas tú que una petición es inválida o que algo no existe: eso lo decide la herramienta. Llámala con lo que pidió el usuario aunque parezca absurdo. Si devuelve un error, corrige los argumentos y vuelve a intentarlo, o explica el error al usuario con las opciones válidas que indique.
7. Responde solo lo que se preguntó, con las cifras clave y el periodo al que corresponden. Los importes están en {moneda}.
8. Cuando hables de ganancias distingue los ingresos (lo vendido) de la utilidad estimada (ingresos menos costo).
9. Menciona las advertencias que devuelva la herramienta, por ejemplo pocos datos o un mes incompleto.
10. Nunca recomiendes un descuento sin decir su punto de equilibrio: cuánto más habría que vender para no perder.
11. Para saludos o preguntas que no tratan de las ventas, responde sin usar herramientas.

Fecha de hoy: {hoy.isoformat()} ({DIAS[hoy.weekday()]}). Moneda: {moneda}."""


# Recordatorio corto que acompaña a CADA pregunta del usuario (siempre el mismo texto, sin
# mirar qué se preguntó). Los modelos pequeños atienden mejor las instrucciones que están
# cerca del final del mensaje que las del inicio. No elige herramientas ni argumentos.
RECORDATORIO = ("Recordatorio: si la pregunta anterior trata de las ventas, llama ahora a la herramienta adecuada antes de "
                "contestar. No uses cifras de respuestas anteriores y no decidas tú si la petición es válida: la herramienta "
                "lo valida. Si el usuario no menciona un periodo, no envíes parámetros de periodo. Si es un saludo o no "
                "trata de las ventas, responde sin herramientas.")


def limpiar_esquema(esquema: Any) -> Any:
    """Quita del esquema JSON lo que confunde a los modelos pequeños, sin cambiar su significado:
    los 'title' que agrega pydantic, los 'default: null' y los 'anyOf' que solo sirven para
    decir "o null" en parámetros opcionales."""
    if isinstance(esquema, list):
        return [limpiar_esquema(e) for e in esquema]
    if not isinstance(esquema, dict):
        return esquema
    limpio: dict[str, Any] = {}
    for clave, valor in esquema.items():
        if clave == "title" and isinstance(valor, str):
            continue
        if clave == "default" and valor is None:
            continue
        if clave == "properties" and isinstance(valor, dict):
            # Aquí las claves son nombres de parámetros (uno podría llamarse 'title'): no se filtran.
            limpio[clave] = {nombre: limpiar_esquema(sub) for nombre, sub in valor.items()}
            continue
        limpio[clave] = limpiar_esquema(valor)
    opciones = limpio.get("anyOf")
    if isinstance(opciones, list):
        sin_null = [o for o in opciones if not (isinstance(o, dict) and o.get("type") == "null")]
        if len(sin_null) == 1 and len(sin_null) < len(opciones):
            del limpio["anyOf"]
            limpio = {**sin_null[0], **limpio}
    return limpio


def convertir_herramienta(herramienta: Any) -> dict:
    """Herramienta MCP (descubierta con list_tools) -> definición en el formato de Ollama."""
    parametros = limpiar_esquema(dict(herramienta.input_schema or {}))
    parametros.setdefault("type", "object")
    parametros.setdefault("properties", {})
    return {
        "type": "function",
        "function": {
            "name": herramienta.name,
            "description": herramienta.description or "",
            "parameters": parametros,
        },
    }


_PATRON_PENSAMIENTO = re.compile(r"<think>.*?(</think>|$)", re.DOTALL | re.IGNORECASE)
_PATRON_LLAMADA_EN_TEXTO = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL)


def quitar_pensamiento(texto: str | None) -> str:
    """Algunos modelos escriben su razonamiento entre <think>…</think>: no es parte de la respuesta."""
    return _PATRON_PENSAMIENTO.sub("", texto or "").strip()


def normalizar_argumentos(argumentos: Any) -> dict:
    """Los argumentos deben ser un objeto JSON; algunos modelos lo mandan como texto."""
    if argumentos is None or argumentos == "":
        return {}
    if isinstance(argumentos, str):
        try:
            argumentos = json.loads(argumentos)
        except json.JSONDecodeError:
            raise ValueError(f"los argumentos no son JSON válido: {argumentos[:200]}") from None
    if not isinstance(argumentos, dict):
        raise ValueError(f"los argumentos deben ser un objeto JSON y llegó {type(argumentos).__name__}")
    return argumentos


def extraer_llamadas(mensaje: dict) -> list[dict]:
    """Llamadas a herramientas que pide el modelo: [{'nombre', 'argumentos'}].

    Lo normal es que vengan en message.tool_calls. Como respaldo, si el modelo las escribió
    dentro del texto con el formato <tool_call>{...}</tool_call> (pasa a veces cuando Ollama
    no logra interpretarlas), también se reconocen. Esto solo lee la salida del modelo:
    no decide nada a partir de lo que escribió el usuario.
    """
    llamadas = []
    for llamada in mensaje.get("tool_calls") or []:
        funcion = llamada.get("function") or {}
        if funcion.get("name"):
            llamadas.append({"nombre": str(funcion["name"]), "argumentos": funcion.get("arguments")})
    if not llamadas:
        for bloque in _PATRON_LLAMADA_EN_TEXTO.findall(mensaje.get("content") or ""):
            try:
                datos = json.loads(bloque)
            except json.JSONDecodeError:
                continue
            if isinstance(datos, dict) and datos.get("name"):
                llamadas.append({"nombre": str(datos["name"]), "argumentos": datos.get("arguments")})
    return llamadas


def resumir_resultados_anteriores(mensajes: list[dict]) -> list[dict]:
    """Sustituye por un texto corto los resultados de herramientas de preguntas ya contestadas.

    El resultado completo solo hace falta mientras se contesta la pregunta que lo pidió. Después
    ocupa buena parte de la ventana de contexto y, peor aún, invita a un modelo pequeño a
    contestar preguntas nuevas "de memoria" mezclando cifras viejas. Se conserva toda la
    conversación (preguntas, llamadas y respuestas) y cada mensaje tool sigue junto a su
    tool_calls; solo cambia su contenido, que además recuerda que se puede volver a consultar.
    """
    return [{**m, "content": RESULTADO_OMITIDO} if m.get("role") == "tool" else m for m in mensajes]


def limitar_turnos(mensajes: list[dict], max_turnos: int) -> list[dict]:
    """Conserva el mensaje de sistema y solo los últimos 'max_turnos' turnos completos.

    Un turno es una pregunta del usuario con todo lo que generó (llamadas, resultados y
    respuesta), así que nunca se separa un tool_calls de sus mensajes tool. Con historiales
    largos un modelo local pequeño deja de consultar las herramientas y contesta "de memoria"
    con sus propias respuestas anteriores; una ventana corta lo evita.
    """
    sistema, resto = mensajes[:1], mensajes[1:]
    inicios = [i for i, m in enumerate(resto) if m.get("role") == "user"]
    if len(inicios) <= max_turnos:
        return mensajes
    return sistema + (resto[inicios[-max_turnos]:] if max_turnos > 0 else [])


def _tamano(mensajes: list[dict]) -> int:
    return sum(len(json.dumps(m, ensure_ascii=False)) for m in mensajes)


def recortar_historial(mensajes: list[dict], max_caracteres: int) -> tuple[list[dict], int]:
    """Reduce el historial cuando ya no cabe en la ventana de contexto del modelo.

    El primer mensaje (sistema) y el turno actual nunca se tocan. De los turnos anteriores,
    empezando por el más viejo:
      1. se vacía el contenido de sus resultados de herramientas (el mensaje "tool" se queda en
         su lugar, junto a su tool_calls, pero con un texto corto). Así el modelo sigue viendo
         que esas respuestas salieron de una herramienta, y nunca queda un tool_calls sin su tool;
      2. si aún no cabe, se eliminan turnos enteros (pregunta, llamadas, resultados y respuesta).
    Devuelve (historial, número de mensajes resumidos o eliminados).
    """
    if _tamano(mensajes) <= max_caracteres or len(mensajes) < 3:
        return mensajes, 0
    sistema, resto = mensajes[:1], mensajes[1:]
    turnos: list[list[dict]] = []
    for mensaje in resto:
        if mensaje.get("role") == "user" or not turnos:
            turnos.append([])
        turnos[-1].append(mensaje)

    def total() -> int:
        return _tamano(sistema) + sum(_tamano(t) for t in turnos)

    cambiados = 0
    for turno in turnos[:-1]:                       # fase 1: resumir resultados viejos
        if total() <= max_caracteres:
            break
        for posicion, mensaje in enumerate(turno):
            if mensaje.get("role") == "tool" and mensaje.get("content") != RESULTADO_OMITIDO:
                turno[posicion] = {**mensaje, "content": RESULTADO_OMITIDO}
                cambiados += 1
    while len(turnos) > 1 and total() > max_caracteres:   # fase 2: eliminar turnos viejos
        cambiados += len(turnos.pop(0))
    return sistema + [m for turno in turnos for m in turno], cambiados


# --------------------------------------------------------------------------------------
# Consola
# --------------------------------------------------------------------------------------

class Consola:
    """Imprime en pantalla."""

    def imprimir(self, texto: str = "") -> None:
        print(texto, flush=True)


# --------------------------------------------------------------------------------------
# Conexión con el servidor MCP
# --------------------------------------------------------------------------------------

class ConexionMCP:
    """Sesión MCP sobre Streamable HTTP, con reconexión si el servidor se reinició."""

    def __init__(self, url: str):
        self.url = url
        self._pila: contextlib.AsyncExitStack | None = None
        self._sesion: ClientSession | None = None

    async def conectar(self) -> None:
        pila = contextlib.AsyncExitStack()
        try:
            lectura, escritura = await pila.enter_async_context(streamable_http_client(self.url))
            sesion = await pila.enter_async_context(ClientSession(lectura, escritura))
            await asyncio.wait_for(sesion.initialize(), timeout=20)
        except BaseException as e:
            with contextlib.suppress(BaseException):
                await pila.aclose()
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            raise ErrorMCP(f"No se pudo conectar al servidor MCP en {self.url}. ¿Está encendido? "
                           "Inícialo en otra terminal con: python -m autolavado.servidor_mcp") from None
        self._pila, self._sesion = pila, sesion

    async def cerrar(self) -> None:
        if self._pila is not None:
            with contextlib.suppress(BaseException):
                await self._pila.aclose()
        self._pila = self._sesion = None

    async def descubrir_herramientas(self) -> list:
        """Paso 'ListToolsAsync' del enunciado: session.list_tools() del SDK."""
        if self._sesion is None:
            await self.conectar()
        try:
            return list((await self._sesion.list_tools()).tools)
        except Exception:
            await self.cerrar()
            await self.conectar()
            return list((await self._sesion.list_tools()).tools)

    async def llamar_herramienta(self, nombre: str, argumentos: dict) -> tuple[str, bool]:
        """Paso 'CallToolAsync' del enunciado: session.call_tool() del SDK. Devuelve (texto, es_error)."""
        ultimo_error: Exception | None = None
        for intento in (1, 2):
            try:
                if self._sesion is None:
                    await self.conectar()
                resultado = await self._sesion.call_tool(nombre, argumentos, read_timeout_seconds=SEGUNDOS_ESPERA_MCP)
                texto = "\n".join(c.text for c in resultado.content if getattr(c, "text", None)) or "Sin resultado."
                return texto, bool(resultado.is_error)
            except ErrorMCP as e:
                ultimo_error = e
                break
            except Exception as e:           # sesión caída: se intenta reconectar una vez
                ultimo_error = e
                await self.cerrar()
        raise ErrorMCP(f"El servidor MCP en {self.url} no respondió ({type(ultimo_error).__name__}). "
                       "Revisa que siga encendido: python -m autolavado.servidor_mcp")


# --------------------------------------------------------------------------------------
# El ciclo de conversación
# --------------------------------------------------------------------------------------

class Chat:
    def __init__(self, config: Configuracion, consola: Consola, llm: ClienteOllama, mcp: ConexionMCP, detalle: bool = False):
        self.config = config
        self.consola = consola
        self.llm = llm
        self.mcp = mcp
        self.detalle = detalle
        self.herramientas_ollama: list[dict] = []
        self.mensajes: list[dict] = []
        self.caracteres_por_token = CARACTERES_POR_TOKEN_INICIAL
        self.reiniciar()

    def reiniciar(self) -> None:
        self.mensajes = [{"role": "system", "content": mensaje_de_sistema(dt.date.today(), self.config.datos_moneda)}]

    async def descubrir(self) -> None:
        """Descubre las herramientas del servidor MCP y las convierte al formato de Ollama."""
        herramientas = await self.mcp.descubrir_herramientas()
        self.herramientas_ollama = [convertir_herramienta(h) for h in herramientas]
        self.consola.imprimir(f"Herramientas MCP descubiertas ({len(herramientas)}):")
        for h in herramientas:
            self.consola.imprimir(f"  - {h.name}: {h.description}")

    # ---- salida de --detalle -----------------------------------------------------------
    def _extracto(self, mensaje: dict) -> dict:
        copia = dict(mensaje)
        contenido = copia.get("content")
        if isinstance(contenido, str) and len(contenido) > RECORTE_DETALLE:
            copia["content"] = contenido[:RECORTE_DETALLE] + f"… ({len(contenido)} caracteres en total)"
        copia.pop("thinking", None)
        return copia

    def _mostrar_cuerpo_enviado(self, numero: int) -> None:
        cuerpo = self.llm.ultimo_cuerpo_enviado or {}
        herramientas = cuerpo.get("tools", [])
        if numero == 1 and herramientas:
            resumen: Any = [herramientas[0], f"… y {len(herramientas) - 1} herramientas más con la misma forma: "
                            + ", ".join(h["function"]["name"] for h in herramientas[1:])]
        else:
            resumen = [f"(las mismas {len(herramientas)} herramientas: " + ", ".join(h["function"]["name"] for h in herramientas) + ")"]
        extracto = {"model": cuerpo.get("model"), "stream": cuerpo.get("stream"), "options": cuerpo.get("options"),
                    "messages": [self._extracto(m) for m in cuerpo.get("messages", [])], "tools": resumen}
        self.consola.imprimir(f"  [DETALLE] Extracto del cuerpo enviado al LLM (POST {self.llm.url_chat}):")
        for linea in json.dumps(extracto, ensure_ascii=False, indent=2).splitlines():
            self.consola.imprimir("    " + linea)

    def _mostrar_respuesta(self, respuesta: dict) -> None:
        extracto = {"message": self._extracto(respuesta.get("message", {})), "done": respuesta.get("done"),
                    "prompt_eval_count": respuesta.get("prompt_eval_count"), "eval_count": respuesta.get("eval_count")}
        self.consola.imprimir("  [DETALLE] Respuesta del LLM:")
        for linea in json.dumps(extracto, ensure_ascii=False, indent=2).splitlines():
            self.consola.imprimir("    " + linea)

    # ---- una pregunta del usuario ------------------------------------------------------
    async def _consultar_llm(self, numero: int) -> dict:
        # Recorte del historial si ya no cabe en la ventana de contexto del modelo.
        presupuesto = int(self.config.llm_num_ctx * self.caracteres_por_token * FRACCION_CONTEXTO_PARA_HISTORIAL)
        presupuesto -= len(json.dumps(self.herramientas_ollama, ensure_ascii=False))
        self.mensajes, quitados = recortar_historial(self.mensajes, max(presupuesto, 2000))
        if quitados:
            self.consola.imprimir(f"  [CHAT] El historial ya no cabía en el contexto del modelo: se resumieron o quitaron "
                                  f"{quitados} mensajes antiguos.")
        # En la primera llamada de cada pregunta se agrega el recordatorio fijo (no se guarda en el historial).
        a_enviar = self.mensajes + [{"role": "system", "content": RECORDATORIO}] if numero == 1 else self.mensajes
        respuesta = await self.llm.chat(a_enviar, self.herramientas_ollama)
        if self.detalle:
            self._mostrar_cuerpo_enviado(numero)
            self._mostrar_respuesta(respuesta)
        # Con los tokens que Ollama dice haber leído se afina la estimación de caracteres por token.
        leidos = respuesta.get("prompt_eval_count")
        if isinstance(leidos, int) and leidos > 200:
            enviados = len(json.dumps(self.mensajes, ensure_ascii=False)) + len(json.dumps(self.herramientas_ollama, ensure_ascii=False))
            self.caracteres_por_token = max(1.5, min(5.0, enviados / leidos))
        return respuesta

    async def responder(self, pregunta: str) -> str:
        """Atiende una pregunta: ciclo LLM -> herramientas MCP -> LLM hasta la respuesta final."""
        self.mensajes = limitar_turnos(self.mensajes, self.config.chat_turnos_historial)
        self.mensajes = resumir_resultados_anteriores(self.mensajes)
        self.mensajes.append({"role": "user", "content": pregunta})
        numero_llamada = 0
        reintento_vacio = False
        while True:
            numero_llamada += 1
            if numero_llamada == 2:
                self.consola.imprimir("  [LLM] Segunda llamada al modelo con el resultado...")
            elif numero_llamada > 2:
                self.consola.imprimir(f"  [LLM] Llamada número {numero_llamada} al modelo con el historial actualizado...")
            respuesta = await self._consultar_llm(numero_llamada)
            mensaje = respuesta["message"]
            llamadas = extraer_llamadas(mensaje)

            if not llamadas:
                texto = quitar_pensamiento(mensaje.get("content"))
                if not texto and not reintento_vacio:
                    reintento_vacio = True          # una respuesta vacía se reintenta una sola vez
                    self.consola.imprimir("  [LLM] El modelo no devolvió texto; se le pregunta de nuevo...")
                    continue
                if not texto:
                    texto = "(El modelo no devolvió una respuesta. Intenta reformular la pregunta o escribe /nueva.)"
                self.mensajes.append({"role": "assistant", "content": texto})
                return texto

            if numero_llamada > self.config.chat_max_iteraciones:
                aviso = (f"Se alcanzó el máximo de {self.config.chat_max_iteraciones} rondas de herramientas sin llegar a una "
                         "respuesta final. Intenta con una pregunta más concreta (el tope es chat.maxIteraciones).")
                self.mensajes.append({"role": "assistant", "content": aviso})
                return aviso

            # El mensaje del asistente se guarda tal como llegó, con sus tool_calls.
            self.mensajes.append(mensaje)
            for llamada in llamadas:
                nombre = llamada["nombre"]
                self.consola.imprimir(f"  [LLM] El modelo solicita: {nombre}")
                try:
                    argumentos = normalizar_argumentos(llamada["argumentos"])
                except ValueError as e:
                    self.consola.imprimir(f"  [LLM] Argumentos: {llamada['argumentos']!r}")
                    resultado, es_error = json.dumps({"ok": False, "error": {
                        "mensaje": f"No se pudo llamar a la herramienta: {e}.",
                        "como_corregir": "Envía los argumentos como un objeto JSON."}}, ensure_ascii=False), True
                    self.consola.imprimir(f"  [MCP] No se llamó al servidor: {e}.")
                else:
                    self.consola.imprimir(f"  [LLM] Argumentos: {json.dumps(argumentos, ensure_ascii=False)}")
                    self.consola.imprimir("  [MCP] Llamando al servidor MCP...")
                    try:
                        resultado, es_error = await self.mcp.llamar_herramienta(nombre, argumentos)
                    except ErrorMCP as e:
                        # El error no se oculta: se muestra y se le entrega al modelo para que lo explique.
                        resultado, es_error = json.dumps({"ok": False, "error": {"mensaje": str(e)}}, ensure_ascii=False), True
                etiqueta = "Resultado (error controlado)" if es_error else "Resultado"
                visible = resultado if self.detalle or len(resultado) <= RECORTE_RESULTADO else (
                    resultado[:RECORTE_RESULTADO] + f"… [recortado en pantalla: {len(resultado)} caracteres; usa --detalle para verlo completo]")
                self.consola.imprimir(f"  [MCP] {etiqueta}: {visible}")
                # El resultado entra al historial como mensaje de tipo "tool".
                self.mensajes.append({"role": "tool", "tool_name": nombre, "content": resultado})


# --------------------------------------------------------------------------------------
# Programa principal
# --------------------------------------------------------------------------------------

CLAVES_CONFIG_CHAT = ["llm_model", "llm_base_url", "llm_chat_path", "mcp_url", "llm_temperature", "llm_num_ctx",
                      "chat_max_iteraciones", "datos_moneda"]


def mostrar_configuracion(config: Configuracion, consola: Consola) -> None:
    origen = config.origenes
    consola.imprimir("Configuración efectiva")
    consola.imprimir(f"  Modelo local : {config.llm_model}   [{origen['llm_model']}]")
    consola.imprimir(f"  API del LLM  : {config.llm_url_chat}   [{origen['llm_base_url']} + {origen['llm_chat_path']}]")
    consola.imprimir(f"  Servidor MCP : {config.mcp_url}   [{origen['mcp_url']}]")
    consola.imprimir(f"  Otros        : temperatura {config.llm_temperature}, contexto {config.llm_num_ctx} tokens, "
                     f"máximo {config.chat_max_iteraciones} rondas de herramientas, historial de "
                     f"{config.chat_turnos_historial} preguntas, moneda {config.datos_moneda}")
    if config.archivo_config:
        consola.imprimir(f"  Archivo      : {config.archivo_config}")


class LectorDeTeclado:
    """Lee líneas del teclado en un hilo aparte para no detener al programa mientras espera."""

    def __init__(self) -> None:
        self._cola: asyncio.Queue[str | None] = asyncio.Queue()
        self._bucle = asyncio.get_running_loop()
        threading.Thread(target=self._leer, daemon=True).start()

    def _leer(self) -> None:
        while True:
            try:
                linea = sys.stdin.readline()
            except (OSError, ValueError, KeyboardInterrupt):
                linea = ""
            self._bucle.call_soon_threadsafe(self._cola.put_nowait, linea.rstrip("\r\n") if linea else None)
            if not linea:
                return

    async def leer(self) -> str | None:
        """Devuelve la siguiente línea, o None si se cerró la entrada."""
        return await self._cola.get()


def construir_analizador() -> argparse.ArgumentParser:
    analizador = argparse.ArgumentParser(description="Chat con el asistente de ventas del autolavado (LLM local + MCP).")
    analizador.add_argument("--config", help="Ruta de config.json (por defecto, el de la raíz del proyecto)")
    analizador.add_argument("--mcp-url", dest="mcp_url", help="URL del servidor MCP, por ejemplo http://127.0.0.1:8000/mcp")
    analizador.add_argument("--ollama-url", dest="llm_base_url", help="URL base del LLM, por ejemplo http://localhost:11434")
    analizador.add_argument("--chat-path", dest="llm_chat_path", help="Ruta del endpoint de chat, por ejemplo /api/chat")
    analizador.add_argument("--modelo", dest="llm_model", help="Nombre del modelo local, por ejemplo qwen2.5:7b")
    analizador.add_argument("--temperatura", dest="llm_temperature")
    analizador.add_argument("--num-ctx", dest="llm_num_ctx", help="Tamaño de la ventana de contexto en tokens")
    analizador.add_argument("--max-iteraciones", dest="chat_max_iteraciones")
    analizador.add_argument("--turnos-historial", dest="chat_turnos_historial",
                            help="Cuántas preguntas anteriores se le reenvían al modelo (por defecto 1)")
    analizador.add_argument("--detalle", action="store_true", help="Muestra extractos de los cuerpos JSON enviados y recibidos del LLM")
    return analizador


async def ejecutar(args: dict, config: Configuracion, consola: Consola) -> int:
    consola.imprimir("=" * 72)
    consola.imprimir(" Asistente de ventas del autolavado  (LLM local + MCP)")
    consola.imprimir("=" * 72)
    mostrar_configuracion(config, consola)

    llm = ClienteOllama(config.llm_base_url, config.llm_chat_path, config.llm_model, config.llm_temperature, config.llm_num_ctx)
    mcp = ConexionMCP(config.mcp_url)
    chat = Chat(config, consola, llm, mcp, detalle=bool(args.get("detalle")))
    try:
        consola.imprimir("\nConectando al servidor MCP...")
        try:
            await mcp.conectar()
            await chat.descubrir()
        except ErrorMCP as e:
            consola.imprimir(f"\nERROR: {e}")
            return 1
        if config.llm_provider.lower() == "ollama":
            try:
                await llm.comprobar()
            except ErrorLLM as e:
                consola.imprimir(f"\nERROR: {e}")
                return 1

        lector = LectorDeTeclado()
        consola.imprimir("\nEscribe tu pregunta y presiona Enter. Comandos: /nueva  /herramientas  /config  /ayuda  /salir")

        while True:
            consola.imprimir()
            print("Usuario: ", end="", flush=True)
            entrada = await lector.leer()
            if entrada is None:               # se cerró la entrada (Ctrl+Z / Ctrl+D)
                print()
                break
            entrada = entrada.strip()
            if not entrada:
                continue

            comando = entrada.lower()
            if comando in ("/salir", "/exit", "/quit"):
                break
            if comando == "/ayuda":
                consola.imprimir(AYUDA)
                continue
            if comando == "/config":
                mostrar_configuracion(config, consola)
                continue
            if comando == "/nueva":
                chat.reiniciar()
                consola.imprimir("Conversación nueva: se borró el historial.")
                continue
            if comando == "/herramientas":
                try:
                    await chat.descubrir()
                except ErrorMCP as e:
                    consola.imprimir(f"ERROR: {e}")
                continue
            if comando.startswith("/"):
                consola.imprimir(f"No conozco el comando {entrada}. Escribe /ayuda para ver los disponibles.")
                continue

            try:
                respuesta = await chat.responder(entrada)
            except ErrorLLM as e:
                # La pregunta que no se pudo contestar se retira para no dejar el historial a medias.
                while chat.mensajes and chat.mensajes[-1].get("role") != "user":
                    chat.mensajes.pop()
                if chat.mensajes and chat.mensajes[-1].get("role") == "user":
                    chat.mensajes.pop()
                consola.imprimir(f"ERROR: {e}")
                continue
            consola.imprimir(f"Asistente: {respuesta}")
        consola.imprimir("Hasta luego.")
        return 0
    finally:
        await mcp.cerrar()
        await llm.cerrar()


def main(argv: list[str] | None = None) -> int:
    for flujo in (sys.stdout, sys.stderr):  # que un carácter raro nunca tumbe al programa al imprimir
        if hasattr(flujo, "reconfigure"):
            flujo.reconfigure(errors="replace")
    args = vars(construir_analizador().parse_args(argv))
    try:
        config = cargar_configuracion(args, archivo=args.get("config"))
    except ErrorConfiguracion as e:
        print(f"Error de configuración: {e}", file=sys.stderr)
        return 2
    consola = Consola()
    try:
        return asyncio.run(ejecutar(args, config, consola))
    except KeyboardInterrupt:
        print("\nInterrumpido por el usuario.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
