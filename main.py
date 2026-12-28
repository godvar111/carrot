import asyncio
import html
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv


load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("Укажи BOT_TOKEN в файле .env")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher()

MAX_IMAGE_SIZE = 10 * 1024 * 1024
MAX_OFFER_MINUTES = 10080  # 7 дней

# Демонстрационное хранилище в оперативной памяти.
# При перезапуске бота предложения и таймеры сбросятся.
offers: dict[str, dict] = {}
timer_tasks: dict[str, asyncio.Task] = {}


class OfferStates(StatesGroup):
    waiting_link = State()
    waiting_amount = State()
    waiting_time = State()
    waiting_target = State()


def main_keyboard() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="🥕 Создать предложение", callback_data="create_offer")
    kb.adjust(1)
    return kb.as_markup()


def offer_keyboard(offer_id: str, gift_url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Согласиться",
                    callback_data=f"offer:accept:{offer_id}",
                ),
                InlineKeyboardButton(
                    text="❌ Отказаться",
                    callback_data=f"offer:decline:{offer_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🎁 Посмотреть подарок",
                    url=gift_url,
                )
            ],
        ]
    )


def parse_gift_url(url: str) -> dict | None:
    match = re.fullmatch(
        r"https?://t\.me/nft/([A-Za-z0-9]+-\d+)/?",
        url.strip(),
        flags=re.IGNORECASE,
    )
    if not match:
        return None

    gift_id = match.group(1)
    collection, number = gift_id.rsplit("-", 1)
    return {
        "id": gift_id,
        "collection": collection,
        "number": number,
        "image_url": (
            "https://nft.fragment.com/gift/"
            f"{gift_id.lower()}.large.jpg"
        ),
        "url": f"https://t.me/nft/{gift_id}",
    }


async def get_gift_image(image_url: str) -> bytes | None:
    timeout = aiohttp.ClientTimeout(total=20)
    headers = {"User-Agent": "Mozilla/5.0 CarrotOfferBot/1.0"}

    try:
        async with aiohttp.ClientSession(
            timeout=timeout, headers=headers
        ) as session:
            async with session.get(image_url) as response:
                if response.status != 200:
                    return None
                if not response.headers.get("Content-Type", "").startswith("image/"):
                    return None
                if (
                    response.content_length is not None
                    and response.content_length > MAX_IMAGE_SIZE
                ):
                    return None
                data = await response.read()
                return data if len(data) <= MAX_IMAGE_SIZE else None
    except (aiohttp.ClientError, asyncio.TimeoutError) as error:
        logger.warning("Ошибка загрузки изображения: %s", error)
        return None


def format_time(seconds: int) -> str:
    seconds = max(0, seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours:02}:{minutes:02}:{seconds:02}"
    return f"{minutes:02}:{seconds:02}"


def create_offer_caption(offer: dict, remaining: int) -> str:
    gift = offer["gift"]
    status = offer["status"]

    if status == "active":
        status_text = "🟢 <b>ПРЕДЛОЖЕНИЕ АКТИВНО</b>"
        timer_text = format_time(remaining)
    elif status == "accepted":
        status_text = "🤝 <b>ПРЕДЛОЖЕНИЕ ПРИНЯТО</b>"
        timer_text = "Остановлен"
    elif status == "declined":
        status_text = "❌ <b>ПРЕДЛОЖЕНИЕ ОТКЛОНЕНО</b>"
        timer_text = "Остановлен"
    else:
        status_text = "🔴 <b>СРОК ПРЕДЛОЖЕНИЯ ИСТЁК</b>"
        timer_text = "00:00"

    return (
        "🥕 <b>CARROT OFFER</b>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "🎁 <b>Предлагаю купить твой подарок!</b>\n\n"
        f"📦 Подарок: <b>{html.escape(gift['collection'])} "
        f"#{html.escape(gift['number'])}</b>\n\n"
        "💰 <b>МОЁ ПРЕДЛОЖЕНИЕ:</b>\n"
        f"<b>🥕 {offer['amount']:,} морковок</b>\n\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{status_text}\n"
        f"⏳ Осталось времени: <b>{timer_text}</b>\n\n"
        "💬 Ну что, договорились? 🥕"
    )


async def edit_offer_message(offer: dict, remaining: int) -> None:
    """Обновляет исходную карточку и все отправленные получателям копии."""
    cards = [(offer["chat_id"], offer["message_id"]), *offer["copies"]]
    caption = create_offer_caption(offer, remaining)
    markup = (
        offer_keyboard(offer["id"], offer["gift"]["url"])
        if offer["status"] == "active" else None
    )
    for chat_id, message_id in cards:
        try:
            await bot.edit_message_caption(
                chat_id=chat_id,
                message_id=message_id,
                caption=caption,
                reply_markup=markup,
            )
        except Exception as error:
            logger.warning("Не удалось обновить карточку оффера: %s", error)


async def update_timer(offer_id: str) -> None:
    task = asyncio.current_task()
    try:
        offer = offers.get(offer_id)
        if not offer:
            return

        while offer["status"] == "active":
            await asyncio.sleep(5)

            remaining = max(
                0,
                int(
                    (
                        offer["deadline"]
                        - datetime.now(timezone.utc)
                    ).total_seconds()
                ),
            )

            if remaining <= 0 and offer["status"] == "active":
                offer["status"] = "expired"
                await edit_offer_message(offer, 0)
                try:
                    await bot.send_message(
                        offer["creator_id"],
                        f"⌛ Срок оффера по подарку "
                        f"<b>{html.escape(offer['gift']['collection'])} "
                        f"#{offer['gift']['number']}</b> истёк.",
                    )
                except Exception:
                    logger.exception("Не удалось уведомить автора об истечении")
                break

            await edit_offer_message(offer, remaining)

    except asyncio.CancelledError:
        raise
    finally:
        if timer_tasks.get(offer_id) is task:
            timer_tasks.pop(offer_id, None)


def stop_timer(offer_id: str) -> None:
    task = timer_tasks.get(offer_id)
    if task and not task.done():
        task.cancel()
    timer_tasks.pop(offer_id, None)


def user_label(user) -> str:
    if user.username:
        return f"@{html.escape(user.username)}"
    name = html.escape(user.full_name)
    return f"{name} (ID: <code>{user.id}</code>)"


async def resolve_target(text: str) -> int | None:
    """Превращает числовой ID или @username в ID чата пользователя."""
    value = text.strip()
    if re.fullmatch(r"\d{5,15}", value):
        return int(value)
    if re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{4,31}", value):
        username = value if value.startswith("@") else f"@{value}"
        try:
            chat = await bot.get_chat(username)
            return chat.id
        except Exception as error:
            logger.warning("Не удалось найти %s: %s", username, error)
    return None


async def send_offer_copy(offer: dict, target_id: int) -> str | None:
    """Шлёт карточку получателю новым сообщением (без шапки пересылки)."""
    remaining = max(
        0,
        int((offer["deadline"] - datetime.now(timezone.utc)).total_seconds()),
    )
    try:
        message = await bot.send_photo(
            chat_id=target_id,
            photo=offer["photo_file_id"],
            caption=create_offer_caption(offer, remaining),
            reply_markup=offer_keyboard(offer["id"], offer["gift"]["url"]),
        )
    except TelegramForbiddenError:
        return (
            "Этот пользователь ещё не запускал бота. "
            "Пусть отправит боту /start."
        )
    except Exception as error:
        logger.warning("Не удалось отправить копию оффера: %s", error)
        return "Не удалось отправить сообщение. Проверь ID."

    offer["copies"].append((target_id, message.message_id))
    return None


@dp.message(CommandStart(deep_link=True))
async def start_by_offer_link(
    message: Message, command: CommandObject
) -> None:
    arg = command.args or ""
    if not arg.startswith("offer_"):
        await message.answer("❌ Ссылка не распознана.")
        return

    offer = offers.get(arg[len("offer_"):])
    if not offer or offer["status"] != "active":
        await message.answer(
            "❌ Оффер уже закрыт, истёк или бот перезапускался."
        )
        return

    if message.from_user.id == offer["creator_id"]:
        await message.answer(
            "Это твой оффер. Отправь ссылку владельцу подарка."
        )
        return

    if any(chat_id == message.from_user.id for chat_id, _ in offer["copies"]):
        await message.answer("Этот оффер уже пришёл тебе выше.")
        return

    error = await send_offer_copy(offer, message.from_user.id)
    if error:
        await message.answer(f"❌ {error}")


@dp.message(CommandStart())
async def start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "🥕 <b>CARROT OFFER BOT</b>\n\n"
        "Создавай предложения о покупке Telegram Gifts за морковки.\n\n"
        "1. Отправь ссылку на подарок.\n"
        "2. Укажи сумму морковок.\n"
        "3. Задай время действия.\n"
        "4. Укажи получателя, и бот сам отправит ему карточку.\n\n"
        "Владелец сможет согласиться или отказаться.",
        reply_markup=main_keyboard(),
    )


@dp.callback_query(F.data == "create_offer")
async def create_offer(
    callback: CallbackQuery, state: FSMContext
) -> None:
    await state.clear()
    await state.set_state(OfferStates.waiting_link)
    await callback.message.answer(
        "🎁 <b>Шаг 1. Ссылка на подарок</b>\n\n"
        "Отправь ссылку формата:\n"
        "<code>https://t.me/nft/SnakeBox-147804</code>\n\n"
        "Для отмены: /cancel"
    )
    await callback.answer()


@dp.message(OfferStates.waiting_link)
async def receive_link(message: Message, state: FSMContext) -> None:
    gift = parse_gift_url(message.text or "")
    if not gift:
        await message.answer(
            "❌ Неверная ссылка. Используй формат:\n"
            "<code>https://t.me/nft/SnakeBox-147804</code>"
        )
        return

    status_message = await message.answer("🔍 Загружаю изображение подарка...")
    image = await get_gift_image(gift["image_url"])

    if image is None:
        await status_message.edit_text(
            "❌ Не удалось загрузить изображение. "
            "Проверь ссылку или попробуй позже."
        )
        return

    await status_message.delete()
    await state.update_data(gift=gift, image=image)
    await state.set_state(OfferStates.waiting_amount)

    await message.answer_photo(
        BufferedInputFile(image, filename="gift.jpg"),
        caption=(
            f"🎁 <b>{html.escape(gift['collection'])} "
            f"#{gift['number']}</b>\n\n"
            "🥕 Введи количество морковок, которое предлагаешь."
        ),
    )


@dp.message(OfferStates.waiting_amount)
async def receive_amount(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").replace(" ", "").replace(",", "")
    try:
        amount = int(raw)
        if not 1 <= amount <= 1_000_000_000_000:
            raise ValueError
    except ValueError:
        await message.answer(
            "❌ Введи положительное целое число, например <code>5000</code>."
        )
        return

    await state.update_data(amount=amount)
    await state.set_state(OfferStates.waiting_time)
    await message.answer(
        "⏳ <b>Шаг 3. Время действия</b>\n\n"
        "Введи срок в минутах от 1 до 10080.\n"
        "Например: <code>15</code>, <code>30</code> или <code>120</code>."
    )


@dp.message(OfferStates.waiting_time)
async def receive_time(message: Message, state: FSMContext) -> None:
    try:
        minutes = int((message.text or "").strip())
        if not 1 <= minutes <= MAX_OFFER_MINUTES:
            raise ValueError
    except ValueError:
        await message.answer(
            "❌ Введи целое число минут от 1 до 10080."
        )
        return

    data = await state.get_data()
    gift = data["gift"]
    amount = data["amount"]
    image = data["image"]
    offer_id = uuid.uuid4().hex[:12]

    deadline = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    offer = {
        "id": offer_id,
        "creator_id": message.from_user.id,
        "chat_id": message.chat.id,
        "message_id": None,
        "gift": gift,
        "amount": amount,
        "deadline": deadline,
        "status": "active",
        "accepted_by": None,
        "created_at": datetime.now(timezone.utc),
        "copies": [],
        "photo_file_id": None,
    }

    await state.set_data({"offer_id": offer_id})
    await state.set_state(OfferStates.waiting_target)

    # Отправляем карточку с кнопками принятия и отказа.
    offer_message = await message.answer_photo(
        BufferedInputFile(image, filename="carrot_offer.jpg"),
        caption=create_offer_caption(offer, minutes * 60),
        reply_markup=offer_keyboard(offer_id, gift["url"]),
    )

    offer["message_id"] = offer_message.message_id
    offer["photo_file_id"] = offer_message.photo[-1].file_id
    offers[offer_id] = offer

    task = asyncio.create_task(update_timer(offer_id))
    timer_tasks[offer_id] = task

    me = await bot.get_me()
    offer_link = f"https://t.me/{me.username}?start=offer_{offer_id}"

    await message.answer(
        "✅ <b>Оффер создан!</b>\n\n"
        f"🎁 Подарок: {html.escape(gift['collection'])} "
        f"#{html.escape(gift['number'])}\n"
        f"🥕 Предложение: <b>{amount:,} морковок</b>\n"
        f"⏳ Срок: <b>{minutes} минут</b>\n\n"
        "🔗 <b>Ссылка для владельца подарка:</b>\n"
        f"<code>{offer_link}</code>\n"
        "Он откроет её и нажмёт Start, бот пришлёт ему карточку с кнопками.\n\n"
        "🎯 <b>Или отправить ботом по ID?</b>\n"
        "Пришли числовой ID или @username. Владелец должен хотя бы раз "
        "запустить бота (/start).\n\n"
        "Или /skip, если отправишь ссылку сам.",
    )


@dp.message(OfferStates.waiting_target, Command("skip"))
async def skip_target(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "👌 Хорошо. Отправь владельцу ссылку из сообщения выше.",
        reply_markup=main_keyboard(),
    )


@dp.message(OfferStates.waiting_target, F.text, ~F.text.startswith("/"))
async def receive_target(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    offer = offers.get(data.get("offer_id"))
    if not offer or offer["status"] != "active":
        await state.clear()
        await message.answer(
            "❌ Оффер уже закрыт или не найден.",
            reply_markup=main_keyboard(),
        )
        return

    target_id = await resolve_target(message.text)
    if target_id is None:
        await message.answer(
            "❌ Не нашёл такого пользователя. Пришли числовой ID "
            "или @username. Или /skip, чтобы пропустить."
        )
        return

    if target_id == offer["creator_id"]:
        await message.answer(
            "❌ Нельзя отправить оффер самому себе. Укажи другого получателя."
        )
        return

    error = await send_offer_copy(offer, target_id)
    if error:
        await message.answer(f"❌ {error}\n\nПопробуй другой ID или /skip.")
        return

    await state.clear()
    await message.answer(
        "✅ Карточка отправлена получателю. "
        "Когда он ответит, бот уведомит тебя.",
        reply_markup=main_keyboard(),
    )


@dp.callback_query(F.data.startswith("offer:"))
async def handle_offer_action(callback: CallbackQuery) -> None:
    parts = (callback.data or "").split(":")
    if len(parts) != 3:
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return

    _, action, offer_id = parts
    offer = offers.get(offer_id)

    if not offer:
        await callback.answer(
            "Предложение не найдено. Возможно, бот перезапускался.",
            show_alert=True,
        )
        return

    if offer["status"] != "active":
        await callback.answer(
            "Это предложение уже закрыто.",
            show_alert=True,
        )
        return

    if callback.from_user.id == offer["creator_id"]:
        await callback.answer(
            "Нельзя принять или отклонить собственное предложение.",
            show_alert=True,
        )
        return

    if datetime.now(timezone.utc) >= offer["deadline"]:
        offer["status"] = "expired"
        stop_timer(offer_id)
        await edit_offer_message(offer, 0)
        await callback.answer("Срок предложения истёк.", show_alert=True)
        return

    actor = user_label(callback.from_user)
    gift_name = (
        f"{html.escape(offer['gift']['collection'])} "
        f"#{html.escape(offer['gift']['number'])}"
    )

    if action == "accept":
        offer["status"] = "accepted"
        offer["accepted_by"] = callback.from_user.id
        stop_timer(offer_id)
        await edit_offer_message(offer, 0)

        await callback.answer(
            "🤝 Ты принял предложение! Автор оффера уведомлён.",
            show_alert=True,
        )

        try:
            await bot.send_message(
                offer["creator_id"],
                "🎉 <b>ТВОЁ ПРЕДЛОЖЕНИЕ ПРИНЯТО!</b>\n\n"
                f"🎁 Подарок: <b>{gift_name}</b>\n"
                f"🥕 Сумма: <b>{offer['amount']:,} морковок</b>\n"
                f"👤 Принял: {actor}\n\n"
                "Свяжись с покупателем и договоритесь о встрече.\n"
                "Передача подарка и расчёт морковками выполняются "
                "вручную между вами.",
            )
        except Exception:
            logger.exception("Не удалось уведомить автора оффера")

        # Callback alert виден нажавшему кнопку, даже если он не запускал бота.
        return

    if action == "decline":
        offer["status"] = "declined"
        stop_timer(offer_id)
        await edit_offer_message(offer, 0)

        await callback.answer(
            "Предложение отклонено. Автор оффера уведомлён.",
            show_alert=True,
        )

        try:
            await bot.send_message(
                offer["creator_id"],
                "❌ <b>ТВОЁ ПРЕДЛОЖЕНИЕ ОТКЛОНЕНО</b>\n\n"
                f"🎁 Подарок: <b>{gift_name}</b>\n"
                f"🥕 Предложение: <b>{offer['amount']:,} морковок</b>\n"
                f"👤 Отклонил: {actor}",
            )
        except Exception:
            logger.exception("Не удалось уведомить автора об отказе")
        return

    await callback.answer("Неизвестное действие.", show_alert=True)


@dp.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "❌ Создание предложения отменено.",
        reply_markup=main_keyboard(),
    )


async def main() -> None:
    logger.info("Carrot Offer P2P Bot запущен")
    try:
        await dp.start_polling(bot)
    finally:
        for task in list(timer_tasks.values()):
            task.cancel()
        if timer_tasks:
            await asyncio.gather(
                *timer_tasks.values(),
                return_exceptions=True,
            )
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
