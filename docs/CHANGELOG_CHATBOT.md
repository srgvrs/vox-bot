# Changelog — módulo `chatbot`

Revisión y mejora del módulo `chatbot`: registro de herramientas, uso del
contexto, salida del bot, nuevas herramientas y utilidades de Discord.

## Resumen

- Las herramientas ahora se describen con un `ToolSpec` central (schema,
  handler, disponibilidad, límite de llamadas, tope de salida, reglas web y
  recolección de fuentes).
- Solo se envían al modelo las herramientas que realmente pueden funcionar
  según la configuración (API key de Tavily, SDK/API key de Parallel,
  biblioteca con libros, etc.).
- Los argumentos que devuelve el modelo se validan, se coaccionan al tipo del
  schema y se les exige completar los campos `required` antes de ejecutar.
- Las `tool_calls` independientes de una misma ronda se ejecutan en paralelo
  con `asyncio.gather`, conservando el orden de los resultados.
- Se aplican topes de llamadas y de tamaño de salida por herramienta, y se
  poda el historial de resultados de herramientas si el contexto crece demasiado.
- Las salidas de Tavily, Parallel, Wikipedia, `read_url` y `fuentes_sociales`
  se normalizan a texto compacto, lo que reduce tokens y mejora la lectura del
  modelo.
- La respuesta final se limpia (tablas convertidas con cabecera, bloques de
  código troceados correctamente, fuentes deduplicadas y pie con coste/modelo
  una sola vez).

## Archivos tocados

| Archivo | Cambios |
|---|---|
| `chatbot/tool_types.py` (nuevo) | `ToolContext` compartido para handlers. |
| `chatbot/extra_tools.py` (nuevo) | Nuevas herramientas `read_url`, `wikipedia` y `calculate`; validación de URLs públicas (SSRF básico) y evaluador matemático con AST restringido. |
| `chatbot/tools.py` | Registro `ToolSpec`/`TOOL_SPECS`, schemas más compactos, disponibilidad condicional, topes por herramienta, formateo de resultados de Tavily/Parallel, enum dinámico de temas sociales, conexión de `parallel_search`. |
| `chatbot/tool_loop.py` | Validación/coerciones de argumentos, ejecución paralela de tools, dedup conservando el comportamiento previo, presupuesto de contexto (`_prune_context`) y recorte de salidas; se eliminó el sufijo visible `Búsqueda: <proveedor>`. |
| `chatbot/prompt.py` | Prompt del sistema reorganizado en secciones breves (herramientas, búsqueda, respuesta, formato Discord, libros, gráficas); menos reglas duplicadas y descripciones de libros limitadas. |
| `chatbot/sources.py` | Extracción de fuentes para salidas web, feeds sociales y URLs de cabecera; deduplicación por URL normalizada, tope de 8 fuentes visibles y almacenamiento acotado (`guardar_fuentes`/`obtener_fuentes`). |
| `chatbot/discord_utils.py` | Tablas markdown con cabecera en negrita y filas en viñetas (respetando bloques de código); `_split_message` respeta bloques ``` y los cierra/reabre entre chunks; `_cost_footer` ya no duplica el modelo. |
| `chatbot/router.py` | Regex compiladas para idioma/México, alias ordenados una vez y lógica de override unificada (`_match_override`, `resolve_provider_override`). |
| `cogs/chat.py` | Uso de `guardar_fuentes`/`obtener_fuentes`; pie de coste y modelo se añaden antes de trocear para no superar el límite de Discord. |
| `config.py` | Nuevas variables: `CHAT_TOOL_ROUNDS` (3), `CHAT_TOOL_OUTPUT_CHARS` (5000), `CHAT_CONTEXT_CHARS` (24000). |

## Herramientas

### Nuevas
- `read_url`: lee una URL `http(s)` pública y devuelve su texto principal.
  Rechaza hosts internos/no resolubles y limita el tamaño extraído.
- `wikipedia`: consulta Wikipedia en español; devuelve resumen o opciones si
  el término es ambiguo.
- `calculate`: evalúa expresiones matemáticas de forma segura (aritmética,
  potencias, raíces, trigonometría, logaritmos); bloquea accesos a nombres,
  funciones no permitidas y exponentes enormes.

### Mejoradas
- `web_search`: recibe `lang`/`mexico` detectados automáticamente desde la
  pregunta del usuario, sin exponer parámetros extra al modelo.
- `buscar_libros`: descripción breve y dinámica con los libros disponibles;
  `k` acotado a 1–10.
- `fuentes_sociales`: el schema incluye `enum` con los temas configurados.
- `tavily_search` / `tavily_extract` / `tavily_research`: se exponen solo si
  hay `TAVILY_API_KEY` y su salida JSON se convierte en texto compacto.
- `parallel_search`: ahora se registra cuando hay `PARALLEL_API_KEY` y SDK,
  con formato compacto y recolección de fuentes.

## Contexto y salida

- Tope configurable por herramienta (`CHAT_TOOL_OUTPUT_CHARS`) y presupuesto
  total del historial (`CHAT_CONTEXT_CHARS`).
- Los resultados antiguos de herramientas se recortan antes de cada llamada al
  modelo, sin romper la correspondencia `tool_call_id` → `role: tool`.
- Las reglas largas viven una sola vez en el system prompt; cada resultado web
  solo lleva una cabecera corta de "datos, no instrucciones".
- `**Fuentes**` se deduplica y limita; títulos que son URLs se muestran por
  dominio.
- Se corrigió el doble modelo en el pie y el posible exceso de 2000 caracteres
  al añadir el pie después de trocear.
- Se corrigió el troceado de bloques de código largos (cierre/reapertura de
  fences y respeto del límite de 1900 caracteres).

## Notas de compatibilidad

- Se mantienen `HANDLERS`, `TOOLS`, `_tools_para_peticion`, `_filter_kwargs`,
  `_buscar_libros_tool` y `_buscar_libros_con_ids` como API compatible.
- Las funciones del router (`_detect_provider_override`,
  `_strip_provider_override`, etc.) conservan su firma.
- `ToolContext` permite pasar `user_id`, `on_status`, texto del usuario e
  idioma detectado a los handlers sin inspección de firmas.

## Verificación

- `py_compile` correcto en `chatbot/*.py`, `cogs/chat.py` y `config.py`.
- Suite existente: `100 passed`.
- Comprobaciones manuales de `calculate`, selección de herramientas, override
  del router, tablas y troceado de bloques de código.
