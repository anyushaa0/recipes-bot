import asyncio
import logging
import os
import random
import sqlite3
from pathlib import Path

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise ValueError(
        "Не найден BOT_TOKEN. Добавь BOT_TOKEN в .env или в переменные окружения хостинга."
    )

# Твой Telegram ID (можно узнать в боте @userinfobot).
# Можно указать несколько ID через запятую.
# Только эти пользователи смогут ДОБАВЛЯТЬ и УДАЛЯТЬ рецепты.
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}

# Если указан DATABASE_URL (PostgreSQL, например Supabase) — храним рецепты в облачной базе.
# Если не указан — используем локальный файл SQLite (recipes.db).
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
DB_PATH = Path(os.getenv("DB_PATH", "recipes.db"))
PORT = int(os.getenv("PORT", "0"))  # Render сам передаёт PORT для Web Service

PAGE_SIZE = 10
PHOTO_CAPTION_LIMIT = 1024

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

router = Router()

# Глобальный пул подключений PostgreSQL (если используется DATABASE_URL)
pg_pool = None


# ---------------------------------------------------------------------------
# База данных: PostgreSQL (Supabase / облако) или SQLite (локально)
# ---------------------------------------------------------------------------

def normalize_text(text: str) -> str:
    """Нормализация для удобного поиска по русским названиям."""
    return text.strip().casefold().replace("ё", "е")


async def init_db() -> None:
    global pg_pool
    if DATABASE_URL:
        import asyncpg

        # statement_cache_size=0 нужен для совместимости с пулером Supabase
        pg_pool = await asyncpg.create_pool(
            dsn=DATABASE_URL,
            min_size=1,
            max_size=5,
            statement_cache_size=0,
        )
        async with pg_pool.acquire() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS recipes (
                    id SERIAL PRIMARY KEY,
                    title TEXT NOT NULL,
                    title_norm TEXT NOT NULL,
                    photo_file_id TEXT DEFAULT '',
                    text_body TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        logger.info("Подключена база PostgreSQL (облачное хранение).")
        return

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS recipes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                title_norm TEXT NOT NULL,
                photo_file_id TEXT DEFAULT '',
                text_body TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(recipes)").fetchall()
        }
        if "text_body" not in columns:
            conn.execute("ALTER TABLE recipes ADD COLUMN text_body TEXT DEFAULT ''")
        conn.commit()
    logger.info("Подключена локальная база SQLite: %s", DB_PATH)


async def close_db() -> None:
    global pg_pool
    if pg_pool is not None:
        await pg_pool.close()
        pg_pool = None


async def db_add_recipe(title: str, photo_file_id: str = "", text_body: str = "") -> int:
    clean_title = title.strip()
    norm = normalize_text(clean_title)
    clean_text = text_body.strip()

    if pg_pool is not None:
        async with pg_pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO recipes (title, title_norm, photo_file_id, text_body)
                VALUES ($1, $2, $3, $4)
                RETURNING id
                """,
                clean_title,
                norm,
                photo_file_id,
                clean_text,
            )
            return int(row["id"])

    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            INSERT INTO recipes (title, title_norm, photo_file_id, text_body)
            VALUES (?, ?, ?, ?)
            """,
            (clean_title, norm, photo_file_id, clean_text),
        )
        conn.commit()
        return int(cur.lastrowid)


async def db_get_recipe(recipe_id: int) -> tuple | None:
    if pg_pool is not None:
        async with pg_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, title, photo_file_id, text_body FROM recipes WHERE id = $1",
                recipe_id,
            )
            if not row:
                return None
            return (row["id"], row["title"], row["photo_file_id"] or "", row["text_body"] or "")

    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            "SELECT id, title, photo_file_id, text_body FROM recipes WHERE id = ?",
            (recipe_id,),
        )
        return cur.fetchone()


async def db_delete_recipe(recipe_id: int) -> None:
    if pg_pool is not None:
        async with pg_pool.acquire() as conn:
            await conn.execute("DELETE FROM recipes WHERE id = $1", recipe_id)
        return

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM recipes WHERE id = ?", (recipe_id,))
        conn.commit()


async def db_list_recipes() -> list[tuple]:
    if pg_pool is not None:
        async with pg_pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, title, photo_file_id, text_body FROM recipes ORDER BY title_norm ASC"
            )
            return [
                (r["id"], r["title"], r["photo_file_id"] or "", r["text_body"] or "")
                for r in rows
            ]

    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            "SELECT id, title, photo_file_id, text_body FROM recipes ORDER BY title_norm ASC"
        )
        return cur.fetchall()


async def db_search_recipes(query: str) -> list[tuple]:
    q = normalize_text(query)
    if not q:
        return []
    all_rows = await db_list_recipes()
    exact = [r for r in all_rows if normalize_text(r[1]) == q]
    if exact:
        return exact
    return [r for r in all_rows if q in normalize_text(r[1])]


# ---------------------------------------------------------------------------
# Права доступа и клавиатуры
# ---------------------------------------------------------------------------

def is_admin(user_id: int | None) -> bool:
    return bool(user_id) and user_id in ADMIN_IDS


def main_keyboard(user_id: int | None) -> ReplyKeyboardMarkup:
    rows: list[list[KeyboardButton]] = []
    if is_admin(user_id):
        rows.append([KeyboardButton(text="➕ Добавить рецепт")])
    rows.append([KeyboardButton(text="📋 Все рецепты"), KeyboardButton(text="🎲 Случайный")])
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        input_field_placeholder="Напиши название блюда...",
    )


def cancel_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="❌ Отмена")]],
        resize_keyboard=True,
    )


def recipe_actions_keyboard(recipe_id: int, user_id: int | None) -> InlineKeyboardMarkup | None:
    if not is_admin(user_id):
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🗑 Удалить", callback_data=f"ask_del:{recipe_id}")]
        ]
    )


def recipes_page_keyboard(rows: list[tuple], page: int) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    chunk = rows[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

    buttons: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=r[1], callback_data=f"show:{r[0]}")] for r in chunk
    ]

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"page:{page - 1}"))
        nav.append(
            InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop")
        )
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"page:{page + 1}"))
        buttons.append(nav)

    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def send_recipe(target: Message, recipe_row: tuple, user_id: int | None) -> None:
    recipe_id, title, photo_file_id, text_body = recipe_row
    photo_file_id = (photo_file_id or "").strip()
    text_body = (text_body or "").strip()
    markup = recipe_actions_keyboard(recipe_id, user_id)

    header = f"🍽 {title}"
    full_text = f"{header}\n\n{text_body}" if text_body else header

    if photo_file_id:
        if len(full_text) <= PHOTO_CAPTION_LIMIT:
            await target.answer_photo(
                photo=photo_file_id,
                caption=full_text,
                reply_markup=markup,
            )
        else:
            await target.answer_photo(photo=photo_file_id, caption=header)
            await target.answer(text=text_body, reply_markup=markup)
    else:
        await target.answer(text=full_text, reply_markup=markup)


# ---------------------------------------------------------------------------
# Состояния добавления рецепта (FSM)
# ---------------------------------------------------------------------------

class AddRecipe(StatesGroup):
    waiting_title = State()
    waiting_content = State()


# ---------------------------------------------------------------------------
# Обработчики команд и кнопок
# ---------------------------------------------------------------------------

@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    user_id = message.from_user.id if message.from_user else None
    await state.clear()
    if is_admin(user_id):
        text = (
            "Привет! Это твоя книга рецептов.\n\n"
            "• Нажми «➕ Добавить рецепт», чтобы сохранить фото, текст или и то и другое.\n"
            "• Чтобы найти — просто напиши название блюда (или его часть).\n"
            "• Остальные пользователи смогут только искать и смотреть рецепты."
        )
    else:
        text = (
            "Привет! Это книга рецептов.\n\n"
            "• Просто напиши название блюда (или его часть), и я пришлю рецепт.\n"
            "• Или открой «📋 Все рецепты» / «🎲 Случайный»."
        )
    await message.answer(text, reply_markup=main_keyboard(user_id))


@router.message(Command("cancel"))
@router.message(F.text == "❌ Отмена")
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    user_id = message.from_user.id if message.from_user else None
    await state.clear()
    await message.answer("Ок, отменил.", reply_markup=main_keyboard(user_id))


@router.message(Command("add"))
@router.message(F.text == "➕ Добавить рецепт")
async def start_add_recipe(message: Message, state: FSMContext) -> None:
    user_id = message.from_user.id if message.from_user else None
    if not is_admin(user_id):
        await message.answer("Добавлять рецепты может только автор бота.")
        return
    await state.set_state(AddRecipe.waiting_title)
    await message.answer(
        "Как называется блюдо? Например: Сырники",
        reply_markup=cancel_keyboard(),
    )


@router.message(AddRecipe.waiting_title, F.text)
async def receive_title(message: Message, state: FSMContext) -> None:
    user_id = message.from_user.id if message.from_user else None
    if not is_admin(user_id):
        await state.clear()
        return
    title = message.text.strip()
    if len(title) < 2:
        await message.answer("Название слишком короткое — напиши хотя бы 2 символа.")
        return
    if len(title) > 100:
        await message.answer("Слишком длинное название (максимум 100 символов). Попробуй короче.")
        return

    await state.update_data(title=title)
    await state.set_state(AddRecipe.waiting_content)
    await message.answer(
        f"Отлично, «{title}».\n\n"
        "Теперь отправь одно из трёх:\n"
        "• фото рецепта\n"
        "• текст рецепта\n"
        "• фото с текстом в подписи",
        reply_markup=cancel_keyboard(),
    )


@router.message(AddRecipe.waiting_title)
async def receive_title_invalid(message: Message) -> None:
    await message.answer("Нужно отправить название блюда текстом.")


@router.message(AddRecipe.waiting_content, F.photo)
async def receive_photo(message: Message, state: FSMContext) -> None:
    user_id = message.from_user.id if message.from_user else None
    if not is_admin(user_id):
        await state.clear()
        return
    data = await state.get_data()
    title = data.get("title", "Без названия")
    photo_file_id = message.photo[-1].file_id
    caption = (message.caption or "").strip()

    await db_add_recipe(title, photo_file_id=photo_file_id, text_body=caption)
    await state.clear()
    await message.answer(
        f"Сохранил рецепт «{title}»! Теперь просто напиши его название, и я пришлю его.",
        reply_markup=main_keyboard(user_id),
    )


@router.message(AddRecipe.waiting_content, F.text)
async def receive_text_recipe(message: Message, state: FSMContext) -> None:
    user_id = message.from_user.id if message.from_user else None
    if not is_admin(user_id):
        await state.clear()
        return
    data = await state.get_data()
    title = data.get("title", "Без названия")
    text_body = message.text.strip()

    await db_add_recipe(title, photo_file_id="", text_body=text_body)
    await state.clear()
    await message.answer(
        f"Сохранил текстовый рецепт «{title}»! Теперь просто напиши его название, и я пришлю его.",
        reply_markup=main_keyboard(user_id),
    )


@router.message(AddRecipe.waiting_content)
async def receive_content_invalid(message: Message) -> None:
    await message.answer(
        "Отправь фото рецепта, напиши его текстом (или фото с подписью). Либо нажми «❌ Отмена»."
    )


@router.message(Command("list"))
@router.message(F.text == "📋 Все рецепты")
async def show_all_recipes(message: Message) -> None:
    rows = await db_list_recipes()
    if not rows:
        user_id = message.from_user.id if message.from_user else None
        if is_admin(user_id):
            await message.answer(
                "Пока пусто. Нажми «➕ Добавить рецепт», чтобы загрузить первый!"
            )
        else:
            await message.answer("Пока в книге нет рецептов.")
        return
    await message.answer(
        f"Всего рецептов: {len(rows)}. Выбирай:",
        reply_markup=recipes_page_keyboard(rows, page=0),
    )


@router.message(Command("random"))
@router.message(F.text == "🎲 Случайный")
async def show_random_recipe(message: Message) -> None:
    user_id = message.from_user.id if message.from_user else None
    rows = await db_list_recipes()
    if not rows:
        await message.answer("Пока нет ни одного рецепта.")
        return
    await send_recipe(message, random.choice(rows), user_id)


@router.message(F.text)
async def search_by_name(message: Message) -> None:
    user_id = message.from_user.id if message.from_user else None
    query = message.text.strip()
    if query.startswith("/"):
        await message.answer("Не знаю такую команду. Просто напиши название блюда!")
        return

    matches = await db_search_recipes(query)
    if not matches:
        extra = (
            "\nМожешь добавить его кнопкой «➕ Добавить рецепт»."
            if is_admin(user_id)
            else ""
        )
        await message.answer(f"Не нашёл рецепт по запросу «{query}».{extra}")
        return

    if len(matches) == 1:
        await send_recipe(message, matches[0], user_id)
        return

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=r[1], callback_data=f"show:{r[0]}")]
            for r in matches[:15]
        ]
    )
    await message.answer(
        f"Нашёл несколько вариантов ({len(matches)}). Какой открыть?",
        reply_markup=kb,
    )


# ---------------------------------------------------------------------------
# Inline-кнопки (показ, пагинация, удаление)
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data.startswith("page:"))
async def cb_page(callback: CallbackQuery) -> None:
    page = int(callback.data.split(":", 1)[1])
    rows = await db_list_recipes()
    if callback.message:
        await callback.message.edit_reply_markup(
            reply_markup=recipes_page_keyboard(rows, page=page)
        )
    await callback.answer()


@router.callback_query(F.data.startswith("show:"))
async def cb_show(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id if callback.from_user else None
    recipe_id = int(callback.data.split(":", 1)[1])
    row = await db_get_recipe(recipe_id)
    if not row:
        await callback.answer("Рецепт не найден или уже удалён.", show_alert=True)
        return
    if callback.message:
        await send_recipe(callback.message, row, user_id)
    await callback.answer()


@router.callback_query(F.data.startswith("ask_del:"))
async def cb_ask_delete(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id if callback.from_user else None
    if not is_admin(user_id):
        await callback.answer("Удалять рецепты может только автор бота.", show_alert=True)
        return
    recipe_id = int(callback.data.split(":", 1)[1])
    row = await db_get_recipe(recipe_id)
    if not row:
        await callback.answer("Рецепт уже удалён.", show_alert=True)
        return
    confirm_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Да, удалить", callback_data=f"del:{recipe_id}"),
                InlineKeyboardButton(text="Отмена", callback_data=f"keep:{recipe_id}"),
            ]
        ]
    )
    if callback.message:
        await callback.message.edit_reply_markup(reply_markup=confirm_kb)
    await callback.answer()


@router.callback_query(F.data.startswith("keep:"))
async def cb_keep(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id if callback.from_user else None
    recipe_id = int(callback.data.split(":", 1)[1])
    row = await db_get_recipe(recipe_id)
    if callback.message and row:
        await callback.message.edit_reply_markup(
            reply_markup=recipe_actions_keyboard(recipe_id, user_id)
        )
    await callback.answer("Оставил")


@router.callback_query(F.data.startswith("del:"))
async def cb_delete(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id if callback.from_user else None
    if not is_admin(user_id):
        await callback.answer("Нет прав на удаление.", show_alert=True)
        return
    recipe_id = int(callback.data.split(":", 1)[1])
    row = await db_get_recipe(recipe_id)
    if not row:
        await callback.answer("Рецепт уже удалён.", show_alert=True)
        return
    title = row[1]
    await db_delete_recipe(recipe_id)
    deleted_text = f"🗑 Рецепт «{title}» удалён."
    if callback.message:
        if callback.message.photo:
            await callback.message.edit_caption(caption=deleted_text)
        else:
            await callback.message.edit_text(text=deleted_text)
    await callback.answer("Удалено")


# ---------------------------------------------------------------------------
# Мини веб-сервер для Render Free (чтобы сервис отвечал на healthcheck/пинг)
# ---------------------------------------------------------------------------

async def health_handler(_request: web.Request) -> web.Response:
    return web.Response(text="OK: recipe bot is running")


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
    logger.info("Health-сервер запущен на порту %s", PORT)
    return runner


# ---------------------------------------------------------------------------
# Точка входа
# ---------------------------------------------------------------------------

async def main() -> None:
    await init_db()
    runner = await start_health_server()
    if not ADMIN_IDS:
        logger.warning(
            "ВНИМАНИЕ: ADMIN_IDS пустой! Никто не сможет добавлять или удалять рецепты."
        )
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    logger.info("Бот запущен (ADMIN_IDS=%s)", ADMIN_IDS)
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        if runner is not None:
            await runner.cleanup()
        await close_db()


if __name__ == "__main__":
    asyncio.run(main())
