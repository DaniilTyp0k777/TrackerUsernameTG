# TrackerUsernameTG

Инструмент для поиска ликвидных (дорогих) свободных юзернеймов Telegram: учится на истории продаж Fragment, генерирует ники по образцу проданных, оценивает их в TON и бережно проверяет доступность через Telegram API и Fragment.

## Возможности

- **Данные Fragment** (`fragment_data.py`): парсит выгрузки с fragment.com (`fragment_data/AlreadySold.txt`, `OnAuctionNow.txt`) и CSV `username,price,status`, хранит их в SQLite (таблица `fragment_sales`). Если файлов нет, загружается демо-база реальных продаж (hacker, liar, news, web3, crypto, code, bank...). `get_top_patterns()` показывает, какие корни (`crypto`, `bank`, `web`, `chat`) и длины чаще всего продаются дорого.
- **Генерация** (`generator.py`): market-ники по корням дорогих продаж (`@crypto` за 153k -> `cryptolord`, `cryptowave`, `cryptofund`, `mycrypto`), склейки IT / крипта / финансы (`webpay`, `tokenbank`), реальные слова. Бессмысленные слоги убраны, лит-спик только для слов от 7 букв.
- **Оценка в TON** (`valuation.py`): `estimate_value(username)` учитывает длину, реальное слово или нет, тематику (IT / крипта / финансы) и похожие продажи из `fragment_sales`. Ники дороже 50 TON подсвечиваются золотым.
- **Скоринг** (`scorer.py`): прежний балл 0-100 за читаемость и смысл.
- **Безопасная проверка** (`checker.py`): логика не изменилась (кэш SQLite, SOCKS5, пауза 5-15 с, FloodWait, Fragment). Новый `SmartChecker` (`smart_checker.py`) для свободных ников дописывает аналог: «свободен, похожий @web3 продан за 224k TON».
- **CLI** (`main.py`): меню Smart Generate / Fragment Stats / импорт / классический режим, живая таблица rich `Username | TON | Score | Status | Link`, CSV с результатами.

## Установка

```bash
git clone https://github.com/DaniilTyp0k777/TrackerUsernameTG.git
cd TrackerUsernameTG
python -m venv venv
venv\Scripts\activate          # Windows
# source venv/bin/activate     # Linux / macOS
pip install -r requirements.txt
```

Нужен Python 3.10+.

## Настройка

1. Получи `api_id` и `api_hash` на https://my.telegram.org -> API development tools.
2. Скопируй `config.example.json` в `config.json` и заполни ключи и прокси.
   Вместо файла можно использовать переменные окружения `TG_API_ID`, `TG_API_HASH`, `TG_PROXIES` (через запятую).
3. При первом запуске telethon спросит номер телефона и код из Telegram. Сессия сохранится в `sessions/`.

`config.json`, сессии, база и результаты добавлены в `.gitignore`, поэтому в репозиторий не попадут.

## Запуск

```bash
python main.py                          # интерактивное меню
python main.py smart --dry-run          # Smart Generate без Telegram: генерация + оценка в TON
python main.py smart --count 2000 --top 50
python main.py stats                    # Fragment Stats: топ-10 продаж, цены по категориям, дорогие корни
python main.py import fragment_data/    # импорт выгрузок Fragment (txt/csv) в SQLite
python main.py classic --dry-run        # старый режим (скоринг 0-100)
python main.py --dry-run                # флаги без команды = классический режим, как раньше
```

**Данные Fragment.** Скопируй таблицу со страницы fragment.com (Sold / Top Auctions) в `.txt` и положи в `fragment_data/`, либо сделай CSV `username,price,status` (status: `sold`, `auction`, `sale`). При первом запуске база заполнится автоматически; новые файлы добавляй через `python main.py import <путь>`.

| Флаг | По умолчанию | Описание |
|---|---|---|
| `--count` | 1000 | сколько ников сгенерировать |
| `--top` | 100 | сколько лучших отправить на проверку |
| `--min-value` | 5 | smart: минимальная оценка в TON |
| `--word-share` | 0.2 | smart: макс. доля одиночных словарных слов в топе (они почти всегда заняты) |
| `--top-n` | 10 | stats: сколько продаж показать |
| `--min-score` | 40 | classic: порог отсева мусора |
| `--min-length` | 4 | минимальная длина (4 = включая ники, доступные только на Fragment) |
| `--max-length` | 14 | максимальная длина |
| `--short-share` | 0.3 | максимальная доля 4-буквенных ников в топе |
| `--seed` | нет | seed для воспроизводимой генерации |
| `--no-fragment` | выкл. | не проверять Fragment |
| `--dry-run` | выкл. | не подключаться к Telegram |

Свои слова добавляй в `dictionaries/<категория>.txt` (одно слово в строке).

## Статусы

- **Available** — ник свободен, его можно занять прямо сейчас (зеленая строка + звук).
- **Fragment** — ник выставлен на Fragment (аукцион, продажа или можно начать аукцион).
- **Taken** — занят или уже продан.
- **Invalid** — недопустим или зарезервирован Telegram.
- **Error** — ошибка сети или API; такие ники не кэшируются и перепроверятся в следующий раз.

## Важно про ограничения Telegram

- Обычный юзернейм — от **5** символов: `a-z`, `0-9`, `_`, первый символ — буква. Поэтому `elite -> 3lit3` недопустим, генератор сделает `el1t3`.
- 4-символьные юзернеймы существуют только как коллекционные на Fragment, и обычный API их не принимает. Для них чекер сразу смотрит Fragment. Smart Generate поэтому генерирует ники от 5 символов.
- **FloodWait выдается на аккаунт, а не на IP.** Прокси скрывают IP и распределяют сетевую нагрузку, но реально ускорить проверку можно только несколькими аккаунтами (`sessions` в конфиге). Прокси у одной сессии специально не меняется на каждом запросе: частая смена IP выглядит подозрительно и повышает риск бана.
- Не уменьшай паузы ниже 5-15 с. Лучше один стабильный аккаунт, чем забаненный.
- Парсинг Fragment зависит от разметки сайта. Если она изменится, поправь регулярные выражения в `FragmentClient`.

## Структура

```
main.py             CLI (rich), меню и точка входа
fragment_data.py    данные продаж Fragment: парсинг, SQLite, аналитика корней и длин
fragment_data/      сюда клади выгрузки с fragment.com (AlreadySold.txt, OnAuctionNow.txt)
generator.py        генерация ников (market / themed / word / portmanteau / affix / leet)
valuation.py        оценка стоимости в TON (estimate_value)
scorer.py           оценка 0-100
checker.py          кэш SQLite, прокси, Telegram API, Fragment (без изменений)
smart_checker.py    SmartChecker: проверка + подсказка о похожих продажах Fragment
config.py           загрузка конфига
wordlists.py        встроенные словари + загрузка dictionaries/*.txt
config.example.json пример конфига
```
