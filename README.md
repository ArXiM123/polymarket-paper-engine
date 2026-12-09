# Polymarket Paper Engine

Движок читает публичные данные Polymarket и симулирует исполнение по стакану CLOB. У каждого кармана стартовый баланс 1 000 USDC. Pocket 1 выставляет пассивные заявки. Pocket 2 покупает по доступным уровням стакана после сигнала из watchlist. Нужен Python 3.12. Установка пакетов и ключи Polymarket не требуются.

## Локальный запуск

Из корня проекта:

    python -W error -m unittest test_engine.py
    python engine.py --once --dry-run
    python engine.py --loop 60

Пробный запуск обращается к живым API, симулирует полный цикл в памяти и выводит сводку в консоль. Обычный запуск сохраняет журнал в data/paper_engine.db и публикует docs/index.html и docs/state.json. Откройте docs/index.html в браузере. Ctrl+C завершает текущий цикл и останавливает цикл повторов.

Свежесть сигналов по умолчанию составляет 1 200 секунд для одиночного запуска и 300 секунд для цикла. Параметр --max-signal-age задаёт свой интервал. При просадке от пика на 25% новые входы кармана блокируются. Существующие позиции и заявки продолжают обрабатываться. При недоступности стакана оценка позиции использует последнюю сохранённую цену, а до первой оценки использует цену исполнения.

## GitHub Actions

1. Опубликуйте проект в публичном репозитории GitHub и включите Actions. Стандартные GitHub-hosted runners для публичных репозиториев бесплатны. Журнал и сигналы будут доступны читателям репозитория.
2. Запустите Paper trading engine вручную через Run workflow. Расписание запускает цикл каждые 15 минут на основной ветке. GitHub может задерживать запуски.
3. Проверьте коммит с БД и файлами в docs. Для автоматической публикации панели на GitHub Pages настройте публикацию через GitHub Actions. Коммиты движка с GITHUB_TOKEN не запускают сборку Pages из ветки. [Настройка GitHub Pages](https://docs.github.com/en/pages/getting-started-with-github-pages/configuring-a-publishing-source-for-your-github-pages-site)
4. Для Telegram добавьте TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID в Actions secrets. Бот должен иметь право писать в выбранный чат.

Держите один источник записи для каждого журнала. GitHub Actions сохраняет свою историю в репозитории. Запуск на VPS ведёт отдельный журнал на диске.

## VPS и systemd

Разместите проект, например, в /opt/polymarket-paper-engine, с правом записи для пользователя paper. Укажите установленный путь к Python 3.12. При необходимости добавьте TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID в /etc/paper-engine.env с правами 0600.

Сохраните юнит в /etc/systemd/system/paper-engine.service:

    [Unit]
    Description=Polymarket paper engine
    Wants=network-online.target
    After=network-online.target

    [Service]
    User=paper
    WorkingDirectory=/opt/polymarket-paper-engine
    EnvironmentFile=-/etc/paper-engine.env
    ExecStart=/usr/bin/python3.12 engine.py --loop 60
    Restart=on-failure
    RestartSec=10
    TimeoutStopSec=15min

    [Install]
    WantedBy=multi-user.target

Выполните sudo systemctl daemon-reload и sudo systemctl enable --now paper-engine. Журнал доступен через journalctl -u paper-engine.
