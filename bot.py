"""A short Telegram flow: one source photo, then any number of box replacements."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from pathlib import Path

from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.error import TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

from access import InviteAccess
from images_api import ImageEditError, ImageEditor
from planner import VisionPlanner
from state import Job, State
from workflow import MAX_FILE_BYTES, MAX_NOTE_LENGTH, Image, build_prompt


logger = logging.getLogger(__name__)


def buttons(*items: tuple[str, str]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=action)] for action, label in items])


class PhotoBot:
    def __init__(self, editor: ImageEditor, planner: VisionPlanner, state: State, allowed_users: set[int],
                 parallel_edits: int, invites: InviteAccess | None = None) -> None:
        self.editor = editor
        self.planner = planner
        self.state = state
        self.invites = invites
        self.allowed_users = allowed_users | (invites.users() if invites else set())
        self.slots = asyncio.Semaphore(parallel_edits)
        self.planning_slots = asyncio.Semaphore(parallel_edits)

    async def permitted(self, update: Update) -> bool:
        chat, user = update.effective_chat, update.effective_user
        if chat is None or chat.type != "private" or user is None:
            if update.callback_query:
                await update.callback_query.answer()
            return False
        if user.id in self.allowed_users:
            return True
        if update.callback_query:
            await update.callback_query.answer("Сначала открой доступ.", show_alert=True)
        elif self.invites:
            await update.effective_message.reply_text("Отправь команду доступа, которую тебе дали.")
        else:
            await update.effective_message.reply_text(f"Передай администратору свой Telegram ID: {user.id}.")
        return False

    async def redeem_invite(self, update: Update, context) -> None:
        user = update.effective_user
        if self.invites and user and user.id not in self.allowed_users:
            self.invites.grant(user.id)
            self.allowed_users.add(user.id)
        await self.start(update, context)

    async def start(self, update: Update, context) -> None:
        if not await self.permitted(update):
            return
        chat_id = update.effective_chat.id
        session = self.state.session(chat_id)
        if not session.source_path:
            self.state.update_session(chat_id, awaiting="source")
            await update.effective_message.reply_text("Пришли исходное фото. Для лучшего качества отправь его файлом.")
            return
        self.state.update_session(chat_id, awaiting="donor", fix_job_id=None)
        await self.show_source(context.bot, chat_id)
        for job in self.state.ready_jobs(chat_id):
            await self.deliver(context.bot, job)

    async def cancel(self, update: Update, context) -> None:
        if not await self.permitted(update):
            return
        chat_id = update.effective_chat.id
        session = self.state.session(chat_id)
        self.state.update_session(chat_id, awaiting="donor" if session.source_path else "source",
                                  next_note="", fix_job_id=None)
        await update.effective_message.reply_text("Хорошо. Пришли фото новой коробки." if session.source_path
                                                  else "Пришли исходное фото.")

    async def new_source(self, update: Update, context) -> None:
        if not await self.permitted(update):
            return
        self.state.update_session(update.effective_chat.id, awaiting="source", next_note="", fix_job_id=None)
        await update.effective_message.reply_text("Пришли новый исходник.")

    async def show_source(self, bot, chat_id: int) -> None:
        session = self.state.session(chat_id)
        text = "Исходник сохранён. Присылай фото новых коробок."
        if session.rules:
            text += "\n\nПожелание для серии: " + session.rules[:180]
        await bot.send_message(chat_id, text, reply_markup=buttons(
            ("new", "Новый исходник"), ("rules", "Пожелание для серии")))

    async def on_button(self, update: Update, context) -> None:
        if not await self.permitted(update):
            return
        query = update.callback_query
        action = query.data or ""
        chat_id = update.effective_chat.id
        await query.answer()

        if action == "new":
            self.state.update_session(chat_id, awaiting="source", next_note="", fix_job_id=None)
            await query.message.reply_text("Пришли новый исходник.")
        elif action == "rules":
            self.state.update_session(chat_id, awaiting="rules", fix_job_id=None)
            session = self.state.session(chat_id)
            markup = buttons(("clear_rules", "Убрать пожелание")) if session.rules else None
            await query.message.reply_text("Напиши пожелание для всех следующих фото.", reply_markup=markup)
        elif action == "clear_rules":
            self.state.update_session(chat_id, rules="", awaiting="donor")
            await query.message.reply_text("Пожелание убрано. Присылай фото коробок.")
        elif action.startswith("fix:"):
            job = self.state.job(action[4:])
            if not job or job.chat_id != chat_id or not job.result_path:
                await query.message.reply_text("Результат недоступен.")
                return
            self.state.update_session(chat_id, awaiting="fix", fix_job_id=job.id)
            await query.message.reply_text("Что исправить? Напиши одним сообщением.")
        elif action.startswith("base:"):
            job = self.state.job(action[5:])
            if not job or job.chat_id != chat_id or not job.result_path:
                await query.message.reply_text("Результат недоступен.")
                return
            self.state.update_session(chat_id, source_path=job.result_path, rules="", next_note="",
                                      awaiting="donor", fix_job_id=None)
            await query.message.reply_text("Теперь это исходник. Присылай фото новых коробок.")
        elif action.startswith("pick:"):
            _, job_id, raw_index = action.split(":", 2)
            job = self.state.job(job_id)
            if not job or job.chat_id != chat_id or job.status != "needs_choice":
                await query.message.reply_text("Этот выбор уже не нужен.")
                return
            data = json.loads(job.choices_json)
            index = int(raw_index)
            if index < 0 or index >= len(data["choices"]):
                return
            selection = data["choices"][index]
            note = "\n".join(part for part in
                             (job.note, f"Уточнение пользователя: {data['question']} — {selection}.") if part)
            self.state.update_job(job.id, note=note, status="queued", inspected=1)
            try:
                await query.message.edit_reply_markup(reply_markup=None)
            except TelegramError:
                pass
            context.application.create_task(self.process(context.bot, job.id), update=update)

    async def on_input(self, update: Update, context) -> None:
        if not await self.permitted(update):
            return
        message = update.effective_message
        chat_id = update.effective_chat.id
        if len((message.caption or message.text or "").strip()) > MAX_NOTE_LENGTH:
            await message.reply_text("Сократи пожелание до 1000 символов.")
            return
        session = self.state.session(chat_id)
        reply = message.reply_to_message
        if reply:
            result = self.state.by_result(chat_id, reply.message_id)
            if result:
                await self.correct(update, context, result)
                return
            donor = self.state.by_donor(chat_id, reply.message_id)
            if donor:
                await self.amend_donor(update, context, donor)
                return

        if session.awaiting == "source" or not session.source_path:
            image = await self.get_image(message)
            if not image:
                await message.reply_text("Пришли исходное фото.")
                return
            source_path = self.state.save_image(image)
            self.state.update_session(chat_id, source_path=source_path, rules=self.text(message), next_note="",
                                      awaiting="donor", fix_job_id=None)
            await self.show_source(context.bot, chat_id)
            return

        if session.awaiting == "rules":
            text = self.text(message)
            if not text:
                await message.reply_text("Напиши пожелание текстом.")
                return
            self.state.update_session(chat_id, rules=text, awaiting="donor")
            await message.reply_text("Готово. Это пожелание действует для следующих фото.")
            return

        if session.awaiting == "fix":
            job = self.state.job(session.fix_job_id or "")
            if not job or not job.result_path:
                self.state.update_session(chat_id, awaiting="donor", fix_job_id=None)
                await message.reply_text("Пришли фото новой коробки.")
                return
            await self.correct(update, context, job)
            return

        if message.photo or message.document:
            image = await self.get_image(message)
            if not image:
                return
            note = "\n".join(part for part in (session.next_note, self.text(message)) if part)
            donor_path = self.state.save_image(image)
            job = self.state.create_job(chat_id, session.source_path, donor_path, session.rules, note,
                                        message.message_id)
            self.state.update_session(chat_id, next_note="")
            context.application.create_task(self.process(context.bot, job.id), update=update)
            return

        text = self.text(message)
        if text:
            self.state.update_session(chat_id, next_note=text)
            await message.reply_text("Хорошо. Теперь пришли фото новой коробки.")
        else:
            await message.reply_text("Пришли фото новой коробки.")

    @staticmethod
    def text(message) -> str:
        value = (message.caption or message.text or "").strip()
        if len(value) > MAX_NOTE_LENGTH:
            raise ValueError("Сократи пожелание до 1000 символов.")
        return value

    @staticmethod
    async def get_image(message) -> Image | None:
        attachment = message.document or (message.photo[-1] if message.photo else None)
        if not attachment:
            return None
        if attachment.file_size and attachment.file_size > MAX_FILE_BYTES:
            await message.reply_text("Фото больше 20 МБ. Пришли файл поменьше.")
            return None
        try:
            remote = await attachment.get_file()
            content = bytes(await remote.download_as_bytearray())
            if len(content) > MAX_FILE_BYTES:
                await message.reply_text("Фото больше 20 МБ. Пришли файл поменьше.")
                return None
            name = message.document.file_name if message.document else "фото.jpg"
            return Image.from_bytes(content, (name or "фото.jpg")[:120])
        except ValueError as error:
            await message.reply_text(str(error))
        except TelegramError:
            await message.reply_text("Не удалось получить фото. Пришли его ещё раз.")
        return None

    async def amend_donor(self, update: Update, context, job: Job) -> None:
        message = update.effective_message
        if job.status != "queued":
            await message.reply_text("Это фото уже обрабатывается. Ответь на готовый результат, чтобы исправить его.")
            return
        text = self.text(message)
        image = await self.get_image(message) if message.photo or message.document else None
        if not text and not image:
            await message.reply_text("Напиши, что изменить, или пришли образец с подписью.")
            return
        if image and not text:
            await message.reply_text("Подпиши, для чего нужен дополнительный образец.")
            return
        fields = {"note": "\n".join(part for part in (job.note, text) if part)}
        if image:
            fields["extra_path"] = self.state.save_image(image)
        self.state.update_job(job.id, **fields)
        await message.reply_text("Учту это в обработке.")

    async def correct(self, update: Update, context, parent: Job) -> None:
        message = update.effective_message
        text = self.text(message)
        if not text:
            await message.reply_text("Напиши, что исправить. Дополнительное фото можно отправить с подписью.")
            return
        image = await self.get_image(message) if message.photo or message.document else None
        extra_path = self.state.save_image(image) if image else None
        job = self.state.create_job(parent.chat_id, parent.source_path, parent.donor_path,
                                    parent.rules, parent.note, message.message_id,
                                    correction="\n".join(part for part in (parent.correction, text) if part),
                                    previous_path=parent.result_path, extra_path=extra_path)
        self.state.update_session(parent.chat_id, awaiting="donor", fix_job_id=None)
        context.application.create_task(self.process(context.bot, job.id), update=update)

    async def process(self, bot, job_id: str) -> None:
        status_message = None
        try:
            job = self.state.job(job_id)
            if not job or job.status != "queued":
                return
            if not job.previous_path and not job.inspected:
                async with self.planning_slots:
                    check = await self.planner.choice(self.state.load_image(job.source_path),
                                                      self.state.load_image(job.donor_path),
                                                      "\n".join(part for part in (job.rules, job.note) if part))
                if check:
                    question, choices = check
                    self.state.update_job(job.id, status="needs_choice", inspected=1,
                                          choices_json=json.dumps({"question": question, "choices": choices}))
                    await bot.send_message(job.chat_id, question, reply_to_message_id=job.donor_message_id,
                                           reply_markup=buttons(*[(f"pick:{job.id}:{index}", label)
                                                                  for index, label in enumerate(choices)]))
                    return
                job = self.state.update_job(job.id, inspected=1)
            try:
                status_message = await bot.send_message(job.chat_id, "Обрабатываю…")
            except TelegramError:
                logger.warning("Could not send job status: %s", job.id)
            async with self.slots:
                job = self.state.update_job(job_id, status="running")
                prompt = build_prompt(job.rules, job.note, job.correction, bool(job.extra_path))
                if job.previous_path:
                    paths = [job.previous_path, job.source_path, job.donor_path]
                else:
                    paths = [job.source_path, job.donor_path]
                if job.extra_path:
                    paths.append(job.extra_path)
                result = await self.editor.edit([self.state.load_image(path) for path in paths], prompt)
                result_path = self.state.save_image(Image.from_bytes(result, "result.png"))
                job = self.state.update_job(job_id, result_path=result_path, status="ready")
            await self.deliver(bot, job)
        except ImageEditError as error:
            self.state.update_job(job_id, status="failed")
            await bot.send_message(job.chat_id, str(error))
        except (OSError, ValueError):
            logger.exception("Could not prepare job %s", job_id)
            self.state.update_job(job_id, status="failed")
            await bot.send_message(job.chat_id, "Не удалось обработать фото. Отправь его ещё раз.")
        except TelegramError:
            logger.exception("Could not deliver job %s", job_id)
        finally:
            if status_message:
                try:
                    await bot.delete_message(status_message.chat_id, status_message.message_id)
                except TelegramError:
                    pass

    async def deliver(self, bot, job: Job) -> None:
        if not job.result_path or job.result_message_id:
            return
        try:
            with open(job.result_path, "rb") as file:
                result = await bot.send_document(
                    job.chat_id, InputFile(file, filename="result.png"), caption="Готово",
                    reply_to_message_id=job.donor_message_id,
                    reply_markup=buttons((f"fix:{job.id}", "Исправить"),
                                         (f"base:{job.id}", "Сделать исходником")),
                )
        except TelegramError:
            logger.exception("Result is ready but Telegram could not send it: %s", job.id)
            return
        self.state.update_job(job.id, result_message_id=result.message_id, status="done")


async def on_error(update: object, context) -> None:
    logger.error("Bot update failed: %s", type(context.error).__name__, exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text("Что-то не получилось. Попробуй ещё раз.")
        except TelegramError:
            pass


def main() -> None:
    load_dotenv(Path(__file__).resolve().with_name(".env"))
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Укажи TELEGRAM_BOT_TOKEN в настройках.")
    try:
        allowed_users = {int(value) for value in os.getenv("TELEGRAM_ALLOWED_USER_IDS", "").replace(",", " ").split()}
        parallel_edits = int(os.getenv("MAX_PARALLEL_EDITS", "2"))
        if parallel_edits < 1:
            raise ValueError
    except ValueError:
        raise SystemExit("Проверь TELEGRAM_ALLOWED_USER_IDS и MAX_PARALLEL_EDITS.")
    quality = os.getenv("OPENAI_IMAGE_QUALITY", "medium")
    if quality not in {"low", "medium", "high", "xhigh", "max", "auto"}:
        raise SystemExit("Проверь OPENAI_IMAGE_QUALITY.")
    editor = ImageEditor(os.getenv("OPENAI_API_KEY", "").strip(),
                         os.getenv("OPENAI_IMAGE_MODEL", "gpt-image-2.5-flare").strip(), quality)
    planner_key = os.getenv("OPENAI_API_KEY", "").strip() if os.getenv("OPENAI_PLANNER_ENABLED", "1") == "1" else ""
    planner = VisionPlanner(planner_key, os.getenv("OPENAI_PLANNER_MODEL", "gpt-6-luna").strip())
    invite_code = os.getenv("TELEGRAM_INVITE_CODE", "").strip().removeprefix("/").lower()
    if invite_code and (not re.fullmatch(r"[a-z0-9_]{1,32}", invite_code)
                        or invite_code in {"start", "cancel"}):
        raise SystemExit("TELEGRAM_INVITE_CODE должен быть отдельной командой.")
    access_path = os.getenv("TELEGRAM_ACCESS_DB", "").strip()
    invites = InviteAccess(Path(access_path or ".state/access.sqlite3")) if invite_code else None
    state = State(Path(os.getenv("PHOTO_BOT_STATE_DIR", ".state")))
    photo_bot = PhotoBot(editor, planner, state, allowed_users, parallel_edits, invites)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    async def setup(application: Application) -> None:
        await application.bot.set_my_commands([
            BotCommand("start", "Открыть бота"),
            BotCommand("source", "Новый исходник"),
            BotCommand("cancel", "Отменить ввод"),
        ])
        for job in state.interrupted_jobs():
            await application.bot.send_message(job.chat_id, "Обработка прервалась. Проверь результат и расход перед повтором.")
        for job in state.queued_jobs():
            application.create_task(photo_bot.process(application.bot, job.id))

    application = Application.builder().token(token).post_init(setup).build()
    application.add_handler(CommandHandler("start", photo_bot.start))
    application.add_handler(CommandHandler("source", photo_bot.new_source))
    application.add_handler(CommandHandler("cancel", photo_bot.cancel))
    if invite_code:
        application.add_handler(CommandHandler(invite_code, photo_bot.redeem_invite,
                                               filters=filters.ChatType.PRIVATE))
    application.add_handler(CallbackQueryHandler(photo_bot.on_button))
    application.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, photo_bot.on_input))
    application.add_error_handler(on_error)
    application.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
