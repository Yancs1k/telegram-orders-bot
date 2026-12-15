import asyncio
import logging
import os
import secrets

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
)
from aiogram.exceptions import TelegramBadRequest
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID_VALUE = os.getenv("ADMIN_ID")
if not ADMIN_ID_VALUE:
    raise RuntimeError("ADMIN_ID is missing. Add your numeric Telegram ID to the hosting environment variables.")
ADMIN_ID = int(ADMIN_ID_VALUE)

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing. Add it to the hosting service environment variables.")

# Render and Railway provide a public HTTPS domain for web services.
BASE_WEBHOOK_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
if not BASE_WEBHOOK_URL:
    railway_domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
    if railway_domain:
        BASE_WEBHOOK_URL = railway_domain if railway_domain.startswith("https://") else f"https://{railway_domain}"
if not BASE_WEBHOOK_URL.startswith("https://"):
    raise RuntimeError("Public HTTPS domain is missing. Add a public domain to your hosting service.")

WEBHOOK_PATH = "/telegram-webhook"
# A fresh secret is generated on each start and registered with Telegram.
WEBHOOK_SECRET = secrets.token_urlsafe(32)
PORT = int(os.getenv("PORT", "10000"))

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())


class OrderForm(StatesGroup):
    service = State()
    details = State()
    contact = State()


services_keyboard = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="🌐 Сайт", callback_data="service:Сайт")],
    [InlineKeyboardButton(text="🤖 Telegram-бот", callback_data="service:Telegram-бот")],
    [InlineKeyboardButton(text="📱 Telegram Mini App", callback_data="service:Telegram Mini App")],
    [InlineKeyboardButton(text="💡 Другое", callback_data="service:Другое")],
])

contact_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📲 Отправить мой номер", request_contact=True)],
        [KeyboardButton(text="Пропустить и указать @username")],
    ],
    resize_keyboard=True,
    one_time_keyboard=True,
)


@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Привет! Это бот для оформления заказа на разработку.\n\n"
        "Я помогу отправить заявку разработчику. Выберите, что вам нужно:",
        reply_markup=services_keyboard,
    )


@dp.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Оформление заявки отменено. Чтобы начать заново, отправьте /start.",
        reply_markup=ReplyKeyboardRemove(),
    )


@dp.callback_query(F.data.startswith("service:"))
async def choose_service(callback: CallbackQuery, state: FSMContext):
    service = callback.data.split(":", 1)[1]
    await state.update_data(service=service)
    await state.set_state(OrderForm.details)
    await callback.message.answer(
        f"Вы выбрали: {service}.\n\nОпишите, что именно нужно сделать. "
        "Чем подробнее описание, тем лучше. Для отмены отправьте /cancel."
    )
    await callback.answer()


@dp.message(OrderForm.details, F.text)
async def get_details(message: Message, state: FSMContext):
    details = message.text.strip()
    if len(details) < 5:
        await message.answer("Добавьте немного подробностей (минимум 5 символов).")
        return
    if len(details) > 3000:
        await message.answer("Описание слишком длинное. Уместите его в 3000 символов.")
        return
    await state.update_data(details=details)
    await state.set_state(OrderForm.contact)
    await message.answer(
        "Оставьте контакт для связи: отправьте номер кнопкой ниже или напишите @username. "
        "Можно пропустить этот шаг.",
        reply_markup=contact_keyboard,
    )


@dp.message(OrderForm.contact, F.contact)
async def get_phone(message: Message, state: FSMContext):
    contact = message.contact
    if contact.user_id and contact.user_id != message.from_user.id:
        await message.answer("Пожалуйста, отправьте свой собственный номер или укажите @username.")
        return
    await finish_order(message, state, f"+{contact.phone_number}")


@dp.message(OrderForm.contact, F.text)
async def get_username_or_skip(message: Message, state: FSMContext):
    value = message.text.strip()
    if value == "Пропустить и указать @username":
        value = "Не указан"
    elif len(value) > 100:
        await message.answer("Контакт слишком длинный. Укажите @username или пропустите.")
        return
    await finish_order(message, state, value)


async def finish_order(message: Message, state: FSMContext, contact: str):
    data = await state.get_data()
    user = message.from_user
    username = f"@{user.username}" if user.username else "не указан"
    full_name = " ".join(x for x in [user.first_name, user.last_name] if x) or "не указано"

    order_text = (
        "🆕 <b>Новая заявка</b>\n\n"
        f"🧩 <b>Услуга:</b> {escape_html(data.get('service', 'Не указана'))}\n"
        f"📝 <b>Описание:</b> {escape_html(data.get('details', ''))}\n"
        f"📞 <b>Контакт:</b> {escape_html(contact)}\n\n"
        f"👤 <b>Клиент:</b> {escape_html(full_name)}\n"
        f"🔗 <b>Telegram:</b> {escape_html(username)}\n"
        f"🆔 <b>ID:</b> <code>{user.id}</code>"
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Принять", callback_data=f"order:accept:{user.id}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"order:reject:{user.id}"),
        ]
    ])
    try:
        await bot.send_message(ADMIN_ID, order_text, reply_markup=keyboard, parse_mode="HTML")
    except Exception:
        logger.exception("Could not deliver order to admin")
        await message.answer(
            "Не получилось доставить заявку администратору. Попробуйте позже.",
            reply_markup=ReplyKeyboardRemove(),
        )
        await state.clear()
        return

    await message.answer(
        "✅ Заявка отправлена! Разработчик свяжется с вами по указанному контакту.",
        reply_markup=ReplyKeyboardRemove(),
    )
    await state.clear()


def escape_html(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


@dp.callback_query(F.data.startswith("order:"))
async def handle_order_action(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Эта кнопка доступна только администратору.", show_alert=True)
        return
    _, action, client_id = callback.data.split(":")
    if action == "accept":
        status = "✅ Заявка принята. Разработчик скоро свяжется с вами."
        admin_status = "✅ Заявка принята"
    elif action == "reject":
        status = "К сожалению, сейчас не получится выполнить вашу заявку."
        admin_status = "❌ Заявка отклонена"
    else:
        await callback.answer("Неизвестное действие.")
        return

    try:
        await bot.send_message(int(client_id), status)
    except Exception:
        logger.info("Could not notify client %s", client_id)
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.reply(admin_status, parse_mode=None)
    except TelegramBadRequest:
        pass
    await callback.answer("Статус обновлён.")


@dp.message()
async def fallback(message: Message):
    await message.answer("Чтобы оформить заявку, отправьте /start.")


async def health(request: web.Request) -> web.Response:
    return web.json_response({"status": "ok"})


async def on_startup(bot: Bot):
    webhook_url = f"{BASE_WEBHOOK_URL}{WEBHOOK_PATH}"
    await bot.set_webhook(
        url=webhook_url,
        secret_token=WEBHOOK_SECRET,
        allowed_updates=dp.resolve_used_update_types(),
        drop_pending_updates=False,
    )
    logger.info("Webhook registered: %s", webhook_url)


def main():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    webhook_handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=WEBHOOK_SECRET,
    )
    webhook_handler.register(app, path=WEBHOOK_PATH)

    dp.startup.register(on_startup)
    setup_application(app, dp, bot=bot)

    web.run_app(app, host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
