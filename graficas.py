"""Gráficas de stats base renderizadas con Pillow."""
from __future__ import annotations

from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

_ANCHO = 460
_ALTO = 190
_ETIQUETAS = ("HP", "Atk", "Def", "SpA", "SpD", "Spe")
_CLAVES = ("hp", "atk", "def", "spa", "spd", "spe")
_MAX_STAT = 255


def _color_por_valor(valor: int) -> tuple[int, int, int]:
    """Interpola de rojo (bajo) a verde (alto) según el valor del stat."""
    ratio = max(0.0, min(1.0, valor / _MAX_STAT))
    rojo = int(220 * (1 - ratio) + 40 * ratio)
    verde = int(60 * (1 - ratio) + 200 * ratio)
    azul = 60
    return rojo, verde, azul


def grafica_stats(base: dict[str, int]) -> BytesIO:
    """Genera un PNG 460x190 con una barra horizontal por stat base.

    Devuelve un BytesIO con el PNG listo para adjuntar en Discord.
    """
    img = Image.new("RGB", (_ANCHO, _ALTO), (32, 34, 37))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default()

    margen_izq = 44
    margen_der = 44
    margen_sup = 8
    margen_inf = 8
    ancho_barra = _ANCHO - margen_izq - margen_der
    alto_fila = (_ALTO - margen_sup - margen_inf) // len(_ETIQUETAS)
    alto_barra = max(8, alto_fila - 8)

    for i, (etiqueta, clave) in enumerate(zip(_ETIQUETAS, _CLAVES)):
        valor = int(base.get(clave, 0) or 0)
        y = margen_sup + i * alto_fila
        # Etiqueta a la izquierda.
        draw.text((6, y + alto_barra // 2 - 6), etiqueta, fill=(230, 230, 230), font=font)
        # Fondo de la barra.
        draw.rectangle(
            [margen_izq, y, margen_izq + ancho_barra, y + alto_barra],
            fill=(55, 58, 62),
        )
        # Barra proporcional al valor.
        largo = int(ancho_barra * min(1.0, valor / _MAX_STAT))
        if largo > 0:
            draw.rectangle(
                [margen_izq, y, margen_izq + largo, y + alto_barra],
                fill=_color_por_valor(valor),
            )
        # Número al lado derecho.
        draw.text(
            (margen_izq + ancho_barra + 6, y + alto_barra // 2 - 6),
            str(valor),
            fill=(230, 230, 230),
            font=font,
        )

    buffer = BytesIO()
    img.save(buffer, format="PNG")
    buffer.seek(0)
    return buffer
