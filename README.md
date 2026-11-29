# Asistente de ventas para autolavado

Programa web donde el dueño de un autolavado consulta información sobre sus ventas en lenguaje natural, por medio de un **Model Context Protocol (MCP)** y un **LLM local**.


| | |
| :--- | :--- |
| **Materia** | Ingeniería Web |
| **Docente** | Moya Palazuelos Jorge Guillermo |
| **Práctica** | Asistente con MCP y un LLM local |
| **Alumnos** | • Quevedo Castellón Joey Kelvin - `22170777` <br>• Pulido Armenta Brian Arturo - `22170776` |
| | |

## Índice

1. [¿Qué es y cómo funciona?](#1-qué-es-y-cómo-funciona)
2. [Requisitos e instalación](#2-requisitos-e-instalación)
3. [Modelo local](#3-modelo-local)
4. [Configuración](#4-configuración)
5. [Datos](#5-datos)
6. [Cómo ejecutar](#6-cómo-ejecutar)
7. [Las seis herramientas MCP](#7-las-seis-herramientas-mcp)
8. [Evidencias](#8-evidencias)
   - [8.1. Servidor MCP iniciado y accesible en su URL](#81-servidor-mcp-iniciado-y-accesible-en-su-url)
   - [8.2. Cliente mostrando modelo, URL del LLM y URL del servidor MCP](#82-cliente-mostrando-modelo-url-del-llm-y-url-del-servidor-mcp)
   - [8.3. Cliente descubriendo las herramientas MCP](#83-cliente-descubriendo-las-herramientas-mcp)
   - [8.4. Conversación completa](#84-conversación-completa)
   - [8.5. Caso de validación o error controlado](#85-caso-de-validación-o-error-controlado)

## 1. ¿Qué es y cómo funciona?

```
usuario -> cliente/chat -> LLM local -> llamada MCP -> herramienta -> LLM local -> respuesta al usuario
```

```
┌─────────┐  pregunta   ┌──────────────────┐  POST /api/chat   ┌───────────────┐
│ Usuario │ ──────────> │  chat.py         │ ────────────────> │ Ollama        │
│         │ <────────── │  (cliente MCP)   │ <──────────────── │ (qwen2.5:7b)  │
└─────────┘  respuesta  └────────┬─────────┘  tool_calls /     └───────────────┘
                                 │            respuesta final
                 list_tools()    │ Streamable HTTP
                 call_tool()     ▼
                        ┌──────────────────┐   pandas   ┌──────────────────┐
                        │ servidor_mcp.py  │ ─────────> │ datos/*.xlsx     │
                        │ 6 herramientas   │            │ (ventas)         │
                        └──────────────────┘            └──────────────────┘
```

**El LLM no calcula nada ni inventa cifras**. 
Decide qué herramienta llamar y con qué parámetros. <br>
Las herramientas calculan con pandas sobre el Excel y devuelven JSON. <br>
El LLM interpreta ese resultado y redacta la respuesta.

## 2. Requisitos e instalación

- **Python 3.11 o superior** (probado con 3.14).
- **Ollama** instalado y corriendo: <https://ollama.com/download>.

Windows (PowerShell):

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item config.example.json config.json
```

macOS / Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp config.example.json config.json
```

## 3. Modelo local

```bash
ollama pull qwen2.5:7b
ollama list
```

## 4. Configuración

`config.example.json`:

| Clave | Para qué | Variable de entorno | Argumento |
|---|---|---|---|
| `mcp.host` | Dirección donde **escucha** el servidor (`127.0.0.1`; `0.0.0.0` = accesible en la red local) | `MCP_HOST` | `--host` (servidor) |
| `mcp.port` | Puerto del servidor | `MCP_PORT` | `--port` (servidor) |
| `mcp.path` | Ruta HTTP del servidor | `MCP_PATH` | `--path` (servidor) |
| `mcp.url` | URL a la que **se conecta** el chat (puede ser otra máquina) | `MCP_URL` | `--mcp-url` (chat) |
| `llm.provider` | `ollama` | | |
| `llm.baseUrl` | URL base del LLM | `OLLAMA_BASE_URL` | `--ollama-url` |
| `llm.chatPath` | Ruta del chat (`/api/chat`) | `OLLAMA_CHAT_PATH` | `--chat-path` |
| `llm.model` | Modelo local | `OLLAMA_MODEL` | `--modelo` |
| `llm.temperature` | Temperatura (baja) | | `--temperatura` |
| `llm.numCtx` | Ventana de contexto en tokens | | `--num-ctx` |
| `datos.excel` | Archivo, carpeta o patrón de los Excel | `EXCEL_PATH` | `--excel` (servidor) |
| `datos.glosario` | Glosario de abreviaturas | | |
| `datos.moneda` | Moneda de los importes | | `--moneda` (servidor) |
| `chat.maxIteraciones` | Tope de rondas de herramientas por pregunta | | `--max-iteraciones` |
| `chat.turnosHistorial` | Cuántas preguntas anteriores se reenvían al modelo | | `--turnos-historial` |

## 5. Datos

| Columna | Qué es |
|---|---|
| `FECHA` | Día de la venta |
| `HORA` | Hora como texto de 12 horas: `02:09:33 p. m.` |
| `NNOTA` | Número de nota. |
| `CLIENTE` | Cliente |
| `CLAVE` | Nombre largo del servicio: `PAQUETE 3 - C. CHICA` |
| `NOMBRE` | Nombre corto: `P3 -  C. CHICA` |
| `COSTO` | Costo unitario del servicio en esa venta |
| `CANTIDAD` | Unidades |
| `PRECIO` | Precio unitario |
| `SUBTOTAL` | `PRECIO × CANTIDAD` |
| `TOTAL` | Importe de la fila |
| `PAGO` | Efectivo recibido por la nota completa |
| `TVENTA` | Forma de pago: `Efectivo` o `Tarjeta` |

## 6. Cómo ejecutar

Terminal 1, servidor MCP:

```bash
python -m autolavado.servidor_mcp
```

Terminal 2, chat:

```bash
python -m autolavado.chat
```
Terminal 3 (**opcional**), interfaz web para ver la traza completa en el navegador (abre `http://127.0.0.1:8765`):

```bash
python -m autolavado.web
```

Opción del chat: `--detalle` (extractos de los cuerpos JSON de Ollama).<br> Comandos dentro del chat: `/nueva`,
`/herramientas`, `/config`, `/ayuda`, `/salir`.

## 7. Las seis herramientas MCP

| Herramienta | Propósito | Parámetros propios |
|---|---|---|
| `obtener_contexto_datos` | Qué datos hay: rango, meses (y si están incompletos), catálogo con precio, costo y margen vigentes, glosario, formas de pago | ninguno |
| `resumen_ventas` | Ingresos, costo, utilidad estimada, margen, notas, unidades, ticket promedio y mediano, mejor y peor día, forma de pago; desglose por mes con variación | periodo |
| `ventas_agrupadas` | Ventas por `dia`, `semana`, `mes`, `dia_semana`, `hora`, `forma_pago` o `cliente`; para día de la semana y hora, promedios por día observado | `agrupar_por` (obligatorio) |
| `ranking_servicios` | Ordena servicios, paquetes o vehículos; incluye el otro extremo del ranking; con `servicio` responde "¿cuánto vendí de X?" | `ordenar_por`, `orden`, `agrupar_por`, `top_n` (1–50), `servicio` |
| `sugerir_promociones` | Candidatos de promoción con evidencia, confianza, margen, descuento sugerido y punto de equilibrio | `max_sugerencias` (1–10) |
| `simular_descuento` | Efecto de un descuento: precio, utilidad por unidad, unidades extra para igualar ingresos y utilidad, advertencia si iguala o supera el margen | `servicio`, `descuento_pct` (obligatorios), `incremento_demanda_pct` |


## 8. Evidencias
### 8.1. Servidor MCP iniciado y accesible en su URL

```
========================================================================
 Servidor MCP del autolavado
========================================================================
Configuración efectiva (valor y de dónde salió):
  mcp.host       = 127.0.0.1   [config.json]
  mcp.port       = 8000   [config.json]
  mcp.path       = /mcp   [config.json]
  datos.excel    = datos/*.xlsx   [config.json]
  datos.glosario = datos/glosario.json   [config.json]
  datos.moneda   = MXN   [config.json]
  Archivo de configuración: C:\Users\joeyk\OneDrive\Desktop\LLM\config.json

Reporte de carga de datos:
  Origen de datos: datos/*.xlsx
    - Ventas.xlsx: hojas leídas: Hoja1 (1571 filas)
  Filas válidas: 1571   Notas: 1525
  Rango de fechas: 2026-07-01 a 2026-11-01
  Meses detectados:
    - 2026-07: del 2026-07-01 al 2026-07-31, 31 días con venta, 588 notas, ingresos 84,865.00 MXN
    - 2026-08: del 2026-08-01 al 2026-08-31, 31 días con venta, 622 notas, ingresos 90,640.00 MXN
    - 2026-09: del 2026-09-01 al 2026-09-19, 14 días con venta, 280 notas, ingresos 41,640.00 MXN
    - 2026-10: del 2026-10-01 al 2026-10-05, 4 días con venta, 34 notas, ingresos 5,260.00 MXN
    - 2026-11: del 2026-11-01 al 2026-11-01, 1 días con venta, 1 notas, ingresos 560.00 MXN
  Filas descartadas: 0 (ninguna)
  Filas sin costo: 0 rellenadas con el último costo conocido, 0 fuera del cálculo de utilidad
  Saltos en la numeración de notas: 24 (solo informativo)

Herramientas registradas (6):
  - obtener_contexto_datos: Dice qué datos hay cargados: rango de fechas, meses disponibles, catálogo de servicios (CLAVE exacta, precio, costo y margen vigentes), tipos de vehículo con el significado de sus abreviaturas y formas de pago.
  - resumen_ventas: Totales de un periodo: ingresos, costo, utilidad estimada, margen, notas (clientes atendidos), unidades, ticket promedio y mediano, mejor y peor día, y desglose por forma de pago (efectivo y tarjeta).
  - ventas_agrupadas: Ventas agrupadas por día, semana, mes, día de la semana, hora, forma de pago o cliente, señalando los grupos más altos y más bajos.
  - ranking_servicios: Ordena servicios, paquetes o tipos de vehículo por ingresos, cantidad vendida, utilidad o margen.
  - sugerir_promociones: Propone promociones respaldadas por los datos (subir de paquete, extras poco vendidos, día flojo, horas valle, baja rotación, servicios a la baja, combos).
  - simular_descuento: Simula un descuento en un servicio: precio con descuento, utilidad por unidad antes y después, cuántas unidades más hay que vender para igualar ingresos y para igualar utilidad, y avisa si el descuento iguala o supera el margen.

Servidor MCP escuchando en: http://127.0.0.1:8000/mcp   (transporte Streamable HTTP)
Los archivos de ventas se recargan solos cuando cambian. Presiona Ctrl+C para detener el servidor.
```


> ### Evidencia 1: Captura de la terminal del servidor (`python -m autolavado.servidor_mcp`).
>![Evidencia_1](evidencias%20captura/Evidencia_1.jpg)


### 8.2. Cliente mostrando modelo, URL del LLM y URL del servidor MCP

```
========================================================================
 Asistente de ventas del autolavado  (LLM local + MCP)
========================================================================
Configuración efectiva
  Modelo local : qwen2.5:7b   [config.json]
  API del LLM  : http://localhost:11434/api/chat   [config.json + config.json]
  Servidor MCP : http://127.0.0.1:8000/mcp   [config.json]
  Otros        : temperatura 0.1, contexto 8192 tokens, máximo 6 rondas de herramientas, historial de 1 preguntas, moneda MXN
  Archivo      : C:\Users\joeyk\OneDrive\Desktop\LLM\config.json
```


> ### Evidencia 2: Captura del chat (`python -m autolavado.chat`) mostrando el bloque Configuración.
> ![Evidencia_2](evidencias%20captura/Evidencia_2.png)


### 8.3. Cliente descubriendo las herramientas MCP

```
Conectando al servidor MCP...
Herramientas MCP descubiertas (6):
  - obtener_contexto_datos: Dice qué datos hay cargados: rango de fechas, meses disponibles, catálogo de servicios (CLAVE exacta, precio, costo y margen vigentes), tipos de vehículo con el significado de sus abreviaturas y formas de pago. Úsala cuando no sepas qué fechas, meses o servicios existen, o para convertir un nombre dicho por el usuario (como 'camioneta chica') en la CLAVE exacta. No da totales de ventas. No recibe parámetros.
  - resumen_ventas: Totales de un periodo: ingresos, costo, utilidad estimada, margen, notas (clientes atendidos), unidades, ticket promedio y mediano, mejor y peor día, y desglose por forma de pago (efectivo y tarjeta). Úsala para: cuánto vendí, cuánto gané, cuánto entró en efectivo o con tarjeta, cómo me fue mes por mes. Para ver todos los meses llámala una sola vez sin periodo: el resultado ya trae cada mes con su variación.
  - ventas_agrupadas: Ventas agrupadas por día, semana, mes, día de la semana, hora, forma de pago o cliente, señalando los grupos más altos y más bajos. Úsala para saber qué días de la semana u horas son más fuertes o más flojos (devuelve promedios por día observado) y para comparar meses entre sí. Cada llamada agrupa de una sola forma: si preguntan por días y también por horas, llámala una vez con 'dia_semana' y otra con 'hora'.
  - ranking_servicios: Ordena servicios, paquetes o tipos de vehículo por ingresos, cantidad vendida, utilidad o margen. Úsala para: el más vendido, el menos vendido, cuál deja más dinero, qué tipo de vehículo deja más. El resultado trae los primeros lugares y también el otro extremo, así que una sola llamada responde 'el más y el menos vendido'. Con el parámetro servicio dice cuánto se vendió de un servicio concreto.
  - sugerir_promociones: Propone promociones respaldadas por los datos (subir de paquete, extras poco vendidos, día flojo, horas valle, baja rotación, servicios a la baja, combos). Cada una trae evidencia, confianza, margen del servicio, descuento sugerido según ese margen y punto de equilibrio. Úsala cuando pregunten qué promoción conviene o cómo vender más.
  - simular_descuento: Simula un descuento en un servicio: precio con descuento, utilidad por unidad antes y después, cuántas unidades más hay que vender para igualar ingresos y para igualar utilidad, y avisa si el descuento iguala o supera el margen. Úsala para preguntas como 'si le pongo cierto descuento a tal paquete, ¿cuánto más tengo que vender?'. Llámala siempre con el servicio y el descuento que diga el usuario, aunque parezcan incorrectos: la herramienta los valida.
```
> ### Evidencia 3: Captura del chat mostrando Herramientas MCP descubiertas.
> ![Evidencia_3](evidencias%20captura/Evidencia_3.png)


### 8.4. Conversación completa

Paso 1. Pregunta del usuario:

```
Usuario: ¿Cuanto vendi en total?
```

Paso 2. Enviar pregunta y herramientas al LLM:

```json
  [DETALLE] Extracto del cuerpo enviado al LLM (POST http://localhost:11434/api/chat):
    {
      "model": "qwen2.5:7b",
      "stream": false,
      "options": {
        "temperature": 0.1,
        "num_ctx": 8192
      },
      "messages": [
        {
          "role": "system",
          "content": "Eres el asistente de ventas de un autolavado. Hablas con el dueño, en español, de forma breve y clara.\n\nReglas obligatorias:\n1. Nunca escribas una cifra que no aparezca en el resultado de una herramienta de esta conversación. No inventes, no estimes y no hagas cuentas por tu cuenta.\n2. Para cada pregunta sobre las ventas llama primero a la herramienta adecuada, aunque ya hayas respondido algo pare… (1928 caracteres en total)"
        },
        {
          "role": "user",
          "content": "¿Cuanto vendi en total?"
        },
        {
          "role": "system",
          "content": "Recordatorio: si la pregunta anterior trata de las ventas, llama ahora a la herramienta adecuada antes de contestar. No uses cifras de respuestas anteriores y no decidas tú si la petición es válida: la herramienta lo valida. Si el usuario no menciona un periodo, no envíes parámetros de periodo. Si es un saludo o no trata de las ventas, responde sin herramientas."
        }
      ],
      "tools": [
        {
          "type": "function",
          "function": {
            "name": "obtener_contexto_datos",
            "description": "Dice qué datos hay cargados: rango de fechas, meses disponibles, catálogo de servicios (CLAVE exacta, precio, costo y margen vigentes), tipos de vehículo con el significado de sus abreviaturas y formas de pago. Úsala cuando no sepas qué fechas, meses o servicios existen, o para convertir un nombre dicho por el usuario (como 'camioneta chica') en la CLAVE exacta. No da totales de ventas. No recibe parámetros.",
            "parameters": {
              "properties": {},
              "type": "object"
            }
          }
        },
        "… y 5 herramientas más con la misma forma: resumen_ventas, ventas_agrupadas, ranking_servicios, sugerir_promociones, simular_descuento"
      ]
    }
```
Paso 3. El LLM solicita la herramienta:

```json
  [DETALLE] Respuesta del LLM:
    {
      "message": {
        "role": "assistant",
        "content": "",
        "tool_calls": [
          {
            "id": "call_vov3kg6m",
            "function": {
              "index": 0,
              "name": "resumen_ventas",
              "arguments": {
                "periodo": "todo"
              }
            }
          }
        ]
      },
      "done": true,
      "prompt_eval_count": 2770,
      "eval_count": 23
    }
```

Paso 4. Nombre y argumentos mostrados:
```json
  [LLM] El modelo solicita: resumen_ventas
  [LLM] Argumentos: {"periodo": "todo"}
  [MCP] Llamando al servidor MCP...
  [MCP] Resultado: {"ok":true,"periodo_aplicado":{"inicio":"2026-07-01","fin":"2026-11-01","pedido":"periodo=todo","dias_con_venta":81},"notas_consideradas":1525,"moneda":"MXN","ingresos":222965,"costo":188215,"utilidad_estimada":34750,"margen_pct":15.59,"notas":1525,"unidades_vendidas":1582,"ticket_promedio":146.21,"ticket_mediano":130,"dias_con_venta":81,"promedio_ingresos_por_dia_con_venta":2752.65,"mejor_dia":{"fecha":"2026-08-15","dia":"sábado","ingresos":7225,"notas":45},"peor_dia":{"fecha":"2026-09-19","dia":"sábado","ingresos":125,"notas":1},"por_forma_de_pago":[{"forma_pago":"Efectivo","monto":167240,"notas":1178,"porcentaje":75.01},{"forma_pago":"Tarjeta","monto":55725,"notas":347,"porcentaje":24.99}],"nota_utilidad":"La utilidad es estimada: se calcula con la columna COSTO del Excel.","por_mes":[{"mes":"2026-07","ingresos":84865,"utilidad_estimada":13320,"margen_pct":15.7,"notas":588,"dias_con_venta":31,"promedio_ingresos_por_dia":2737.58,"parece_incompleto":false,"variacion_ingresos_pct":null,"variacion_promedio_diario_pct":null},{"mes":"2026-08","ingresos":90640,"utilidad_estimada":14150,"margen_pct":15.61,"notas":622,"dias_con_venta":31,"promedio_ingresos_por_dia":2923.87,"parece_incompleto":false,"variacion_ingresos_pct":6.8,"variacion_promedio_diario_pct":6.8},{"mes":"2026-09","ingresos":41640,"utilidad_estimada":6460,"margen_pct":15.51,"notas":280,"dias_con_venta":14,"promedio_ingresos_por_dia":2974.29,"parece_incompleto":true,"variacion_ingresos_pct":-54.06,"variacion_promedio_diario_pct":1.72},{"mes":"2026-10","ingresos":5260,"utilidad_estimada":770,"margen_pct":14.64,"notas":34,"dias_con_venta":4,"promedio_ingresos_por_dia":1315,"parece_incompleto":true,"variacion_ingresos_pct":-87.37,"variacion_promedio_diario_pct":-55.79},{"mes":"2026-11","ingresos":560,"utilidad_estimada":50,"margen_pct":8.93,"notas":1,"dias_con_venta":1,"promedio_ingresos_por_dia":560,"parece_incompleto":true,"variacion_ingresos_pct":-89.35,"variacion_promedio_diario_pct":-57.41}],"advertencias":["El mes 2026-09 parece incompleto (la última venta es del día 19 de 30; solo 14 días con venta): compara promedios por día con venta, no totales.","El mes 2026-10 parece incompleto (la última venta es del día 5 de 31; solo 4 días con venta): compara promedios por día con venta, no totales.","El mes 2026-11 parece incompleto (la última venta es del día 1 de 30; solo 1 días con venta; es el mes en curso): compara promedios por día con venta, no totales."]}
  [LLM] Segunda llamada al modelo con el resultado...
```

Paso 5. Resultado agregado como mensaje tool:
```json
  [DETALLE] Extracto del cuerpo enviado al LLM (POST http://localhost:11434/api/chat):
    {
      "model": "qwen2.5:7b",
      "stream": false,
      "options": {
        "temperature": 0.1,
        "num_ctx": 8192
      },
      "messages": [
        {
          "role": "system",
          "content": "Eres el asistente de ventas de un autolavado. Hablas con el dueño, en español, de forma breve y clara.\n\nReglas obligatorias:\n1. Nunca escribas una cifra que no aparezca en el resultado de una herramienta de esta conversación. No inventes, no estimes y no hagas cuentas por tu cuenta.\n2. Para cada pregunta sobre las ventas llama primero a la herramienta adecuada, aunque ya hayas respondido algo pare… (1928 caracteres en total)"
        },
        {
          "role": "user",
          "content": "¿Cuanto vendi en total?"
        },
        {
          "role": "assistant",
          "content": "",
          "tool_calls": [
            {
              "id": "call_vov3kg6m",
              "function": {
                "index": 0,
                "name": "resumen_ventas",
                "arguments": {
                  "periodo": "todo"
                }
              }
            }
          ]
        },
        {
          "role": "tool",
          "tool_name": "resumen_ventas",
          "content": "{\"ok\":true,\"periodo_aplicado\":{\"inicio\":\"2026-07-01\",\"fin\":\"2026-11-01\",\"pedido\":\"periodo=todo\",\"dias_con_venta\":81},\"notas_consideradas\":1525,\"moneda\":\"MXN\",\"ingresos\":222965,\"costo\":188215,\"utilidad_estimada\":34750,\"margen_pct\":15.59,\"notas\":1525,\"unidades_vendidas\":1582,\"ticket_promedio\":146.21,\"ticket_mediano\":130,\"dias_con_venta\":81,\"promedio_ingresos_por_dia_con_venta\":2752.65,\"mejor_dia\":{\"… (2461 caracteres en total)"
        }
      ],
      "tools": [
        "(las mismas 6 herramientas: obtener_contexto_datos, resumen_ventas, ventas_agrupadas, ranking_servicios, sugerir_promociones, simular_descuento)"
      ]
    }
```

Paso 6. Respuesta del LLM:
```json
  [DETALLE] Respuesta del LLM:
    {
      "message": {
        "role": "assistant",
        "content": "En total, vendiste $222,965 MXN. Este monto se refiere a todos los ingresos desde el 1 de julio de 2026 hasta el 1 de noviembre de 2026. La utilidad estimada durante este periodo fue de $34,750 MXN, con un margen promedio del 15.59%."
      },
      "done": true,
      "prompt_eval_count": 3745,
      "eval_count": 89
    }
```

Respuesta final:
```
Asistente: En total, vendiste $222,965 MXN. Este monto se refiere a todos los ingresos desde el 1 de julio de 2026 hasta el 1 de noviembre de 2026. La utilidad estimada durante este periodo fue de $34,750 MXN, con un margen promedio del 15.59%.
```

### 8.5. Caso de validación o error controlado
```
Usuario: ¿Cuanto vendi el 31 de febrero de 2026?

  [LLM] El modelo solicita: resumen_ventas
  [LLM] Argumentos: {"fecha_fin": "2026-02-31", "fecha_inicio": "2026-02-31"}
  [MCP] Llamando al servidor MCP...
  [MCP] Resultado (error controlado): {"ok":false,"error":{"mensaje":"La fecha de 'fecha_inicio' no existe en el calendario.","parametro":"fecha_inicio","valor_recibido":"2026-02-31","como_corregir":"Revisa el día y el mes: ese mes no tiene ese día.","que_hacer_ahora":"Corrige el argumento y vuelve a llamar a la herramienta ahora mismo; no le pidas al usuario que lo corrija."}}
  [LLM] Segunda llamada al modelo con el resultado...

Asistente: Lo siento, pero el 31 de febrero de 2026 no existe. Ese año es bisiesto, por lo que solo tiene 29 días. Podríamos revisar las ventas del 28 de febrero o del mes completo. ¿Te interesa ver las ventas del 28 de febrero de 2026?
```

> ### Evidencia 5: captura de un error controlado.
> ![Evidencia_5](evidencias%20captura/Evidencia_5.png)
