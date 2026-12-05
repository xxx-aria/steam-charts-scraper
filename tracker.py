"""
Трекер онлайну ігор у Steam.

Кожні 30 хвилин завантажує офіційну сторінку Steam "Most Played" (топ-100 ігор),
порівнює з попереднім запуском, зберігає зміни в CSV і пише сповіщення в термінал.

Запуск: python3 tracker.py
"""

import csv
import json
import logging
import os
import random
import re
import time
from datetime import datetime

import requests
from bs4 import BeautifulSoup

# ================= налаштування =================

URL = "https://store.steampowered.com/charts/mostplayed"
GAME_URL = "https://store.steampowered.com/app/{app_id}/?l=english"   # сторінка гри (для відгуків)

INTERVAL_MINUTES = 30      # як часто запускаємо збір
AMOUNT_OF_RUNS = 49        # 49 запусків по 30 хв: перший одразу, останній рівно через 24 години (для перевірки поставте 1)

ALERT_PERCENT = 30         # сповіщаємо, якщо онлайн змінився на 30% і більше
ALERT_MIN_PLAYERS = 1000   # ...але тільки для ігор, де хоча б 1000 гравців
ALERT_TOP = 10             # сповіщаємо, якщо гра увійшла в топ-10

headers = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
}
# щоб Steam не показував перевірку віку на сторінках ігор 18+
steam_cookies = {"birthtime": "568022401", "mature_content": "1", "wants_mature_content": "1"}

DATA_DIR = "data"
HISTORY_FILE = f"{DATA_DIR}/history.csv"        # історія онлайну (рядок, лише коли щось змінилось)
CHANGES_FILE = f"{DATA_DIR}/changes.csv"        # що саме змінилось і як
GAMES_INFO_FILE = f"{DATA_DIR}/games_info.csv"  # назва, ціна, чи безкоштовна, відгуки
LAST_RUN_FILE = f"{DATA_DIR}/last_run.csv"      # стан після останнього запуску
LOG_FILE = f"{DATA_DIR}/logs.txt"

GAME_COLUMNS = ["app_id", "game", "rank", "players", "peak_today"]
TRACKED_FIELDS = ["rank", "players", "peak_today"]   # зміни яких полів відстежуємо

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler()],
)


# ================= робота з CSV =================

def read_csv(filename):
    """Читає CSV у список словників. Якщо файлу ще нема, повертає порожній список."""
    if not os.path.exists(filename):
        return []
    with open(filename, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def append_csv(filename, rows, columns):
    """Дописує рядки в кінець CSV. Якщо файлу ще нема, спершу пише заголовок."""
    if not rows:
        return
    # заголовок пишемо, якщо файлу ще нема або він порожній (наприклад, створений вручну)
    need_header = not os.path.exists(filename) or os.path.getsize(filename) == 0
    with open(filename, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        if need_header:
            writer.writeheader()
        writer.writerows(rows)


def save_last_run(games):
    """Перезаписує last_run.csv поточним станом топу."""
    with open(LAST_RUN_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=GAME_COLUMNS)
        writer.writeheader()
        writer.writerows(games.values())


def load_last_run():
    """Читає стан після попереднього запуску (числа з CSV приходять текстом, тому переводимо в int)."""
    games = {}
    for row in read_csv(LAST_RUN_FILE):
        for field in TRACKED_FIELDS:
            row[field] = int(row[field]) if row[field] else None
        games[row["app_id"]] = row
    return games


# ================= завантаження сторінки =================

def get_page_text(url, cookies=None):
    """Завантажує сторінку. Робить до 3 спроб, якщо не вийшло, повертає None."""
    for attempt in range(1, 4):
        try:
            response = requests.get(url, headers=headers, cookies=cookies, timeout=15)
            if response.status_code == 200:
                response.encoding = "utf-8"   # щоб назви ігор (™, кирилиця) не перетворились на кракозябри
                return response.text
            logging.warning(f"Сторінка повернула код {response.status_code} (спроба {attempt}/3)")
        except requests.RequestException as error:
            logging.warning(f"Помилка з'єднання: {type(error).__name__} (спроба {attempt}/3)")

        if attempt < 3:
            time.sleep(random.uniform(5, 10) * attempt)   # пауза перед наступною спробою

    logging.error(f"Сторінка недоступна: {url}")
    return None


# ================= витягування даних =================
#
# Таблицю на сторінці малює JavaScript у браузері, тому в HTML її нема.
# Але всі дані лежать всередині <script> як JSON, записаний у вигляді рядка в лапках:
#     ...JSON.parse("{\"nRank\":1,\"itemKey\":{\"appid\":730},\"nConcurrentInGame\":1012126,...}")...
# Тому ми: 1) знаходимо цей <script>, 2) вирізаємо рядок у лапках, 3) розбираємо його через json.

def is_escaped(text, i):
    """Чи екранована лапка text[i], тобто чи перед нею непарна кількість зворотних слешів."""
    slashes = 0
    while i - 1 - slashes >= 0 and text[i - 1 - slashes] == "\\":
        slashes += 1
    return slashes % 2 == 1


def get_page_json(page_text):
    """Знаходить у сторінці JSON з даними чарту і перетворює його на словники/списки Python."""
    soup = BeautifulSoup(page_text, "html.parser")
    script = soup.find("script", string=lambda text: text and "ChartsMostPlayedByConcurrent" in text)
    if script is None:
        logging.error("На сторінці не знайдено <script> з даними чарту")
        return None

    text = script.string
    position = text.find("ChartsMostPlayedByConcurrent")

    # шукаємо лапку, яка відкриває рядок з даними (ліворуч), і яка закриває (праворуч),
    # пропускаючи екрановані лапки \" всередині
    start = text.rfind('"', 0, position)
    while start > 0 and is_escaped(text, start):
        start = text.rfind('"', 0, start)

    end = text.find('"', position)
    while end != -1 and is_escaped(text, end):
        end = text.find('"', end + 1)

    try:
        json_text = json.loads(text[start:end + 1])   # рядок у лапках -> звичайний текст JSON
        return json.loads(json_text)                  # текст JSON -> словники і списки
    except (ValueError, TypeError):
        logging.error("Не вдалося розібрати JSON зі сторінки")
        return None


def find_dicts_with_key(data, key):
    """Рекурсивно обходить JSON і повертає всі словники, в яких є ключ key."""
    found = []
    if isinstance(data, dict):
        if key in data:
            found.append(data)
        else:
            for value in data.values():
                found += find_dicts_with_key(value, key)
    elif isinstance(data, list):
        for value in data:
            found += find_dicts_with_key(value, key)
    return found


def parse_games(page_json):
    """
    З JSON сторінки дістає:
    - games: топ-100 (app_id, назва, місце, поточний онлайн, пік за сьогодні)
    - info:  інформацію про ігри (назва, ціна, чи безкоштовна)
    """
    # дані на сторінці поділені на блоки: {"queryKey": [назва блоку, ...], "state": {"data": ...}}
    blocks = find_dicts_with_key(page_json, "queryKey")

    # 1) інформація про кожну гру (блоки "StoreItem")
    info = {}
    for block in blocks:
        data = block.get("state", {}).get("data")
        if block["queryKey"][0] == "StoreItem" and isinstance(data, dict) and "name" in data:
            app_id = str(data.get("appid") or data.get("id"))
            price = (data.get("best_purchase_option") or {}).get("formatted_final_price")
            info[app_id] = {
                "app_id": app_id,
                "game": data["name"],
                "price": "Free To Play" if data.get("is_free") else price,
                "is_free": data.get("is_free"),
            }

    # 2) сам чарт (блок "ChartsMostPlayedByConcurrent"): кожен рядок містить nRank
    games = {}
    for block in blocks:
        if block["queryKey"][0] != "ChartsMostPlayedByConcurrent":
            continue

        for row in find_dicts_with_key(block.get("state"), "nRank"):
            try:
                app_id = str(row["itemKey"]["appid"])
                players = row["nConcurrentInGame"]
            except (KeyError, TypeError):
                logging.warning(f"У рядку чарту відсутнє поле appid або онлайн, пропускаю: {row}")
                continue

            if app_id not in info:
                logging.warning(f"Гра {app_id}: відсутня назва")

            games[app_id] = {
                "app_id": app_id,
                "game": info.get(app_id, {}).get("game"),
                "rank": row.get("nRank"),
                "players": players,
                "peak_today": row.get("nPeakInGame"),
            }

    return games, info


def get_reviews(app_id):
    """
    Заходить на сторінку гри і дістає відгуки за весь час:
    кількість, відсоток позитивних і оцінку словами (напр. "Very Positive").
    """
    reviews = {"reviews": None, "positive_percent": None, "review_summary": None}

    page_text = get_page_text(GAME_URL.format(app_id=app_id), cookies=steam_cookies)
    if page_text is None:
        return reviews

    soup = BeautifulSoup(page_text, "html.parser")

    # кількість відгуків лежить у прихованому тезі <meta itemprop="reviewCount" content="...">
    count = soup.find("meta", itemprop="reviewCount")
    if count is not None and count.get("content", "").isdigit():
        reviews["reviews"] = int(count["content"])

    # оцінка словами
    summary = soup.find(itemprop="description", class_="game_review_summary")
    if summary is not None:
        reviews["review_summary"] = summary.get_text(strip=True)

    # відсоток позитивних є в підказці: "94% of the 1,234,567 user reviews for this game are positive."
    for row in soup.find_all(attrs={"data-tooltip-html": True}):
        match = re.search(r"(\d+)% of the [\d,]+ user reviews", row["data-tooltip-html"])
        if match:
            reviews["positive_percent"] = int(match.group(1))
            if "for this game" in row["data-tooltip-html"]:
                break   # це відгуки за весь час (а не "Recent Reviews"), їх і беремо

    if reviews["reviews"] is None:
        logging.warning(f"Гра {app_id}: відсутнє поле з кількістю відгуків")
    return reviews


# ================= порівняння і сповіщення =================

def compare(old_games, new_games, timestamp, full_chart):
    """Порівнює з попереднім запуском. Повертає список змін: new / changed / gone."""
    changes = []

    for app_id, game in new_games.items():
        if app_id not in old_games:
            changes.append({"timestamp": timestamp, "app_id": app_id, "game": game["game"],
                            "change": "new", "field": "", "old": "", "new": ""})
            continue

        for field in TRACKED_FIELDS:
            old_value = old_games[app_id][field]
            if old_value != game[field]:
                changes.append({"timestamp": timestamp, "app_id": app_id, "game": game["game"],
                                "change": "changed", "field": field,
                                "old": old_value, "new": game[field]})

    # "зниклі" рахуємо лише тоді, коли прочитали весь чарт,
    # інакше гра могла просто бути в частині, яка не прочиталась
    if full_chart:
        for app_id, game in old_games.items():
            if app_id not in new_games:
                changes.append({"timestamp": timestamp, "app_id": app_id, "game": game["game"],
                                "change": "gone", "field": "", "old": "", "new": ""})

    return changes


def notify(changes):
    """Пише сповіщення в термінал і лог за нашими критеріями."""
    for ch in changes:
        if ch["change"] == "new":
            logging.info(f"СПОВІЩЕННЯ: '{ch['game']}' з'явилась у топ-100")

        elif ch["change"] == "gone":
            logging.info(f"СПОВІЩЕННЯ: '{ch['game']}' вибула з топ-100")

        elif ch["field"] == "rank" and ch["new"] <= ALERT_TOP < ch["old"]:
            logging.info(f"СПОВІЩЕННЯ: '{ch['game']}' увійшла в топ-{ALERT_TOP} "
                         f"(місце {ch['old']} -> {ch['new']})")

        elif ch["field"] == "players" and ch["old"] >= ALERT_MIN_PLAYERS:
            percent = (ch["new"] - ch["old"]) / ch["old"] * 100
            if abs(percent) >= ALERT_PERCENT:
                logging.info(f"СПОВІЩЕННЯ: '{ch['game']}' онлайн {ch['old']} -> {ch['new']} ({percent:+.0f}%)")


# ================= один запуск =================

def run_tracker():
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 1. завантажуємо сторінку і дістаємо дані
    page_text = get_page_text(URL)
    if page_text is None:
        logging.error("Пропускаю цей запуск: сторінку не завантажено")
        return

    page_json = get_page_json(page_text)
    if page_json is None:
        logging.error("Пропускаю цей запуск: не знайшов даних на сторінці")
        return

    new_games, info = parse_games(page_json)
    if not new_games:
        logging.error("Пропускаю цей запуск: у чарті не знайдено жодної гри")
        return

    full_chart = len(new_games) >= 100
    if not full_chart:
        logging.warning(f"У чарті лише {len(new_games)} ігор замість 100")
    logging.info(f"Знайдено {len(new_games)} ігор у чарті")

    # 2. інформацію про нові ігри (ціна, безкоштовна чи ні, відгуки) збираємо один раз
    known_ids = {row["app_id"] for row in read_csv(GAMES_INFO_FILE)}
    new_info = []
    for app_id in new_games:
        if app_id in known_ids:
            continue
        row = info.get(app_id, {"app_id": app_id, "game": new_games[app_id]["game"],
                                "price": None, "is_free": None})
        row.update(get_reviews(app_id))
        new_info.append(row)
        time.sleep(random.uniform(1, 3))   # пауза між запитами до сторінок ігор

    append_csv(GAMES_INFO_FILE, new_info,
               ["app_id", "game", "price", "is_free", "reviews", "positive_percent", "review_summary"])
    if new_info:
        logging.info(f"Зібрав інформацію і відгуки для {len(new_info)} нових ігор")

    # 3. порівнюємо з попереднім запуском
    old_games = load_last_run()

    if not old_games:
        logging.info("Перший запуск: запам'ятовую всі ігри, порівнювати почну з наступного")
        changes = []
        ids_to_save = set(new_games)
    else:
        changes = compare(old_games, new_games, timestamp, full_chart)
        notify(changes)
        # в історію пишемо тільки нові і змінені ігри, щоб не дублювати однакові записи
        ids_to_save = {ch["app_id"] for ch in changes if ch["change"] != "gone"}

    # 4. зберігаємо
    history_rows = [{"timestamp": timestamp, **new_games[app_id]} for app_id in ids_to_save]
    append_csv(HISTORY_FILE, history_rows, ["timestamp"] + GAME_COLUMNS)
    append_csv(CHANGES_FILE, changes, ["timestamp", "app_id", "game", "change", "field", "old", "new"])

    # якщо чарт прочитався не повністю, ігри, яких не побачили, залишаємо зі старими даними
    save_last_run(new_games if full_chart else {**old_games, **new_games})

    new_count = sum(ch["change"] == "new" for ch in changes)
    gone_count = sum(ch["change"] == "gone" for ch in changes)
    changed_count = len({ch["app_id"] for ch in changes if ch["change"] == "changed"})
    logging.info(f"Нових: {new_count}, зниклих: {gone_count}, змінених: {changed_count}, "
                 f"записано в історію: {len(history_rows)}")


# ================= розклад =================

if __name__ == "__main__":
    logging.info(f"Трекер запущено: {AMOUNT_OF_RUNS} запусків кожні {INTERVAL_MINUTES} хв")
    previous_start = None

    for run in range(1, AMOUNT_OF_RUNS + 1):
        start = time.time()

        if previous_start is None:
            logging.info(f"===== Запуск {run}/{AMOUNT_OF_RUNS} =====")
        else:
            minutes = (start - previous_start) / 60
            logging.info(f"===== Запуск {run}/{AMOUNT_OF_RUNS} (від попереднього минуло {minutes:.1f} хв) =====")
        previous_start = start

        try:
            run_tracker()
        except Exception:
            # щоб одна несподівана помилка не зупинила збір на всю ніч
            logging.exception("Несподівана помилка, продовжую за розкладом")

        if run < AMOUNT_OF_RUNS:
            # чекаємо до наступного запуску (мінус час, який зайняв цей запуск)
            wait = max(0, INTERVAL_MINUTES * 60 - (time.time() - start))
            logging.info(f"Наступний запуск через {wait / 60:.1f} хв")
            time.sleep(wait)

    logging.info("Трекер завершив роботу")
