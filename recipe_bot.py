import asyncio
import logging
import os

from aiohttp import web
from aiogram import Bot, Dispatcher, Router
from aiogram.filters import CommandStart
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardRemove,
    WebAppInfo,
)
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise ValueError("Не найден BOT_TOKEN.")

APP_URL = os.getenv("APP_URL", "https://anyushaa0.github.io/recipes-bot/").strip()
PORT = int(os.getenv("PORT", "0"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

router = Router()


def open_app_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🍽 Открыть рецепты",
                    web_app=WebAppInfo(url=APP_URL),
                )
            ]
        ]
    )


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    # Убираем старую нижнюю клавиатуру (➕ Добавить рецепт / Все рецепты / Случайный)
    tmp = await message.answer("Загружаю...", reply_markup=ReplyKeyboardRemove())
    await tmp.delete()
    await message.answer(
        "Все рецепты — в приложении 👇",
        reply_markup=open_app_keyboard(),
    )


@router.message()
async def any_message(message: Message) -> None:
    await message.answer(
        "Все рецепты — в приложении 👇",
        reply_markup=open_app_keyboard(),
    )


async def health_handler(_request: web.Request) -> web.Response:
    return web.Response(text="OK: launcher bot is running")


async def start_health_server() -> web.AppRunner | None:
    if PORT <= 0:
        return None
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=PORT)
    await site.start()
    return runner


async def main() -> None:
    runner = await start_health_server()
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    logger.info("Лаунчер-бот запущен (APP_URL=%s)", APP_URL)
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        if runner is not None:
            await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
