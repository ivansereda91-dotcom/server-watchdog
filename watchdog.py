#!/usr/bin/env python3
"""Сторож сервера: следит за ботами и «Дневниками», перезапускает упавшее и пишет в Telegram.

Без внешних библиотек — только стандартный Python. Настройки в /opt/watchdog/.env.
"""
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

TOKEN = os.environ["BOT_TOKEN"]
SERVICES = os.getenv("SERVICES", "budget-bot french-bot nice-news dnevnik caddy").split()
HTTP_CHECKS = {"dnevnik": "http://127.0.0.1:8090/login"}
SITE = os.getenv("SITE_URL", "https://dnevnik.ivansereda.fr/login")
STATE = os.getenv("STATE_PATH", "/var/lib/watchdog/state.json")
CHECK_EVERY = int(os.getenv("CHECK_EVERY", "60"))
TZ = ZoneInfo("Europe/Paris")

ERR = re.compile(r"Traceback|ERROR|CRITICAL|Exception", re.I)
QUIET = re.compile(r'"level":"(debug|info|warn)"|OCSP', re.I)  # обычные записи Caddy: не ошибки
# Кратковременные сетевые сбои: Telegram не ответил, посетитель закрыл вкладку и т. п.
# По одной строке не тревожим — только если сбои идут подряд NOISE_MINUTES минут.
NOISE = re.compile(r"TelegramNetworkError|TelegramServerError|Bad Gateway|Gateway Timeout|Request timeout|"
                   r"Service Unavailable|ServerDisconnected|ClientConnector|ClientOSError|Connection reset|"
                   r"timed out|context canceled|aborting with incomplete response|getUpdates", re.I)
NOISE_MINUTES = int(os.getenv("NOISE_MINUTES", "15"))
FATAL = re.compile(r"unable to open database file|Too many open files|database is locked|MemoryError", re.I)
NAMES = {"budget-bot": "💶 Бюджет", "french-bot": "🇫🇷 Французский", "nice-news": "🗞 Новости Ниццы",
         "dnevnik": "📚 Дневники", "caddy": "🔒 Caddy (сайты/HTTPS)",
         "spiski": "📝 Списки",
         "zadachi": "📌 Задачи"}

lock = threading.Lock()


# ---------- состояние ----------

def load() -> dict:
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


state = load()
state.setdefault("alerts", {})      # ключ -> время последнего предупреждения
state.setdefault("restarts", [])    # [время, сервис, причина]
state.setdefault("since", time.time())


def save():
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    with lock, open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, STATE)


def now_local() -> datetime:
    return datetime.now(TZ)


# ---------- Telegram ----------

def tg(method: str, **params):
    data = json.dumps(params).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{method}", data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.load(r)


def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def notify(text: str, kb=None):
    admin = state.get("admin")
    if not admin:
        logging.warning("Нет администратора, сообщение не отправлено: %s", text[:80])
        return
    try:
        p = {"chat_id": admin, "text": text[:4000], "parse_mode": "HTML", "disable_web_page_preview": True}
        if kb:
            p["reply_markup"] = {"inline_keyboard": kb}
        tg("sendMessage", **p)
    except Exception as ex:  # noqa: BLE001
        logging.warning("Telegram недоступен: %s", ex)


def throttled(key: str, minutes: int) -> bool:
    """True — если по этому ключу уже писали недавно (молчим)."""
    last = state["alerts"].get(key, 0)
    if time.time() - last < minutes * 60:
        return True
    state["alerts"][key] = time.time()
    save()
    return False


# ---------- системные проверки ----------

def sh(*cmd, timeout=30) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except Exception as ex:  # noqa: BLE001
        return 1, str(ex)


def installed(svc: str) -> bool:
    return sh("systemctl", "cat", svc)[0] == 0


def active(svc: str) -> bool:
    return sh("systemctl", "is-active", svc)[1] == "active"


def logs(svc: str, n: int = 15, since: str | None = None) -> str:
    cmd = ["journalctl", "-u", svc, "--no-pager", "-o", "cat"]
    cmd += ["--since", since] if since else ["-n", str(n)]
    return sh(*cmd)[1]


def http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status < 500
    except urllib.error.HTTPError as e:
        return e.code < 500
    except Exception:  # noqa: BLE001
        return False


def restart(svc: str, why: str) -> bool:
    recent = [r for r in state["restarts"] if r[1] == svc and time.time() - r[0] < 3600]
    if len(recent) >= 3:  # не крутим перезапуски по кругу
        if not throttled(f"loop:{svc}", 120):
            notify(f"🆘 <b>{NAMES.get(svc, svc)}</b> падает снова и снова — перезапускал уже 3 раза за час, "
                   f"остановился. Нужна помощь.\n\n<pre>{esc(logs(svc, 12)[-1500:])}</pre>")
        return False
    code, out = sh("systemctl", "restart", svc, timeout=60)
    state["restarts"].append([time.time(), svc, why])
    state["restarts"] = state["restarts"][-200:]
    save()
    time.sleep(5)
    ok = code == 0 and active(svc)
    notify(f"{'🔁' if ok else '❌'} <b>{NAMES.get(svc, svc)}</b>: {esc(why)}.\n"
           f"{'Перезапустил — снова работает.' if ok else 'Перезапуск не помог.'}"
           + ("" if ok else f"\n\n<pre>{esc(logs(svc, 12)[-1500:])}</pre>"))
    return ok


def disk_mem() -> tuple[int, int]:
    du = shutil.disk_usage("/")
    disk = round(du.used / du.total * 100)
    try:
        info = dict(line.split(":", 1) for line in open("/proc/meminfo"))
        total = int(info["MemTotal"].split()[0])
        avail = int(info["MemAvailable"].split()[0])
        mem = round((total - avail) / total * 100)
    except Exception:  # noqa: BLE001
        mem = 0
    return disk, mem


# ---------- главный цикл проверок ----------

http_fail = {}
noise_since = {}  # сервис -> (начало, последний) сетевых сбоев


def check_once(last_check: str):
    for svc in SERVICES:
        if not installed(svc):
            continue
        if not active(svc):
            restart(svc, "сервис был остановлен")
            continue
        recent = logs(svc, since=last_check)
        if FATAL.search(recent):
            restart(svc, f"в журнале фатальная ошибка «{FATAL.search(recent).group(0)}»")
            continue
        bad = [line for line in recent.splitlines() if ERR.search(line) and not QUIET.search(line)]
        errs = [line for line in bad if not NOISE.search(line)]
        noise = [line for line in bad if NOISE.search(line)]
        kb = [[{"text": "🔁 Перезапустить", "callback_data": f"restart:{svc}"},
               {"text": "📜 Журнал", "callback_data": f"logs:{svc}"}]]
        if errs and not throttled(f"err:{svc}", 60):
            notify(f"⚠️ <b>{NAMES.get(svc, svc)}</b>: ошибки в журнале (работает, но стоит глянуть).\n\n"
                   f"<pre>{esc(chr(10).join(errs[-12:])[-1500:])}</pre>", kb=kb)
        first, last = noise_since.get(svc, (0, 0))
        if noise:
            if time.time() - last > 5 * 60:  # перерыв больше 5 минут — считаем заново
                first = time.time()
            noise_since[svc] = (first, time.time())
            mins = (time.time() - first) / 60
            if mins >= NOISE_MINUTES and not throttled(f"noise:{svc}", 60):
                notify(f"📶 <b>{NAMES.get(svc, svc)}</b>: сетевые сбои идут уже {round(mins)} мин подряд. "
                       f"Возможно, проблемы со связью.\n\n<pre>{esc(chr(10).join(noise[-6:])[-1500:])}</pre>", kb=kb)
        url = HTTP_CHECKS.get(svc)
        if url:
            if http_ok(url):
                http_fail[svc] = 0
            else:
                http_fail[svc] = http_fail.get(svc, 0) + 1
                if http_fail[svc] >= 2:
                    http_fail[svc] = 0
                    restart(svc, "не отвечает на запросы")
    if SITE and installed("caddy") and not http_ok(SITE):
        if not throttled("site", 30):
            notify(f"🌐 Сайт {esc(SITE)} не открывается снаружи (HTTPS или DNS). Сервисы при этом работают.")
    disk, mem = disk_mem()
    if disk >= 85 and not throttled("disk", 24 * 60):
        notify(f"💾 Диск заполнен на {disk}%. Пора почистить или докупить место.")
    if mem >= 92 and not throttled("mem", 6 * 60):
        notify(f"🧠 Память занята на {mem}%. Если так останется, боты могут начать падать.")


def weekly_report():
    n = now_local()
    key = n.strftime("%G-W%V")
    if n.weekday() == 0 and n.hour >= 9 and state.get("weekly") != key:
        state["weekly"] = key
        save()
        week = [r for r in state["restarts"] if time.time() - r[0] < 7 * 86400]
        lines = [f"• {NAMES.get(r[1], r[1])}: {esc(r[2])}" for r in week[-10:]]
        notify("📋 <b>Неделя на сервере</b>\n\n" + status_text() +
               (f"\n\nПерезапусков за неделю: {len(week)}\n" + "\n".join(lines) if week else
                "\n\nЗа неделю ничего не падало 👍"))


def checker():
    last = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    while True:
        started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            check_once(last)
            weekly_report()
        except Exception:  # noqa: BLE001
            logging.exception("Ошибка проверки")
        last = started
        time.sleep(CHECK_EVERY)


# ---------- команды ----------

def status_text() -> str:
    rows = []
    for svc in SERVICES:
        if installed(svc):
            rows.append(f"{'🟢' if active(svc) else '🔴'} {NAMES.get(svc, svc)}")
    disk, mem = disk_mem()
    up = sh("uptime", "-p")[1].replace("up ", "")
    reboot = "\n⚠️ Системе нужна перезагрузка (reboot) после обновлений." if os.path.exists("/var/run/reboot-required") else ""
    return "\n".join(rows) + f"\n\n💾 Диск: {disk}%  🧠 Память: {mem}%\n⏱ Сервер работает: {esc(up)}{reboot}"


def services_kb(action: str):
    btns = [{"text": NAMES.get(s, s), "callback_data": f"{action}:{s}"} for s in SERVICES if installed(s)]
    return [btns[i:i + 2] for i in range(0, len(btns), 2)]


HELP = ("Я сторож сервера: каждую минуту проверяю ботов и «Дневники», сам перезапускаю упавшее и пишу сюда.\n\n"
        "/status — как дела на сервере\n/restart — перезапустить сервис\n/logs — последние строки журнала")


def handle_message(msg: dict):
    uid = msg.get("from", {}).get("id")
    chat = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()
    if not state.get("admin"):
        state["admin"] = uid  # первый, кто написал после установки, становится хозяином
        save()
        tg("sendMessage", chat_id=chat, text="Готово, теперь я пишу тебе.\n\n" + HELP)
        return
    if uid != state["admin"]:
        tg("sendMessage", chat_id=chat, text="Это частный бот.")
        return
    cmd = text.split()[0].split("@")[0].lower() if text else ""
    if cmd == "/status":
        tg("sendMessage", chat_id=chat, text=status_text(), parse_mode="HTML")
    elif cmd == "/restart":
        tg("sendMessage", chat_id=chat, text="Что перезапустить?", reply_markup={"inline_keyboard": services_kb("restart")})
    elif cmd == "/logs":
        tg("sendMessage", chat_id=chat, text="Чей журнал показать?", reply_markup={"inline_keyboard": services_kb("logs")})
    else:
        tg("sendMessage", chat_id=chat, text=HELP)


def handle_callback(cb: dict):
    uid = cb["from"]["id"]
    tg("answerCallbackQuery", callback_query_id=cb["id"])
    if uid != state.get("admin"):
        return
    action, _, svc = cb.get("data", "").partition(":")
    if svc not in SERVICES:
        return
    if action == "restart":
        threading.Thread(target=restart, args=(svc, "перезапуск по твоей команде"), daemon=True).start()
    elif action == "logs":
        notify(f"📜 <b>{NAMES.get(svc, svc)}</b>\n\n<pre>{esc(logs(svc, 20)[-3500:])}</pre>")


def poller():
    offset = None
    while True:
        try:
            params = {"timeout": 30, "allowed_updates": ["message", "callback_query"]}
            if offset:
                params["offset"] = offset
            for upd in tg("getUpdates", **params).get("result", []):
                offset = upd["update_id"] + 1
                try:
                    if "message" in upd:
                        handle_message(upd["message"])
                    elif "callback_query" in upd:
                        handle_callback(upd["callback_query"])
                except Exception:  # noqa: BLE001
                    logging.exception("Ошибка обработки")
        except Exception as ex:  # noqa: BLE001
            logging.warning("getUpdates: %s", ex)
            time.sleep(5)


if __name__ == "__main__":
    save()
    if state.get("admin"):
        notify("🟢 Сторож запущен.\n\n" + status_text())
    threading.Thread(target=poller, daemon=True).start()
    checker()
