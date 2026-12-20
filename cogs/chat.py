
#cogs/chats.py
from config import settings

#cogs/chat.py
```python
<<<<<<< SEARCH
        memory = _get_memory(interaction.channel_id, interaction.user.id)
        web_context = ""
        if buscar or needs_web_search(texto):
            try:
                web_context = await search_context(texto)
            except Exception:
                logger.exception(
                    "Búsqueda web falló (/preguntar) usuario=%s consulta=%r",
                    interaction.user.id,
                    texto,
                )
            if not web_context:
                logger.info(
                    "Búsqueda web sin resultados (/preguntar) usuario=%s consulta=%r",
                    interaction.user.id,
                    texto,
                )
        chart_prompt = settings.chat_charts_enabled and (
            grafica or needs_chart(texto)
        )
        messages = _build_messages(memory, text, web_context, chart_prompt)
        try:
            async with message.channel.typing():
                result = await self._ask(messages)
                # Si el modelo no supo responder y no se buscó aún, buscar y reintentar.
                if (
                    not web_context
                    and _looks_like_no_answer(result.text)
                ):
                    logger.info(
                        "Respuesta sin datos (mención) usuario=%s; se intenta búsqueda web",
                        message.author.id,
                    )
                    try:
                        web_context = await search_context(text)
                    except Exception:
                        logger.exception(
                            "Búsqueda web de respaldo falló (mención) usuario=%s",
                            message.author.id,
                        )
                    if web_context:
                        messages = _build_messages(
                            memory, text, web_context, chart_prompt
                        )
                        result = await self._ask(messages)
                    else:
                        # Sin resultados: mostrar fallback con lo que haya.
                        items = await search_results(text)
                        if items:
                            fallback = _format_search_fallback(items)
                            await message.reply(
                                fallback,
                                mention_author=False,
                                allowed_mentions=discord.AllowedMentions.none(),
                            )
                            return
        except AIError as exc:
            logger.warning(
                "Chat no disponible (mención) usuario=%s canal=%s: %s",
                message.author.id,
                message.channel.id,
                exc,
            )
            await message.reply(
                _CHAT_FAILED_MESSAGE,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        except Exception as exc:
            ref = new_error_ref()
            logger.exception(
                "Error inesperado en chatbot (ref=%s) usuario=%s canal=%s",
                ref,
                message.author.id,
                message.channel.id,
            )
            await report_error(f"chat ref={ref}", exc)
            await message.reply(
                _CHAT_FAILED_MESSAGE,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        logger.info(
            "Chat respondió (mención) usuario=%s canal=%s proveedor=%s modelo=%s",
            message.author.id,
            message.channel.id,
            result.provider,
            result.model,
        )
        logger.info(
            "Uso (mención) proveedor=%s modelo=%s tokens_in=%d tokens_out=%d costo~$%s",
            result.provider,
            result.model,
            result.prompt_tokens,
            result.completion_tokens,
            f"{result.cost_usd:.6f}" if result.cost_usd is not None else "n/d",
        )

        memory.turns.append(_Turn(role="user", content=text))
        memory.turns.append(_Turn(role="assistant", content=result.text))
        memory.last_used = time.monotonic()

        answer = (result.text or "").strip() or _EMPTY_ANSWER_MESSAGE
        chart_path = None
        if settings.chat_charts_enabled:
            answer, spec = extract_chart_spec(answer)
            if spec is not None:
                chart_path = await render_chart(spec)
        chunks = _split_message(answer)
        if not chunks:
            chunks = [_EMPTY_ANSWER_MESSAGE]
        footer = _cost_footer(result)
        if footer:
            chunks[-1] = chunks[-1] + footer
        try:
            for i, chunk in enumerate(chunks):
                file = None
                if chart_path is not None and i == len(chunks) - 1:
                    file = discord.File(str(chart_path), filename="grafica.png")
                await message.reply(
                    chunk,
                    file=file,
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        finally:
            if chart_path is not None:
                try:
                    chart_path.unlink(missing_ok=True)
                except OSError:
                    pass

    # --- Comando /preguntar ----------------------------------------------

    @app_commands.command(
        name="preguntar", description="Hazle una pregunta al chatbot"
    )
    @app_commands.describe(
        texto="Tu pregunta",
        buscar="Buscar en la web antes de responder (opcional)",
        grafica="Permitir que el bot genere una gráfica (opcional)",
    )
    async def preguntar(
        self,
        interaction: discord.Interaction,
        texto: str,
        buscar: bool = False,
        grafica: bool = False,
    ) -> None:
        if not _guild_allowed(interaction.guild):
            await interaction.response.send_message(
                "Este bot solo funciona en servidores autorizados.",
                ephemeral=True,
            )
            return
        if interaction.channel_id is None or not _channel_allowed(
            interaction.channel_id
        ):
            await interaction.response.send_message(
                "El chatbot no está habilitado en este canal.", ephemeral=True
            )
            return
        if not store.enabled:
            await interaction.response.send_message(
                "El chatbot está desactivado.", ephemeral=True
            )
            return
        texto = texto.strip()
        if not texto:
            await interaction.response.send_message(
                "Escribe una pregunta.", ephemeral=True
            )
            return
        if len(texto) > settings.chat_max_input_chars:
            await interaction.response.send_message(
                f"Tu pregunta supera el máximo de "
                f"{settings.chat_max_input_chars} caracteres.",
                ephemeral=True,
            )
            return

        remaining = self._cooldown_remaining(interaction.user.id)
        if remaining > 0:
            await interaction.response.send_message(
                f"Espera {remaining} s antes de volver a preguntar.",
                ephemeral=True,
            )
            return
        if not _check_daily():
            await interaction.response.send_message(
                "Se alcanzó el límite diario de consultas. Intenta mañana.",
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        _last_ask[interaction.user.id] = time.monotonic()
        _bump_daily()
        _prune_memories()

        logger.info(
            "Pregunta (/preguntar) usuario=%s canal=%s: %s",
            interaction.user.id,
            interaction.channel_id,
            texto,
        )

        memory = _get_memory(interaction.channel_id, interaction.user.id)
        web_context = ""
        if buscar or needs_web_search(texto):
            try:
                web_context = await search_context(texto)
            except Exception:
                logger.exception(
                    "Búsqueda web falló (/preguntar) usuario=%s consulta=%r",
                    interaction.user.id,
                    texto,
                )
            if not web_context:
                logger.info(
                    "Búsqueda web sin resultados (/preguntar) usuario=%s consulta=%r",
                    interaction.user.id,
                    texto,
                )
        chart_prompt = settings.chat_charts_enabled and (
            grafica or needs_chart(texto)
        )
        messages = _build_messages(memory, texto, web_context, chart_prompt)
        try:
            result = await self._ask(messages)
            # Si el modelo no supo responder y no se buscó aún, buscar y reintentar.
            if not web_context and _looks_like_no_answer(result.text):
                logger.info(
                    "Respuesta sin datos (/preguntar) usuario=%s; se intenta búsqueda web",
                    interaction.user.id,
                )
                try:
                    web_context = await search_context(texto)
                except Exception:
                    logger.exception(
                        "Búsqueda web de respaldo falló (/preguntar) usuario=%s",
                        interaction.user.id,
                    )
                if web_context:
                    messages = _build_messages(
                        memory, texto, web_context, chart_prompt
                    )
                    result = await self._ask(messages)
                else:
                    items = await search_results(texto)
                    if items:
                        fallback = _format_search_fallback(items)
                        await interaction.followup.send(
                            fallback,
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
                        return
        except AIError as exc:
            logger.warning(
                "Chat no disponible (/preguntar) usuario=%s canal=%s: %s",
                interaction.user.id,
                interaction.channel_id,
                exc,
            )
            await interaction.followup.send(
                _CHAT_FAILED_MESSAGE, ephemeral=True
            )
            return
        except Exception as exc:
            ref = new_error_ref()
            logger.exception(
                "Error inesperado en /preguntar (ref=%s) usuario=%s canal=%s",
                ref,
                interaction.user.id,
                interaction.channel_id,
            )
            await report_error(f"chat ref={ref}", exc)
            await interaction.followup.send(
                _CHAT_FAILED_MESSAGE, ephemeral=True
            )
            return

        logger.info(
            "Chat respondió (/preguntar) usuario=%s canal=%s proveedor=%s modelo=%s",
            interaction.user.id,
            interaction.channel_id,
            result.provider,
            result.model,
        )
        logger.info(
            "Uso (/preguntar) proveedor=%s modelo=%s tokens_in=%d tokens_out=%d costo~$%s",
            result.provider,
            result.model,
            result.prompt_tokens,
            result.completion_tokens,
            f"{result.cost_usd:.6f}" if result.cost_usd is not None else "n/d",
        )

        memory.turns.append(_Turn(role="user", content=texto))
        memory.turns.append(_Turn(role="assistant", content=result.text))
        memory.last_used = time.monotonic()

        answer = (result.text or "").strip() or _EMPTY_ANSWER_MESSAGE
        chart_path = None
        if settings.chat_charts_enabled:
            answer, spec = extract_chart_spec(answer)
            if spec is not None:
                chart_path = await render_chart(spec)
        chunks = _split_message(answer)
        if not chunks:
            chunks = [_EMPTY_ANSWER_MESSAGE]
        footer = _cost_footer(result)
        if footer:
            chunks[-1] = chunks[-1] + footer
        try:
            for i, chunk in enumerate(chunks):
                file = None
                if chart_path is not None and i == len(chunks) - 1:
                    file = discord.File(str(chart_path), filename="grafica.png")
                await interaction.followup.send(
                    chunk,
                    file=file,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        finally:
            if chart_path is not None:
                try:
                    chart_path.unlink(missing_ok=True)
                except OSError:
                    pass

    async def _ask(self, messages: list[dict[str, str]]):
        if self.session is None:
            raise AIError("Sesión no inicializada")
        return await asyncio.wait_for(
            self.chain.ask(messages, self.session),
            timeout=settings.ai_timeout_seconds * 2 + 5,
        )

    @staticmethod
    def _cooldown_remaining(user_id: int) -> int:
        cooldown = settings.chat_cooldown_seconds
        if cooldown <= 0:
            return 0
        last = _last_ask.get(user_id, 0.0)
        elapsed = time.monotonic() - last
        if elapsed >= cooldown:
            return 0
        return int(cooldown - elapsed) + 1

    # --- Grupo /chat ------------------------------------------------------

    chat_group = app_commands.Group(
        name="chat", description="Gestiona el chatbot"
    )

    @chat_group.command(name="activar", description="Activa el chatbot")
    async def activar(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "Solo administradores pueden usar este comando.",
                ephemeral=True,
            )
            return
        await store.set_enabled(True)
        await interaction.response.send_message(
            "Chatbot **activado**.", ephemeral=True
        )

    @chat_group.command(name="desactivar", description="Desactiva el chatbot")
    async def desactivar(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "Solo administradores pueden usar este comando.",
                ephemeral=True,
            )
            return
        await store.set_enabled(False)
        await interaction.response.send_message(
            "Chatbot **desactivado**.", ephemeral=True
        )

    @chat_group.command(
        name="costo", description="Costo estimado de hoy (solo admins)"
    )
    async def costo(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "Solo administradores pueden usar este comando.",
                ephemeral=True,
            )
            return
        usage = daily_usage()
        if not usage:
            await interaction.response.send_message(
                "Sin uso registrado hoy.", ephemeral=True
            )
            return
        lines = [f"**Uso de hoy ({_today()})**"]
        total_cost = 0.0
        for provider, data in sorted(usage.items()):
            cost = data.get("cost_usd", 0.0)
            total_cost += cost
            lines.append(
                f"• **{provider}**: {int(data['calls'])} llamadas · "
                f"{int(data['prompt_tokens'])} in / "
                f"{int(data['completion_tokens'])} out · ~${cost:.6f}"
            )
        lines.append(f"\n**Total estimado: ~${total_cost:.6f}**")
        await interaction.response.send_message(
            "\n".join(lines), ephemeral=True
        )

    @chat_group.command(name="estado", description="Estado del chatbot")
    async def estado(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "Solo administradores pueden usar este comando.",
                ephemeral=True,
            )
            return
        status = self.chain.status()
        estado_global = "activado" if store.enabled else "desactivado"
        last = (
            f"{status['last_provider']}:{status['last_model']}"
            if status["last_provider"]
            else "ninguno todavía"
        )
        paused = ", ".join(status["paused"]) or "ninguno"
        disabled = ", ".join(status["disabled"]) or "ninguno"
        await interaction.response.send_message(
            f"Interruptor global: **{estado_global}**\n"
            f"Último proveedor que respondió: **{last}**\n"
            f"En pausa: {paused}\n"
            f"Desactivados: {disabled}",
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Chat(bot))
