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

import datos
import equipos

logger = logging.getLogger(__name__)


class EquipoVerView(discord.ui.View):
    """Vista del embed de /equipo ver con botón para exportar el equipo."""

    def __init__(self, equipo: equipos.Equipo, author_id: int) -> None:
        super().__init__(timeout=180)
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

_MAX_POKEMON = 6
_MAX_SUGERENCIAS = 25
_PASTE_COOLDOWN_SECONDS = 30
_paste_cooldowns: dict[int, float] = {}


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


def _debilidades_equipo(sets: list[dict[str, Any]]) -> list[tuple[str, int]]:
    """Devuelve [(tipo, nº de Pokémon débiles)] ordenado por frecuencia."""
    conteo: dict[str, int] = {}
    for set_ in sets:
        if not isinstance(set_, dict):
            continue
        nombre = _nombre_pokemon(set_)
        entrada = datos.datos_pokemon(nombre)
        tipos = entrada.get("types") if isinstance(entrada, dict) else None
        if not isinstance(tipos, list):
            continue
        tipos_pk = {str(t).lower() for t in tipos}
        for atacante, defensores in _DEBILIDADES.items():
            if tipos_pk & defensores:
                conteo[atacante] = conteo.get(atacante, 0) + 1
    return sorted(conteo.items(), key=lambda x: (-x[1], x[0]))


def _embed_equipo(equipo: equipos.Equipo) -> discord.Embed:
    """Construye el embed de un equipo con sus 6 slots y debilidades comunes."""
    embed = discord.Embed(
        title=f"Equipo: {equipo.nombre}",
        description=(
            f"{len(equipo.sets)}/{_MAX_POKEMON} Pokémon"
            + (" · ⭐ predeterminado" if equipo.es_default else "")
        ),
        color=0x3B4CCA,
    )
    for set_ in equipo.sets:
        if not isinstance(set_, dict):
            continue
        nombre = _nombre_pokemon(set_)
        pid = _toid(nombre)
        entrada = datos.datos_pokemon(nombre)
        tipos = entrada.get("types") if isinstance(entrada, dict) else None
        tipos_txt = (
            " / ".join(str(t) for t in tipos)
            if isinstance(tipos, list) and tipos
            else "—"
        )
        item = set_.get("item")
        item_txt = (
            datos.nombre_item(item)
            if isinstance(item, str) and item
            else "—"
        )
        hab = set_.get("ability")
        hab_txt = (
            datos.nombre_habilidad(hab)
            if isinstance(hab, str) and hab
            else "—"
        )
        nat = set_.get("nature")
        nat_txt = str(nat) if isinstance(nat, str) and nat else "—"
        movs = set_.get("moves")
        movs_lista = (
            [str(m) for m in movs if isinstance(m, str) and m]
            if isinstance(movs, list)
            else []
        )
        movs_txt = (
            "\n".join(f"• {m}" for m in movs_lista) if movs_lista else "—"
        )
        valor = (
            f"**Tipos:** {tipos_txt}\n"
            f"**Item:** {item_txt}\n"
            f"**Habilidad:** {hab_txt}\n"
            f"**Naturaleza:** {nat_txt}\n"
            f"**Movimientos:**\n{movs_txt}"
        )
        embed.add_field(
            name=f"{nombre}",
            value=valor[:1024],
            inline=False,
        )
        embed.set_thumbnail(url=datos.sprite_url(pid))
    debilidades = _debilidades_equipo(equipo.sets)
    if debilidades:
        deb_txt = " · ".join(f"{tipo} ({n})" for tipo, n in debilidades[:8])
        embed.add_field(
            name="Debilidades comunes",
            value=deb_txt,
            inline=False,
        )
    return embed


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
        await interaction.response.send_message(
            f"**{_nombre_visible_pokemon(pid)}** añadido a **{equipo}** "
            f"({len(sets)}/{_MAX_POKEMON}).",
            ephemeral=True,
        )

    @grupo.command(name="ver", description="Muestra un equipo con sus sprites.")
    @app_commands.describe(
        nombre="Nombre del equipo (opcional; sin él se listan tus equipos).",
        publico="Si es True, la respuesta será visible para todos.",
    )
    @app_commands.autocomplete(nombre=_autocompletar_equipo)
    async def ver(
        self,
        interaction: discord.Interaction,
        nombre: str | None = None,
        publico: bool = False,
    ) -> None:
        """Lista los equipos del usuario o muestra uno con sus 6 slots."""
        if nombre is None or not nombre.strip():
            await self._listar_equipos(interaction, publico)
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
        embed = _embed_equipo(actual)
        view = EquipoVerView(actual, interaction.user.id)
        await interaction.response.send_message(
            embed=embed, view=view, ephemeral=not publico
        )

    async def _listar_equipos(
        self, interaction: discord.Interaction, publico: bool
    ) -> None:
        """Lista los equipos del usuario con la cantidad de Pokémon."""
        lista = await equipos.listar(interaction.user.id)
        if not lista:
            await interaction.response.send_message(
                "No tienes equipos guardados. Crea uno con `/equipo nuevo`.",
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
            text="Usa /equipo ver nombre:<equipo> para ver el detalle."
        )
        await interaction.response.send_message(
            embed=embed, ephemeral=not publico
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
