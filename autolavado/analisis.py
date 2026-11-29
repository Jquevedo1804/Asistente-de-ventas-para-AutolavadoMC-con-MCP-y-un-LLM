"""Funciones puras de análisis sobre la tabla limpia de ventas (pandas, sin MCP).

Reglas de cálculo (iguales en todo el proyecto):
  - Ingreso de una fila = TOTAL. Nunca se suma PAGO (es el efectivo entregado, repetido por nota).
  - Unidades = suma de CANTIDAD.  Ventas (clientes atendidos) = notas distintas (NNOTA).
  - Costo de una fila = COSTO x CANTIDAD.  Utilidad = TOTAL - COSTO x CANTIDAD, fila por fila.
  - Margen = utilidad / ingreso, SIEMPRE calculado de los datos. No hay ningún porcentaje de
    costo o de margen escrito aquí: las únicas constantes son reglas de decisión (mínimos de
    datos, fracciones de umbral) y están nombradas abajo.
  - Precio y costo "vigentes" de un servicio = los de su venta más reciente.
"""
from __future__ import annotations

import calendar
import datetime as dt
import itertools
import math
import re
from typing import Any

import numpy as np
import pandas as pd

from .datos import SIN_VEHICULO, ReporteCarga, resumen_meses, separar_clave
from .validacion import ErrorValidacion

# ---- Reglas de decisión (no son datos del negocio) -------------------------------------
MIN_DIAS_OBSERVADOS = 4            # con menos días de un mismo día de la semana, la comparación es débil
LIMITE_LISTA = 50                  # ninguna respuesta devuelve listas más largas
LIMITE_CATALOGO = 80
TOLERANCIA_DIAS_MES = 3            # un mes "parece incompleto" si le faltan más días que esto al inicio o al final
MIN_NOTAS_SUGERENCIAS = 30         # mínimos para atreverse a sugerir promociones
MIN_DIAS_SUGERENCIAS = 7
FRACCION_MAXIMA_DEL_MARGEN = 0.5   # un descuento sugerido nunca pasa de la mitad del margen del servicio
DESCUENTO_MINIMO_ATRACTIVO = 0.05  # si la mitad del margen no llega a esto, no se sugiere bajar el precio
MIN_UNIDADES_VOLUMEN = 10          # un servicio "se vende bien" a partir de estas unidades en el periodo
RAZON_VOLUMEN_UPSELL = 2.0         # el paquete base debe vender al menos este múltiplo del paquete siguiente
SALTO_MAXIMO_UPSELL = 0.5          # no se propone subir a un paquete que cueste más que el base + esta fracción
FRACCION_VOLUMEN_GANCHO = 0.05     # un servicio sirve de "gancho" si pesa al menos esta fracción de las unidades
UMBRAL_DIA_FLOJO = 0.85            # día flojo: promedio por debajo de esta fracción del promedio general
UMBRAL_HORA_VALLE = 0.5            # hora valle: actividad por debajo de esta fracción del promedio de horas operadas
FRACCION_DIAS_PARA_OPERAR = 0.25   # una hora cuenta como "operada" si hubo ventas en esa hora al menos esta fracción de días
FRACCION_BAJA_ROTACION = 0.003     # baja rotación: menos de esta fracción de las unidades del periodo
UMBRAL_CAIDA = 0.30                # servicio a la baja: su promedio diario cae al menos esta fracción
DESVIACIONES_PARA_CAIDA = 2.0      # ...y además quedar este número de desviaciones típicas por debajo de lo esperado
MIN_DIAS_MES_COMPARABLE = 7       # un mes entra a la comparación mes a mes con al menos estos días con venta
MIN_NOTAS_COMBINADAS = 20          # notas con dos o más servicios necesarias para buscar combos
MIN_REPETICIONES_PAR = 5
ELEVACION_MINIMA_PAR = 1.5         # el par debe aparecer junto este múltiplo de lo esperado por azar
UMBRAL_EXTRA_POCO_VENDIDO = 0.05   # un extra "casi no se vende" si esta en menos de esta fracción de las notas

DIAS_SEMANA = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
AGRUPACIONES = ["dia", "semana", "mes", "dia_semana", "hora", "forma_pago", "cliente"]
NOTA_UTILIDAD = "La utilidad es estimada: se calcula con la columna COSTO del Excel."
_PATRON_PAQUETE = re.compile(r"^PAQUETE\s+(\d+)$")


# --------------------------------------------------------------------------------------
# Utilidades
# --------------------------------------------------------------------------------------

def limpiar_salida(valor: Any) -> Any:
    """Deja un resultado listo para JSON: importes a 2 decimales, sin NaN ni tipos de numpy."""
    if isinstance(valor, dict):
        return {str(k): limpiar_salida(v) for k, v in valor.items()}
    if isinstance(valor, (list, tuple)):
        return [limpiar_salida(v) for v in valor]
    if valor is None or valor is pd.NaT or valor is pd.NA:
        return None
    if isinstance(valor, (bool, np.bool_)):
        return bool(valor)
    if isinstance(valor, (int, np.integer)):
        return int(valor)
    if isinstance(valor, (float, np.floating)):
        if math.isnan(valor) or math.isinf(valor):
            return None
        redondeado = round(float(valor), 2)
        return int(redondeado) if redondeado == int(redondeado) else redondeado
    if isinstance(valor, (pd.Timestamp, dt.datetime)):
        return valor.date().isoformat() if valor.time() == dt.time(0) else valor.isoformat(sep=" ")
    if isinstance(valor, dt.date):
        return valor.isoformat()
    return valor


def _pct(parte: float | None, total: float | None) -> float | None:
    if parte is None or total is None or not total or pd.isna(parte) or pd.isna(total):
        return None
    return float(parte) / float(total) * 100


def _metricas(df: pd.DataFrame) -> dict:
    """Ingresos, costo, utilidad y margen de un conjunto de filas, respetando filas sin costo."""
    ingresos = float(df["total"].sum())
    con_costo = df["costo"].notna()
    notas = int(df["nnota"].nunique())
    resultado = {
        "ingresos": ingresos,
        "costo": None, "utilidad_estimada": None, "margen_pct": None,
        "notas": notas,
        "unidades": float(df["cantidad"].sum()),
        "ticket_promedio": ingresos / notas if notas else None,
    }
    if con_costo.any():
        costo = float(df.loc[con_costo, "costo_total"].sum())
        ingresos_con_costo = float(df.loc[con_costo, "total"].sum())
        resultado["costo"] = costo
        resultado["utilidad_estimada"] = ingresos_con_costo - costo
        resultado["margen_pct"] = _pct(ingresos_con_costo - costo, ingresos_con_costo)
    return resultado


def meses_disponibles(ventas: pd.DataFrame, hoy: dt.date | None = None) -> list[dict]:
    """Meses presentes en los datos, marcando los que parecen incompletos."""
    hoy = hoy or dt.date.today()
    meses = []
    for m in resumen_meses(ventas):
        anio, mes = (int(x) for x in m["mes"].split("-"))
        dias_del_mes = calendar.monthrange(anio, mes)[1]
        motivos = []
        if m["primera_fecha"].day > 1 + TOLERANCIA_DIAS_MES:
            motivos.append(f"la primera venta es del día {m['primera_fecha'].day}")
        if m["ultima_fecha"].day < dias_del_mes - TOLERANCIA_DIAS_MES:
            motivos.append(f"la última venta es del día {m['ultima_fecha'].day} de {dias_del_mes}")
        if m["dias_con_venta"] < dias_del_mes / 2:
            motivos.append(f"solo {m['dias_con_venta']} días con venta")
        if (anio, mes) == (hoy.year, hoy.month):
            motivos.append("es el mes en curso")
        meses.append({
            **m,
            "promedio_ingresos_por_dia": m["ingresos"] / m["dias_con_venta"],
            "parece_incompleto": bool(motivos),
            "motivo_incompleto": "; ".join(motivos) if motivos else None,
        })
    return meses


def advertencias_del_periodo(ventas: pd.DataFrame, hoy: dt.date | None = None) -> list[str]:
    """Avisos que aplican a cualquier análisis de estas filas: meses incompletos y costos faltantes."""
    avisos = []
    incompletos = [m for m in meses_disponibles(ventas, hoy) if m["parece_incompleto"]]
    for m in incompletos:
        avisos.append(
            f"El mes {m['mes']} parece incompleto ({m['motivo_incompleto']}): compara promedios por día con venta, no totales."
        )
    sin_costo = int(ventas["costo"].isna().sum())
    rellenadas = int(ventas["costo_rellenado"].sum()) if "costo_rellenado" in ventas else 0
    if sin_costo == len(ventas):
        avisos.append("No hay costos en estos datos: no se puede calcular utilidad ni margen.")
    elif sin_costo:
        avisos.append(f"{sin_costo} fila(s) no tienen costo conocido y quedan fuera de la utilidad estimada.")
    if rellenadas:
        avisos.append(f"En {rellenadas} fila(s) el COSTO venía vacío y se usó el último costo conocido del servicio.")
    return avisos


# --------------------------------------------------------------------------------------
# Catálogo: precio y costo vigentes
# --------------------------------------------------------------------------------------

def catalogo_servicios(ventas: pd.DataFrame) -> pd.DataFrame:
    """Un renglón por servicio (CLAVE) con su precio y costo vigentes (venta más reciente).

    Requiere que 'ventas' venga en orden cronológico, como la entrega datos.cargar_ventas.
    """
    filas = []
    for clave, grupo in ventas.groupby("clave", sort=False):
        ultima = grupo.iloc[-1]
        costos = grupo["costo"].dropna()
        costo = float(costos.iloc[-1]) if len(costos) else None
        precio = float(ultima["precio"])
        filas.append({
            "clave": clave,
            "nombre": ultima["nombre"],
            "paquete": ultima["paquete"],
            "vehiculo": ultima["vehiculo"],
            "precio": precio,
            "costo": costo,
            "margen": (precio - costo) / precio if costo is not None and precio else None,
            "unidades": float(grupo["cantidad"].sum()),
            "ingresos": float(grupo["total"].sum()),
            "cambio_precio": grupo["precio"].nunique() > 1,
            "cambio_costo": costos.nunique() > 1,
        })
    columnas = ["clave", "nombre", "paquete", "vehiculo", "precio", "costo", "margen", "unidades", "ingresos",
                "cambio_precio", "cambio_costo"]
    catalogo = pd.DataFrame(filas, columns=columnas)
    return catalogo.sort_values(["unidades", "ingresos"], ascending=False, kind="stable").reset_index(drop=True)


def cambios_de_valor(ventas_servicio: pd.DataFrame, columna: str) -> list[dict]:
    """Historia de un precio o costo: cada valor distinto con la fecha desde la que aparece."""
    historia: list[dict] = []
    for fecha, valor in zip(ventas_servicio["fecha"], ventas_servicio[columna]):
        if pd.isna(valor):
            continue
        if not historia or historia[-1]["valor"] != float(valor):
            historia.append({"valor": float(valor), "desde": fecha.date()})
    return historia


# --------------------------------------------------------------------------------------
# 5.1 Contexto de los datos
# --------------------------------------------------------------------------------------

def contexto_datos(ventas: pd.DataFrame, reporte: ReporteCarga, glosario: dict, hoy: dt.date | None = None) -> dict:
    hoy = hoy or dt.date.today()
    catalogo = catalogo_servicios(ventas)
    filas_catalogo = [
        [f.clave, f.nombre, f.precio, f.costo, None if f.margen is None or pd.isna(f.margen) else round(f.margen * 100, 1)]
        for f in catalogo.head(LIMITE_CATALOGO).itertuples()
    ]
    vehiculos_glosario = glosario.get("vehiculos", {})
    paquetes_glosario = glosario.get("paquetes", {})
    dias = ventas.drop_duplicates("fecha")["dia_semana"].value_counts()
    clientes = ventas["cliente"].value_counts()
    return {
        "fecha_de_hoy": hoy,
        "archivos": [{"archivo": a["archivo"], "hojas": [h["hoja"] for h in a["hojas_leidas"]]} for a in reporte.archivos],
        "rango_fechas": {"inicio": reporte.fecha_min, "fin": reporte.fecha_max},
        "meses_disponibles": [
            {"mes": m["mes"], "primera_fecha": m["primera_fecha"], "ultima_fecha": m["ultima_fecha"],
             "dias_con_venta": m["dias_con_venta"], "notas": m["notas"], "ingresos": m["ingresos"],
             "parece_incompleto": m["parece_incompleto"]}
            for m in meses_disponibles(ventas, hoy)
        ],
        "total_notas": int(ventas["nnota"].nunique()),
        "total_servicios": int(len(catalogo)),
        "catalogo": {
            # El paquete y el vehículo de cada servicio son las dos mitades de su clave; no se
            # repiten en columnas aparte para no gastar la ventana de contexto del modelo.
            "columnas": ["clave", "nombre_corto", "precio_vigente", "costo_vigente", "margen_pct"],
            "formato_de_la_clave": "PAQUETE - VEHICULO",
            "servicios": filas_catalogo,
            "truncado": len(catalogo) > LIMITE_CATALOGO,
            "nota": "Ordenado de más a menos vendido. Precio y costo vigentes son los de la venta más reciente.",
        },
        "paquetes": sorted(catalogo["paquete"].unique()),
        "significado_de_paquetes": {p: paquetes_glosario[p] for p in sorted(catalogo["paquete"].unique()) if p in paquetes_glosario},
        "vehiculos": {v: vehiculos_glosario.get(v) for v in sorted(catalogo["vehiculo"].unique()) if v != SIN_VEHICULO},
        "formas_de_pago": sorted(ventas["tventa"].unique()),
        "clientes": {"distintos": int(len(clientes)), "ejemplos": list(clientes.index[:10])},
        "dias_observados_por_dia_semana": {DIAS_SEMANA[d]: int(dias.get(d, 0)) for d in range(7)},
        "saltos_en_numeracion_de_notas": reporte.saltos_numeracion,
        "advertencias": list(reporte.advertencias),
        # Va al final a propósito: es lo último que lee el modelo antes de contestar.
        "siguiente_paso": "Este resultado solo dice qué datos existen; no trae utilidad, días, horas ni rankings. "
                          "Para responder con cifras llama ahora a la herramienta de análisis que corresponda "
                          "(por ejemplo, para comparar meses, la que agrupa las ventas por mes).",
    }


# --------------------------------------------------------------------------------------
# 5.2 Resumen de ventas
# --------------------------------------------------------------------------------------

def resumen_ventas(ventas: pd.DataFrame, hoy: dt.date | None = None) -> dict:
    metricas = _metricas(ventas)
    por_nota = ventas.groupby("nnota")["total"].sum()
    por_dia = ventas.groupby("fecha")["total"].sum()
    notas_por_dia = ventas.groupby("fecha")["nnota"].nunique()
    mejor, peor = por_dia.idxmax(), por_dia.idxmin()

    formas = []
    for forma, grupo in ventas.groupby("tventa", sort=True):
        monto = float(grupo["total"].sum())
        formas.append({"forma_pago": forma, "monto": monto, "notas": int(grupo["nnota"].nunique()),
                       "porcentaje": _pct(monto, metricas["ingresos"])})
    formas.sort(key=lambda f: f["monto"], reverse=True)

    resultado = {
        "ingresos": metricas["ingresos"],
        "costo": metricas["costo"],
        "utilidad_estimada": metricas["utilidad_estimada"],
        "margen_pct": metricas["margen_pct"],
        "notas": metricas["notas"],
        "unidades_vendidas": metricas["unidades"],
        "ticket_promedio": float(por_nota.mean()),
        "ticket_mediano": float(por_nota.median()),
        "dias_con_venta": int(len(por_dia)),
        "promedio_ingresos_por_dia_con_venta": float(por_dia.mean()),
        "mejor_dia": {"fecha": mejor, "dia": DIAS_SEMANA[mejor.day_of_week], "ingresos": float(por_dia[mejor]),
                      "notas": int(notas_por_dia[mejor])},
        "peor_dia": {"fecha": peor, "dia": DIAS_SEMANA[peor.day_of_week], "ingresos": float(por_dia[peor]),
                     "notas": int(notas_por_dia[peor])},
        "por_forma_de_pago": formas,
        "nota_utilidad": NOTA_UTILIDAD,
    }
    if ventas["mes"].nunique() > 1:
        resultado["por_mes"] = desglose_por_mes(ventas, hoy)
    return resultado


def desglose_por_mes(ventas: pd.DataFrame, hoy: dt.date | None = None) -> list[dict]:
    """Un renglón por mes con su variación contra el mes anterior presente en el periodo."""
    info = {m["mes"]: m for m in meses_disponibles(ventas, hoy)}
    filas = []
    anterior = None
    for mes, grupo in ventas.groupby("mes", sort=True):
        m = _metricas(grupo)
        dias = int(grupo["fecha"].nunique())
        fila = {
            "mes": mes,
            "ingresos": m["ingresos"],
            "utilidad_estimada": m["utilidad_estimada"],
            "margen_pct": m["margen_pct"],
            "notas": m["notas"],
            "dias_con_venta": dias,
            "promedio_ingresos_por_dia": m["ingresos"] / dias,
            "parece_incompleto": info[mes]["parece_incompleto"],
            "variacion_ingresos_pct": None,
            "variacion_promedio_diario_pct": None,
        }
        if anterior is not None:
            fila["variacion_ingresos_pct"] = _pct(fila["ingresos"] - anterior["ingresos"], anterior["ingresos"])
            fila["variacion_promedio_diario_pct"] = _pct(
                fila["promedio_ingresos_por_dia"] - anterior["promedio_ingresos_por_dia"], anterior["promedio_ingresos_por_dia"])
        filas.append(fila)
        anterior = fila
    return filas


# --------------------------------------------------------------------------------------
# 5.3 Ventas agrupadas
# --------------------------------------------------------------------------------------

def _fila_grupo(etiqueta: Any, grupo: pd.DataFrame) -> dict:
    m = _metricas(grupo)
    return {"grupo": etiqueta, "ingresos": m["ingresos"], "utilidad_estimada": m["utilidad_estimada"],
            "notas": m["notas"], "ticket_promedio": m["ticket_promedio"]}


def _destacados(grupos: list[dict], metrica: str, cuantos: int = 3) -> dict:
    validos = [g for g in grupos if g.get(metrica) is not None]
    ordenados = sorted(validos, key=lambda g: g[metrica], reverse=True)
    cuantos = min(cuantos, max(1, len(ordenados) // 2))
    return {
        "metrica": metrica,
        "mas_altos": [{"grupo": g["grupo"], metrica: g[metrica]} for g in ordenados[:cuantos]],
        "mas_bajos": [{"grupo": g["grupo"], metrica: g[metrica]} for g in ordenados[::-1][:cuantos]],
    }


def ventas_agrupadas(ventas: pd.DataFrame, agrupar_por: str, hoy: dt.date | None = None) -> dict:
    advertencias: list[str] = []
    metrica = "ingresos"
    extra: dict[str, Any] = {}

    if agrupar_por == "dia":
        grupos = []
        for fecha, grupo in ventas.groupby("fecha", sort=True):
            fila = _fila_grupo(fecha, grupo)
            fila["dia"] = DIAS_SEMANA[fecha.day_of_week]
            grupos.append(fila)

    elif agrupar_por == "semana":
        lunes = ventas["fecha"] - pd.to_timedelta(ventas["dia_semana"], unit="D")
        grupos = []
        for inicio, grupo in ventas.groupby(lunes, sort=True):
            fila = _fila_grupo(f"semana del {inicio.date()}", grupo)
            fila.update({"inicio": inicio, "fin": inicio + pd.Timedelta(days=6), "dias_con_venta": int(grupo["fecha"].nunique())})
            grupos.append(fila)

    elif agrupar_por == "mes":
        info = {m["mes"]: m for m in meses_disponibles(ventas, hoy)}
        grupos = []
        for mes, grupo in ventas.groupby("mes", sort=True):
            fila = _fila_grupo(mes, grupo)
            dias = int(grupo["fecha"].nunique())
            fila.update({"dias_con_venta": dias, "promedio_ingresos_por_dia": fila["ingresos"] / dias,
                         "parece_incompleto": info[mes]["parece_incompleto"]})
            grupos.append(fila)
        extra["nota"] = "Para comparar meses incompletos usa promedio_ingresos_por_dia (por día con venta), no el total."

    elif agrupar_por == "dia_semana":
        # Promedios por día observado: un día de la semana con más fechas no debe parecer mejor.
        metrica = "promedio_ingresos_por_dia"
        grupos = []
        for dia, grupo in ventas.groupby("dia_semana", sort=True):
            m = _metricas(grupo)
            observados = int(grupo["fecha"].nunique())
            grupos.append({
                "grupo": DIAS_SEMANA[dia],
                "dias_observados": observados,
                "promedio_ingresos_por_dia": m["ingresos"] / observados,
                "promedio_utilidad_por_dia": None if m["utilidad_estimada"] is None else m["utilidad_estimada"] / observados,
                "promedio_notas_por_dia": m["notas"] / observados,
                "ticket_promedio": m["ticket_promedio"],
            })
        pocos = [g["grupo"] for g in grupos if g["dias_observados"] < MIN_DIAS_OBSERVADOS]
        if pocos:
            advertencias.append(
                f"Pocas observaciones (menos de {MIN_DIAS_OBSERVADOS} días) para: {', '.join(pocos)}. "
                "La comparación entre días de la semana es débil con tan poca historia."
            )
        extra["nota"] = "dias_observados = fechas con venta de ese día de la semana. Los valores son promedios por día, no sumas."

    elif agrupar_por == "hora":
        metrica = "promedio_notas_por_dia"
        con_hora = ventas[ventas["hora_num"].notna()]
        sin_hora = int(len(ventas) - len(con_hora))
        if sin_hora:
            advertencias.append(f"{sin_hora} fila(s) sin hora legible quedaron fuera del análisis por hora.")
        if con_hora.empty:
            raise ErrorValidacion("Ninguna venta del periodo tiene hora legible: no se puede agrupar por hora.",
                                  parametro="agrupar_por", valor_recibido="hora",
                                  como_corregir="Usa otra agrupación, por ejemplo dia_semana.")
        observados = int(con_hora["fecha"].nunique())
        grupos = []
        for hora, grupo in con_hora.groupby("hora_num", sort=True):
            m = _metricas(grupo)
            grupos.append({
                "grupo": f"{int(hora):02d}:00-{int(hora):02d}:59",
                "dias_con_actividad": int(grupo["fecha"].nunique()),
                "promedio_notas_por_dia": m["notas"] / observados,
                "promedio_ingresos_por_dia": m["ingresos"] / observados,
                "promedio_utilidad_por_dia": None if m["utilidad_estimada"] is None else m["utilidad_estimada"] / observados,
                "ticket_promedio": m["ticket_promedio"],
            })
        extra["dias_observados"] = observados
        extra["nota"] = ("Promedios por día observado (días con venta del periodo). dias_con_actividad = días en que "
                         "hubo al menos una venta en esa hora. Las horas que no aparecen no tuvieron ventas.")
        if observados < MIN_DIAS_OBSERVADOS:
            advertencias.append(f"Solo se observaron {observados} dia(s): el patrón por hora es poco confiable.")

    elif agrupar_por == "forma_pago":
        grupos = [_fila_grupo(forma, grupo) for forma, grupo in ventas.groupby("tventa", sort=True)]
        total = float(ventas["total"].sum())
        for g in grupos:
            g["porcentaje"] = _pct(g["ingresos"], total)
        grupos.sort(key=lambda g: g["ingresos"], reverse=True)

    elif agrupar_por == "cliente":
        grupos = [_fila_grupo(cliente, grupo) for cliente, grupo in ventas.groupby("cliente", sort=True)]
        grupos.sort(key=lambda g: g["ingresos"], reverse=True)
        if len(grupos) == 1:
            advertencias.append(f"Todas las ventas están registradas a nombre de '{grupos[0]['grupo']}': "
                                "no se pueden analizar clientes frecuentes.")
    else:  # el servidor ya válido el enum; esto protege a quien use la función directamente
        raise ErrorValidacion("El valor de 'agrupar_por' no es válido.", parametro="agrupar_por", valor_recibido=agrupar_por,
                              como_corregir=f"Usa uno de: {', '.join(AGRUPACIONES)}.")

    resultado: dict[str, Any] = {"agrupar_por": agrupar_por, "total_grupos": len(grupos)}
    resultado["destacados"] = _destacados(grupos, metrica)
    truncado = len(grupos) > LIMITE_LISTA
    if truncado:
        # Se conservan los más recientes (día/semana) o los de mayor ingreso (cliente).
        grupos = grupos[-LIMITE_LISTA:] if agrupar_por in ("dia", "semana", "mes") else grupos[:LIMITE_LISTA]
        advertencias.append(f"La lista se recortó a {LIMITE_LISTA} grupos de {resultado['total_grupos']}; "
                            "'destacados' si considera todos. Usa un periodo más corto o una agrupación más amplia.")
    resultado.update({"truncado": truncado, **extra, "grupos": grupos, "advertencias": advertencias})
    # Cada llamada agrupa de una sola forma. Esta nota va al final (es lo último que lee el
    # modelo) para que no olvide la otra mitad cuando le preguntan por días y por horas a la vez.
    if agrupar_por == "dia_semana":
        resultado["siguiente_paso"] = ("Instrucción para el asistente (no la menciones al usuario): si la pregunta también pide "
                                       "horas, llama ahora a esta misma herramienta con agrupar_por='hora' y responde después "
                                       "con los dos resultados.")
    elif agrupar_por == "hora":
        resultado["siguiente_paso"] = ("Instrucción para el asistente (no la menciones al usuario): si la pregunta también pide "
                                       "días de la semana, llama ahora a esta misma herramienta con agrupar_por='dia_semana' "
                                       "y responde después con los dos resultados.")
    return resultado


# --------------------------------------------------------------------------------------
# 5.4 Ranking de servicios
# --------------------------------------------------------------------------------------

AGRUPACIONES_RANKING = ["servicio", "paquete", "vehiculo"]
ORDENES_RANKING = ["cantidad", "ingresos", "utilidad", "margen"]
SENTIDOS_RANKING = ["mayor", "menor"]


def ranking_servicios(ventas: pd.DataFrame, agrupar_por: str = "servicio", ordenar_por: str = "cantidad",
                      orden: str = "mayor", top_n: int = 5, solo_servicio: str | None = None) -> dict:
    """Ranking de servicios, paquetes o tipos de vehículo.

    Con 'solo_servicio' (una CLAVE) devuelve únicamente ese servicio con su lugar en el
    ranking: sirve para contestar "¿cuánto vendí de tal servicio?".
    """
    if solo_servicio is not None:
        agrupar_por = "servicio"
    columna = {"servicio": "clave", "paquete": "paquete", "vehiculo": "vehiculo"}[agrupar_por]
    total_ingresos = float(ventas["total"].sum())
    elementos = []
    for nombre, grupo in ventas.groupby(columna, sort=True):
        m = _metricas(grupo)
        fila = {
            "nombre": nombre,
            "unidades": m["unidades"],
            "ingresos": m["ingresos"],
            "utilidad_estimada": m["utilidad_estimada"],
            "margen_pct": m["margen_pct"],
            "precio_promedio": m["ingresos"] / m["unidades"] if m["unidades"] else None,
            "participacion_en_ingresos_pct": _pct(m["ingresos"], total_ingresos),
        }
        if agrupar_por == "servicio":
            fila["nombre_corto"] = grupo["nombre"].iloc[-1]
        if agrupar_por in ("paquete", "servicio"):
            # Distingue los paquetes de lavado de los servicios complementarios (lo que no es PAQUETE N).
            fila["tipo"] = "paquete" if _numero_paquete(separar_clave(nombre)[0]) is not None else "extra"
        elementos.append(fila)

    campo = {"ingresos": "ingresos", "cantidad": "unidades", "utilidad": "utilidad_estimada", "margen": "margen_pct"}[ordenar_por]
    con_valor = [e for e in elementos if e[campo] is not None]
    sin_valor = [e for e in elementos if e[campo] is None]
    descendente = orden == "mayor"
    # Desempate estable por ingresos para que el resultado sea siempre el mismo.
    con_valor.sort(key=lambda e: (e[campo], e["ingresos"]), reverse=descendente)
    ordenados = con_valor + sin_valor
    advertencias = []
    if solo_servicio is not None:
        encontrados = [{"posicion": i + 1, **e} for i, e in enumerate(ordenados) if e["nombre"] == solo_servicio]
        if not encontrados:
            advertencias.append(f"El servicio {solo_servicio} existe en el catálogo pero no tuvo ventas en este periodo.")
        return {
            "servicio_consultado": solo_servicio, "ordenar_por": ordenar_por, "orden": orden,
            "total_elementos": len(ordenados),
            "ranking": encontrados,
            "nota_utilidad": NOTA_UTILIDAD,
            "advertencias": advertencias,
        }
    if sin_valor and ordenar_por in ("utilidad", "margen"):
        advertencias.append(f"{len(sin_valor)} elemento(s) no tienen costo conocido y van al final del ranking.")
    if orden == "menor":
        advertencias.append("El ranking solo incluye lo que tuvo al menos una venta en el periodo.")
    hay_paquetes = any(e.get("tipo") == "paquete" for e in ordenados)
    if hay_paquetes and any(e.get("tipo") == "extra" for e in ordenados[:top_n]):
        advertencias.append("Los elementos con tipo 'extra' son servicios complementarios, no paquetes de lavado: "
                            "si preguntan por paquetes, responde con los de tipo 'paquete' y menciona los extras aparte.")
    resultado = {
        "agrupar_por": agrupar_por, "ordenar_por": ordenar_por, "orden": orden,
        "total_elementos": len(ordenados),
        "truncado": len(ordenados) > top_n,
        "ranking": [{"posicion": i + 1, **e} for i, e in enumerate(ordenados[:top_n])],
    }
    # El otro extremo del ranking, para poder contestar "el más y el menos vendido" con una
    # sola llamada. Si hay paquetes de lavado se toma entre ellos, no entre los extras.
    solo_paquetes = [e for e in con_valor if e.get("tipo") == "paquete"]
    candidatos = solo_paquetes or con_valor
    if candidatos and candidatos[-1] not in ordenados[:top_n]:
        extremo = "más bajo" if descendente else "más alto"
        aclaracion = " entre los paquetes de lavado (sin contar extras)" if solo_paquetes and len(solo_paquetes) < len(con_valor) else ""
        resultado["otro_extremo"] = {"que_es": f"el {extremo} según {ordenar_por}{aclaracion}",
                                     "posicion": ordenados.index(candidatos[-1]) + 1, **candidatos[-1]}
    return {
        **resultado,
        "nota_utilidad": NOTA_UTILIDAD,
        "advertencias": advertencias,
    }


# --------------------------------------------------------------------------------------
# Punto de equilibrio de un descuento
# --------------------------------------------------------------------------------------

def puntos_equilibrio(margen: float | None, descuento: float) -> dict:
    """Cuánto más hay que vender para no perder con un descuento. Todo en fracciones del precio.

    - Para igualar INGRESOS:  incremento = d / (1 - d)
    - Para igualar UTILIDAD:  incremento = d / (m - d)   si d < m
      Si d >= m no existe: se vende al costo o con pérdida, y ningún volumen lo compensa.
    Devuelve los incrementos como fracción (0.25 = vender 25 % más) o None cuando no existen.
    """
    ingresos = descuento / (1 - descuento) if descuento < 1 else None
    utilidad = None
    if margen is not None and descuento < margen:
        utilidad = descuento / (margen - descuento)
    return {"ingresos": ingresos, "utilidad": utilidad}


def descuento_sugerido(margen: float | None) -> float | None:
    """Descuento que se puede proponer para un servicio, en función de SU margen.

    Regla: no más de la mitad del margen, redondeado hacia abajo a puntos enteros. Si eso queda
    por debajo de un descuento que el cliente note, se devuelve None (mejor no bajar el precio).
    """
    if margen is None or pd.isna(margen) or margen <= 0:
        return None
    puntos = math.floor(round(margen * FRACCION_MAXIMA_DEL_MARGEN * 100, 6))
    descuento = puntos / 100
    return descuento if descuento >= DESCUENTO_MINIMO_ATRACTIVO else None


def _campos_descuento(margen: float | None, descuento: float | None) -> dict:
    """Los campos comunes de una sugerencia que baja el precio de un servicio."""
    equilibrio = puntos_equilibrio(margen, descuento) if descuento is not None else {"ingresos": None, "utilidad": None}
    return {
        "margen_pct": None if margen is None else margen * 100,
        "descuento_sugerido_pct": None if descuento is None else descuento * 100,
        "descuento_maximo_sin_perdida_pct": None if margen is None else margen * 100,
        "equilibrio": {
            "vender_mas_para_igualar_ingresos_pct": None if equilibrio["ingresos"] is None else equilibrio["ingresos"] * 100,
            "vender_mas_para_igualar_utilidad_pct": None if equilibrio["utilidad"] is None else equilibrio["utilidad"] * 100,
        },
    }


# --------------------------------------------------------------------------------------
# 5.6 Simular descuento
# --------------------------------------------------------------------------------------

def simular_descuento(ventas_periodo: pd.DataFrame, ventas_todas: pd.DataFrame, clave: str, descuento_pct: float,
                      incremento_demanda_pct: float | None = None) -> dict:
    """Simula un descuento sobre un servicio usando su precio y costo vigentes.

    ventas_periodo: base histórica (lo que se vendió en el periodo elegido).
    ventas_todas:   todos los datos, para tomar precio y costo de la venta más reciente.
    """
    advertencias: list[str] = []
    del_servicio = ventas_todas[ventas_todas["clave"] == clave]
    ultima = del_servicio.iloc[-1]
    precio = float(ultima["precio"])
    costos = del_servicio["costo"].dropna()
    costo = float(costos.iloc[-1]) if len(costos) else None
    margen = (precio - costo) / precio if costo is not None and precio else None
    d = descuento_pct / 100
    precio_descuento = precio * (1 - d)

    base = ventas_periodo[ventas_periodo["clave"] == clave]
    unidades_base = float(base["cantidad"].sum())
    m_base = _metricas(base) if len(base) else {"ingresos": 0.0, "utilidad_estimada": 0.0 if costo is not None else None}
    if unidades_base == 0:
        advertencias.append("El servicio no tuvo ventas en el periodo base: se muestra solo el análisis por unidad.")

    equilibrio = puntos_equilibrio(margen, d)

    def unidades_extra(incremento: float | None) -> int | None:
        if incremento is None or unidades_base == 0:
            return None
        return int(math.ceil(unidades_base * incremento - 1e-9))

    resultado: dict[str, Any] = {
        "servicio": {"clave": clave, "nombre_corto": ultima["nombre"]},
        "descuento_pct": descuento_pct,
        "precio_vigente": precio,
        "costo_vigente": costo,
        "margen_pct": None if margen is None else margen * 100,
        "precio_con_descuento": precio_descuento,
        "utilidad_por_unidad_antes": None if costo is None else precio - costo,
        "utilidad_por_unidad_despues": None if costo is None else precio_descuento - costo,
        "descuento_maximo_sin_perdida_pct": None if margen is None else margen * 100,
        "base_historica": {"unidades": unidades_base, "ingresos": m_base["ingresos"],
                           "utilidad_estimada": m_base["utilidad_estimada"]},
        "para_igualar_ingresos": {
            "vender_mas_pct": None if equilibrio["ingresos"] is None else equilibrio["ingresos"] * 100,
            "unidades_adicionales": unidades_extra(equilibrio["ingresos"]),
        },
        "para_igualar_utilidad": {
            "posible": equilibrio["utilidad"] is not None,
            "vender_mas_pct": None if equilibrio["utilidad"] is None else equilibrio["utilidad"] * 100,
            "unidades_adicionales": unidades_extra(equilibrio["utilidad"]),
        },
        "nota_utilidad": NOTA_UTILIDAD,
    }

    if margen is None:
        advertencias.append("Este servicio no tiene costo conocido: solo se puede calcular el equilibrio de ingresos.")
    elif d >= margen:
        resultado["para_igualar_utilidad"]["motivo"] = "El descuento iguala o supera el margen del servicio."
        advertencias.append(
            f"ATENCIÓN: un descuento de {descuento_pct:g} % iguala o supera el margen de este servicio ({margen * 100:.1f} %). "
            f"Cada unidad se venderia {'al costo' if math.isclose(d, margen) else 'con pérdida'}: "
            "ningún aumento de ventas recupera la utilidad."
        )

    # Si el precio o el costo cambiaron dentro del periodo analizado, se avisa.
    for columna, etiqueta in (("precio", "precio"), ("costo", "costo")):
        historia = cambios_de_valor(base, columna)
        if len(historia) > 1:
            resultado[f"cambios_de_{etiqueta}_en_el_periodo"] = historia
            advertencias.append(f"El {etiqueta} de este servicio cambió dentro del periodo; la simulación usa el vigente (el más reciente).")

    if incremento_demanda_pct is not None:
        unidades = unidades_base * (1 + incremento_demanda_pct / 100)
        # La comparación se hace a precio y costo vigentes para que solo cambie el descuento.
        ingresos_base = unidades_base * precio
        ingresos = unidades * precio_descuento
        proyeccion = {
            "incremento_demanda_pct": incremento_demanda_pct,
            "unidades": unidades,
            "ingresos": ingresos,
            "diferencia_ingresos": ingresos - ingresos_base,
            "utilidad_estimada": None,
            "diferencia_utilidad": None,
            "comparado_contra": "las mismas unidades base a precio y costo vigentes, sin descuento",
        }
        if costo is not None:
            utilidad_base = unidades_base * (precio - costo)
            utilidad = unidades * (precio_descuento - costo)
            proyeccion["utilidad_estimada"] = utilidad
            proyeccion["diferencia_utilidad"] = utilidad - utilidad_base
        resultado["proyeccion"] = proyeccion

    resultado["advertencias"] = advertencias
    return resultado


# --------------------------------------------------------------------------------------
# 5.5 Sugerir promociones
# --------------------------------------------------------------------------------------

_ORDEN_CONFIANZA = {"alta": 0, "media": 1, "baja": 2}


def _numero_paquete(paquete: str) -> int | None:
    coincidencia = _PATRON_PAQUETE.match(paquete)
    return int(coincidencia.group(1)) if coincidencia else None


def _economia_rebaja(precio: float, costo: float | None, rebaja: float, baja_el_precio: bool) -> dict:
    """Equilibrio de una rebaja expresada en pesos por unidad sobre un servicio.

    Sirve igual para un descuento directo (baja_el_precio=True) que para un regalo cuyo
    costo absorbe el negocio (baja_el_precio=False: el cliente paga lo mismo).
    """
    margen = (precio - costo) / precio if costo is not None and precio else None
    utilidad_unitaria = None if costo is None else precio - costo
    d = rebaja / precio if precio else 0.0
    igualar_ingresos = (d / (1 - d) if d < 1 else None) if baja_el_precio else 0.0
    igualar_utilidad = None
    if utilidad_unitaria is not None and rebaja < utilidad_unitaria:
        igualar_utilidad = rebaja / (utilidad_unitaria - rebaja)
    return {
        "margen_pct": None if margen is None else margen * 100,
        "descuento_sugerido_pct": d * 100,
        "descuento_maximo_sin_perdida_pct": None if margen is None else margen * 100,
        "equilibrio": {
            "vender_mas_para_igualar_ingresos_pct": None if igualar_ingresos is None else igualar_ingresos * 100,
            "vender_mas_para_igualar_utilidad_pct": None if igualar_utilidad is None else igualar_utilidad * 100,
        },
    }


def _servicio_gancho(estadisticas: pd.DataFrame) -> pd.Series | None:
    """Servicio para una promoción de día u horario: entre los de buen volumen, el de mayor margen."""
    minimo = max(MIN_UNIDADES_VOLUMEN, FRACCION_VOLUMEN_GANCHO * estadisticas["unidades_periodo"].sum())
    candidatos = estadisticas[(estadisticas["unidades_periodo"] >= minimo) & estadisticas["margen"].notna()]
    if candidatos.empty:
        candidatos = estadisticas[estadisticas["margen"].notna()]
    if candidatos.empty:
        return None
    return candidatos.sort_values(["margen", "unidades_periodo"], ascending=False, kind="stable").iloc[0]


def _texto_promo_gancho(gancho: pd.Series | None, cuando: str) -> tuple[str, dict]:
    """Propuesta y campos de descuento para una promoción ligada a un día u horario."""
    if gancho is None:
        return (f"Promoción {cuando} sin bajar precios (no hay costos para calcular un descuento seguro).",
                {**_campos_descuento(None, None), "servicio": None})
    descuento = descuento_sugerido(gancho["margen"])
    campos = {**_campos_descuento(gancho["margen"], descuento), "servicio": gancho["clave"]}
    if descuento is None:
        return (f"Promoción {cuando} que no baje el precio (un extra de cortesía de bajo costo o subir de paquete): "
                f"el servicio de mejor margen con buen volumen, {gancho['clave']}, solo tiene {gancho['margen'] * 100:.1f} % de margen "
                "y un descuento visible se lo comería.", campos)
    return (f"Promoción {cuando}: {descuento * 100:.0f} % de descuento en {gancho['clave']} "
            f"(precio {gancho['precio']:g} -> {gancho['precio'] * (1 - descuento):g}).", campos)


def sugerir_promociones(ventas_periodo: pd.DataFrame, ventas_todas: pd.DataFrame, max_sugerencias: int = 5,
                        glosario: dict | None = None, hoy: dt.date | None = None) -> dict:
    """Candidatos de promoción respaldados por datos, con reglas deterministas.

    El margen de cada servicio manda y se calcula de los datos (precio y costo vigentes).
    """
    notas_totales = int(ventas_periodo["nnota"].nunique())
    dias_totales = int(ventas_periodo["fecha"].nunique())
    if notas_totales < MIN_NOTAS_SUGERENCIAS or dias_totales < MIN_DIAS_SUGERENCIAS:
        raise ErrorValidacion(
            "El periodo tiene muy pocos datos para sugerir promociones con respaldo.",
            parametro="periodo", reintentar=False,
            como_corregir="Usa un periodo más amplio (por ejemplo periodo='todo').",
            datos_del_periodo={"notas": notas_totales, "dias_con_venta": dias_totales},
            minimo_necesario={"notas": MIN_NOTAS_SUGERENCIAS, "dias_con_venta": MIN_DIAS_SUGERENCIAS},
        )

    excluidos = {str(x).upper() for x in (glosario or {}).get("excluir_de_promociones", [])}
    catalogo = catalogo_servicios(ventas_todas)
    del_periodo = ventas_periodo.groupby("clave").agg(unidades_periodo=("cantidad", "sum"), ingresos_periodo=("total", "sum"),
                                                     notas_periodo=("nnota", "nunique"))
    est = catalogo.merge(del_periodo, left_on="clave", right_index=True, how="inner")
    est["utilidad_unitaria"] = est["precio"] - est["costo"]
    est["numero_paquete"] = est["paquete"].map(_numero_paquete)
    promocionables = est[~est["paquete"].isin(excluidos)]

    candidatos: dict[str, list[dict]] = {}
    omitidos: list[str] = []
    limitaciones = [NOTA_UTILIDAD,
                    "Las sugerencias son candidatos calculados con reglas sobre el historial; no garantizan que las ventas suban."]

    def agregar(tipo: str, impacto: float, sugerencia: dict) -> None:
        candidatos.setdefault(tipo, []).append({"tipo": tipo, **sugerencia, "_impacto": float(impacto)})

    def confianza_por_volumen(unidades: float) -> str:
        if unidades >= 3 * MIN_UNIDADES_VOLUMEN and dias_totales >= 2 * MIN_DIAS_SUGERENCIAS:
            return "alta"
        return "media" if unidades >= MIN_UNIDADES_VOLUMEN else "baja"

    # ---- 1. Subir de paquete ----------------------------------------------------------
    paquetes = promocionables[promocionables["numero_paquete"].notna() & promocionables["costo"].notna()]
    for vehiculo, grupo in paquetes.groupby("vehiculo"):
        grupo = grupo.sort_values(["precio", "numero_paquete"], kind="stable")
        for (_, base), (_, alto) in zip(grupo.iloc[:-1].iterrows(), grupo.iloc[1:].iterrows()):
            ganancia_extra = alto["utilidad_unitaria"] - base["utilidad_unitaria"]
            if (base["unidades_periodo"] < MIN_UNIDADES_VOLUMEN or alto["precio"] <= base["precio"] or ganancia_extra <= 0
                    or alto["precio"] > base["precio"] * (1 + SALTO_MAXIMO_UPSELL)
                    or base["unidades_periodo"] < RAZON_VOLUMEN_UPSELL * alto["unidades_periodo"]):
                continue
            diferencia = alto["precio"] - base["precio"]
            rebaja = float(math.floor(ganancia_extra * FRACCION_MAXIMA_DEL_MARGEN))
            if rebaja >= 1:
                propuesta = (f"A quien pide {base['clave']} ofrecerle subir a {alto['clave']} pagando {diferencia - rebaja:g} más "
                             f"en lugar de {diferencia:g}.")
            else:
                propuesta = (f"A quien pide {base['clave']} ofrecerle subir a {alto['clave']} por {diferencia:g} más, sin rebaja: "
                             "la diferencia de utilidad es muy chica para descontar.")
            campos = _economia_rebaja(alto["precio"], alto["costo"], rebaja, baja_el_precio=True)
            # En un upsell la rebaja solo la recibe quien sube: cada cliente que sube deja más
            # utilidad que antes, así que no hace falta vender más para no perder.
            campos["descuento_maximo_sin_perdida_pct"] = ganancia_extra / alto["precio"] * 100
            campos["equilibrio"] = {"vender_mas_para_igualar_ingresos_pct": 0.0, "vender_mas_para_igualar_utilidad_pct": 0.0,
                                    "nota": "No requiere vender más: se gana desde el primer cliente que sube de paquete, "
                                            "siempre que la rebaja se de solo a quien iba a comprar el paquete base."}
            agregar("subir_de_paquete", base["unidades_periodo"] * (ganancia_extra - rebaja), {
                "propuesta": propuesta, "servicio": alto["clave"], "confianza": confianza_por_volumen(base["unidades_periodo"]),
                "evidencia": {
                    "vehiculo": vehiculo, "paquete_base": base["clave"], "unidades_paquete_base": base["unidades_periodo"],
                    "paquete_siguiente": alto["clave"], "unidades_paquete_siguiente": alto["unidades_periodo"],
                    "diferencia_de_precio": diferencia, "utilidad_por_unidad_base": base["utilidad_unitaria"],
                    "utilidad_por_unidad_siguiente": alto["utilidad_unitaria"],
                    "utilidad_extra_por_cliente_que_sube": ganancia_extra - rebaja,
                }, **campos,
            })

    # ---- 2. Extras poco vendidos ------------------------------------------------------
    extras = promocionables[promocionables["numero_paquete"].isna() & promocionables["costo"].notna()]
    for _, extra in extras.sort_values("costo", kind="stable").iterrows():
        participacion = extra["notas_periodo"] / notas_totales
        if participacion >= UMBRAL_EXTRA_POCO_VENDIDO:
            continue
        # Anfitrión: un paquete del mismo vehículo, con buen volumen, cuya utilidad aguante el regalo.
        anfitriones = paquetes[(paquetes["vehiculo"] == extra["vehiculo"])
                               & (paquetes["unidades_periodo"] >= MIN_UNIDADES_VOLUMEN)
                               & (paquetes["utilidad_unitaria"] * FRACCION_MAXIMA_DEL_MARGEN >= extra["costo"])]
        evidencia = {"extra": extra["clave"], "unidades_del_extra": extra["unidades_periodo"],
                     "notas_con_el_extra_pct": participacion * 100, "precio_del_extra": extra["precio"],
                     "costo_del_extra": extra["costo"]}
        if not anfitriones.empty:
            anfitrion = anfitriones.sort_values("unidades_periodo", ascending=False, kind="stable").iloc[0]
            campos = _economia_rebaja(anfitrion["precio"], anfitrion["costo"], extra["costo"], baja_el_precio=False)
            campos["descuento_sugerido_pct"] = None
            evidencia.update({"paquete_anfitrion": anfitrion["clave"], "unidades_del_anfitrion": anfitrion["unidades_periodo"],
                              "utilidad_por_unidad_del_anfitrion": anfitrion["utilidad_unitaria"],
                              "costo_de_regalarlo_por_venta": extra["costo"],
                              "utilidad_por_unidad_con_regalo": anfitrion["utilidad_unitaria"] - extra["costo"]})
            agregar("extra_poco_vendido", anfitrion["unidades_periodo"] * (anfitrion["utilidad_unitaria"] - extra["costo"]), {
                "propuesta": f"Incluir {extra['clave']} de regalo al comprar {anfitrion['clave']}: regalarlo cuesta "
                             f"{extra['costo']:g} por venta (su costo), no su precio de {extra['precio']:g}.",
                "servicio": anfitrion["clave"], "confianza": "media" if notas_totales >= 3 * MIN_NOTAS_SUGERENCIAS else "baja",
                "evidencia": evidencia, **campos,
            })
        else:
            descuento = descuento_sugerido(extra["margen"])
            if descuento is None:
                propuesta = (f"Ofrecer {extra['clave']} activamente al cobrar, sin descuento: su margen ({extra['margen'] * 100:.1f} %) "
                             "no aguanta una rebaja y ningún paquete del mismo vehículo tiene utilidad suficiente para regalarlo.")
            else:
                propuesta = (f"Ofrecer {extra['clave']} a precio reducido ({descuento * 100:.0f} % menos: "
                             f"{extra['precio'] * (1 - descuento):g}) al comprar cualquier paquete.")
            # Entre los extras sin anfitrión se prefiere el más barato de producir.
            agregar("extra_poco_vendido", -extra["costo"], {
                "propuesta": propuesta, "servicio": extra["clave"], "confianza": "baja", "evidencia": evidencia,
                **_campos_descuento(extra["margen"], descuento),
            })

    # ---- 3. Día flojo -----------------------------------------------------------------
    gancho = _servicio_gancho(promocionables)
    por_fecha = ventas_periodo.groupby("fecha").agg(ingresos=("total", "sum"), dia=("dia_semana", "first"))
    por_dia = por_fecha.groupby("dia")["ingresos"].agg(["mean", "count"])
    if len(por_dia) >= 2:
        promedio_general = float(por_dia["mean"].mean())
        dia_flojo = int(por_dia["mean"].idxmin())
        promedio_flojo, observados = float(por_dia.loc[dia_flojo, "mean"]), int(por_dia.loc[dia_flojo, "count"])
        if promedio_flojo < UMBRAL_DIA_FLOJO * promedio_general:
            if observados >= 2 * MIN_DIAS_OBSERVADOS:
                confianza = "alta"
            elif observados >= MIN_DIAS_OBSERVADOS:
                confianza = "media"
            else:
                confianza = "baja"
            propuesta, campos = _texto_promo_gancho(gancho, f"de los {DIAS_SEMANA[dia_flojo]}")
            agregar("dia_flojo", (promedio_general - promedio_flojo) * observados, {
                "propuesta": propuesta, "confianza": confianza,
                "evidencia": {"dia": DIAS_SEMANA[dia_flojo], "dias_observados": observados,
                              "promedio_ingresos_ese_dia": promedio_flojo, "promedio_ingresos_general_por_dia": promedio_general,
                              "porcentaje_del_promedio_general": promedio_flojo / promedio_general * 100},
                **campos,
            })
        else:
            omitidos.append("dia_flojo: ningún día de la semana queda claramente por debajo del promedio.")
        if observados < MIN_DIAS_OBSERVADOS:
            limitaciones.append(f"Solo hay {observados} {DIAS_SEMANA[dia_flojo]} observado(s): la comparación por día de la semana es débil.")

    # ---- 4. Horas valle ---------------------------------------------------------------
    con_hora = ventas_periodo[ventas_periodo["hora_num"].notna()]
    if not con_hora.empty:
        dias_hora = int(con_hora["fecha"].nunique())
        por_hora = con_hora.groupby("hora_num").agg(notas=("nnota", "nunique"), dias=("fecha", "nunique"))
        operadas = por_hora[por_hora["dias"] >= FRACCION_DIAS_PARA_OPERAR * dias_hora].copy()
        if len(operadas) >= 3:
            operadas["notas_por_dia"] = operadas["notas"] / dias_hora
            promedio_hora = float(operadas["notas_por_dia"].mean())
            valle = operadas[operadas["notas_por_dia"] < UMBRAL_HORA_VALLE * promedio_hora]
            if not valle.empty:
                horas = sorted(int(h) for h in valle.index)
                franjas: list[list[int]] = []
                for h in horas:                       # se juntan las horas contiguas en franjas
                    if franjas and h == franjas[-1][-1] + 1:
                        franjas[-1].append(h)
                    else:
                        franjas.append([h])
                textos = [f"{f[0]:02d}:00 a {f[-1] + 1:02d}:00" for f in franjas]
                propuesta, campos = _texto_promo_gancho(gancho, f"por horario ({' y '.join(textos)})")
                if dias_hora >= 2 * MIN_DIAS_SUGERENCIAS:
                    confianza = "alta"
                elif dias_hora >= MIN_DIAS_OBSERVADOS:
                    confianza = "media"
                else:
                    confianza = "baja"
                agregar("hora_valle", (promedio_hora - float(valle["notas_por_dia"].mean())) * len(valle) * dias_hora, {
                    "propuesta": propuesta, "confianza": confianza,
                    "evidencia": {"franjas": textos, "dias_observados": dias_hora,
                                  "promedio_notas_por_dia_en_esas_horas": float(valle["notas_por_dia"].mean()),
                                  "promedio_notas_por_dia_por_hora_operada": promedio_hora,
                                  "horario_operado": f"{int(operadas.index.min()):02d}:00 a {int(operadas.index.max()) + 1:02d}:00"},
                    **campos,
                })
            else:
                omitidos.append("hora_valle: ninguna hora operada queda claramente por debajo del promedio.")

    # ---- 5. Baja rotación -------------------------------------------------------------
    unidades_totales = float(ventas_periodo["cantidad"].sum())
    limite_unidades = max(2.0, FRACCION_BAJA_ROTACION * unidades_totales)
    lentos = promocionables[promocionables["unidades_periodo"] <= limite_unidades]
    if not lentos.empty:
        principal = lentos.sort_values(["utilidad_unitaria", "precio"], ascending=False, kind="stable", na_position="last").iloc[0]
        descuento = descuento_sugerido(principal["margen"])
        otros = [f"{f.clave} ({f.unidades_periodo:g})" for f in lentos.sort_values("unidades_periodo", kind="stable").itertuples()
                 if f.clave != principal["clave"]][:5]
        if descuento is None:
            propuesta = (f"Impulsar {principal['clave']} sin bajar el precio (mencionarlo al cobrar o incluirle un extra de bajo costo); "
                         "si sigue sin moverse, revisar si conviene mantenerlo en el menu.")
        else:
            propuesta = (f"Promoción de impulso para {principal['clave']}: {descuento * 100:.0f} % de descuento por tiempo limitado; "
                         "si no reacciona, revisar si conviene mantenerlo en el menu.")
        agregar("baja_rotacion", (principal["utilidad_unitaria"] if pd.notna(principal["utilidad_unitaria"]) else 0.0), {
            "propuesta": propuesta, "servicio": principal["clave"],
            "confianza": "media" if dias_totales >= 4 * MIN_DIAS_SUGERENCIAS else "baja",
            "evidencia": {"servicio": principal["clave"], "unidades_en_el_periodo": principal["unidades_periodo"],
                          "dias_con_venta_del_periodo": dias_totales, "servicios_de_baja_rotacion": int(len(lentos)),
                          "otros_con_pocas_unidades": otros, "criterio_unidades_maximas": limite_unidades},
            **_campos_descuento(principal["margen"] if pd.notna(principal["margen"]) else None, descuento),
        })

    # ---- 6. Servicio a la baja (necesita dos meses comparables) -----------------------
    meses = [m for m in meses_disponibles(ventas_periodo, hoy) if m["dias_con_venta"] >= MIN_DIAS_MES_COMPARABLE]
    if len(meses) >= 2:
        # Se compara el primer mes comparable del periodo contra el más reciente, siempre en
        # unidades por día con venta (así un mes incompleto no parece una caída).
        anterior, ultimo = meses[0], meses[-1]
        tasas = pd.DataFrame({
            m["mes"]: ventas_periodo[ventas_periodo["mes"] == m["mes"]].groupby("clave")["cantidad"].sum() / m["dias_con_venta"]
            for m in meses
        }).fillna(0.0)
        comparacion = pd.DataFrame({"antes": tasas[anterior["mes"]], "ahora": tasas[ultimo["mes"]]})
        comparacion["unidades_antes"] = comparacion["antes"] * anterior["dias_con_venta"]
        # Con pocas unidades una baja puede ser casualidad: se exige que lo vendido en el mes
        # reciente quede claramente por debajo de lo esperable (varias desviaciones típicas).
        esperadas = comparacion["antes"] * ultimo["dias_con_venta"]
        observadas = comparacion["ahora"] * ultimo["dias_con_venta"]
        comparacion = comparacion[(comparacion["unidades_antes"] >= MIN_UNIDADES_VOLUMEN)
                                  & (comparacion["ahora"] <= (1 - UMBRAL_CAIDA) * comparacion["antes"])
                                  & (observadas <= esperadas - DESVIACIONES_PARA_CAIDA * np.sqrt(esperadas))]
        comparacion = comparacion.join(promocionables.set_index("clave")[["precio", "margen"]], how="inner")
        comparacion["perdida_diaria"] = (comparacion["antes"] - comparacion["ahora"]) * comparacion["precio"]
        algun_incompleto = anterior["parece_incompleto"] or ultimo["parece_incompleto"]
        for clave, fila in comparacion.sort_values("perdida_diaria", ascending=False).iterrows():
            serie = [float(x) for x in tasas.loc[clave]]
            # Caída sostenida: con tres meses o más, ningún mes vende más que el anterior.
            sostenida = len(serie) >= 3 and all(b <= a for a, b in zip(serie, serie[1:]))
            margen = fila["margen"] if pd.notna(fila["margen"]) else None
            descuento = descuento_sugerido(margen)
            if descuento is None:
                propuesta = (f"Recuperar {clave} sin bajar el precio (volver a ofrecerlo, revisar si subió de precio o empeoró el servicio): "
                             "su margen no aguanta un descuento visible.")
            else:
                propuesta = f"Promoción para recuperar {clave}: {descuento * 100:.0f} % de descuento mientras vuelve a su nivel anterior."
            if sostenida and fila["unidades_antes"] >= 2 * MIN_UNIDADES_VOLUMEN:
                confianza = "alta"
            elif sostenida or (not algun_incompleto
                               and min(anterior["dias_con_venta"], ultimo["dias_con_venta"]) >= 2 * MIN_DIAS_SUGERENCIAS):
                confianza = "media"
            else:
                confianza = "baja"
            agregar("servicio_a_la_baja", fila["perdida_diaria"] * ultimo["dias_con_venta"], {
                "propuesta": propuesta, "servicio": clave, "confianza": confianza,
                "evidencia": {"mes_anterior": anterior["mes"], "mes_reciente": ultimo["mes"],
                              "unidades_por_dia_por_mes": {mes: tasa for mes, tasa in zip(tasas.columns, serie)},
                              "caida_pct": (1 - fila["ahora"] / fila["antes"]) * 100,
                              "caida_sostenida_mes_a_mes": sostenida,
                              "dias_con_venta": {m["mes"]: m["dias_con_venta"] for m in meses},
                              "algun_mes_incompleto": algun_incompleto},
                **_campos_descuento(margen, descuento),
            })
        if comparacion.empty:
            omitidos.append(f"servicio_a_la_baja: ningún servicio con volumen cayó de {anterior['mes']} a {ultimo['mes']}.")
    else:
        omitidos.append(f"servicio_a_la_baja: se necesitan dos meses con al menos {MIN_DIAS_MES_COMPARABLE} días con venta en el periodo.")

    # ---- 7. Paquetes combinados -------------------------------------------------------
    por_nota = ventas_periodo[~ventas_periodo["paquete"].isin(excluidos)].groupby("nnota")["clave"].agg(lambda s: sorted(set(s)))
    combinadas = por_nota[por_nota.map(len) >= 2]
    if len(combinadas) < MIN_NOTAS_COMBINADAS:
        omitidos.append(f"paquete_combinado: solo {len(combinadas)} nota(s) tienen dos o más servicios distintos "
                        f"(se necesitan {MIN_NOTAS_COMBINADAS}).")
        limitaciones.append("Casi todas las notas tienen un solo servicio: no hay evidencia suficiente para proponer paquetes combinados.")
    else:
        pares: dict[tuple[str, str], int] = {}
        for claves in combinadas:
            for par in itertools.combinations(claves, 2):
                pares[par] = pares.get(par, 0) + 1
        notas_por_servicio = ventas_periodo.groupby("clave")["nnota"].nunique()
        por_clave = promocionables.set_index("clave")
        hubo = False
        for (a, b), veces in sorted(pares.items(), key=lambda kv: kv[1], reverse=True):
            if veces < MIN_REPETICIONES_PAR or a not in por_clave.index or b not in por_clave.index:
                continue
            elevacion = veces * notas_totales / (notas_por_servicio[a] * notas_por_servicio[b])
            if elevacion < ELEVACION_MINIMA_PAR:
                continue
            sa, sb = por_clave.loc[a], por_clave.loc[b]
            precio = sa["precio"] + sb["precio"]
            costo = sa["costo"] + sb["costo"] if pd.notna(sa["costo"]) and pd.notna(sb["costo"]) else None
            margen = (precio - costo) / precio if costo is not None else None
            descuento = descuento_sugerido(margen)
            if descuento is None:
                propuesta = f"Ofrecer {a} + {b} como combo con nombre propio, sin descuento (el margen conjunto es bajo)."
            else:
                propuesta = (f"Combo {a} + {b} con {descuento * 100:.0f} % de descuento sobre la suma "
                             f"({precio:g} -> {precio * (1 - descuento):g}).")
            hubo = True
            agregar("paquete_combinado", veces * (precio - (costo or 0.0)), {
                "propuesta": propuesta, "servicio": f"{a} + {b}",
                "confianza": "media" if veces >= 2 * MIN_REPETICIONES_PAR else "baja",
                "evidencia": {"notas_con_ambos": veces, "veces_mas_de_lo_esperado": elevacion, "precio_conjunto": precio,
                              "costo_conjunto": costo},
                **_campos_descuento(margen, descuento),
            })
        if not hubo:
            omitidos.append("paquete_combinado: ningún par de servicios aparece junto con suficiente frecuencia.")

    # ---- Selección: lo mejor de cada tipo primero, luego por confianza e impacto ------
    for lista in candidatos.values():
        lista.sort(key=lambda s: (_ORDEN_CONFIANZA[s["confianza"]], -s["_impacto"]))
    elegidas: list[dict] = []
    ronda = 0
    while len(elegidas) < max_sugerencias and any(len(lista) > ronda for lista in candidatos.values()):
        de_la_ronda = [lista[ronda] for lista in candidatos.values() if len(lista) > ronda]
        de_la_ronda.sort(key=lambda s: (_ORDEN_CONFIANZA[s["confianza"]], -s["_impacto"]))
        elegidas.extend(de_la_ronda[: max_sugerencias - len(elegidas)])
        ronda += 1
    elegidas.sort(key=lambda s: (_ORDEN_CONFIANZA[s["confianza"]], -s["_impacto"]))
    total_candidatos = sum(len(lista) for lista in candidatos.values())
    for s in elegidas:
        s.pop("_impacto", None)
        s.setdefault("servicio", None)

    if ventas_periodo["cliente"].nunique() == 1:
        limitaciones.append(f"Todas las ventas están a nombre de '{ventas_periodo['cliente'].iloc[0]}': "
                            "no se pueden analizar clientes frecuentes ni promociones de lealtad.")
    margenes = est["margen"].dropna()
    global_ = _metricas(ventas_periodo)
    return {
        "margenes_de_los_servicios": {
            "margen_global_pct": global_["margen_pct"],
            "minimo_pct": float(margenes.min() * 100) if len(margenes) else None,
            "mediana_pct": float(margenes.median() * 100) if len(margenes) else None,
            "maximo_pct": float(margenes.max() * 100) if len(margenes) else None,
        },
        "regla_de_descuento": "El descuento sugerido nunca pasa de la mitad del margen del servicio; "
                              "si el margen es bajo se propone una promoción que no baje el precio.",
        "sugerencias": elegidas,
        "total_candidatos": total_candidatos,
        "truncado": total_candidatos > len(elegidas),
        "tipos_sin_evidencia": omitidos,
        "limitaciones": limitaciones,
    }
