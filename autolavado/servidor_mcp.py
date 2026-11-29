"""Servidor MCP del autolavado: expone seis herramientas de análisis de ventas por HTTP.

Este módulo solo valida, llama y serializa. Los cálculos están en analisis.py, la limpieza
del Excel en datos.py y las reglas de validación en validacion.py.

Ejecución:
    python -m autolavado.servidor_mcp [--host H] [--port P] [--path /mcp] [--excel RUTA] [--config ARCHIVO]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import socket
import sys
import time
import traceback
from typing import Annotated, Any, Callable

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent
from pydantic import Field, ValidationError

from . import analisis
from .configuracion import RAIZ_PROYECTO, Configuracion, ErrorConfiguracion, cargar_configuracion
from .datos import AlmacenDatos, ErrorDatos
from .validacion import (
    PERIODOS, ErrorValidacion, buscar_servicio, describir_periodo, es_vacio, filtrar_periodo, resolver_periodo,
    validar_entero, validar_enum, validar_numero,
)

NOMBRE_SERVIDOR = "autolavado-ventas"


# --------------------------------------------------------------------------------------
# Esquema de parámetros
# --------------------------------------------------------------------------------------
# Cada parámetro se declara como `Any` y su tipo se publica a mano en el esquema JSON.
# Así el modelo ve tipos simples y `enum` (lo que mejor entienden los modelos pequeños),
# pero la validación la hace validacion.py, que devuelve errores útiles en español en
# lugar de los mensajes genéricos de la librería.

def _parametro(tipo: str, descripcion: str, **extra: Any) -> Any:
    return Field(description=descripcion, json_schema_extra={"type": tipo, **extra})


# Las descripciones son deliberadamente cortas: se envían al modelo en cada llamada y
# ocupan parte de su ventana de contexto (cada herramienta de análisis repite estos cuatro).
FechaInicio = Annotated[Any, _parametro("string", "Opcional. Inicio del periodo, AAAA-MM-DD.")]
FechaFin = Annotated[Any, _parametro("string", "Opcional. Fin del periodo (incluido), AAAA-MM-DD.")]
Mes = Annotated[Any, _parametro("string", "Opcional. Un mes completo, AAAA-MM.")]
PeriodoPredefinido = Annotated[Any, _parametro(
    "string", "Opcional. Periodo predefinido. Si no envías ningún parámetro de periodo se usan todos los datos.",
    enum=PERIODOS)]


# --------------------------------------------------------------------------------------
# Respuestas
# --------------------------------------------------------------------------------------
# Forma única de señalar errores: el resultado MCP va marcado como error (is_error) y su
# texto es un JSON {"ok": false, "error": {...}}. Las respuestas buenas llevan "ok": true.

def _json_compacto(cuerpo: dict) -> str:
    return json.dumps(analisis.limpiar_salida(cuerpo), ensure_ascii=False, separators=(",", ":"))


def respuesta_ok(cuerpo: dict) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=_json_compacto({"ok": True, **cuerpo}))])


def respuesta_error(error: ErrorValidacion) -> CallToolResult:
    texto = _json_compacto({"ok": False, "error": error.a_dict()})
    return CallToolResult(content=[TextContent(type="text", text=texto)], is_error=True)


def _ejecutar(calcular: Callable[[], dict]) -> CallToolResult:
    """Corre el cálculo de una herramienta y convierte cualquier fallo en un error controlado."""
    try:
        return respuesta_ok(calcular())
    except ErrorValidacion as e:
        return respuesta_error(e)
    except ErrorDatos as e:
        return respuesta_error(ErrorValidacion(f"Problema con los archivos de ventas: {e}"))
    except Exception:  # un fallo inesperado no debe tumbar al servidor ni mostrar una traza al usuario
        traceback.print_exc(file=sys.stderr)
        return respuesta_error(ErrorValidacion(
            "Ocurrió un error interno al calcular la respuesta.",
            como_corregir="Intenta con otros parámetros; el detalle quedó en la consola del servidor."))


# --------------------------------------------------------------------------------------
# Servidor
# --------------------------------------------------------------------------------------

class ServidorAutolavado(MCPServer):
    """MCPServer con un punto único por donde pasan todas las llamadas a herramientas.

    Ahí se registra cada llamada en consola (herramienta, argumentos, éxito o error y
    duración) y se traducen al español los rechazos que hace la propia librería
    (herramienta inexistente, parámetro obligatorio ausente, parámetro desconocido).
    """

    registrar_llamadas = True

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        inicio = time.perf_counter()
        resultado = await self._llamar(name, arguments or {}, context)
        if self.registrar_llamadas:
            milisegundos = (time.perf_counter() - inicio) * 1000
            estado = "OK"
            if getattr(resultado, "is_error", False):
                detalle = ""
                try:
                    detalle = json.loads(resultado.content[0].text)["error"]["mensaje"]
                except Exception:
                    pass
                estado = f"ERROR: {detalle}"
            hora = dt.datetime.now().strftime("%H:%M:%S")
            print(f"[{hora}] llamada MCP  {name} {json.dumps(arguments or {}, ensure_ascii=False)}  ->  {estado}  "
                  f"({milisegundos:.0f} ms)", flush=True)
        return resultado

    async def _llamar(self, name: str, arguments: dict[str, Any], context: Any) -> Any:
        herramientas = {h.name: h for h in await self.list_tools()}
        if name not in herramientas:
            return respuesta_error(ErrorValidacion(
                f"No existe la herramienta '{name}'.", valor_recibido=name,
                como_corregir=f"Usa una de estas herramientas: {', '.join(herramientas)}."))
        aceptados = list(herramientas[name].input_schema.get("properties", {}))
        desconocidos = [p for p in arguments if p not in aceptados]
        if desconocidos:
            return respuesta_error(ErrorValidacion(
                f"La herramienta '{name}' no tiene el parámetro '{desconocidos[0]}'.", parametro=desconocidos[0],
                como_corregir=f"Quita ese parámetro (o usa otra herramienta que sí lo tenga). Parámetros aceptados por "
                              f"'{name}': {', '.join(aceptados) or '(ninguno)'}."))
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as e:
            if isinstance(e.__cause__, ValidationError):
                faltantes = [str(err["loc"][0]) for err in e.__cause__.errors() if err["type"] == "missing"]
                if faltantes:
                    return respuesta_error(ErrorValidacion(
                        f"Falta el parámetro obligatorio '{faltantes[0]}' de la herramienta '{name}'.", parametro=faltantes[0],
                        como_corregir=f"Vuelve a llamar a '{name}' incluyendo: {', '.join(faltantes)}."))
                return respuesta_error(ErrorValidacion(
                    f"Los argumentos de '{name}' no tienen el formato esperado.",
                    como_corregir=f"Parámetros aceptados: {', '.join(aceptados)}."))
            raise


def crear_servidor(almacen: AlmacenDatos, moneda: str = "MXN") -> ServidorAutolavado:
    """Crea el servidor MCP y registra las seis herramientas sobre el almacén de datos dado."""
    servidor = ServidorAutolavado(
        NOMBRE_SERVIDOR,
        instructions="Herramientas para analizar las ventas de un autolavado a partir de sus archivos de Excel.",
        log_level="WARNING",
    )

    def preparar(fecha_inicio: Any, fecha_fin: Any, mes: Any, periodo: Any):
        """Carga (o recarga) los datos y aplica el periodo pedido."""
        datos, glosario = almacen.obtener()
        reporte = datos.reporte
        meses = [m["mes"] for m in reporte.meses]
        rango = dict(fecha_min_datos=reporte.fecha_min, fecha_max_datos=reporte.fecha_max, meses_disponibles=meses)
        pedido = resolver_periodo(fecha_inicio, fecha_fin, mes, periodo, **rango)
        filtradas = filtrar_periodo(datos.ventas, pedido, **rango)
        return datos, glosario, filtradas, pedido

    def envolver(filtradas, pedido, cuerpo: dict) -> dict:
        """Agrega a toda respuesta el periodo aplicado, las notas consideradas y las advertencias."""
        advertencias = list(cuerpo.pop("advertencias", [])) + analisis.advertencias_del_periodo(filtradas)
        if pedido.ignorados:
            advertencias.insert(0, f"Llegó más de un periodo: se usó {pedido.origen} y se ignoró {', '.join(pedido.ignorados)}. "
                                   "Este resultado cubre un solo periodo; para comparar dos, haz una llamada por cada uno.")
        if almacen.aviso_recarga:
            advertencias.append(almacen.aviso_recarga)
        siguiente_paso = cuerpo.pop("siguiente_paso", None)
        if pedido.ignorados:
            siguiente_paso = (f"Instrucción para el asistente (no la menciones al usuario): este resultado cubre solo "
                              f"{pedido.origen}. Si la pregunta pide comparar con otro periodo, llama ahora de nuevo a la "
                              "herramienta para ese otro periodo y responde después con los dos resultados.")
        respuesta = {
            "periodo_aplicado": describir_periodo(filtradas, pedido),
            "notas_consideradas": int(filtradas["nnota"].nunique()),
            "moneda": moneda,
            **cuerpo,
            "advertencias": advertencias,
        }
        if siguiente_paso:                  # siempre al final: es lo último que lee el modelo
            respuesta["siguiente_paso"] = siguiente_paso
        return respuesta

    # ---- 5.1 ---------------------------------------------------------------------------
    @servidor.tool(
        name="obtener_contexto_datos", structured_output=False,
        description=(
            "Dice qué datos hay cargados: rango de fechas, meses disponibles, catálogo de servicios (CLAVE exacta, precio, "
            "costo y margen vigentes), tipos de vehículo con el significado de sus abreviaturas y formas de pago. Úsala cuando "
            "no sepas qué fechas, meses o servicios existen, o para convertir un nombre dicho por el usuario (como "
            "'camioneta chica') en la CLAVE exacta. No da totales de ventas. No recibe parámetros."
        ))
    def obtener_contexto_datos() -> CallToolResult:
        def calcular() -> dict:
            datos, glosario = almacen.obtener()
            cuerpo = analisis.contexto_datos(datos.ventas, datos.reporte, glosario)
            cuerpo = {"periodo_aplicado": {"inicio": datos.reporte.fecha_min, "fin": datos.reporte.fecha_max},
                      "notas_consideradas": datos.reporte.notas, "moneda": moneda, **cuerpo}
            cuerpo["advertencias"] = cuerpo["advertencias"] + ([almacen.aviso_recarga] if almacen.aviso_recarga else [])
            return cuerpo
        return _ejecutar(calcular)

    # ---- 5.2 ---------------------------------------------------------------------------
    @servidor.tool(
        name="resumen_ventas", structured_output=False,
        description=(
            "Totales de un periodo: ingresos, costo, utilidad estimada, margen, notas (clientes atendidos), unidades, ticket "
            "promedio y mediano, mejor y peor día, y desglose por forma de pago (efectivo y tarjeta). Úsala para: cuánto vendí, "
            "cuánto gané, cuánto entró en efectivo o con tarjeta, cómo me fue mes por mes. Para ver todos los meses llámala "
            "una sola vez sin periodo: el resultado ya trae cada mes con su variación."
        ))
    def resumen_ventas(fecha_inicio: FechaInicio = None, fecha_fin: FechaFin = None, mes: Mes = None,
                       periodo: PeriodoPredefinido = None) -> CallToolResult:
        def calcular() -> dict:
            _datos, _glosario, filtradas, pedido = preparar(fecha_inicio, fecha_fin, mes, periodo)
            return envolver(filtradas, pedido, analisis.resumen_ventas(filtradas))
        return _ejecutar(calcular)

    # ---- 5.3 ---------------------------------------------------------------------------
    @servidor.tool(
        name="ventas_agrupadas", structured_output=False,
        description=(
            "Ventas agrupadas por día, semana, mes, día de la semana, hora, forma de pago o cliente, señalando los grupos más "
            "altos y más bajos. Úsala para saber qué días de la semana u horas son más fuertes o más flojos (devuelve promedios "
            "por día observado) y para comparar meses entre sí. Cada llamada agrupa de una sola forma: si preguntan por días "
            "y también por horas, llámala una vez con 'dia_semana' y otra con 'hora'."
        ))
    def ventas_agrupadas(
        agrupar_por: Annotated[Any, _parametro(
            "string", "Cómo agrupar: 'dia' es cada fecha, 'dia_semana' es lunes a domingo, 'hora' es la hora del día.",
            enum=analisis.AGRUPACIONES)],
        fecha_inicio: FechaInicio = None, fecha_fin: FechaFin = None, mes: Mes = None, periodo: PeriodoPredefinido = None,
    ) -> CallToolResult:
        def calcular() -> dict:
            agrupacion = validar_enum(agrupar_por, analisis.AGRUPACIONES, "agrupar_por")
            _datos, _glosario, filtradas, pedido = preparar(fecha_inicio, fecha_fin, mes, periodo)
            return envolver(filtradas, pedido, analisis.ventas_agrupadas(filtradas, agrupacion))
        return _ejecutar(calcular)

    # ---- 5.4 ---------------------------------------------------------------------------
    @servidor.tool(
        name="ranking_servicios", structured_output=False,
        description=(
            "Ordena servicios, paquetes o tipos de vehículo por ingresos, cantidad vendida, utilidad o margen. Úsala para: el "
            "más vendido, el menos vendido, cuál deja más dinero, qué tipo de vehículo deja más. El resultado trae los "
            "primeros lugares y también el otro extremo, así que una sola llamada responde 'el más y el menos vendido'. "
            "Con el parámetro servicio dice cuánto se vendió de un servicio concreto."
        ))
    def ranking_servicios(
        ordenar_por: Annotated[Any, _parametro(
            "string", "Opcional. 'cantidad' = unidades vendidas (por defecto; para 'más vendido' o 'menos vendido'); "
                      "'ingresos' = dinero que entró; 'utilidad' = ganancia estimada; 'margen' = porcentaje de ganancia.",
            enum=analisis.ORDENES_RANKING)] = None,
        servicio: Annotated[Any, _parametro(
            "string", "Opcional. Para consultar un solo servicio: su CLAVE, por ejemplo PAQUETE 3 - C. CHICA. "
                      "Envíala tal como la pide el usuario; la herramienta avisa si no existe.")] = None,
        orden: Annotated[Any, _parametro(
            "string", "Opcional. 'mayor' = los más altos primero (por defecto); 'menor' = los más bajos primero.",
            enum=analisis.SENTIDOS_RANKING)] = None,
        agrupar_por: Annotated[Any, _parametro(
            "string", "Opcional. Qué se ordena: 'servicio' (cada paquete con su vehículo, por defecto), 'paquete' "
                      "(sin distinguir vehículo) o 'vehiculo'.",
            enum=analisis.AGRUPACIONES_RANKING)] = None,
        top_n: Annotated[Any, _parametro(
            "integer", "Opcional. Cuántos devolver, de 1 a 50. Por defecto 5.", minimum=1, maximum=50)] = None,
        fecha_inicio: FechaInicio = None, fecha_fin: FechaFin = None, mes: Mes = None, periodo: PeriodoPredefinido = None,
    ) -> CallToolResult:
        def calcular() -> dict:
            agrupacion = validar_enum(agrupar_por, analisis.AGRUPACIONES_RANKING, "agrupar_por", "servicio")
            criterio = validar_enum(ordenar_por, analisis.ORDENES_RANKING, "ordenar_por", "cantidad")
            sentido = validar_enum(orden, analisis.SENTIDOS_RANKING, "orden", "mayor")
            cuantos = validar_entero(top_n, "top_n", 1, analisis.LIMITE_LISTA, 5)
            clave = None
            if not es_vacio(servicio):
                datos, glosario = almacen.obtener()
                clave = buscar_servicio(servicio, analisis.catalogo_servicios(datos.ventas), glosario)
            _datos, _glosario, filtradas, pedido = preparar(fecha_inicio, fecha_fin, mes, periodo)
            return envolver(filtradas, pedido,
                            analisis.ranking_servicios(filtradas, agrupacion, criterio, sentido, cuantos, solo_servicio=clave))
        return _ejecutar(calcular)

    # ---- 5.5 ---------------------------------------------------------------------------
    @servidor.tool(
        name="sugerir_promociones", structured_output=False,
        description=(
            "Propone promociones respaldadas por los datos (subir de paquete, extras poco vendidos, día flojo, horas valle, "
            "baja rotación, servicios a la baja, combos). Cada una trae evidencia, confianza, margen del servicio, descuento "
            "sugerido según ese margen y punto de equilibrio. Úsala cuando pregunten qué promoción conviene o cómo vender más."
        ))
    def sugerir_promociones(
        max_sugerencias: Annotated[Any, _parametro(
            "integer", "Opcional. Cuántas sugerencias, de 1 a 10. Por defecto 5.", minimum=1, maximum=10)] = None,
        fecha_inicio: FechaInicio = None, fecha_fin: FechaFin = None, mes: Mes = None, periodo: PeriodoPredefinido = None,
    ) -> CallToolResult:
        def calcular() -> dict:
            cuantas = validar_entero(max_sugerencias, "max_sugerencias", 1, 10, 5)
            datos, glosario, filtradas, pedido = preparar(fecha_inicio, fecha_fin, mes, periodo)
            return envolver(filtradas, pedido, analisis.sugerir_promociones(filtradas, datos.ventas, cuantas, glosario))
        return _ejecutar(calcular)

    # ---- 5.6 ---------------------------------------------------------------------------
    @servidor.tool(
        name="simular_descuento", structured_output=False,
        description=(
            "Simula un descuento en un servicio: precio con descuento, utilidad por unidad antes y después, cuántas unidades más "
            "hay que vender para igualar ingresos y para igualar utilidad, y avisa si el descuento iguala o supera el margen. "
            "Úsala para preguntas como 'si le pongo cierto descuento a tal paquete, ¿cuánto más tengo que vender?'. Llámala "
            "siempre con el servicio y el descuento que diga el usuario, aunque parezcan incorrectos: la herramienta los valida."
        ))
    def simular_descuento(
        servicio: Annotated[Any, _parametro(
            "string", "CLAVE del servicio como aparece en el catálogo, por ejemplo PAQUETE 3 - C. CHICA.")],
        descuento_pct: Annotated[Any, _parametro(
            "number", "Porcentaje de descuento que pide el usuario. Ejemplo: 10.")],
        incremento_demanda_pct: Annotated[Any, _parametro(
            "number", "Opcional. Aumento esperado de las ventas en porcentaje, para proyectar ingresos y utilidad.")] = None,
        fecha_inicio: FechaInicio = None, fecha_fin: FechaFin = None, mes: Mes = None, periodo: PeriodoPredefinido = None,
    ) -> CallToolResult:
        def calcular() -> dict:
            # Primero los números (no dependen de los datos) y luego el servicio contra el catálogo.
            descuento = validar_numero(descuento_pct, "descuento_pct", 0, 90, obligatorio=True, minimo_excluido=True, unidad=" %")
            incremento = validar_numero(incremento_demanda_pct, "incremento_demanda_pct", 0, 500, unidad=" %")
            datos, glosario = almacen.obtener()
            catalogo = analisis.catalogo_servicios(datos.ventas)
            clave = buscar_servicio(servicio, catalogo, glosario)
            datos, glosario, filtradas, pedido = preparar(fecha_inicio, fecha_fin, mes, periodo)
            return envolver(filtradas, pedido, analisis.simular_descuento(filtradas, datos.ventas, clave, descuento, incremento))
        return _ejecutar(calcular)

    return servidor


# --------------------------------------------------------------------------------------
# Arranque
# --------------------------------------------------------------------------------------

CLAVES_CONFIG_SERVIDOR = ["mcp_host", "mcp_port", "mcp_path", "datos_excel", "datos_glosario", "datos_moneda"]


def _puerto_ocupado(host: str, puerto: int) -> bool:
    familia = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(familia, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, puerto))
        except OSError:
            return True
    return False


def _titulo(texto: str) -> None:
    print("=" * 72)
    print(f" {texto}")
    print("=" * 72)


def construir_analizador() -> argparse.ArgumentParser:
    analizador = argparse.ArgumentParser(description="Servidor MCP con herramientas de análisis de ventas del autolavado.")
    analizador.add_argument("--config", help="Ruta de config.json (por defecto, el de la raíz del proyecto)")
    analizador.add_argument("--host", dest="mcp_host", help="Dirección donde escuchar (127.0.0.1, o 0.0.0.0 para la red local)")
    analizador.add_argument("--port", dest="mcp_port", help="Puerto donde escuchar")
    analizador.add_argument("--path", dest="mcp_path", help="Ruta HTTP del servidor MCP, por ejemplo /mcp")
    analizador.add_argument("--excel", dest="datos_excel", help="Archivo, carpeta o patrón de los Excel de ventas")
    analizador.add_argument("--moneda", dest="datos_moneda", help="Moneda de los importes, por ejemplo MXN")
    return analizador


def main(argv: list[str] | None = None) -> int:
    for flujo in (sys.stdout, sys.stderr):  # que un carácter raro nunca tumbe al programa al imprimir
        if hasattr(flujo, "reconfigure"):
            flujo.reconfigure(errors="replace")
    args = vars(construir_analizador().parse_args(argv))
    try:
        config: Configuracion = cargar_configuracion(args, archivo=args.get("config"))
    except ErrorConfiguracion as e:
        print(f"Error de configuración: {e}", file=sys.stderr)
        return 2

    _titulo("Servidor MCP del autolavado")
    print("Configuración efectiva (valor y de dónde salió):")
    for linea in config.lineas(CLAVES_CONFIG_SERVIDOR):
        print(f"  {linea}")
    if config.archivo_config:
        print(f"  Archivo de configuración: {config.archivo_config}")

    almacen = AlmacenDatos(config.datos_excel, RAIZ_PROYECTO, config.ruta_absoluta(config.datos_glosario))
    try:
        datos, _glosario = almacen.obtener()
    except ErrorDatos as e:
        print(f"\nNo se pudieron cargar las ventas: {e}", file=sys.stderr)
        return 1
    print("\nReporte de carga de datos:")
    for linea in datos.reporte.lineas(config.datos_moneda):
        print(f"  {linea}")

    servidor = crear_servidor(almacen, config.datos_moneda)
    import anyio
    herramientas = anyio.run(servidor.list_tools)
    print(f"\nHerramientas registradas ({len(herramientas)}):")
    for herramienta in herramientas:
        print(f"  - {herramienta.name}: {(herramienta.description or '').split('. ')[0]}.")

    if _puerto_ocupado(config.mcp_host, config.mcp_port):
        print(f"\nEl puerto {config.mcp_port} en {config.mcp_host} ya está ocupado (¿hay otro servidor corriendo?). "
              "Ciérralo o elige otro puerto con --port, la variable MCP_PORT o la clave mcp.port de config.json.", file=sys.stderr)
        return 1

    print(f"\nServidor MCP escuchando en: {config.url_escucha}   (transporte Streamable HTTP)")
    if config.mcp_host in ("0.0.0.0", "::"):
        print("  Accesible desde la red local: los clientes deben usar la IP de este equipo en lugar de 0.0.0.0.")
    print("Los archivos de ventas se recargan solos cuando cambian. Presiona Ctrl+C para detener el servidor.\n", flush=True)
    try:
        servidor.run("streamable-http", host=config.mcp_host, port=config.mcp_port, streamable_http_path=config.mcp_path)
    except KeyboardInterrupt:
        pass
    except OSError as e:
        print(f"No se pudo iniciar el servidor en {config.url_escucha}: {e}", file=sys.stderr)
        return 1
    print("Servidor detenido.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
