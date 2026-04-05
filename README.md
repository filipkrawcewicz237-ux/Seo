# Tech SEO Checker

## Быстрый старт

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python seo_check.py https://example.com --max-pages 100 --keyword "ваш ключ" --html report.html --psi-key "API_KEY"
```

Скрипт делает автоматизируемые проверки и помечает пункты, которые требуют ручной верификации (например, GSC, Core Web Vitals, Mobile-friendly, Rich Results Test).

HTML-отчет сохраняется, если указан флаг `--html`.
Проверка PageSpeed Insights запускается при наличии `--psi-key`. Можно ограничить количество страниц `--psi-max-pages`.

## Telegram Bot (Render)

1. Создай бота у @BotFather и получи токен.
2. В Render создай Background Worker:
   - Start Command: `python bot.py`
   - Environment:
     - `TELEGRAM_BOT_TOKEN` — токен бота
     - `PSI_KEY` — ключ PageSpeed (опционально)

Бот принимает URL и присылает HTML‑отчет.
