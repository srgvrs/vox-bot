# Evaluación de la búsqueda web

Script separado del bot que ejecuta el mismo flujo de búsqueda web
(`ai.web_search.tool`) y la misma llamada al modelo (`ai.client.AIChain`)
para medir la calidad de las respuestas.

## Casos

Los casos viven en `eval/casos.json`. Cada caso tiene:

- `id`: identificador único.
- `tipo`: categoría (`nombre_ambiguo`, `dato_reciente`, `cifra_exacta`,
  `premisa_falsa`, `sin_buenos_resultados`, `espanol_fuentes_ingles`).
- `pregunta`: la consulta que se envía.
- `datos_esperados`: subcadenas que deberían aparecer en el contexto y/o
  en la respuesta.
- `datos_prohibidos`: subcadenas que no deberían aparecer en la respuesta.
- `debe_admitir_no_saber`: si `true`, la respuesta debe admitir que no sabe.

## Ejecución

```bash
python -m eval.run_eval
python -m eval.run_eval --caso ambiguo_python --repeticiones 3
python -m eval.run_eval --verbose
```

Cada caso se ejecuta 5 veces por defecto. Los resultados se guardan en
`eval/resultados/<id>.json` con:

- `consulta`: la pregunta enviada.
- `resultados`: items crudos devueltos por la búsqueda.
- `contexto`: texto formateado que se envía al modelo.
- `modelo`: proveedor:modelo que respondió.
- `respuesta`: texto del modelo.
- `clasificacion`: `ok`, `fallo_busqueda` o `fallo_redaccion`.
- `motivo`: explicación corta de la clasificación.

## Clasificación

- `fallo_busqueda`: ningún dato esperado llegó al contexto.
- `fallo_redaccion`: el dato llegó al contexto pero la respuesta no lo
  contiene, o contiene un dato prohibido, o no admitió no saber cuando
  debía.
- `ok`: la respuesta cumple.
