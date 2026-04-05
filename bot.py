import asyncio
import os
import tempfile
from io import StringIO
from typing import Dict

from telegram import ReplyKeyboardMarkup, Update
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters

from dotenv import load_dotenv

from seo_check import build_recommendations, crawl_site, render_html_report, summarize


load_dotenv()

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
PSI_KEY = os.getenv("PSI_KEY")


DEFAULTS = {
    "max_pages": 100,
    "keyword": None,
    "psi_strategy": "mobile",
    "psi_max_pages": 5,
}

USER_STATE: Dict[int, Dict] = {}


def get_state(chat_id: int) -> Dict:
    if chat_id not in USER_STATE:
        USER_STATE[chat_id] = DEFAULTS.copy()
    return USER_STATE[chat_id]


def main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [["Проверить URL", "Настройки"], ["Помощь"]],
        resize_keyboard=True,
        one_time_keyboard=False,
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Отправь URL для проверки или выбери кнопку.",
        reply_markup=main_menu(),
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Как пользоваться:\n"
        "1) Нажми «Проверить URL» и отправь ссылку.\n"
        "2) По умолчанию: max pages = 100, PSI mobile = 5 страниц.\n"
        "Команды:\n"
        "/set_max 200\n"
        "/set_keyword ваш_ключ\n"
        "/set_psi_pages 10\n"
        "/set_psi_strategy mobile|desktop\n"
        "/reset\n"
    )


async def cmd_reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    USER_STATE.pop(update.effective_chat.id, None)
    await update.message.reply_text("Настройки сброшены.", reply_markup=main_menu())


async def cmd_set_max(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Пример: /set_max 200")
        return
    try:
        value = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Нужно число.")
        return
    state = get_state(update.effective_chat.id)
    state["max_pages"] = max(1, min(value, 1000))
    await update.message.reply_text(f"max_pages = {state['max_pages']}")


async def cmd_set_keyword(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Пример: /set_keyword ваш_ключ")
        return
    state = get_state(update.effective_chat.id)
    state["keyword"] = " ".join(context.args)
    await update.message.reply_text("Ключ установлен.")


async def cmd_set_psi_pages(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Пример: /set_psi_pages 10")
        return
    try:
        value = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Нужно число.")
        return
    state = get_state(update.effective_chat.id)
    state["psi_max_pages"] = max(0, min(value, 50))
    await update.message.reply_text(f"psi_max_pages = {state['psi_max_pages']}")


async def cmd_set_psi_strategy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Пример: /set_psi_strategy mobile")
        return
    value = context.args[0].lower()
    if value not in ("mobile", "desktop"):
        await update.message.reply_text("Значения: mobile или desktop.")
        return
    state = get_state(update.effective_chat.id)
    state["psi_strategy"] = value
    await update.message.reply_text(f"psi_strategy = {state['psi_strategy']}")


def format_summary(site, notes, recs) -> str:
    lines = [
        "Краткий итог:",
        f"- Страниц: {len(site.pages)}",
        f"- Broken links: {len(site.broken_links)}",
        f"- Redirect chains: {len(site.redirect_chains)}",
        f"- Canonical issues: {len(site.canonical_issues)}",
        f"- Canonical duplicates: {len(site.canonical_duplicates)}",
        f"- noindex: {len(site.noindex_pages)}",
        f"- PSI проблем: {len(site.psi_issues)}",
    ]
    if recs:
        lines.append("\nРекомендации:")
        for r in recs[:6]:
            lines.append(f"- {r}")
    return "\n".join(lines)


async def send_long_text(update: Update, text: str) -> None:
    max_len = 4000
    parts = [text[i:i + max_len] for i in range(0, len(text), max_len)] or [""]
    for part in parts:
        await update.message.reply_text(part)


async def handle_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.message.text or "").strip()
    if text == "Проверить URL":
        await update.message.reply_text("Отправь URL сайта (с https:// или без).")
        return
    if text == "Настройки":
        state = get_state(update.effective_chat.id)
        await update.message.reply_text(
            "Текущие настройки:\n"
            f"max_pages: {state['max_pages']}\n"
            f"keyword: {state['keyword']}\n"
            f"psi_max_pages: {state['psi_max_pages']}\n"
            f"psi_strategy: {state['psi_strategy']}\n",
            reply_markup=main_menu(),
        )
        return
    if text == "Помощь":
        await cmd_help(update, context)
        return


async def handle_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    raw = (update.message.text or "").strip()
    if not raw:
        return
    if " " in raw:
        return
    url = raw
    if not url.startswith("http://") and not url.startswith("https://"):
        url = "https://" + url

    state = get_state(update.effective_chat.id)
    await update.message.reply_text("Запускаю проверку, это может занять пару минут...")

    loop = asyncio.get_event_loop()

    def run_check():
        site = crawl_site(
            url,
            state["max_pages"],
            state["keyword"],
            PSI_KEY,
            state["psi_strategy"],
            state["psi_max_pages"],
        )
        buf = StringIO()
        # capture full console report
        from contextlib import redirect_stdout
        with redirect_stdout(buf):
            notes = summarize(site, state["keyword"])
        recs = build_recommendations(notes, site, state["keyword"])
        return site, notes, recs, buf.getvalue()

    site, notes, recs, full_report = await loop.run_in_executor(None, run_check)

    with tempfile.NamedTemporaryFile(delete=False, suffix=".html") as f:
        render_html_report(site, notes, state["keyword"], f.name)
        html_path = f.name

    await send_long_text(update, full_report)
    await update.message.reply_document(document=open(html_path, "rb"), filename="seo_report.html")


def build_app():
    if not BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN не задан в env")
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("reset", cmd_reset))
    app.add_handler(CommandHandler("set_max", cmd_set_max))
    app.add_handler(CommandHandler("set_keyword", cmd_set_keyword))
    app.add_handler(CommandHandler("set_psi_pages", cmd_set_psi_pages))
    app.add_handler(CommandHandler("set_psi_strategy", cmd_set_psi_strategy))
    app.add_handler(MessageHandler(filters.Regex(r"^(Проверить URL|Настройки|Помощь)$"), handle_menu))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_url))
    return app


if __name__ == "__main__":
    application = build_app()
    application.run_polling()
