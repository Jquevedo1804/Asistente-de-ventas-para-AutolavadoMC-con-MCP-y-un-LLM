"""Validación de los parámetros que llegan a las herramientas.

Cada error dice qué estuvo mal, qué valor llegó y cómo corregirlo.
"""
from __future__ import annotations

import calendar
import datetime as dt
import difflib
import re
from dataclasses import dataclass
from typing import Any, Iterable

import pandas as pd

from .datos import colapsar_espacios, quitar_acentos

PERIODOS = [
    "todo", "ultimo_mes_con_datos", "este_mes", "mes_pasado", "esta_semana",
    "semana_pasada", "hoy", "ayer", "este_anio",
]
PERIODO_POR_DEFECTO = "todo"


class ErrorValidacion(Exception):
    """Error controlado de una herramienta, pensado para mostrarse al modelo y al usuario."""

    def __init__(self, mensaje: str, parametro: str | None = None, valor_recibido: Any = None,
                 como_corregir: str | None = None, reintentar: bool = True, **extra: Any):
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.parametro = parametro
        self.valor_recibido = valor_recibido
        self.como_corregir = como_corregir
        # True: es un error de forma (formato, valor de una lista, parámetro que sobra) que el
        # modelo puede corregir solo. False: hay que explicárselo al usuario (no hay ventas, no existe).
        self.reintentar = reintentar
        self.extra = extra

    def a_dict(self) -> dict:
        cuerpo: dict[str, Any] = {"mensaje": self.mensaje}
        if self.parametro is not None:
            cuerpo["parametro"] = self.parametro
        if self.valor_recibido is not None:
            cuerpo["valor_recibido"] = self.valor_recibido
        if self.como_corregir:
            cuerpo["como_corregir"] = self.como_corregir
        cuerpo.update(self.extra)
        if self.reintentar:        # va al final: es lo último que lee el modelo
            cuerpo["que_hacer_ahora"] = ("Corrige el argumento y vuelve a llamar a la herramienta ahora mismo; "
                                         "no le pidas al usuario que lo corrija.")
        return cuerpo


def es_vacio(valor: Any) -> bool:
    """Los modelos pequeños mandan '' o 'null' cuando no quieren usar un parámetro opcional."""
    if valor is None:
        return True
    if isinstance(valor, str) and valor.strip().lower() in ("", "null", "none", "ninguno", "n/a"):
        return True
    return False


def _normalizar_opcion(valor: Any) -> str:
    texto = quitar_acentos(str(valor)).strip().lower()
    return re.sub(r"[\s\-]+", "_", texto)


def validar_enum(valor: Any, opciones: list[str], parametro: str, por_defecto: str | None = None) -> str:
    if es_vacio(valor):
        if por_defecto is None:
            raise ErrorValidacion(f"Falta el parámetro obligatorio '{parametro}'.", parametro=parametro,
                                  como_corregir=f"Usa uno de estos valores: {', '.join(opciones)}.")
        return por_defecto
    normalizado = _normalizar_opcion(valor)
    if normalizado in opciones:
        return normalizado
    raise ErrorValidacion(
        f"El valor de '{parametro}' no es válido.", parametro=parametro, valor_recibido=valor,
        como_corregir=f"Usa exactamente uno de estos valores: {', '.join(opciones)}."
                      + (f" También puedes no enviar '{parametro}': por defecto se usa '{por_defecto}'." if por_defecto else ""),
    )


def _a_numero(valor: Any) -> float | None:
    """Acepta números y texto inequívoco: '20', '20.5', '20,5', '20 %'."""
    if isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)):
        return None if valor != valor else float(valor)
    if isinstance(valor, str):
        texto = valor.strip().replace("%", "").replace(" ", "")
        if re.fullmatch(r"[+-]?\d+(?:[.,]\d+)?", texto):
            return float(texto.replace(",", "."))
    return None


def validar_numero(valor: Any, parametro: str, minimo: float, maximo: float, *, obligatorio: bool = False,
                   minimo_excluido: bool = False, por_defecto: float | None = None, unidad: str = "") -> float | None:
    rango = f"mayor que {minimo:g}" if minimo_excluido else f"desde {minimo:g}"
    rango += f" y hasta {maximo:g}{unidad}"
    if es_vacio(valor):
        if obligatorio:
            raise ErrorValidacion(f"Falta el parámetro obligatorio '{parametro}'.", parametro=parametro,
                                  como_corregir=f"Envía un número {rango}.")
        return por_defecto
    numero = _a_numero(valor)
    if numero is None:
        raise ErrorValidacion(f"El valor de '{parametro}' no es un número.", parametro=parametro, valor_recibido=valor,
                              como_corregir=f"Envía solo un número {rango}, por ejemplo {min(maximo, max(minimo, 10)):g}.")
    fuera = numero > maximo or numero < minimo or (minimo_excluido and numero == minimo)
    if fuera:
        # No es un error que el modelo deba "arreglar" cambiando el número: se le explica al usuario.
        raise ErrorValidacion(f"El valor de '{parametro}' está fuera de rango.", parametro=parametro, valor_recibido=valor,
                              reintentar=False,
                              como_corregir=f"Debe ser un número {rango}. Explícale al usuario que ese valor no es válido "
                                            "y pregúntale qué valor quiere usar.")
    return numero


def validar_entero(valor: Any, parametro: str, minimo: int, maximo: int, por_defecto: int) -> int:
    if es_vacio(valor):
        return por_defecto
    numero = _a_numero(valor)
    if numero is None or numero != int(numero):
        raise ErrorValidacion(f"El valor de '{parametro}' no es un número entero.", parametro=parametro, valor_recibido=valor,
                              como_corregir=f"Envía un entero entre {minimo} y {maximo}, por ejemplo {por_defecto}.")
    if not minimo <= numero <= maximo:
        raise ErrorValidacion(f"El valor de '{parametro}' está fuera de rango.", parametro=parametro, valor_recibido=valor,
                              como_corregir=f"Debe ser un entero entre {minimo} y {maximo}.")
    return int(numero)


# --------------------------------------------------------------------------------------
# Periodo
# --------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Periodo:
    inicio: dt.date
    fin: dt.date
    origen: str          # como se pidió: 'fechas', 'mes=AAAA-MM', 'periodo=todo', ...
    ignorados: tuple[str, ...] = ()   # parámetros de periodo que llegaron pero perdieron por prioridad


def validar_fecha(valor: Any, parametro: str) -> dt.date:
    texto = str(valor).strip()
    coincidencia = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", texto)
    if not coincidencia:
        raise ErrorValidacion(f"La fecha de '{parametro}' no tiene el formato AAAA-MM-DD.", parametro=parametro,
                              valor_recibido=valor,
                              como_corregir=f"Escribe la fecha como año-mes-día con ceros, por ejemplo {dt.date.today().isoformat()}.")
    anio, mes, dia = (int(g) for g in coincidencia.groups())
    try:
        return dt.date(anio, mes, dia)
    except ValueError:
        raise ErrorValidacion(f"La fecha de '{parametro}' no existe en el calendario.", parametro=parametro, valor_recibido=valor,
                              como_corregir="Revisa el día y el mes: ese mes no tiene ese día.") from None


def validar_mes(valor: Any, meses_disponibles: Iterable[str] = ()) -> tuple[dt.date, dt.date]:
    texto = str(valor).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", texto):      # llegó una fecha completa: se toma su mes
        texto = texto[:7]
    coincidencia = re.fullmatch(r"(\d{4})-(\d{2})", texto)
    disponibles = ", ".join(meses_disponibles) or "(ninguno)"
    if not coincidencia or not 1 <= int(coincidencia.group(2)) <= 12:
        raise ErrorValidacion("El parámetro 'mes' no tiene el formato AAAA-MM.", parametro="mes", valor_recibido=valor,
                              como_corregir=f"Escribe año y mes con dos dígitos, por ejemplo {dt.date.today():%Y-%m}. "
                                            f"Meses con datos: {disponibles}.")
    anio, mes = int(coincidencia.group(1)), int(coincidencia.group(2))
    return dt.date(anio, mes, 1), dt.date(anio, mes, calendar.monthrange(anio, mes)[1])


def resolver_periodo(fecha_inicio: Any = None, fecha_fin: Any = None, mes: Any = None, periodo: Any = None, *,
                     fecha_min_datos: dt.date, fecha_max_datos: dt.date, meses_disponibles: list[str],
                     hoy: dt.date | None = None) -> Periodo:
    """Traduce los parámetros de periodo a un rango de fechas inclusivo.

    Prioridad cuando llegan varios: fechas > mes > periodo. Sin ninguno se usa 'todo'.
    Los valores relativos (este_mes, ayer...) se calculan contra 'hoy'; 'todo' y
    'ultimo_mes_con_datos' se calculan contra los datos cargados.
    """
    hoy = hoy or dt.date.today()

    def sobrantes(**otros: Any) -> list[str]:
        """Parámetros de periodo que también llegaron pero no se usan por tener menor prioridad."""
        return [f"{nombre}={str(valor).strip()}" for nombre, valor in otros.items()
                if not es_vacio(valor) and str(valor).strip().lower() != PERIODO_POR_DEFECTO]

    if not es_vacio(fecha_inicio) or not es_vacio(fecha_fin):
        inicio = validar_fecha(fecha_inicio, "fecha_inicio") if not es_vacio(fecha_inicio) else fecha_min_datos
        fin = validar_fecha(fecha_fin, "fecha_fin") if not es_vacio(fecha_fin) else max(fecha_max_datos, inicio)
        if inicio > fin:
            raise ErrorValidacion("'fecha_inicio' es posterior a 'fecha_fin'.", parametro="fecha_inicio",
                                  valor_recibido=f"{inicio} > {fin}", como_corregir="Intercambia las fechas o corrige una de ellas.")
        return Periodo(inicio, fin, "fechas", tuple(sobrantes(mes=mes, periodo=periodo)))

    if not es_vacio(mes):
        inicio, fin = validar_mes(mes, meses_disponibles)
        return Periodo(inicio, fin, f"mes={str(mes).strip()}", tuple(sobrantes(periodo=periodo)))

    nombre = validar_enum(periodo, PERIODOS, "periodo", PERIODO_POR_DEFECTO)
    if nombre == "todo":
        inicio, fin = fecha_min_datos, fecha_max_datos
    elif nombre == "ultimo_mes_con_datos":
        inicio = fecha_max_datos.replace(day=1)
        fin = fecha_max_datos.replace(day=calendar.monthrange(fecha_max_datos.year, fecha_max_datos.month)[1])
    elif nombre == "este_mes":
        inicio = hoy.replace(day=1)
        fin = hoy.replace(day=calendar.monthrange(hoy.year, hoy.month)[1])
    elif nombre == "mes_pasado":
        fin = hoy.replace(day=1) - dt.timedelta(days=1)
        inicio = fin.replace(day=1)
    elif nombre == "esta_semana":            # de lunes a domingo
        inicio = hoy - dt.timedelta(days=hoy.weekday())
        fin = inicio + dt.timedelta(days=6)
    elif nombre == "semana_pasada":
        inicio = hoy - dt.timedelta(days=hoy.weekday() + 7)
        fin = inicio + dt.timedelta(days=6)
    elif nombre == "hoy":
        inicio = fin = hoy
    elif nombre == "ayer":
        inicio = fin = hoy - dt.timedelta(days=1)
    else:                                    # este_anio
        inicio, fin = dt.date(hoy.year, 1, 1), dt.date(hoy.year, 12, 31)
    return Periodo(inicio, fin, f"periodo={nombre}")


def filtrar_periodo(ventas: pd.DataFrame, periodo: Periodo, *, fecha_min_datos: dt.date, fecha_max_datos: dt.date,
                    meses_disponibles: list[str]) -> pd.DataFrame:
    """Devuelve las ventas del periodo. Si no hay ninguna, error con el rango y los meses disponibles."""
    dentro = (ventas["fecha"] >= pd.Timestamp(periodo.inicio)) & (ventas["fecha"] <= pd.Timestamp(periodo.fin))
    filtradas = ventas[dentro]
    if filtradas.empty:
        raise ErrorValidacion(
            f"No hay ventas entre {periodo.inicio} y {periodo.fin} ({periodo.origen}).",
            parametro="periodo", valor_recibido=periodo.origen, reintentar=False,
            como_corregir=(
                f"Solo hay ventas en estos meses: {', '.join(meses_disponibles)} (el primero es {meses_disponibles[0]} y el "
                f"último es {meses_disponibles[-1]}). Vuelve a llamar con uno de ellos, o sin periodo para usar todos los datos. "
                "Si el usuario pidió justo ese periodo, dile que no hay ventas registradas en él."
            ) if meses_disponibles else "No hay datos cargados.",
            rango_con_datos={"inicio": fecha_min_datos.isoformat(), "fin": fecha_max_datos.isoformat()},
            meses_disponibles=meses_disponibles,
        )
    return filtradas


def describir_periodo(filtradas: pd.DataFrame, periodo: Periodo) -> dict:
    """'periodo_aplicado' de las respuestas: fechas reales de la primera y última venta consideradas."""
    pedido = periodo.origen if periodo.origen != "fechas" else f"fechas {periodo.inicio.isoformat()} a {periodo.fin.isoformat()}"
    return {
        "inicio": filtradas["fecha"].min().date().isoformat(),
        "fin": filtradas["fecha"].max().date().isoformat(),
        "pedido": pedido,
        "dias_con_venta": int(filtradas["fecha"].nunique()),
    }


# --------------------------------------------------------------------------------------
# Servicios
# --------------------------------------------------------------------------------------

LONGITUD_MINIMA_DE_PREFIJO = 6     # letras y números mínimos para aceptar una abreviatura de servicio
_PALABRAS_DE_RELLENO = {"DE", "DEL", "LA", "EL", "LOS", "LAS", "PARA", "EN", "UN", "UNA", "CON"}


def forma_compacta(texto: Any) -> str:
    """Reduce un nombre de servicio a letras y números para compararlo sin importar
    mayúsculas, acentos, puntos, guiones, espacios repetidos ni palabras de relleno.
    'P3 -  C. CHICA' -> 'P3CCHICA';  'Paquete 3 de camioneta chica' -> 'PAQUETE3CAMIONETACHICA'.
    """
    limpio = quitar_acentos(colapsar_espacios(texto) or "").upper()
    palabras = [p for p in re.split(r"[^A-Z0-9]+", limpio) if p and p not in _PALABRAS_DE_RELLENO]
    return "".join(palabras)


def construir_indice_servicios(catalogo: pd.DataFrame, glosario: dict | None = None) -> dict[str, str]:
    """Mapa forma_compacta -> CLAVE con todas las maneras aceptadas de nombrar un servicio:
    la CLAVE, el NOMBRE corto y, usando el glosario, 'paquete + significado del vehículo'
    (por ejemplo 'PAQUETE 3 camioneta chica')."""
    glosario = glosario or {}
    vehiculos = glosario.get("vehiculos", {})
    paquetes = glosario.get("paquetes", {})
    indice: dict[str, str] = {}
    ambiguos: set[str] = set()

    def registrar(alias: str, clave: str) -> None:
        compacto = forma_compacta(alias)
        if not compacto or compacto in ambiguos:
            return
        if compacto in indice and indice[compacto] != clave:
            # Dos servicios distintos comparten ese alias: no se acepta para ninguno.
            del indice[compacto]
            ambiguos.add(compacto)
            return
        indice[compacto] = clave

    for fila in catalogo.itertuples():
        registrar(fila.clave, fila.clave)
    for fila in catalogo.itertuples():
        registrar(fila.nombre, fila.clave)
        significado_vehiculo = vehiculos.get(fila.vehiculo)
        significado_paquete = paquetes.get(fila.paquete)
        if significado_vehiculo:
            registrar(f"{fila.paquete} {significado_vehiculo}", fila.clave)
        if significado_paquete and significado_vehiculo:
            registrar(f"{significado_paquete} {significado_vehiculo}", fila.clave)
        if significado_paquete:
            registrar(f"{significado_paquete} {fila.vehiculo if fila.vehiculo and not fila.vehiculo.startswith('(') else ''}", fila.clave)
    return indice


def buscar_servicio(texto: Any, catalogo: pd.DataFrame, glosario: dict | None = None, parametro: str = "servicio") -> str:
    """Devuelve la CLAVE del servicio pedido o lanza ErrorValidacion con los más parecidos."""
    if es_vacio(texto):
        ejemplo = f", por ejemplo {catalogo['clave'].iloc[0]}" if len(catalogo) else ""
        raise ErrorValidacion(f"Falta el parámetro obligatorio '{parametro}'.", parametro=parametro,
                              como_corregir="Envía la CLAVE del servicio tal como aparece en el catálogo de "
                                            f"obtener_contexto_datos{ejemplo}.")
    indice = construir_indice_servicios(catalogo, glosario)
    compacto = forma_compacta(texto)
    if compacto in indice:
        return indice[compacto]
    # Abreviatura inequívoca: lo escrito es el inicio de un solo servicio ('PAQUETE 3 - C. CH').
    if len(compacto) >= LONGITUD_MINIMA_DE_PREFIJO:
        con_ese_inicio = {clave for alias, clave in indice.items() if alias.startswith(compacto)}
        if len(con_ese_inicio) == 1:
            return con_ese_inicio.pop()
    cercanos = difflib.get_close_matches(compacto, list(indice), n=8, cutoff=0.55)
    sugerencias: list[str] = []
    for alias in cercanos:
        if indice[alias] not in sugerencias:
            sugerencias.append(indice[alias])
    raise ErrorValidacion(
        f"No existe el servicio '{colapsar_espacios(texto)}' en los datos cargados.", parametro=parametro, valor_recibido=texto,
        reintentar=False,
        como_corregir="Si alguno de servicios_parecidos es el que pidió el usuario, vuelve a llamar a la herramienta con esa "
                      "clave exacta. Si ninguno corresponde, dile al usuario que ese servicio no existe en sus datos.",
        servicios_parecidos=sugerencias[:5],
    )
