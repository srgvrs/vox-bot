"""Cog con el grupo de comandos `/equipo` para gestionar equipos Pokémon.

Todos los comandos responden de forma efímera (solo visibles para quien
los invoca). La lógica de persistencia vive en `equipos.py`; aquí solo
se valida la entrada y se construyen las respuestas de Discord.
"""
from __future__ import annotations

import logging
import time
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

import showdown.datos as datos
import showdown.equipos as equipos

logger = logging.getLogger(__name__)


class PublicEquipoView(discord.ui.View):
    """Vista de la copia pública del equipo: solo el botón Ocultar."""

    def __init__(self, author_id: int) -> None:
        super().__init__(timeout=600)
        self.author_id = author_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Solo quien invocó el comando puede ocultar este mensaje.",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    @discord.ui.button(
        label="🙈 Ocultar",
        style=discord.ButtonStyle.secondary,
        row=0,
    )
    async def btn_ocultar(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        """Borra el mensaje público del equipo."""
        try:
            await interaction.message.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            await interaction.response.send_message(
                "El mensaje público ya no existe o no se pudo borrar.",
                ephemeral=True,
            )
            return
        except Exception:
            logger.exception("Error borrando mensaje público del equipo")
            await interaction.response.send_message(
                "No se pudo borrar el mensaje público.", ephemeral=True
            )


class ConfirmarBorrarView(discord.ui.View):
    """Confirmación en dos pasos para borrar un equipo."""

    def __init__(self, equipo: equipos.Equipo, author_id: int) -> None:
        super().__init__(timeout=60)
        self.equipo = equipo
        self.author_id = author_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Solo quien invocó el comando puede usar este botón.",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    @discord.ui.button(
        label="🗑️ Confirmar borrado",
        style=discord.ButtonStyle.danger,
        row=0,
    )
    async def btn_confirmar(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        try:
            borrado = await equipos.borrar(self.author_id, self.equipo.nombre)
        except Exception:
            logger.exception("Error borrando equipo")
            await interaction.response.send_message(
                "No se pudo borrar el equipo. Inténtalo de nuevo.",
                ephemeral=True,
            )
            return
        if not borrado:
            await interaction.response.send_message(
                f"El equipo **{self.equipo.nombre}** ya no existe.",
                ephemeral=True,
            )
            return
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        await interaction.response.edit_message(
            content=f"Equipo **{self.equipo.nombre}** borrado.",
            embed=None,
            view=self,
        )

    @discord.ui.button(
        label="Cancelar",
        style=discord.ButtonStyle.secondary,
        row=0,
    )
    async def btn_cancelar(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        await interaction.response.edit_message(
            content="Borrado cancelado.", embed=None, view=self
        )


class RenombrarModal(discord.ui.Modal, title="Renombrar equipo"):
    """Modal para renombrar un equipo."""

    def __init__(
        self,
        equipo: equipos.Equipo,
        author_id: int,
        view: "EquipoVerView",
    ) -> None:
        super().__init__()
        self.equipo = equipo
        self.author_id = author_id
        self.view_ref = view
        self.nombre_input = discord.ui.TextInput(
            label="Nuevo nombre",
            default=equipo.nombre,
            max_length=_MAX_NOMBRE_EQUIPO,
            required=True,
        )
        self.add_item(self.nombre_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        nuevo = self.nombre_input.value.strip()
        if not nuevo:
            await interaction.response.send_message(
                "El nombre no puede estar vacío.", ephemeral=True
            )
            return
        if len(nuevo) > _MAX_NOMBRE_EQUIPO:
            await interaction.response.send_message(
                f"El nombre no puede superar {_MAX_NOMBRE_EQUIPO} caracteres.",
                ephemeral=True,
            )
            return
        if nuevo == self.equipo.nombre:
            await interaction.response.send_message(
                "El nombre es el mismo; no hay cambios.", ephemeral=True
            )
            return
        existente = await equipos.obtener(self.author_id, nuevo)
        if existente is not None:
            await interaction.response.send_message(
                f"Ya tienes un equipo llamado **{nuevo}**.", ephemeral=True
            )
            return
        try:
            await equipos.guardar(self.author_id, nuevo, self.equipo.sets)
            await equipos.borrar(self.author_id, self.equipo.nombre)
        except Exception:
            logger.exception("Error renombrando equipo")
            await interaction.response.send_message(
                "No se pudo renombrar el equipo. Inténtalo de nuevo.",
                ephemeral=True,
            )
            return
        self.equipo.nombre = nuevo
        try:
            await interaction.response.edit_message(
                embeds=self.view_ref.embeds_actuales(), view=self.view_ref
            )
        except discord.HTTPException:
            await interaction.response.send_message(
                f"Equipo renombrado a **{nuevo}**.", ephemeral=True
            )


class CrearEquipoModal(discord.ui.Modal, title="Crear equipo nuevo"):
    """Modal para crear un equipo nuevo desde el menú de /equipo ver."""

    def __init__(self, author_id: int) -> None:
        super().__init__()
        self.author_id = author_id
        self.nombre_input = discord.ui.TextInput(
            label="Nombre del equipo",
            max_length=_MAX_NOMBRE_EQUIPO,
            required=True,
        )
        self.add_item(self.nombre_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        nombre = self.nombre_input.value.strip()
        if not nombre:
            await interaction.response.send_message(
                "El nombre no puede estar vacío.", ephemeral=True
            )
            return
        if len(nombre) > _MAX_NOMBRE_EQUIPO:
            await interaction.response.send_message(
                f"El nombre no puede superar {_MAX_NOMBRE_EQUIPO} caracteres.",
                ephemeral=True,
            )
            return
        existente = await equipos.obtener(self.author_id, nombre)
        if existente is not None:
            await interaction.response.send_message(
                f"Ya tienes un equipo llamado **{nombre}**.", ephemeral=True
            )
            return
        try:
            await equipos.guardar(self.author_id, nombre, [])
        except equipos.LimiteEquiposError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        except Exception:
            logger.exception("Error creando equipo")
            await interaction.response.send_message(
                "No se pudo crear el equipo. Inténtalo de nuevo.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"Equipo **{nombre}** creado. Usa `/equipo agregar` para añadir Pokémon.",
            ephemeral=True,
        )


class ImportarPasteModal(discord.ui.Modal, title="Importar paste de Showdown"):
    """Modal para pegar texto en formato Showdown."""

    def __init__(self, author_id: int) -> None:
        super().__init__()
        self.author_id = author_id
        self.texto_input = discord.ui.TextInput(
            label="Pega aquí el equipo (formato Showdown)",
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=4000,
        )
        self.add_item(self.texto_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        texto = self.texto_input.value
        try:
            sets = equipos.parsear_pokepaste(texto)
        except Exception:
            logger.exception("Error parseando paste manual")
            await interaction.response.send_message(
                "No se pudo interpretar el texto. Revisa el formato.",
                ephemeral=True,
            )
            return
        if not sets:
            await interaction.response.send_message(
                "No se encontró ningún Pokémon en el texto.", ephemeral=True
            )
            return
        try:
            equipos.validar_sets(sets)
        except equipos.ValidacionError as exc:
            await interaction.response.send_message(
                f"El paste no es válido: {exc}", ephemeral=True
            )
            return
        nombre = "Paste importado"
        existente = await equipos.obtener(self.author_id, nombre)
        if existente is not None:
            sufijo = 2
            while True:
                candidato = f"{nombre} ({sufijo})"
                if await equipos.obtener(self.author_id, candidato) is None:
                    nombre = candidato
                    break
                sufijo += 1
        try:
            await equipos.guardar(self.author_id, nombre, sets)
        except equipos.LimiteEquiposError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        except equipos.ValidacionError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        except Exception:
            logger.exception("Error guardando paste manual")
            await interaction.response.send_message(
                "No se pudo guardar el equipo. Inténtalo de nuevo.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"Equipo importado como **{nombre}** "
            f"({len(sets)}/{_MAX_POKEMON} Pokémon).",
            ephemeral=True,
        )


class CompartirView(discord.ui.View):
    """Vista para gestionar códigos compartidos de un equipo."""

    def __init__(
        self,
        equipo: equipos.Equipo,
        author_id: int,
        codigos: list[tuple[str, str]],
    ) -> None:
        super().__init__(timeout=180)
        self.equipo = equipo
        self.author_id = author_id
        self.codigos = codigos
        for codigo, _fecha in codigos:
            self.add_item(_BotonRevocar(codigo, author_id))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Solo quien invocó el comando puede usar este botón.",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True


class _BotonRevocar(discord.ui.Button):
    """Botón para revocar un código compartido concreto."""

    def __init__(self, codigo: str, author_id: int) -> None:
        super().__init__(
            label=f"🚫 Revocar {codigo}",
            style=discord.ButtonStyle.danger,
            row=0,
        )
        self.codigo = codigo
        self.author_id = author_id

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            borrado = await equipos.revocar(self.author_id, self.codigo)
        except Exception:
            logger.exception("Error revocando código")
            await interaction.response.send_message(
                "No se pudo revocar el código. Inténtalo de nuevo.",
                ephemeral=True,
            )
            return
        if not borrado:
            await interaction.response.send_message(
                f"El código `{self.codigo}` ya no existe.", ephemeral=True
            )
            return
        self.disabled = True
        await interaction.response.edit_message(view=self.view)
        await interaction.followup.send(
            f"Código `{self.codigo}` revocado.", ephemeral=True
        )


class EquipoVerView(discord.ui.View):
    """Vista del embed de /equipo ver con botones de gestión y paginación."""

    def __init__(
        self,
        equipo: equipos.Equipo,
        author_id: int,
        pagina: int = 0,
    ) -> None:
        super().__init__(timeout=180)
        self.equipo = equipo
        self.author_id = author_id
        self.mensaje_publico: discord.Message | None = None
        self.pagina = max(0, min(pagina, max(0, len(equipo.sets) - 1)))
        if not any(_set_vacio(s) for s in equipo.sets if isinstance(s, dict)):
            self.btn_completar.disabled = True
        self._actualizar_pagina()

    def _actualizar_pagina(self) -> None:
        """Habilita/deshabilita las flechas según la página actual."""
        total = len(self.equipo.sets)
        self.btn_prev.disabled = self.pagina <= 0
        self.btn_next.disabled = self.pagina >= total - 1

    def embeds_actuales(self) -> list[discord.Embed]:
        """Devuelve los embeds de la página actual (cabecera + Pokémon)."""
        balance, x4 = _debilidades_equipo(self.equipo.sets)
        embeds: list[discord.Embed] = [_embed_cabecera(self.equipo, balance, x4)]
        if 0 <= self.pagina < len(self.equipo.sets):
            set_ = self.equipo.sets[self.pagina]
            if isinstance(set_, dict):
                embeds.append(_embed_pokemon(set_))
        return embeds

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Solo quien invocó el comando puede usar este botón.",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    @discord.ui.button(
        label="📤 Exportar Pokepaste",
        style=discord.ButtonStyle.secondary,
        row=0,
    )
    async def btn_exportar(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        from cogs.ficha import enviar_export

        texto = equipos.exportar_pokepaste(self.equipo)
        await enviar_export(
            interaction, texto, self.equipo.nombre, self.author_id
        )

    @discord.ui.button(
        label="✨ Completar sets vacíos",
        style=discord.ButtonStyle.primary,
        row=0,
    )
    async def btn_completar(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        """Rellena con el set popular los Pokémon sin datos."""
        cambiados = 0
        nuevos_sets: list[dict[str, Any]] = []
        for set_ in self.equipo.sets:
            if not isinstance(set_, dict):
                nuevos_sets.append(set_)
                continue
            if _set_vacio(set_):
                copia = dict(set_)
                equipos.aplicar_set_por_defecto(copia)
                nuevos_sets.append(copia)
                cambiados += 1
            else:
                nuevos_sets.append(set_)
        if cambiados == 0:
            await interaction.response.send_message(
                "No hay sets vacíos que completar.", ephemeral=True
            )
            return
        try:
            await equipos.guardar(
                self.author_id, self.equipo.nombre, nuevos_sets
            )
        except Exception:
            logger.exception("Error completando sets del equipo")
            await interaction.response.send_message(
                "No se pudo guardar el equipo. Inténtalo de nuevo.",
                ephemeral=True,
            )
            return
        self.equipo.sets = nuevos_sets
        button.disabled = True
        self._actualizar_pagina()
        await interaction.response.edit_message(
            embeds=self.embeds_actuales(), view=self
        )
        await interaction.followup.send(
            f"Se completaron {cambiados} set(s) con el set popular.",
            ephemeral=True,
        )

    @discord.ui.button(
        label="◀",
        style=discord.ButtonStyle.secondary,
        row=2,
    )
    async def btn_prev(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if self.pagina > 0:
            self.pagina -= 1
        self._actualizar_pagina()
        await interaction.response.edit_message(
            embeds=self.embeds_actuales(), view=self
        )

    @discord.ui.button(
        label="▶",
        style=discord.ButtonStyle.secondary,
        row=2,
    )
    async def btn_next(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if self.pagina < len(self.equipo.sets) - 1:
            self.pagina += 1
        self._actualizar_pagina()
        await interaction.response.edit_message(
            embeds=self.embeds_actuales(), view=self
        )

    @discord.ui.button(
        label="👁️ Mostrar a todos",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def btn_ojo(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        """Publica una copia de solo lectura del equipo en el canal."""
        restante = _eye_cooldown_restante(self.author_id)
        if restante > 0:
            await interaction.response.send_message(
                f"Espera {restante} s antes de volver a mostrar el equipo.",
                ephemeral=True,
            )
            return
        _marcar_eye_cooldown(self.author_id)
        embeds = _embeds_equipo(self.equipo)
        view_publica = PublicEquipoView(self.author_id)
        try:
            mensaje = await interaction.channel.send(
                embeds=embeds,
                view=view_publica,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.exception("Error publicando equipo en el canal")
            await interaction.response.send_message(
                "No se pudo publicar el equipo en el canal.", ephemeral=True
            )
            return
        self.mensaje_publico = mensaje
        await interaction.response.send_message(
            "Equipo publicado en el canal.", ephemeral=True
        )

    @discord.ui.button(
        label="🔗 Compartir",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def btn_compartir(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        """Genera o lista códigos compartidos del equipo."""
        try:
            activos = await equipos.listar_compartidos(
                self.author_id, self.equipo.nombre
            )
        except Exception:
            logger.exception("Error listando códigos compartidos")
            await interaction.response.send_message(
                "No se pudieron consultar los códigos compartidos.",
                ephemeral=True,
            )
            return
        if activos:
            lineas = [
                f"`{codigo}` — {fecha}" for codigo, fecha in activos
            ]
            view = CompartirView(self.equipo, self.author_id, activos)
            await interaction.response.send_message(
                "Este equipo ya tiene códigos activos:\n"
                + "\n".join(lineas),
                view=view,
                ephemeral=True,
            )
            return
        try:
            codigo = await equipos.compartir(
                self.author_id, self.equipo.nombre
            )
        except equipos.EquipoNoEncontrado as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        except Exception:
            logger.exception("Error compartiendo equipo")
            await interaction.response.send_message(
                "No se pudo compartir el equipo. Inténtalo de nuevo.",
                ephemeral=True,
            )
            return
        view = CompartirView(
            self.equipo, self.author_id, [(codigo, "ahora")]
        )
        await interaction.response.send_message(
            f"Código para **{self.equipo.nombre}**: `{codigo}`\n"
            f"Otros usuarios pueden importarlo con `/equipo importar`.",
            view=view,
            ephemeral=True,
        )

    @discord.ui.button(
        label="✏️ Renombrar",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def btn_renombrar(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.send_modal(
            RenombrarModal(self.equipo, self.author_id, self)
        )

    @discord.ui.button(
        label="🗑️ Borrar equipo",
        style=discord.ButtonStyle.danger,
        row=1,
    )
    async def btn_borrar(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        view = ConfirmarBorrarView(self.equipo, self.author_id)
        await interaction.response.send_message(
            f"¿Seguro que quieres borrar el equipo **{self.equipo.nombre}**? "
            "Esta acción no se puede deshacer.",
            view=view,
            ephemeral=True,
        )

_MAX_POKEMON = 6
_MAX_SUGERENCIAS = 25
_PASTE_COOLDOWN_SECONDS = 30
_paste_cooldowns: dict[int, float] = {}
_EYE_COOLDOWN_SECONDS = 10
_eye_cooldowns: dict[int, float] = {}
_MAX_NOMBRE_EQUIPO = 32


def _eye_cooldown_restante(user_id: int) -> int:
    """Devuelve los segundos restantes de cooldown del botón ojo."""
    ahora = time.monotonic()
    ultimo = _eye_cooldowns.get(user_id)
    if ultimo is None:
        return 0
    restante = _EYE_COOLDOWN_SECONDS - (ahora - ultimo)
    return int(restante) if restante > 0 else 0


def _marcar_eye_cooldown(user_id: int) -> None:
    """Registra el uso del botón ojo para el usuario."""
    _eye_cooldowns[user_id] = time.monotonic()


def _paste_cooldown_restante(user_id: int) -> int:
    """Devuelve los segundos restantes de cooldown de paste para el usuario."""
    ahora = time.monotonic()
    ultimo = _paste_cooldowns.get(user_id)
    if ultimo is None:
        return 0
    restante = _PASTE_COOLDOWN_SECONDS - (ahora - ultimo)
    return int(restante) if restante > 0 else 0


def _marcar_paste_cooldown(user_id: int) -> None:
    """Registra el uso de paste para el usuario."""
    _paste_cooldowns[user_id] = time.monotonic()


def _toid(nombre: str) -> str:
    """Normaliza un nombre al formato id de Showdown."""
    return datos.toid(nombre)


def _nombre_pokemon(set_: dict[str, Any]) -> str:
    """Devuelve el nombre visible del Pokémon de un set."""
    return str(set_.get("pokemon") or set_.get("species") or "?")


def _buscar_pokemon(nombre: str) -> str | None:
    """Devuelve el id canónico de un Pokémon del pokedex, o None si no existe."""
    clave = _toid(nombre)
    if not clave:
        return None
    entrada = datos.pokedex.get(clave)
    if isinstance(entrada, dict):
        return clave
    return None


def _nombre_visible_pokemon(pid: str) -> str:
    """Devuelve el nombre visible de un Pokémon a partir de su id."""
    entrada = datos.pokedex.get(pid)
    if isinstance(entrada, dict):
        nombre = entrada.get("name")
        if isinstance(nombre, str) and nombre:
            return nombre
    return pid.capitalize()


def _ya_tiene_pokemon(sets: list[dict[str, Any]], pid: str) -> bool:
    """Devuelve True si el equipo ya contiene ese Pokémon."""
    for set_ in sets:
        if not isinstance(set_, dict):
            continue
        actual = _toid(_nombre_pokemon(set_))
        if actual == pid:
            return True
    return False


# Tabla mínima de debilidades por tipo (atacante -> defensores a los que pega x2).
# Solo se usa para calcular debilidades comunes del equipo.
_DEBILIDADES: dict[str, set[str]] = {
    "normal": set(),
    "fire": {"grass", "ice", "bug", "steel"},
    "water": {"fire", "ground", "rock"},
    "electric": {"water", "flying"},
    "grass": {"water", "ground", "rock"},
    "ice": {"grass", "ground", "flying", "dragon"},
    "fighting": {"normal", "ice", "rock", "dark", "steel"},
    "poison": {"grass", "fairy"},
    "ground": {"fire", "electric", "poison", "rock", "steel"},
    "flying": {"grass", "fighting", "bug"},
    "psychic": {"fighting", "poison"},
    "bug": {"grass", "psychic", "dark"},
    "rock": {"fire", "ice", "flying", "bug"},
    "ghost": {"psychic", "ghost"},
    "dragon": {"dragon"},
    "dark": {"psychic", "ghost"},
    "steel": {"ice", "rock", "fairy"},
    "fairy": {"fighting", "dragon", "dark"},
}


# Tabla de resistencias/inmunidades por tipo (atacante -> defensores que lo resisten).
_RESISTENCIAS: dict[str, set[str]] = {
    "normal": {"rock", "steel", "ghost"},
    "fire": {"fire", "water", "rock", "dragon"},
    "water": {"water", "grass", "dragon"},
    "electric": {"electric", "grass", "dragon", "ground"},
    "grass": {"fire", "grass", "poison", "flying", "bug", "dragon", "steel"},
    "ice": {"fire", "water", "ice", "steel"},
    "fighting": {"poison", "flying", "psychic", "bug", "fairy", "ghost"},
    "poison": {"poison", "ground", "rock", "ghost", "steel"},
    "ground": {"grass", "bug", "flying"},
    "flying": {"electric", "rock", "steel"},
    "psychic": {"psychic", "steel", "dark"},
    "bug": {"fire", "fighting", "poison", "flying", "ghost", "steel", "fairy"},
    "rock": {"fighting", "ground", "steel"},
    "ghost": {"dark", "normal"},
    "dragon": {"steel", "fairy"},
    "dark": {"fighting", "dark", "fairy"},
    "steel": {"fire", "water", "electric", "steel"},
    "fairy": {"fire", "poison", "steel"},
}


def _multiplicador_tipo(atacante: str, tipos_pk: list[str]) -> float:
    """Devuelve el multiplicador de daño de un tipo atacante contra los tipos dados."""
    mult = 1.0
    for t in tipos_pk:
        if t in _DEBILIDADES.get(atacante, set()):
            mult *= 2
        elif t in _RESISTENCIAS.get(atacante, set()):
            mult *= 0.5
    return mult


def _debilidades_equipo(
    sets: list[dict[str, Any]],
) -> tuple[list[tuple[str, int, int]], list[str]]:
    """Calcula el balance defensivo del equipo.

    Devuelve (lista, x4) donde:
    - lista: [(tipo_atacante, nº débiles, nº resistentes)] ordenada de peor
      a mejor balance, solo con tipos donde haya más débiles que resistentes,
      máximo 6.
    - x4: nombres de Pokémon con debilidad x4 a algún tipo.
    """
    debiles: dict[str, int] = {}
    resistentes: dict[str, int] = {}
    x4: list[str] = []
    for set_ in sets:
        if not isinstance(set_, dict):
            continue
        nombre = _nombre_pokemon(set_)
        entrada = datos.datos_pokemon(nombre)
        tipos = entrada.get("types") if isinstance(entrada, dict) else None
        if not isinstance(tipos, list) or not tipos:
            continue
        tipos_pk = [str(t).lower() for t in tipos]
        for atacante in _DEBILIDADES:
            mult = _multiplicador_tipo(atacante, tipos_pk)
            if mult >= 2:
                debiles[atacante] = debiles.get(atacante, 0) + 1
                if mult >= 4 and nombre not in x4:
                    x4.append(nombre)
            elif mult <= 0.5:
                resistentes[atacante] = resistentes.get(atacante, 0) + 1
    balance: list[tuple[str, int, int]] = []
    for tipo, n_deb in debiles.items():
        n_res = resistentes.get(tipo, 0)
        if n_deb > n_res:
            balance.append((tipo, n_deb, n_res))
    balance.sort(key=lambda x: (-(x[1] - x[2]), -x[1], x[0]))
    return balance[:6], x4


# Habilidades que otorgan inmunidad a un tipo (id de habilidad -> tipo).
_INMUNIDADES_HABILIDAD: dict[str, str] = {
    "levitate": "ground",
    "flashfire": "fire",
    "waterabsorb": "water",
    "stormdrain": "water",
    "dryskin": "water",
    "voltabsorb": "electric",
    "lightningrod": "electric",
    "motordrive": "electric",
    "sapsipper": "grass",
    "eartheater": "ground",
}


def _debilidades_pokemon(
    set_: dict[str, Any],
) -> tuple[list[str], list[str], list[str]] | None:
    """Calcula debilidades e inmunidades individuales de un Pokémon.

    Devuelve (x4, x2, inmunes) con ids de tipo en inglés, o None si el
    Pokémon no está en el pokedex.
    """
    nombre = _nombre_pokemon(set_)
    entrada = datos.datos_pokemon(nombre)
    tipos = entrada.get("types") if isinstance(entrada, dict) else None
    if not isinstance(tipos, list) or not tipos:
        return None
    tipos_pk = [str(t).lower() for t in tipos]
    hab = set_.get("ability")
    hab_id = _toid(hab) if isinstance(hab, str) and hab.strip() else ""
    tipo_inmune_hab = _INMUNIDADES_HABILIDAD.get(hab_id) if hab_id else None

    x4: list[str] = []
    x2: list[str] = []
    inmunes: list[str] = []
    for atacante in _DEBILIDADES:
        mult = _multiplicador_tipo(atacante, tipos_pk)
        if mult >= 4:
            x4.append(atacante)
        elif mult >= 2:
            x2.append(atacante)
        elif mult == 0:
            inmunes.append(atacante)
        elif tipo_inmune_hab == atacante:
            inmunes.append(atacante)
    return x4, x2, inmunes


_MAX_EMBEDS = 10
_MAX_CHARS_TOTAL = 6000


def _set_vacio(set_: dict[str, Any]) -> bool:
    """Devuelve True si el set no tiene item, habilidad ni movimientos."""
    item = set_.get("item")
    hab = set_.get("ability")
    movs = set_.get("moves")
    tiene_item = isinstance(item, str) and bool(item.strip())
    tiene_hab = isinstance(hab, str) and bool(hab.strip())
    tiene_movs = isinstance(movs, list) and any(
        isinstance(m, str) and m.strip() for m in movs
    )
    return not (tiene_item or tiene_hab or tiene_movs)


def _nombre_movimiento(mov: str) -> str:
    """Devuelve el nombre oficial en inglés de un movimiento (fallback al id)."""
    entrada = datos.moves.get(datos.toid(mov))
    if isinstance(entrada, dict):
        nombre = entrada.get("name")
        if isinstance(nombre, str) and nombre:
            return nombre
    return mov


def _tipo_movimiento(mov: str) -> str | None:
    """Devuelve el tipo (id en inglés) de un movimiento, o None."""
    entrada = datos.moves.get(datos.toid(mov))
    if isinstance(entrada, dict):
        tipo = entrada.get("type")
        if isinstance(tipo, str) and tipo:
            return tipo.lower()
    return None


def _linea_movimiento(mov: str) -> str:
    """Devuelve una línea compacta con el nombre y el tipo del movimiento."""
    nombre = _nombre_movimiento(mov)
    tipo = _tipo_movimiento(mov)
    if tipo:
        return f"• {nombre} · {datos.nombre_tipo(tipo)}"
    return f"• {nombre}"


def _embed_pokemon(set_: dict[str, Any]) -> discord.Embed:
    """Construye el embed compacto de un Pokémon del equipo."""
    nombre = _nombre_pokemon(set_)
    pid = _toid(nombre)
    entrada = datos.datos_pokemon(nombre)
    tipos = entrada.get("types") if isinstance(entrada, dict) else None
    tipos_lista = (
        [str(t).lower() for t in tipos]
        if isinstance(tipos, list) and tipos
        else []
    )
    tipos_txt = " / ".join(datos.nombre_tipo(t) for t in tipos_lista) or "—"
    tipo_principal = tipos_lista[0] if tipos_lista else None
    color = datos.color_por_tipo(tipo_principal)

    embed = discord.Embed(
        title=f"{nombre} · {tipos_txt}",
        color=color,
    )
    embed.set_thumbnail(url=datos.sprite_url(pid))

    if _set_vacio(set_):
        embed.description = "Set sin completar"
        return embed

    item = set_.get("item")
    item_txt = (
        datos.nombre_item(item)
        if isinstance(item, str) and item.strip()
        else "—"
    )
    hab = set_.get("ability")
    hab_txt = (
        datos.nombre_habilidad(hab)
        if isinstance(hab, str) and hab.strip()
        else "—"
    )
    nat = set_.get("nature")
    nat_txt = str(nat) if isinstance(nat, str) and nat.strip() else "—"
    embed.description = f"{item_txt} · {hab_txt} · {nat_txt}"

    movs = set_.get("moves")
    movs_lista = (
        [str(m) for m in movs if isinstance(m, str) and m.strip()]
        if isinstance(movs, list)
        else []
    )
    if movs_lista:
        col_a = movs_lista[:2]
        col_b = movs_lista[2:4]
        embed.add_field(
            name="Movimientos",
            value="\n".join(_linea_movimiento(m) for m in col_a) or "—",
            inline=True,
        )
        embed.add_field(
            name="\u200b",
            value="\n".join(_linea_movimiento(m) for m in col_b) or "—",
            inline=True,
        )
    else:
        embed.add_field(name="Movimientos", value="—", inline=False)

    debilidades = _debilidades_pokemon(set_)
    if debilidades is not None:
        x4, x2, inmunes = debilidades
        lineas: list[str] = []
        if x4 or x2:
            partes: list[str] = []
            if x4:
                partes.append(
                    "x4 " + ", ".join(datos.nombre_tipo(t) for t in x4)
                )
            if x2:
                partes.append(
                    "x2 " + ", ".join(datos.nombre_tipo(t) for t in x2)
                )
            lineas.append("⚠️ Débil: " + " · ".join(partes))
        else:
            lineas.append("Sin debilidades")
        if inmunes:
            lineas.append(
                "🛡️ Inmune: "
                + ", ".join(datos.nombre_tipo(t) for t in inmunes)
            )
        embed.add_field(
            name="\u200b",
            value="\n".join(lineas),
            inline=False,
        )
    return embed


def _embed_cabecera(
    equipo: equipos.Equipo,
    balance: list[tuple[str, int, int]],
    x4: list[str],
) -> discord.Embed:
    """Construye el embed de cabecera con el resumen y las debilidades."""
    embed = discord.Embed(
        title=f"Equipo: {equipo.nombre}",
        description=(
            f"{len(equipo.sets)}/{_MAX_POKEMON} Pokémon"
            + (" · ⭐ predeterminado" if equipo.es_default else "")
        ),
        color=0x3B4CCA,
    )
    if balance:
        deb_txt = " · ".join(
            f"{datos.nombre_tipo(tipo)} {n_deb}/{n_res}"
            for tipo, n_deb, n_res in balance
        )
        embed.add_field(
            name="Debilidades del equipo (débiles/resisten)",
            value=deb_txt,
            inline=False,
        )
    if x4:
        embed.add_field(
            name="⚠️ Debilidad x4",
            value=", ".join(x4),
            inline=False,
        )
    return embed


def _chars_embed(embed: discord.Embed) -> int:
    """Cuenta los caracteres visibles de un embed (título, descripción, campos)."""
    total = len(embed.title or "") + len(embed.description or "")
    for field in embed.fields:
        total += len(field.name) + len(field.value)
    return total


def _acortar_debilidades(embed: discord.Embed) -> bool:
    """Acorta el campo de debilidades del embed si existe. Devuelve True si cambió."""
    for field in embed.fields:
        if field.value.startswith(("⚠️ Débil:", "Sin debilidades")):
            lineas = field.value.split("\n")
            if len(lineas) > 1:
                # Quitar primero la línea de inmunidades.
                field.value = lineas[0]
                return True
            if " · " in lineas[0]:
                # Quitar la parte x2, dejar solo x4.
                field.value = lineas[0].split(" · ")[0]
                return True
            if lineas[0].startswith("⚠️ Débil:"):
                field.value = "Sin debilidades"
                return True
    return False


def _embeds_equipo(equipo: equipos.Equipo) -> list[discord.Embed]:
    """Construye la lista de embeds del equipo respetando los límites."""
    balance, x4 = _debilidades_equipo(equipo.sets)
    embeds: list[discord.Embed] = [_embed_cabecera(equipo, balance, x4)]
    total_chars = _chars_embed(embeds[0])
    for set_ in equipo.sets:
        if not isinstance(set_, dict):
            continue
        if len(embeds) >= _MAX_EMBEDS:
            break
        emb = _embed_pokemon(set_)
        emb_chars = _chars_embed(emb)
        while total_chars + emb_chars > _MAX_CHARS_TOTAL and _acortar_debilidades(emb):
            emb_chars = _chars_embed(emb)
        if total_chars + emb_chars > _MAX_CHARS_TOTAL:
            break
        embeds.append(emb)
        total_chars += emb_chars
    return embeds


class AgregarOtroModal(discord.ui.Modal, title="Agregar otro Pokémon"):
    """Modal para añadir otro Pokémon al mismo equipo."""

    def __init__(
        self,
        equipo_nombre: str,
        author_id: int,
        view: "AgregarConfirmView",
    ) -> None:
        super().__init__()
        self.equipo_nombre = equipo_nombre
        self.author_id = author_id
        self.view_ref = view
        self.pokemon_input = discord.ui.TextInput(
            label="Nombre del Pokémon",
            placeholder="Ej. Great Tusk",
            required=True,
            max_length=64,
        )
        self.add_item(self.pokemon_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        texto = self.pokemon_input.value.strip()
        pid = _buscar_pokemon(texto)
        if pid is None:
            await interaction.response.send_message(
                f"No conozco al Pokémon **{texto}**.", ephemeral=True
            )
            return
        actual = await equipos.obtener(self.author_id, self.equipo_nombre)
        if actual is None:
            await interaction.response.send_message(
                f"El equipo **{self.equipo_nombre}** ya no existe.",
                ephemeral=True,
            )
            return
        if len(actual.sets) >= _MAX_POKEMON:
            await interaction.response.send_message(
                f"El equipo ya tiene {_MAX_POKEMON} Pokémon.", ephemeral=True
            )
            return
        if _ya_tiene_pokemon(actual.sets, pid):
            await interaction.response.send_message(
                f"**{_nombre_visible_pokemon(pid)}** ya está en el equipo.",
                ephemeral=True,
            )
            return
        nuevo_set: dict[str, Any] = {
            "pokemon": _nombre_visible_pokemon(pid),
        }
        equipos.aplicar_set_por_defecto(nuevo_set)
        sets = [*actual.sets, nuevo_set]
        try:
            await equipos.guardar(self.author_id, self.equipo_nombre, sets)
        except Exception:
            logger.exception("Error guardando equipo")
            await interaction.response.send_message(
                "No se pudo guardar el equipo. Inténtalo de nuevo.",
                ephemeral=True,
            )
            return
        actual.sets = sets
        self.view_ref.equipo = actual
        self.view_ref.pagina = len(sets) - 1
        self.view_ref.actualizar_botones()
        await interaction.response.edit_message(
            content=self.view_ref.texto_confirmacion(),
            view=self.view_ref,
        )


class AgregarConfirmView(discord.ui.View):
    """Vista de confirmación tras /equipo agregar con acciones rápidas."""

    def __init__(
        self,
        equipo: equipos.Equipo,
        author_id: int,
        pagina: int,
    ) -> None:
        super().__init__(timeout=180)
        self.equipo = equipo
        self.author_id = author_id
        self.pagina = pagina
        if len(equipo.sets) >= _MAX_POKEMON:
            self.btn_agregar_otro.disabled = True
            self.btn_agregar_otro.label = "➕ Agregar otro (equipo lleno)"

    def texto_confirmacion(self) -> str:
        """Devuelve el texto de confirmación con item · habilidad del último set."""
        if not self.equipo.sets:
            return f"Equipo **{self.equipo.nombre}** actualizado."
        set_ = self.equipo.sets[-1]
        nombre = _nombre_pokemon(set_) if isinstance(set_, dict) else "?"
        item = set_.get("item") if isinstance(set_, dict) else None
        hab = set_.get("ability") if isinstance(set_, dict) else None
        item_txt = (
            datos.nombre_item(item)
            if isinstance(item, str) and item.strip()
            else "—"
        )
        hab_txt = (
            datos.nombre_habilidad(hab)
            if isinstance(hab, str) and hab.strip()
            else "—"
        )
        return (
            f"**{nombre}** añadido a **{self.equipo.nombre}** "
            f"({len(self.equipo.sets)}/{_MAX_POKEMON}).\n"
            f"{item_txt} · {hab_txt}"
        )

    def actualizar_botones(self) -> None:
        """Actualiza el estado de los botones tras añadir otro Pokémon."""
        if len(self.equipo.sets) >= _MAX_POKEMON:
            self.btn_agregar_otro.disabled = True
            self.btn_agregar_otro.label = "➕ Agregar otro (equipo lleno)"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Solo quien invocó el comando puede usar estos botones.",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    @discord.ui.button(
        label="📋 Ver equipo",
        style=discord.ButtonStyle.primary,
        row=0,
    )
    async def btn_ver(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        view = EquipoVerView(self.equipo, self.author_id, pagina=self.pagina)
        await interaction.response.edit_message(
            content=None, embeds=view.embeds_actuales(), view=view
        )

    @discord.ui.button(
        label="✏️ Editar este Pokémon",
        style=discord.ButtonStyle.secondary,
        row=0,
    )
    async def btn_editar(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        import meta
        from cogs.ficha import CalcView, EditorSetView, FichaView

        if not self.equipo.sets:
            await interaction.response.send_message(
                "El equipo está vacío.", ephemeral=True
            )
            return
        set_ = self.equipo.sets[-1]
        if not isinstance(set_, dict):
            await interaction.response.send_message(
                "No se pudo abrir el editor.", ephemeral=True
            )
            return
        nombre = _nombre_pokemon(set_)
        ficha_datos = meta.ficha(nombre)
        if ficha_datos is None:
            await interaction.response.send_message(
                f"No hay datos de meta para **{nombre}**.", ephemeral=True
            )
            return
        ficha_view = FichaView(ficha_datos, self.author_id)
        calc = CalcView(ficha_datos, self.author_id, ficha_view)
        calc.habilidad_editada = str(set_.get("ability") or "")
        calc.item_editado = str(set_.get("item") or "")
        calc.movimientos_editados = list(set_.get("moves") or [])
        calc.nat = str(set_.get("nature") or "Hardy")
        calc.es_champions = set_.get("mode", "champions") == "champions"
        calc.nivel = int(set_.get("level") or 50)
        ivs = set_.get("ivs") or {}
        if isinstance(ivs, dict) and "all" in ivs:
            calc.iv = int(ivs["all"])
        evs = set_.get("evs") or {}
        if isinstance(evs, dict):
            for k, v in evs.items():
                if k in calc.reparto:
                    calc.reparto[k] = int(v)
        editor = EditorSetView(
            calc,
            origen="equipo",
            equipo_nombre=self.equipo.nombre,
            slot_index=len(self.equipo.sets) - 1,
        )
        await interaction.response.edit_message(
            content=None, embed=editor._embed(), attachments=[], view=editor
        )

    @discord.ui.button(
        label="➕ Agregar otro",
        style=discord.ButtonStyle.success,
        row=0,
    )
    async def btn_agregar_otro(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.send_modal(
            AgregarOtroModal(self.equipo.nombre, self.author_id, self)
        )


class EquipoSelectorView(discord.ui.View):
    """Menú para elegir un equipo del usuario o crear uno nuevo."""

    def __init__(
        self,
        lista: list[equipos.Equipo],
        author_id: int,
    ) -> None:
        super().__init__(timeout=180)
        self.lista = lista
        self.author_id = author_id
        opciones = [
            discord.SelectOption(
                label=eq.nombre[:100],
                value=eq.nombre[:100],
                description=f"{len(eq.sets)}/{_MAX_POKEMON} Pokémon",
            )
            for eq in lista[:25]
        ]
        opciones.append(
            discord.SelectOption(
                label="➕ Crear equipo nuevo",
                value="__crear__",
                description="Crea un equipo vacío con un nombre nuevo",
            )
        )
        self.selector = discord.ui.Select(
            placeholder="Elige un equipo…",
            options=opciones,
            row=0,
        )
        self.selector.callback = self._on_select
        self.add_item(self.selector)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Solo quien invocó el comando puede usar este menú.",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Select):
                child.disabled = True

    async def _on_select(self, interaction: discord.Interaction) -> None:
        valor = self.selector.values[0]
        if valor == "__crear__":
            await interaction.response.send_modal(
                CrearEquipoModal(self.author_id)
            )
            return
        actual = await equipos.obtener(self.author_id, valor)
        if actual is None:
            await interaction.response.send_message(
                f"El equipo **{valor}** ya no existe.", ephemeral=True
            )
            return
        if not actual.sets:
            await interaction.response.send_message(
                f"El equipo **{actual.nombre}** está vacío. "
                "Usa `/equipo agregar` para añadir Pokémon.",
                ephemeral=True,
            )
            return
        view = EquipoVerView(actual, self.author_id)
        await interaction.response.edit_message(
            content=None, embeds=view.embeds_actuales(), view=view
        )


def _ya_tiene_item(sets: list[dict[str, Any]], item: str) -> bool:
    """Devuelve True si el equipo ya contiene ese item."""
    clave = _toid(item)
    if not clave:
        return False
    for set_ in sets:
        if not isinstance(set_, dict):
            continue
        actual = set_.get("item")
        if isinstance(actual, str) and _toid(actual) == clave:
            return True
    return False


async def _autocompletar_equipo(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Sugiere los equipos del usuario que coincidan con el texto escrito."""
    consulta = current.strip().lower()
    try:
        lista = await equipos.listar(interaction.user.id)
    except Exception:
        logger.exception("Error listando equipos para autocomplete")
        return []
    coincidencias = [
        e.nombre for e in lista if not consulta or consulta in e.nombre.lower()
    ]
    coincidencias.sort(key=str.lower)
    return [
        app_commands.Choice(name=nombre[:100], value=nombre[:100])
        for nombre in coincidencias[:_MAX_SUGERENCIAS]
    ]


async def _autocompletar_pokemon(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Sugiere Pokémon del pokedex que coincidan con el texto escrito."""
    consulta = _toid(current)
    if not datos.pokedex:
        return []
    coincidencias: list[tuple[str, str]] = []
    for pid, entrada in datos.pokedex.items():
        if not isinstance(entrada, dict):
            continue
        nombre = entrada.get("name")
        if not isinstance(nombre, str) or not nombre:
            continue
        if consulta and consulta not in pid and consulta not in _toid(nombre):
            continue
        coincidencias.append((nombre, pid))
        if len(coincidencias) >= _MAX_SUGERENCIAS * 4:
            break
    coincidencias.sort(key=lambda par: par[0].lower())
    return [
        app_commands.Choice(name=nombre, value=pid)
        for nombre, pid in coincidencias[:_MAX_SUGERENCIAS]
    ]


class Equipo(commands.Cog):
    """Comandos `/equipo` para gestionar equipos Pokémon."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    grupo = app_commands.Group(
        name="equipo",
        description="Gestiona tus equipos Pokémon.",
    )

    @grupo.command(name="nuevo", description="Crea un equipo vacío.")
    @app_commands.describe(nombre="Nombre del nuevo equipo.")
    async def nuevo(
        self,
        interaction: discord.Interaction,
        nombre: str,
    ) -> None:
        """Crea un equipo vacío para el usuario."""
        nombre = nombre.strip()
        if not nombre:
            await interaction.response.send_message(
                "El nombre no puede estar vacío.", ephemeral=True
            )
            return
        existente = await equipos.obtener(interaction.user.id, nombre)
        if existente is not None:
            await interaction.response.send_message(
                f"Ya tienes un equipo llamado **{nombre}**.", ephemeral=True
            )
            return
        try:
            await equipos.guardar(interaction.user.id, nombre, [])
        except equipos.LimiteEquiposError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        except Exception:
            logger.exception("Error creando equipo")
            await interaction.response.send_message(
                "No se pudo crear el equipo. Inténtalo de nuevo.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"Equipo **{nombre}** creado. Usa `/equipo agregar` para añadir Pokémon.",
            ephemeral=True,
        )

    @grupo.command(name="agregar", description="Añade un Pokémon a un equipo.")
    @app_commands.describe(
        equipo="Nombre del equipo.",
        pokemon="Pokémon a añadir.",
        item="Item opcional (sin repetir en el equipo).",
    )
    @app_commands.autocomplete(pokemon=_autocompletar_pokemon)
    async def agregar(
        self,
        interaction: discord.Interaction,
        equipo: str,
        pokemon: str,
        item: str | None = None,
    ) -> None:
        """Añade un Pokémon al equipo indicado."""
        equipo = equipo.strip()
        pid = _buscar_pokemon(pokemon)
        if pid is None:
            await interaction.response.send_message(
                f"No conozco al Pokémon **{pokemon}**.", ephemeral=True
            )
            return
        actual = await equipos.obtener(interaction.user.id, equipo)
        if actual is None:
            await interaction.response.send_message(
                f"No tienes un equipo llamado **{equipo}**.", ephemeral=True
            )
            return
        if len(actual.sets) >= _MAX_POKEMON:
            await interaction.response.send_message(
                f"El equipo ya tiene {_MAX_POKEMON} Pokémon.", ephemeral=True
            )
            return
        if _ya_tiene_pokemon(actual.sets, pid):
            await interaction.response.send_message(
                f"**{_nombre_visible_pokemon(pid)}** ya está en el equipo.",
                ephemeral=True,
            )
            return
        item_limpio = item.strip() if isinstance(item, str) else ""
        if item_limpio and _ya_tiene_item(actual.sets, item_limpio):
            await interaction.response.send_message(
                f"El item **{datos.nombre_item(item_limpio)}** ya está en uso en el equipo.",
                ephemeral=True,
            )
            return
        nuevo_set: dict[str, Any] = {
            "pokemon": _nombre_visible_pokemon(pid),
        }
        if item_limpio:
            nuevo_set["item"] = item_limpio
        equipos.aplicar_set_por_defecto(nuevo_set)
        sets = [*actual.sets, nuevo_set]
        try:
            await equipos.guardar(interaction.user.id, equipo, sets)
        except Exception:
            logger.exception("Error guardando equipo")
            await interaction.response.send_message(
                "No se pudo guardar el equipo. Inténtalo de nuevo.", ephemeral=True
            )
            return
        actual.sets = sets
        view = AgregarConfirmView(actual, interaction.user.id, len(sets) - 1)
        await interaction.response.send_message(
            view.texto_confirmacion(), view=view, ephemeral=True
        )

    @grupo.command(name="ver", description="Muestra un equipo con sus sprites.")
    @app_commands.describe(
        nombre="Nombre del equipo (opcional; sin él se listan tus equipos).",
    )
    @app_commands.autocomplete(nombre=_autocompletar_equipo)
    async def ver(
        self,
        interaction: discord.Interaction,
        nombre: str | None = None,
    ) -> None:
        """Lista los equipos del usuario o muestra uno con sus 6 slots."""
        if nombre is None or not nombre.strip():
            await self._listar_equipos(interaction)
            return
        nombre = nombre.strip()
        actual = await equipos.obtener(interaction.user.id, nombre)
        if actual is None:
            await interaction.response.send_message(
                f"No tienes un equipo llamado **{nombre}**.", ephemeral=True
            )
            return
        if not actual.sets:
            await interaction.response.send_message(
                f"El equipo **{actual.nombre}** está vacío. "
                "Usa `/equipo agregar` para añadir Pokémon.",
                ephemeral=True,
            )
            return
        view = EquipoVerView(actual, interaction.user.id)
        await interaction.response.send_message(
            embeds=view.embeds_actuales(), view=view, ephemeral=True
        )

    async def _listar_equipos(
        self, interaction: discord.Interaction
    ) -> None:
        """Lista los equipos del usuario con un menú para elegir uno."""
        lista = await equipos.listar(interaction.user.id)
        if not lista:
            view = EquipoSelectorView([], interaction.user.id)
            await interaction.response.send_message(
                "No tienes equipos guardados. Elige **➕ Crear equipo nuevo** "
                "para crear uno.",
                view=view,
                ephemeral=True,
            )
            return
        lineas = []
        for eq in lista:
            marca = " ⭐" if eq.es_default else ""
            lineas.append(
                f"• **{eq.nombre}**{marca} — {len(eq.sets)}/{_MAX_POKEMON} Pokémon"
            )
        embed = discord.Embed(
            title="Tus equipos",
            description="\n".join(lineas),
            color=0x3B4CCA,
        )
        embed.set_footer(
            text="Elige un equipo en el menú para ver el detalle."
        )
        view = EquipoSelectorView(lista, interaction.user.id)
        await interaction.response.send_message(
            embed=embed, view=view, ephemeral=True
        )

    @grupo.command(name="exportar", description="Exporta un equipo en formato Showdown.")
    @app_commands.describe(equipo="Nombre del equipo.")
    async def exportar(
        self, interaction: discord.Interaction, equipo: str
    ) -> None:
        """Exporta el equipo como paste de Showdown."""
        equipo = equipo.strip()
        actual = await equipos.obtener(interaction.user.id, equipo)
        if actual is None:
            await interaction.response.send_message(
                f"No tienes un equipo llamado **{equipo}**.", ephemeral=True
            )
            return
        if not actual.sets:
            await interaction.response.send_message(
                "El equipo está vacío.", ephemeral=True
            )
            return
        texto = equipos.exportar(actual)
        if len(texto) > 1900:
            texto = texto[:1900] + "\n…"
        await interaction.response.send_message(
            f"```\n{texto}\n```", ephemeral=True
        )

    @grupo.command(name="borrar", description="Borra un equipo.")
    @app_commands.describe(equipo="Nombre del equipo a borrar.")
    async def borrar(self, interaction: discord.Interaction, equipo: str) -> None:
        """Borra el equipo indicado."""
        equipo = equipo.strip()
        borrado = await equipos.borrar(interaction.user.id, equipo)
        if not borrado:
            await interaction.response.send_message(
                f"No tienes un equipo llamado **{equipo}**.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"Equipo **{equipo}** borrado.", ephemeral=True
        )

    @grupo.command(name="compartir", description="Genera un código para compartir un equipo.")
    @app_commands.describe(equipo="Nombre del equipo a compartir.")
    async def compartir(
        self, interaction: discord.Interaction, equipo: str
    ) -> None:
        """Genera un código compartido para el equipo."""
        equipo = equipo.strip()
        try:
            codigo = await equipos.compartir(interaction.user.id, equipo)
        except equipos.EquipoNoEncontrado as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        except Exception:
            logger.exception("Error compartiendo equipo")
            await interaction.response.send_message(
                "No se pudo compartir el equipo. Inténtalo de nuevo.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"Código para **{equipo}**: `{codigo}`\n"
            f"Otros usuarios pueden importarlo con `/equipo importar codigo:{codigo}`.",
            ephemeral=True,
        )

    @grupo.command(name="revocar", description="Revoca un código compartido.")
    @app_commands.describe(codigo="Código a revocar.")
    async def revocar(
        self, interaction: discord.Interaction, codigo: str
    ) -> None:
        """Revoca un código compartido del usuario."""
        codigo = codigo.strip().upper()
        borrado = await equipos.revocar(interaction.user.id, codigo)
        if not borrado:
            await interaction.response.send_message(
                f"No tienes un código compartido `{codigo}`.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"Código `{codigo}` revocado.", ephemeral=True
        )

    @grupo.command(
        name="importar_paste",
        description="Importa un equipo desde una URL de pokepast.es.",
    )
    @app_commands.describe(url="URL del paste (https://pokepast.es/<id>).")
    async def importar_paste(
        self, interaction: discord.Interaction, url: str
    ) -> None:
        """Descarga un paste de pokepast.es y lo guarda como equipo."""
        restante = _paste_cooldown_restante(interaction.user.id)
        if restante > 0:
            await interaction.response.send_message(
                f"Espera {restante} s antes de volver a importar un paste.",
                ephemeral=True,
            )
            return
        _marcar_paste_cooldown(interaction.user.id)
        await interaction.response.defer(ephemeral=True)
        try:
            sets = await equipos.importar_pokepaste(url)
        except ValueError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        except Exception:
            logger.exception("Error descargando paste")
            await interaction.followup.send(
                "No se pudo descargar el paste. Inténtalo de nuevo.",
                ephemeral=True,
            )
            return
        try:
            equipos.validar_sets(sets)
        except equipos.ValidacionError as exc:
            await interaction.followup.send(
                f"El paste no es válido: {exc}", ephemeral=True
            )
            return
        nombre = "Paste importado"
        existente = await equipos.obtener(interaction.user.id, nombre)
        if existente is not None:
            sufijo = 2
            while True:
                candidato = f"{nombre} ({sufijo})"
                if await equipos.obtener(interaction.user.id, candidato) is None:
                    nombre = candidato
                    break
                sufijo += 1
        try:
            await equipos.guardar(interaction.user.id, nombre, sets)
        except equipos.LimiteEquiposError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        except equipos.ValidacionError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        except Exception:
            logger.exception("Error guardando paste")
            await interaction.followup.send(
                "No se pudo guardar el equipo. Inténtalo de nuevo.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            f"Equipo importado como **{nombre}** "
            f"({len(sets)}/{_MAX_POKEMON} Pokémon).",
            ephemeral=True,
        )

    @grupo.command(
        name="exportar_paste",
        description="Exporta un equipo en formato paste de Showdown.",
    )
    @app_commands.describe(equipo="Nombre del equipo.")
    async def exportar_paste(
        self, interaction: discord.Interaction, equipo: str
    ) -> None:
        """Exporta el equipo como paste de Showdown."""
        equipo = equipo.strip()
        actual = await equipos.obtener(interaction.user.id, equipo)
        if actual is None:
            await interaction.response.send_message(
                f"No tienes un equipo llamado **{equipo}**.", ephemeral=True
            )
            return
        if not actual.sets:
            await interaction.response.send_message(
                "El equipo está vacío.", ephemeral=True
            )
            return
        texto = equipos.exportar_pokepaste(actual)
        if len(texto) > 1900:
            texto = texto[:1900] + "\n…"
        await interaction.response.send_message(
            f"```\n{texto}\n```", ephemeral=True
        )

    @grupo.command(name="importar", description="Importa un equipo compartido.")
    @app_commands.describe(codigo="Código del equipo a importar.")
    async def importar(
        self, interaction: discord.Interaction, codigo: str
    ) -> None:
        """Copia un equipo compartido a la cuenta del usuario."""
        codigo = codigo.strip().upper()
        compartido = await equipos.obtener_compartido(codigo)
        if compartido is None:
            await interaction.response.send_message(
                f"El código `{codigo}` no existe o fue revocado.", ephemeral=True
            )
            return
        try:
            equipos.validar_sets(compartido.sets)
        except equipos.ValidacionError as exc:
            await interaction.response.send_message(
                f"El equipo compartido no es válido: {exc}", ephemeral=True
            )
            return
        nombre = compartido.nombre
        existente = await equipos.obtener(interaction.user.id, nombre)
        if existente is not None:
            sufijo = 2
            while True:
                candidato = f"{nombre} ({sufijo})"
                if await equipos.obtener(interaction.user.id, candidato) is None:
                    nombre = candidato
                    break
                sufijo += 1
        try:
            await equipos.guardar(interaction.user.id, nombre, compartido.sets)
        except equipos.LimiteEquiposError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        except equipos.ValidacionError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        except Exception:
            logger.exception("Error importando equipo")
            await interaction.response.send_message(
                "No se pudo importar el equipo. Inténtalo de nuevo.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"Equipo importado como **{nombre}** "
            f"({len(compartido.sets)}/{_MAX_POKEMON} Pokémon).",
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    """Registra el cog y asegura que los datos de Showdown estén cargados."""
    if not datos.pokedex:
        try:
            await datos.cargar_datos()
        except Exception:
            logger.exception("No se pudieron cargar los datos de Showdown")
    await bot.add_cog(Equipo(bot))
