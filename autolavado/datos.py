"""Lectura, unión y limpieza de los Excel de ventas.

Este módulo no sabe nada de MCP ni del LLM: recibe rutas y devuelve una tabla de pandas
limpia junto con un reporte de lo qué encontró. El periodo de los datos lo define
únicamente la columna FECHA; el nombre del archivo o de la hoja no se usa para nada.
"""
from __future__ import annotations

import datetime as dt
import glob
import json
import math
import re
import threading
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

# Columnas del Excel exportado por el punto de venta, en su orden original.
COLUMNAS_ESPERADAS = [
    "FECHA", "HORA", "NNOTA", "CLIENTE", "CLAVE", "NOMBRE", "COSTO",
    "CANTIDAD", "PRECIO", "SUBTOTAL", "TOTAL", "PAGO", "TVENTA",
]
# Sin estas no se puede analizar nada.
COLUMNAS_OBLIGATORIAS = ["FECHA", "HORA", "NNOTA", "CLAVE", "NOMBRE", "PRECIO", "TOTAL", "TVENTA"]
# Estas pueden faltar: se rellenan con un valor por defecto o se trabaja sin ellas.
CLIENTE_POR_DEFECTO = "Mostrador"
CANTIDAD_POR_DEFECTO = 1
# Una hoja "parece de ventas" si trae al menos estas columnas obligatorias; con menos se ignora.
MINIMO_COLUMNAS_PARA_SER_HOJA_DE_VENTAS = 3

SEPARADOR_CLAVE = " - "
SIN_VEHICULO = "(SIN VEHICULO)"


class ErrorDatos(Exception):
    """Los archivos de ventas no existen o no tienen el formato esperado."""


# --------------------------------------------------------------------------------------
# Lectura de valores sueltos
# --------------------------------------------------------------------------------------

def quitar_acentos(texto: str) -> str:
    descompuesto = unicodedata.normalize("NFD", texto)
    return "".join(c for c in descompuesto if unicodedata.category(c) != "Mn")


def colapsar_espacios(valor: Any) -> str | None:
    """Quita espacios al inicio y al final y deja uno solo entre palabras. Vacío -> None."""
    if _es_vacio(valor):
        return None
    texto = str(valor).replace(" ", " ").replace(" ", " ")
    texto = re.sub(r"\s+", " ", texto).strip()
    return texto or None


def normalizar_encabezado(valor: Any) -> str:
    """'  Fécha ' -> 'FECHA'. Sirve para reconocer columnas aunque vengan con otro formato."""
    texto = colapsar_espacios(valor) or ""
    return quitar_acentos(texto).upper()


def _es_vacio(valor: Any) -> bool:
    if valor is None or valor is pd.NaT:
        return True
    if isinstance(valor, float) and math.isnan(valor):
        return True
    if isinstance(valor, str) and not valor.strip():
        return True
    return False


_PATRON_HORA = re.compile(
    r"^(\d{1,2})[:.](\d{2})(?:[:.](\d{2}))?\s*(?:([ap])\s*\.?\s*m\s*\.?)?$"
)


def leer_hora(valor: Any) -> dt.time | None:
    """Convierte la hora del Excel a datetime.time.

    El formato real es texto en 12 horas con sufijo en español ('02:09:33 p. m.'), pero se
    aceptan también 'AM'/'PM', 'a.m.', espacios de no separación, 24 horas y celdas de hora
    de Excel. Si no se puede leer devuelve None (la fila se conserva sin hora).
    """
    if _es_vacio(valor):
        return None
    if isinstance(valor, dt.datetime):  # incluye pandas.Timestamp
        return valor.time().replace(microsecond=0)
    if isinstance(valor, dt.time):
        return valor.replace(microsecond=0)
    if isinstance(valor, dt.timedelta):
        segundos = int(valor.total_seconds())
        if 0 <= segundos < 86400:
            return dt.time(segundos // 3600, segundos % 3600 // 60, segundos % 60)
        return None
    if isinstance(valor, (int, float)) and not isinstance(valor, bool):
        # Excel guarda la hora como fracción de día (0.5 = 12:00).
        if 0 <= valor < 1:
            segundos = int(round(valor * 86400))
            segundos = min(segundos, 86399)
            return dt.time(segundos // 3600, segundos % 3600 // 60, segundos % 60)
        return None
    texto = (colapsar_espacios(valor) or "").lower()
    coincidencia = _PATRON_HORA.match(texto)
    if not coincidencia:
        return None
    hora, minuto = int(coincidencia.group(1)), int(coincidencia.group(2))
    segundo = int(coincidencia.group(3) or 0)
    sufijo = coincidencia.group(4)
    if sufijo and 1 <= hora <= 12:
        # 12:xx a. m. es medianoche y 12:xx p. m. es mediodía.
        hora = hora % 12 + (12 if sufijo == "p" else 0)
    if hora > 23 or minuto > 59 or segundo > 59:
        return None
    return dt.time(hora, minuto, segundo)


_FORMATOS_FECHA_TEXTO = ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%Y-%m-%d", "%d/%m/%y", "%d-%m-%y")


def leer_fecha(valor: Any) -> dt.date | None:
    """Convierte la fecha del Excel a datetime.date.

    Normalmente son fechas reales de Excel. Si llegan como texto se interpretan con el
    día primero (dd/mm/aaaa), que es como se escriben en México.
    """
    if _es_vacio(valor):
        return None
    if isinstance(valor, dt.datetime):
        return valor.date()
    if isinstance(valor, dt.date):
        return valor
    if isinstance(valor, (int, float)) and not isinstance(valor, bool):
        # Número de serie de Excel (días desde 1899-12-30). Solo rangos razonables.
        if 20000 <= valor <= 80000:
            return (dt.datetime(1899, 12, 30) + dt.timedelta(days=float(valor))).date()
        return None
    texto = (colapsar_espacios(valor) or "").split(" ")[0]
    for formato in _FORMATOS_FECHA_TEXTO:
        try:
            return dt.datetime.strptime(texto, formato).date()
        except ValueError:
            continue
    return None


def leer_importe(valor: Any) -> float | None:
    """Acepta enteros, decimales y texto como '$1,250.50'. Vacío o ilegible -> None."""
    if _es_vacio(valor) or isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)):
        return float(valor)
    texto = str(valor).replace("$", "").replace(" ", "").replace(" ", "")
    texto = re.sub(r"(?i)mxn|usd|pesos", "", texto)
    if "," in texto and "." in texto:
        texto = texto.replace(",", "")          # 1,250.50
    elif "," in texto:
        partes = texto.split(",")
        # '1,250' es separador de miles; '12,5' es coma decimal.
        texto = "".join(partes) if all(len(p) == 3 for p in partes[1:]) else texto.replace(",", ".")
    try:
        numero = float(texto)
    except ValueError:
        return None
    return None if math.isnan(numero) or math.isinf(numero) else numero


def leer_entero(valor: Any) -> int | None:
    numero = leer_importe(valor)
    if numero is None or numero != int(numero):
        return None
    return int(numero)


def separar_clave(clave: str) -> tuple[str, str | None]:
    """'PAQUETE 3 - C. CHICA' -> ('PAQUETE 3', 'C. CHICA'). Sin ' - ' -> (clave, None)."""
    if SEPARADOR_CLAVE in clave:
        paquete, vehiculo = clave.split(SEPARADOR_CLAVE, 1)
        return paquete.strip(), vehiculo.strip() or None
    return clave.strip(), None


# --------------------------------------------------------------------------------------
# Limpieza de una hoja
# --------------------------------------------------------------------------------------

def limpiar_tabla(cruda: pd.DataFrame, archivo: str = "", hoja: str = "") -> tuple[pd.DataFrame, dict]:
    """Limpia una hoja ya leída. Devuelve (tabla_limpia, conteos).

    Lanza ErrorDatos si falta una columna obligatoria, diciendo cuál, donde y qué encontró.
    """
    cruda = cruda.copy()
    cruda.columns = [normalizar_encabezado(c) for c in cruda.columns]
    encontradas = [c for c in cruda.columns if c]
    faltantes = [c for c in COLUMNAS_OBLIGATORIAS if c not in encontradas]
    if faltantes:
        raise ErrorDatos(
            f"Falta(n) la(s) columna(s) obligatoria(s) {', '.join(faltantes)} en el archivo '{archivo}'"
            f"{f', hoja {hoja!r}' if hoja else ''}. Columnas encontradas: {', '.join(encontradas) or '(ninguna)'}. "
            f"Columnas esperadas: {', '.join(COLUMNAS_ESPERADAS)}."
        )
    cruda = cruda.loc[:, ~pd.Index(cruda.columns).duplicated()]

    conteos = {"filas_leidas": int(len(cruda)), "vacias": 0, "sin_nota": 0, "sin_fecha": 0,
               "sin_importe": 0, "sin_servicio": 0, "horas_ilegibles": 0}
    faltan_opcionales = [c for c in ("CLIENTE", "CANTIDAD", "COSTO", "SUBTOTAL", "PAGO") if c not in cruda.columns]

    def columna(nombre: str) -> pd.Series:
        if nombre in cruda.columns:
            return cruda[nombre]
        return pd.Series([None] * len(cruda), index=cruda.index, dtype=object)

    limpia = pd.DataFrame(index=cruda.index)
    limpia["fecha"] = columna("FECHA").map(leer_fecha)
    limpia["hora"] = columna("HORA").map(leer_hora)
    limpia["nnota"] = columna("NNOTA").map(leer_entero)
    limpia["cliente"] = columna("CLIENTE").map(colapsar_espacios)
    limpia["clave"] = columna("CLAVE").map(colapsar_espacios)
    limpia["nombre"] = columna("NOMBRE").map(colapsar_espacios)
    limpia["costo"] = columna("COSTO").map(leer_importe)
    limpia["cantidad"] = columna("CANTIDAD").map(leer_importe)
    limpia["precio"] = columna("PRECIO").map(leer_importe)
    limpia["subtotal"] = columna("SUBTOTAL").map(leer_importe)
    limpia["total"] = columna("TOTAL").map(leer_importe)
    limpia["pago"] = columna("PAGO").map(leer_importe)
    limpia["tventa"] = columna("TVENTA").map(colapsar_espacios)

    # Filas totalmente vacías (comunes al final de una hoja exportada).
    vacias = cruda.apply(lambda fila: all(_es_vacio(v) for v in fila), axis=1) if len(cruda) else pd.Series([], dtype=bool)
    conteos["vacias"] = int(vacias.sum())
    limpia = limpia[~vacias]

    sin_nota = limpia["nnota"].isna()
    conteos["sin_nota"] = int(sin_nota.sum())
    limpia = limpia[~sin_nota]

    sin_fecha = limpia["fecha"].isna()
    conteos["sin_fecha"] = int(sin_fecha.sum())
    limpia = limpia[~sin_fecha]

    # Valores por defecto de las columnas opcionales.
    limpia["cantidad"] = limpia["cantidad"].fillna(CANTIDAD_POR_DEFECTO).astype(float)
    limpia["cliente"] = limpia["cliente"].fillna(CLIENTE_POR_DEFECTO)
    limpia["clave"] = limpia["clave"].fillna(limpia["nombre"])
    limpia["nombre"] = limpia["nombre"].fillna(limpia["clave"])
    sin_servicio = limpia["clave"].isna()
    conteos["sin_servicio"] = int(sin_servicio.sum())
    limpia = limpia[~sin_servicio]

    # Importe de la fila: TOTAL; si viene vacío se reconstruye con PRECIO x CANTIDAD.
    limpia["precio"] = limpia["precio"].astype(float)
    limpia["total"] = limpia["total"].astype(float).fillna(limpia["precio"] * limpia["cantidad"])
    limpia["precio"] = limpia["precio"].fillna(limpia["total"] / limpia["cantidad"])
    sin_importe = limpia["total"].isna()
    conteos["sin_importe"] = int(sin_importe.sum())
    limpia = limpia[~sin_importe].copy()
    limpia["subtotal"] = limpia["subtotal"].astype(float).fillna(limpia["precio"] * limpia["cantidad"])

    limpia["clave"] = limpia["clave"].str.upper()
    limpia["nombre"] = limpia["nombre"].str.upper()
    limpia["tventa"] = limpia["tventa"].fillna("Sin especificar").str.lower().str.capitalize()
    limpia["nnota"] = limpia["nnota"].astype("int64")
    limpia["costo"] = limpia["costo"].astype(float)
    limpia["pago"] = limpia["pago"].astype(float)

    limpia["fecha"] = pd.to_datetime(limpia["fecha"])
    hora_cruda = columna("HORA").reindex(limpia.index)
    conteos["horas_ilegibles"] = int((limpia["hora"].isna() & ~hora_cruda.map(_es_vacio)).sum())
    conteos["horas_vacias"] = int((limpia["hora"].isna() & hora_cruda.map(_es_vacio)).sum())
    segundos = limpia["hora"].map(lambda h: None if h is None or h is pd.NaT or (isinstance(h, float) and math.isnan(h))
                                  else h.hour * 3600 + h.minute * 60 + h.second)
    limpia["fecha_hora"] = limpia["fecha"] + pd.to_timedelta(pd.to_numeric(segundos, errors="coerce"), unit="s")
    limpia["hora_num"] = limpia["fecha_hora"].dt.hour.astype("Int64")
    limpia = limpia.drop(columns=["hora"])

    limpia["archivo"] = archivo
    limpia["hoja"] = hoja
    conteos["filas_validas"] = int(len(limpia))
    conteos["columnas_opcionales_ausentes"] = faltan_opcionales
    return limpia.reset_index(drop=True), conteos


# --------------------------------------------------------------------------------------
# Carga de uno o varios archivos
# --------------------------------------------------------------------------------------

@dataclass
class ReporteCarga:
    """Lo que se encontró al cargar: se imprime al arrancar y alimenta las advertencias."""
    origen: str = ""
    archivos: list[dict] = field(default_factory=list)      # archivo, hojas_leidas, hojas_ignoradas, filas
    filas_validas: int = 0
    notas: int = 0
    fecha_min: dt.date | None = None
    fecha_max: dt.date | None = None
    meses: list[dict] = field(default_factory=list)
    descartadas: dict[str, int] = field(default_factory=dict)
    horas_ilegibles: int = 0
    tiene_costo: bool = True
    filas_costo_rellenado: int = 0
    filas_sin_costo: int = 0
    notas_repetidas: int = 0
    saltos_numeracion: int = 0
    advertencias: list[str] = field(default_factory=list)

    def lineas(self, moneda: str = "") -> list[str]:
        lineas = [f"Origen de datos: {self.origen}"]
        for a in self.archivos:
            hojas = ", ".join(f"{h['hoja']} ({h['filas']} filas)" for h in a["hojas_leidas"]) or "ninguna"
            lineas.append(f"  - {a['archivo']}: hojas leídas: {hojas}")
            if a["hojas_ignoradas"]:
                lineas.append(f"      hojas ignoradas (sin los encabezados esperados): {', '.join(a['hojas_ignoradas'])}")
        lineas.append(f"Filas válidas: {self.filas_validas}   Notas: {self.notas}")
        lineas.append(f"Rango de fechas: {self.fecha_min} a {self.fecha_max}")
        lineas.append("Meses detectados:")
        for m in self.meses:
            lineas.append(
                f"  - {m['mes']}: del {m['primera_fecha']} al {m['ultima_fecha']}, {m['dias_con_venta']} días con venta, "
                f"{m['notas']} notas, ingresos {m['ingresos']:,.2f} {moneda}".rstrip()
            )
        total_descartadas = sum(self.descartadas.values())
        detalle = ", ".join(f"{k}: {v}" for k, v in self.descartadas.items() if v) or "ninguna"
        lineas.append(f"Filas descartadas: {total_descartadas} ({detalle})")
        if self.tiene_costo:
            lineas.append(f"Filas sin costo: {self.filas_costo_rellenado} rellenadas con el último costo conocido, "
                          f"{self.filas_sin_costo} fuera del cálculo de utilidad")
        else:
            lineas.append("Columna COSTO ausente: se trabaja sin utilidad.")
        if self.notas_repetidas:
            lineas.append(f"Notas repetidas entre archivos u hojas: {self.notas_repetidas} (se conservó la versión más reciente)")
        if self.saltos_numeracion:
            lineas.append(f"Saltos en la numeración de notas: {self.saltos_numeracion} (solo informativo)")
        for adv in self.advertencias:
            lineas.append(f"Advertencia: {adv}")
        return lineas


@dataclass
class ConjuntoDatos:
    ventas: pd.DataFrame
    reporte: ReporteCarga


def resolver_archivos(origen: str | Path, base: Path | None = None) -> list[Path]:
    """Convierte la configuración 'datos.excel' en una lista de archivos.

    Acepta un archivo, una carpeta (todos sus .xlsx, sin entrar a subcarpetas) o un
    patrón tipo 'datos/*.xlsx'. Se ignoran los temporales '~$...' que crea Excel al abrir.
    """
    texto = str(origen)
    ruta = Path(texto).expanduser()
    if not ruta.is_absolute() and base is not None:
        ruta = base / ruta
    if ruta.is_dir():
        candidatos = sorted(ruta.glob("*.xlsx")) + sorted(ruta.glob("*.xlsm"))
    elif any(c in texto for c in "*?["):
        candidatos = sorted(Path(p) for p in glob.glob(str(ruta)))
    else:
        candidatos = [ruta] if ruta.exists() else []
    return [p for p in candidatos if p.is_file() and not p.name.startswith("~$")]


def resumen_meses(ventas: pd.DataFrame) -> list[dict]:
    """Hechos básicos de cada mes presente en los datos (calculados, nunca fijos)."""
    if ventas.empty:
        return []
    meses = []
    for mes, grupo in ventas.groupby("mes", sort=True):
        meses.append({
            "mes": mes,
            "primera_fecha": grupo["fecha"].min().date(),
            "ultima_fecha": grupo["fecha"].max().date(),
            "dias_con_venta": int(grupo["fecha"].nunique()),
            "notas": int(grupo["nnota"].nunique()),
            "ingresos": float(grupo["total"].sum()),
        })
    return meses


def _agregar_columnas_derivadas(ventas: pd.DataFrame) -> pd.DataFrame:
    separadas = ventas["clave"].map(separar_clave)
    ventas["paquete"] = separadas.map(lambda par: par[0])
    ventas["vehiculo"] = separadas.map(lambda par: par[1] or SIN_VEHICULO)
    ventas["mes"] = ventas["fecha"].dt.strftime("%Y-%m")
    ventas["dia_semana"] = ventas["fecha"].dt.day_of_week          # 0 = lunes
    # Costo y utilidad se calculan fila por fila con el costo que tenía esa venta.
    ventas["costo_total"] = ventas["costo"] * ventas["cantidad"]
    ventas["utilidad"] = ventas["total"] - ventas["costo_total"]
    return ventas


def unir_y_completar(tablas: list[pd.DataFrame], reporte: ReporteCarga, orden_fuentes: dict[tuple[str, str], int]) -> pd.DataFrame:
    """Une las hojas limpias, resuelve notas repetidas y rellena costos vacíos."""
    ventas = pd.concat(tablas, ignore_index=True) if tablas else pd.DataFrame()
    if ventas.empty:
        return ventas

    # Notas repetidas entre archivos u hojas: se conserva una sola versión, la de la fuente
    # más reciente. Las filas repetidas dentro de una misma nota y fuente NO se tocan:
    # pueden ser dos servicios iguales.
    ventas["_fuente"] = [orden_fuentes[(a, h)] for a, h in zip(ventas["archivo"], ventas["hoja"])]
    fuentes_por_nota = ventas.groupby("nnota")["_fuente"].agg(["nunique", "max"])
    reporte.notas_repetidas = int((fuentes_por_nota["nunique"] > 1).sum())
    if reporte.notas_repetidas:
        mejor_fuente = ventas["nnota"].map(fuentes_por_nota["max"])
        ventas = ventas[ventas["_fuente"] == mejor_fuente]
        reporte.advertencias.append(
            f"{reporte.notas_repetidas} nota(s) aparecían en más de un archivo u hoja; se conservó la versión del archivo más reciente."
        )
    ventas = ventas.drop(columns="_fuente")

    # Orden cronológico. Las filas sin hora se ordenan por fecha.
    ventas["_orden"] = ventas["fecha_hora"].fillna(ventas["fecha"])
    ventas = ventas.sort_values(["_orden", "nnota"], kind="stable").drop(columns="_orden").reset_index(drop=True)

    # COSTO vacío: se usa el último costo conocido del mismo servicio (o el siguiente, si la
    # fila vacía es anterior a todas). Si el servicio nunca tuvo costo, la fila queda fuera
    # del cálculo de utilidad.
    reporte.tiene_costo = bool(ventas["costo"].notna().any())
    ventas["costo_rellenado"] = False
    if reporte.tiene_costo:
        faltaba = ventas["costo"].isna()
        if faltaba.any():
            relleno = ventas.groupby("clave")["costo"].transform(lambda s: s.ffill().bfill())
            ventas["costo"] = relleno
            ventas["costo_rellenado"] = faltaba & ventas["costo"].notna()
        reporte.filas_costo_rellenado = int(ventas["costo_rellenado"].sum())
        reporte.filas_sin_costo = int(ventas["costo"].isna().sum())
        if reporte.filas_costo_rellenado:
            reporte.advertencias.append(
                f"{reporte.filas_costo_rellenado} fila(s) traían COSTO vacío; se usó el último costo conocido del mismo servicio."
            )
        if reporte.filas_sin_costo:
            reporte.advertencias.append(
                f"{reporte.filas_sin_costo} fila(s) no tienen costo conocido y quedan fuera del cálculo de utilidad."
            )
    else:
        reporte.filas_sin_costo = int(len(ventas))
        reporte.advertencias.append("Los datos no traen la columna COSTO (o viene vacía): no se puede calcular utilidad ni margen.")

    ventas = _agregar_columnas_derivadas(ventas)

    reporte.filas_validas = int(len(ventas))
    reporte.notas = int(ventas["nnota"].nunique())
    reporte.fecha_min = ventas["fecha"].min().date()
    reporte.fecha_max = ventas["fecha"].max().date()
    reporte.meses = resumen_meses(ventas)
    numeros = sorted(ventas["nnota"].unique())
    reporte.saltos_numeracion = sum(1 for a, b in zip(numeros, numeros[1:]) if b - a > 1)
    return ventas


def cargar_ventas(origen: str | Path, base: Path | None = None) -> ConjuntoDatos:
    """Lee todos los Excel indicados por 'origen' y devuelve una sola tabla limpia.

    Lanza ErrorDatos con un mensaje claro si no hay archivos, si ninguno tiene una hoja
    de ventas o si a una hoja de ventas le falta una columna obligatoria.
    """
    archivos = resolver_archivos(origen, base)
    reporte = ReporteCarga(origen=str(origen))
    if not archivos:
        raise ErrorDatos(
            f"No se encontró ningún archivo de Excel en '{origen}'. Revisa la clave datos.excel de config.json, "
            "la variable EXCEL_PATH o el argumento --excel. Puede ser un archivo, una carpeta o un patrón como datos/*.xlsx."
        )

    tablas: list[pd.DataFrame] = []
    descartadas = {"vacias": 0, "sin_nota": 0, "sin_fecha": 0, "sin_importe": 0, "sin_servicio": 0}
    orden_fuentes: dict[tuple[str, str], int] = {}
    opcionales_ausentes: set[str] = set()
    # Los archivos se numeran del menos al más reciente (fecha de modificacion) para saber
    # que versión de una nota repetida conservar.
    por_antiguedad = sorted(archivos, key=lambda p: (p.stat().st_mtime_ns, p.name))
    for ruta in archivos:
        try:
            hojas = pd.read_excel(ruta, sheet_name=None, header=0, dtype=object, engine="openpyxl")
        except PermissionError:
            raise ErrorDatos(f"No se pudo abrir '{ruta.name}': el archivo está en uso por otro programa.") from None
        except Exception as e:  # archivo dañado, no es un Excel, etc.
            raise ErrorDatos(f"No se pudo leer '{ruta.name}' como Excel: {e}") from None
        info = {"archivo": ruta.name, "hojas_leidas": [], "hojas_ignoradas": []}
        for posicion, (nombre_hoja, cruda) in enumerate(hojas.items()):
            encabezados = {normalizar_encabezado(c) for c in cruda.columns}
            coincidencias = [c for c in COLUMNAS_OBLIGATORIAS if c in encabezados]
            if len(coincidencias) < MINIMO_COLUMNAS_PARA_SER_HOJA_DE_VENTAS:
                info["hojas_ignoradas"].append(str(nombre_hoja))
                continue
            limpia, conteos = limpiar_tabla(cruda, archivo=ruta.name, hoja=str(nombre_hoja))
            for motivo in descartadas:
                descartadas[motivo] += conteos[motivo]
            reporte.horas_ilegibles += conteos["horas_ilegibles"]
            opcionales_ausentes.update(conteos["columnas_opcionales_ausentes"])
            orden_fuentes[(ruta.name, str(nombre_hoja))] = por_antiguedad.index(ruta) * 1000 + posicion
            info["hojas_leidas"].append({"hoja": str(nombre_hoja), "filas": conteos["filas_validas"]})
            if conteos["filas_validas"]:
                tablas.append(limpia)
        reporte.archivos.append(info)

    reporte.descartadas = descartadas
    ventas = unir_y_completar(tablas, reporte, orden_fuentes)
    if ventas.empty:
        raise ErrorDatos(
            f"Ningún archivo de '{origen}' contiene ventas válidas. Se esperan estas columnas en la fila 1: "
            f"{', '.join(COLUMNAS_ESPERADAS)}."
        )
    if reporte.horas_ilegibles:
        reporte.advertencias.append(
            f"{reporte.horas_ilegibles} fila(s) traen una HORA que no se pudo leer; se excluyen solo de los análisis por hora."
        )
    for columna, valor in (("CLIENTE", CLIENTE_POR_DEFECTO), ("CANTIDAD", CANTIDAD_POR_DEFECTO)):
        if columna in opcionales_ausentes:
            reporte.advertencias.append(f"Falta la columna {columna} en al menos una hoja; se usó el valor por defecto '{valor}'.")
    return ConjuntoDatos(ventas=ventas, reporte=reporte)


# --------------------------------------------------------------------------------------
# Glosario (archivo de datos editable)
# --------------------------------------------------------------------------------------

def cargar_glosario(ruta: str | Path | None) -> dict:
    """Lee datos/glosario.json. Si no existe o está mal escrito devuelve un glosario vacío."""
    vacio = {"vehiculos": {}, "paquetes": {}, "excluir_de_promociones": []}
    if not ruta:
        return vacio
    try:
        with open(ruta, encoding="utf-8-sig") as f:
            contenido = json.load(f)
    except (OSError, json.JSONDecodeError):
        return vacio
    if not isinstance(contenido, dict):
        return vacio
    glosario = {}
    for seccion in ("vehiculos", "paquetes"):
        valores = contenido.get(seccion) or {}
        glosario[seccion] = {colapsar_espacios(k).upper(): str(v) for k, v in valores.items() if colapsar_espacios(k)} if isinstance(valores, dict) else {}
    # Conceptos que no tiene sentido promocionar (por ejemplo, un cargo extra).
    excluir = contenido.get("excluir_de_promociones") or []
    glosario["excluir_de_promociones"] = [colapsar_espacios(x).upper() for x in excluir if colapsar_espacios(x)] if isinstance(excluir, list) else []
    return glosario


# --------------------------------------------------------------------------------------
# Recarga automática
# --------------------------------------------------------------------------------------

class AlmacenDatos:
    """Mantiene los datos en memoria y los recarga solos cuando cambia algún archivo.

    Antes de cada consulta se compara la 'firma' de los archivos (ruta, fecha de
    modificacion y tamaño). Si cambió algo o apareció un archivo nuevo, se vuelve a leer
    todo. Así no hace falta reiniciar el servidor para agregar un mes.
    """

    def __init__(self, origen: str | Path, base: Path | None = None, ruta_glosario: str | Path | None = None):
        self.origen = origen
        self.base = base
        self.ruta_glosario = Path(ruta_glosario) if ruta_glosario else None
        self._candado = threading.Lock()
        self._firma: tuple | None = None
        self._datos: ConjuntoDatos | None = None
        self._glosario: dict = {"vehiculos": {}, "paquetes": {}}
        self.aviso_recarga: str | None = None
        self.recargas = 0

    def _firma_actual(self) -> tuple:
        rutas = list(resolver_archivos(self.origen, self.base))
        if self.ruta_glosario and self.ruta_glosario.exists():
            rutas.append(self.ruta_glosario)
        firma = []
        for ruta in rutas:
            try:
                estado = ruta.stat()
                firma.append((str(ruta), estado.st_mtime_ns, estado.st_size))
            except OSError:
                continue
        return tuple(firma)

    def obtener(self) -> tuple[ConjuntoDatos, dict]:
        """Devuelve (datos, glosario), recargando si los archivos cambiaron."""
        with self._candado:
            firma = self._firma_actual()
            if self._datos is None or firma != self._firma:
                try:
                    datos = cargar_ventas(self.origen, self.base)
                except ErrorDatos as e:
                    if self._datos is None:
                        raise
                    # Ya había datos buenos (por ejemplo, alguien tiene abierto el archivo
                    # nuevo en Excel): se siguen usando y se avisa.
                    self.aviso_recarga = f"No se pudieron recargar los archivos ({e}); se siguen usando los datos anteriores."
                else:
                    self._datos = datos
                    self._glosario = cargar_glosario(self.ruta_glosario)
                    self.aviso_recarga = None
                    self.recargas += 1
                self._firma = firma
            return self._datos, self._glosario
