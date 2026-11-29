"""Interfaz web local para ver cómo funciona el asistente del autolavado.

Ejecución:
    python -m autolavado.web [--puerto 8765] [--no-abrir] [--config ARCHIVO]
"""
from __future__ import annotations

import argparse
import ast
import asyncio
import collections
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx

from .chat import Chat, ConexionMCP, Consola, ErrorMCP, convertir_herramienta
from .cliente_ollama import ClienteOllama, ErrorLLM
from .configuracion import RAIZ_PROYECTO, Configuracion, ErrorConfiguracion, cargar_configuracion

CARPETA_WEB = Path(__file__).resolve().parent / "web_static"
PUERTO_POR_DEFECTO = 8765
EXTENSIONES_CODIGO = {".py", ".md", ".json", ".txt"}
CARPETAS_EXCLUIDAS = {".venv", "__pycache__", ".pytest_cache", "graphify-out", ".git", "evidencias/real"}


# --------------------------------------------------------------------------------------
# Utilidades
# --------------------------------------------------------------------------------------

def seguro(valor):
    """Copia del valor en JSON puro (también congela el estado: lo que luego cambie no altera el evento)."""
    return json.loads(json.dumps(valor, ensure_ascii=False, default=str))


class Bucle:
    """Un bucle asyncio en un hilo aparte, donde corren las conexiones MCP y las llamadas al LLM."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True, name="bucle-asyncio").start()

    def correr(self, corrutina, timeout: float | None = None):
        return asyncio.run_coroutine_threadsafe(corrutina, self.loop).result(timeout)

    def lanzar(self, corrutina) -> None:
        asyncio.run_coroutine_threadsafe(corrutina, self.loop)


class Trabajo:
    """Una pregunta al chat en curso: lista de eventos que el navegador va leyendo."""

    def __init__(self, pregunta: str) -> None:
        self.id = uuid.uuid4().hex[:8]
        self.pregunta = pregunta
        self.eventos: list[dict] = []
        self.terminado = False
        self._cerrojo = threading.Lock()
        self._t0 = time.time()

    def emitir(self, tipo: str, **datos) -> None:
        with self._cerrojo:
            self.eventos.append({"i": len(self.eventos), "t": round(time.time() - self._t0, 3), "tipo": tipo, **seguro(datos)})

    def desde(self, n: int) -> list[dict]:
        with self._cerrojo:
            return self.eventos[n:]


class ConsolaWeb(Consola):
    """Consola que no imprime: solo rescata las notas útiles del chat (recortes de historial, reintentos)."""

    def __init__(self, trabajo: Trabajo) -> None:
        super().__init__()
        self.trabajo = trabajo

    def imprimir(self, texto: str = "") -> None:
        t = texto.strip()
        if t.startswith("[CHAT]") or "No se llamó al servidor" in t or "no devolvió texto" in t:
            self.trabajo.emitir("nota", texto=t)


class Estado:
    """Todo lo que vive mientras corre la interfaz."""

    def __init__(self, archivo_config: str | None) -> None:
        self.archivo_config = archivo_config
        self.bucle = Bucle()
        self.mensajes: list[dict] | None = None          # historial de la conversación del chat
        self.caracteres_por_token: float | None = None
        self.trabajos: dict[str, Trabajo] = {}
        self.ocupado = threading.Lock()
        self.proceso_mcp: subprocess.Popen | None = None
        self.log_mcp: collections.deque[str] = collections.deque(maxlen=400)

    def config(self) -> Configuracion:
        return cargar_configuracion({}, archivo=self.archivo_config)


# --------------------------------------------------------------------------------------
# Operaciones (corren en el bucle asyncio)
# --------------------------------------------------------------------------------------

def jsonrpc_equivalente(nombre: str, argumentos: dict) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": nombre, "arguments": argumentos}}


def describir_herramienta(h) -> dict:
    return {"name": h.name, "description": h.description or "", "schema": seguro(dict(h.input_schema or {})),
            "ollama": seguro(convertir_herramienta(h))}


async def op_herramientas(config: Configuracion) -> list[dict]:
    mcp = ConexionMCP(config.mcp_url)
    try:
        await mcp.conectar()
        return [describir_herramienta(h) for h in await mcp.descubrir_herramientas()]
    finally:
        await mcp.cerrar()


async def op_llamar(config: Configuracion, nombre: str, argumentos: dict) -> dict:
    mcp = ConexionMCP(config.mcp_url)
    try:
        await mcp.conectar()
        t0 = time.perf_counter()
        texto, es_error = await mcp.llamar_herramienta(nombre, argumentos)
        return {"name": nombre, "arguments": argumentos, "text": texto, "is_error": es_error,
                "ms": round((time.perf_counter() - t0) * 1000), "url": config.mcp_url,
                "jsonrpc": jsonrpc_equivalente(nombre, argumentos)}
    finally:
        await mcp.cerrar()


async def op_estado(config: Configuracion) -> dict:
    resultado: dict = {"mcp": {"url": config.mcp_url, "ok": False, "tools": 0, "error": None},
                       "llm": {"url": config.llm_url_chat, "base": config.llm_base_url, "model": config.llm_model, "ok": False,
                               "model_ok": False, "models": [], "error": None}}
    mcp = ConexionMCP(config.mcp_url)
    try:
        await asyncio.wait_for(mcp.conectar(), timeout=6)
        resultado["mcp"]["tools"] = len(await mcp.descubrir_herramientas())
        resultado["mcp"]["ok"] = True
    except Exception as e:  # noqa: BLE001 - se muestra tal cual en la interfaz
        resultado["mcp"]["error"] = str(e)
    finally:
        await mcp.cerrar()
    try:
        async with httpx.AsyncClient(timeout=4.0) as http:
            r = await http.get(config.llm_base_url.rstrip("/") + "/api/tags")
            r.raise_for_status()
            nombres = [m.get("name", "") for m in r.json().get("models", [])]
        resultado["llm"]["ok"] = True
        resultado["llm"]["models"] = nombres
        resultado["llm"]["model_ok"] = config.llm_model in nombres or config.llm_model + ":latest" in nombres
    except Exception as e:  # noqa: BLE001
        resultado["llm"]["error"] = f"{type(e).__name__}: {e}"
    return resultado


async def op_chat(estado: Estado, trabajo: Trabajo) -> None:
    """Envoltorio: pase lo que pase, el trabajo se marca terminado y el candado `ocupado` se libera."""
    try:
        await _op_chat(estado, trabajo)
    except Exception as e:  # noqa: BLE001
        trabajo.emitir("error", mensaje=f"Error inesperado: {type(e).__name__}: {e}")
    finally:
        trabajo.terminado = True
        estado.ocupado.release()


async def _op_chat(estado: Estado, trabajo: Trabajo) -> None:
    """Una pregunta completa, con el mismo ciclo de siempre (Chat.responder) y todo registrado."""
    pregunta = trabajo.pregunta
    try:
        config = estado.config()
    except ErrorConfiguracion as e:
        trabajo.emitir("error", mensaje=f"Error de configuración: {e}")
        return
    llm = ClienteOllama(config.llm_base_url, config.llm_chat_path, config.llm_model, config.llm_temperature, config.llm_num_ctx)
    mcp = ConexionMCP(config.mcp_url)
    chat = Chat(config, ConsolaWeb(trabajo), llm, mcp)
    if estado.mensajes is not None:
        chat.mensajes = estado.mensajes
    if estado.caracteres_por_token:
        chat.caracteres_por_token = estado.caracteres_por_token

    # ---- registro de lo que pasa por el cliente del LLM y por la conexión MCP -----------------
    original_chat, original_llamar = llm.chat, mcp.llamar_herramienta
    contador = {"llm": 0, "tool": 0}

    async def chat_registrado(mensajes, herramientas):
        contador["llm"] += 1
        n = contador["llm"]
        cuerpo = llm.construir_cuerpo(mensajes, herramientas)
        trabajo.emitir("llm_request", n=n, url=llm.url_chat, body=cuerpo)
        t0 = time.perf_counter()
        try:
            respuesta = await original_chat(mensajes, herramientas)
        except Exception as e:
            trabajo.emitir("llm_error", n=n, mensaje=str(e), ms=round((time.perf_counter() - t0) * 1000))
            raise
        trabajo.emitir("llm_response", n=n, url=llm.url_chat, ms=round((time.perf_counter() - t0) * 1000), body=respuesta)
        return respuesta

    async def llamar_registrado(nombre, argumentos):
        contador["tool"] += 1
        n = contador["tool"]
        trabajo.emitir("tool_call", n=n, name=nombre, arguments=argumentos, url=config.mcp_url,
                       jsonrpc=jsonrpc_equivalente(nombre, argumentos))
        t0 = time.perf_counter()
        try:
            texto, es_error = await original_llamar(nombre, argumentos)
        except ErrorMCP as e:
            trabajo.emitir("tool_result", n=n, name=nombre, text=str(e), is_error=True, transporte=True,
                           ms=round((time.perf_counter() - t0) * 1000))
            raise
        trabajo.emitir("tool_result", n=n, name=nombre, text=texto, is_error=es_error, transporte=False,
                       ms=round((time.perf_counter() - t0) * 1000))
        return texto, es_error

    llm.chat = chat_registrado
    mcp.llamar_herramienta = llamar_registrado

    trabajo.emitir("inicio", pregunta=pregunta, modelo=config.llm_model, historial=len(chat.mensajes))
    try:
        await mcp.conectar()
        await chat.descubrir()
        if config.llm_provider.lower() == "ollama":
            await llm.comprobar()
        respuesta = await chat.responder(pregunta)
        trabajo.emitir("final", texto=respuesta)
    except ErrorMCP as e:
        trabajo.emitir("error", mensaje=str(e))
    except ErrorLLM as e:
        # Igual que en la consola: la pregunta que no se pudo contestar se retira del historial.
        while chat.mensajes and chat.mensajes[-1].get("role") != "user":
            chat.mensajes.pop()
        if chat.mensajes and chat.mensajes[-1].get("role") == "user":
            chat.mensajes.pop()
        trabajo.emitir("error", mensaje=str(e))
    except Exception as e:  # noqa: BLE001
        trabajo.emitir("error", mensaje=f"Error inesperado: {type(e).__name__}: {e}")
    finally:
        estado.mensajes = chat.mensajes
        estado.caracteres_por_token = chat.caracteres_por_token
        await mcp.cerrar()
        await llm.cerrar()


# --------------------------------------------------------------------------------------
# Servidor MCP lanzado desde la interfaz (opcional)
# --------------------------------------------------------------------------------------

def iniciar_mcp(estado: Estado) -> dict:
    if estado.proceso_mcp and estado.proceso_mcp.poll() is None:
        return {"ok": True, "mensaje": "El servidor MCP ya fue iniciado desde esta interfaz."}
    entorno = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"}
    argumentos = [sys.executable, "-m", "autolavado.servidor_mcp"]
    if estado.archivo_config:
        argumentos += ["--config", estado.archivo_config]
    banderas = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    estado.log_mcp.clear()
    estado.proceso_mcp = subprocess.Popen(argumentos, cwd=RAIZ_PROYECTO, env=entorno, stdout=subprocess.PIPE,
                                          stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                                          creationflags=banderas)

    def leer(proceso: subprocess.Popen) -> None:
        for linea in proceso.stdout:  # type: ignore[union-attr]
            estado.log_mcp.append(linea.rstrip("\n"))
        estado.log_mcp.append(f"[proceso terminado con código {proceso.wait()}]")

    threading.Thread(target=leer, args=(estado.proceso_mcp,), daemon=True).start()
    return {"ok": True, "mensaje": "Servidor MCP iniciándose…"}


def _ejecutar(args: list[str], timeout: float = 10) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _pid_escuchando(puerto: int) -> int | None:
    for linea in _ejecutar(["netstat", "-ano", "-p", "TCP"]).splitlines():
        partes = linea.split()
        if len(partes) >= 5 and partes[3].upper() == "LISTENING" and partes[1].rsplit(":", 1)[-1] == str(puerto):
            return int(partes[4])
    return None


def detener_mcp(estado: Estado) -> dict:
    """Apaga el servidor MCP: el que lanzó esta interfaz o, si no, el que escucha en el puerto configurado
    (solo si de verdad es autolavado.servidor_mcp: nunca se mata un proceso ajeno)."""
    if estado.proceso_mcp and estado.proceso_mcp.poll() is None:
        estado.proceso_mcp.terminate()
        return {"ok": True, "mensaje": "Servidor MCP apagado."}
    if sys.platform != "win32":
        return {"ok": False, "mensaje": "Apágalo desde la terminal donde lo iniciaste (Ctrl+C)."}
    puerto = estado.config().mcp_port
    pid = _pid_escuchando(puerto)
    if pid is None:
        return {"ok": False, "mensaje": f"No hay ningún servidor escuchando en el puerto {puerto}."}
    comando = _ejecutar(["powershell", "-NoProfile", "-Command", f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"])
    if "servidor_mcp" not in comando:
        return {"ok": False, "mensaje": f"El puerto {puerto} lo usa otro programa (PID {pid}); no se apagó."}
    _ejecutar(["taskkill", "/PID", str(pid), "/T", "/F"])
    return {"ok": True, "mensaje": "Servidor MCP apagado."}


def iniciar_llm() -> dict:
    ejecutable = shutil.which("ollama")
    if not ejecutable:
        return {"ok": False, "mensaje": "No se encontró el comando `ollama`. Abre la aplicación de Ollama manualmente."}
    banderas = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    subprocess.Popen([ejecutable, "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                     creationflags=banderas)
    return {"ok": True, "mensaje": "Ollama iniciándose…"}


def detener_llm(config: Configuracion) -> dict:
    """Descarga el modelo de la memoria y cierra Ollama (la aplicación de la bandeja y el servicio)."""
    try:
        httpx.post(config.llm_base_url.rstrip("/") + "/api/generate", json={"model": config.llm_model, "keep_alive": 0}, timeout=5.0)
    except httpx.HTTPError:
        pass
    if sys.platform != "win32":
        _ejecutar(["pkill", "-f", "ollama"])
    else:
        for imagen in ("ollama app.exe", "ollama.exe"):      # primero la app de la bandeja: si no, reinicia el servicio
            _ejecutar(["taskkill", "/IM", imagen, "/T", "/F"])
    return {"ok": True, "mensaje": "Ollama apagado."}


# --------------------------------------------------------------------------------------
# Código fuente y esquema de funciones
# --------------------------------------------------------------------------------------

def _excluido(ruta: Path) -> bool:
    relativa = ruta.relative_to(RAIZ_PROYECTO).as_posix()
    return any(relativa == e or relativa.startswith(e + "/") or f"/{e}/" in f"/{relativa}/" for e in CARPETAS_EXCLUIDAS)


def listar_archivos() -> list[dict]:
    archivos = []
    for ruta in sorted(RAIZ_PROYECTO.rglob("*")):
        if ruta.is_file() and ruta.suffix in EXTENSIONES_CODIGO and not _excluido(ruta):
            relativa = ruta.relative_to(RAIZ_PROYECTO).as_posix()
            if relativa.count("/") <= 2 and ruta.stat().st_size < 600_000:
                archivos.append({"ruta": relativa, "bytes": ruta.stat().st_size})
    return archivos


def esquema_python(codigo: str) -> list[dict]:
    """Clases y funciones de un módulo con su primera línea de documentación y su número de línea."""
    try:
        arbol = ast.parse(codigo)
    except SyntaxError:
        return []

    def resumen(nodo) -> str:
        doc = ast.get_docstring(nodo) or ""
        return doc.strip().splitlines()[0] if doc.strip() else ""

    elementos = []
    for nodo in arbol.body:
        if isinstance(nodo, (ast.FunctionDef, ast.AsyncFunctionDef)):
            elementos.append({"tipo": "async def" if isinstance(nodo, ast.AsyncFunctionDef) else "def", "nombre": nodo.name,
                              "linea": nodo.lineno, "fin": nodo.end_lineno, "doc": resumen(nodo), "hijos": []})
        elif isinstance(nodo, ast.ClassDef):
            hijos = [{"tipo": "async def" if isinstance(m, ast.AsyncFunctionDef) else "def", "nombre": m.name, "linea": m.lineno,
                      "fin": m.end_lineno, "doc": resumen(m)}
                     for m in nodo.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
            elementos.append({"tipo": "class", "nombre": nodo.name, "linea": nodo.lineno, "fin": nodo.end_lineno,
                              "doc": resumen(nodo), "hijos": hijos})
    return elementos


def leer_fuente(relativa: str) -> dict | None:
    ruta = (RAIZ_PROYECTO / relativa).resolve()
    try:
        ruta.relative_to(RAIZ_PROYECTO)
    except ValueError:
        return None
    if not ruta.is_file() or ruta.suffix not in EXTENSIONES_CODIGO or _excluido(ruta):
        return None
    contenido = ruta.read_text(encoding="utf-8", errors="replace")
    return {"ruta": ruta.relative_to(RAIZ_PROYECTO).as_posix(), "contenido": contenido, "lineas": contenido.count("\n") + 1,
            "esquema": esquema_python(contenido) if ruta.suffix == ".py" else []}


def resumen_grafo() -> dict | None:
    """Comunidades y nodos más conectados del grafo de graphify (si existe graphify-out/graph.json)."""
    ruta = RAIZ_PROYECTO / "graphify-out" / "graph.json"
    if not ruta.exists():
        return None
    g = json.loads(ruta.read_text(encoding="utf-8"))
    comunidades: dict = {}
    grado: collections.Counter = collections.Counter()
    for arista in g.get("links", []):
        grado[arista["source"]] += 1
        grado[arista["target"]] += 1
    etiquetas = {}
    for n in g["nodes"]:
        etiquetas[n["id"]] = n
        c = comunidades.setdefault(n.get("community"), {"id": n.get("community"), "nombre": n.get("community_name") or f"Comunidad {n.get('community')}",
                                                         "nodos": 0, "archivos": collections.Counter(), "principales": []})
        c["nodos"] += 1
        if n.get("source_file"):
            c["archivos"][n["source_file"]] += 1
    for nid, d in grado.most_common(400):
        n = etiquetas.get(nid)
        if n and n.get("file_type") == "code":
            c = comunidades[n.get("community")]
            if len(c["principales"]) < 6:
                c["principales"].append({"nombre": n["label"], "archivo": n.get("source_file"), "ubicacion": n.get("source_location"), "conexiones": d})
    salida = []
    for c in sorted(comunidades.values(), key=lambda c: -c["nodos"]):
        c["archivos"] = [a for a, _ in c["archivos"].most_common(4)]
        salida.append(c)
    return {"nodos": len(g["nodes"]), "aristas": len(g.get("links", [])), "comunidades": salida}


# --------------------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------------------

TIPOS = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".png": "image/png"}


def crear_manejador(estado: Estado, puerto: int):
    permitidos = {f"127.0.0.1:{puerto}", f"localhost:{puerto}", f"[::1]:{puerto}"}

    class Manejador(BaseHTTPRequestHandler):
        server_version = "AutolavadoWeb/1.0"

        def log_message(self, formato, *args):  # silencioso: la interfaz ya muestra lo importante
            pass

        # ---- respuestas -----------------------------------------------------------------
        def _enviar(self, codigo: int, cuerpo: bytes, tipo: str) -> None:
            self.send_response(codigo)
            self.send_header("Content-Type", tipo)
            self.send_header("Content-Length", str(len(cuerpo)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(cuerpo)

        def _json(self, datos, codigo: int = 200) -> None:
            self._enviar(codigo, json.dumps(datos, ensure_ascii=False, default=str).encode("utf-8"), "application/json; charset=utf-8")

        def _local(self) -> bool:
            """Protege contra páginas externas que intenten usar esta interfaz (DNS rebinding / CSRF)."""
            if self.headers.get("Host", "") not in permitidos:
                self._json({"error": "Host no permitido."}, 403)
                return False
            origen = self.headers.get("Origin")
            if origen and urlparse(origen).netloc not in permitidos:
                self._json({"error": "Origen no permitido."}, 403)
                return False
            return True

        def _cuerpo_json(self) -> dict:
            largo = int(self.headers.get("Content-Length") or 0)
            if largo > 1_000_000:
                return {}
            try:
                datos = json.loads(self.rfile.read(largo) or b"{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                return {}
            return datos if isinstance(datos, dict) else {}

        # ---- GET ------------------------------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802
            if not self._local():
                return
            url = urlparse(self.path)
            consulta = parse_qs(url.query)
            ruta = url.path
            try:
                if ruta in ("/", "/index.html"):
                    return self._enviar(200, (CARPETA_WEB / "index.html").read_bytes(), TIPOS[".html"])
                if ruta == "/logo.png":
                    return self._enviar(200, (CARPETA_WEB / "logo.png").read_bytes(), TIPOS[".png"])
                if ruta == "/grafo":
                    pagina = RAIZ_PROYECTO / "graphify-out" / "graph.html"
                    if pagina.exists():
                        return self._enviar(200, pagina.read_bytes(), TIPOS[".html"])
                    return self._enviar(404, "Aún no existe graphify-out/graph.html (ejecuta /graphify).".encode(), "text/plain; charset=utf-8")
                if ruta == "/api/estado":
                    return self._json(estado.bucle.correr(op_estado(estado.config()), 20))
                if ruta == "/api/config":
                    c = estado.config()
                    return self._json({"archivo": c.archivo_config, "valores": {k: getattr(c, k) for k in c.origenes},
                                       "origenes": c.origenes, "url_chat_llm": c.llm_url_chat})
                if ruta == "/api/herramientas":
                    return self._json(estado.bucle.correr(op_herramientas(estado.config()), 30))
                if ruta == "/api/archivos":
                    return self._json(listar_archivos())
                if ruta == "/api/fuente":
                    datos = leer_fuente((consulta.get("archivo") or [""])[0])
                    return self._json(datos) if datos else self._json({"error": "Archivo no disponible."}, 404)
                if ruta == "/api/grafo":
                    return self._json(resumen_grafo() or {"comunidades": []})
                if ruta == "/api/mcp/log":
                    corriendo = bool(estado.proceso_mcp and estado.proceso_mcp.poll() is None)
                    return self._json({"corriendo": corriendo, "lineas": list(estado.log_mcp)})
                if ruta == "/api/historial":
                    return self._json({"mensajes": estado.mensajes or []})
                if ruta.startswith("/api/trabajo/"):
                    trabajo = estado.trabajos.get(ruta.rsplit("/", 1)[1])
                    if not trabajo:
                        return self._json({"error": "No existe ese trabajo."}, 404)
                    desde = int((consulta.get("desde") or ["0"])[0] or 0)
                    return self._json({"eventos": trabajo.desde(desde), "terminado": trabajo.terminado})
                return self._json({"error": "No encontrado."}, 404)
            except ErrorConfiguracion as e:
                return self._json({"error": f"Error de configuración: {e}"}, 500)
            except ErrorMCP as e:
                return self._json({"error": str(e)}, 502)
            except Exception as e:  # noqa: BLE001
                return self._json({"error": f"{type(e).__name__}: {e}"}, 500)

        # ---- POST -----------------------------------------------------------------------
        def do_POST(self) -> None:  # noqa: N802
            if not self._local():
                return
            ruta = urlparse(self.path).path
            datos = self._cuerpo_json()
            try:
                if ruta == "/api/chat":
                    pregunta = str(datos.get("pregunta", "")).strip()
                    if not pregunta:
                        return self._json({"error": "Escribe una pregunta."}, 400)
                    if not estado.ocupado.acquire(blocking=False):
                        return self._json({"error": "Todavía se está contestando la pregunta anterior."}, 409)
                    try:
                        trabajo = Trabajo(pregunta)
                        estado.trabajos[trabajo.id] = trabajo
                        estado.bucle.lanzar(op_chat(estado, trabajo))
                    except BaseException:
                        estado.ocupado.release()  # si no llegó a arrancar, op_chat no lo soltará
                        raise
                    return self._json({"id": trabajo.id})
                if ruta == "/api/reiniciar":
                    estado.mensajes = None
                    return self._json({"ok": True})
                if ruta == "/api/llamar":
                    nombre = str(datos.get("name", ""))
                    argumentos = datos.get("arguments") or {}
                    if not nombre or not isinstance(argumentos, dict):
                        return self._json({"error": "Falta el nombre de la herramienta o los argumentos no son un objeto."}, 400)
                    return self._json(estado.bucle.correr(op_llamar(estado.config(), nombre, argumentos), 150))
                if ruta == "/api/mcp/iniciar":
                    return self._json(iniciar_mcp(estado))
                if ruta == "/api/mcp/detener":
                    return self._json(detener_mcp(estado))
                if ruta == "/api/llm/iniciar":
                    return self._json(iniciar_llm())
                if ruta == "/api/llm/detener":
                    return self._json(detener_llm(estado.config()))
                return self._json({"error": "No encontrado."}, 404)
            except ErrorMCP as e:
                return self._json({"error": str(e)}, 502)
            except Exception as e:  # noqa: BLE001
                return self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    return Manejador


def main(argv: list[str] | None = None) -> int:
    analizador = argparse.ArgumentParser(description="Interfaz web local del asistente del autolavado.")
    analizador.add_argument("--puerto", type=int, default=PUERTO_POR_DEFECTO, help=f"Puerto de la interfaz (por defecto {PUERTO_POR_DEFECTO})")
    analizador.add_argument("--no-abrir", action="store_true", help="No abrir el navegador automáticamente")
    analizador.add_argument("--config", help="Ruta de config.json (por defecto, el de la raíz del proyecto)")
    args = analizador.parse_args(argv)
    for flujo in (sys.stdout, sys.stderr):
        if hasattr(flujo, "reconfigure"):
            flujo.reconfigure(errors="replace")

    estado = Estado(args.config)
    try:
        estado.config()
    except ErrorConfiguracion as e:
        print(f"Error de configuración: {e}", file=sys.stderr)
        return 2
    try:
        servidor = ThreadingHTTPServer(("127.0.0.1", args.puerto), crear_manejador(estado, args.puerto))
    except OSError as e:
        print(f"No se pudo abrir el puerto {args.puerto}: {e}. Usa --puerto con otro número.", file=sys.stderr)
        return 1
    url = f"http://127.0.0.1:{args.puerto}"
    print(f"Interfaz web del autolavado en {url}   (Ctrl+C para cerrar)")
    if not args.no_abrir:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        servidor.server_close()
        if estado.proceso_mcp and estado.proceso_mcp.poll() is None:
            estado.proceso_mcp.terminate()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
