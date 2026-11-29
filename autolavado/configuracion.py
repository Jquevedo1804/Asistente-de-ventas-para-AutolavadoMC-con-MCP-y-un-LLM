"""Configuración compartida por el servidor MCP y el cliente de chat.

Precedencia (de mayor a menor):
    argumentos de línea de comandos > variables de entorno > config.json > valores por defecto

Cada valor recuerda de dónde salió, para poder mostrarlo al arrancar.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

# Carpeta raíz del proyecto (la que contiene a la carpeta "autolavado").
RAIZ_PROYECTO = Path(__file__).resolve().parent.parent

ARCHIVO_CONFIG_POR_DEFECTO = "config.json"
VARIABLE_ARCHIVO_CONFIG = "AUTOLAVADO_CONFIG"

# clave interna -> (seccion y clave en config.json, valor por defecto, tipo, variable de entorno)
_DEFINICION: dict[str, tuple[tuple[str, str], Any, type, str | None]] = {
    "mcp_host": (("mcp", "host"), "127.0.0.1", str, "MCP_HOST"),
    "mcp_port": (("mcp", "port"), 8000, int, "MCP_PORT"),
    "mcp_path": (("mcp", "path"), "/mcp", str, "MCP_PATH"),
    "mcp_url": (("mcp", "url"), None, str, "MCP_URL"),
    "llm_provider": (("llm", "provider"), "ollama", str, None),
    "llm_base_url": (("llm", "baseUrl"), "http://localhost:11434", str, "OLLAMA_BASE_URL"),
    "llm_chat_path": (("llm", "chatPath"), "/api/chat", str, "OLLAMA_CHAT_PATH"),
    "llm_model": (("llm", "model"), "qwen2.5:7b", str, "OLLAMA_MODEL"),
    "llm_temperature": (("llm", "temperature"), 0.1, float, None),
    "llm_num_ctx": (("llm", "numCtx"), 8192, int, None),
    "datos_excel": (("datos", "excel"), "datos/*.xlsx", str, "EXCEL_PATH"),
    "datos_moneda": (("datos", "moneda"), "MXN", str, None),
    "datos_glosario": (("datos", "glosario"), "datos/glosario.json", str, None),
    "chat_max_iteraciones": (("chat", "maxIteraciones"), 6, int, None),
    "chat_turnos_historial": (("chat", "turnosHistorial"), 1, int, None),
}

ORIGEN_DEFECTO = "valor por defecto"


class ErrorConfiguracion(Exception):
    """La configuración no se pudo leer o trae un valor inválido."""


@dataclass
class Configuracion:
    mcp_host: str
    mcp_port: int
    mcp_path: str
    mcp_url: str
    llm_provider: str
    llm_base_url: str
    llm_chat_path: str
    llm_model: str
    llm_temperature: float
    llm_num_ctx: int
    datos_excel: str
    datos_moneda: str
    datos_glosario: str
    chat_max_iteraciones: int
    chat_turnos_historial: int
    origenes: dict[str, str] = field(default_factory=dict)
    archivo_config: str | None = None

    @property
    def llm_url_chat(self) -> str:
        """URL completa del endpoint de chat del LLM."""
        return self.llm_base_url.rstrip("/") + "/" + self.llm_chat_path.lstrip("/")

    @property
    def url_escucha(self) -> str:
        """URL donde el servidor MCP queda escuchando."""
        return f"http://{self.mcp_host}:{self.mcp_port}{self.mcp_path}"

    def ruta_absoluta(self, ruta: str) -> Path:
        """Las rutas relativas se resuelven contra la raíz del proyecto."""
        p = Path(ruta).expanduser()
        return p if p.is_absolute() else RAIZ_PROYECTO / p

    def lineas(self, claves: list[str]) -> list[str]:
        """Líneas legibles 'clave: valor (origen)' para mostrar al arrancar."""
        etiquetas = {clave: f"{seccion}.{nombre}" for clave, ((seccion, nombre), *_resto) in _DEFINICION.items()}
        ancho = max(len(etiquetas[c]) for c in claves)
        return [f"{etiquetas[c].ljust(ancho)} = {getattr(self, c)}   [{self.origenes.get(c, ORIGEN_DEFECTO)}]" for c in claves]


def _convertir(clave: str, valor: Any, tipo: type, origen: str) -> Any:
    try:
        if tipo is int:
            if isinstance(valor, bool):
                raise ValueError
            return int(str(valor).strip())
        if tipo is float:
            return float(str(valor).strip().replace(",", "."))
        return str(valor).strip()
    except (TypeError, ValueError):
        raise ErrorConfiguracion(
            f"El valor de '{clave}' ({valor!r}, tomado de {origen}) no es válido: se esperaba un "
            f"{'número entero' if tipo is int else 'número'}."
        ) from None


def _leer_archivo(ruta: Path) -> dict:
    try:
        with open(ruta, encoding="utf-8-sig") as f:
            contenido = json.load(f)
    except json.JSONDecodeError as e:
        raise ErrorConfiguracion(f"El archivo de configuración {ruta} no es JSON válido: {e}") from None
    except OSError as e:
        raise ErrorConfiguracion(f"No se pudo leer el archivo de configuración {ruta}: {e}") from None
    if not isinstance(contenido, dict):
        raise ErrorConfiguracion(f"El archivo de configuración {ruta} debe contener un objeto JSON.")
    return contenido


def cargar_configuracion(
    argumentos: Mapping[str, Any] | None = None,
    entorno: Mapping[str, str] | None = None,
    archivo: str | os.PathLike | None = None,
) -> Configuracion:
    """Arma la configuración efectiva aplicando la precedencia documentada.

    argumentos: valores de línea de comandos ya separados, con las claves internas
                (mcp_host, llm_model, ...). Los que valgan None se ignoran.
    entorno:    variables de entorno (por defecto os.environ).
    archivo:    ruta de config.json; si no se da, se usa AUTOLAVADO_CONFIG o config.json
                en la raíz del proyecto. Que no exista no es error: se usan los valores por defecto.
    """
    argumentos = dict(argumentos or {})
    entorno = os.environ if entorno is None else entorno

    explicito = archivo or entorno.get(VARIABLE_ARCHIVO_CONFIG)
    ruta_config = Path(explicito).expanduser() if explicito else RAIZ_PROYECTO / ARCHIVO_CONFIG_POR_DEFECTO
    if not ruta_config.is_absolute():
        ruta_config = RAIZ_PROYECTO / ruta_config
    del_archivo: dict = {}
    if ruta_config.exists():
        del_archivo = _leer_archivo(ruta_config)
    elif explicito:
        raise ErrorConfiguracion(f"No existe el archivo de configuración indicado: {ruta_config}")

    valores: dict[str, Any] = {}
    origenes: dict[str, str] = {}
    for clave, ((seccion, nombre), defecto, tipo, variable) in _DEFINICION.items():
        valor, origen = defecto, ORIGEN_DEFECTO
        en_seccion = del_archivo.get(seccion)
        if isinstance(en_seccion, dict) and en_seccion.get(nombre) not in (None, ""):
            valor, origen = en_seccion[nombre], f"{ruta_config.name}"
        if variable and entorno.get(variable, "").strip():
            valor, origen = entorno[variable], f"variable de entorno {variable}"
        if argumentos.get(clave) not in (None, ""):
            valor, origen = argumentos[clave], "argumento de línea de comandos"
        valores[clave] = None if valor is None else _convertir(clave, valor, tipo, origen)
        origenes[clave] = origen

    if not valores["mcp_path"].startswith("/"):
        valores["mcp_path"] = "/" + valores["mcp_path"]
    if not 1 <= valores["mcp_port"] <= 65535:
        raise ErrorConfiguracion(f"El puerto MCP debe estar entre 1 y 65535 (llegó {valores['mcp_port']}).")
    if valores["chat_max_iteraciones"] < 1:
        raise ErrorConfiguracion("chat.maxIteraciones debe ser al menos 1.")
    if valores["chat_turnos_historial"] < 0:
        raise ErrorConfiguracion("chat.turnosHistorial no puede ser negativo (0 = cada pregunta empieza sin historial).")

    # Si nadie dio la URL del cliente, se deduce de host/puerto/ruta del servidor.
    # 0.0.0.0 significa "todas las interfaces" y no sirve como destino: se usa 127.0.0.1.
    if valores["mcp_url"] is None:
        host = "127.0.0.1" if valores["mcp_host"] in ("0.0.0.0", "::") else valores["mcp_host"]
        valores["mcp_url"] = f"http://{host}:{valores['mcp_port']}{valores['mcp_path']}"
        origenes["mcp_url"] = "deducida de mcp.host, mcp.port y mcp.path"

    return Configuracion(**valores, origenes=origenes, archivo_config=str(ruta_config) if ruta_config.exists() else None)
