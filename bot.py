import asyncio
import logging
import os
import re
from pathlib import Path
from secrets import token_hex

from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.error import TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

from access import InviteAccess
from images_api import ImageEditError, ImageEditor
from workflow import FIELD_DEFAULTS, FIELD_LABELS, FIELD_QUESTIONS, MAX_FILE_BYTES, MODES, Draft, Image


logger = logging.getLogger(__name__)
BUSY_TEXT = "Правка уже в работе. Я пришлю файл в этот чат."


class PhotoBot:
    def __init__(
        self, editor: ImageEditor, allowed_users: set[int], parallel_edits: int, invites: InviteAccess | None = None
    ) -> None:
        self.editor = editor
        self.invites = invites
        self.allowed_users = allowed_users | (invites.users() if invites else set())
        self.slots = asyncio.Semaphore(parallel_edits)
        self.drafts: dict[int, Draft] = {}

    @staticmethod
    def keyboard(revision: str, *buttons: tuple[str, str]) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton(label, callback_data=f"{revision}:{action}")] for action, label in buttons]
        )

    @staticmethod
    async def retire(bot, chat_id: int, message_id: int) -> None:
        try:
            await bot.edit_message_reply_markup(chat_id, message_id, reply_markup=None)
        except TelegramError:
            logger.debug("Could not remove previous keyboard")

    async def show(self, bot, chat_id: int, draft: Draft, notice: str = "") -> None:
        step = draft.step
        if step == "menu":
            text = "Что нужно заменить на фото?"
            buttons = [(f"mode:{key}", mode.title) for key, mode in MODES.items()]
        elif step == "source":
            text = f"{MODES[draft.mode].title}\n\nПришли исходное фото. Для полного качества отправь его как файл."
            buttons = [("back", "К выбору сценария")]
            if draft.source:
                buttons.insert(0, ("keep", "Оставить исходное фото"))
        elif step == "reference":
            text = "Пришли изображение новой коробки. Для чётких надписей лучше отправить PNG как файл."
            buttons = []
            if draft.reference:
                buttons.append(("keep", "Оставить текущую коробку"))
            buttons.append(("back", "Назад"))
        elif step in FIELD_QUESTIONS:
            text = FIELD_QUESTIONS[step]
            buttons = []
            if draft.values.get(step) and draft.values[step] != FIELD_DEFAULTS.get(step, ("", None))[1]:
                buttons.append(("keep", f"Оставить «{draft.values[step][:30]}»"))
            if step == "adapter" and draft.values.get("phone_model"):
                buttons.append(("use_phone", "Подобрать для указанного телефона"))
            if step in FIELD_DEFAULTS:
                buttons.append(("default", FIELD_DEFAULTS[step][0]))
            buttons.append(("back", "Назад"))
        elif step == "review":
            details = [
                MODES[draft.mode].title,
                f"Исходник · {draft.source.name}",
                f"Коробка · {draft.reference.name}",
            ]
            for key in MODES[draft.mode].fields:
                value = draft.values[key] or "оставить без изменений"
                if key == "adapter" and draft.adapter_from_phone:
                    value = f"подобрать для {draft.values['phone_model']}"
                details.append(f"{FIELD_LABELS[key]} · {value}")
            text = "Проверь перед запуском\n\n" + "\n".join(details)
            buttons = [("run", "Обработать фото"), ("back", "Назад"), ("new", "Начать заново")]
        elif step == "delivery":
            text = "Правка готова, но Telegram не принял файл. Можно отправить его ещё раз."
            buttons = [("send", "Отправить файл снова")]
        else:
            text = "Задание принято. Жду свободного места для обработки."
            buttons = []

        revision = token_hex(4)
        markup = self.keyboard(revision, *buttons) if buttons else None
        message = await bot.send_message(
            chat_id, f"{notice}\n\n{text}" if notice else text, reply_markup=markup
        )
        previous_message = draft.message_id
        draft.message_id, draft.revision = message.message_id, revision
        if previous_message:
            await self.retire(bot, chat_id, previous_message)

    async def permitted(self, update: Update) -> bool:
        chat, user = update.effective_chat, update.effective_user
        if chat is None or chat.type != "private" or user is None:
            if update.callback_query:
                await update.callback_query.answer()
            return False
        if user.id in self.allowed_users:
            return True
        if update.callback_query:
            await update.callback_query.answer("Доступ к боту закрыт.", show_alert=True)
        elif self.invites:
            await update.effective_message.reply_text("Отправь команду доступа, которую тебе дали, чтобы открыть меню.")
        else:
            await update.effective_message.reply_text(
                f"Доступ к боту закрыт. Передай администратору свой Telegram ID: {user.id}."
            )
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
        old = self.drafts.get(chat_id)
        if old and old.step == "processing":
            await update.effective_message.reply_text(BUSY_TEXT)
            return
        if old and old.step == "delivery":
            await self.show(context.bot, chat_id, old)
            return
        draft = Draft(message_id=old.message_id if old else None)
        await self.show(context.bot, chat_id, draft)
        self.drafts[chat_id] = draft

    async def on_button(self, update: Update, context) -> None:
        if not await self.permitted(update):
            return
        query = update.callback_query
        chat_id = update.effective_chat.id
        draft = self.drafts.get(chat_id)
        revision, _, action = (query.data or "").partition(":")
        if not draft or revision != draft.revision or query.message.message_id != draft.message_id:
            await query.answer("Эта кнопка устарела. Используй последнее меню или /start.")
            return

        await query.answer()
        if action.startswith("mode:") and draft.step == "menu":
            mode = action.split(":", 1)[1]
            if mode not in MODES:
                return
            draft.mode, draft.step = mode, "source"
        elif action == "new" and draft.step in {"review", "done"}:
            draft = Draft(message_id=draft.message_id)
            await self.show(context.bot, chat_id, draft)
            self.drafts[chat_id] = draft
            return
        elif action == "back" and draft.mode and draft.step in draft.steps:
            index = draft.steps.index(draft.step)
            if not index:
                draft = Draft(message_id=draft.message_id)
                await self.show(context.bot, chat_id, draft)
                self.drafts[chat_id] = draft
                return
            draft.step = draft.steps[index - 1]
        elif action == "default" and draft.step in FIELD_DEFAULTS:
            draft.set_field(FIELD_DEFAULTS[draft.step][1])
        elif action == "use_phone" and draft.step == "adapter" and draft.values.get("phone_model"):
            draft.adapter_from_phone = True
            draft.values["adapter"] = ""
            draft.advance()
        elif action == "keep" and (
            (draft.step == "source" and draft.source)
            or (draft.step == "reference" and draft.reference)
            or draft.step in draft.values
        ):
            draft.advance()
        elif action == "repeat" and draft.step == "done":
            draft.step, draft.source = "source", None
            draft.reuse_settings = True
        elif action == "run" and draft.step == "review":
            await self.submit(update, context, draft)
            return
        elif action == "send" and draft.step == "delivery":
            draft.step = "processing"
            context.application.create_task(self.deliver(context.bot, chat_id, draft), update=update)
            return
        else:
            return
        await self.show(context.bot, chat_id, draft)

    async def on_input(self, update: Update, context) -> None:
        if not await self.permitted(update):
            return
        chat_id = update.effective_chat.id
        message = update.effective_message
        draft = self.drafts.get(chat_id)
        if draft is None:
            await self.start(update, context)
            return

        step = draft.step
        if step in {"source", "reference"}:
            try:
                image = await self.download_image(message)
            except ValueError as error:
                await message.reply_text(str(error))
                return
            except TelegramError:
                await message.reply_text("Не удалось скачать изображение. Пришли его ещё раз.")
                return
            if step == "source":
                draft.source = image
            else:
                draft.reference = image
        elif step in FIELD_QUESTIONS:
            value = (message.text or "").strip()
            if not value or len(value) > 160:
                await message.reply_text(f"{FIELD_QUESTIONS[step]} До 160 символов.")
                return
            draft.set_field(value)
        elif step == "processing":
            await message.reply_text(BUSY_TEXT)
            return
        else:
            await message.reply_text("Выбери действие кнопкой под предыдущим сообщением или отправь /start.")
            return

        if step == "source" and draft.reuse_settings:
            draft.step, draft.reuse_settings = "review", False
        elif step not in FIELD_QUESTIONS:
            draft.advance()
        await self.show(context.bot, chat_id, draft)

    @staticmethod
    async def download_image(message) -> Image:
        attachment = message.document or (message.photo[-1] if message.photo else None)
        if not attachment:
            raise ValueError("Пришли фотографию или файл JPG, PNG или WebP.")
        if attachment.file_size and attachment.file_size > MAX_FILE_BYTES:
            raise ValueError("Файл больше 20 МБ. Уменьши его и отправь ещё раз.")

        remote = await attachment.get_file()
        content = bytes(await remote.download_as_bytearray())
        if len(content) > MAX_FILE_BYTES:
            raise ValueError("Файл больше 20 МБ. Уменьши его и отправь ещё раз.")
        name = message.document.file_name if message.document else None
        return Image.from_bytes(content, (name or "фото.jpg")[:120])

    async def submit(self, update: Update, context, draft: Draft) -> None:
        if not draft.source or not draft.reference:
            await update.effective_message.reply_text("Для правки нужны исходное фото и изображение новой коробки.")
            return
        try:
            prompt = draft.render_prompt()
        except ValueError as error:
            await update.effective_message.reply_text(str(error))
            return
        except OSError:
            await update.effective_message.reply_text("Не удалось прочитать промпт. Обратись к администратору.")
            return
        if not self.editor.api_key:
            await update.effective_message.reply_text("OpenAI API ещё не подключён. Обратись к администратору.")
            return

        chat_id = update.effective_chat.id
        draft.step = "processing"
        try:
            await self.show(context.bot, chat_id, draft)
        except TelegramError:
            draft.step = "review"
            raise
        context.application.create_task(self.process(context.bot, chat_id, draft, prompt), update=update)

    async def process(self, bot, chat_id: int, draft: Draft, prompt: str) -> None:
        try:
            async with self.slots:
                try:
                    await bot.edit_message_text("Обрабатываю фото. Пришлю результат сюда.", chat_id, draft.message_id)
                except TelegramError:
                    logger.debug("Could not update generation status")
                draft.result = await self.editor.edit([draft.source, draft.reference], prompt)
        except ImageEditError as error:
            draft.step = "review"
            await self.show(bot, chat_id, draft, str(error))
            return

        await self.deliver(bot, chat_id, draft)

    async def deliver(self, bot, chat_id: int, draft: Draft) -> None:
        revision = token_hex(4)
        try:
            message = await bot.send_document(
                chat_id,
                InputFile(draft.result, filename="result.png"),
                caption=f"Готово · {MODES[draft.mode].title}",
                reply_markup=self.keyboard(
                    revision,
                    ("repeat", "Другое фото с теми же настройками"),
                    ("new", "Новая правка"),
                ),
            )
        except TelegramError:
            draft.step = "delivery"
            await self.show(bot, chat_id, draft)
            return

        previous_message = draft.message_id
        draft.message_id, draft.revision = message.message_id, revision
        draft.step, draft.result = "done", None
        draft.source = None
        if previous_message:
            await self.retire(bot, chat_id, previous_message)


async def register_commands(application: Application) -> None:
    await application.bot.set_my_commands([
        BotCommand("start", "Открыть меню"),
        BotCommand("cancel", "Сбросить текущую правку"),
    ])


async def on_error(update: object, context) -> None:
    logger.error("Bot update failed: %s", type(context.error).__name__)


def main() -> None:
    load_dotenv(Path(__file__).resolve().with_name(".env"))
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Укажи TELEGRAM_BOT_TOKEN в .env или переменных окружения.")
    try:
        allowed_users = {int(value) for value in os.getenv("TELEGRAM_ALLOWED_USER_IDS", "").replace(",", " ").split()}
        parallel_edits = int(os.getenv("MAX_PARALLEL_EDITS", "2"))
        if parallel_edits < 1:
            raise ValueError
    except ValueError:
        raise SystemExit("Проверь TELEGRAM_ALLOWED_USER_IDS и MAX_PARALLEL_EDITS в настройках.")

    quality = os.getenv("OPENAI_IMAGE_QUALITY", "medium")
    if quality not in {"low", "medium", "high", "xhigh", "max", "auto"}:
        raise SystemExit("Проверь OPENAI_IMAGE_QUALITY в настройках.")
    editor = ImageEditor(
        os.getenv("OPENAI_API_KEY", "").strip(),
        os.getenv("OPENAI_IMAGE_MODEL", "gpt-image-2.5-flare").strip(),
        quality,
    )
    invite_code = os.getenv("TELEGRAM_INVITE_CODE", "").strip().removeprefix("/").lower()
    if invite_code and (not re.fullmatch(r"[a-z0-9_]{1,32}", invite_code) or invite_code in {"start", "cancel"}):
        raise SystemExit("TELEGRAM_INVITE_CODE должен быть отдельной командой Telegram.")
    access_path = os.getenv("TELEGRAM_ACCESS_DB", "").strip()
    invites = InviteAccess(Path(access_path or ".state/access.sqlite3")) if invite_code else None
    photo_bot = PhotoBot(editor, allowed_users, parallel_edits, invites)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    application = Application.builder().token(token).post_init(register_commands).build()
    application.add_handler(CommandHandler(["start", "cancel"], photo_bot.start))
    if invite_code:
        application.add_handler(CommandHandler(invite_code, photo_bot.redeem_invite, filters=filters.ChatType.PRIVATE))
    application.add_handler(CallbackQueryHandler(photo_bot.on_button))
    application.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, photo_bot.on_input))
    application.add_error_handler(on_error)
    application.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
