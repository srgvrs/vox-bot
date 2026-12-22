# Plan de refactor de `media/downloader.py`

> **Estado:** el plan original (Fases 0–6) **no se aplicó**. Este documento conserva el diagnóstico, los contratos y las fases como referencia, pero refleja el estado real: la Fase 2 ya se ejecutó con un layout distinto (`types.py`, `errors.py`, `urls.py`, `formats.py`, `ytdlp.py`, `recompress.py`), los re-exports están en `downloader.py`, y quedan pendientes el TODO de `modo_largo.py` y el commit de tests con los monkeypatch traps.

---

## 1. Diagnóstico

`media/downloader.py` (~900 líneas) mezcla hoy seis responsabilidades:

1. **Seguridad de URL** — `_is_safe_url`, `_host_allowed`, `extract_youtube_id`.
2. **Selección de formatos** — `_build_format`, `_build_short_side_format`, `_estimate_size`, `_short_side`, `_is_mp4_video`, `_is_m4a_audio`, `_is_single_mp4`, `_build_candidates`, `_pick_host_formats`, `_pick_instagram_short_side`, `_Candidate`.
3. **Metadatos** — `_pick_title`, `_normalize_thumbnail`, `_GENERIC_TITLES`.
4. **Orquestación de descarga** — `_extract_info_cli`, `extract_info`, `_download_with_format`, `_download_sync`, `_download_video_base`, `download_video`, `_download_largo`.
5. **Recompresión** — `_has_qsv`, `_should_use_qsv`, `_pick_height`, `_recompress_sync`, `recompress_video`, `ffmpeg_available`.
6. **Traducción de errores** — `_map_ytdlp_error`.

### Problemas concretos

- **Duplicación con `media/modo_largo.py`**: `_estimate_size`, `_is_video`, `_is_audio_only`, `_height`, `_pick_audio` y `_map_ytdlp_error` están reimplementados en ambos módulos con ligeras variantes.
- **Duplicación interna**: `_pick_host_formats` y `_pick_instagram_short_side` comparten ~80 % del cuerpo.
- **Estado global mutable** (`_qsv_available`, `_qsv_failed_runtime`) dentro del módulo de descarga; mezcla detección de hardware con orquestación.
- **`_download_sync` devuelve una tupla de 9 elementos**; frágil al tocar cualquier rama. Debería devolver un `DownloadResult` (o dataclass interno).
- **`_download_largo` importa en tiempo de ejecución** (`from media.modo_largo import ...`, `from services.video_queue import extend_timeout`, `from utils.limpieza_temp import limpiar_temp`) para evitar ciclos; síntoma de acoplamiento.
- **`_notify` / `_emit_progress` conviven con la lógica de negocio**; son utilidades de UI.
- **`_map_ytdlp_error` tiene ramas por host** (YouTube, X, TikTok, Instagram) mezcladas con mensajes genéricos.
- **`_build_format` / `_build_short_side_format`** son selectores de yt-dlp que solo se usan como fallback; el camino principal usa IDs exactos. Conviene aislarlos.

---

## 2. Objetivo y no-objetivos

### Objetivo

- Reducir `downloader.py` a orquestación (extraer info → elegir formato → descargar → devolver `DownloadResult`).
- Eliminar la duplicación con `modo_largo.py` y la duplicación interna entre `_pick_host_formats` y `_pick_instagram_short_side`.
- Aislar la recompresión y la detección de QSV en su propio módulo.
- Centralizar la traducción de errores de yt-dlp.
- Mantener exactamente el comportamiento observable.

### No-objetivos

- No cambiar la firma pública de `download_video`, `extract_info`, `recompress_video`, `ffmpeg_available`, `extract_youtube_id`.
- No cambiar los campos de `DownloadResult` ni los valores de `mode` (`"attachment"`, `"recompress"`, `"host"`).
- No cambiar el contrato con `services/video_queue.py` (`extend_timeout`, `Job.runner`), `services/video_cache.py` (campos usados por `CacheEntry`) ni `cogs/video.py` (atributos leídos de `DownloadResult`).
- No tocar `config.py` (mismas claves `settings.*`).
- No añadir dependencias.

---

## 3. Contratos que NO deben cambiar

Verificar en cada fase que estos siguen intactos:

- `download_video(url, max_bytes=None, on_status=None, on_progress=None, info=None) -> DownloadResult`
- `extract_info(url, work_dir) -> dict`
- `recompress_video(result, target_bytes, original_height=None, on_status=None) -> DownloadResult`
- `ffmpeg_available() -> bool`
- `extract_youtube_id(url) -> str | None`
- Campos de `DownloadResult` usados por `cogs/video.py` y `services/video_cache.py`: `path`, `title`, `recompressed`, `duration`, `size`, `height`, `thumbnail`, `notice`, `extractor`, `video_id`, `mode`.
- Excepciones exportadas: `VideoError`, `VideoTooLongError`, `LargoRequerido`, `VideoUnavailableError`, `VideoRestrictedError`, `VideoUnsupportedError`, `VideoNetworkError`, `VideoLoginRequiredError`, `RecompressError`.
- `settings.*` referenciados hoy: `max_video_height`, `host_video_height`, `host_max_mb`, `upload_limit_mb`, `video_max_largo_min`, `video_largo_umbral_min`, `instagram_long_reel_seconds`, `recompress_enabled`, `recompress_max_minutes`, `recompress_max_source_mb`, `recompress_timeout_s`, `encoder`, `temp_dir`, `video_timeout_largo_s`.

---

## 4. Estado real del refactor

La Fase 2 se ejecutó con un **layout distinto** al plan original. Lo que está en disco:

### Módulos creados

| Módulo | Símbolos movidos |
|---|---|
| `media/types.py` | `DownloadResult`, `ProgressCallback` |
| `media/errors.py` | `VideoError`, `VideoTooLongError`, `LargoRequerido`, `VideoUnavailableError`, `VideoRestrictedError`, `VideoUnsupportedError`, `VideoNetworkError`, `VideoLoginRequiredError`, `RecompressError` |
| `media/urls.py` | `_host_allowed`, `_is_safe_url`, `extract_youtube_id`, `_YT_ID_RE`, `_YT_PATH_RE`, `_YT_SHORT_RE`, `_YT_HOSTS` |
| `media/formats.py` | `_short_side`, `_estimate_size`, `_Candidate`, `_is_mp4_video`, `_is_m4a_audio`, `_is_single_mp4`, `_build_candidates`, `_build_format`, `_build_short_side_format`, `_pick_title`, `_pick_instagram_short_side`, `_pick_host_formats`, `_GENERIC_TITLES`, `_SIZE_MARGIN` |
| `media/ytdlp.py` | `_extract_info_cli`, `extract_info`, `_download_with_format`, `_map_ytdlp_error`, `_probe_duration`, `_normalize_thumbnail`, `_emit_progress`, `_EXTRACT_TIMEOUT_S` |
| `media/recompress.py` | `_has_qsv`, `_should_use_qsv`, `_pick_height`, `_recompress_sync`, `recompress_video`, `ffmpeg_available`, `_qsv_available`, `_qsv_failed_runtime`, `_RECOMPRESS_AUDIO_KBPS`, `_RECOMPRESS_MIN_VIDEO_KBPS` |

### Re-exports en `media/downloader.py`

Todos con comentario `# re-export`:

- **Desde `media.errors`**: `LargoRequerido`, `RecompressError`, `VideoError`, `VideoLoginRequiredError`, `VideoNetworkError`, `VideoRestrictedError`, `VideoTooLongError`, `VideoUnavailableError`, `VideoUnsupportedError`.
- **Desde `media.formats`**: `_GENERIC_TITLES`, `_SIZE_MARGIN`, `_Candidate`, `_build_candidates`, `_build_format`, `_build_short_side_format`, `_estimate_size`, `_is_m4a_audio`, `_is_mp4_video`, `_is_single_mp4`, `_pick_host_formats`, `_pick_instagram_short_side`, `_pick_title`, `_short_side`.
- **Desde `media.recompress`**: `_RECOMPRESS_AUDIO_KBPS`, `_RECOMPRESS_MIN_VIDEO_KBPS`, `_has_qsv`, `_pick_height`, `_qsv_available`, `_qsv_failed_runtime`, `_recompress_sync`, `_should_use_qsv`, `ffmpeg_available`, `recompress_video`.
- **Desde `media.types`**: `DownloadResult`, `ProgressCallback`.
- **Desde `media.urls`**: `_YT_HOSTS`, `_YT_ID_RE`, `_YT_PATH_RE`, `_YT_SHORT_RE`, `_host_allowed`, `_is_safe_url`, `extract_youtube_id`.
- **Desde `media.ytdlp`**: `_EXTRACT_TIMEOUT_S`, `_download_with_format`, `_emit_progress`, `_extract_info_cli`, `_map_ytdlp_error`, `_normalize_thumbnail`, `_probe_duration`, `extract_info`.

### Resolución de ciclos

`DownloadResult` y `ProgressCallback` se movieron a `media/types.py` (sin dependencias del split). `recompress.py` importa `DownloadResult` de `media.types`; `downloader.py` importa de `media.types` y re-exporta. **Sin `TYPE_CHECKING`, sin ciclo en runtime.**

### Sin cambios en `downloader.py`

`_download_sync`, `_download_largo`, `_download_video_base`, `download_video`, `_notify` siguen en `downloader.py` con la misma lógica.

### Pendiente

- `# TODO(refactor)` en `media/modo_largo.py` (no se añadió porque el archivo no estaba en el chat).
- Commit de tests con retargeteo de monkeypatches.
- Fases 3–6 del plan original (traducción de errores unificada, recompresión aislada, simplificación de `_download_sync` a dataclass, limpieza final).

---

## 5. Monkeypatch traps para el commit de tests

Estos son los puntos donde un `monkeypatch` sobre `media.downloader.*` **no surte efecto** porque el nombre se lee desde otro módulo:

1. **`_qsv_available` / `_qsv_failed_runtime`**: parchear `media.downloader._qsv_available` **no** afecta a `_has_qsv` / `_should_use_qsv`, que leen `media.recompress._qsv_available`. Retargetear a `media.recompress._qsv_available`.
2. **`_extract_info_cli`**: parchear `media.downloader._extract_info_cli` funciona para `_download_sync` (lo resuelve por globals de `downloader.py`), pero **no** para `extract_info` (lo resuelve por globals de `ytdlp.py`). Para `extract_info`, targetear `media.ytdlp._extract_info_cli`.
3. **`recompress_video` / `ffmpeg_available`**: `cogs/video.py` hizo `from media.downloader import recompress_video`, así que el nombre quedó bound en `cogs.video.__dict__` en import time. Ni parchear `media.recompress` ni `media.downloader` cambia esa binding. Solo `monkeypatch.setattr("cogs.video.recompress_video", ...)` funciona.
4. **`_build_candidates` / `_is_safe_url`**: sí funcionan con `monkeypatch` sobre `media.downloader` porque `_download_sync` y `_download_video_base` los resuelven por globals de `downloader.py`.

**Regla general**: parchea el módulo donde el nombre se **lee** (globals del módulo que hace la llamada), no el módulo donde se **define**, salvo que el import sea local.

---

## 6. Fases restantes (plan original, ajustado)

### Fase 0 — Baseline y red de seguridad (verificar)

- Ejecutar el bot y probar manualmente:
  - `/video` YouTube corto (adjunto).
  - `/video` YouTube > límite (recompresión).
  - `/video` Instagram reel corto.
  - `/video` Instagram reel largo (> `INSTAGRAM_LONG_REEL_SECONDS`).
  - `/video` video > `VIDEO_LARGO_UMBRAL_MIN` (modo largo).
  - `/video` URL no permitida.
  - `/video` video privado.
- Anotar en el PR los logs esperados de cada caso.
- Si existe `tests/`, ejecutar la suite y anotar el estado.

**Verificación**: los 7 casos producen el mismo resultado y los mismos `logger.info` clave que antes del refactor.

### Fase 2 — Selección de formatos y unificación con `modo_largo.py` (ejecutada)

**Nota de estado**: el split en `media/formats.py` descrito en §4 **no existe** en el árbol actual; `media/downloader.py` sigue siendo monolítico. La Fase 2 se ejecutó adaptada a ese estado real (opción B2): dedupe contra `media.downloader` directamente y unificación interna de los pickers.

#### Cambios aplicados

- **`media/downloader.py`**:
  - Nuevo helper `_pick_video_audio(formats, duration, max_bytes, max_short_side, *, prefer_avc=True)` que concentra la lógica común de selección de video+audio (filtro por lado corto, audio más ligero con `abr >= 96`, prioridad `avc1`, primer candidato que quepa en `max_bytes`, fallback al de menor lado corto).
  - `_pick_host_formats` ahora delega en `_pick_video_audio` con `max_short_side=settings.host_video_height`. Conserva el fallback "sin formatos con altura → mejor disponible" y el `logger.warning` de `HOST_MAX_MB` (ahora disparado cuando `chosen_size > max_bytes`).
  - `_pick_instagram_short_side` ahora es un one-liner que delega en `_pick_video_audio` con `max_short_side=480`.
  - Se eliminó ~80 % de duplicación entre ambos pickers.
- **`media/modo_largo.py`**:
  - Importa `_estimate_size` desde `media.downloader` y se eliminó la copia local.
  - Se añadió `# TODO(refactor)` explicando por qué `_is_video`, `_is_audio_only`, `_height` y `_pick_audio` siguen locales: son específicos del modo largo (no exigen `avc1`/`mp4` como `_is_mp4_video`/`_is_m4a_audio` de `downloader.py`). Se unificarán cuando exista un módulo compartido de selección de formatos.
  - `elegir_formato_largo` y `_LARGO_FALLBACK_SELECTOR` se mantienen en `modo_largo.py`.

#### Verificación

- `pytest tests/test_downloader_pure.py -q` → 64 passed (sin cambios en los tests; los pickers mantienen firma y comportamiento observable).
- `pytest -q` → 77 passed.
- `python -c "import media.downloader; import media.modo_largo; import cogs.video"` → OK.
- Logs clave (`Candidatos considerados`, `Candidato elegido/descartado`, `Modo largo: formato elegido`) sin cambios de formato.
- 7 casos manuales de Fase 0: pendientes de verificación manual (requiere ejecutar el bot).

#### Pendiente de Fase 2 (bloqueado por el split)

- Unificar `_is_video` / `_is_audio_only` / `_height` / `_pick_audio` de `modo_largo.py` con los helpers de `downloader.py` en un módulo compartido (`media/formats.py`). Requiere primero ejecutar el split descrito en §4.

### Fase 3 — Traducción de errores unificada

- En `media/errors.py` (o `media/ytdlp.py`): unificar `_map_ytdlp_error` (versión rica de `downloader.py`, con ramas por host) y `_map_ytdlp_error` (versión simple de `modo_largo.py`, que devuelve `str`). Exponer `map_ytdlp_error(exc, url=None) -> VideoError` y `map_ytdlp_error_message(exc) -> str`.
- En `modo_largo.py`: reemplazar `_map_ytdlp_error` por `map_ytdlp_error_message`.

**Verificación**: los 7 casos de Fase 0 pasan; los mensajes de error al usuario son idénticos.

### Fase 4 — Recompresión aislada (ya parcial)

Ya hecho: `media/recompress.py` con `_has_qsv`, `_should_use_qsv`, `_pick_height`, `_recompress_sync`, `recompress_video`, `ffmpeg_available`, `_qsv_available`, `_qsv_failed_runtime`, `_RECOMPRESS_*`.

Pendiente: encapsular el estado de QSV en una clase `QsvDetector` o variables de módulo privadas (opcional; el estado ya vive solo en `recompress.py`).

**Verificación**: los 7 casos de Fase 0 pasan; los logs `Recompresión: bitrate video=...`, `Recompresión intento 1/2`, `h264_qsv falló` son idénticos.

### Fase 5 — Simplificar `_download_sync` y orquestación

- Cambiar `_download_sync` para que devuelva un `DownloadResult` directamente (en lugar de la tupla de 9 elementos). Construir el `DownloadResult` dentro de cada rama (`attachment`, `recompress`, `host`, Instagram largo).
- `_download_video_base` deja de desempaquetar la tupla; solo ajusta `size` si hace falta y devuelve el `DownloadResult`.
- Mover `_notify` y `_emit_progress` a un helper interno `media/_progress.py` (o dejarlos en `downloader.py` si son triviales; decidir en el PR).
- Mover `_download_largo` a `media/modo_largo.py` como `descargar_y_construir_resultado(url, exc, on_status, on_progress) -> DownloadResult`, y que `downloader.py` solo lo invoque. Esto elimina los imports diferidos.
- `downloader.py` queda con: `download_video`, `_download_video_base`, `_download_sync`, `_download_with_format`, `_extract_info_cli`, `extract_info`, y re-exports.

**Verificación**: los 7 casos de Fase 0 pasan; `DownloadResult` tiene los mismos campos y valores en cada caso.

### Fase 6 — Limpieza final

- Revisar imports no usados en `downloader.py`, `modo_largo.py`, `formats.py`, `errors.py`, `recompress.py`, `urls.py`, `types.py`, `ytdlp.py`.
- Verificar que no queden referencias a nombres privados movidos (`_build_candidates`, `_pick_host_formats`, `_map_ytdlp_error`, etc.) fuera de los módulos nuevos.
- Actualizar `docs/CONVENTIONS.md` si se quiere documentar la nueva estructura de `media/` (opcional).
- Ejecutar la suite de tests si existe.

**Verificación**: `python -c "import media.downloader"` sin errores; los 7 casos de Fase 0 pasan; `grep -R "_build_candidates\|_pick_host_formats\|_map_ytdlp_error" media/ cogs/` no devuelve nada fuera de los módulos nuevos.

---

## 7. Riesgos y mitigaciones

| Riesgo | Mitigación |
|---|---|
| Romper imports de `cogs/video.py` | Reexportar desde `media.downloader` todo lo que hoy importa (`DownloadResult`, excepciones, `download_video`, `extract_info`, `extract_youtube_id`, `ffmpeg_available`, `recompress_video`). |
| Cambiar comportamiento de selección de formatos | Mover código sin reescribir lógica; solo renombrar y unificar helpers idénticos. Comparar logs de `Candidatos considerados` antes/después. |
| Romper contrato con `video_cache` | No tocar campos de `DownloadResult` ni valores de `mode`. |
| Romper `video_queue` | No tocar `extend_timeout` ni la firma de `Job.runner`. |
| Ciclos de importación | `errors.py` no importa `downloader`; `formats.py` no importa `downloader`; `recompress.py` importa `errors`, `types` y `proc`, no `downloader`. `downloader.py` importa todos los anteriores. `modo_largo.py` importa `formats` y `errors`, no `downloader`. |
| Estado global de QSV | Encapsulado en `media/recompress.py`; el resto del código no lo toca. |
| Regresiones silenciosas en modo largo | Fase 2 unifica `_estimate_size`/`_pick_audio`; verificar que `elegir_formato_largo` produce el mismo selector para los mismos `info`. |
| Monkeypatch silenciosamente inefectivo en tests | Retargetear a `media.recompress.*`, `media.ytdlp.*` o `cogs.video.*` según dónde se lee el nombre (ver §5). |

---

## 8. Checklist de verificación (por fase)

- [ ] `python -c "import media.downloader"` sin errores.
- [ ] `python -c "import media.modo_largo"` sin errores.
- [ ] `python -c "import cogs.video"` sin errores.
- [ ] `/video` YouTube corto → adjunto.
- [ ] `/video` YouTube > límite → recompresión o host según configuración.
- [ ] `/video` Instagram reel corto → adjunto.
- [ ] `/video` Instagram reel largo → adjunto a 480p de lado corto.
- [ ] `/video` video > `VIDEO_LARGO_UMBRAL_MIN` → modo largo (host).
- [ ] `/video` URL no permitida → error claro.
- [ ] `/video` video privado → error claro.
- [ ] Logs clave idénticos a Fase 0 (`Candidatos considerados`, `Candidato elegido`, `Descarga OK`, `Recompresión: bitrate`, `Modo largo: formato elegido`).
- [ ] `grep` de nombres privados movidos no devuelve referencias fuera de los módulos nuevos.
- [ ] `pytest tests/test_downloader_pure.py -q` pasa.

---

## 9. Próximos pasos inmediatos

1. **Añadir `media/modo_largo.py` al chat** y emitir el `# TODO(refactor)` en la cabecera.
2. **Commit de tests**: retargetear monkeypatches según §5; actualizar `tests/test_downloader_pure.py` y los que referencien `media.downloader.*`.
3. **Fase 2 pendiente**: unificar `_pick_host_formats` / `_pick_instagram_short_side` y eliminar duplicación en `modo_largo.py`.
4. **Fase 3**: unificar `_map_ytdlp_error`.
5. **Fase 5**: `_download_sync` → `DownloadResult`.
6. **Fase 6**: limpieza.
